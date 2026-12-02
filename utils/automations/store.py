"""Saved automations and their run log, in the bot's settings database.

The engine never reads the database on the hot path: `index()` keeps every
active automation in memory, grouped by server and trigger, and is dropped
whenever something is saved, switched or paused.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from utils.automations import model
from utils.db import connect

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS automations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    rule TEXT NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER NOT NULL,
    updated_by INTEGER NOT NULL,
    paused_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS automations_guild ON automations (guild_id);
CREATE TABLE IF NOT EXISTS automation_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    automation_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    at TEXT NOT NULL,
    status TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS automation_runs_by_automation ON automation_runs (automation_id, id);
"""

_ready: set[str] = set()
_index: dict[str, dict[int, dict[str, list[dict[str, Any]]]]] = {}


class AutomationError(ValueError):
    """Raised with a message that is safe to show."""


def clear_cache() -> None:
    _ready.clear()
    _index.clear()


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def ensure_tables(storage_path: Path) -> None:
    key = str(storage_path)
    if key in _ready:
        return
    with connect(storage_path) as connection:
        connection.executescript(CREATE_SQL)
    _ready.add(key)


def _entry(row) -> dict[str, Any]:
    entry = dict(row)
    try:
        entry["rule"] = json.loads(entry["rule"])
    except ValueError:
        entry["rule"] = {}
    entry["enabled"] = bool(entry["enabled"])
    entry["active"] = entry["enabled"] and not entry["paused_reason"]
    return entry


def _drop_index(storage_path: Path) -> None:
    _index.pop(str(storage_path), None)


def index(storage_path: Path) -> dict[int, dict[str, list[dict[str, Any]]]]:
    """guild ID -> trigger type -> active automations. Kept in memory."""
    key = str(storage_path)
    cached = _index.get(key)
    if cached is not None:
        return cached
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute("SELECT * FROM automations WHERE enabled = 1 AND paused_reason = '' ORDER BY id").fetchall()
    built: dict[int, dict[str, list[dict[str, Any]]]] = {}
    for row in rows:
        entry = _entry(row)
        trigger = entry["rule"].get("trigger", {}).get("type")
        if trigger:
            built.setdefault(int(entry["guild_id"]), {}).setdefault(trigger, []).append(entry)
    _index[key] = built
    return built


def listening(storage_path: Path, guild_id: int, trigger: str) -> list[dict[str, Any]]:
    """Active automations of one server for one trigger: a dictionary lookup."""
    return index(storage_path).get(int(guild_id), {}).get(trigger, [])


def listening_anywhere(storage_path: Path, trigger: str) -> bool:
    return any(trigger in triggers for triggers in index(storage_path).values())


def list_for_guild(storage_path: Path, guild_id: int) -> list[dict[str, Any]]:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute("SELECT * FROM automations WHERE guild_id = ? ORDER BY name COLLATE NOCASE", (int(guild_id),)).fetchall()
    return [_entry(row) for row in rows]


def get(storage_path: Path, guild_id: int, automation_id: int) -> dict[str, Any] | None:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        row = connection.execute("SELECT * FROM automations WHERE id = ? AND guild_id = ?", (int(automation_id), int(guild_id))).fetchone()
    return _entry(row) if row else None


def find(storage_path: Path, guild_id: int, name: str) -> dict[str, Any] | None:
    """By name (any case), or by number."""
    text = str(name).strip().lstrip("#")
    for entry in list_for_guild(storage_path, guild_id):
        if entry["name"].lower() == text.lower() or str(entry["id"]) == text:
            return entry
    return None


def clean_name(name: Any) -> str:
    text = " ".join(str(name or "").split())
    if not text:
        raise AutomationError("Give the automation a name.")
    limit = model.LIMITS["name_length"]
    if len(text) > limit:
        raise AutomationError(f"Names can be up to {limit} characters.")
    return text


