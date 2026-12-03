"""F-105 + F-63: daily snapshots of settings.db and scam.db, and /owner restore."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from cogs.upkeep import Upkeep
from utils import db as db_module
from utils import scamlinks
from utils.settings import get_guild_settings, update_guild_settings
from utils.storage import clear_caches

GUILD = 77


def _bot(storage):
    return NS(storage_path=storage, guilds=[])


def test_daily_snapshots_of_both_databases_owner_only(storage):
    update_guild_settings(storage, GUILD, {})
    scamlinks._connect(storage).close()
    taken = asyncio.run(Upkeep(_bot(storage)).take_due_snapshots())
    assert sorted(name.split("-")[0] for name in taken) == ["scam", "settings"]
    for name in taken:
        assert oct((storage / "backups" / name).stat().st_mode & 0o777) == "0o600"
    assert oct((storage / "backups").stat().st_mode & 0o777) == "0o700"
    assert asyncio.run(Upkeep(_bot(storage)).take_due_snapshots()) == []  # not again within the day


def test_a_day_old_snapshot_is_followed_by_a_new_one_and_14_are_kept(storage):
    update_guild_settings(storage, GUILD, {})
    backups = storage / "backups"
    backups.mkdir()
    start = datetime.now(timezone.utc) - timedelta(days=20)
    for day in range(15):
        (backups / (start + timedelta(days=day)).strftime("settings-%Y%m%d-%H%M%S.db")).write_bytes(b"")
    taken = asyncio.run(Upkeep(_bot(storage)).take_due_snapshots())
    assert [name.split("-")[0] for name in taken] == ["settings"]  # no scam.db on this install yet
    assert len(list(backups.glob("settings-*.db"))) == 14


def test_restore_puts_the_snapshot_back_keeps_a_safety_copy_and_can_be_undone(storage):
    update_guild_settings(storage, GUILD, {"warn_threshold": 3})
    snapshot = db_module.backup_database(storage)
    update_guild_settings(storage, GUILD, {"warn_threshold": 9})
    safety = db_module.restore_database(storage, snapshot.name)
    clear_caches()
    assert get_guild_settings(storage, GUILD)["warn_threshold"] == 3
    assert safety.name.startswith("pre-restore-settings-") and safety in db_module.list_snapshots(storage)
    db_module.restore_database(storage, safety.name)
    clear_caches()
    assert get_guild_settings(storage, GUILD)["warn_threshold"] == 9


def test_restore_of_scam_db(storage):
    connection = scamlinks._connect(storage)
    with connection:
        connection.execute("INSERT INTO scam_domains (domain, source, added_at) VALUES ('bad.example', 'owner', 0)")
    connection.close()
    snapshot = db_module.backup_database(storage, name="scam")
    connection = scamlinks._connect(storage)
    with connection:
        connection.execute("DELETE FROM scam_domains")
    connection.close()
    db_module.restore_database(storage, snapshot.name)
    connection = sqlite3.connect(storage / "scam.db")
    assert connection.execute("SELECT domain FROM scam_domains").fetchall() == [("bad.example",)]
    connection.close()


@pytest.mark.parametrize("name", ["../settings.db", "settings.db", "settings-2026.db", "other-20260101-000000.db"])
def test_restore_refuses_anything_but_a_snapshot_name(storage, name):
    update_guild_settings(storage, GUILD, {})
    with pytest.raises(ValueError):
        db_module.restore_database(storage, name)


def test_restore_refuses_a_damaged_snapshot(storage):
    update_guild_settings(storage, GUILD, {"warn_threshold": 4})
    backups = storage / "backups"
    backups.mkdir()
    (backups / "settings-20260101-000000.db").write_bytes(b"not a database at all" * 100)
    with pytest.raises(ValueError):
        db_module.restore_database(storage, "settings-20260101-000000.db")
    clear_caches()
    assert get_guild_settings(storage, GUILD)["warn_threshold"] == 4
    assert not os.path.exists(backups / "pre-restore-settings-20260101-000000.db")
