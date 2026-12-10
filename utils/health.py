"""Server health: what is wrong in a server, for its owner to see.

One row per problem (server, module, problem, target), filled two ways:

- the health scan (utils/health_checks.py) looks for setups that will fail
  before a module trips on them, and replaces its own rows each time it runs;
- the problem recorder (`refused`) writes a row each time Discord refuses a
  module something, adding to a count instead of a new row per event.

The dashboard's Server health page, /debug and the optional daily alert read
from here. The table is created at startup (utils/storage.py), never on first
use: a CREATE inside another module's open write would wait on its own lock.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Iterable

from utils.db import connect

LOGGER = logging.getLogger(__name__)

LEVELS = ("broken", "warning", "tip")
LEVEL_ORDER = {level: index for index, level in enumerate(LEVELS)}
KEEP_DAYS = 30
FIXED_SHOWN_DAYS = 7

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS guild_problems (
    guild_id INTEGER NOT NULL,
    module TEXT NOT NULL,
    problem TEXT NOT NULL,
    target_id INTEGER NOT NULL DEFAULT 0,
    level TEXT NOT NULL,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL,
    fix TEXT NOT NULL DEFAULT '',
    count INTEGER NOT NULL DEFAULT 1,
    first_ts INTEGER NOT NULL,
    last_ts INTEGER NOT NULL,
    ignored INTEGER NOT NULL DEFAULT 0,
    fixed_ts INTEGER,
    alerted_ts INTEGER,
    PRIMARY KEY (guild_id, module, problem, target_id)
)
"""


def ensure_table(storage_path: Path) -> None:
    with connect(storage_path) as connection:
        connection.execute(CREATE_SQL)


def _key(finding: dict[str, Any]) -> tuple[str, str, int]:
    return finding["module"], finding["problem"], int(finding.get("target_id") or 0)


def record(storage_path: Path, guild_id: int, *, module: str, problem: str, target_id: int = 0, level: str = "broken",
           title: str, detail: str, fix: str = "", source: str = "recorded", now: int | None = None) -> None:
    """One more time this went wrong: a new row, or one more on its count.
    A row marked fixed comes back open."""
    now = int(now or time.time())
    with connect(storage_path) as connection:
        connection.execute(
            "INSERT INTO guild_problems (guild_id, module, problem, target_id, level, source, title, detail, fix, count, first_ts, last_ts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?) "
            "ON CONFLICT(guild_id, module, problem, target_id) DO UPDATE SET "
            "count = guild_problems.count + 1, last_ts = excluded.last_ts, level = excluded.level, title = excluded.title, "
            "detail = excluded.detail, fix = excluded.fix, "
            "source = CASE WHEN guild_problems.source = 'recorded' OR excluded.source = 'recorded' THEN 'recorded' ELSE 'scan' END, "
            "fixed_ts = NULL",
            (int(guild_id), module, problem, int(target_id or 0), level, source, title, detail, fix, now, now),
        )


def replace_scan(storage_path: Path, guild_id: int, findings: Iterable[dict[str, Any]], *, modules: Iterable[str] | None = None,
                 now: int | None = None) -> None:
    """Save what a scan found. Open rows the scan no longer finds (for the
    modules it covered) are marked fixed, recorded failures included: the
    setup that caused them is gone. A scan finding that matches an open
    recorded failure keeps the recorded row's count and level."""
    now = int(now or time.time())
    findings = list(findings)
    found = {_key(f) for f in findings}
    covered = set(modules) if modules is not None else None
    with connect(storage_path) as connection:
        open_rows = connection.execute(
            "SELECT module, problem, target_id, source FROM guild_problems WHERE guild_id = ? AND fixed_ts IS NULL", (int(guild_id),)
        ).fetchall()
        for row in open_rows:
            key = (row["module"], row["problem"], int(row["target_id"]))
            if key in found or (covered is not None and row["module"] not in covered):
                continue
            if row["source"] == "recorded" and not _scan_covers(row["problem"]):
                continue  # a failure the scan can't see (a refused DM, a hiccup): it clears by age, or by Check again
            connection.execute(
                "UPDATE guild_problems SET fixed_ts = ? WHERE guild_id = ? AND module = ? AND problem = ? AND target_id = ?",
                (now, int(guild_id), *key),
            )
        for finding in findings:
            module, problem, target_id = _key(finding)
            connection.execute(
                "INSERT INTO guild_problems (guild_id, module, problem, target_id, level, source, title, detail, fix, count, first_ts, last_ts) "
                "VALUES (?, ?, ?, ?, ?, 'scan', ?, ?, ?, 0, ?, ?) "
                "ON CONFLICT(guild_id, module, problem, target_id) DO UPDATE SET "
                "title = excluded.title, detail = excluded.detail, fix = excluded.fix, fixed_ts = NULL, "
                "level = CASE WHEN guild_problems.source = 'recorded' AND guild_problems.fixed_ts IS NULL THEN guild_problems.level ELSE excluded.level END, "
                "last_ts = CASE WHEN guild_problems.source = 'recorded' THEN guild_problems.last_ts ELSE excluded.last_ts END",
                (int(guild_id), module, problem, target_id, finding["level"], finding["title"], finding["detail"], finding.get("fix", ""), now, now),
            )


