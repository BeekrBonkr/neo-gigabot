"""How often each module actually does something, per server per day.

For the operator's Feature usage page in the owner panel (owner, 2026-12-06):
welcomes posted, automod actions, starboard posts, tickets opened, forms sent,
automation runs and so on. Only counts: no member, message or channel is kept.

bump() only adds to a counter in memory; the counters are written in one
transaction at most once a minute (and by flush(), on shutdown), so a busy
server costs no extra database writes per event. Rows older than KEEP_DAYS are
dropped when the counters are written.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from utils.db import connect

LOGGER = logging.getLogger(__name__)
FLUSH_EVERY = 60
KEEP_DAYS = 400

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS usage_counts (
    day TEXT NOT NULL,           -- YYYY-MM-DD, UTC
    guild_id INTEGER NOT NULL,
    module TEXT NOT NULL,
    event TEXT NOT NULL,
    n INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, guild_id, module, event)
);
"""

_pending: dict[str, dict[tuple[str, int, str, str], int]] = {}   # storage path -> counters not written yet
_lock = threading.Lock()
_last_flush = time.monotonic()
_ready: set[str] = set()


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def ensure_table(storage_path: Path) -> None:
    key = str(storage_path)
    if key in _ready:
        return
    with connect(storage_path) as connection:
        connection.executescript(CREATE_SQL)
    _ready.add(key)


def bump(storage_path: Path | None, guild_id: int | None, module: str, event: str = "", n: int = 1) -> None:
    """Count one thing a module did in a server. Never raises."""
    if storage_path is None or not guild_id or not module:
        return
    try:
        with _lock:
            key = (_today(), int(guild_id), str(module)[:40], str(event or "")[:40])
            counters = _pending.setdefault(str(storage_path), {})
            counters[key] = counters.get(key, 0) + n
            due = time.monotonic() - _last_flush >= FLUSH_EVERY
        if due:
            flush(storage_path)
    except Exception:  # noqa: BLE001 - counting must never break a feature
        LOGGER.warning("Could not count usage for %s/%s", module, event, exc_info=True)


def flush_due() -> int:
    """Write what is pending once FLUSH_EVERY has passed, without waiting for the
    next count. The bot calls it every minute (audit 5, F-247)."""
    with _lock:
        due = bool(_pending) and time.monotonic() - _last_flush >= FLUSH_EVERY
    return flush() if due else 0


def flush(storage_path: Path | None = None) -> int:
    """Write the pending counters (of one storage, or of all). Returns how many rows changed."""
    global _last_flush
    with _lock:
        paths = [str(storage_path)] if storage_path is not None else list(_pending)
        batches = [(Path(p), list(_pending.pop(p, {}).items())) for p in paths]
        _last_flush = time.monotonic()
    return sum(_write(path, items) for path, items in batches if items)


def _write(path: Path, items: list[tuple[tuple[str, int, str, str], int]]) -> int:
    try:
        ensure_table(path)
        with connect(path) as connection:
            connection.executemany(
                "INSERT INTO usage_counts (day, guild_id, module, event, n) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(day, guild_id, module, event) DO UPDATE SET n = n + excluded.n",
                [(*key, n) for key, n in items])
            cutoff = datetime.fromtimestamp(time.time() - KEEP_DAYS * 86400, timezone.utc).strftime("%Y-%m-%d")
            connection.execute("DELETE FROM usage_counts WHERE day < ?", (cutoff,))
        return len(items)
    except Exception:  # noqa: BLE001
        LOGGER.warning("Could not write usage counts", exc_info=True)
        with _lock:  # keep them for the next try
            counters = _pending.setdefault(str(path), {})
            for key, n in items:
                counters[key] = counters.get(key, 0) + n
        return 0
