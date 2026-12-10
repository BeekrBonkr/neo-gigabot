"""Members a server's scam rules caught, kept for a month so other servers
can be told.

This is information for moderators and nothing more: the bot never acts on a
flag. Most accounts that post scams are real people's accounts that were
hacked, and their owners get them back, which is why a flag expires and why
nobody is banned on the strength of one.

A flag is only ever written by the bot's own rules (a known scam link, a
known scam message, the same message in several channels, a honeypot), never
by a person, so a server cannot flag someone it dislikes. Only servers that
turned scam account alerts on write flags or are told about them.

Stored in storage/scam.db: who, in which server, by which rule, and when.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from utils.scamlinks import _connect as _connect_db

KEEP_SECONDS = 30 * 86400           # how long a flag counts
ALERT_EVERY_SECONDS = 86400         # a server hears about the same member at most this often

SOURCE_LABELS = {
    "scam": "posting a known scam link",
    "scampost": "posting a known scam message",
    "crosspost": "posting the same message in several channels",
    "honeypot": "posting in a honeypot channel",
}

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS scam_flags (
    user_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    flagged_at REAL NOT NULL,
    PRIMARY KEY (user_id, guild_id)
);
CREATE TABLE IF NOT EXISTS scam_alerts (
    user_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    alerted_at REAL NOT NULL,
    PRIMARY KEY (user_id, guild_id)
);
"""


def _connect(storage_path: Path):
    connection = _connect_db(storage_path)
    connection.executescript(CREATE_SQL)
    return connection


def flag(storage_path: Path, user_id: int, guild_id: int, source: str, *, now: float | None = None) -> None:
    """A server's rule caught this member. One flag per server; the newest wins."""
    connection = _connect(storage_path)
    try:
        with connection:
            connection.execute("INSERT OR REPLACE INTO scam_flags (user_id, guild_id, source, flagged_at) VALUES (?, ?, ?, ?)",
                               (user_id, guild_id, source, time.time() if now is None else now))
    finally:
        connection.close()


def flags_elsewhere(storage_path: Path, user_id: int, guild_id: int, *, now: float | None = None) -> list[dict[str, Any]]:
    """This member's flags from other servers that still count, newest first."""
    cutoff = (time.time() if now is None else now) - KEEP_SECONDS
    connection = _connect(storage_path)
    try:
        rows = connection.execute("SELECT guild_id, source, flagged_at FROM scam_flags WHERE user_id = ? AND guild_id != ? AND flagged_at > ? "
                                  "ORDER BY flagged_at DESC", (user_id, guild_id, cutoff)).fetchall()
    finally:
        connection.close()
    return [dict(row) for row in rows]


def claim_alert(storage_path: Path, user_id: int, guild_id: int, *, now: float | None = None) -> bool:
    """True if this server may be told about this member now, and notes that
    it was; False if it already heard within the last day."""
    now = time.time() if now is None else now
    connection = _connect(storage_path)
    try:
        with connection:
            row = connection.execute("SELECT alerted_at FROM scam_alerts WHERE user_id = ? AND guild_id = ?", (user_id, guild_id)).fetchone()
            if row is not None and now - row["alerted_at"] < ALERT_EVERY_SECONDS:
                return False
            connection.execute("INSERT OR REPLACE INTO scam_alerts (user_id, guild_id, alerted_at) VALUES (?, ?, ?)", (user_id, guild_id, now))
    finally:
        connection.close()
    return True


def flags_of(storage_path: Path, user_id: int) -> list[dict[str, Any]]:
    """Everything stored about one member, for the owner."""
    connection = _connect(storage_path)
    try:
        rows = connection.execute("SELECT guild_id, source, flagged_at FROM scam_flags WHERE user_id = ? ORDER BY flagged_at DESC", (user_id,)).fetchall()
    finally:
        connection.close()
    return [dict(row) for row in rows]


def forget(storage_path: Path, user_id: int) -> int:
    """Erase everything stored about one member. Returns how many flags went."""
    connection = _connect(storage_path)
    try:
        with connection:
            removed = connection.execute("DELETE FROM scam_flags WHERE user_id = ?", (user_id,)).rowcount
            connection.execute("DELETE FROM scam_alerts WHERE user_id = ?", (user_id,))
    finally:
        connection.close()
    return removed


def prune(storage_path: Path, *, now: float | None = None) -> int:
    """Erase flags that no longer count."""
    now = time.time() if now is None else now
    connection = _connect(storage_path)
    try:
        with connection:
            removed = connection.execute("DELETE FROM scam_flags WHERE flagged_at <= ?", (now - KEEP_SECONDS,)).rowcount
            connection.execute("DELETE FROM scam_alerts WHERE alerted_at <= ?", (now - KEEP_SECONDS,))
    finally:
        connection.close()
    return removed
