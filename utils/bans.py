"""Servers and people the bot's owner has banned from using the bot.

Two kinds (owner decisions 2026-12-03):
- "server": the bot leaves that server, and leaves again whenever it is added back.
  The server's data is kept, so lifting the ban gives everything back.
- "user": a person is banned everywhere. Every server they own (now or later) is
  left as above, and the bot ignores them in every server, in DMs, in the
  user-installed app and on the website.

Bans are checked on every interaction, so they are read once into memory and
the cache is refreshed whenever this module changes them. Nothing else may
write the table.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from utils.db import connect

LOGGER = logging.getLogger(__name__)

KINDS = ("server", "user")
SOURCES = ("owner", "content_filter")
REASON_LENGTH = 500

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS bot_bans (
    kind TEXT NOT NULL,
    target_id INTEGER NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'owner',
    created_by INTEGER,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (kind, target_id)
)
"""

# storage path -> {(kind, id): row}
_cache: dict[str, dict[tuple[str, int], dict[str, Any]]] = {}


class BanError(ValueError):
    """Raised with a message that is safe to show."""


def ensure_table(storage_path: Path) -> None:
    with connect(storage_path) as connection:
        connection.execute(CREATE_SQL)


def _load(storage_path: Path) -> dict[tuple[str, int], dict[str, Any]]:
    key = str(storage_path)
    if key not in _cache:
        ensure_table(storage_path)
        with connect(storage_path) as connection:
            rows = [dict(row) for row in connection.execute("SELECT * FROM bot_bans")]
        _cache[key] = {(row["kind"], int(row["target_id"])): row for row in rows}
    return _cache[key]


def clear_cache() -> None:
    _cache.clear()


def _id(value: Any) -> int:
    text = str(value).strip()
    if not text.isdigit() or not 15 <= len(text) <= 21:
        raise BanError("A Discord ID is a long number. Right-click the server or person and choose Copy ID.")
    return int(text)


def ban(storage_path: Path, kind: str, target_id: Any, *, reason: str = "", name: str = "", created_by: int | None = None,
        source: str = "owner", protected: set[int] | frozenset[int] = frozenset()) -> dict[str, Any]:
    """Ban a server or a person (or update the reason of an existing ban).
    `protected` are IDs that can never be banned: the bot's owner and the bot."""
    if kind not in KINDS:
        raise BanError("Ban a server or a user.")
    if source not in SOURCES:
        raise BanError("Unknown ban source.")
    target = _id(target_id)
    if target in protected:
        raise BanError("That one can't be banned.")
    row = {"kind": kind, "target_id": target, "name": str(name or "")[:100], "reason": str(reason or "").strip()[:REASON_LENGTH],
           "source": source, "created_by": created_by, "created_at": int(time.time())}
    _load(storage_path)
    with connect(storage_path) as connection:
        connection.execute(
            "INSERT INTO bot_bans (kind, target_id, name, reason, source, created_by, created_at) VALUES (:kind, :target_id, :name, :reason, :source, :created_by, :created_at) "
            "ON CONFLICT(kind, target_id) DO UPDATE SET reason = excluded.reason, name = CASE WHEN excluded.name != '' THEN excluded.name ELSE bot_bans.name END, "
            # the owner banning again makes it the owner's ban (audit 5, F-229)
            "source = CASE WHEN excluded.source = 'owner' THEN 'owner' ELSE bot_bans.source END, "
            "created_by = CASE WHEN excluded.source = 'owner' THEN excluded.created_by ELSE bot_bans.created_by END",
            row,
        )
        stored = dict(connection.execute("SELECT * FROM bot_bans WHERE kind = ? AND target_id = ?", (kind, target)).fetchone())
    _cache[str(storage_path)][(kind, target)] = stored
    return stored


def lift(storage_path: Path, kind: str, target_id: Any) -> dict[str, Any] | None:
    """Lift a ban; returns what it was, or None if there was none."""
    target = _id(target_id)
    found = _load(storage_path).get((kind, target))
    if found is None:
        return None
    with connect(storage_path) as connection:
        connection.execute("DELETE FROM bot_bans WHERE kind = ? AND target_id = ?", (kind, target))
    _cache[str(storage_path)].pop((kind, target), None)
    from utils import departures  # imports this module

    try:  # servers left because of it start the usual grace period now
        departures.ban_lifted(storage_path, kind, target)
    except Exception:  # noqa: BLE001 - the ban is lifted all the same
        LOGGER.exception("Could not start the grace period of servers left because of %s ban %s", kind, target)
    return found


def all_bans(storage_path: Path) -> list[dict[str, Any]]:
    """Every ban, newest first."""
    return sorted((dict(row) for row in _load(storage_path).values()), key=lambda row: row["created_at"], reverse=True)


def user_ban(storage_path: Path, user_id: Any) -> dict[str, Any] | None:
    try:
        return _load(storage_path).get(("user", int(user_id)))
    except (TypeError, ValueError):
        return None


def server_ban(storage_path: Path, guild_id: Any, owner_id: Any = None) -> dict[str, Any] | None:
    """The ban that keeps the bot out of a server: its own, or its owner's."""
    bans = _load(storage_path)
    try:
        found = bans.get(("server", int(guild_id)))
    except (TypeError, ValueError):
        found = None
    if found is None and owner_id is not None:
        found = user_ban(storage_path, owner_id)
    return found


def banned_user_ids(storage_path: Path) -> list[str]:
    """For the panel: people who may not sign in."""
    return [str(target) for kind, target in _load(storage_path) if kind == "user"]
