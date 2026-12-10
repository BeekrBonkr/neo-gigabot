from __future__ import annotations

import json
import logging
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

from utils.db import connect as _db_connect
from utils.db import write_transaction
from utils import site_access

LOGGER = logging.getLogger(__name__)

DEFAULT_GUILD_SETTINGS: dict[str, Any] = {
    "bot_channels": [],
    "blocked_commands": [],
    "listen_to_bots": False,
    "logging_enabled": False,
    "logging_channel_id": "",
    "ignored_log_channels": [],
    "ignored_users": [],
    "join_message": "Welcome {mention} to {server}!",
    "leave_message": "{mention} has left the server.",
    "welcome_channel_ids": [],
    "autoroles": [],
    "music_dj_enabled": False,
    "music_dj_role_name": "dj",
    "music_djadmin_role_id": "",
    "music_default_volume": 50,
    "mod_log_enabled": False,
    "mod_log_channel_id": "",
    "warn_threshold": 0,
    "warn_action": "none",
    "warn_mute_duration": "1h",
    "warn_window_days": 0,
    "sticky_roles": False,
    "dm_on_mod_action": True,
    "mod_log_events": ["warn", "mute", "kick", "ban"],
    "starboard_channel_id": "",
    "starboard_threshold": 3,
    "starboard_emoji": "⭐",
    "starboard_allow_selfstar": True,
    "starboard_ignore_nsfw": False,
    "starboard_include_private": False,   # repost from channels @everyone can't see
    "welcome_delete_after": 0,
    "leave_channel_ids": [],
    "embed_color": "",
    "music_max_queue_length": 0,
    "music_max_track_minutes": 0,
    "music_autoplay": False,
    "music_allow_live": True,   # livestreams (they have no length, so the track-length caps never apply)
    "content_filter_images": True,  # refuse sexual pictures outside NSFW channels (the minors check can't be switched off)
    "web_player_enabled": True,
    "web_join_enabled": True,
    "web_discovery_enabled": True,
    # Automod: each rule is off, or deletes the message and optionally warns or mutes.
    "automod_scam_action": "off",
    "automod_scam_allowed_domains": "",
    # Messages matching a scam other servers caught (utils/scamposts.py). A server
    # with this on also adds what its own rules catch to that shared list.
    "automod_scampost_action": "off",
    # Tell this server's moderators when another server's scam rules caught one of its
    # members (utils/scamflags.py). A server with this on also reports its own catches.
    "automod_scam_alerts": False,
    "automod_invites_action": "off",
    "automod_words_action": "off",
    "automod_banned_words": "",
    "automod_mentions_action": "off",
    "automod_mention_limit": 6,
    # The same message in several channels within a minute: what a hacked account does.
    "automod_crosspost_action": "off",
    "automod_crosspost_limit": 3,
    "automod_spam_action": "off",
    "automod_spam_limit": 6,
    "automod_mute_duration": "10m",
    # Rules that moderators and the owner have to follow too.
    "automod_staff_rules": [],
    "automod_exempt_roles": [],
    "automod_exempt_channels": [],
    # Anti-raid: a burst of joins starts a lockdown, during which new joiners are kicked.
    "antiraid_enabled": False,
    "antiraid_join_limit": 10,
    "antiraid_window_seconds": 30,
    "antiraid_lockdown_minutes": 10,
    "antiraid_min_account_age_days": 0,
    # Verification gate: a button that grants a role.
    "verify_role_id": "",
    "verify_min_account_age_days": 0,
    "verify_message": "Welcome! Press the button below to get access to the rest of the server.",
    # Honeypot: a channel nobody should post in. Whoever does is removed.
    "honeypot_channel_id": "",
    "honeypot_action": "ban",
    "health_alerts": "off",  # Server health: a daily message about new Broken problems (off, dm the owner, modlog)
    "honeypot_exempt_roles": [],
    "honeypot_exempt_users": [],
    # Ban appeals: banned users can answer these questions on the website.
    "appeals_enabled": False,
    "appeals_questions": "",  # the older one-question-per-line form; appeals_form wins when set
    "appeals_form": [],
    "appeals_intro": "",
    "appeals_reappeal_days": 7,
    "appeals_channel_id": "",
    # How long the website's searchable copy of the activity log is kept. 0 keeps no copy.
    "logging_keep_days": 30,
    # Which Discord permission opens each part of the server's pages on the website (utils/site_access.py).
    **{key: site_access.DEFAULT_PERMISSION for key in site_access.KEYS},
    # Where /suggest posts. Empty turns suggestions off.
    "suggestions_channel_id": "",
    # Voting module (premium plan 2e): where vote thank-yous, "got Plus" and
    # streak milestones are posted. Empty: thank-yous are private.
    "vote_channel_id": "",
    # Richer welcomes: which forms the join greeting takes (any of text,
    # embed, image; all that are listed are posted), and an optional DM.
    "welcome_styles": ["text"],
    "welcome_embed_title": "Welcome to {server}!",
    "welcome_embed_color": "",
    "welcome_embed_image_url": "",
    "welcome_embed_footer": "",
    "welcome_dm_message": "",
    # The generated welcome image: a gradient or an uploaded picture behind
    # the avatar, and the two lines of text around the member's name.
    "welcome_card_background": "gradient",
    "welcome_card_gradient": "horizontal",
    "welcome_card_color_start": "",
    "welcome_card_color_end": "",
    "welcome_card_text_color": "",
    "welcome_card_dim": 45,
    "welcome_card_title": "WELCOME",
    "welcome_card_subtitle": "Member #{count} of {server}",
    # Temporary voice channels: joining the hub channel creates one.
    "tempvoice_hub_channel_id": "",
    "tempvoice_name": "{name}'s channel",
    "tempvoice_user_limit": 0,
    # Seconds an empty room waits before it is deleted, and an owner who left has before the room passes to someone in it.
    "tempvoice_grace_seconds": 120,
    # Module switches (utils/modules.py). Features that work from commands are
    # on by default; features that need setting up start off.
    "welcome_enabled": False,
    "leave_enabled": False,
    "member_roles_enabled": False,
    "moderation_enabled": True,
    "automod_enabled": False,
    "raid_protection_enabled": False,
    "verify_enabled": False,
    "honeypot_enabled": False,
    "suggestions_enabled": False,
    "tempvoice_enabled": False,
    "starboard_enabled": False,
    "music_enabled": True,
    "tags_enabled": True,
    "forms_enabled": True,
    "stickies_enabled": True,
    "rolemenus_enabled": True,
    "reactionroles_enabled": True,
    "schedules_enabled": True,
    "snipe_enabled": True,
    # Automations (utils/automations/) start off: they act on their own.
    "automations_enabled": False,
}

