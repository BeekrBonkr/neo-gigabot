"""What the owner sets for one server or one member from the owner panel (owner's tier controls, 2026-12-08).

- A tier grant (a "comp"): a server tier until a date, or forever. It lives only in this bot's own database and never
  creates anything on Discord. Shown to the server as "Pro (from the developer)" (owner's answer, 2026-12-08).
- A member playlist tier grant, the same way, for one member's playlist limits.
- A block on the bot's custom look in one server (for bad pictures): the look is taken off and can't be set again.
- A block on one user's votes: their votes are refused.

Every change is written to the website's owner audit log by the website.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from utils.db import connect

TIERS = ("plus", "pro", "ultimate")
MEMBER_TIERS = ("plus", "pro", "ultimate")
MAX_NOTE = 200

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS owner_tier_grants (guild_id INTEGER PRIMARY KEY, tier TEXT NOT NULL, until INTEGER, "
    "note TEXT NOT NULL DEFAULT '', granted_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS owner_member_grants (user_id INTEGER PRIMARY KEY, tier TEXT NOT NULL, until INTEGER, "
    "note TEXT NOT NULL DEFAULT '', granted_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS vote_blocks (user_id INTEGER PRIMARY KEY, reason TEXT NOT NULL DEFAULT '', blocked_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS look_blocks (guild_id INTEGER PRIMARY KEY, reason TEXT NOT NULL DEFAULT '', blocked_at INTEGER NOT NULL)",
)
_ready: set[str] = set()


class GrantError(ValueError):
    pass


def ensure(storage_path: Path) -> None:
    key = str(storage_path)
    if key in _ready:
        return
    with connect(storage_path) as connection:
        for sql in SCHEMA:
            connection.execute(sql)
    _ready.add(key)


def _now(now: float | None) -> int:
    return int(now if now is not None else time.time())


def _until(until: Any, now: int) -> int | None:
    if until in (None, "", 0):
        return None
    try:
        value = int(until)
    except (TypeError, ValueError):
        raise GrantError("The end date could not be read.") from None
    if value <= now:
        raise GrantError("The end date has to be in the future.")
    return value


# ---------- server tier grants ----------

def grant(storage_path: Path, guild_id: int, tier: str, until: Any = None, note: str = "", now: float | None = None) -> dict[str, Any]:
    current = _now(now)
    if tier not in TIERS:
        raise GrantError("Pick Plus, Pro or Ultimate.")
    ends = _until(until, current)
    ensure(storage_path)
    with connect(storage_path) as connection:
        connection.execute(
            "INSERT INTO owner_tier_grants (guild_id, tier, until, note, granted_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(guild_id) DO UPDATE "
            "SET tier = excluded.tier, until = excluded.until, note = excluded.note, granted_at = excluded.granted_at",
            (int(guild_id), tier, ends, str(note or "").strip()[:MAX_NOTE], current))
    return granted(storage_path, guild_id, current) or {}


def revoke(storage_path: Path, guild_id: int) -> bool:
    ensure(storage_path)
    with connect(storage_path) as connection:
        return connection.execute("DELETE FROM owner_tier_grants WHERE guild_id = ?", (int(guild_id),)).rowcount > 0


def granted(storage_path: Path | None, guild_id: int, now: float | None = None) -> dict[str, Any] | None:
    """The server's running grant: {"tier", "until", "note", "granted_at"}, or None (none, or it ended)."""
    if storage_path is None:
        return None
    ensure(storage_path)
    with connect(storage_path) as connection:
        row = connection.execute("SELECT tier, until, note, granted_at FROM owner_tier_grants WHERE guild_id = ?", (int(guild_id),)).fetchone()
    if row is None or (row["until"] is not None and int(row["until"]) <= _now(now)):
        return None
    return dict(row)


# ---------- member playlist tier grants ----------

def grant_member(storage_path: Path, user_id: int, tier: str, until: Any = None, note: str = "", now: float | None = None) -> dict[str, Any]:
    current = _now(now)
    if tier not in MEMBER_TIERS:
        raise GrantError("Pick Plus, Pro or Ultimate playlists.")
    ends = _until(until, current)
    ensure(storage_path)
    with connect(storage_path) as connection:
        connection.execute(
            "INSERT INTO owner_member_grants (user_id, tier, until, note, granted_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE "
            "SET tier = excluded.tier, until = excluded.until, note = excluded.note, granted_at = excluded.granted_at",
            (int(user_id), tier, ends, str(note or "").strip()[:MAX_NOTE], current))
    return member_granted(storage_path, user_id, current) or {}


def revoke_member(storage_path: Path, user_id: int) -> bool:
    ensure(storage_path)
    with connect(storage_path) as connection:
        return connection.execute("DELETE FROM owner_member_grants WHERE user_id = ?", (int(user_id),)).rowcount > 0


def member_granted(storage_path: Path | None, user_id: int, now: float | None = None) -> dict[str, Any] | None:
    if storage_path is None:
        return None
    ensure(storage_path)
    with connect(storage_path) as connection:
        row = connection.execute("SELECT tier, until, note, granted_at FROM owner_member_grants WHERE user_id = ?", (int(user_id),)).fetchone()
    if row is None or (row["until"] is not None and int(row["until"]) <= _now(now)):
        return None
    return dict(row)


# ---------- blocks ----------

def _block(storage_path: Path, table: str, column: str, target: int, on: bool, reason: str, now: float | None) -> None:
    ensure(storage_path)
    with connect(storage_path) as connection:
        if on:
            connection.execute(f"INSERT INTO {table} ({column}, reason, blocked_at) VALUES (?, ?, ?) ON CONFLICT({column}) DO UPDATE "
                               "SET reason = excluded.reason", (int(target), str(reason or "").strip()[:MAX_NOTE], _now(now)))
        else:
            connection.execute(f"DELETE FROM {table} WHERE {column} = ?", (int(target),))


def _blocked(storage_path: Path | None, table: str, column: str, target: int) -> dict[str, Any] | None:
    if storage_path is None:
        return None
    ensure(storage_path)
    with connect(storage_path) as connection:
        row = connection.execute(f"SELECT reason, blocked_at FROM {table} WHERE {column} = ?", (int(target),)).fetchone()
    return dict(row) if row else None


def block_look(storage_path: Path, guild_id: int, on: bool, reason: str = "", now: float | None = None) -> None:
    _block(storage_path, "look_blocks", "guild_id", guild_id, on, reason, now)


def look_blocked(storage_path: Path | None, guild_id: int) -> dict[str, Any] | None:
    return _blocked(storage_path, "look_blocks", "guild_id", guild_id)


def block_votes(storage_path: Path, user_id: int, on: bool, reason: str = "", now: float | None = None) -> None:
    _block(storage_path, "vote_blocks", "user_id", user_id, on, reason, now)


def votes_blocked(storage_path: Path | None, user_id: int) -> dict[str, Any] | None:
    return _blocked(storage_path, "vote_blocks", "user_id", user_id)