# Recorded problems the scan can also see (so a scan that no longer finds the
# cause marks them fixed). Others, like a DM a member blocked, clear by age.
SCAN_COVERS = {"cant_post", "cant_give_role", "channel_missing", "cant_delete", "cant_timeout", "cant_kick", "cant_ban",
               "cant_remove", "cant_create_room", "cant_move", "no_audit_log", "cant_escalate", "role_missing"}


def _scan_covers(problem: str) -> bool:
    return problem in SCAN_COVERS


def _shape(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["target_id"] = str(item["target_id"])
    item["guild_id"] = str(item["guild_id"])
    return item


def open_problems(storage_path: Path, guild_id: int, *, include_ignored: bool = False) -> list[dict[str, Any]]:
    """Open problems, worst first, then the newest."""
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT * FROM guild_problems WHERE guild_id = ? AND fixed_ts IS NULL" + ("" if include_ignored else " AND ignored = 0"),
            (int(guild_id),),
        ).fetchall()
    items = [_shape(r) for r in rows]
    items.sort(key=lambda p: (LEVEL_ORDER.get(p["level"], 9), -int(p["last_ts"])))
    return items


def ignored_problems(storage_path: Path, guild_id: int) -> list[dict[str, Any]]:
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT * FROM guild_problems WHERE guild_id = ? AND fixed_ts IS NULL AND ignored = 1 ORDER BY last_ts DESC", (int(guild_id),)
        ).fetchall()
    return [_shape(r) for r in rows]


def recently_fixed(storage_path: Path, guild_id: int, *, days: int = FIXED_SHOWN_DAYS, now: int | None = None) -> list[dict[str, Any]]:
    since = int(now or time.time()) - days * 86400
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT * FROM guild_problems WHERE guild_id = ? AND fixed_ts IS NOT NULL AND fixed_ts >= ? ORDER BY fixed_ts DESC LIMIT 20",
            (int(guild_id), since),
        ).fetchall()
    return [_shape(r) for r in rows]


def set_ignored(storage_path: Path, guild_id: int, module: str, problem: str, target_id: int, ignored: bool) -> bool:
    with connect(storage_path) as connection:
        cursor = connection.execute(
            "UPDATE guild_problems SET ignored = ? WHERE guild_id = ? AND module = ? AND problem = ? AND target_id = ?",
            (1 if ignored else 0, int(guild_id), module, problem, int(target_id or 0)),
        )
        return cursor.rowcount > 0


def broken_counts(storage_path: Path, guild_ids: Iterable[int]) -> dict[int, int]:
    """Open, not ignored, Broken problems per server, for server cards."""
    ids = [int(g) for g in guild_ids]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    with connect(storage_path) as connection:
        rows = connection.execute(
            f"SELECT guild_id, COUNT(*) AS n FROM guild_problems WHERE guild_id IN ({marks}) AND fixed_ts IS NULL AND ignored = 0 "
            "AND level = 'broken' GROUP BY guild_id", ids,
        ).fetchall()
    return {int(r["guild_id"]): int(r["n"]) for r in rows}