# Modules that are a single command: module switch -> that command.
COMMAND_MODULE_FLAGS: dict[str, str] = {"snipe": "snipe_enabled"}

# Module switches that start off, and the settings that mean the module is in
# use. Two jobs: a server saved before the switches existed keeps what it had
# configured (derive_module_flags), and setting a module up from Discord turns
# it on (update_guild_settings).
MODULE_TRIGGERS: dict[str, tuple[str, ...]] = {
    "welcome_enabled": ("welcome_channel_ids", "welcome_dm_message"),
    "leave_enabled": ("leave_channel_ids", "leave_message"),
    "member_roles_enabled": ("autoroles", "sticky_roles"),  # autoroles: retired, kept so old servers keep their switch
    "automod_enabled": ("automod_scam_action", "automod_scampost_action", "automod_scam_alerts", "automod_invites_action", "automod_words_action", "automod_mentions_action", "automod_crosspost_action", "automod_spam_action"),
    "raid_protection_enabled": ("antiraid_enabled", "antiraid_min_account_age_days"),
    "verify_enabled": ("verify_role_id",),
    "honeypot_enabled": ("honeypot_channel_id",),
    "suggestions_enabled": ("suggestions_channel_id",),
    "tempvoice_enabled": ("tempvoice_hub_channel_id",),
    "starboard_enabled": ("starboard_channel_id",),
}


def _in_use(value: Any) -> bool:
    return value not in ("", "off", 0, False, None) and value != []


def derive_module_flags(data: dict[str, Any]) -> dict[str, Any]:
    """Fill in module switches missing from stored settings: on when the
    module was already configured, so upgrading never turns a feature off."""
    missing = [flag for flag in MODULE_TRIGGERS if flag not in data]
    if not missing and "welcome_style" not in data:
        return data
    derived = dict(data)
    for flag in missing:
        derived[flag] = any(_in_use(data.get(key)) for key in MODULE_TRIGGERS[flag])
    if "leave_enabled" in missing:
        # Leave messages used to ride on the welcome switch and fall back to
        # the welcome channels, so a server that had them keeps them.
        has_channel = _in_use(data.get("leave_channel_ids")) or _in_use(data.get("welcome_channel_ids"))
        derived["leave_enabled"] = bool(derived.get("welcome_enabled")) and has_channel and _in_use(data.get("leave_message", "set"))
    if "welcome_style" in data:
        # One style became a list of them.
        style = derived.pop("welcome_style")
        if "welcome_styles" not in data and style in WELCOME_STYLES:
            derived["welcome_styles"] = [style]
    return derived

