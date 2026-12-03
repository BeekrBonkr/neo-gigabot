"""F-10: what is stored for a server goes 30 days after the bot was removed from it."""

from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace as NS

from cogs.upkeep import Upkeep
from utils import departures, scamflags, scamposts
from utils.db import connect
from utils.settings import get_guild_settings, update_guild_settings
from utils.warnings import add_warning, count_warnings

GONE, STAYS = 111, 222


def _left_days_ago(storage, guild_id, days):
    with connect(storage) as connection:
        connection.execute("UPDATE guild_departures SET left_at = datetime('now', ?) WHERE guild_id = ?", (f"-{days} days", guild_id))


def _fill(storage, guild_id):
    update_guild_settings(storage, guild_id, {"warn_threshold": 3})
    add_warning(storage, guild_id, 5, 6, "spam")
    with connect(storage) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS activity_log (id INTEGER PRIMARY KEY, guild_id INTEGER, title TEXT)")
        connection.execute("INSERT INTO activity_log (guild_id, title) VALUES (?, 'x')", (guild_id,))
    scamflags.flag(storage, 5, guild_id, "scam")


def _rows(storage, table, guild_id):
    with connect(storage) as connection:
        return connection.execute(f"SELECT COUNT(*) FROM {table} WHERE guild_id = ?", (guild_id,)).fetchone()[0]


def _scam_rows(storage, guild_id):
    connection = sqlite3.connect(storage / "scam.db")
    try:
        return connection.execute("SELECT COUNT(*) FROM scam_flags WHERE guild_id = ?", (guild_id,)).fetchone()[0]
    finally:
        connection.close()


def test_a_server_gone_over_30_days_loses_everything_and_others_keep_theirs(storage):
    for guild_id in (GONE, STAYS):
        _fill(storage, guild_id)
    departures.bot_left(storage, GONE)
    departures.bot_left(storage, STAYS)
    _left_days_ago(storage, GONE, 31)
    _left_days_ago(storage, STAYS, 29)

    assert departures.delete_departed(storage, set()) == [GONE]

    assert _rows(storage, "guild_settings", GONE) == 0 and _rows(storage, "activity_log", GONE) == 0
    assert count_warnings(storage, GONE, 5) == 0 and _scam_rows(storage, GONE) == 0
    assert get_guild_settings(storage, GONE)["warn_threshold"] == 0  # not served from the cache
    assert count_warnings(storage, STAYS, 5) == 1 and _scam_rows(storage, STAYS) == 1
    assert get_guild_settings(storage, STAYS)["warn_threshold"] == 3
    assert set(departures.departed(storage)) == {STAYS}


def test_coming_back_clears_the_note(storage):
    _fill(storage, GONE)
    departures.bot_left(storage, GONE)
    _left_days_ago(storage, GONE, 40)
    departures.bot_returned(storage, GONE)
    assert departures.delete_departed(storage, set()) == []
    assert count_warnings(storage, GONE, 5) == 1


def test_a_server_the_bot_is_in_again_keeps_its_data_and_loses_the_note(storage):
    """Added back while the bot was offline: no join event, but it is in the guild list."""
    _fill(storage, GONE)
    departures.bot_left(storage, GONE)
    _left_days_ago(storage, GONE, 40)
    assert departures.delete_departed(storage, {GONE}) == []
    assert count_warnings(storage, GONE, 5) == 1 and departures.departed(storage) == {}


def test_scam_reports_of_the_server_go_but_the_shared_post_stays(storage):
    connection = scamposts._connect(storage)
    with connection:
        connection.execute("INSERT INTO scam_posts (kind, fingerprint, status, source, sample, first_seen, last_seen) "
                           "VALUES ('text', 'ab', 'active', 'scam', 's', 0, 0)")
        connection.execute("INSERT INTO scam_post_guilds (post_id, guild_id) VALUES (1, ?), (1, ?)", (GONE, STAYS))
    connection.close()
    departures.delete_guild_data(storage, GONE)
    connection = scamposts._connect(storage)
    try:
        assert [row[0] for row in connection.execute("SELECT guild_id FROM scam_post_guilds")] == [STAYS]
        assert connection.execute("SELECT COUNT(*) FROM scam_posts").fetchone()[0] == 1
    finally:
        connection.close()


def test_the_cog_notes_leaving_and_returning(storage):
    cog = Upkeep(NS(storage_path=storage, guilds=[]))
    asyncio.run(cog.on_guild_remove(NS(id=GONE)))
    assert set(departures.departed(storage)) == {GONE}
    asyncio.run(cog.on_guild_join(NS(id=GONE)))
    assert departures.departed(storage) == {}
