"""Servers the bot was removed from, and deleting what was stored for them.

When the bot leaves (or is kicked from) a server, the time is noted. If it is
not added back within GRACE_DAYS, an hourly sweep deletes everything stored for
that server: settings, cases, warnings, tags, automations, schedules, stickies,
starboard, suggestions, appeals, role menus, logs, sticky roles and the scam
flags it reported. Adding the bot back clears the note.

Kept on purpose: personal playlists (they belong to users, not servers) and
garden data. A server's forms have their own sweep with the same grace period
(utils/forms.py delete_departed).
"""

from __future__ import annotations

import logging
from pathlib import Path

from utils import bans
from utils.db import connect, write_transaction
from utils.scamlinks import _connect as _connect_scam_db

LOGGER = logging.getLogger(__name__)

GRACE_DAYS = 30

CREATE_SQL = "CREATE TABLE IF NOT EXISTS guild_departures (guild_id INTEGER PRIMARY KEY, left_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"

# Tables in settings.db that hold one server's data, each keyed by guild_id.
# Missing tables (a feature never used on this install) are skipped.
SETTINGS_DB_TABLES = (
    "guild_settings",
    "guild_settings_damaged",
    "mod_cases",
    "mod_notes",
    "warnings",
    "tempbans",
    "tags",
    "automations",
    "automation_runs",
    "automation_vars",
    "automation_var_defs",
    "automation_pending",
    "automation_migrations",
    "scheduled_messages",
    "sticky_messages",
    "starboard_posts",
    "suggestions",
    "ban_appeals",
    "role_menus",
    "reaction_roles",
    "activity_log",
    "sticky_roles",
    "honeypot_state",
    "temp_voice_channels",
)
# In scam.db: what this server's rules flagged and reported.
SCAM_DB_TABLES = ("scam_flags", "scam_alerts", "scam_post_guilds")


def ensure_table(storage_path: Path) -> None:
    with connect(storage_path) as connection:
        connection.execute(CREATE_SQL)


def bot_left(storage_path: Path, guild_id: int) -> None:
    """Note that the bot is no longer in this server. A second note keeps the first time."""
    ensure_table(storage_path)
    with connect(storage_path) as connection:
        connection.execute("INSERT OR IGNORE INTO guild_departures (guild_id) VALUES (?)", (int(guild_id),))


def bot_returned(storage_path: Path, guild_id: int) -> None:
    ensure_table(storage_path)
    with connect(storage_path) as connection:
        connection.execute("DELETE FROM guild_departures WHERE guild_id = ?", (int(guild_id),))


def departed(storage_path: Path) -> dict[int, str]:
    """Every server with a departure note, and when the bot left it (UTC)."""
    ensure_table(storage_path)
    with connect(storage_path) as connection:
        return {int(row["guild_id"]): row["left_at"] for row in connection.execute("SELECT guild_id, left_at FROM guild_departures")}


def _existing_tables(connection) -> set[str]:
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def delete_guild_data(storage_path: Path, guild_id: int) -> dict[str, int]:
    """Delete everything stored for one server (see the module docstring for
    what is kept). Returns the number of rows removed per table."""
    guild_id = int(guild_id)
    removed: dict[str, int] = {}
    with write_transaction(storage_path) as connection:
        present = _existing_tables(connection)
        if "automation_schedule" in present and "automations" in present:
            # Keyed by automation, not server: remove before the automations go.
            count = connection.execute(
                "DELETE FROM automation_schedule WHERE automation_id IN (SELECT id FROM automations WHERE guild_id = ?)", (guild_id,)
            ).rowcount
            if count:
                removed["automation_schedule"] = count
        for table in SETTINGS_DB_TABLES:
            if table in present:
                count = connection.execute(f"DELETE FROM {table} WHERE guild_id = ?", (guild_id,)).rowcount  # noqa: S608 - fixed names
                if count:
                    removed[table] = count
    scam = _connect_scam_db(storage_path)
    try:
        with scam:
            present = _existing_tables(scam)
            for table in SCAM_DB_TABLES:
                if table in present:
                    count = scam.execute(f"DELETE FROM {table} WHERE guild_id = ?", (guild_id,)).rowcount  # noqa: S608 - fixed names
                    if count:
                        removed[table] = count
    finally:
        scam.close()
    _forget_cached(storage_path, guild_id)
    return removed


def _forget_cached(storage_path: Path, guild_id: int) -> None:
    """Drop in-memory copies of what was just deleted."""
    from utils import settings, stickies
    from utils.automations import store as automations_store
    from utils.reactionroles import clear_reaction_role_cache

    settings._GUILD_CACHE.pop((str(storage_path), guild_id), None)
    stickies.clear_cache()
    clear_reaction_role_cache()
    automations_store.clear_cache()


def delete_departed(storage_path: Path, present: set[int], *, days: int = GRACE_DAYS) -> list[int]:
    """Delete the data of servers the bot left more than `days` ago and is
    still not in. A server it is in again (even one that added it back while
    the bot was offline, so no join event came) only loses its note. Returns
    the IDs of the servers whose data was deleted."""
    ensure_table(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT guild_id, left_at < datetime('now', ?) AS due FROM guild_departures", (f"-{int(days)} days",)).fetchall()
    gone = []
    for row in rows:
        guild_id = int(row["guild_id"])
        if guild_id in present:
            bot_returned(storage_path, guild_id)
        elif bans.server_ban(storage_path, guild_id):
            continue  # banned servers keep their data (utils/bans.py)
        elif row["due"]:
            removed = delete_guild_data(storage_path, guild_id)
            LOGGER.info("Deleted the data of server %s, which removed the bot over %s days ago: %s", guild_id, days, removed or "nothing stored")
            bot_returned(storage_path, guild_id)
            gone.append(guild_id)
    return gone