# How the newer settings are validated when they arrive from the web panel
# (cogs/panel_bridge.py validate_settings). Declared here, next to the
# defaults, so adding a setting is one edit in one file.
AUTOMOD_ACTIONS = ("off", "delete", "warn", "mute")
AUTOMOD_RULES = ("scam", "scampost", "invites", "words", "mentions", "crosspost", "spam")  # utils/automod.py RULES
WELCOME_STYLES = ("text", "embed", "image")
SETTING_CHOICES: dict[str, tuple[str, ...]] = {
    **{key: site_access.PERMISSIONS for key in site_access.KEYS},
    "automod_scam_action": AUTOMOD_ACTIONS,
    "automod_scampost_action": AUTOMOD_ACTIONS,
    "automod_invites_action": AUTOMOD_ACTIONS,
    "automod_words_action": AUTOMOD_ACTIONS,
    "automod_mentions_action": AUTOMOD_ACTIONS,
    "automod_crosspost_action": AUTOMOD_ACTIONS,
    "automod_spam_action": AUTOMOD_ACTIONS,
    "honeypot_action": ("ban", "softban", "kick"),
    "health_alerts": ("off", "dm", "modlog"),
    "welcome_card_background": ("gradient", "image"),
    "welcome_card_gradient": ("horizontal", "vertical", "diagonal", "radial", "solid"),
}
# Lists that hold any of a fixed set of values, kept in this order.
SETTING_MULTI_CHOICES: dict[str, tuple[str, ...]] = {"welcome_styles": WELCOME_STYLES, "automod_staff_rules": AUTOMOD_RULES}
# Hex colors ("" for none) and https links ("" for none).
SETTING_COLORS: set[str] = {"welcome_embed_color", "welcome_card_color_start", "welcome_card_color_end", "welcome_card_text_color"}
SETTING_URLS: set[str] = {"welcome_embed_image_url"}
SETTING_DURATIONS: set[str] = {"automod_mute_duration"}
SETTING_ID_LISTS: set[str] = {"automod_exempt_roles", "automod_exempt_channels", "honeypot_exempt_roles", "honeypot_exempt_users"}
SETTING_IDS: set[str] = {"verify_role_id", "honeypot_channel_id", "suggestions_channel_id", "tempvoice_hub_channel_id", "appeals_channel_id", "vote_channel_id"}
SETTING_INT_RANGES: dict[str, tuple[int, int]] = {
    "automod_mention_limit": (2, 50),
    "automod_crosspost_limit": (2, 10),
    "automod_spam_limit": (3, 30),
    "antiraid_join_limit": (3, 100),
    "antiraid_window_seconds": (5, 600),
    "antiraid_lockdown_minutes": (1, 1440),
    "antiraid_min_account_age_days": (0, 365),
    "verify_min_account_age_days": (0, 365),
    "logging_keep_days": (0, 90),
    "appeals_reappeal_days": (0, 365),
    "tempvoice_user_limit": (0, 99),
    "tempvoice_grace_seconds": (0, 3600),
    "welcome_card_dim": (0, 90),
}
# Text settings that may be longer than the usual 1000 characters.
SETTING_TEXT_LIMITS: dict[str, int] = {"automod_banned_words": 2000, "automod_scam_allowed_domains": 2000, "welcome_card_title": 40, "welcome_card_subtitle": 80}

WARN_ACTION_CHOICES = ("none", "mute", "kick", "ban")
MOD_LOG_EVENT_KINDS = ("warn", "mute", "kick", "ban")


# ==============================
# in-memory caches
# ==============================
# Guild settings are read on every gated command *and* on every logged event
# (message edits/deletes, joins, voice updates, ...), so hitting SQLite and
# re-parsing default.yml per read is the bot's hottest path by far. Both caches
# are safe without locking because everything runs on one event loop and the
# mutating helpers below keep them in sync with every write. Copies are handed
# out (and stored) so callers that mutate the returned dict before saving can't
# corrupt the cached version.
#
# Trade-off: hand-editing default.yml or the DB while the bot is running won't
# be picked up until restart.
_DEFAULTS_CACHE: dict[str, dict[str, Any]] = {}
_GUILD_CACHE: dict[tuple[str, int], dict[str, Any]] = {}


def clear_settings_caches() -> None:
    """Drop both caches. Used by tests and available for a manual reload."""
    _DEFAULTS_CACHE.clear()
    _GUILD_CACHE.clear()


