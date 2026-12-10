"""Servers the bot was removed from, and deleting what was stored for them.

When the bot leaves (or is kicked from) a server, the time is noted. If it is
not added back within GRACE_DAYS, an hourly sweep deletes everything stored for
that server: settings, cases, warnings, tags, automations, schedules, stickies,
starboard, suggestions, appeals, role menus, logs, sticky roles, the scam
flags it reported, its voting options, vote channels, custom bot look (and its
picture files), gift-month runs, Plus notices, limit boosts, feature usage counts, timed roles and onboarding notes. Adding
the bot back clears the note.

A server the bot left because of a ban keeps its data with no note while the
ban stands; lifting the ban starts its grace period (ban_lifted).

Kept on purpose: personal playlists (they belong to users, not servers),
garden data, votes, gifts and purchases (until deleted on request), and the
records of supporter and voter roles the bot gave (it needs them to take the
roles back). A server's forms have their own sweep with the same grace period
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
# Servers the bot left because of a ban (theirs or their owner's): no departure
# note while the ban stands, and the grace period starts when it is lifted.
HELD_SQL = "CREATE TABLE IF NOT EXISTS guild_departures_held (guild_id INTEGER PRIMARY KEY, owner_id INTEGER)"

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
    # added in audit 5 (F-249): tables from late November on that hold one server's data
    "automation_timed_roles",
    "vote_channels",
    "vote_guild_options",
    "vote_profiles",
    "vote_gift_runs",
    "plus_notices",
    "guild_limit_boosts",
    "usage_counts",
    "onboarding_sent",
    "activity_log_caps",
    "guild_problems",
)
# In scam.db: what this server's rules flagged and reported.
SCAM_DB_TABLES = ("scam_flags", "scam_alerts", "scam_post_guilds")


def ensure_table(storage_path: Path) -> None:
    with connect(storage_path) as connection:
        connection.execute(CREATE_SQL)
        connection.execute(HELD_SQL)


def bot_left(storage_path: Path, guild_id: int) -> None:
    """Note that the bot is no longer in this server. A second note keeps the first time."""
    ensure_table(storage_path)
    with connect(storage_path) as connection:
        connection.execute("INSERT OR IGNORE INTO guild_departures (guild_id) VALUES (?)", (int(guild_id),))


def bot_returned(storage_path: Path, guild_id: int) -> None:
    ensure_table(storage_path)
    with connect(storage_path) as connection:
        connection.execute("DELETE FROM guild_departures WHERE guild_id = ?", (int(guild_id),))
        connection.execute("DELETE FROM guild_departures_held WHERE guild_id = ?", (int(guild_id),))


def left_for_a_ban(storage_path: Path, guild_id: int, owner_id: int | None) -> None:
    """The bot left this server because of a ban: its data is kept, with no
    departure note, until the ban is lifted (ban_lifted)."""
    ensure_table(storage_path)
    with connect(storage_path) as connection:
        connection.execute("INSERT OR REPLACE INTO guild_departures_held (guild_id, owner_id) VALUES (?, ?)",
                           (int(guild_id), None if owner_id is None else int(owner_id)))


def ban_lifted(storage_path: Path, kind: str, target_id: int) -> list[int]:
    """A ban was lifted: the servers the bot left because of it get their
    departure notes (settings and forms) now, so their data goes after the
    grace period unless the bot is added back. A server still covered by
    another ban stays held. Returns the servers whose grace period started."""
    from utils import forms

    ensure_table(storage_path)
    column = "guild_id" if kind == "server" else "owner_id"
    with connect(storage_path) as connection:
        held = [(int(row["guild_id"]), row["owner_id"])
                for row in connection.execute(f"SELECT guild_id, owner_id FROM guild_departures_held WHERE {column} = ?", (int(target_id),))]  # noqa: S608
    started = []
    for guild_id, owner_id in held:
        if bans.server_ban(storage_path, guild_id, owner_id):
            continue
        bot_left(storage_path, guild_id)
        forms.bot_left(storage_path, guild_id)
        with connect(storage_path) as connection:
            connection.execute("DELETE FROM guild_departures_held WHERE guild_id = ?", (guild_id,))
        started.append(guild_id)
    if kind == "server" and int(target_id) not in started and not bans.server_ban(storage_path, int(target_id), None):
        # a server the bot had left before it was banned: its old departure note starts over, so its data
        # gets the usual 30 days from the lift, not deleted by the next sweep (audit 5, F-228)
        with connect(storage_path) as connection:
            renewed = connection.execute("UPDATE guild_departures SET left_at = CURRENT_TIMESTAMP WHERE guild_id = ?", (int(target_id),)).rowcount
        forms.ensure_tables(storage_path)
        with connect(storage_path) as connection:
            connection.execute("UPDATE form_departures SET left_at = CURRENT_TIMESTAMP WHERE guild_id = ?", (int(target_id),))
        if renewed:
            started.append(int(target_id))
    return started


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
    for kind in ("avatar", "banner"):  # the custom bot look's picture files (F-249)
        picture = Path(storage_path) / "vote_profiles" / f"{guild_id}_{kind}.img"
        try:
            picture.unlink()
            removed[f"vote_profiles/{kind}"] = 1
        except FileNotFoundError:
            pass
        except OSError:
            LOGGER.warning("Could not delete %s", picture, exc_info=True)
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
