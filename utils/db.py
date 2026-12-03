from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

LOGGER = logging.getLogger(__name__)

DB_FILENAME = "settings.db"
BACKUP_DIR_NAME = "backups"
BACKUP_FILENAME_FORMAT = "settings-%Y%m%d-%H%M%S.db"  # scam.db snapshots: scam-...
DEFAULT_BACKUPS_KEPT = 14

# Generous busy timeout so concurrent writers (e.g. a burst of playlist edits)
# wait for each other instead of immediately raising "database is locked".
BUSY_TIMEOUT_SECONDS = 10.0


def db_path(storage_path: Path) -> Path:
    return storage_path / DB_FILENAME


def load_json(payload: Any, default: Any, *, what: str = "a stored value") -> Any:
    """Parse a JSON column. A damaged value is logged and replaced by
    `default` (also when it parses to the wrong type), so one bad row cannot
    stop the bot from starting or a page from loading."""
    try:
        loaded = json.loads(payload)
    except (TypeError, ValueError):
        LOGGER.error("Skipped %s that is not valid JSON", what)
        return default
    if not isinstance(loaded, type(default)):
        LOGGER.error("Skipped %s that is not a %s", what, type(default).__name__)
        return default
    return loaded


def connect(storage_path: Path) -> sqlite3.Connection:
    path = db_path(storage_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS)
    connection.row_factory = sqlite3.Row
    # WAL keeps reads from ever blocking on a held write lock (and vice versa).
    # All bot access is serial on the event loop, so the only lock contention
    # comes from another process touching the live DB (sqlite3 CLI, backups) -
    # under the default rollback journal that could stall the loop, and thus
    # the whole bot, for the full busy timeout. NORMAL synchronous is the
    # standard WAL pairing (a power cut can drop the last commits, never
    # corrupt). If in-process writes ever move to worker threads, this also
    # keeps them from blocking event-loop reads.
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    return connection


# The databases that get snapshots: settings.db (everything per server) and
# scam.db (scam domains, shared fingerprints, flags). Daily automatic snapshots
# come from cogs/upkeep.py; /owner backup takes one on demand.
BACKED_UP = {"settings": DB_FILENAME, "scam": "scam.db"}
PRE_RESTORE_PREFIX = "pre-restore-"
SNAPSHOT_PATTERN = re.compile(r"^(?:pre-restore-)?(settings|scam)-(\d{8}-\d{6})\.db$")
PRE_RESTORE_KEPT = 3


def _snapshot(source_path: Path, dest_path: Path) -> None:
    """Copy one SQLite file with the online backup API (a consistent copy even
    while the bot writes to it, unlike cp), readable by the owner only."""
    source = sqlite3.connect(source_path, timeout=BUSY_TIMEOUT_SECONDS)
    try:
        dest = sqlite3.connect(dest_path)
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()
    os.chmod(dest_path, 0o600)  # same posture as the live DB


def _prune(backups_dir: Path, pattern: str, keep: int) -> None:
    if keep > 0:
        for old in sorted(backups_dir.glob(pattern))[:-keep]:
            try:
                old.unlink()
            except OSError:
                pass


def backup_database(storage_path: Path, *, keep: int = DEFAULT_BACKUPS_KEPT, name: str = "settings") -> Path:
    """Snapshot settings.db (or, with name="scam", scam.db) into
    storage/backups/ as <name>-YYYYMMDD-HHMMSS.db. Prunes to the newest `keep`
    snapshots of that database and returns the new snapshot's path."""
    backups_dir = storage_path / BACKUP_DIR_NAME
    backups_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(backups_dir, 0o700)
    dest_path = backups_dir / datetime.now(timezone.utc).strftime(f"{name}-%Y%m%d-%H%M%S.db")
    if name == "settings":
        connect(storage_path).close()  # creates it (in WAL mode) on a fresh install
    _snapshot(storage_path / BACKED_UP[name], dest_path)
    _prune(backups_dir, f"{name}-*.db", keep)
    return dest_path


def list_snapshots(storage_path: Path) -> list[Path]:
    """Snapshots that can be restored, newest first."""
    backups_dir = storage_path / BACKUP_DIR_NAME
    if not backups_dir.is_dir():
        return []
    found = [path for path in backups_dir.iterdir() if SNAPSHOT_PATTERN.match(path.name)]
    return sorted(found, key=lambda path: SNAPSHOT_PATTERN.match(path.name).group(2), reverse=True)


def newest_snapshot_age(storage_path: Path, name: str, now: datetime | None = None) -> float | None:
    """Seconds since the newest snapshot of one database, or None if there is none."""
    stamps = []
    for path in list_snapshots(storage_path):
        if path.name.startswith(name + "-"):  # not the pre-restore copies
            try:
                stamps.append(datetime.strptime(path.name[len(name) + 1:], "%Y%m%d-%H%M%S.db").replace(tzinfo=timezone.utc))
            except ValueError:
                continue
    if not stamps:
        return None
    return ((now or datetime.now(timezone.utc)) - max(stamps)).total_seconds()


def restore_database(storage_path: Path, snapshot_name: str) -> Path:
    """Copy a snapshot back over the live database it came from. The current
    database is saved first as pre-restore-<name>-....db (the newest 3 are
    kept), so a restore can be undone. Callers must clear the in-memory caches
    afterwards (utils/storage.py clear_caches). Returns the safety copy."""
    match = SNAPSHOT_PATTERN.match(snapshot_name or "")
    if not match:
        raise ValueError("That is not the name of a snapshot in storage/backups.")
    backups_dir = storage_path / BACKUP_DIR_NAME
    snapshot = backups_dir / snapshot_name
    if not snapshot.is_file():
        raise ValueError(f"There is no snapshot called {snapshot_name}.")
    name = match.group(1)
    live = storage_path / BACKED_UP[name]
    check = sqlite3.connect(f"{snapshot.resolve().as_uri()}?mode=ro", uri=True)
    try:
        if check.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError(f"{snapshot_name} is damaged, so it was not restored.")
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"{snapshot_name} is not a readable database, so it was not restored.") from exc
    finally:
        check.close()
    moment = datetime.now(timezone.utc)
    safety = backups_dir / moment.strftime(f"{PRE_RESTORE_PREFIX}{name}-%Y%m%d-%H%M%S.db")
    while safety.exists():  # two restores within a second must not overwrite each other's copy
        moment += timedelta(seconds=1)
        safety = backups_dir / moment.strftime(f"{PRE_RESTORE_PREFIX}{name}-%Y%m%d-%H%M%S.db")
    if live.is_file():
        _snapshot(live, safety)
    _snapshot(snapshot, live)
    _prune(backups_dir, f"{PRE_RESTORE_PREFIX}{name}-*.db", PRE_RESTORE_KEPT)
    return safety


@contextmanager
def write_transaction(storage_path: Path) -> Iterator[sqlite3.Connection]:
    """Serialize a read-modify-write against the DB with an immediate write lock.

    Using BEGIN IMMEDIATE means the write lock is taken up front (rather than
    on the first write statement), so two concurrent callers doing
    read-then-mutate-then-save can't silently clobber each other's changes.
    """
    connection = connect(storage_path)
    connection.isolation_level = None  # autocommit mode; we drive transactions manually
    try:
        connection.execute("BEGIN IMMEDIATE")
        yield connection
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:  # not when BEGIN itself failed: a rollback there would hide the real error
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