# ==============================
# paths
# ==============================
def _default_settings_path(storage_path: Path) -> Path:
    return storage_path / "settings" / "default.yml"


# ==============================
# default schema helpers
# ==============================
def _merge_missing_defaults(loaded: Any, built_in: Any) -> Any:
    if isinstance(loaded, dict) and isinstance(built_in, dict):
        merged: dict[str, Any] = deepcopy(loaded)
        for key, value in built_in.items():
            if key not in merged:
                merged[key] = deepcopy(value)
            else:
                merged[key] = _merge_missing_defaults(merged[key], value)
        return merged
    return deepcopy(loaded)


# strict schema sync:
# - add missing keys from defaults
# - remove keys not present in defaults
# - keep existing values for keys that still exist
# - recurse into nested dicts

def sync_with_default(server_data: dict[str, Any], default_data: dict[str, Any]) -> dict[str, Any]:
    synced: dict[str, Any] = {}
    source = server_data or {}

    for key, default_value in default_data.items():
        if key not in source:
            synced[key] = deepcopy(default_value)
            continue

        current_value = source[key]
        if isinstance(default_value, dict) and isinstance(current_value, dict):
            synced[key] = sync_with_default(current_value, default_value)
        else:
            synced[key] = deepcopy(current_value)

    return synced


