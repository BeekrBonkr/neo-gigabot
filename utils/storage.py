from __future__ import annotations

from pathlib import Path

from utils.command_log import rotate_command_logs
from utils.health import ensure_table as ensure_health_table
from utils.playlists import ensure_playlists_table
from utils.reactionroles import ensure_reaction_roles_table
from utils.settings import (
    clear_settings_caches,
    ensure_default_settings_file,
    ensure_settings_database,
    sync_all_guild_settings,
)
from utils.starboard import ensure_starboard_table
from utils.tempbans import ensure_tempbans_table
from utils.warnings import ensure_warnings_table

REQUIRED_DIRS = [
    "settings",
    "logs",
    "cache",
    "temp",
]


def ensure_storage_layout(storage_path: Path) -> None:
    storage_path.mkdir(parents=True, exist_ok=True)

    for name in REQUIRED_DIRS:
        (storage_path / name).mkdir(parents=True, exist_ok=True)

    ensure_default_settings_file(storage_path)
    ensure_settings_database(storage_path)
    sync_all_guild_settings(storage_path)
    ensure_playlists_table(storage_path)
    ensure_warnings_table(storage_path)
    ensure_reaction_roles_table(storage_path)
    ensure_tempbans_table(storage_path)
    ensure_starboard_table(storage_path)
    ensure_health_table(storage_path)  # at startup: the problem recorder writes from inside other modules' work
    rotate_command_logs(storage_path)


def clear_caches() -> None:
    """Forget every in-memory copy of what is stored in settings.db and scam.db,
    so the next read comes from disk. Used after a snapshot is restored."""
    from utils import scamlinks, scamposts, stickies
    from utils.automations import store as automations_store
    from utils.reactionroles import clear_reaction_role_cache

    clear_settings_caches()
    clear_reaction_role_cache()
    stickies.clear_cache()
    automations_store.clear_cache()
    scamlinks.clear_cache()
    scamposts.clear_cache()
    # bans, limit boosts and the "table is ready" notes too, so a restored snapshot is what the bot uses (audit 5, F-245)
    from utils import bans, tempvoice, tiers, usage_counts, votes

    bans.clear_cache()
    for module in (tempvoice, usage_counts, votes):
        module._ready.clear()
    if tiers._storage is not None:
        tiers.load(tiers._storage)