def summary(storage_path: Path, *, since: int | None = None) -> dict[str, Any]:
    """Across all servers, for the bot owner: open Broken problems per module,
    and servers whose recorded failures started since `since`."""
    with connect(storage_path) as connection:
        open_rows = connection.execute(
            "SELECT module, COUNT(DISTINCT guild_id) AS servers, COUNT(*) AS problems FROM guild_problems "
            "WHERE fixed_ts IS NULL AND ignored = 0 AND level = 'broken' GROUP BY module ORDER BY servers DESC"
        ).fetchall()
        new_rows = []
        if since is not None:
            new_rows = connection.execute(
                "SELECT module, COUNT(DISTINCT guild_id) AS servers FROM guild_problems "
                "WHERE source = 'recorded' AND level = 'broken' AND first_ts >= ? GROUP BY module ORDER BY servers DESC", (int(since),)
            ).fetchall()
        servers = connection.execute(
            "SELECT COUNT(DISTINCT guild_id) FROM guild_problems WHERE fixed_ts IS NULL AND ignored = 0 AND level = 'broken'"
        ).fetchone()[0]
    return {
        "modules": [dict(r) for r in open_rows],
        "new": [dict(r) for r in new_rows],
        "servers_with_broken": int(servers or 0),
    }


def per_guild_counts(storage_path: Path) -> dict[str, dict[str, int]]:
    """{guild_id: {"broken": n, "warning": n, "tip": n}} for open, not ignored problems."""
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT guild_id, level, COUNT(*) AS n FROM guild_problems WHERE fixed_ts IS NULL AND ignored = 0 GROUP BY guild_id, level"
        ).fetchall()
    counts: dict[str, dict[str, int]] = {}
    for row in rows:
        counts.setdefault(str(row["guild_id"]), {level: 0 for level in LEVELS})[row["level"]] = int(row["n"])
    return counts


def new_broken_since_alert(storage_path: Path, guild_id: int) -> list[dict[str, Any]]:
    """Open Broken problems not yet sent in a daily alert."""
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT * FROM guild_problems WHERE guild_id = ? AND fixed_ts IS NULL AND ignored = 0 AND level = 'broken' AND alerted_ts IS NULL "
            "ORDER BY last_ts DESC", (int(guild_id),)
        ).fetchall()
    return [_shape(r) for r in rows]


def mark_alerted(storage_path: Path, guild_id: int, problems: Iterable[dict[str, Any]], *, now: int | None = None) -> None:
    now = int(now or time.time())
    with connect(storage_path) as connection:
        connection.executemany(
            "UPDATE guild_problems SET alerted_ts = ? WHERE guild_id = ? AND module = ? AND problem = ? AND target_id = ?",
            [(now, int(guild_id), p["module"], p["problem"], int(p["target_id"])) for p in problems],
        )


def guilds_with_new_broken(storage_path: Path) -> list[int]:
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT DISTINCT guild_id FROM guild_problems WHERE fixed_ts IS NULL AND ignored = 0 AND level = 'broken' AND alerted_ts IS NULL"
        ).fetchall()
    return [int(r["guild_id"]) for r in rows]


def prune(storage_path: Path, *, now: int | None = None) -> int:
    """Drop rows not seen for KEEP_DAYS, and fixed rows past FIXED_SHOWN_DAYS.
    A recorded failure the scan can't see clears this way too."""
    now = int(now or time.time())
    with connect(storage_path) as connection:
        cursor = connection.execute(
            "DELETE FROM guild_problems WHERE (fixed_ts IS NULL AND last_ts < ?) OR (fixed_ts IS NOT NULL AND fixed_ts < ?)",
            (now - KEEP_DAYS * 86400, now - FIXED_SHOWN_DAYS * 86400),
        )
        return cursor.rowcount


def refused(bot: Any, guild: Any, module: str, problem: str, target: Any = None, *, needs: tuple[str, ...] = (),
            title: str | None = None, level: str = "broken") -> None:
    """Note that Discord refused `module` something, with the cause worked
    out from the bot's permissions in `target` (a channel) or about it (a role).
    Never raises: the recorder must not break the module that called it."""
    try:
        storage = getattr(bot, "storage_path", None)
        if storage is None or guild is None:
            return
        from utils import health_checks

        finding = health_checks.describe_refusal(guild, module, problem, target, needs=needs, title=title, level=level)
        record(storage, guild.id, **finding)
    except Exception:  # noqa: BLE001 - recording a problem must never become one
        LOGGER.debug("Could not record a %s problem for %s in guild %s", problem, module, getattr(guild, "id", "?"), exc_info=True)