def apply_patch(server_data: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    updated = deepcopy(server_data)
    updated.update(patch)
    return updated


def ensure_default_settings_file(storage_path: Path) -> None:
    path = _default_settings_path(storage_path)
    if path.exists():
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        yaml.safe_dump(DEFAULT_GUILD_SETTINGS, handle, sort_keys=False)


def get_default_settings(storage_path: Path) -> dict[str, Any]:
    cache_key = str(storage_path)
    cached = _DEFAULTS_CACHE.get(cache_key)
    if cached is not None:
        return deepcopy(cached)

    ensure_default_settings_file(storage_path)
    with _default_settings_path(storage_path).open("r", encoding="utf-8") as handle:
        loaded = yaml.safe_load(handle) or {}

    if not isinstance(loaded, dict):
        loaded = {}

    merged = _merge_missing_defaults(loaded, DEFAULT_GUILD_SETTINGS)
    _DEFAULTS_CACHE[cache_key] = deepcopy(merged)
    return merged


# ==============================
# sqlite helpers
# ==============================
def _connect(storage_path: Path):
    return _db_connect(storage_path)


CREATE_GUILD_SETTINGS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id INTEGER PRIMARY KEY,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""


def ensure_settings_database(storage_path: Path) -> None:
    with _connect(storage_path) as connection:
        connection.execute(CREATE_GUILD_SETTINGS_TABLE_SQL)
        connection.commit()


def _serialize(data: dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def _deserialize(payload: str) -> dict[str, Any] | None:
    """A stored settings blob, or None when it is not valid JSON."""
    try:
        loaded = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if isinstance(loaded, dict):
        return loaded
    return {}


CREATE_DAMAGED_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS guild_settings_damaged (
    guild_id INTEGER NOT NULL,
    data TEXT NOT NULL,
    found_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""


def _set_aside(connection, storage_path: Path, guild_id: int, payload: str) -> None:
    """Move a settings row that cannot be read into guild_settings_damaged
    (kept for a manual look) so the server starts again from the defaults
    instead of stopping the bot. Logged at ERROR, which alerts the owner."""
    connection.execute(CREATE_DAMAGED_TABLE_SQL)
    connection.execute("INSERT INTO guild_settings_damaged (guild_id, data) VALUES (?, ?)", (int(guild_id), str(payload)))
    connection.execute("DELETE FROM guild_settings WHERE guild_id = ?", (int(guild_id),))
    _GUILD_CACHE.pop((str(storage_path), int(guild_id)), None)
    LOGGER.error("The stored settings of server %s were damaged; they were moved to guild_settings_damaged and the server starts from the defaults", guild_id)


def _fetch_raw_guild_settings(storage_path: Path, guild_id: int | str) -> dict[str, Any] | None:
    ensure_settings_database(storage_path)
    with _connect(storage_path) as connection:
        row = connection.execute(
            "SELECT data FROM guild_settings WHERE guild_id = ?",
            (int(guild_id),),
        ).fetchone()

    if row is None:
        return None

    loaded = _deserialize(row["data"])
    if loaded is None:
        with write_transaction(storage_path) as connection:
            _set_aside(connection, storage_path, int(guild_id), row["data"])
    return loaded


def _upsert_guild_settings(storage_path: Path, guild_id: int | str, data: dict[str, Any]) -> None:
    ensure_settings_database(storage_path)
    payload = _serialize(data)
    with _connect(storage_path) as connection:
        connection.execute(
            """
            INSERT INTO guild_settings (guild_id, data, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(guild_id) DO UPDATE SET
                data = excluded.data,
                updated_at = CURRENT_TIMESTAMP
            """,
            (int(guild_id), payload),
        )
        connection.commit()
    _GUILD_CACHE[(str(storage_path), int(guild_id))] = deepcopy(data)


# ==============================
# guild settings helpers
# ==============================
def guild_settings_exists(storage_path: Path, guild_id: int | str) -> bool:
    return _fetch_raw_guild_settings(storage_path, guild_id) is not None


def create_guild_settings(storage_path: Path, guild_id: int | str) -> dict[str, Any]:
    defaults = get_default_settings(storage_path)
    _upsert_guild_settings(storage_path, guild_id, defaults)
    return deepcopy(defaults)


def delete_guild_settings(storage_path: Path, guild_id: int | str) -> None:
    ensure_settings_database(storage_path)
    with _connect(storage_path) as connection:
        connection.execute("DELETE FROM guild_settings WHERE guild_id = ?", (int(guild_id),))
        connection.commit()
    _GUILD_CACHE.pop((str(storage_path), int(guild_id)), None)


def get_guild_settings(storage_path: Path, guild_id: int | str) -> dict[str, Any]:
    cached = _GUILD_CACHE.get((str(storage_path), int(guild_id)))
    if cached is not None:
        return deepcopy(cached)

    defaults = get_default_settings(storage_path)
    loaded = _fetch_raw_guild_settings(storage_path, guild_id)

    if loaded is None:
        _upsert_guild_settings(storage_path, guild_id, defaults)
        return deepcopy(defaults)

    synced = sync_with_default(derive_module_flags(loaded), defaults)
    if synced != loaded:
        _upsert_guild_settings(storage_path, guild_id, synced)
    else:
        _GUILD_CACHE[(str(storage_path), int(guild_id))] = deepcopy(synced)

    return synced


def sync_command_modules(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Keep a module that is one command (COMMAND_MODULE_FLAGS) and that
    command's entry in the disabled list saying the same thing: disabling the
    command turns the module off, and turning the module on re-enables it."""
    result = dict(after)
    for command, flag in COMMAND_MODULE_FLAGS.items():
        was_blocked = blocking_entry(command, before.get("blocked_commands")) is not None
        now_blocked = blocking_entry(command, result.get("blocked_commands")) is not None
        was_on, now_on = bool(before.get(flag, True)), bool(result.get(flag, True))
        if now_blocked and not was_blocked:
            result[flag] = False
        elif now_on and not was_on:
            result["blocked_commands"] = [name for name in (result.get("blocked_commands") or []) if str(name).lower() != command]
            if blocking_entry(command, result["blocked_commands"]) is not None:
                result[flag] = False  # still off through a wider entry; the switch must not claim otherwise
        elif was_blocked and not now_blocked:
            result[flag] = True
    return result


def save_guild_settings(storage_path: Path, guild_id: int | str, data: dict[str, Any]) -> None:
    defaults = get_default_settings(storage_path)
    synced = sync_with_default(data, defaults)
    _upsert_guild_settings(storage_path, guild_id, synced)


def update_guild_settings(
    storage_path: Path,
    guild_id: int | str,
    patch: dict[str, Any],
) -> dict[str, Any]:
    """Apply `patch` to a server's settings. The read and the write happen in
    one BEGIN IMMEDIATE transaction, from the database rather than the cache,
    so two callers (threads, scripts, the panel bridge) never lose each
    other's changes."""
    defaults = get_default_settings(storage_path)
    ensure_settings_database(storage_path)
    with write_transaction(storage_path) as connection:
        row = connection.execute("SELECT data FROM guild_settings WHERE guild_id = ?", (int(guild_id),)).fetchone()
        loaded = _deserialize(row["data"]) if row else None
        if row and loaded is None:
            _set_aside(connection, storage_path, int(guild_id), row["data"])
        current = sync_with_default(derive_module_flags(loaded), defaults) if loaded is not None else deepcopy(defaults)
        updated = apply_patch(current, patch)
        # Setting a module up (choosing its channel, say) turns it on.
        for flag, triggers in MODULE_TRIGGERS.items():
            if flag not in patch and any(_in_use(patch.get(key)) for key in triggers if key in patch):
                updated[flag] = True
        updated = sync_with_default(sync_command_modules(current, updated), defaults)
        connection.execute(
            """
            INSERT INTO guild_settings (guild_id, data, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(guild_id) DO UPDATE SET
                data = excluded.data,
                updated_at = CURRENT_TIMESTAMP
            """,
            (int(guild_id), _serialize(updated)),
        )
    _GUILD_CACHE[(str(storage_path), int(guild_id))] = deepcopy(updated)
    return deepcopy(updated)


def sync_all_guild_settings(storage_path: Path) -> int:
    defaults = get_default_settings(storage_path)
    ensure_settings_database(storage_path)

    with _connect(storage_path) as connection:
        rows = connection.execute("SELECT guild_id, data FROM guild_settings").fetchall()

    updated_count = 0
    for row in rows:
        guild_id = int(row["guild_id"])
        loaded = _deserialize(row["data"])
        if loaded is None:  # one damaged row must not stop the bot from starting
            with write_transaction(storage_path) as connection:
                _set_aside(connection, storage_path, guild_id, row["data"])
            continue
        synced = sync_with_default(derive_module_flags(loaded), defaults)
        if synced != loaded:
            _upsert_guild_settings(storage_path, guild_id, synced)
            updated_count += 1

    return updated_count


# Commands that were renamed: a blocked old name blocks the new one (audit UX-24, 2026-12-03).
RENAMED_COMMANDS: dict[str, list[str]] = {
    "stick": ["sticky add"], "stickembed": ["sticky add"], "stickslow": ["sticky add"], "stickstop": ["sticky pause"],
    "stickstart": ["sticky resume"], "stickremove": ["sticky remove"], "getstickies": ["sticky list"],
    "lock": ["lockchannel"], "unlock": ["unlockchannel"], "resetq": ["music clear"],
}
# Renamed commands and groups by qualified name: an entry that is the old name,
# or starts with it, takes the new one ("music playlist add" -> "playlist add").
RENAMED_PREFIXES: dict[str, str] = {
    **{old: new[0] for old, new in RENAMED_COMMANDS.items()},
    "music playlist": "playlist", "music resetq": "music clear",
}
# Commands that were removed with no replacement (their settings moved to /settings).
REMOVED_COMMANDS = frozenset({
    "music musicdj", "music musicdjrole", "music musicdefaultvolume", "music autoplay",
    "musicdj", "musicdjrole", "musicdefaultvolume", "autoplay",
})


def current_command_name(name: str) -> str | None:
    """A stored command name as it is called now: renamed if it was renamed,
    None if the command was removed, otherwise unchanged (lowercased)."""
    name = " ".join(str(name).lower().split())
    if name in REMOVED_COMMANDS:
        return None
    for old, new in RENAMED_PREFIXES.items():
        if name == old or name.startswith(old + " "):
            return new + name[len(old):]
    return name


CREATE_SETTINGS_MIGRATIONS_SQL = "CREATE TABLE IF NOT EXISTS settings_migrations (key TEXT PRIMARY KEY, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
# /music used to hold the playlist commands, so a server that disabled all of
# /music had disabled playlists too. Applied once (it can't tell apart a
# server that later re-enabled /playlist on purpose).
MUSIC_COVERS_PLAYLIST_KEY = "blocked-music-covers-playlist"


def migrate_blocked_command_names(storage_path: Path, leaf_to_qualified: dict[str, list[str]]) -> int:
    """One-time upgrade of blocked_commands entries from leaf names to
    qualified names ("add" -> "playlist add" / "reactionrole add" / ...).

    Each stored leaf name expands to *every* qualified name sharing that leaf,
    which preserves the old matching behavior exactly (leaf-name matching
    blocked all of them); admins can then unblock the unintended ones
    individually from the dashboard. Entries containing a space are already
    qualified and pass through; renamed commands (RENAMED_COMMANDS,
    RENAMED_PREFIXES) get their new names, removed ones (REMOVED_COMMANDS)
    are dropped; unknown names are kept as-is. Once, a list holding "music"
    also gets "playlist" (MUSIC_COVERS_PLAYLIST_KEY). Returns the number of
    guild rows rewritten."""
    ensure_settings_database(storage_path)
    with _connect(storage_path) as connection:
        rows = connection.execute("SELECT guild_id, data FROM guild_settings").fetchall()
        connection.execute(CREATE_SETTINGS_MIGRATIONS_SQL)
        music_covers_playlist = connection.execute(
            "SELECT 1 FROM settings_migrations WHERE key = ?", (MUSIC_COVERS_PLAYLIST_KEY,)
        ).fetchone() is None

    migrated = 0
    for row in rows:
        data = _deserialize(row["data"])
        if data is None:
            continue  # set aside by sync_all_guild_settings at startup
        blocked = data.get("blocked_commands")
        if not blocked:
            continue

        expanded: list[str] = []
        for name in blocked:
            name = str(name).lower()
            if " " not in name and name in leaf_to_qualified:
                expanded.extend(leaf_to_qualified[name])
                continue
            current = current_command_name(name)
            if current is not None:
                expanded.append(current)
        if music_covers_playlist and "music" in expanded:
            expanded.append("playlist")

        new_blocked = sorted(set(expanded))
        if new_blocked != blocked:
            data["blocked_commands"] = new_blocked
            _upsert_guild_settings(storage_path, int(row["guild_id"]), data)
            migrated += 1

    if music_covers_playlist:
        with _connect(storage_path) as connection:
            connection.execute("INSERT OR IGNORE INTO settings_migrations (key) VALUES (?)", (MUSIC_COVERS_PLAYLIST_KEY,))
    return migrated


# ==============================
# convenience helpers used by other cogs
# ==============================
def blocking_entry(qualified_name: str, blocked: Any) -> str | None:
    """The blocked_commands entry that turns this command off, or None. An
    entry is a command's qualified name, or the name of a group, which turns
    off everything inside it ("music" covers "music play" and "music playlist
    add", including subcommands added later)."""
    names = {str(name).lower() for name in (blocked or [])}
    if not names:
        return None
    words = qualified_name.lower().split()
    for length in range(len(words), 0, -1):
        candidate = " ".join(words[:length])
        if candidate in names:
            return candidate
    return None


def command_is_blocked(storage_path: Path, guild_id: int | str, command_name: str) -> bool:
    settings = get_guild_settings(storage_path, guild_id)
    return blocking_entry(command_name, settings.get("blocked_commands")) is not None


def is_bot_channel(storage_path: Path, guild_id: int | str, channel_id: int) -> bool:
    settings = get_guild_settings(storage_path, guild_id)
    bot_channels = settings.get("bot_channels", []) or []

    if not bot_channels:
        return True

    normalized_bot_channels = {int(value) for value in bot_channels}
    return int(channel_id) in normalized_bot_channels


# ==============================
# activity logging helpers
# ==============================
def is_logging_enabled(storage_path: Path, guild_id: int | str) -> bool:
    settings = get_guild_settings(storage_path, guild_id)
    return bool(settings.get("logging_enabled", False)) and bool(settings.get("logging_channel_id"))


def is_log_channel_ignored(storage_path: Path, guild_id: int | str, channel_id: int) -> bool:
    settings = get_guild_settings(storage_path, guild_id)
    ignored = settings.get("ignored_log_channels", []) or []
    return int(channel_id) in {int(value) for value in ignored}


def is_log_user_ignored(storage_path: Path, guild_id: int | str, user_id: int) -> bool:
    settings = get_guild_settings(storage_path, guild_id)
    ignored = settings.get("ignored_users", []) or []
    return int(user_id) in {int(value) for value in ignored}


def get_logging_channel_id(storage_path: Path, guild_id: int | str) -> int | None:
    settings = get_guild_settings(storage_path, guild_id)
    channel_id = settings.get("logging_channel_id")
    if not channel_id:
        return None
    try:
        return int(channel_id)
    except (TypeError, ValueError):
        return None


# ==============================
# starboard helpers
# ==============================
def get_starboard_channel_id(storage_path: Path, guild_id: int | str) -> int | None:
    settings = get_guild_settings(storage_path, guild_id)
    channel_id = settings.get("starboard_channel_id")
    if not channel_id:
        return None
    try:
        return int(channel_id)
    except (TypeError, ValueError):
        return None


def get_starboard_threshold(storage_path: Path, guild_id: int | str) -> int:
    settings = get_guild_settings(storage_path, guild_id)
    try:
        return max(1, int(settings.get("starboard_threshold", 3) or 3))
    except (TypeError, ValueError):
        return 3


def get_starboard_emoji(storage_path: Path, guild_id: int | str) -> str:
    settings = get_guild_settings(storage_path, guild_id)
    emoji = str(settings.get("starboard_emoji") or "").strip()
    return emoji or "⭐"


def starboard_selfstar_allowed(storage_path: Path, guild_id: int | str) -> bool:
    settings = get_guild_settings(storage_path, guild_id)
    return bool(settings.get("starboard_allow_selfstar", True))


def starboard_ignores_nsfw(storage_path: Path, guild_id: int | str) -> bool:
    settings = get_guild_settings(storage_path, guild_id)
    return bool(settings.get("starboard_ignore_nsfw", False))


def starboard_includes_private(storage_path: Path, guild_id: int | str) -> bool:
    settings = get_guild_settings(storage_path, guild_id)
    return bool(settings.get("starboard_include_private", False))


# ==============================
# moderation log helpers
# ==============================
def is_mod_log_enabled(storage_path: Path, guild_id: int | str) -> bool:
    settings = get_guild_settings(storage_path, guild_id)
    return bool(settings.get("mod_log_enabled", False)) and bool(settings.get("mod_log_channel_id"))


def is_mod_log_event_enabled(storage_path: Path, guild_id: int | str, kind: str) -> bool:
    """Whether this kind of moderation action ("warn"/"mute"/"kick"/"ban")
    should be posted to the mod log. Unknown kinds are always logged so a new
    action type can't silently disappear because the filter predates it."""
    if kind not in MOD_LOG_EVENT_KINDS:
        return True
    settings = get_guild_settings(storage_path, guild_id)
    enabled = settings.get("mod_log_events")
    if not isinstance(enabled, list):
        return True
    return kind in {str(value).lower() for value in enabled}


def dm_on_mod_action_enabled(storage_path: Path, guild_id: int | str) -> bool:
    settings = get_guild_settings(storage_path, guild_id)
    return bool(settings.get("dm_on_mod_action", True))


# ==============================
# welcome helpers
# ==============================
def get_welcome_delete_after(storage_path: Path, guild_id: int | str) -> int:
    settings = get_guild_settings(storage_path, guild_id)
    try:
        return max(0, int(settings.get("welcome_delete_after", 0) or 0))
    except (TypeError, ValueError):
        return 0


# ==============================
# embed color helpers
# ==============================
def parse_hex_color(value: str | None) -> int | None:
    """Parse "#RRGGBB" (or "RRGGBB") into an int; None for empty/invalid."""
    text = str(value or "").strip().lstrip("#")
    if len(text) != 6:
        return None
    try:
        return int(text, 16)
    except ValueError:
        return None


def get_embed_color_value(storage_path: Path, guild_id: int | str) -> int | None:
    settings = get_guild_settings(storage_path, guild_id)
    return parse_hex_color(settings.get("embed_color"))


# ==============================
# music limit helpers
# ==============================
def get_music_max_queue_length(storage_path: Path, guild_id: int | str) -> int:
    """Per-guild queue cap; 0 means "no guild-specific cap" (the music cog's
    hard MAX_QUEUE_SIZE still applies)."""
    settings = get_guild_settings(storage_path, guild_id)
    try:
        return max(0, int(settings.get("music_max_queue_length", 0) or 0))
    except (TypeError, ValueError):
        return 0


def get_music_max_track_seconds(storage_path: Path, guild_id: int | str) -> int:
    """Per-guild track length cap in seconds; 0 means "no guild-specific cap"."""
    settings = get_guild_settings(storage_path, guild_id)
    try:
        return max(0, int(settings.get("music_max_track_minutes", 0) or 0)) * 60
    except (TypeError, ValueError):
        return 0


def music_allows_live(storage_path: Path, guild_id: int | str) -> bool:
    """Whether this server lets music play livestreams (on unless it was turned off)."""
    try:
        return bool(get_guild_settings(storage_path, guild_id).get("music_allow_live", True))
    except Exception:  # noqa: BLE001 - a settings read must not stop the music
        return True


def get_music_djadmin_role_id(storage_path: Path, guild_id: int | str) -> int | None:
    """Role whose members may always control music playback, even with DJ
    mode on. Empty/invalid means no such role is configured."""
    settings = get_guild_settings(storage_path, guild_id)
    role_id = settings.get("music_djadmin_role_id")
    if not role_id:
        return None
    try:
        return int(role_id)
    except (TypeError, ValueError):
        return None


def get_mod_log_channel_id(storage_path: Path, guild_id: int | str) -> int | None:
    settings = get_guild_settings(storage_path, guild_id)
    channel_id = settings.get("mod_log_channel_id")
    if not channel_id:
        return None
    try:
        return int(channel_id)
    except (TypeError, ValueError):
        return None


def content_filter_images_on(storage_path: Path, guild_id: int) -> bool:
    """Whether image commands refuse sexual pictures outside NSFW channels here (utils/content_filter.py)."""
    return bool(get_guild_settings(storage_path, guild_id).get("content_filter_images", True))