def save(storage_path: Path, guild_id: int, name: Any, rule: Any, user_id: int, automation_id: int | None = None,
         *, enabled: bool | None = None) -> dict[str, Any]:
    """Create (no automation_id) or replace one. Validates the rule; raises
    model.RuleError or AutomationError. Permission checks are the caller's
    (utils/automations/access.py), since they need the live server."""
    name = clean_name(name)
    cleaned = model.validate_rule(rule)
    ensure_tables(storage_path)
    now = _iso(datetime.now(timezone.utc))
    with connect(storage_path) as connection:
        clash = connection.execute(
            "SELECT id FROM automations WHERE guild_id = ? AND name = ? COLLATE NOCASE AND id != ?",
            (int(guild_id), name, int(automation_id or 0)),
        ).fetchone()
        if clash:
            raise AutomationError(f"There is already an automation called \"{name}\".")
        if automation_id is None:
            count = connection.execute("SELECT COUNT(*) FROM automations WHERE guild_id = ?", (int(guild_id),)).fetchone()[0]
            limit = model.LIMITS["automations_per_guild"]
            if count >= limit:
                raise AutomationError(f"This server already has {limit} automations. Delete one first.")
            cursor = connection.execute(
                "INSERT INTO automations (guild_id, name, enabled, rule, schema_version, created_by, updated_by, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (int(guild_id), name, 1 if enabled is None else int(bool(enabled)), json.dumps(cleaned), model.SCHEMA_VERSION,
                 int(user_id), int(user_id), now, now),
            )
            automation_id = int(cursor.lastrowid)
        else:
            row = connection.execute("SELECT id FROM automations WHERE id = ? AND guild_id = ?", (int(automation_id), int(guild_id))).fetchone()
            if row is None:
                raise AutomationError("That automation no longer exists.")
            # Saving again is how a paused automation is fixed, so it clears the pause.
            connection.execute(
                "UPDATE automations SET name = ?, rule = ?, schema_version = ?, updated_by = ?, updated_at = ?, paused_reason = ''"
                + (", enabled = ?" if enabled is not None else "") + " WHERE id = ?",
                (name, json.dumps(cleaned), model.SCHEMA_VERSION, int(user_id), now, *((int(bool(enabled)),) if enabled is not None else ()), int(automation_id)),
            )
    _drop_index(storage_path)
    return get(storage_path, guild_id, automation_id)


def delete(storage_path: Path, guild_id: int, automation_id: int) -> dict[str, Any] | None:
    entry = get(storage_path, guild_id, automation_id)
    if entry is None:
        return None
    with connect(storage_path) as connection:
        connection.execute("DELETE FROM automations WHERE id = ?", (int(automation_id),))
        connection.execute("DELETE FROM automation_runs WHERE automation_id = ?", (int(automation_id),))
    _drop_index(storage_path)
    return entry


def set_enabled(storage_path: Path, guild_id: int, automation_id: int, enabled: bool) -> dict[str, Any] | None:
    """Switch on or off. Switching on also clears a pause."""
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        cursor = connection.execute(
            "UPDATE automations SET enabled = ?" + (", paused_reason = ''" if enabled else "") + " WHERE id = ? AND guild_id = ?",
            (int(bool(enabled)), int(automation_id), int(guild_id)),
        )
    _drop_index(storage_path)
    return get(storage_path, guild_id, automation_id) if cursor.rowcount else None


def pause(storage_path: Path, automation_id: int, reason: str) -> None:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        connection.execute("UPDATE automations SET paused_reason = ? WHERE id = ?", (reason[:300] or "Paused", int(automation_id)))
    _drop_index(storage_path)


def log_run(storage_path: Path, automation: dict[str, Any], status: str, trigger: str, detail: dict[str, Any],
            now: datetime | None = None) -> None:
    """Add a run to the log and keep only the newest ones."""
    ensure_tables(storage_path)
    keep = model.LIMITS["log_per_automation"]
    with connect(storage_path) as connection:
        cursor = connection.execute(
            "INSERT INTO automation_runs (automation_id, guild_id, at, status, trigger, detail) VALUES (?, ?, ?, ?, ?, ?)",
            (int(automation["id"]), int(automation["guild_id"]), _iso(now or datetime.now(timezone.utc)), status, trigger[:300],
             json.dumps(detail)[:20000]),
        )
        if cursor.lastrowid % 20 == 0 or keep < 20:  # trimming every run would be wasted work
            connection.execute(
                "DELETE FROM automation_runs WHERE automation_id = ? AND id NOT IN"
                " (SELECT id FROM automation_runs WHERE automation_id = ? ORDER BY id DESC LIMIT ?)",
                (int(automation["id"]), int(automation["id"]), keep),
            )


def runs(storage_path: Path, guild_id: int, automation_id: int, limit: int = 100) -> list[dict[str, Any]]:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT * FROM automation_runs WHERE automation_id = ? AND guild_id = ? ORDER BY id DESC LIMIT ?",
            (int(automation_id), int(guild_id), min(int(limit), model.LIMITS["log_per_automation"])),
        ).fetchall()
    result = []
    for row in rows:
        entry = dict(row)
        try:
            entry["detail"] = json.loads(entry["detail"])
        except ValueError:
            entry["detail"] = {}
        result.append(entry)
    return result


def run_stats(storage_path: Path, guild_id: int, now: datetime | None = None) -> dict[int, dict[str, Any]]:
    """automation ID -> {"last": time of the last run, "today": runs in the last 24 hours, "failed": failures among them}."""
    ensure_tables(storage_path)
    since = _iso((now or datetime.now(timezone.utc)) - timedelta(days=1))
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT automation_id, MAX(at) AS last, SUM(at >= ?) AS today, SUM(at >= ? AND status = 'failed') AS failed"
            " FROM automation_runs WHERE guild_id = ? GROUP BY automation_id",
            (since, since, int(guild_id)),
        ).fetchall()
    return {int(row["automation_id"]): {"last": row["last"], "today": int(row["today"] or 0), "failed": int(row["failed"] or 0)} for row in rows}
