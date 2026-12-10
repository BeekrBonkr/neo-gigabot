"""F-33: a damaged JSON value is logged and skipped instead of stopping the bot or a page."""

from __future__ import annotations

import logging
import sqlite3

from utils import appeals, playlists, rolemenus, suggestions
from utils.db import connect, load_json
from utils.settings import clear_settings_caches, get_guild_settings, guild_settings_exists, update_guild_settings
from utils.storage import ensure_storage_layout


def _damage(storage, guild_id):
    connection = sqlite3.connect(storage / "settings.db")
    connection.execute("INSERT OR REPLACE INTO guild_settings (guild_id, data) VALUES (?, '{not json')", (guild_id,))
    connection.commit()
    connection.close()


def test_a_damaged_settings_row_is_set_aside_and_the_server_starts_from_the_defaults(storage, caplog):
    ensure_storage_layout(storage)
    update_guild_settings(storage, 2, {"warn_threshold": 5})
    _damage(storage, 2)
    clear_settings_caches()
    with caplog.at_level(logging.ERROR):
        ensure_storage_layout(storage)
    assert "server 2" in caplog.text
    assert get_guild_settings(storage, 2)["warn_threshold"] == 0
    with connect(storage) as connection:
        kept = connection.execute("SELECT guild_id, data FROM guild_settings_damaged").fetchall()
    assert [tuple(row) for row in kept] == [(2, "{not json")]


def test_a_damaged_row_found_at_run_time_is_set_aside_too(storage):
    update_guild_settings(storage, 3, {})
    _damage(storage, 3)
    clear_settings_caches()
    assert not guild_settings_exists(storage, 3)
    assert update_guild_settings(storage, 3, {"warn_threshold": 2})["warn_threshold"] == 2
    _damage(storage, 3)
    clear_settings_caches()
    assert update_guild_settings(storage, 3, {"music_default_volume": 40})["warn_threshold"] == 0  # from the defaults


def test_load_json_falls_back_on_damage_and_wrong_types(caplog):
    with caplog.at_level(logging.ERROR):
        assert load_json("{oops", [], what="x") == []
        assert load_json('{"a": 1}', [], what="y") == []
        assert load_json("[1, 2]", [], what="z") == [1, 2]
    assert "x that is not valid JSON" in caplog.text and "y that is not a list" in caplog.text


def test_other_tables_skip_a_damaged_value(storage):
    with connect(storage) as connection:
        playlists.ensure_playlists_table(storage)
        connection.execute("INSERT INTO playlists (owner_id, name, display_name, songs, likes) VALUES (1, 'mix', 'Mix', '[bad', '[]')")
    assert playlists._row_to_playlist(_one(storage, "playlists"))["songs"] == []
    assert rolemenus._row({"id": 1, "role_ids": "[bad"})["role_ids"] == []
    assert suggestions._row({"id": 1, "votes": "{bad"})["votes"] == {}
    assert appeals._row({"id": 1, "answers": "nope"})["answers"] == []


def _one(storage, table):
    with connect(storage) as connection:
        return connection.execute(f"SELECT * FROM {table}").fetchone()
