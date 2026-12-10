"""Localhost-only control API for the owner web panel (neogigabot-panel).

The panel is a separate process; anything that only exists inside the running
bot (the guild cache, voice sessions, gateway latency, the settings cache) is
reached through this small HTTP API instead.

Security posture:
- Disabled unless PANEL_BRIDGE_TOKEN (32+ chars) is set in .env.
- Binds to 127.0.0.1 only - never reachable from another machine.
- Every request must carry `Authorization: Bearer <token>`.

All snowflake IDs are serialized as strings so no consumer can lose precision.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import io
import json
import logging
import math
import os
import platform
import random
import re
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import discord
import psutil
import yaml
from aiohttp import web
from discord import app_commands
from discord.ext import commands

from utils import bans as bot_bans
from utils import busy
from utils import buyer_dms
from utils import owner_tiers
from utils import tier_rules
from utils import ratelimits
from utils import tiers
from utils import votes
from utils import vote_perks
from utils import entitlements
from utils import health
from utils import health_checks
from utils import content_filter
from utils import bot_settings
from utils import site_access
from utils.bridge_automations import AutomationRoutes
from utils.bridge_forms import FormsRoutes
from utils.checks import required_permissions
from utils.numbers import is_digits
from utils import appeals as appeal_store
from utils import forms as forms_store
from utils import cases as case_store
from utils import command_dates
from utils import command_examples
from utils import error_alerts
from utils import loglevel
from utils import restart
from utils import samples
from utils import user_app
from utils import newsletter as newsletter_store
from utils import playlists as playlist_store
from utils import reactionroles as reaction_role_store
from utils import rolemenus as role_menu_store
from utils import starboard as starboard_store
from utils import stickies as sticky_store
from utils import sticky_roles as sticky_role_store
from utils import tags as tag_store
from utils import tempbans as tempban_store
from utils import warnings as warning_store
from utils import welcome_card
from utils.modules import MODULES, enabled_in, module_of
from utils.db import connect
from utils.discord_links import parse_message_link
from utils.durations import parse_duration
from utils.newsletter_sender import NewsletterSender, NewsletterView, ResubscribeView, collect_recipients
from utils.website import site_link
from utils.settings import (
    get_mod_log_channel_id,
    SETTING_CHOICES,
    SETTING_COLORS,
    SETTING_URLS,
    SETTING_DURATIONS,
    SETTING_ID_LISTS,
    SETTING_IDS,
    SETTING_INT_RANGES,
    SETTING_TEXT_LIMITS,
    SETTING_MULTI_CHOICES,
    blocking_entry,
    sync_command_modules,
    update_guild_settings,
    MOD_LOG_EVENT_KINDS,
    WARN_ACTION_CHOICES,
    clear_settings_caches,
    get_default_settings,
    get_guild_settings,
    parse_hex_color,
    save_guild_settings,
)

log = logging.getLogger(__name__)

BRIDGE_HOST = "127.0.0.1"
DEFAULT_BRIDGE_PORT = 8791
MIN_TOKEN_LENGTH = 32
MAX_AVATAR_BYTES = 10 * 1024 * 1024
MAX_QUEUE_ITEMS_REPORTED = 50
MAX_ID_LIST_LENGTH = 100
MAX_TEXT_LENGTH = 1000

ACTIVITY_TYPES = {
    "playing": discord.ActivityType.playing,
    "watching": discord.ActivityType.watching,
    "listening": discord.ActivityType.listening,
    "competing": discord.ActivityType.competing,
}
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
EXTENSION_PATTERN = re.compile(r"^cogs\.[a-z_]+$")

# Keys whose value is a list of snowflakes (stored as ints) / a single snowflake
# (stored as a string, "" when unset) - mirrors what cogs/settings.py writes.
ID_LIST_KEYS = {
    "bot_channels",
    "ignored_log_channels",
    "ignored_users",
    "welcome_channel_ids",
    "leave_channel_ids",
    "autoroles",
}
ID_SCALAR_KEYS = {
    "logging_channel_id",
    "mod_log_channel_id",
    "starboard_channel_id",
    "music_djadmin_role_id",
}
INT_RANGES = {
    "music_default_volume": (0, 100),
    "warn_threshold": (0, 999),
    "warn_window_days": (0, 9999),
    "starboard_threshold": (1, 999),
    "welcome_delete_after": (0, 86400),
    "music_max_queue_length": (0, 10000),
    "music_max_track_minutes": (0, 100000),
}


# Settings no feature uses any more. Their stored values are kept as they were
# (a save from the website or the owner panel can't change them).
RETIRED_KEYS = ("autoroles",)  # moved to Automations, 2026-12-02


class SettingsValidationError(ValueError):
    """Raised with a message that is safe to show to the panel user."""


def join_role_automation(storage_path: Path, guild_id: int) -> bool:
    """Whether a published automation that is on (not paused, not a module
    customization) gives a role when someone joins. The panel's Getting started
    page shows "Give new members a role" as done from this (audit 4 F-177)."""
    from utils.automations import model, store

    return any(
        not entry["builtin"] and entry["published"] and entry["active"]
        and (entry["rule"].get("trigger") or {}).get("type") == "member_join"
        and any(block.get("type") == "add_role" for block in model.blocks(entry["rule"]))
        for entry in store.list_for_guild(storage_path, guild_id)
    )


def validate_settings(data: Any, defaults: dict[str, Any]) -> dict[str, Any]:
    """Check a full settings dict against the default schema and normalize it
    to the exact shapes the bot's own /settings dashboard writes. Unknown keys
    are rejected rather than silently dropped so a typo can't look like a save."""
    if not isinstance(data, dict):
        raise SettingsValidationError("Settings must be an object.")

    unknown = sorted(set(data) - set(defaults))
    if unknown:
        raise SettingsValidationError(f"Unknown setting(s): {', '.join(unknown)}")

    cleaned: dict[str, Any] = {}
    for key, default_value in defaults.items():
        value = data.get(key, default_value)

        if key in ID_LIST_KEYS or key in SETTING_ID_LISTS:
            if not isinstance(value, list) or len(value) > MAX_ID_LIST_LENGTH:
                raise SettingsValidationError(f"{key} must be a list of up to {MAX_ID_LIST_LENGTH} IDs.")
            ids: list[int] = []
            for item in value:
                if not is_digits(item):
                    raise SettingsValidationError(f"{key} contains a non-numeric ID.")
                if int(item) not in ids:
                    ids.append(int(item))
            cleaned[key] = ids
        elif key in ID_SCALAR_KEYS or key in SETTING_IDS:
            text = str(value or "").strip()
            if text and not is_digits(text):
                raise SettingsValidationError(f"{key} must be an ID or empty.")
            cleaned[key] = text
        elif key == "blocked_commands":
            if not isinstance(value, list) or len(value) > 500:
                raise SettingsValidationError("blocked_commands must be a list of command names.")
            names = sorted({str(name).strip().lower() for name in value if str(name).strip()})
            if any(len(name) > MAX_COMMAND_NAME_LENGTH for name in names):
                raise SettingsValidationError("blocked_commands holds a name that is too long to be a command.")
            if "settings" in names:
                raise SettingsValidationError("/settings can't be blocked.")
            cleaned[key] = names
        elif key == "appeals_form":
            try:
                cleaned[key] = appeal_store.clean_form(value)
            except appeal_store.AppealError as exc:
                raise SettingsValidationError(f"Appeal form: {exc}") from exc
        elif key == "mod_log_events":
            if not isinstance(value, list) or any(v not in MOD_LOG_EVENT_KINDS for v in value):
                raise SettingsValidationError(f"mod_log_events must be a subset of {', '.join(MOD_LOG_EVENT_KINDS)}.")
            cleaned[key] = [kind for kind in MOD_LOG_EVENT_KINDS if kind in value]
        elif key == "warn_action":
            if value not in WARN_ACTION_CHOICES:
                raise SettingsValidationError(f"warn_action must be one of {', '.join(WARN_ACTION_CHOICES)}.")
            cleaned[key] = value
        elif key in SETTING_MULTI_CHOICES:
            allowed = SETTING_MULTI_CHOICES[key]
            if not isinstance(value, list) or any(v not in allowed for v in value):
                raise SettingsValidationError(f"{key} must be a list holding any of {', '.join(allowed)}.")
            cleaned[key] = [choice for choice in allowed if choice in value]
        elif key in SETTING_CHOICES:
            if value not in SETTING_CHOICES[key]:
                raise SettingsValidationError(f"{key} must be one of {', '.join(SETTING_CHOICES[key])}.")
            cleaned[key] = value
        elif key == "warn_mute_duration" or key in SETTING_DURATIONS:
            if not isinstance(value, str) or len(value) > MAX_DURATION_TEXT or parse_duration(value) is None:
                raise SettingsValidationError(f"{key} must be a duration like 1h or 1d12h.")
            cleaned[key] = value.strip()
        elif key == "embed_color" or key in SETTING_COLORS:
            text = str(value or "").strip()
            if text and parse_hex_color(text) is None:
                raise SettingsValidationError(f"{key} must be a hex color like #5865F2, or empty.")
            cleaned[key] = text
        elif key in SETTING_URLS:
            text = str(value or "").strip()
            if text and not (text.startswith("https://") and len(text) <= 500 and " " not in text):
                raise SettingsValidationError(f"{key} must be an https:// link, or empty.")
            cleaned[key] = text
        elif isinstance(default_value, bool):
            if not isinstance(value, bool):
                raise SettingsValidationError(f"{key} must be true or false.")
            cleaned[key] = value
        elif isinstance(default_value, int):
            if isinstance(value, bool) or not isinstance(value, int):
                raise SettingsValidationError(f"{key} must be a whole number.")
            low, high = SETTING_INT_RANGES.get(key) or INT_RANGES.get(key, (0, 1_000_000))
            if not low <= value <= high:
                raise SettingsValidationError(f"{key} must be between {low} and {high}.")
            cleaned[key] = value
        elif isinstance(default_value, str):
            limit = SETTING_TEXT_LIMITS.get(key, MAX_TEXT_LENGTH)
            if not isinstance(value, str) or len(value) > limit:
                raise SettingsValidationError(f"{key} must be text of up to {limit} characters.")
            if key in ("starboard_emoji", "music_dj_role_name") and not value.strip():
                raise SettingsValidationError(f"{key} can't be empty.")
            cleaned[key] = value
        else:
            # A default type this validator doesn't know: only accept the same type.
            if type(value) is not type(default_value):
                raise SettingsValidationError(f"{key} has the wrong type.")
            cleaned[key] = value

    return cleaned


MAX_COMMAND_NAME_LENGTH = 100  # three words of at most 32 characters, and the spaces between
MAX_DURATION_TEXT = 32


def _iso(moment) -> str | None:
    return moment.isoformat() if moment else None


def _asset_url(asset) -> str | None:
    return str(asset.url) if asset else None


WEB_PLAYER_OFF = "The web player is turned off for this server."
HIDDEN_VOICE = "The music is playing in a voice channel you can't see."
# Live updates: how often a stream looks for changes, how long it may stay
# quiet, how long one connection lasts (the browser reconnects), and caps.
STREAM_TICK_SECONDS = 0.5
STREAM_HEARTBEAT_SECONDS = 15
MUSIC_NOTICE_SECONDS = 30  # how long a skip notice stays in the player's state
STREAM_MAX_SECONDS = 600
STREAM_MAX_PER_USER = 4
STREAM_MAX_TOTAL = 300
POPULAR_PLAYLISTS = 12
PLAYLIST_SEARCH_RESULTS = 30


class BridgeError(Exception):
    def __init__(self, status: int, message: str, *, field: str | None = None, conflicts: list[str] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.field = field  # what was wrong, for a form the panel can point into
        self.conflicts = conflicts  # settings changed by someone else since the page was opened (409)


class PanelBridge(FormsRoutes, AutomationRoutes, commands.Cog):
    """Serves the localhost control API used by the owner web panel."""

    Error = BridgeError  # for the routes mixed in from utils/bridge_forms.py and utils/bridge_automations.py

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._runner: web.AppRunner | None = None
        self._token = ""
        self._process = psutil.Process()
        self._presence: dict[str, str] | None = None
        # Open live-update streams, per user, so they can be capped and closed on unload.
        self._streams: dict[int, set[asyncio.Task]] = {}
        # guild ID -> (when, session, its change key): built once per tick for every open stream of that guild (F-54)
        self._stream_sessions: dict[int, tuple[float, dict[str, Any] | None, str]] = {}
        self.newsletter = NewsletterSender(bot)

    # ---------- lifecycle ----------

    async def cog_load(self) -> None:
        # Registered even when the bridge itself is off, so the unsubscribe
        # button on newsletters already delivered always keeps working.
        self.bot.add_view(NewsletterView(self.storage))
        self.bot.add_view(ResubscribeView(self.storage))
        if newsletter_store.mark_running_as_interrupted(self.storage):
            log.warning("A newsletter send was interrupted by the restart; resume it from the panel")

        token = os.getenv("PANEL_BRIDGE_TOKEN", "").strip()
        if not token:
            log.info("Panel bridge disabled (PANEL_BRIDGE_TOKEN not set)")
            return
        if len(token) < MIN_TOKEN_LENGTH:
            log.warning("Panel bridge disabled: PANEL_BRIDGE_TOKEN must be at least %s characters", MIN_TOKEN_LENGTH)
            return

        try:
            port = int(os.getenv("PANEL_BRIDGE_PORT", str(DEFAULT_BRIDGE_PORT)))
        except ValueError:
            port = DEFAULT_BRIDGE_PORT

        self._token = token
        self._process.cpu_percent(None)  # prime the counter; first reading is meaningless
        runner = web.AppRunner(self.build_app(), access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, BRIDGE_HOST, port).start()
        except OSError as exc:
            # Never let the panel bridge stop the bot from booting.
            log.error("Panel bridge could not bind %s:%s: %s", BRIDGE_HOST, port, exc)
            await runner.cleanup()
            return
        self._runner = runner
        log.info("Panel bridge listening on %s:%s", BRIDGE_HOST, port)

    async def cog_unload(self) -> None:
        for tasks in list(self._streams.values()):
            for task in list(tasks):
                task.cancel()
        await self.newsletter.shutdown()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    def build_app(self) -> web.Application:
        app = web.Application(middlewares=[self._middleware], client_max_size=MAX_AVATAR_BYTES * 2)
        r = app.router
        r.add_get("/v1/status", self.h_status)
        r.add_get("/v1/guilds", self.h_guilds)
        r.add_get("/v1/guilds/{guild_id}", self.h_guild)
        r.add_get("/v1/guilds/{guild_id}/settings", self.h_settings_get)
        r.add_put("/v1/guilds/{guild_id}/settings", self.h_settings_put)
        r.add_post("/v1/guilds/{guild_id}/leave", self.h_guild_leave)
        r.add_post("/v1/guilds/{guild_id}/invite", self.h_guild_invite)
        r.add_get("/v1/guilds/{guild_id}/limits", self.h_limits_get)
        r.add_put("/v1/guilds/{guild_id}/limits", self.h_limits_put)
        r.add_get("/v1/buyer-dms", self.h_buyer_dms)
        r.add_post("/v1/buyer-dms", self.h_buyer_dms_set)
        r.add_get("/v1/tier-rules", self.h_tier_rules)
        r.add_post("/v1/tier-rules", self.h_tier_rules_set)
        r.add_get("/v1/tier-rules/public", self.h_tier_rules_public)
        r.add_get("/v1/owner/members/{user_id}", self.h_owner_member_get)
        r.add_post("/v1/owner/members/{user_id}", self.h_owner_member_post)
        r.add_get("/v1/guilds/{guild_id}/owner-tier", self.h_owner_tier_get)
        r.add_post("/v1/guilds/{guild_id}/owner-tier", self.h_owner_tier_post)
        r.add_get("/v1/subscriptions", self.h_subscriptions)
        r.add_post("/v1/subscriptions/sync", self.h_subscriptions_sync)
        r.add_post("/v1/subscriptions/test", self.h_subscriptions_test)
        r.add_post("/v1/subscriptions/test/remove", self.h_subscriptions_test_remove)
        r.add_get("/v1/votes", self.h_votes_get)
        r.add_post("/v1/votes", self.h_votes_post)
        r.add_get("/v1/users/{user_id}/votes", self.h_user_votes)
        r.add_post("/v1/users/{user_id}/votes/server", self.h_user_vote_server)
        r.add_get("/v1/guilds/{guild_id}/voters", self.h_guild_voters)
        r.add_get("/v1/guilds/{guild_id}/plus", self.h_guild_plus)
        r.add_get("/v1/guilds/{guild_id}/voting", self.h_guild_voting)
        r.add_post("/v1/guilds/{guild_id}/voting/options", self.h_guild_voting_options)
        r.add_post("/v1/guilds/{guild_id}/voting/profile", self.h_guild_voting_profile)
        r.add_get("/v1/supporters", self.h_supporters)
        r.add_get("/v1/defaults", self.h_defaults_get)
        r.add_get("/v1/bans", self.h_bans_get)
        r.add_get("/v1/content-filter", self.h_content_filter_get)
        r.add_post("/v1/bans", self.h_bans_post)
        r.add_get("/v1/bot-settings", self.h_bot_settings_get)
        r.add_put("/v1/bot-settings", self.h_bot_settings_put)
        r.add_put("/v1/defaults", self.h_defaults_put)
        r.add_get("/v1/music", self.h_music)
        r.add_get("/v1/users/{user_id}/guilds", self.h_user_guilds)
        r.add_get("/v1/users/{user_id}/listening", self.h_user_listening)
        r.add_get("/v1/users/{user_id}/playlists", self.h_playlists)
        r.add_get("/v1/users/{user_id}/playlists/discover", self.h_playlists_discover)
        r.add_get("/v1/users/{user_id}/playlists/search", self.h_playlists_search)
        r.add_get("/v1/users/{user_id}/profiles/{owner_id}", self.h_profile)
        r.add_get("/v1/users/{user_id}/playlists/{owner_id}/{name}", self.h_playlist_view)
        r.add_post("/v1/users/{user_id}/playlists/action", self.h_playlist_action)
        r.add_get("/v1/guilds/{guild_id}/members/{user_id}", self.h_member)
        r.add_get("/v1/guilds/{guild_id}/music", self.h_guild_music)
        r.add_get("/v1/guilds/{guild_id}/music/events", self.h_guild_music_events)
        r.add_get("/v1/guilds/{guild_id}/moderation", self.h_moderation)
        r.add_get("/v1/guilds/{guild_id}/membersearch", self.h_member_search)
        r.add_post("/v1/guilds/{guild_id}/tags", self.h_tags_action)
        r.add_post("/v1/guilds/{guild_id}/schedules", self.h_schedules_action)
        r.add_post("/v1/guilds/{guild_id}/stickies", self.h_stickies_action)
        r.add_get("/v1/guilds/{guild_id}/health", self.h_health_get)
        r.add_post("/v1/guilds/{guild_id}/health", self.h_health_action)
        r.add_get("/v1/health/summary", self.h_health_summary)
        r.add_post("/v1/guilds/{guild_id}/rolemenus", self.h_rolemenus_action)
        r.add_post("/v1/guilds/{guild_id}/honeypot", self.h_honeypot_action)
        r.add_post("/v1/guilds/{guild_id}/welcome/card", self.h_welcome_card)
        r.add_post("/v1/guilds/{guild_id}/welcome/background", self.h_welcome_background)
        r.add_post("/v1/guilds/{guild_id}/moderation/action", self.h_moderation_action)
        self.add_form_routes(r)
        self.add_automation_routes(r)
        r.add_get("/v1/guilds/{guild_id}/appeal", self.h_appeal_form)
        r.add_post("/v1/guilds/{guild_id}/appeal", self.h_appeal_submit)
        r.add_post("/v1/guilds/{guild_id}/music/action", self.h_music_action)
        r.add_get("/v1/commands", self.h_commands)
        r.add_get("/v1/samples/{name}", self.h_sample)
        r.add_post("/v1/users/resolve", self.h_users_resolve)
        r.add_post("/v1/actions/reload", self.h_reload)
        r.add_post("/v1/actions/sync", self.h_sync)
        r.add_post("/v1/actions/loglevel", self.h_loglevel)
        r.add_post("/v1/actions/presence", self.h_presence)
        r.add_post("/v1/actions/avatar", self.h_avatar)
        r.add_post("/v1/actions/restart", self.h_restart)
        r.add_get("/v1/busy", self.h_busy)
        r.add_post("/v1/notify", self.h_notify)
        r.add_post("/v1/errors/take", self.h_errors_take)
        r.add_get("/v1/announce/channel/{channel_id}", self.h_announce_channel)
        r.add_post("/v1/announce", self.h_announce)
        r.add_post("/v1/data/{kind}/delete", self.h_data_delete)
        r.add_post("/v1/data/playlists/update", self.h_playlist_update)
        r.add_get("/v1/guilds/{guild_id}/reactionroles", self.h_rr_overview)
        r.add_post("/v1/guilds/{guild_id}/reactionroles/add", self.h_rr_add)
        r.add_post("/v1/guilds/{guild_id}/reactionroles/create", self.h_rr_create)
        r.add_post("/v1/guilds/{guild_id}/reactionroles/remove", self.h_rr_remove)
        r.add_get("/v1/newsletter", self.h_newsletter_overview)
        r.add_post("/v1/newsletter/test", self.h_newsletter_test)
        r.add_post("/v1/newsletter/send", self.h_newsletter_send)
        r.add_post("/v1/newsletter/{send_id}/resume", self.h_newsletter_resume)
        r.add_post("/v1/newsletter/cancel", self.h_newsletter_cancel)
        return app

    @web.middleware
    async def _middleware(self, request: web.Request, handler):
        supplied = request.headers.get("Authorization", "")
        expected = f"Bearer {self._token}"
        if not self._token or not hmac.compare_digest(supplied.encode(), expected.encode()):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            if await self._acting_user_banned(request):
                return web.json_response({"error": "You can't use this bot.", "banned": True}, status=403)
            return await handler(request)
        except BridgeError as exc:
            return web.json_response({"error": exc.message, **({"field": exc.field} if exc.field else {}),
                                      **({"conflicts": exc.conflicts} if exc.conflicts else {})}, status=exc.status)
        except playlist_store.PlaylistError as exc:
            # The store's messages use `backticks` for Discord; plain quotes read better on a web page.
            return web.json_response({"error": str(exc).replace("`", '"')}, status=400)
        except (SettingsValidationError, newsletter_store.NewsletterError, reaction_role_store.ReactionRoleError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except web.HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - report, never crash the bot
            log.exception("Panel bridge request failed: %s %s", request.method, request.path)
            # the detail stays in the log: the panel shows this text to whoever is using the site
            return web.json_response({"error": "The bot ran into a problem with that. It has been logged."}, status=500)

    # Routes where a user ID is someone looked at, never someone acting.
    BAN_EXEMPT_PREFIXES = ("/v1/bans", "/v1/users/resolve")
    # Routes whose {user_id} in the path is someone looked up (a name in the logs, the
    # account switch), not the person acting: a banned person's id there is fine.
    LOOKUP_ROUTES = ("/v1/guilds/{guild_id}/members/{user_id}",)

    async def _acting_user_banned(self, request: web.Request) -> bool:
        """Whether the request is made for a banned person (owner decision
        2026-12-03: a banned person can't use the website either). The person
        acting is named by `user_id` or `actor_id` in the path, the query or a
        JSON body. The bot's owner is never refused."""
        if request.path.startswith(self.BAN_EXEMPT_PREFIXES) or not bot_bans.banned_user_ids(self.storage):
            return False
        route = getattr(getattr(request.match_info, "route", None), "resource", None)
        looked_up = request.method == "GET" and getattr(route, "canonical", None) in self.LOOKUP_ROUTES
        candidates = [None if looked_up else request.match_info.get("user_id"), request.query.get("user_id"), request.query.get("actor_id")]
        if request.method in ("POST", "PUT", "PATCH") and request.content_type == "application/json" and request.can_read_body:
            try:
                body = await request.json()  # aiohttp keeps the bytes, so the handler can read it again
            except Exception:  # noqa: BLE001 - the handler reports a bad body itself
                body = None
            if isinstance(body, dict):
                candidates += [body.get("user_id"), body.get("actor_id")]
        owner = getattr(getattr(self.bot, "config", None), "owner_id", None)
        for raw in candidates:
            if raw is None or not is_digits(str(raw)) or int(raw) == owner:
                continue
            if bot_bans.user_ban(self.storage, int(raw)):
                return True
        return False

    async def h_bans_get(self, request: web.Request) -> web.Response:
        rows = bot_bans.all_bans(self.storage)
        for row in rows:
            row["target_id"] = str(row["target_id"])
            row["created_by"] = str(row["created_by"]) if row.get("created_by") else None
            if row["kind"] == "server":
                guild = self.bot.get_guild(int(row["target_id"]))
                row["present"] = guild is not None
            else:
                row["owns"] = [{"id": str(g.id), "name": g.name} for g in self.bot.guilds if g.owner_id == int(row["target_id"])]
        return web.json_response({"bans": rows, "banned_user_ids": bot_bans.banned_user_ids(self.storage)})

    async def h_content_filter_get(self, request: web.Request) -> web.Response:
        """The content filter's refusals for the owner panel: who, where, which check, never the material."""
        rows = content_filter.recent(self.storage, 200)
        for row in rows:
            for key in ("guild_id", "channel_id", "user_id"):
                row[key] = str(row[key]) if row.get(key) else None
            guild = self.bot.get_guild(int(row["guild_id"])) if row["guild_id"] else None
            row["guild_name"] = guild.name if guild else None
        return web.json_response({"refusals": rows, "models_ready": content_filter.models_ready()})

    async def h_bans_post(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        action, kind, target = str(body.get("action", "")), str(body.get("kind", "")), str(body.get("target_id", "")).strip()
        cog = self.bot.get_cog("Bans")
        try:
            if action == "ban":
                if cog is None:
                    raise BridgeError(503, "The bans part of the bot isn't running.")
                created_by = int(body["created_by"]) if is_digits(str(body.get("created_by", ""))) else None
                found = cog.ban_and_enforce(kind, target, reason=str(body.get("reason", "")), created_by=created_by)
                return web.json_response({"ban": {**found, "target_id": str(found["target_id"])},
                                          "detail": f"Banned {kind} {found['target_id']}" + (f" ({found['name']})" if found["name"] else "")})
            if action == "lift":
                found = bot_bans.lift(self.storage, kind, target)
                if found is None:
                    raise BridgeError(404, f"That {kind or 'ban'} isn't banned.")
                log.info("Panel lifted the %s ban on %s", kind, target)
                return web.json_response({"ban": {**found, "target_id": str(found["target_id"])}, "detail": f"Lifted the ban on {kind} {target}"})
        except bot_bans.BanError as exc:
            raise BridgeError(400, str(exc)) from exc
        raise BridgeError(400, "Unknown action.")

    # ---------- helpers ----------

    @property
    def storage(self):
        return self.bot.storage_path

    def _guild(self, request: web.Request) -> discord.Guild:
        raw = request.match_info["guild_id"]
        guild = self.bot.get_guild(int(raw)) if is_digits(raw) else None
        if guild is None:
            raise BridgeError(404, "The bot is not in a server with that ID.")
        return guild

    @staticmethod
    async def _json(request: web.Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise BridgeError(400, "Body must be JSON.") from exc
        if not isinstance(body, dict):
            raise BridgeError(400, "Body must be a JSON object.")
        return body

    def _guild_summary(self, guild: discord.Guild) -> dict[str, Any]:
        me = guild.me
        return {
            "id": str(guild.id),
            "name": guild.name,
            "icon": _asset_url(guild.icon),
            "member_count": guild.member_count or 0,
            "owner_id": str(guild.owner_id) if guild.owner_id else None,
            "created_at": _iso(guild.created_at),
            "joined_at": _iso(me.joined_at) if me else None,
            "unavailable": bool(guild.unavailable),
            "voice_active": guild.voice_client is not None,
        }

    def _presence_dict(self) -> dict[str, str] | None:
        if self._presence is not None:
            return self._presence
        activity = self.bot.activity
        if activity is None or not getattr(activity, "name", None):
            return None
        kind = getattr(getattr(activity, "type", None), "name", "playing")
        return {"type": kind, "text": str(activity.name)}

    # ---------- read endpoints ----------

    async def h_status(self, request: web.Request) -> web.Response:
        bot = self.bot
        latency = bot.latency
        latency_ms = None if (latency is None or math.isnan(latency) or math.isinf(latency)) else round(latency * 1000, 1)
        memory = self._process.memory_info()
        user = bot.user
        config = bot.config
        return web.json_response(
            {
                "ready": bot.is_ready(),
                "user": {
                    "id": str(user.id),
                    "name": str(user),
                    "avatar": _asset_url(user.display_avatar),
                }
                if user
                else None,
                "latency_ms": latency_ms,
                "started_at": _iso(bot.start_time),
                "commit": getattr(bot, "boot_commit", None),  # the commit the bot started from (utils/boot_commit.py)
                "guild_count": len(bot.guilds),
                "member_total": sum(g.member_count or 0 for g in bot.guilds),
                "cached_users": len(bot.users),
                "voice_sessions": len(bot.voice_clients),
                "process": {
                    "pid": self._process.pid,
                    "rss_bytes": memory.rss,
                    "cpu_percent": self._process.cpu_percent(None),
                    "threads": self._process.num_threads(),
                    "started_at": self._process.create_time(),
                },
                "python": platform.python_version(),
                "discord_py": discord.__version__,
                "log_level": logging.getLevelName(logging.getLogger().getEffectiveLevel()),
                "extensions": sorted(bot.extensions.keys()),
                "presence": self._presence_dict(),
                "features": {
                    "weather": bool(getattr(config, "weather_enabled", False)),
                    "giphy": bool(getattr(config, "giphy_enabled", False)),
                },
                "owner_id": str(config.owner_id),
                # so a panel can tell it is talking to the bot whose data it reads (F-52)
                "storage_path": str(Path(bot.storage_path).resolve()),
                "beta": bool(getattr(config, "beta", False)),
                "invite_url": self._invite_url(),
                "support_invite": getattr(config, "support_server_invite", "") or "",
                "time": time.time(),
            }
        )

    async def h_guilds(self, request: web.Request) -> web.Response:
        return web.json_response({"guilds": [self._guild_summary(g) for g in self.bot.guilds]})

    async def h_guild(self, request: web.Request) -> web.Response:
        guild = self._guild(request)
        me = guild.me
        owner = guild.owner
        permissions = me.guild_permissions if me else discord.Permissions.none()
        members = guild.members
        bots = sum(1 for m in members if m.bot)

        channels = []
        for channel in sorted(guild.channels, key=lambda c: (c.position, c.id)):
            channels.append(
                {
                    "id": str(channel.id),
                    "name": channel.name,
                    "type": channel.type.name,
                    "category": channel.category.name if channel.category else None,
                    "position": channel.position,
                    "nsfw": bool(getattr(channel, "nsfw", False)),
                }
            )
        roles = [
            {
                "id": str(role.id),
                "name": role.name,
                "color": f"#{role.color.value:06x}" if role.color.value else None,
                "position": role.position,
                "managed": role.managed,
                "members": len(role.members),
                "elevated": bool(role.permissions.administrator or role.permissions.manage_guild),
            }
            for role in sorted(guild.roles, key=lambda r: r.position, reverse=True)
            if not role.is_default()
        ]

        detail = self._guild_summary(guild)
        detail.update(
            {
                "owner_name": str(owner) if owner else None,
                "description": guild.description,
                "humans": max(0, len(members) - bots) if members else None,
                "bots": bots if members else None,
                "boost_tier": guild.premium_tier,
                "boosts": guild.premium_subscription_count or 0,
                "locale": str(guild.preferred_locale),
                "features": sorted(guild.features),
                "channels": channels,
                "roles": roles,
                "emoji_count": len(guild.emojis),
                "bot_nick": me.nick if me else None,
                "bot_permissions": {
                    "administrator": permissions.administrator,
                    "manage_guild": permissions.manage_guild,
                    "manage_roles": permissions.manage_roles,
                    "manage_channels": permissions.manage_channels,
                    "kick_members": permissions.kick_members,
                    "ban_members": permissions.ban_members,
                    "moderate_members": permissions.moderate_members,
                    "manage_messages": permissions.manage_messages,
                    "create_instant_invite": permissions.create_instant_invite,
                    "connect": permissions.connect,
                    "speak": permissions.speak,
                },
            }
        )
        return web.json_response(detail)

    async def h_settings_get(self, request: web.Request) -> web.Response:
        raw = request.match_info["guild_id"]
        if not is_digits(raw):
            raise BridgeError(400, "Invalid server ID.")
        return web.json_response({"settings": get_guild_settings(self.storage, int(raw)),
                                  "join_role_automation": join_role_automation(self.storage, int(raw))})

    async def h_settings_put(self, request: web.Request) -> web.Response:
        raw = request.match_info["guild_id"]
        if not is_digits(raw):
            raise BridgeError(400, "Invalid server ID.")
        body = await self._json(request)
        defaults = get_default_settings(self.storage)
        before = get_guild_settings(self.storage, int(raw))
        submitted = body.get("settings")
        if body.get("base") is not None:
            submitted = self._changes_since(before, submitted, body.get("base"), defaults)
        cleaned = sync_command_modules(before, validate_settings(submitted, defaults))
        for key in RETIRED_KEYS:
            cleaned[key] = before.get(key, defaults.get(key))
        if cleaned.get("welcome_card_background") == "image" and welcome_card.read_background(self.storage, raw) is None:
            cleaned["welcome_card_background"] = "gradient"  # nothing was uploaded to show
        self._ids_exist(self.bot.get_guild(int(raw)), before, cleaned)
        if body.get("user_id") is not None:
            self._may_change(int(raw), self._user_id(request, str(body.get("user_id", ""))), before, cleaned)
        # Goes through the bot's own save path so its in-memory cache updates
        # immediately - the change is live for the very next command.
        save_guild_settings(self.storage, int(raw), cleaned)
        log.info("Panel updated settings for guild %s", raw)
        guild = self.bot.get_guild(int(raw))
        if guild is not None:
            try:  # a fix made on the settings page clears its Server health problem right away
                self._health_scan(guild)
            except Exception:  # noqa: BLE001 - the save stands either way
                log.exception("Health scan after a settings save in guild %s", raw)
        return web.json_response({"before": before, "settings": get_guild_settings(self.storage, int(raw))})

    @staticmethod
    def _ids_exist(guild: discord.Guild | None, before: dict[str, Any], after: dict[str, Any]) -> None:
        """A channel or role ID a save adds must be one of this server's (F-67).
        IDs already stored are left alone, so a deleted channel never blocks a
        save; a server the bot has left can't be checked and isn't."""
        if guild is None:
            return
        for key in sorted(ID_LIST_KEYS | ID_SCALAR_KEYS | SETTING_IDS | SETTING_ID_LISTS):
            if key in RETIRED_KEYS:
                continue
            if key.endswith(("channel_id", "channel_ids", "channels")):
                kind, find = "channel", getattr(guild, "get_channel_or_thread", guild.get_channel)
            elif key.endswith(("role_id", "roles")):
                kind, find = "role", guild.get_role
            else:
                continue  # users need not be members
            old, new = before.get(key), after.get(key)
            known = {str(v) for v in (old if isinstance(old, list) else [old]) if v}
            for item in new if isinstance(new, list) else [new]:
                if item and str(item) not in known and find(int(item)) is None:
                    raise BridgeError(400, f"{key}: there is no {kind} with ID {item} in this server.", field=key)

    @staticmethod
    def _changes_since(current: dict[str, Any], submitted: Any, base: Any, defaults: dict[str, Any]) -> dict[str, Any]:
        """A save that names the values its page started from (`base`): apply
        only what it changes, onto the settings as they are now, so a change
        made elsewhere in the meantime (a Discord command, another admin)
        survives. A setting this save changes that was also changed since the
        page was opened is a conflict: nothing is saved (409). Keys without a
        starting value are written as given."""
        if not isinstance(submitted, dict) or not isinstance(base, dict):
            raise SettingsValidationError("Settings must be an object.")
        unknown = sorted((set(submitted) | set(base)) - set(defaults))
        if unknown:
            raise SettingsValidationError(f"Unknown setting(s): {', '.join(unknown)}")
        # compare in the shapes the bot stores ("123" and 123 are the same ID)
        wanted = validate_settings({**current, **submitted}, defaults)
        started = validate_settings({**current, **{k: v for k, v in base.items() if k in submitted}}, defaults)

        def norm(value: Any) -> Any:
            return [str(v) for v in value] if isinstance(value, list) else value

        result = dict(current)
        conflicts = []
        for key, value in submitted.items():
            if key in base:
                new, old, now = norm(wanted[key]), norm(started[key]), norm(current.get(key, defaults[key]))
                if new == old:
                    continue  # this save leaves it as the page showed it
                if now != old and now != new:
                    conflicts.append(key)
                    continue
            result[key] = value
        if conflicts:
            raise BridgeError(409, f"Someone changed {', '.join(sorted(conflicts))} since this page was opened. "
                                   "Reload the page to see the current values, then make your change again.",
                              conflicts=sorted(conflicts))
        return result

    def _may_change(self, guild_id: int, user_id: int, before: dict[str, Any], after: dict[str, Any]) -> None:
        """Refuse a settings save that changes more than this person may. The
        website names who is saving; the owner panel does not, and may change
        anything. Who can open which page is for administrators alone to
        decide, the command switches need the Commands area, everything else
        the Modules area."""
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            raise BridgeError(404, "The bot is not in a server with that ID.")
        changed = {key for key in after if before.get(key) != after.get(key)}
        if not changed:
            return
        standing = self._member_access(guild, user_id)
        if not standing["member"]:
            raise BridgeError(403, "You are not a member of this server.")
        self._check_role_settings(guild, guild.get_member(user_id), before, after, changed)
        if standing["admin"]:
            return
        if any(key.startswith(site_access.PREFIX) for key in changed):
            raise BridgeError(403, "Only an administrator can change who may open which page.")
        # a module's switch also turns its commands on or off, so the Modules area covers that much
        area = "commands" if changed <= {"blocked_commands"} else "modules"
        if not standing["access"][area]["manage"]:
            raise BridgeError(403, "You don't have the permission this server asks for to change that on the website.")

    # Settings that name roles. The bot hands out the granted ones itself, so they get the same
    # rules as a reaction role, and never a moderation role: everyone pressing a button gets it.
    # The others are checked for rank only, so nobody picks a role above their own.
    GRANTED_ROLE_SETTINGS = ("verify_role_id",)
    RANKED_ROLE_SETTINGS = ("music_djadmin_role_id", "automod_exempt_roles", "honeypot_exempt_roles")

    def _check_role_settings(self, guild: discord.Guild, member: discord.Member, before: dict[str, Any],
                             after: dict[str, Any], changed: set[str]) -> None:
        """Refuse a save that points a role setting at a role this person may
        not pick. Only roles that are new in this save are checked, so a role
        an owner chose earlier never blocks someone else's unrelated save."""
        def new_roles(key: str) -> list[discord.Role]:
            old, new = before.get(key), after.get(key)
            old_ids = {str(v) for v in (old if isinstance(old, list) else [old]) if v}
            new_ids = [str(v) for v in (new if isinstance(new, list) else [new]) if v]
            roles = (guild.get_role(int(v)) for v in new_ids if v not in old_ids and is_digits(v))
            return [role for role in roles if role is not None]

        for key in self.GRANTED_ROLE_SETTINGS:
            if key not in changed:
                continue
            for role in new_roles(key):
                problem = self._rr_role_problem(guild, role, member)
                if problem is None and role.permissions.value & discord.Permissions.elevated().value:
                    problem = f"{role.name} carries moderation permissions, so it can't be given out automatically."
                if problem:
                    raise BridgeError(403, problem)
        if member.id == guild.owner_id:
            return
        for key in self.RANKED_ROLE_SETTINGS:
            if key not in changed:
                continue
            for role in new_roles(key):
                if role >= member.top_role:
                    raise BridgeError(403, f"{role.name} is at or above your own highest role.")

    async def h_defaults_get(self, request: web.Request) -> web.Response:
        return web.json_response({"settings": get_default_settings(self.storage)})

    async def h_defaults_put(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        before = get_default_settings(self.storage)
        cleaned = validate_settings(body.get("settings"), before)
        path = self.storage / "settings" / "default.yml"
        temp = path.with_suffix(".yml.tmp")
        with temp.open("w", encoding="utf-8") as handle:
            yaml.safe_dump(cleaned, handle, sort_keys=False, allow_unicode=True)
        os.replace(temp, path)
        clear_settings_caches()
        log.info("Panel updated the default settings template")
        return web.json_response({"before": before, "settings": get_default_settings(self.storage)})

    def _bot_settings(self) -> dict[str, Any]:
        """Settings for the whole bot (utils/bot_settings.py), with the music
        sessions that stay in voice right now, which the first of them caps."""
        music = self.bot.get_cog("Music")
        staying = []
        for guild_id, state in (getattr(music, "guild_states", {}) or {}).items():
            session = getattr(state, "session", None)
            guild = self.bot.get_guild(guild_id)
            voice_client = getattr(guild, "voice_client", None)
            if session is None or not session.stays or voice_client is None or not voice_client.is_connected():
                continue
            staying.append({"guild_id": str(guild_id), "guild_name": guild.name, "channel": getattr(voice_client.channel, "name", None),
                            "automation": session.automation_name})
        return {"settings": bot_settings.all_settings(self.storage), "stay_sessions": staying}

    async def h_bot_settings_get(self, request: web.Request) -> web.Response:
        return web.json_response(self._bot_settings())

    async def h_bot_settings_put(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        key, value = str(body.get("key", "")), body.get("value")
        before = {s["key"]: s["value"] for s in bot_settings.all_settings(self.storage)}.get(key)
        try:
            bot_settings.set_value(self.storage, key, value)
        except ValueError as exc:
            raise BridgeError(400, str(exc)) from exc
        log.info("Panel set the bot setting %s to %s", key, value)
        return web.json_response({"before": before, **self._bot_settings()})

    def _music_session(self, guild: discord.Guild) -> dict[str, Any] | None:
        """The guild's live voice session as plain data, or None if the bot
        isn't in voice there."""
        voice_client = guild.voice_client
        if voice_client is None:
            return None
        music = self.bot.get_cog("Music")
        states = getattr(music, "guild_states", {}) if music else {}
        state = states.get(guild.id)
        channel = getattr(voice_client, "channel", None)

        def track_dict(track) -> dict[str, Any] | None:
            if track is None:
                return None
            return {
                "title": track.title,
                "url": track.webpage_url,
                "uploader": track.uploader,
                "duration": track.duration,
                "thumbnail": track.thumbnail,
                "requested_by": track.requested_by_name,
                "live": bool(getattr(track, "is_live", False)),
            }

        queue = list(state.queue) if state else []
        position = music.playback_position(guild) if music is not None and hasattr(music, "playback_position") else None
        return {
            "position": round(position, 1) if position is not None else None,
            "autoplay": bool(get_guild_settings(self.storage, guild.id).get("music_autoplay", False)),
            "guild_id": str(guild.id),
            "guild_name": guild.name,
            "guild_icon": _asset_url(guild.icon),
            "channel": channel.name if channel else None,
            "listeners": sum(1 for m in channel.members if not m.bot) if channel else 0,
            "playing": bool(voice_client.is_playing()),
            "paused": bool(voice_client.is_paused()),
            "volume": round(state.volume * 100) if state else None,
            "loop": state.loop_mode if state else "off",
            "current": track_dict(state.current) if state else None,
            "queue_length": len(queue),
            "queue": [track_dict(t) for t in queue[:MAX_QUEUE_ITEMS_REPORTED]],
            # an automation started this session (its name), and whether it stays in voice on its own
            "automation": state.session.automation_name if state and getattr(state, "session", None) else None,
            "stays": bool(state and getattr(state, "session", None) and state.session.stays),
            "notice": self._music_notice(state),
        }

    @staticmethod
    def _music_notice(state) -> dict[str, Any] | None:
        """The player's last skip notice while it is fresh, for the web player to show once."""
        notice = getattr(state, "notice", None) if state else None
        if not notice or time.monotonic() - notice[2] > MUSIC_NOTICE_SECONDS:
            return None
        return {"id": notice[0], "text": notice[1]}

    async def h_music(self, request: web.Request) -> web.Response:
        sessions = []
        for voice_client in self.bot.voice_clients:
            guild = getattr(voice_client, "guild", None)
            session = self._music_session(guild) if guild is not None else None
            if session is not None:
                sessions.append(session)
        return web.json_response({"sessions": sessions})

    # ---------- per-user access (for the public site) ----------

    def _invite_url(self) -> str:
        """Same permission set as the invite link in /about (cogs/info.py)."""
        application_id = getattr(self.bot, "application_id", None)
        if not application_id:
            return ""
        return discord.utils.oauth_url(
            application_id,
            permissions=discord.Permissions(
                manage_roles=True, manage_channels=True, kick_members=True, ban_members=True,
                manage_nicknames=True, moderate_members=True, view_audit_log=True, send_messages=True,
                embed_links=True, attach_files=True, read_message_history=True, add_reactions=True,
                connect=True, speak=True, manage_messages=True, create_instant_invite=True,
            ),
            scopes=("bot", "applications.commands"),
        )

    @staticmethod
    def _user_id(request: web.Request, source: str | None = None) -> int:
        raw = source if source is not None else request.match_info.get("user_id", "")
        if not is_digits(str(raw)):
            raise BridgeError(400, "A user ID is required.")
        return int(raw)

    def _member_access(self, guild: discord.Guild, user_id: int) -> dict[str, Any]:
        """What a user is to a guild, from the bot's own member cache. `admin`
        matches the bot's /settings gate (Administrator), plus the guild owner."""
        member = guild.get_member(user_id)
        if member is None:
            return {"member": False, "owner": False, "admin": False, "access": site_access.no_access()}
        is_owner = guild.owner_id == member.id
        return {
            "member": True,
            "owner": is_owner,
            "admin": bool(is_owner or member.guild_permissions.administrator),
            # what the server lets this person open on its pages (utils/site_access.py)
            "access": site_access.access_for(member.guild_permissions, get_guild_settings(self.storage, guild.id), is_owner=is_owner),
            "name": member.display_name,
        }

    def _music_access(self, guild: discord.Guild, user_id: int, command: str | None = None) -> tuple[bool, str]:
        """Whether this user may control playback right now. The same gate as
        the Discord music remote (cogs/music.py check_remote_access): the bot is
        in voice, the user is in that channel, and DJ mode applies. A command
        the server has disabled stays disabled here too."""
        member = guild.get_member(user_id)
        if member is None:
            return False, "You are not a member of this server."
        if not self._web_enabled(guild, "web_player_enabled"):
            return False, WEB_PLAYER_OFF
        voice_client = guild.voice_client
        if voice_client is None or not voice_client.is_connected() or voice_client.channel is None:
            return False, "The bot is not in a voice channel right now."
        if not self._can_see_voice(guild, user_id):
            return False, HIDDEN_VOICE
        if member.voice is None or member.voice.channel != voice_client.channel:
            return False, f"Join {voice_client.channel.name} to control the music."

        refusal = self._command_refusal(guild, member, command) or self._session_refusal(member, adds=command in ("music play", "playlist play"))
        return not refusal, refusal

    def _session_refusal(self, member: discord.Member, *, adds: bool = False) -> str:
        """An automation's music session whose author chose who may change it
        (cogs/music.py session_refusal), or "" when this member may."""
        music = self.bot.get_cog("Music")
        check = getattr(music, "session_refusal", None)
        return (check(member, adds=adds) or "") if check is not None else ""

    @staticmethod
    def _can_see_voice(guild: discord.Guild, user_id: int) -> bool:
        """Whether this member can see the voice channel the bot is in (or the
        bot isn't in one). Someone who can't see it doesn't learn its name,
        who is listening or what is queued from the website either (F-53)."""
        channel = getattr(guild.voice_client, "channel", None)
        if channel is None:
            return True
        member = guild.get_member(user_id)
        if member is None:
            return False
        check = getattr(channel, "permissions_for", None)
        return True if check is None else bool(check(member).view_channel)  # every real channel has permissions_for

    def _autoplay_access(self, guild: discord.Guild, user_id: int) -> tuple[bool, str]:
        """Whether this user may switch autoplay from the website: those who
        can manage the server. Autoplay is a server setting (the music_autoplay
        key, on the /settings Music page), not a command, so no disabled
        command stands in the way."""
        member = guild.get_member(user_id)
        if member is None:
            return False, "You are not a member of this server."
        if not self._web_enabled(guild, "web_player_enabled"):
            return False, WEB_PLAYER_OFF
        if not member.guild_permissions.manage_guild:
            return False, "Only people who can manage the server can change autoplay."
        return True, ""

    def _web_enabled(self, guild: discord.Guild, key: str) -> bool:
        """A server's website switches: web_player_enabled, web_join_enabled,
        web_discovery_enabled. All default to on."""
        settings = get_guild_settings(self.storage, guild.id)
        if key != "web_discovery_enabled" and not settings.get("music_enabled", True):
            return False  # the Music module is off, so there is no player to show
        return bool(settings.get(key, True))

    def _command_refusal(self, guild: discord.Guild, member: discord.Member, command: str | None) -> str:
        """Why this server's settings stop the member from using a music
        command (disabled command, DJ mode), or "" if they don't."""
        settings = get_guild_settings(self.storage, guild.id)
        if command and blocking_entry(command, settings.get("blocked_commands")) is not None:
            return f"/{command} is disabled in this server."
        if settings.get("music_dj_enabled"):
            role_name = str(settings.get("music_dj_role_name", "dj"))
            djadmin = str(settings.get("music_djadmin_role_id") or "")
            has_dj = any(role.name == role_name for role in member.roles)
            has_djadmin = is_digits(djadmin) and any(role.id == int(djadmin) for role in member.roles)
            if not (has_dj or has_djadmin):
                return f"DJ mode is on. You need the {role_name} role."
        return ""

    def _join_target(self, guild: discord.Guild, user_id: int) -> tuple[Any, str]:
        """The voice channel this user could bring the bot to right now (what
        /music join would do), or None and why not. The reason is "" when the
        bot is simply already in their channel. The bot is never pulled out of
        a channel where it has music playing, paused or queued."""
        member = guild.get_member(user_id)
        if member is None:
            return None, "You are not a member of this server."
        if not self._web_enabled(guild, "web_player_enabled"):
            return None, WEB_PLAYER_OFF
        if not self._web_enabled(guild, "web_join_enabled"):
            return None, "Bringing the bot into a voice channel from the website is turned off for this server."
        channel = getattr(getattr(member, "voice", None), "channel", None)
        if channel is None:
            return None, "Join a voice channel in Discord first."
        voice_client = guild.voice_client
        if voice_client is not None and voice_client.is_connected() and voice_client.channel is not None:
            if voice_client.channel == channel:
                return None, ""
            music = self.bot.get_cog("Music")
            state = getattr(music, "guild_states", {}).get(guild.id) if music else None
            if voice_client.is_playing() or voice_client.is_paused() or (state and (state.current or state.queue)):
                return None, f"The bot is already playing music in {voice_client.channel.name}."
        refusal = self._command_refusal(guild, member, "music join") or self._session_refusal(member)
        return (None, refusal) if refusal else (channel, "")

    async def _music_join(self, guild: discord.Guild, user_id: int, music: Any) -> web.Response:
        channel, reason = self._join_target(guild, user_id)
        if channel is None and reason:
            raise BridgeError(403, reason)
        if channel is None:
            detail = f"Already in {guild.voice_client.channel.name}"
        else:
            try:
                voice_client = await music.connect_to_channel(guild, channel)
            except RuntimeError as exc:
                raise BridgeError(409, str(exc)) from exc
            # Nothing is queued yet: leave again if it stays that way.
            if not (voice_client.is_playing() or voice_client.is_paused()):
                await music.schedule_idle_disconnect(guild.id)
            detail = f"Joined {channel.name}"
            log.info("Panel music action join in guild %s by user %s", guild.id, user_id)
        return web.json_response({"ok": True, "detail": detail, "session": self._music_session(guild)})

    async def h_user_guilds(self, request: web.Request) -> web.Response:
        """Every guild the bot shares with this user, with their standing in each."""
        user_id = self._user_id(request)
        guilds = []
        try:  # the Server health badge on admins' server cards
            broken = health.broken_counts(self.storage, [g.id for g in self.bot.guilds])
        except Exception:  # noqa: BLE001 - the cards work without it
            log.exception("Health counts for the server list")
            broken = {}
        for guild in self.bot.guilds:
            access = self._member_access(guild, user_id)
            if not access["member"]:
                continue
            summary = self._guild_summary(guild)
            session = (self._music_session(guild) if self._web_enabled(guild, "web_player_enabled") and self._can_see_voice(guild, user_id)
                       else None)
            summary["voice_active"] = session is not None
            summary.update(
                {
                    "owner": access["owner"],
                    "admin": access["admin"],
                    "now_playing": (session["current"] or {}).get("title") if session else None,
                    "voice_channel": session["channel"] if session else None,
                    # Whether this user could control playback here right now
                    # (in the bot's voice channel, DJ mode allowing).
                    "can_control": self._music_access(guild, user_id)[0] if session else False,
                    # The user's own voice channel here, if the bot could be
                    # brought into it right now.
                    "join_channel": getattr(self._join_target(guild, user_id)[0], "name", None),
                    "health_broken": broken.get(guild.id, 0) if access["admin"] else 0,
                }
            )
            try:  # the tier badge and streak on the site's server cards (owner, 2026-12-08)
                summary["tier"] = tiers.tier(guild.id)
                summary["tier_label"] = tiers.tier_label(guild.id)  # Free Plus, Paid Plus or Premium Plus (UX-113)
                summary["streak"] = int(votes.server_streak(self.storage, guild.id).get("streak") or 0)
            except Exception:  # noqa: BLE001 - the card works without them
                log.exception("Tier or streak for guild %s", guild.id)
            guilds.append(summary)
        guilds.sort(key=lambda g: (not g["voice_active"], g["name"].lower()))
        return web.json_response({"guilds": guilds})

    async def h_user_listening(self, request: web.Request) -> web.Response:
        """Where this user is listening right now: the guild whose voice
        channel they share with the bot while a track is loaded (paused
        counts), or None. Only walks the live voice sessions, so the site can
        ask on every page."""
        user_id = self._user_id(request)
        for voice_client in self.bot.voice_clients:
            guild = getattr(voice_client, "guild", None)
            channel = getattr(voice_client, "channel", None)
            if guild is None or channel is None or not any(getattr(m, "id", None) == user_id for m in channel.members):
                continue
            if not self._web_enabled(guild, "web_player_enabled"):
                continue
            session = self._music_session(guild)
            if session and session["current"]:
                return web.json_response(
                    {
                        "listening": {
                            "guild_id": session["guild_id"],
                            "guild_name": session["guild_name"],
                            "channel": session["channel"],
                            "title": session["current"]["title"],
                            "paused": session["paused"],
                        }
                    }
                )
        return web.json_response({"listening": None})

    async def h_member(self, request: web.Request) -> web.Response:
        guild = self._guild(request)
        access = self._member_access(guild, self._user_id(request))
        access["guild"] = self._guild_summary(guild)
        return web.json_response(access)

    def _shared_session(self, guild: discord.Guild) -> tuple[dict[str, Any] | None, str]:
        """The guild's session and its change key (the session without the
        position, which always moves), shared by every stream of the guild
        within one tick instead of rebuilt by each."""
        now = time.monotonic()
        cached = self._stream_sessions.get(guild.id)
        if cached is not None and now - cached[0] < STREAM_TICK_SECONDS * 0.8:
            return cached[1], cached[2]
        session = self._music_session(guild)
        key = json.dumps({**session, "position": None} if session else None, sort_keys=True, default=str)
        self._stream_sessions[guild.id] = (now, session, key)
        if len(self._stream_sessions) > 1000:  # forget guilds nobody watches any more
            self._stream_sessions = {gid: item for gid, item in self._stream_sessions.items() if now - item[0] < 60}
        return session, key

    _NO_SESSION: Any = object()

    def _music_view(self, guild: discord.Guild, user_id: int, session: Any = _NO_SESSION) -> dict[str, Any]:
        """A member's view of this server's player: what the website shows.
        `session` is the guild's session when the caller already has it."""
        if not self._web_enabled(guild, "web_player_enabled"):
            return {"session": None, "can_control": False, "reason": WEB_PLAYER_OFF, "join_channel": None,
                    "queue_limit": self._queue_limit(guild.id), "disabled": True}
        can_control, reason = self._music_access(guild, user_id)
        sees = self._can_see_voice(guild, user_id)
        return {
            "session": (self._music_session(guild) if session is self._NO_SESSION else session) if sees else None,
            "hidden": not sees,  # the website leaves out this server's recent songs too (audit 5, F-236)
            "can_control": can_control,
            "can_autoplay": self._autoplay_access(guild, user_id)[0],
            "reason": reason,
            "join_channel": getattr(self._join_target(guild, user_id)[0], "name", None),
            "queue_limit": self._queue_limit(guild.id),
            "disabled": False,
        }

    async def h_guild_music(self, request: web.Request) -> web.Response:
        guild = self._guild(request)
        user_id = self._user_id(request, request.query.get("user_id", ""))
        if not self._member_access(guild, user_id)["member"]:
            raise BridgeError(403, "You are not a member of this server.")
        return web.json_response(self._music_view(guild, user_id))

    async def h_guild_music_events(self, request: web.Request) -> web.StreamResponse:
        """The same view as h_guild_music, as a server-sent event stream: a
        message whenever something changes, so the website doesn't have to
        poll. The position isn't part of "changed" (it always moves); a message
        goes out when it jumps (a seek) and with each heartbeat."""
        guild = self._guild(request)
        user_id = self._user_id(request, request.query.get("user_id", ""))
        if not self._member_access(guild, user_id)["member"]:
            raise BridgeError(403, "You are not a member of this server.")
        mine = self._streams.setdefault(user_id, set())
        if len(mine) >= STREAM_MAX_PER_USER or sum(len(tasks) for tasks in self._streams.values()) >= STREAM_MAX_TOTAL:
            raise BridgeError(429, "Too many live connections.")

        response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await response.prepare(request)
        task = asyncio.current_task()
        mine.add(task)
        started = time.monotonic()
        last_key, last_sent, expected = None, 0.0, None
        try:
            while time.monotonic() - started < STREAM_MAX_SECONDS:
                transport = request.transport
                if transport is None or transport.is_closing():
                    break  # the browser went away: free the slot now, not at the next write
                guild = self.bot.get_guild(guild.id)
                if guild is None or guild.get_member(user_id) is None:
                    break
                shared, shared_key = self._shared_session(guild)
                view = self._music_view(guild, user_id, shared)
                session = view["session"] or {}
                position, now = session.get("position"), time.monotonic()
                # only this member's own part is encoded per stream; the session's key is the guild's
                mine_key = json.dumps({k: v for k, v in view.items() if k != "session"}, sort_keys=True, default=str)
                key = (shared_key if view["session"] is not None else None, mine_key)
                jumped = position is not None and expected is not None and abs(position - expected(now)) > 1.5
                if key != last_key or jumped or now - last_sent >= STREAM_HEARTBEAT_SECONDS:
                    await response.write(b"data: " + json.dumps(view, default=str).encode() + b"\n\n")
                    last_key, last_sent = key, now
                    if position is not None:
                        rate = 1.0 if session.get("playing") else 0.0
                        expected = lambda at, p=position, t=now, r=rate: p + (at - t) * r  # noqa: E731
                    else:
                        expected = None
                await asyncio.sleep(STREAM_TICK_SECONDS)
        except (ConnectionError, asyncio.CancelledError):
            pass  # the browser went away, or the bridge is shutting down
        finally:
            mine.discard(task)
            if not mine:
                self._streams.pop(user_id, None)
        return response

    def _queue_limit(self, guild_id: int) -> int:
        music = self.bot.get_cog("Music")
        return music.effective_queue_limit(guild_id) if music else 0

    async def h_music_action(self, request: web.Request) -> web.Response:
        """One playback action on behalf of a website user. Each branch does
        what the matching /music command or remote button does."""
        guild = self._guild(request)
        body = await self._json(request)
        user_id = self._user_id(request, str(body.get("user_id", "")))
        action = str(body.get("action", ""))
        music = self.bot.get_cog("Music")
        if music is None:
            raise BridgeError(503, "Music is not available right now.")
        if action == "join":  # the one action that doesn't need the bot in voice already
            return await self._music_join(guild, user_id, music)
        if action == "autoplay":  # a server setting, not a playback control: who may change it is the command's own rule
            allowed, reason = self._autoplay_access(guild, user_id)
            if not allowed:
                raise BridgeError(403, reason)
            enabled = str(body.get("enabled", "")).lower() in ("true", "1", "on")
            update_guild_settings(self.storage, guild.id, {"music_autoplay": enabled})
            detail = "Autoplay on: similar tracks keep playing when the queue runs out" if enabled else "Autoplay off"
            return web.json_response({"ok": True, "detail": detail, "session": self._music_session(guild)})

        voice_client = guild.voice_client
        command = {
            "toggle": "music resume" if voice_client is not None and voice_client.is_paused() else "music pause",
            "skip": "music skip", "stop": "music stop", "shuffle": "music shuffle", "loop": "music loop",
            "volume": "music volume", "remove": "music remove", "move": "music move", "play": "music play",
            "playlist": "playlist play", "seek": "music seek",
        }.get(action)
        if command is None:
            raise BridgeError(400, "Unknown action.")
        allowed, reason = self._music_access(guild, user_id, command)
        if not allowed:
            raise BridgeError(403, reason)

        state = music.get_state(guild.id)
        member = guild.get_member(user_id)
        detail = ""

        def position(name: str) -> int:
            """A 1-based queue position, checked against the track the user
            was looking at so a stale page can't act on the wrong track."""
            raw = str(body.get(name, ""))
            if not is_digits(raw) or not 1 <= int(raw) <= len(state.queue):
                raise BridgeError(409, "The queue changed. Try again.")
            return int(raw)

        if action == "toggle":
            if voice_client.is_paused():
                voice_client.resume()
                detail = "Resumed"
            elif voice_client.is_playing():
                voice_client.pause()
                detail = "Paused"
            else:
                raise BridgeError(409, "Nothing is playing.")
        elif action == "skip":
            if not (voice_client.is_playing() or voice_client.is_paused()):
                raise BridgeError(409, "Nothing is playing.")
            detail = f"Skipped {state.current.title}" if state.current else "Skipped"
            state.skip_requested = True
            voice_client.stop()
        elif action == "stop":
            state.clear_queue()
            music.stop_playback_task(guild.id)
            voice_client.stop()
            music.queue_cleared(guild, member)
            await music.schedule_idle_disconnect(guild.id)  # the idle rule, as for /music stop (audit 5, F-260)
            detail = "Stopped playback and cleared the queue"
        elif action == "shuffle":
            items = list(state.queue)
            random.shuffle(items)
            state.queue = deque(items)
            detail = "Shuffled the queue"
        elif action == "loop":
            mode = str(body.get("mode", ""))
            if mode not in ("off", "track", "queue"):
                raise BridgeError(400, "Loop mode must be off, track or queue.")
            state.loop_mode = mode
            detail = f"Loop: {mode}"
        elif action == "volume":
            raw = str(body.get("percent", ""))
            if not is_digits(raw) or int(raw) > 100:
                raise BridgeError(400, "Volume must be between 0 and 100.")
            state.volume = int(raw) / 100
            source = getattr(voice_client, "source", None)
            if isinstance(source, discord.PCMVolumeTransformer):
                source.volume = state.volume
            detail = f"Volume {raw}%"
        elif action == "seek":
            raw = str(body.get("seconds", ""))
            if not is_digits(raw):
                raise BridgeError(400, "Seek needs a time in seconds.")
            try:
                track = music.seek(guild, int(raw))
            except RuntimeError as exc:
                raise BridgeError(409, str(exc)) from exc
            detail = f"Jumped to {int(raw) // 60}:{int(raw) % 60:02d} in {track.title}"
        elif action in ("remove", "move"):
            index = position("position")
            items = list(state.queue)
            if str(body.get("expect_title", items[index - 1].title)) != items[index - 1].title:
                raise BridgeError(409, "The queue changed. Try again.")
            track = items.pop(index - 1)
            if action == "move":
                target = str(body.get("to", ""))
                if not is_digits(target) or not 1 <= int(target) <= len(items) + 1:
                    raise BridgeError(409, "The queue changed. Try again.")
                items.insert(int(target) - 1, track)
                detail = f"Moved {track.title} to position {target}"
            else:
                detail = f"Removed {track.title}"
            state.queue = deque(items)
        elif action == "play":
            try:
                track = await music.extract_track(str(body.get("query", "")), requester=member, guild_id=guild.id)
            except RuntimeError as exc:
                raise BridgeError(409, str(exc)) from exc
            # Extraction can take seconds; the user may have left voice meanwhile.
            allowed, reason = self._music_access(guild, user_id, command)
            if not allowed:
                raise BridgeError(403, reason)
            voice_client = guild.voice_client
            voice_channel = getattr(voice_client, "channel", None) if voice_client else getattr(getattr(member, "voice", None), "channel", None)
            refusal = music.adult_refusal(track, voice_channel) if hasattr(music, "adult_refusal") else None
            if refusal:
                raise BridgeError(409, refusal.replace("`", ""))
            _, added = await music.enqueue_tracks(guild.id, [track])
            if added == 0:
                raise BridgeError(409, f"The queue is full. Maximum size is {music.effective_queue_limit(guild.id)}.")
            await music.start_playback_if_needed(guild)
            detail = f"Queued {track.title}"

        elif action == "playlist":
            from cogs.music import Track  # the cog's own track type, so the player loop treats these like any other

            owner_raw = str(body.get("owner_id") or user_id)
            if not is_digits(owner_raw):
                raise BridgeError(400, "Unknown playlist.")
            # Raises PlaylistError for a missing playlist or someone else's private one.
            playlist = playlist_store.get_visible_playlist(self.storage, int(owner_raw), str(body.get("name", "")), viewer_id=user_id)
            if not playlist["songs"]:
                raise BridgeError(409, f"{playlist['display_name']} has no songs.")
            songs = playlist["songs"]
            one = str(body.get("position") or "")
            if one:  # a single song from the playlist rather than all of it
                if not is_digits(one) or not 1 <= int(one) <= len(songs) or str(body.get("expect_title", songs[int(one) - 1].get("title"))) != str(songs[int(one) - 1].get("title")):
                    raise BridgeError(409, "That playlist changed. Reload the page and try again.")
                songs = [songs[int(one) - 1]]
            tracks = [Track.from_storage_dict(song, requester=member) for song in songs]
            _, added = await music.enqueue_tracks(guild.id, tracks)
            if added == 0:
                raise BridgeError(409, f"The queue is full. Maximum size is {music.effective_queue_limit(guild.id)}.")
            await music.start_playback_if_needed(guild)
            detail = f"Queued {tracks[0].title}" if one else f"Queued {added} of {len(tracks)} songs from {playlist['display_name']}"

        log.info("Panel music action %s in guild %s by user %s", action, guild.id, user_id)
        return web.json_response({"ok": True, "detail": detail, "session": self._music_session(guild)})

    @staticmethod
    def _required_permissions(command) -> list[str]:
        """Member permissions a command demands, read from its has_permissions
        check (discord.py keeps them in the check's closure)."""
        required = required_permissions(command)
        return [name.replace("_", " ").replace("guild", "server").title() for name in dict.fromkeys(required)]

    def _command_categories(self) -> tuple[list[dict[str, str]], dict[str, str]]:
        """The same grouping /help uses (cogs/help.py CATEGORY_DEFS), so the
        website and the bot never disagree about where a command lives."""
        try:
            from cogs.help import CATEGORY_DEFS
        except Exception:  # noqa: BLE001 - help cog renamed/removed: fall back to one bucket
            return [], {}
        categories = [{"key": key, "label": label} for key, _emoji, label, _names in CATEGORY_DEFS]
        by_root = {name: key for key, _emoji, _label, names in CATEGORY_DEFS for name in names}
        return categories, by_root

    @staticmethod
    def _command_module(qualified_name: str) -> dict[str, Any]:
        """Which module switches this command off with it, for the website's
        command list. `module_solo` marks a module that is this one command."""
        key = module_of(qualified_name)
        if key is None:
            return {"module": None}
        flag, title, commands_in = MODULES[key]
        return {"module": key, "module_flag": flag, "module_title": title, "module_solo": commands_in == (qualified_name,)}

    # ---------- welcome card ----------

    async def h_welcome_card(self, request: web.Request) -> web.Response:
        """The welcome image as this server would post it right now, drawn
        for the admin looking at the settings page. `settings` may carry
        unsaved card settings to try out."""
        guild = self._guild(request)
        body = await self._json(request)
        member = self._site_access(guild, "modules", "manage", self._user_id(request, str(body.get("user_id", ""))))
        settings = get_guild_settings(self.storage, guild.id)
        tryout = body.get("settings")
        if isinstance(tryout, dict):
            try:
                settings = validate_settings({**settings, **{k: v for k, v in tryout.items() if k.startswith("welcome_")}}, get_default_settings(self.storage))
            except SettingsValidationError as exc:
                raise BridgeError(400, str(exc)) from exc
        cog = self.bot.get_cog("Welcome")
        if cog is None:
            raise BridgeError(503, "Welcome messages aren't loaded on the bot.")
        card = await cog.build_card(member, settings)
        if card is None:
            raise BridgeError(500, "The image could not be made.")
        return web.json_response({"image": base64.b64encode(card).decode("ascii")})

    async def h_welcome_background(self, request: web.Request) -> web.Response:
        """upload: store a picture as the welcome image's background and use
        it. remove: delete it and go back to the gradient."""
        guild = self._guild(request)
        body = await self._json(request)
        self._site_access(guild, "modules", "manage", self._user_id(request, str(body.get("user_id", ""))))
        action = str(body.get("action", ""))
        before = get_guild_settings(self.storage, guild.id)
        if action == "upload":
            try:
                raw = base64.b64decode(str(body.get("image", "")), validate=True)
            except ValueError as exc:
                raise BridgeError(400, "That file could not be read as an image.") from exc
            try:
                prepared = await asyncio.get_running_loop().run_in_executor(None, welcome_card.prepare_background, raw)
            except welcome_card.BackgroundError as exc:
                raise BridgeError(400, str(exc)) from exc
            welcome_card.save_background(self.storage, guild.id, prepared)
            settings = update_guild_settings(self.storage, guild.id, {"welcome_card_background": "image"})
        elif action == "remove":
            welcome_card.delete_background(self.storage, guild.id)
            settings = update_guild_settings(self.storage, guild.id, {"welcome_card_background": "gradient"})
        else:
            raise BridgeError(400, "Unknown action.")
        log.info("Panel %s the welcome background for guild %s", "set" if action == "upload" else "removed", guild.id)
        return web.json_response({"ok": True, "before": before, "settings": settings,
                                  "has_background": welcome_card.read_background(self.storage, guild.id) is not None})

    async def h_commands(self, request: web.Request) -> web.Response:
        categories, by_root = self._command_categories()
        result = []
        for command in self.bot.tree.walk_commands():
            if not isinstance(command, app_commands.Command):
                continue
            root = command.root_parent.name if command.root_parent else command.name
            result.append(
                {
                    "name": command.qualified_name,
                    "description": command.description,
                    "group": command.root_parent.name if command.root_parent else None,
                    "category": by_root.get(root, "owner" if root == "owner" else "other"),
                    **self._command_module(command.qualified_name),
                    "kind": "slash",
                    "added": command_dates.added_on(command.qualified_name),
                    "sample": samples.can_sample(command),
                    "sample_note": samples.sample_note(command),
                    "user_app": user_app.works_as_user_app(command.qualified_name),  # also runs for people who added the bot to their account
                    "example": command_examples.example(command.qualified_name),  # how someone might type it
                    "requires": self._required_permissions(command),
                    "params": [
                        {"name": p.display_name, "description": p.description if p.description != "…" else "", "required": p.required}
                        for p in getattr(command, "parameters", [])
                    ],
                }
            )
        # Right-click ("Apps") commands live outside the slash tree.
        for kind in (discord.AppCommandType.message, discord.AppCommandType.user):
            for menu in self.bot.tree.get_commands(type=kind):
                # a menu has no group to go by: the cog its handler belongs to says what it is for
                owner = type(getattr(menu.callback, "__self__", None)).__name__
                result.append(
                    {"name": menu.name, "description": f"Right-click a {kind.name}, then Apps.", "group": None,
                     "category": "images" if "Image" in menu.name or owner.startswith("Image") else "other", "kind": "menu", "requires": [], "params": [],
                     "added": command_dates.added_on(menu.name), "user_app": user_app.works_as_user_app(menu.name, menu=True)}
                )
        result.sort(key=lambda c: (c["kind"] != "slash", c["name"]))
        return web.json_response({"commands": result, "categories": categories})

    async def h_sample(self, request: web.Request) -> web.Response:
        """An example of what an image command makes, as the image itself."""
        made = await self.bot.samples.get(request.match_info["name"])
        if made is None:
            raise BridgeError(404, "That command has no sample.")
        data, filename = made
        kind = {"gif": "image/gif", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}
        return web.Response(body=data, content_type=kind.get(filename.rsplit(".", 1)[-1].lower(), "application/octet-stream"))

    async def h_users_resolve(self, request: web.Request) -> web.Response:
        """Names for user IDs out of the bot's cache (no API calls)."""
        body = await self._json(request)
        users: dict[str, dict[str, Any]] = {}
        for raw in list(body.get("ids") or [])[:500]:
            if not is_digits(str(raw)):
                continue
            user = self.bot.get_user(int(raw))
            if user is not None:
                users[str(raw)] = {"name": str(user), "avatar": _asset_url(user.display_avatar), "bot": user.bot}
        return web.json_response({"users": users})

    # ---------- guild actions ----------

    @staticmethod
    def _guild_id(request: web.Request) -> int:
        raw = request.match_info["guild_id"]
        if not is_digits(raw):
            raise BridgeError(404, "That isn't a server ID.")
        return int(raw)

    async def h_limits_get(self, request: web.Request) -> web.Response:
        """The owner panel's limit boost for one server (owner, 2026-12-07)."""
        return web.json_response(tiers.boost_view(self._guild_id(request)))

    async def h_limits_put(self, request: web.Request) -> web.Response:
        guild_id = self._guild_id(request)
        body = await self._json(request)
        try:
            view = tiers.set_boost(self.storage, guild_id, body.get("multiplier", 1), body.get("overrides") or {}, body.get("note", ""))
        except tiers.BoostError as exc:
            raise BridgeError(400, str(exc)) from exc
        return web.json_response(view)

    # ---------- owner panel: messages to buyers (owner's tier controls, step 5, 2026-12-08) ----------

    async def h_buyer_dms(self, request: web.Request) -> web.Response:
        return web.json_response(buyer_dms.view(self.storage))

    async def h_buyer_dms_set(self, request: web.Request) -> web.Response:
        """{"enabled": bool}, {"kind", "text"} or {"kind", "reset": true}. Returns the view and "done" for the audit log."""
        body = await self._json(request)
        try:
            if "enabled" in body:
                buyer_dms.set_enabled(self.storage, bool(body["enabled"]))
                done = "Turned buyer messages " + ("on" if body["enabled"] else "off")
            else:
                kind = str(body.get("kind") or "")
                buyer_dms.set_text(self.storage, kind, None if body.get("reset") else str(body.get("text") or ""))
                done = f"{'Reset' if body.get('reset') else 'Changed'} the buyer message for {buyer_dms.KINDS[kind].lower()}"
        except buyer_dms.DMError as exc:
            raise BridgeError(400, str(exc)) from exc
        return web.json_response({**buyer_dms.view(self.storage), "done": done})

    # ---------- owner panel: tier rules (owner's tier controls, step 3, 2026-12-08) ----------

    async def h_tier_rules(self, request: web.Request) -> web.Response:
        return web.json_response(tier_rules.view(self.storage))

    async def h_tier_rules_set(self, request: web.Request) -> web.Response:
        """Change one rule ({"key", "value"}) or put it back to the code's value ({"key", "reset": true}). Returns the
        rule with its value before, for the website's audit log."""
        body = await self._json(request)
        key = str(body.get("key") or "")
        try:
            row = tier_rules.reset(self.storage, key) if body.get("reset") else tier_rules.set_rule(self.storage, key, body.get("value"))
        except tier_rules.RuleError as exc:
            raise BridgeError(400, str(exc)) from exc
        return web.json_response(row)

    async def h_tier_rules_public(self, request: web.Request) -> web.Response:
        return web.json_response(tier_rules.public())

    # ---------- owner panel: one member (owner's tier controls, step 4, 2026-12-08) ----------

    def _owner_member_view(self, user_id: int) -> dict[str, Any]:
        user = self.bot.get_user(user_id) if hasattr(self.bot, "get_user") else None
        standing = tiers.member_standing(user_id)
        status = votes.member_status(self.storage, user_id)
        names = {}
        rows = votes.member_votes(self.storage, user_id)
        for gid in {r["guild_id"] for r in rows if r["guild_id"]} | ({status["vote_server"]} if status["vote_server"] else set()) | (
                {str(standing["guild_id"])} if standing["guild_id"] else set()):
            guild = self.bot.get_guild(int(gid))
            names[gid] = guild.name if guild else None
        subs = [{**row, "tier_name": tiers.TIER_NAMES.get(row["tier"], row["tier"]), "status": entitlements.status(row)}
                for row in entitlements.by_user(self.storage, user_id)]
        return {
            "user_id": str(user_id), "name": getattr(user, "name", None), "display_name": getattr(user, "display_name", None),
            "standing": {**standing, "guild_id": str(standing["guild_id"]) if standing["guild_id"] else None,
                         "tier_name": tiers.TIER_NAMES[standing["tier"]]},
            "limits": dict(tiers.MEMBER_TIERS[standing["tier"]]),
            "own_tier": votes.member_tier(self.storage, user_id), "vote_days": votes.member_vote_days(self.storage, user_id),
            "status": status, "votes": rows, "guild_names": names, "subscriptions": subs,
            "grant": owner_tiers.member_granted(self.storage, user_id), "blocked": owner_tiers.votes_blocked(self.storage, user_id),
            "tiers": {k: tiers.TIER_NAMES[k] for k in owner_tiers.MEMBER_TIERS},
            "rules": {"plus_vote_days": votes.MEMBER_PLUS_VOTE_DAYS, "pro_streak": votes.MEMBER_PRO_STREAK},
        }

    async def h_owner_member_get(self, request: web.Request) -> web.Response:
        return web.json_response(self._owner_member_view(self._user_id(request)))

    async def h_owner_member_post(self, request: web.Request) -> web.Response:
        """The owner's actions on one member: grant or revoke a playlist tier, remove votes, block or unblock their
        votes. {"action": grant | revoke | votes_remove | block | unblock, ...}. Returns the view and "done"."""
        user_id = self._user_id(request)
        body = await self._json(request)
        action = str(body.get("action") or "")
        try:
            if action == "grant":
                given = owner_tiers.grant_member(self.storage, user_id, str(body.get("tier") or ""), body.get("until"), str(body.get("note") or ""))
                done = f"Granted {tiers.TIER_NAMES[given['tier']]} playlists " + (f"until {_day(given['until'])}" if given["until"] else "with no end date")
            elif action == "revoke":
                if not owner_tiers.revoke_member(self.storage, user_id):
                    raise BridgeError(400, "That member has no playlist tier from you.")
                done = "Revoked the playlist tier you granted"
            elif action == "votes_remove":
                result = votes.remove_votes(self.storage, list(body.get("ids") or []), user_id=user_id)
                if not result["removed"]:
                    raise BridgeError(400, "Pick the votes to remove.")
                for gid in result["guilds"]:
                    tiers.forget(gid)
                done = f"Removed {result['removed']} vote{'s' if result['removed'] != 1 else ''}"
            elif action == "block":
                owner_tiers.block_votes(self.storage, user_id, True, str(body.get("reason") or ""))
                done = "Blocked their votes (new votes are refused)"
            elif action == "unblock":
                owner_tiers.block_votes(self.storage, user_id, False)
                done = "Let their votes count again"
            else:
                raise BridgeError(400, "Unknown action.")
        except owner_tiers.GrantError as exc:
            raise BridgeError(400, str(exc)) from exc
        return web.json_response({**self._owner_member_view(user_id), "done": done})

    # ---------- owner panel: one server's tier (owner's tier controls, step 2, 2026-12-08) ----------

    def _owner_tier_view(self, guild_id: int) -> dict[str, Any]:
        level = tiers.tier(guild_id)
        where = tiers.source(guild_id)
        purchases = []
        for row in entitlements.owned(self.storage, guild_id):
            purchases.append({**row, "tier_name": tiers.TIER_NAMES.get(row["tier"], row["tier"]), "status": entitlements.status(row)})
        streak = votes.server_streak(self.storage, guild_id)
        return {
            "tier": level, "tier_name": tiers.TIER_NAMES[level], "tier_label": tiers.tier_label(guild_id),
            "source": where, "source_name": tiers.SOURCE_NAMES[where], "tiers": {k: tiers.TIER_NAMES[k] for k in owner_tiers.TIERS},
            "grant": owner_tiers.granted(self.storage, guild_id), "purchases": purchases,
            "plus": votes.plus_state(self.storage, guild_id),
            "gift_until": vote_perks.gift_until(self.storage, guild_id), "gifts": vote_perks.gifts(self.storage, guild_id),
            "gift_tier": tiers.TIER_NAMES.get(vote_perks.GIFT_TIER, vote_perks.GIFT_TIER),
            "streak": {k: streak[k] for k in ("streak", "best", "bonus", "freezes_left", "extra_freezes", "set_by_owner", "voted_today")},
            "freeze_from": votes.FREEZE_FROM,
            "votes": votes.credited_votes(self.storage, guild_id), "sites": votes.SITES,
            "look": {**vote_perks.profile(self.storage, guild_id), "blocked": owner_tiers.look_blocked(self.storage, guild_id),
                     "unlocked": votes.has_perk(self.storage, guild_id, "profile")},
        }

    async def h_owner_tier_get(self, request: web.Request) -> web.Response:
        return web.json_response(self._owner_tier_view(self._guild_id(request)))

    async def _clear_look(self, guild_id: int, reason: str) -> None:
        """Take the custom look off the bot in that server now, if it is on."""
        guild = self.bot.get_guild(guild_id)
        if guild is None or not vote_perks.profile(self.storage, guild_id)["applied"]:
            return
        try:
            await guild.me.edit(avatar=None, banner=None, reason=reason)
            vote_perks.mark_applied(self.storage, guild_id, False)
        except discord.HTTPException as exc:  # the voting loop tries again
            log.info("Could not reset the bot's look in %s: %s", guild_id, exc)

    async def h_owner_tier_post(self, request: web.Request) -> web.Response:
        """The owner's actions on one server's tier. Grants live only in this bot's database: nothing is created
        on Discord. {"action": grant | revoke | gift_start | gift_end | streak_set | streak_clear | freeze |
        votes_add | votes_remove | look_remove | look_block | look_unblock, ...}. Returns the view and "done", a
        sentence for the owner's audit log."""
        guild_id = self._guild_id(request)
        body = await self._json(request)
        action = str(body.get("action") or "")
        try:
            if action == "grant":
                given = owner_tiers.grant(self.storage, guild_id, str(body.get("tier") or ""), body.get("until"), str(body.get("note") or ""))
                done = f"Granted {tiers.TIER_NAMES[given['tier']]} " + (f"until {_day(given['until'])}" if given["until"] else "with no end date")
            elif action == "revoke":
                if not owner_tiers.revoke(self.storage, guild_id):
                    raise BridgeError(400, "That server has no tier from you.")
                done = "Revoked the tier you granted"
            elif action == "gift_start":
                ends = vote_perks.owner_start_gift(self.storage, guild_id)
                done = f"Started a gift month of {tiers.TIER_NAMES.get(vote_perks.GIFT_TIER, vote_perks.GIFT_TIER)}, until {_day(ends)}"
            elif action == "gift_end":
                if not vote_perks.owner_end_gift(self.storage, guild_id):
                    raise BridgeError(400, "No gift month is running there.")
                done = "Ended the gift month"
            elif action == "streak_set":
                votes.set_streak(self.storage, guild_id, body.get("value"))
                done = f"Set the streak to {int(body.get('value'))}"
            elif action == "streak_clear":
                votes.set_streak(self.storage, guild_id, None)
                done = "Put the streak back to what the votes give"
            elif action == "freeze":
                extra = votes.give_freeze(self.storage, guild_id)
                done = f"Gave a streak freeze ({extra} extra this month)"
            elif action == "votes_add":
                site = str(body.get("site") or "")
                added = votes.add_owner_votes(self.storage, guild_id, site, body.get("count"))
                done = f"Added {added} vote{'s' if added != 1 else ''} on {votes.SITES[site]}"
            elif action == "votes_remove":
                result = votes.remove_votes(self.storage, list(body.get("ids") or []), guild_id=guild_id)
                if not result["removed"]:
                    raise BridgeError(400, "Pick the votes to remove.")
                done = f"Removed {result['removed']} vote{'s' if result['removed'] != 1 else ''}"
            elif action in ("look_remove", "look_block"):
                for kind in vote_perks.IMAGE_KINDS:
                    vote_perks.save_image(self.storage, guild_id, kind, None)
                if action == "look_block":
                    owner_tiers.block_look(self.storage, guild_id, True, str(body.get("reason") or ""))
                await self._clear_look(guild_id, "Custom look removed by the bot's developer")
                done = "Removed the bot's custom look" + (" and blocked the server from setting one" if action == "look_block" else "")
            elif action == "look_unblock":
                owner_tiers.block_look(self.storage, guild_id, False)
                done = "Let the server set a custom look again"
            else:
                raise BridgeError(400, "Unknown action.")
        except (owner_tiers.GrantError, votes.VoteError, vote_perks.PerkError) as exc:
            raise BridgeError(400, str(exc)) from exc
        tiers.forget(guild_id)
        return web.json_response({**self._owner_tier_view(guild_id), "done": done})

    # ---------- owner panel: every purchase (owner, 2026-12-08) ----------

    def _premium(self):
        cog = self.bot.get_cog("Premium")
        if cog is None:
            raise BridgeError(503, "The paid tiers aren't loaded on this bot.")
        return cog

    async def h_subscriptions(self, request: web.Request) -> web.Response:
        """Every purchase kept, with Discord's subscription status, for the owner panel."""
        rows = entitlements.all_rows(self.storage)
        cog = self.bot.get_cog("Premium")
        now = int(time.time())
        live = [r for r in rows if not r["deleted"] and not entitlements.is_test(r) and r["user_id"] and (not r["ends_at"] or r["ends_at"] > now - 31 * 86400)]
        found: dict[str, dict] = {}
        checked = False
        if cog is not None and live:
            by_user: dict[str, set[str]] = {}
            for r in live:
                by_user.setdefault(r["user_id"], set()).add(r["sku_id"])
            checked = len(by_user) <= 100  # past 100 buyers the rest go unasked, so the page says the statuses weren't all checked (F-251)
            for uid, sku_ids in list(by_user.items())[:100]:
                got = await cog.subscriptions(int(uid), sorted(sku_ids))
                if got is None:
                    checked = False
                    break
                found.update(got)
        out = []
        for r in rows:
            info = found.get(r["id"])
            guild = self.bot.get_guild(int(r["guild_id"])) if r["guild_id"] else None
            user = self.bot.get_user(int(r["user_id"])) if r["user_id"] else None
            row = {**r, **({k: v for k, v in info.items() if k != "entitlement_ids"} if info else {}),
                   "test": entitlements.is_test(r), "status": entitlements.status(r, now, info),
                   "tier_name": tiers.TIER_NAMES.get(r["tier"], r["tier"].title()),
                   "tier_label": tiers.plus_name(int(r["guild_id"]) if r["guild_id"] else None, paid=True) if r["tier"] == "plus"
                   else tiers.TIER_NAMES.get(r["tier"], r["tier"].title()),  # UX-113
                   "guild_name": guild.name if guild else None, "bot_in_guild": guild is not None,
                   "user_name": (user.display_name if user else None)}
            if r["deleted"]:
                row["status"] = {"state": "removed", "label": "Refunded or removed", "days_left": None}
            elif r["ends_at"] and r["ends_at"] <= now:
                row["status"] = {"state": "ended", "label": "Ended", "days_left": None}
            out.append(row)
        return web.json_response({"rows": out, "totals": entitlements.summary(out, now), "checked": checked,
                                  "app_id": cog._app_and_token()[0] if cog else None,
                                  "selling_app_is_us": bool(cog and cog.selling_app_is_us()),
                                  "poll_ok": getattr(cog, "poll_ok", None)})

    async def h_subscriptions_sync(self, request: web.Request) -> web.Response:
        try:
            return web.json_response(await self._premium().sync_now())
        except RuntimeError as exc:
            raise BridgeError(502, str(exc)) from exc

    async def h_subscriptions_test(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        guild_id = str(body.get("guild_id") or "")
        if not is_digits(guild_id):
            raise BridgeError(400, "A server ID is a long number.")
        try:
            ent = await self._premium().give_test(int(guild_id), str(body.get("tier") or ""))
        except ValueError as exc:
            raise BridgeError(400, str(exc)) from exc
        except RuntimeError as exc:
            raise BridgeError(502, str(exc)) from exc
        return web.json_response({"ok": True, "id": str(ent["id"])})

    async def h_subscriptions_test_remove(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        ent_id = str(body.get("entitlement_id") or "")
        if not is_digits(ent_id):
            raise BridgeError(400, "Pick a test entitlement.")
        try:
            await self._premium().remove_test(int(ent_id))
        except ValueError as exc:
            raise BridgeError(400, str(exc)) from exc
        except RuntimeError as exc:
            raise BridgeError(502, str(exc)) from exc
        return web.json_response({"ok": True})

    async def h_votes_get(self, request: web.Request) -> web.Response:
        """The owner panel's Votes page (premium plan phase 2a, 2026-12-07)."""
        return web.json_response(votes.overview(self.storage))

    async def h_votes_post(self, request: web.Request) -> web.Response:
        """One vote from a bot list. The website has already checked that the
        list sent it; this keeps it (once)."""
        body = await self._json(request)
        try:
            result = votes.record(self.storage, str(body.get("site") or ""), body.get("user_id"), voted_at=body.get("voted_at"),
                                  site_vote_id=body.get("site_vote_id"), server_hint=body.get("server_hint"),
                                  source=str(body.get("source") or "webhook"))
        except votes.VoteError as exc:
            raise BridgeError(400, str(exc)) from exc
        if result["recorded"]:
            log.info("Vote on %s from user %s (%s)", votes.SITES[body["site"]], body.get("user_id"), body.get("source") or "webhook")
            row = votes.vote_row(self.storage, result["id"])
            for guild_id in votes.credit_candidates(self.storage, result["id"]):
                if row and await self._is_member(guild_id, int(row["user_id"])):
                    votes.credit(self.storage, result["id"], guild_id)
                    tiers.forget(guild_id)
                    result["guild_id"] = str(guild_id)
                    break
            dispatch = getattr(self.bot, "dispatch", None)
            if dispatch and row:
                dispatch("vote_recorded", {**row, "guild_id": int(result["guild_id"]) if result.get("guild_id") else None})
        return web.json_response(result)

    async def _is_member(self, guild_id: int, user_id: int) -> bool:
        guild = self.bot.get_guild(int(guild_id))
        if guild is None:
            return False
        if guild.get_member(int(user_id)) is not None:
            return True
        try:
            await guild.fetch_member(int(user_id))
        except discord.HTTPException:
            return False
        return True

    async def h_user_votes(self, request: web.Request) -> web.Response:
        """A member's own votes for the website: vote server, uncredited
        votes, streak, and the servers they can credit votes to."""
        user_id = self._user_id(request)
        status = votes.member_status(self.storage, user_id)
        mutual = [{"id": str(g.id), "name": g.name} for g in self.bot.guilds if g.get_member(user_id) is not None]
        status["servers"] = sorted(mutual, key=lambda g: g["name"].lower())
        chosen = self.bot.get_guild(int(status["vote_server"])) if status["vote_server"] else None
        status["vote_server_name"] = chosen.name if chosen else None
        status["links"] = votes.vote_links(int(status["vote_server"]) if status["vote_server"] else None)
        subs = []
        owned = entitlements.by_user(self.storage, user_id)
        premium_cog = self.bot.get_cog("Premium")
        found = None
        if owned and premium_cog is not None:
            found = await premium_cog.subscriptions(user_id, [o["sku_id"] for o in owned if not o["test"]])
        for sub in owned:
            info = (found or {}).get(sub["id"])
            if info:  # Discord's own word on cancel date, period and status (owner, 2026-12-08)
                sub = {**sub, **{k: v for k, v in info.items() if k != "entitlement_ids"},
                       "status": entitlements.status(sub, None, info)}
                if info.get("renewal_tier"):
                    sub["renewal_tier_name"] = tiers.TIER_NAMES.get(info["renewal_tier"], info["renewal_tier"].title())
            sub["sub_checked"] = found is not None
            guild = self.bot.get_guild(int(sub["guild_id"])) if sub["guild_id"] else None
            gid = int(sub["guild_id"]) if sub["guild_id"] else None
            subs.append({**sub, "tier_name": tiers.TIER_NAMES.get(sub["tier"], sub["tier"].title()),
                         "tier_label": tiers.plus_name(gid, paid=True) if sub["tier"] == "plus" else tiers.TIER_NAMES.get(sub["tier"], sub["tier"].title()),
                         "guild_name": guild.name if guild else None,
                         "guild_icon": str(guild.icon.url) if guild and guild.icon else None,
                         "voted_plus": bool(gid and votes.plus_state(self.storage, gid)["plus"])})
        status["subscriptions"] = subs
        return web.json_response(status)

    async def h_user_vote_server(self, request: web.Request) -> web.Response:
        user_id = self._user_id(request)
        body = await self._json(request)
        guild_id = str(body.get("guild_id") or "")
        if not is_digits(guild_id) or not await self._is_member(int(guild_id), user_id):
            raise BridgeError(400, "You can only count your votes for a server you're in that has the bot.")
        credited = votes.set_vote_server(self.storage, user_id, int(guild_id), "manual")
        tiers.forget(int(guild_id))
        return web.json_response({"ok": True, "credited": credited, "name": self.bot.get_guild(int(guild_id)).name})

    async def h_guild_plus(self, request: web.Request) -> web.Response:
        """Whether a server has Plus from votes, and what it needs (phase 2c)."""
        guild = self._guild(request)
        state = votes.plus_state(self.storage, guild.id)
        state["streak"] = votes.server_streak(self.storage, guild.id)["streak"]
        state["sites"] = votes.SITES
        state["links"] = votes.vote_links(guild.id)
        state["tier"] = tiers.tier(guild.id)
        # The server's current limits, so the site can show raised caps (owner, 2026-12-08).
        state["limits"] = {key: tiers.limit(key, guild.id) for key in tiers.PLUS if key not in ("playlists", "songs")}
        state["tier_name"] = tiers.TIER_NAMES[state["tier"]]
        state["tier_label"] = tiers.tier_label(guild.id)  # Free Plus, Paid Plus or Premium Plus (UX-113)
        return web.json_response(state)

    async def h_guild_voting(self, request: web.Request) -> web.Response:
        """Everything the Voting module and the Premium card show (phase 2e)."""
        guild = self._guild(request)
        plus = votes.plus_state(self.storage, guild.id)
        streak = votes.server_streak(self.storage, guild.id)
        voters = votes.server_voters(self.storage, guild.id)
        for row in voters:
            member = guild.get_member(int(row["user_id"]))
            row["name"] = member.display_name if member else None
        bought_rows = entitlements.owned(self.storage, guild.id)
        bought_status = None
        if bought_rows:
            top = bought_rows[0]
            info = None
            premium_cog = self.bot.get_cog("Premium")
            if premium_cog is not None and top.get("user_id") and not entitlements.status(top)["state"] == "test":
                info = ((await premium_cog.subscriptions(int(top["user_id"]), [str(top["sku_id"])])) or {}).get(str(top["id"]))
            bought_status = entitlements.status(top, None, info)
        return web.json_response({
            "tier": tiers.tier(guild.id), "tier_name": tiers.TIER_NAMES[tiers.tier(guild.id)], "tier_label": tiers.tier_label(guild.id),
            "bonus": tiers.bonus(guild.id), "plus": plus, "streak": streak, "voters": voters, "usage": tiers.usage(guild.id), "sites": votes.SITES,
            "links": votes.vote_links(guild.id), "profile": vote_perks.profile(self.storage, guild.id),
            "look_unlocked": votes.has_perk(self.storage, guild.id, "profile"),
            "look_by_tier": votes.look_by_tier(self.storage, guild.id),
            "options": {k: v for k, v in vote_perks.options(self.storage, guild.id).items() if k != "announced"},
            "gifts": vote_perks.gifts(self.storage, guild.id), "gift_until": vote_perks.gift_until(self.storage, guild.id),
            "bought": entitlements.guild_tier(self.storage, guild.id),
            "bought_status": bought_status,
            "bought_test": any(e["test"] for e in entitlements.active(self.storage, guild.id)),
        })

    async def h_guild_voting_options(self, request: web.Request) -> web.Response:
        guild = self._guild(request)
        body = await self._json(request)
        user_raw = str(body.get("user_id", ""))
        # the Modules "manage" check the website makes, repeated here (audit 5, F-240)
        self._site_access(guild, "modules", "manage", int(user_raw) if is_digits(user_raw) else 0)
        key = str(body.get("key") or "")
        if key not in ("early_access", "listed"):
            raise BridgeError(400, "Unknown option.")
        return web.json_response(vote_perks.set_option(self.storage, guild.id, key, bool(body.get("value"))))

    async def h_guild_voting_profile(self, request: web.Request) -> web.Response:
        """Save or remove the custom bot avatar or banner (30-day perk), and put
        it on the bot now if the server has the perk."""
        guild = self._guild(request)
        body = await self._json(request)
        user_raw = str(body.get("user_id", ""))
        # the Modules "manage" check the website makes, repeated here (audit 5, F-240)
        self._site_access(guild, "modules", "manage", int(user_raw) if is_digits(user_raw) else 0)
        kind = str(body.get("kind") or "")
        raw = body.get("data")
        try:
            data = base64.b64decode(raw, validate=True) if raw else None
        except (ValueError, TypeError):
            raise BridgeError(400, "That picture could not be read.") from None
        if data is not None and owner_tiers.look_blocked(self.storage, guild.id):
            raise BridgeError(403, "The bot's developer turned off the custom look for this server.")
        if data is not None and not votes.has_perk(self.storage, guild.id, "profile"):
            raise BridgeError(403, "A custom bot look needs a 30-day voting streak.")
        try:
            vote_perks.save_image(self.storage, guild.id, kind, data)
        except vote_perks.PerkError as exc:
            raise BridgeError(400, str(exc)) from exc
        cog = self.bot.get_cog("Voting")
        state = vote_perks.profile(self.storage, guild.id)
        if cog is not None and votes.has_perk(self.storage, guild.id, "profile"):
            try:
                if state["avatar"] or state["banner"]:
                    await cog.apply_profile(guild)
                else:
                    await guild.me.edit(avatar=None, banner=None, reason="Custom look removed")
                    vote_perks.mark_applied(self.storage, guild.id, False)
            except discord.HTTPException as exc:
                raise BridgeError(400, f"Discord refused the picture: {exc.text or exc}") from exc
        return web.json_response(vote_perks.profile(self.storage, guild.id))

    async def h_supporters(self, request: web.Request) -> web.Response:
        """The public supporters list: servers with a 100-day streak whose admins listed them."""
        found = []
        for guild_id in vote_perks.listed_supporters(self.storage):
            guild = self.bot.get_guild(guild_id)
            if guild is not None:
                found.append({"name": guild.name, "icon": _asset_url(guild.icon) if guild.icon else None,
                              "streak": votes.server_streak(self.storage, guild_id)["streak"]})
        return web.json_response({"supporters": sorted(found, key=lambda g: -g["streak"])})

    async def h_guild_voters(self, request: web.Request) -> web.Response:
        """Who counted their votes for this server in the last 30 days (admins see this)."""
        guild = self._guild(request)
        voters = votes.server_voters(self.storage, guild.id)
        for row in voters:
            member = guild.get_member(int(row["user_id"]))
            row["name"] = member.display_name if member else None
        return web.json_response({"voters": voters})

    async def h_guild_leave(self, request: web.Request) -> web.Response:
        guild = self._guild(request)
        name = guild.name
        await guild.leave()
        log.info("Panel made the bot leave guild %s (%s)", name, guild.id)
        return web.json_response({"ok": True, "name": name})

    async def h_guild_invite(self, request: web.Request) -> web.Response:
        guild = self._guild(request)
        channel = next(
            (c for c in guild.text_channels if c.permissions_for(guild.me).create_instant_invite),
            None,
        )
        if channel is None:
            raise BridgeError(409, "No permission to create an invite in any channel there.")
        try:
            invite = await channel.create_invite(max_age=3600, max_uses=1, reason="Owner requested via web panel")
        except discord.HTTPException as exc:
            raise BridgeError(409, f"Discord refused to create an invite: {exc}") from exc
        return web.json_response({"url": invite.url, "channel": channel.name})

    # ---------- bot operations ----------

    async def h_reload(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        extension = str(body.get("extension", ""))
        if not EXTENSION_PATTERN.match(extension) or extension not in self.bot.extensions:
            raise BridgeError(400, "Unknown extension.")
        if extension == __name__:
            # Reloading ourselves tears down the server answering this request;
            # do it after the response has gone out.
            async def _later() -> None:
                await asyncio.sleep(0.3)
                try:
                    await self.bot.reload_extension(extension)
                except Exception:  # noqa: BLE001
                    log.exception("Panel bridge self-reload failed")

            restart.keep(_later())
            return web.json_response({"ok": True, "deferred": True})
        try:
            await self.bot.reload_extension(extension)
        except commands.ExtensionError as exc:
            raise BridgeError(500, f"Reload failed: {exc}") from exc
        log.info("Panel reloaded extension %s", extension)
        return web.json_response({"ok": True})

    async def h_sync(self, request: web.Request) -> web.Response:
        try:
            count = await self.bot.sync_commands_if_changed(force=True)
        except discord.HTTPException as exc:
            raise BridgeError(502, f"Discord rejected the sync: {exc}") from exc
        return web.json_response({"ok": True, "count": count})

    async def h_loglevel(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        level = str(body.get("level", "")).upper()
        if level not in LOG_LEVELS:
            raise BridgeError(400, "Unknown log level.")
        previous = loglevel.set_level(level)
        reverts = loglevel.DEBUG_MINUTES * 60 if level == "DEBUG" else None
        return web.json_response({"ok": True, "previous": previous, "level": level, "reverts_in_seconds": reverts})

    async def h_presence(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        text = str(body.get("text", "")).strip()
        kind = str(body.get("type", "watching")).lower()
        if not text:
            await self.bot.change_presence(activity=None)
            self._presence = None
            return web.json_response({"ok": True, "presence": None})
        if len(text) > 128 or kind not in ACTIVITY_TYPES:
            raise BridgeError(400, "Status text must be 1-128 characters with a valid activity type.")
        await self.bot.change_presence(activity=discord.Activity(type=ACTIVITY_TYPES[kind], name=text))
        self._presence = {"type": kind, "text": text}
        return web.json_response({"ok": True, "presence": self._presence})

    async def h_avatar(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        try:
            image = base64.b64decode(str(body.get("image_base64", "")), validate=True)
        except Exception as exc:  # noqa: BLE001
            raise BridgeError(400, "image_base64 is not valid base64.") from exc
        if not image or len(image) > MAX_AVATAR_BYTES:
            raise BridgeError(400, "Avatar must be a non-empty image under 10 MB.")
        try:
            await self.bot.user.edit(avatar=image)
        except (discord.HTTPException, ValueError) as exc:
            raise BridgeError(409, f"Discord rejected that image: {exc}") from exc
        return web.json_response({"ok": True, "avatar": _asset_url(self.bot.user.display_avatar)})

    async def h_restart(self, request: web.Request) -> web.Response:
        log.info("Restart requested by owner via web panel")
        restart.restart(self.bot)  # after a moment, so the HTTP response goes out first
        return web.json_response({"ok": True})

    async def h_busy(self, request: web.Request) -> web.Response:
        """What the bot is in the middle of, for a scheduled restart that waits until it is quiet: servers where music
        is playing (not paused), slash commands still running, and automation events being run or queued."""
        playing = [vc.guild for vc in self.bot.voice_clients
                   if getattr(vc, "guild", None) is not None and callable(getattr(vc, "is_playing", None)) and vc.is_playing()]
        cog = self.bot.get_cog("Automations")
        engine = getattr(cog, "engine", None)
        return web.json_response({
            "music": len(playing),
            "music_guilds": [{"id": str(g.id), "name": g.name} for g in playing[:25]],
            "commands": busy.commands_running(),
            "automations": engine.busy() if engine is not None and hasattr(engine, "busy") else 0,
        })

    async def h_errors_take(self, request: web.Request) -> web.Response:
        """Errors outside slash commands that are due for an owner alert: each
        kind at most once an hour, with a count (utils/error_alerts.py). A caller
        that sends "ack" (the id of the batch it got last) gets a batch it missed
        again (audit 5, F-246); one that doesn't gets each batch once, as before."""
        try:
            body = await request.json() if request.can_read_body else {}
        except ValueError:
            body = {}
        if isinstance(body, dict) and "ack" in body:
            raw = str(body.get("ack") or "")
            return web.json_response(error_alerts.HANDLER.take_batch(int(raw) if raw.isdigit() else None))
        return web.json_response({"errors": error_alerts.HANDLER.take()})

    async def h_notify(self, request: web.Request) -> web.Response:
        """DM the owner an alert embed on the panel's behalf."""
        body = await self._json(request)
        title = str(body.get("title", "Panel alert"))[:200]
        message = str(body.get("message", ""))[:1800]
        level = str(body.get("level", "info"))
        color = {
            "critical": discord.Color.red(),
            "warning": discord.Color.orange(),
            "good": discord.Color.green(),
        }.get(level, discord.Color.blurple())
        embed = discord.Embed(title=title, description=message, color=color, timestamp=discord.utils.utcnow())
        embed.set_footer(text="neo-gigabot panel")
        try:
            owner = self.bot.get_user(self.bot.config.owner_id) or await self.bot.fetch_user(self.bot.config.owner_id)
            await owner.send(embed=embed)
        except discord.Forbidden as exc:
            raise BridgeError(409, _dm_refused(exc)) from exc
        except discord.HTTPException as exc:
            raise BridgeError(502, f"Could not DM the owner: {exc}") from exc
        return web.json_response({"ok": True})

    # ---------- announcements ----------

    def _announce_channel(self, raw: Any) -> discord.TextChannel:
        channel = self.bot.get_channel(int(raw)) if is_digits(str(raw)) else None
        if not isinstance(channel, discord.TextChannel):
            raise BridgeError(404, "I can't see a text or announcement channel with that ID. It has to be in a server I'm in.")
        return channel

    @staticmethod
    def _announce_report(channel: discord.TextChannel) -> dict[str, Any]:
        mine = channel.permissions_for(channel.guild.me)
        return {
            "id": str(channel.id), "name": channel.name, "guild": channel.guild.name, "news": channel.is_news(),
            "can_post": mine.view_channel and mine.send_messages and mine.embed_links and mine.attach_files,
            # publishing your own message needs Send Messages; Manage Messages covers every case
            "can_publish": channel.is_news() and mine.send_messages,
        }

    async def h_announce_channel(self, request: web.Request) -> web.Response:
        """What the panel shows beside the announcement channel setting."""
        return web.json_response({"channel": self._announce_report(self._announce_channel(request.match_info["channel_id"]))})

    async def h_announce(self, request: web.Request) -> web.Response:
        """Post an announcement, with one command's sample as its picture if
        asked, and publish it when the channel is an announcement channel so
        the servers following it get a copy."""
        body = await self._json(request)
        channel = self._announce_channel(body.get("channel_id"))
        title, text = str(body.get("title", "")).strip()[:256], str(body.get("body", "")).strip()[:4000]
        if not title or not text:
            raise BridgeError(400, "An announcement needs a title and a message.")
        if not self._announce_report(channel)["can_post"]:
            raise BridgeError(409, f"I can't post in #{channel.name}: I need View Channel, Send Messages, Embed Links and Attach Files there.")
        embed = self.bot.embeds.create(title=title, description=text, color=discord.Color.blurple(), timestamp=True)
        files = []
        sample = await self.bot.samples.get(str(body["sample"])) if body.get("sample") else None
        if sample is not None:
            embed.set_image(url=f"attachment://{sample[1]}")
            files.append(discord.File(io.BytesIO(sample[0]), filename=sample[1]))
        try:
            message = await channel.send(embed=embed, files=files)
        except discord.HTTPException as exc:
            raise BridgeError(502, f"Discord refused the message: {exc}") from exc
        published, note = False, ""
        if body.get("publish", True):
            if not channel.is_news():
                note = "Posted, but not published: that is an ordinary channel, not an announcement channel, so nobody can follow it."
            else:
                try:
                    await message.publish()
                    published = True
                except discord.HTTPException as exc:
                    note = f"Posted, but publishing failed ({exc}). Press Publish on the message in Discord."
        return web.json_response({"message_id": str(message.id), "url": message.jump_url, "published": published, "note": note})

    # ---------- stored-data edits ----------

    async def h_data_delete(self, request: web.Request) -> web.Response:
        """Delete one stored record. Routed through the bot's own storage
        helpers so their in-memory caches stay correct."""
        kind = request.match_info["kind"]
        body = await self._json(request)

        def need_int(name: str) -> int:
            value = str(body.get(name, ""))
            if not is_digits(value):
                raise BridgeError(400, f"{name} is required.")
            return int(value)

        if body.get("actor_id") is not None:
            # The website names who is deleting (the owner panel does not): stored data is for administrators (F-48).
            guild = self.bot.get_guild(need_int("guild_id"))
            if guild is None:
                raise BridgeError(404, "The bot is not in a server with that ID.")
            standing = self._member_access(guild, self._user_id(request, str(body.get("actor_id", ""))))
            if not standing["member"]:
                raise BridgeError(403, "You are not a member of this server.")
            if not standing["admin"]:
                raise BridgeError(403, "You need the Administrator permission in this server to delete stored data.")

        before: Any
        if kind == "warnings":
            before = warning_store.remove_warning(self.storage, need_int("guild_id"), need_int("id"))
        elif kind == "tempbans":
            guild_id, user_id = need_int("guild_id"), need_int("user_id")
            before = tempban_store.get_tempban(self.storage, guild_id, user_id)
            if before is not None:
                if body.get("unban"):
                    guild = self.bot.get_guild(guild_id)
                    if guild is None:
                        raise BridgeError(409, "The bot is no longer in that server, so it can't unban.")
                    try:
                        await guild.unban(discord.Object(id=user_id), reason="Tempban lifted via web panel")
                    except discord.NotFound:
                        pass  # already unbanned by hand
                    except discord.HTTPException as exc:
                        raise BridgeError(409, f"Discord refused the unban: {exc}") from exc
                tempban_store.remove_tempban(self.storage, guild_id, user_id)
        elif kind == "reaction_roles":
            message_id, emoji = need_int("message_id"), str(body.get("emoji", ""))
            rows = reaction_role_store.list_for_message(self.storage, message_id)
            before = next((row for row in rows if row.get("emoji") == emoji), None)
            if before is not None:
                reaction_role_store.remove_mapping(self.storage, message_id, emoji)
        elif kind == "starboard":
            guild_id, message_id = need_int("guild_id"), need_int("message_id")
            before = starboard_store.get_starboard_post(self.storage, guild_id, message_id)
            if before is not None:
                starboard_store.delete_starboard_post(self.storage, guild_id, message_id)
        elif kind == "sticky_roles":
            guild_id, user_id = need_int("guild_id"), need_int("user_id")
            sticky_role_store.ensure_sticky_roles_table(self.storage)
            with connect(self.storage) as connection:
                row = connection.execute(
                    "SELECT guild_id, user_id, role_ids FROM sticky_roles WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                before = dict(row) if row else None
                connection.execute(
                    "DELETE FROM sticky_roles WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
                )
                connection.commit()
        elif kind == "playlists":
            try:
                before = playlist_store.delete_playlist(self.storage, need_int("owner_id"), str(body.get("name", "")))
            except playlist_store.PlaylistError as exc:
                raise BridgeError(404, str(exc)) from exc
        else:
            raise BridgeError(404, "Unknown data kind.")

        if before is None:
            raise BridgeError(404, "That record no longer exists.")
        log.info("Panel deleted a %s record", kind)
        return web.json_response({"ok": True, "before": _stringify_ids(before)})

    async def h_playlist_update(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        owner_raw, name = str(body.get("owner_id", "")), str(body.get("name", ""))
        if not is_digits(owner_raw):
            raise BridgeError(400, "owner_id is required.")
        owner_id = int(owner_raw)
        try:
            if "status" in body:
                playlist_store.set_status(self.storage, owner_id, name, str(body["status"]))
            if "description" in body:
                playlist_store.set_description(self.storage, owner_id, name, str(body["description"]))
            if body.get("new_name"):
                playlist_store.rename_playlist(self.storage, owner_id, name, str(body["new_name"]))
        except playlist_store.PlaylistError as exc:
            raise BridgeError(400, str(exc)) from exc
        return web.json_response({"ok": True})


    # ---------- personal playlists (any signed-in user, from the website) ----------

    def _playlist_view(self, playlist: dict[str, Any], viewer_id: int, *, with_songs: bool = True) -> dict[str, Any]:
        owner = self.bot.get_user(playlist["owner_id"])
        view = {
            "owner_id": str(playlist["owner_id"]),
            "owner_name": str(owner) if owner else None,
            "name": playlist["name"],
            "display_name": playlist["display_name"],
            "description": playlist["description"],
            "status": playlist["status"],
            "likes": len(playlist["likes"]),
            "liked": str(viewer_id) in playlist["likes"],
            "mine": playlist["owner_id"] == viewer_id,
            "song_count": len(playlist["songs"]),
            "duration": sum(int(song.get("duration") or 0) for song in playlist["songs"]),
        }
        if with_songs:
            view["songs"] = [
                {"title": song.get("title"), "url": song.get("webpage_url"), "uploader": song.get("uploader"),
                 "duration": song.get("duration"), "thumbnail": song.get("thumbnail")}
                for song in playlist["songs"]
            ]
        return view

    async def h_playlists(self, request: web.Request) -> web.Response:
        user_id = self._user_id(request)
        own = playlist_store.list_playlists(self.storage, user_id)
        liked = [p for p in await asyncio.to_thread(playlist_store.list_liked_playlists, self.storage, user_id) if p["owner_id"] != user_id]
        return web.json_response(
            {
                "own": [self._playlist_view(p, user_id, with_songs=False) for p in own],
                "liked": [self._playlist_view(p, user_id, with_songs=False) for p in liked],
                "limits": {
                    "playlists": tiers.member_limit("playlists", user_id), "songs": tiers.member_limit("songs", user_id),
                    "name": playlist_store.MAX_NAME_LENGTH, "description": playlist_store.MAX_DESCRIPTION_LENGTH,
                },
                "standing": self._member_standing_view(user_id),
            }
        )

    def _member_standing_view(self, user_id: int) -> dict[str, Any]:
        """Where the member's playlist limits come from, for the playlists page."""
        found = tiers.member_standing(user_id)
        guild = self.bot.get_guild(found["guild_id"]) if found.get("guild_id") else None
        return {**found, "guild_id": str(found["guild_id"]) if found.get("guild_id") else None,
                "tier_name": tiers.TIER_NAMES.get(found["tier"], found["tier"].title()),
                "guild_name": guild.name if guild else None, "tiers": tiers.MEMBER_TIERS}

    def _shared_guilds(self, viewer_id: int) -> list[discord.Guild]:
        """Servers this user is in that let their members find each other's
        playlists (web_discovery_enabled)."""
        return [guild for guild in self.bot.guilds
                if guild.get_member(viewer_id) is not None and self._web_enabled(guild, "web_discovery_enabled")]

    async def _public_playlists(self, viewer_id: int) -> list[dict[str, Any]]:
        """Every public playlist with songs that isn't the viewer's own, most
        liked first. Public means public: these are the ones anyone with the
        link could already open."""
        found = [p for p in await asyncio.to_thread(playlist_store.list_public_playlists, self.storage) if p["owner_id"] != viewer_id and p["songs"]]
        found.sort(key=lambda p: (-len(p["likes"]), p["display_name"].lower()))
        return found

    async def h_playlists_search(self, request: web.Request) -> web.Response:
        """Public playlists across the bot whose name, description, owner or
        songs match every word of the query."""
        user_id = self._user_id(request)
        words = [word for word in str(request.query.get("q", "")).lower().split() if word][:8]
        if not words:
            return web.json_response({"playlists": []})
        results = []
        for playlist in await self._public_playlists(user_id):
            view = self._playlist_view(playlist, user_id, with_songs=False)
            haystack = " ".join(
                [playlist["display_name"], playlist["description"], view["owner_name"] or ""]
                + [f"{song.get('title') or ''} {song.get('uploader') or ''}" for song in playlist["songs"]]
            ).lower()
            if all(word in haystack for word in words):
                results.append(view)
                if len(results) >= PLAYLIST_SEARCH_RESULTS:
                    break
        return web.json_response({"playlists": results})

    def _profile_view(self, owner_id: int, shared: list[discord.Guild]) -> dict[str, Any]:
        """Who a playlist owner is, as someone who shares `shared` with them
        may see it. Only servers the viewer is in too are named."""
        user = self.bot.get_user(owner_id)
        member = next((m for m in (guild.get_member(owner_id) for guild in shared) if m is not None), None)
        return {
            "user_id": str(owner_id),
            "name": getattr(user, "global_name", None) or getattr(user, "name", None) or (str(user) if user else None)
            or getattr(member, "display_name", None),
            "avatar": _asset_url(getattr(user or member, "display_avatar", None)),
            "servers": [guild.name for guild in shared if guild.get_member(owner_id) is not None],
        }

    async def h_playlists_discover(self, request: web.Request) -> web.Response:
        """Public playlists (with songs in them) by other people who share a
        server with this user, most liked first, with their owners' profiles."""
        user_id = self._user_id(request)
        shared = self._shared_guilds(user_id)
        profiles: dict[int, dict[str, Any] | None] = {}
        found = []
        for playlist in await asyncio.to_thread(playlist_store.list_public_playlists, self.storage):
            owner_id = playlist["owner_id"]
            if owner_id == user_id or not playlist["songs"]:
                continue
            if owner_id not in profiles:
                profile = self._profile_view(owner_id, shared)
                profiles[owner_id] = profile if profile["servers"] else None
            profile = profiles[owner_id]
            if profile is None:
                continue
            profile["playlist_count"] = profile.get("playlist_count", 0) + 1
            view = self._playlist_view(playlist, user_id, with_songs=False)
            view["owner_name"] = profile["name"] or view["owner_name"]
            found.append(view)
        found.sort(key=lambda p: (-p["likes"], p["display_name"].lower()))
        people = sorted((p for p in profiles.values() if p), key=lambda p: (-p["playlist_count"], (p["name"] or "").lower()))
        popular = [self._playlist_view(p, user_id, with_songs=False) for p in await self._public_playlists(user_id) if p["likes"]]
        return web.json_response({"profiles": people, "playlists": found, "popular": popular[:POPULAR_PLAYLISTS]})

    async def h_profile(self, request: web.Request) -> web.Response:
        """One person's profile and public playlists, for themselves and for
        people who share a server with them. Anyone else gets the same 404 as
        for a user who doesn't exist."""
        user_id = self._user_id(request)
        owner_raw = request.match_info["owner_id"]
        if not is_digits(owner_raw):
            raise BridgeError(404, "Profile not found.")
        owner_id = int(owner_raw)
        profile = self._profile_view(owner_id, self._shared_guilds(user_id))
        mine = owner_id == user_id
        if not mine and not profile["servers"]:
            raise BridgeError(404, "Profile not found.")
        playlists = [
            self._playlist_view(p, user_id, with_songs=False)
            for p in playlist_store.list_playlists(self.storage, owner_id)
            if p["status"] == "public" and (mine or p["songs"])
        ]
        profile.update(mine=mine, playlist_count=len(playlists))
        return web.json_response({"profile": profile, "playlists": playlists})

    async def h_playlist_view(self, request: web.Request) -> web.Response:
        """One playlist as this user may see it: their own, or someone's public one."""
        user_id = self._user_id(request)
        owner_raw = request.match_info["owner_id"]
        if not is_digits(owner_raw):
            raise BridgeError(404, "Playlist not found.")
        try:
            playlist = playlist_store.get_visible_playlist(self.storage, int(owner_raw), request.match_info["name"], viewer_id=user_id)
        except playlist_store.PlaylistError:
            # Missing and private look the same from outside.
            raise BridgeError(404, "Playlist not found.") from None
        return web.json_response({"playlist": self._playlist_view(playlist, user_id), "limits": {"songs": tiers.member_limit("songs", playlist["owner_id"])}})

    def _add_many(self, user_id: int, name: str, songs: list[dict[str, Any]]) -> tuple[dict[str, Any], int]:
        """add_songs takes a few songs per call (the Discord command's limit);
        feed it a longer list in pieces. Stops when the playlist is full."""
        store, step = playlist_store, playlist_store.MAX_SONGS_ADDED_PER_CALL
        result, total = store.get_playlist(self.storage, user_id, name), 0
        for start in range(0, len(songs), step):
            try:
                result, added = store.add_songs(self.storage, user_id, name, songs[start:start + step])
            except store.PlaylistError:
                if total:
                    break  # full part-way through: keep what went in
                raise
            total += added
            if added < len(songs[start:start + step]):
                break
        return result, total

    async def h_playlist_action(self, request: web.Request) -> web.Response:
        """Every change a user can make to playlists. The owner is always the
        acting user (from the URL the panel builds out of the session), so
        nobody can edit a playlist that isn't theirs; liking is the one action
        that names another owner, and the store refuses private playlists."""
        user_id = self._user_id(request)
        body = await self._json(request)
        action, name = str(body.get("action", "")), str(body.get("name", ""))
        store, path = playlist_store, self.storage

        def position(key: str) -> int:
            raw = str(body.get(key, ""))
            if not is_digits(raw):
                raise BridgeError(400, "Invalid position.")
            return int(raw)

        def same_song() -> None:
            """A page that still shows an older list can't act on whatever is at that place now (audit 5, UX-115)."""
            if "expect_title" not in body:
                return
            songs = (store.get_playlist(path, user_id, name) or {}).get("songs") or []
            at = position("position")
            if not 1 <= at <= len(songs) or str(songs[at - 1].get("title")) != str(body["expect_title"]):
                raise BridgeError(409, "The playlist changed since the page was loaded. Reload it and try again.")

        detail, result = "", None
        if action == "create":
            result = store.create_playlist(path, user_id, name)
            detail = f"Created {result['display_name']}"
        elif action == "rename":
            result = store.rename_playlist(path, user_id, name, str(body.get("new_name", "")))
            detail = f"Renamed to {result['display_name']}"
        elif action == "details":
            store.set_status(path, user_id, name, str(body.get("status", "")))
            result = store.set_description(path, user_id, name, str(body.get("description", "")))
            detail = "Saved"
        elif action == "delete":
            result = store.delete_playlist(path, user_id, name)
            detail = f"Deleted {result['display_name']}"
        elif action == "remove_song":
            same_song()
            result, removed = store.remove_song(path, user_id, name, position("position"))
            detail = f"Removed {removed.get('title', 'the song')}"
        elif action == "move_song":
            same_song()
            result = store.move_song(path, user_id, name, position("position"), position("to"))
            detail = "Moved"
        elif action == "shuffle":
            result = store.shuffle_playlist(path, user_id, name)
            detail = "Shuffled"
        elif action == "add_song":
            music = self.bot.get_cog("Music")
            if music is None:
                raise BridgeError(503, "Music is not available right now.")
            if store.get_playlist(path, user_id, name) is None:
                raise BridgeError(404, "Playlist not found.")  # before spending a search on it
            try:
                track = await music.extract_track(str(body.get("query", "")), requester=self.bot.get_user(user_id), guild_id=None)
            except RuntimeError as exc:
                raise BridgeError(409, str(exc)) from exc
            result, added = store.add_songs(path, user_id, name, [track.to_storage_dict()])
            detail = f"Added {track.title}" if added else "Nothing was added"
        elif action == "import":
            music = self.bot.get_cog("Music")
            if music is None:
                raise BridgeError(503, "Music is not available right now.")
            existing = store.get_playlist(path, user_id, name)
            if existing is None:
                raise BridgeError(404, "Playlist not found.")
            most = tiers.member_limit("songs", user_id)
            room = most - len(existing["songs"])
            if room <= 0:
                raise BridgeError(409, f"That playlist is already full ({most} songs max).")
            try:
                songs = await music.extract_playlist_songs(str(body.get("url", "")), room)
            except RuntimeError as exc:
                raise BridgeError(409, str(exc)) from exc
            result, added = self._add_many(user_id, name, songs)
            detail = f"Imported {added} song{'s' if added != 1 else ''}" + ("" if added == len(songs) else f" (the playlist is full at {most})")
        elif action in ("save_song", "save_queue"):
            # From the web player: copy what a server is playing into the
            # user's own playlist. Seeing the queue is all it takes.
            guild_raw = str(body.get("guild_id", ""))
            guild = self.bot.get_guild(int(guild_raw)) if is_digits(guild_raw) else None
            if guild is None or guild.get_member(user_id) is None:
                raise BridgeError(404, "Server not found.")
            if not self._web_enabled(guild, "web_player_enabled"):
                raise BridgeError(403, WEB_PLAYER_OFF)
            if not self._can_see_voice(guild, user_id):  # as the player view (F-53; audit 5, F-236)
                raise BridgeError(404, "Nothing is playing there.")
            music = self.bot.get_cog("Music")
            state = getattr(music, "guild_states", {}).get(guild.id) if music else None
            playing = ([state.current] if state and state.current else []) + (list(state.queue) if state else [])
            if action == "save_song":
                raw = str(body.get("position", "0"))  # 0 is the current track, 1.. the queue
                offset = 0 if state and state.current else 1
                index = int(raw) - offset if is_digits(raw) else -1
                if not 0 <= index < len(playing) or str(body.get("expect_title", playing[index].title)) != playing[index].title:
                    raise BridgeError(409, "The queue changed. Try again.")
                result, added = store.add_songs(path, user_id, name, [playing[index].to_storage_dict()])
                detail = f"Saved {playing[index].title} to {result['display_name']}" if added else "Nothing was added"
            else:
                if not playing:
                    raise BridgeError(409, "Nothing is playing or queued.")
                store.create_playlist(path, user_id, name)
                result, added = self._add_many(user_id, name, [track.to_storage_dict() for track in playing])
                detail = f"Saved {added} song{'s' if added != 1 else ''} as {result['display_name']}"
        elif action in ("like", "unlike"):
            owner_raw = str(body.get("owner_id", ""))
            if not is_digits(owner_raw):
                raise BridgeError(400, "Unknown playlist.")
            result, now_liked = store.toggle_like(path, int(owner_raw), name, user_id, desired=action == "like")
            detail = "Liked" if now_liked else "Removed from your liked playlists"
        else:
            raise BridgeError(400, "Unknown action.")
        return web.json_response({"ok": True, "detail": detail, "playlist": self._playlist_view(result, user_id, with_songs=False)})

    # ---------- moderation (server admins, from the website) ----------

    async def h_moderation(self, request: web.Request) -> web.Response:
        """What only Discord knows about a server's moderation state: who is
        timed out right now, and whether the bot could lift it. Warnings and
        temp bans are in the bot's database, which the panel reads itself."""
        guild = self._guild(request)
        self._site_access(guild, "moderation", "view", self._user_id(request, request.query.get("user_id", "")))
        muted = [
            {"user_id": str(member.id), "name": member.display_name, "avatar": _asset_url(getattr(member, "display_avatar", None)),
             "until": _iso(member.timed_out_until)}
            for member in guild.members if member.is_timed_out()
        ]
        muted.sort(key=lambda m: m["until"] or "")
        permissions = guild.me.guild_permissions if guild.me else None
        return web.json_response({
            "muted": muted,
            "bot_can_unmute": bool(permissions and permissions.moderate_members),
            "bot_can_unban": bool(permissions and permissions.ban_members),
        })

    async def h_tags_action(self, request: web.Request) -> web.Response:
        """Create, replace or delete one of a server's tags, as one of its admins."""
        guild = self._guild(request)
        body = await self._json(request)
        admin = self._rr_admin(guild, self._user_id(request, str(body.get("user_id", ""))))
        action, name = str(body.get("action", "")), str(body.get("name", ""))
        if action == "set":
            try:
                reply = body.get("reply")  # absent: keep the tag's reply switch as it is
                saved, created = tag_store.set_tag(self.storage, guild.id, name, str(body.get("content", "")), admin.id,
                                                   reply=None if reply is None else (reply is True or str(reply).lower() in ("1", "true", "on")),
                                                   options=body.get("options"))  # absent: keep the tag's options
            except tag_store.TagError as exc:
                raise BridgeError(400, str(exc)) from exc
            return web.json_response({"ok": True, "detail": f"{'Created' if created else 'Updated'} the tag {saved['name']}", "tag": saved["name"], "reply": bool(saved.get("reply", 1))})
        if action == "delete":
            removed = tag_store.delete_tag(self.storage, guild.id, name)
            if removed is None:
                raise BridgeError(404, "That tag no longer exists.")
            return web.json_response({"ok": True, "detail": f"Deleted the tag {removed['name']}", "before": removed})
        raise BridgeError(400, "Unknown action.")

    async def h_schedules_action(self, request: web.Request) -> web.Response:
        """Scheduled actions are automations now (owner decision 2026-12-03):
        the website no longer calls this, and an old page that still does is
        told where they went. Nothing is changed here, so what was moved to
        automations can't be deleted from under them."""
        raise BridgeError(410, "Scheduled actions are now automations: use one with the \"When the schedule fires\" event.")

    async def h_honeypot_action(self, request: web.Request) -> web.Response:
        """create: make a honeypot channel and switch the honeypot on for it.
        notice: post (or re-post) the warning with the count in the current one."""
        guild = self._guild(request)
        body = await self._json(request)
        admin = self._site_access(guild, "modules", "manage", self._user_id(request, str(body.get("user_id", ""))))
        action = str(body.get("action", ""))
        cog = self.bot.get_cog("Honeypot")
        if cog is None:
            raise BridgeError(503, "The honeypot isn't loaded on the bot.")
        permissions = guild.me.guild_permissions if guild.me else discord.Permissions.none()
        if action == "create":
            if not permissions.manage_channels:
                raise BridgeError(409, "The bot needs the Manage Channels permission to create a channel.")
            try:
                channel = await cog.create_channel(guild, str(body.get("name", "")), f"{admin} ({admin.id}) from the website")
            except discord.HTTPException as exc:
                raise BridgeError(409, f"Discord refused: {exc}") from exc
            except discord.RateLimited as exc:
                raise BridgeError(409, ratelimits.channel_limit_text(exc)) from exc
            warning = "" if permissions.ban_members else " The bot still needs the Ban Members permission to remove anyone"
            return web.json_response({"ok": True, "detail": f"Created #{channel.name} and turned the honeypot on.{warning}", "channel_id": str(channel.id)})
        if action == "notice":
            settings = get_guild_settings(self.storage, guild.id)
            channel = self._postable_channel(guild, str(settings.get("honeypot_channel_id") or ""))
            try:
                await cog.post_notice(channel)
            except discord.HTTPException as exc:
                raise BridgeError(409, f"Discord refused: {exc}") from exc
            return web.json_response({"ok": True, "detail": f"Posted the notice in #{channel.name}"})
        raise BridgeError(400, "Unknown action.")

    def _postable_channel(self, guild: discord.Guild, raw: str) -> Any:
        """A channel of this server the bot can post in, or a BridgeError saying why not."""
        channel = guild.get_channel(int(raw)) if is_digits(str(raw)) else None
        if channel is None or not hasattr(channel, "send"):
            raise BridgeError(400, "Choose a channel.")
        permissions = channel.permissions_for(guild.me) if guild.me else None
        if permissions is None or not (permissions.view_channel and permissions.send_messages):
            raise BridgeError(409, f"The bot can't send messages in #{channel.name}.")
        return channel

    async def h_stickies_action(self, request: web.Request) -> web.Response:
        """Set, stop, start or remove a channel's sticky message, as a server
        admin. The same steps as the /sticky commands, including posting it."""
        guild = self._guild(request)
        body = await self._json(request)
        admin = self._rr_admin(guild, self._user_id(request, str(body.get("user_id", ""))))
        action = str(body.get("action", ""))
        cog = self.bot.get_cog("Stickies")
        if cog is None:
            raise BridgeError(503, "Sticky messages are not available right now.")
        channel_raw = str(body.get("channel_id", ""))
        if action == "set":
            channel = self._postable_channel(guild, channel_raw)
            try:
                sticky = sticky_store.set_sticky(self.storage, guild.id, channel.id, str(body.get("content", "")), admin.id,
                                                 embed=bool(body.get("embed")), slow=bool(body.get("slow")))
            except sticky_store.StickyError as exc:
                raise BridgeError(400, str(exc)) from exc
            await cog.post(channel, sticky)
            return web.json_response({"ok": True, "detail": f"Stuck the message in #{channel.name}"})
        # The rest act on an existing sticky, which must belong to this server.
        existing = sticky_store.get(self.storage, int(channel_raw)) if is_digits(channel_raw) else None
        if existing is None or existing["guild_id"] != guild.id:
            raise BridgeError(404, "That sticky no longer exists.")
        channel = guild.get_channel(existing["channel_id"])
        name = f"#{channel.name}" if channel is not None else "a deleted channel"
        if action in ("stop", "start"):
            sticky = sticky_store.set_active(self.storage, existing["channel_id"], action == "start")
            if action == "start" and channel is not None:
                await cog.post(channel, sticky)
            return web.json_response({"ok": True, "detail": f"{'Restarted' if action == 'start' else 'Stopped'} the sticky in {name}"})
        if action == "remove":
            sticky_store.remove(self.storage, existing["channel_id"])
            cog.pacer.forget(existing["channel_id"])
            if channel is not None and existing.get("last_message_id"):
                try:
                    await channel.get_partial_message(existing["last_message_id"]).delete()
                except discord.HTTPException:
                    pass
            return web.json_response({"ok": True, "detail": f"Removed the sticky in {name}", "before": existing})
        raise BridgeError(400, "Unknown action.")

    # ---------- Server health ----------

    def _health_scan(self, guild: discord.Guild) -> None:
        findings, covered = health_checks.scan(guild, self.storage)
        health.replace_scan(self.storage, guild.id, findings, modules=covered)

    def _health_payload(self, guild: discord.Guild) -> dict[str, Any]:
        settings = get_guild_settings(self.storage, guild.id)
        problems = health.open_problems(self.storage, guild.id)
        modules = []
        for module in [*health_checks.checkable(), health_checks.SERVER]:
            mine = [p for p in problems if p["module"] == module]
            modules.append({"key": module, "name": health_checks.module_name(module), "on": health_checks.is_on(settings, module),
                            "problems": len(mine), "broken": sum(1 for p in mine if p["level"] == "broken")})
        ignored, fixed = health.ignored_problems(self.storage, guild.id), health.recently_fixed(self.storage, guild.id)
        for problem in problems + ignored + fixed:
            problem["module_name"] = health_checks.module_name(problem["module"])
        return {
            "problems": problems,
            "ignored": ignored,
            "fixed": fixed,
            "modules": modules,
            "alerts": settings.get("health_alerts", "off"),
            "checked_at": int(time.time()),
        }

    async def h_health_get(self, request: web.Request) -> web.Response:
        """The Server health page: a fresh scan of every module that is on,
        plus failures recorded while modules ran."""
        guild = self._guild(request)
        self._health_scan(guild)
        return web.json_response(self._health_payload(guild))

    async def h_health_action(self, request: web.Request) -> web.Response:
        """Check again, hide or show a problem, or choose daily alerts, as a server admin."""
        guild = self._guild(request)
        body = await self._json(request)
        self._rr_admin(guild, self._user_id(request, str(body.get("user_id", ""))))
        action = str(body.get("action", ""))
        if action == "recheck":
            self._health_scan(guild)
            return web.json_response({"ok": True, "detail": "Checked again", **self._health_payload(guild)})
        if action in ("ignore", "unignore"):
            target = str(body.get("target_id", "0"))
            if not is_digits(target):
                raise BridgeError(400, "Invalid problem.")
            if not health.set_ignored(self.storage, guild.id, str(body.get("module", "")), str(body.get("problem", "")), int(target), action == "ignore"):
                raise BridgeError(404, "That problem no longer exists.")
            return web.json_response({"ok": True, "detail": "Hidden" if action == "ignore" else "Shown again"})
        if action == "alerts":
            value = str(body.get("value", ""))
            if value not in ("off", "dm", "modlog"):
                raise BridgeError(400, "Pick off, dm or modlog.")
            update_guild_settings(self.storage, guild.id, {"health_alerts": value})
            return web.json_response({"ok": True, "detail": {"off": "Daily alerts are off", "dm": "Daily alerts go to the server owner",
                                                             "modlog": "Daily alerts go to the mod log"}[value]})
        raise BridgeError(400, "Unknown action.")

    async def h_health_summary(self, request: web.Request) -> web.Response:
        """For the bot owner: Broken problems across servers, and per-server counts."""
        raw = request.query.get("since", "")
        summary = health.summary(self.storage, since=int(raw) if is_digits(raw) else None)
        summary["per_guild"] = health.per_guild_counts(self.storage)
        return web.json_response(summary)

    async def h_rolemenus_action(self, request: web.Request) -> web.Response:
        """Post or delete a role menu, as a server admin. Creating one goes
        through the same role checks as /rolemenu create."""
        guild = self._guild(request)
        body = await self._json(request)
        admin = self._rr_admin(guild, self._user_id(request, str(body.get("user_id", ""))))
        action = str(body.get("action", ""))
        cog = self.bot.get_cog("RoleMenus")
        if cog is None:
            raise BridgeError(503, "Role menus are not available right now.")
        if action == "create":
            from cogs.rolemenus import build_view  # the cog's own components, so presses are handled the same way

            channel = self._postable_channel(guild, str(body.get("channel_id", "")))
            style, mode = str(body.get("style", "buttons")), str(body.get("mode", "multiple"))
            title = str(body.get("title", "")).strip()[:200] or "Pick your roles"
            description = str(body.get("description", "")).strip()[:1000]
            raw_roles = body.get("role_ids")
            if style not in role_menu_store.STYLES or mode not in role_menu_store.MODES or not isinstance(raw_roles, list):
                raise BridgeError(400, "Choose a style, a mode and the roles to offer.")
            role_ids = list(dict.fromkeys(int(r) for r in raw_roles if is_digits(str(r))))
            try:
                used, cap = role_menu_store.count_menus(self.storage, guild.id), tiers.limit("role_menus", guild.id)
                if used >= cap:
                    raise role_menu_store.RoleMenuError(f"This server has {used} of {cap} role menus. Delete one first." + tiers.vote_hint("role_menus", guild.id))
                roles = cog._check_roles(guild, admin, role_ids)
            except role_menu_store.RoleMenuError as exc:
                raise BridgeError(400, str(exc).replace("`", "")) from exc
            try:
                message = await channel.send(embed=cog.menu_embed(title, description, style, mode), view=build_view(roles, style, mode))
            except discord.HTTPException as exc:
                raise BridgeError(409, f"Discord refused the message: {exc}") from exc
            menu_id = role_menu_store.add_menu(self.storage, guild.id, channel.id, message.id, title, style, mode, [r.id for r in roles], admin.id, description)
            return web.json_response({"ok": True, "detail": f"Posted a role menu with {len(roles)} role{'s' if len(roles) != 1 else ''} in #{channel.name}", "id": menu_id})
        if action == "edit":
            raw, raw_roles = str(body.get("id", "")), body.get("role_ids")
            if not is_digits(raw) or not isinstance(raw_roles, list):
                raise BridgeError(400, "Choose the roles to offer.")
            before = role_menu_store.get_menu(self.storage, guild.id, int(raw))
            try:
                menu = await cog.apply_edit(
                    guild, admin, int(raw), title=str(body.get("title", "")), description=str(body.get("description", "")),
                    style=str(body.get("style", "")), mode=str(body.get("mode", "")),
                    role_ids=list(dict.fromkeys(int(r) for r in raw_roles if is_digits(str(r)))),
                )
            except role_menu_store.RoleMenuError as exc:
                raise BridgeError(404 if before is None else 400, str(exc).replace("`", "")) from exc
            return web.json_response({"ok": True, "detail": f"Updated the role menu {menu['title']}", "before": before})
        if action == "delete":
            raw = str(body.get("id", ""))
            menu = role_menu_store.delete_menu(self.storage, guild.id, int(raw)) if is_digits(raw) else None
            if menu is None:
                raise BridgeError(404, "That role menu no longer exists.")
            channel = guild.get_channel(menu["channel_id"])
            if channel is not None:
                try:
                    await channel.get_partial_message(menu["message_id"]).delete()
                except discord.HTTPException:
                    pass  # the message is already gone
            return web.json_response({"ok": True, "detail": "Deleted the role menu", "before": menu})
        raise BridgeError(400, "Unknown action.")

    MEMBER_SEARCH_RESULTS = 25

    async def h_member_search(self, request: web.Request) -> web.Response:
        """Members of a server matching a name or ID, for its admins: who they
        are, their roles, and how much moderation history they have. An exact
        ID also finds someone who has left, as far as the bot still knows them."""
        guild = self._guild(request)
        self._site_access(guild, ("members", "moderation"), "view", self._user_id(request, request.query.get("user_id", "")))
        query = str(request.query.get("q", "")).strip().lower()[:60]
        if not query:
            return web.json_response({"members": [], "more": False})

        def rank(member: discord.Member) -> int | None:
            names = [member.name.lower(), member.display_name.lower(), (getattr(member, "global_name", None) or "").lower()]
            if query == str(member.id) or query in names:
                return 0
            if any(name.startswith(query) for name in names):
                return 1
            return 2 if any(query in name for name in names) else None

        ranked = sorted(((rank(m), m.display_name.lower(), m) for m in guild.members if rank(m) is not None), key=lambda item: item[:2])
        found = [self._member_card(guild, member) for _, _, member in ranked[: self.MEMBER_SEARCH_RESULTS]]
        if not found and is_digits(query):
            user = self.bot.get_user(int(query))
            found = [{"user_id": query, "name": str(user) if user else None, "display_name": str(user) if user else None,
                      "avatar": _asset_url(getattr(user, "display_avatar", None)), "bot": bool(getattr(user, "bot", False)),
                      "in_server": False, "joined_at": None, "created_at": _iso(getattr(user, "created_at", None)), "roles": [],
                      "muted_until": None, **self._history_counts(guild.id, int(query))}]
        return web.json_response({"members": found, "more": len(ranked) > self.MEMBER_SEARCH_RESULTS})

    def _history_counts(self, guild_id: int, user_id: int) -> dict[str, int]:
        return {"warnings": warning_store.count_warnings(self.storage, guild_id, user_id),
                "cases": case_store.count_cases(self.storage, guild_id, user_id)}

    def _member_card(self, guild: discord.Guild, member: discord.Member) -> dict[str, Any]:
        roles = [{"id": str(role.id), "name": role.name, "color": f"#{role.color.value:06x}" if role.color.value else None}
                 for role in sorted(member.roles, key=lambda r: r.position, reverse=True) if not role.is_default()]
        muted = member.timed_out_until if member.is_timed_out() else None
        return {
            "user_id": str(member.id), "name": str(member), "display_name": member.display_name,
            "avatar": _asset_url(getattr(member, "display_avatar", None)), "bot": member.bot, "in_server": True,
            "owner": guild.owner_id == member.id, "admin": bool(guild.owner_id == member.id or member.guild_permissions.administrator),
            "joined_at": _iso(member.joined_at), "created_at": _iso(member.created_at), "roles": roles[:30],
            "muted_until": _iso(muted), **self._history_counts(guild.id, member.id),
        }

    # ---------- ban appeals ----------
    #
    # A ban appeal is a form (utils/forms_service.py): the server's built-in
    # one, which only a banned user can answer and whose approval unbans.
    # These routes are the ones the appeal page and the Moderation tab have
    # always used; they now read and write that form.

    def _appeal_preview(self, request: web.Request, user_id: int) -> discord.Guild:
        """The server, for staff trying the appeal form out. Works whether or not appeals are switched on yet."""
        guild = self._guild(request)
        self._site_access(guild, ("modules", "forms", "moderation"), "view", user_id)
        return guild

    def _appeal_guild(self, request: web.Request) -> discord.Guild:
        """The server an appeal is for. One the bot is not in, or that takes no
        appeals, gets the same 404 as any other reason not to show the form."""
        raw = request.match_info["guild_id"]
        guild = self.bot.get_guild(int(raw)) if is_digits(raw) else None
        if guild is None or not get_guild_settings(self.storage, guild.id).get("appeals_enabled"):
            raise BridgeError(404, "This server isn't taking appeals.")
        return guild

    @staticmethod
    def _appeal_questions(form: dict[str, Any]) -> list[dict[str, Any]]:
        return [{**item, "type": item["kind"], "options": item.get("options", [])} for item in forms_store.questions(form["items"])]

    async def h_appeal_form(self, request: web.Request) -> web.Response:
        user_id = self._user_id(request, request.query.get("user_id", ""))
        preview = request.query.get("preview") == "1"
        service = self.forms_service
        if preview:
            guild = self._appeal_preview(request, user_id)
            form = service.appeal_form(guild.id)
            standing = {"can_respond": True, "reason": "", "mine": []}
        else:
            guild = self._appeal_guild(request)
            form = service.appeal_form(guild.id)
            try:
                standing = await service.standing(guild, form, user_id)
            except forms_store.FormError as exc:
                raise BridgeError(409, str(exc)) from exc
            if not standing["available"]:
                raise BridgeError(404, "This server isn't taking appeals.")
        latest = standing["mine"][0] if standing["mine"] else None
        reason = standing["reason"].replace("Your response is waiting to be read.", "Your appeal is waiting for the moderators to read it.") \
            .replace("Your last response was not accepted.", "Your last appeal was denied.")
        return web.json_response({
            "guild": {"id": str(guild.id), "name": guild.name, "icon": _asset_url(guild.icon)},
            "form": self._for_answering(form), "questions": self._appeal_questions(form),
            "intro": form["description"], "preview": preview, "can_appeal": standing["can_respond"], "reason": reason,
            "latest": {"status": latest["status"], "created_at": latest["created_at"], "decision_note": latest["decision_note"]} if latest else None,
            "limits": {"answer": forms_store.MAX_ANSWER, "short": forms_store.MAX_SHORT_ANSWER},
            "pickers": {},
        })

    async def h_appeal_submit(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        user_id = self._user_id(request, str(body.get("user_id", "")))
        test = bool(body.get("test"))
        guild = self._appeal_preview(request, user_id) if test else self._appeal_guild(request)
        service = self.forms_service
        form = service.appeal_form(guild.id)
        answers = body.get("answers")
        if isinstance(answers, list):  # the older shape: one answer per question, in order
            answers = {question["id"]: answer for question, answer in zip(forms_store.questions(form["items"]), answers)}
        if not isinstance(answers, dict):
            raise BridgeError(400, "Answers are required.")
        try:
            result = await service.respond(guild, form, user_id, str(body.get("user_name", "")), answers, test=test)
        except forms_store.FormError as exc:
            text = str(exc)
            if text == "That form isn't available.":
                raise BridgeError(404, "This server isn't taking appeals.") from exc
            raise BridgeError(409, text.replace("Your response is waiting to be read.", "Your appeal is waiting for the moderators to read it.")
                              .replace("Your last response was not accepted.", "Your last appeal was denied.")) from exc
        raw = str(form["options"]["channel_id"] or "")
        channel_id = int(raw) if is_digits(raw) else get_mod_log_channel_id(self.storage, guild.id)
        channel = guild.get_channel(channel_id) if channel_id else None
        return web.json_response({"ok": True, "appeal_id": result["response_id"], "notified": result["notified"],
                                  "channel": getattr(channel, "name", None) if channel is not None and result["notified"] else None})

    async def _decide_appeal(self, guild: discord.Guild, admin: discord.Member, approved: bool, appeal_raw: str, note: str, mod_log) -> web.Response:
        if not is_digits(appeal_raw):
            raise BridgeError(400, "An appeal ID is required.")
        service = self.forms_service
        try:
            result = await service.decide(guild, service.appeal_form(guild.id), int(appeal_raw), approved, admin, note)
        except forms_store.FormError as exc:
            raise BridgeError(409 if "refused" in str(exc) else 404, str(exc).replace("That response", "That appeal")) from exc
        decided = result["response"]
        target = self.bot.get_user(decided["user_id"])
        if target is None:
            try:
                target = await self.bot.fetch_user(decided["user_id"])
            except discord.HTTPException:
                target = None
        await mod_log("ban", "🔓 Ban Appeal Approved" if approved else "📪 Ban Appeal Denied", target)
        return web.json_response({"ok": True, "detail": "Approved the appeal and unbanned the user" if approved else "Denied the appeal", "before": decided})

    async def h_moderation_action(self, request: web.Request) -> web.Response:
        """unmute (lift a timeout) or clear_warnings (all of one member's), by a
        server admin. Both are reported to the mod log like the commands."""
        guild = self._guild(request)
        body = await self._json(request)
        admin = self._site_access(guild, "moderation", "manage", self._user_id(request, str(body.get("user_id", ""))))
        action, target_raw = str(body.get("action", "")), str(body.get("target_id", ""))
        moderation = self.bot.get_cog("Moderation")

        async def mod_log(event: str, title: str, target: Any) -> None:
            if moderation is None or target is None:
                return
            try:
                await moderation._log_mod_action(
                    guild, event=event, title=title, color=self.bot.embeds.success_color,
                    target=target, moderator=admin, reason=str(body.get("note") or "From the web panel"),
                )
            except Exception:  # noqa: BLE001 - the action already happened; a failed log entry mustn't undo that
                log.exception("Could not write a mod-log entry for a panel action")

        if action in ("approve_appeal", "deny_appeal"):
            return await self._decide_appeal(guild, admin, action == "approve_appeal", str(body.get("appeal_id", "")), str(body.get("note", "")), mod_log)
        if action == "remove_appeal":
            appeal_raw = str(body.get("appeal_id", ""))
            removed = forms_store.get_response(self.storage, guild.id, int(appeal_raw)) if is_digits(appeal_raw) else None
            if removed is not None and (not removed["test"] or removed["form_id"] != self.forms_service.appeal_form(guild.id)["id"]):
                removed = None
            if removed is not None:
                forms_store.remove_response(self.storage, guild.id, removed["id"])
            if removed is None:
                raise BridgeError(404, "Only test appeals can be removed, and that one no longer exists.")
            return web.json_response({"ok": True, "detail": "Removed the test appeal", "before": removed})
        if action == "remove_note":
            note_raw = str(body.get("note_id", ""))
            removed = case_store.remove_note(self.storage, guild.id, int(note_raw)) if is_digits(note_raw) else None
            if removed is None:
                raise BridgeError(404, "That note no longer exists.")
            return web.json_response({"ok": True, "detail": "Removed the note", "before": removed})
        if not is_digits(target_raw):
            raise BridgeError(400, "A member ID is required.")
        target_id = int(target_raw)
        if action == "add_note":
            try:
                note_id = case_store.add_note(self.storage, guild.id, target_id, admin.id, str(body.get("note", "")))
            except case_store.CaseError as exc:
                raise BridgeError(400, str(exc)) from exc
            return web.json_response({"ok": True, "detail": "Saved the note", "note_id": note_id})
        def outranks(target: discord.Member) -> bool:
            # the rank rule of /unmute and /warnings clear (audit 2 F-93), on the website too (audit 5, F-225)
            if guild.owner_id == admin.id:
                return True
            if target.id == guild.owner_id:
                return False
            own_top = getattr(admin, "top_role", None)
            return own_top is not None and own_top > target.top_role

        if action == "unmute":
            member = guild.get_member(target_id)
            if member is None:
                raise BridgeError(404, "That member is no longer in the server.")
            if not member.is_timed_out():
                return web.json_response({"ok": True, "detail": f"{member.display_name} isn't muted"})
            if member.id != admin.id and not outranks(member):
                raise BridgeError(403, "You can't unmute someone at or above your highest role.")
            try:
                await member.timeout(None, reason=f"By {admin} ({admin.id}) from the web panel")
            except discord.Forbidden:
                raise BridgeError(409, "The bot doesn't have permission to unmute that member.") from None
            except discord.HTTPException as exc:
                raise BridgeError(409, f"Discord refused the unmute: {exc}") from exc
            await mod_log("mute", "🔊 Member Unmuted", member)
            detail = f"Unmuted {member.display_name}"
        elif action == "clear_warnings":
            if target_id == admin.id and guild.owner_id != admin.id:
                raise BridgeError(403, "You can't clear your own warnings.")
            senior = guild.get_member(target_id)
            if senior is not None and not outranks(senior):
                raise BridgeError(403, "You can't clear the warnings of someone at or above your highest role.")
            removed = warning_store.clear_warnings(self.storage, guild.id, target_id)
            if removed:
                await mod_log("warn", "🧹 Warnings Cleared", guild.get_member(target_id) or self.bot.get_user(target_id))
            detail = f"Cleared {removed} warning{'s' if removed != 1 else ''}"
            return web.json_response({"ok": True, "detail": detail, "removed": removed})
        else:
            raise BridgeError(400, "Unknown action.")
        log.info("Panel moderation action %s in guild %s by %s on %s", action, guild.id, admin.id, target_id)
        return web.json_response({"ok": True, "detail": detail})

    # ---------- reaction roles (server admins, from the website) ----------

    RR_MAX_PAIRS = 10
    RR_BOT_PERMISSIONS = ("view_channel", "send_messages", "embed_links", "add_reactions", "read_message_history")

    def _site_access(self, guild: discord.Guild, areas: str | tuple[str, ...], level: str, user_id: int) -> discord.Member:
        """The acting member, who must be allowed that much of one of these
        areas of the server's pages (utils/site_access.py): the permission the
        server's admins chose for it, Administrator until they choose. The
        panel checks this too; the bot never relies on its caller for it."""
        member = guild.get_member(user_id)
        if member is None:
            raise BridgeError(403, "You are not a member of this server.")
        access = site_access.access_for(member.guild_permissions, get_guild_settings(self.storage, guild.id), is_owner=guild.owner_id == member.id)
        if not any(access[area][level] for area in ((areas,) if isinstance(areas, str) else areas)):
            raise BridgeError(403, "You don't have the permission this server asks for to do that on the website.")
        return member

    def _rr_admin(self, guild: discord.Guild, user_id: int) -> discord.Member:
        """The acting member, who must hold Administrator (or own the server).
        The panel checks this too; it is repeated here so the bot never relies
        on its caller for it."""
        member = guild.get_member(user_id)
        if member is None or not (guild.owner_id == member.id or member.guild_permissions.administrator):
            raise BridgeError(403, "You need the Administrator permission in this server.")
        return member

    @staticmethod
    def _rr_role_problem(guild: discord.Guild, role: discord.Role, member: discord.Member) -> str | None:
        """Why this member may not hand out this role via a reaction, or None.
        Same rules as /reactionrole add (cogs/reactionroles.py _add_one)."""
        if role.is_default():
            return "@everyone can't be a reaction role."
        if role.managed:
            return f"{role.name} is managed by an integration and can't be assigned."
        if not role < guild.me.top_role:
            return f"{role.name} is above the bot's highest role, so the bot can't assign it."
        # Discord's own rule: nobody hands out roles at or above their own rank.
        if member.id != guild.owner_id and role >= member.top_role:
            return f"{role.name} is at or above your own highest role."
        from cogs.verification import role_is_elevated

        if role_is_elevated(role):
            return f"{role.name} has moderation permissions, so it can't be handed out by a reaction."
        return None

    def _rr_channel(self, guild: discord.Guild, raw: Any) -> discord.abc.GuildChannel:
        channel = (guild.get_channel(int(raw)) or guild.get_thread(int(raw))) if is_digits(str(raw)) else None
        if channel is None or not hasattr(channel, "fetch_message"):
            raise BridgeError(404, "That channel isn't in this server.")
        permissions = channel.permissions_for(guild.me)
        missing = [name.replace("_", " ") for name in self.RR_BOT_PERMISSIONS if not getattr(permissions, name)]
        if missing:
            raise BridgeError(409, f"The bot is missing permissions in #{channel.name}: {', '.join(missing)}.")
        return channel

    @staticmethod
    def _rr_emoji_view(text: str) -> dict[str, Any]:
        emoji = discord.PartialEmoji.from_str(text)
        if emoji.id:
            extension = "gif" if emoji.animated else "png"
            return {"text": text, "name": emoji.name, "url": f"https://cdn.discordapp.com/emojis/{emoji.id}.{extension}?size=48"}
        return {"text": text, "name": text, "url": None}

    async def _rr_add_one(self, guild, message, emoji_text: str, role_raw: Any, member) -> str:
        """Map one emoji on `message` to a role. Returns the stored emoji text."""
        role = guild.get_role(int(role_raw)) if is_digits(str(role_raw)) else None
        if role is None:
            raise BridgeError(404, "That role no longer exists.")
        problem = self._rr_role_problem(guild, role, member)
        if problem:
            raise BridgeError(403, problem)
        emoji_text = (emoji_text or "").strip()
        if not emoji_text or len(emoji_text) > 80:
            raise BridgeError(400, "Enter an emoji.")
        emoji = discord.PartialEmoji.from_str(emoji_text)
        try:
            await message.add_reaction(emoji)
        except discord.HTTPException as exc:
            raise BridgeError(400, f"\"{emoji_text}\" isn't an emoji the bot can use. Use a standard emoji or one from this server.") from exc
        try:
            reaction_role_store.add_mapping(self.storage, guild.id, message.id, message.channel.id, str(emoji), role.id)
        except reaction_role_store.ReactionRoleError:
            try:
                await message.remove_reaction(emoji, self.bot.user)
            except discord.HTTPException:
                pass
            raise
        return str(emoji)

    async def h_rr_overview(self, request: web.Request) -> web.Response:
        guild = self._guild(request)
        member = self._rr_admin(guild, self._user_id(request, request.query.get("user_id", "")))
        me = guild.me
        groups: dict[int, dict[str, Any]] = {}
        for row in reaction_role_store.list_for_guild(self.storage, guild.id):
            channel = guild.get_channel(row["channel_id"])
            role = guild.get_role(row["role_id"])
            group = groups.setdefault(
                row["message_id"],
                {
                    "message_id": str(row["message_id"]),
                    "channel_id": str(row["channel_id"]),
                    "channel_name": channel.name if channel else None,
                    "url": f"https://discord.com/channels/{guild.id}/{row['channel_id']}/{row['message_id']}",
                    "items": [],
                },
            )
            group["items"].append(
                {
                    "emoji": self._rr_emoji_view(row["emoji"]),
                    "role_id": str(row["role_id"]),
                    "role_name": role.name if role else None,
                    "role_color": f"#{role.color.value:06x}" if role and role.color.value else None,
                }
            )
        roles = [
            {"id": str(role.id), "name": role.name, "color": f"#{role.color.value:06x}" if role.color.value else None}
            for role in sorted(guild.roles, key=lambda r: r.position, reverse=True)
            if self._rr_role_problem(guild, role, member) is None
        ]
        channels = []
        for channel in sorted(guild.text_channels, key=lambda c: (c.position, c.id)):
            permissions = channel.permissions_for(me)
            if all(getattr(permissions, name) for name in self.RR_BOT_PERMISSIONS):
                channels.append({"id": str(channel.id), "name": channel.name, "category": channel.category.name if channel.category else ""})
        used = reaction_role_store.count_for_guild(self.storage, guild.id)
        return web.json_response(
            {
                "messages": list(groups.values()),
                "roles": roles,
                "channels": channels,
                "emojis": [self._rr_emoji_view(str(emoji)) for emoji in guild.emojis if emoji.available][:200],
                "used": used,
                "limit": tiers.limit("reaction_roles", guild.id),
                "max_pairs": self.RR_MAX_PAIRS,
                "bot_can_manage_roles": bool(me.guild_permissions.manage_roles),
            }
        )

    async def h_rr_add(self, request: web.Request) -> web.Response:
        """Add one emoji -> role to a message that already exists."""
        guild = self._guild(request)
        body = await self._json(request)
        member = self._rr_admin(guild, self._user_id(request, str(body.get("user_id", ""))))
        try:
            link_guild, channel_id, message_id = parse_message_link(str(body.get("message_link", "")))
        except ValueError as exc:
            raise BridgeError(400, "That isn't a message link. In Discord, right-click the message and choose Copy Message Link.") from exc
        if link_guild != str(guild.id):
            raise BridgeError(400, "That message is in a different server.")
        channel = self._rr_channel(guild, channel_id)
        try:
            message = await channel.fetch_message(message_id)
        except discord.HTTPException as exc:
            raise BridgeError(404, "The bot couldn't find that message. It may have been deleted.") from exc
        emoji = await self._rr_add_one(guild, message, str(body.get("emoji", "")), body.get("role_id"), member)
        log.info("Panel added reaction role in guild %s by user %s", guild.id, member.id)
        return web.json_response({"ok": True, "emoji": emoji, "message_id": str(message.id)})

    async def h_rr_create(self, request: web.Request) -> web.Response:
        """Post a new embed in a channel and attach emoji -> role pairs to it."""
        guild = self._guild(request)
        body = await self._json(request)
        member = self._rr_admin(guild, self._user_id(request, str(body.get("user_id", ""))))
        title, description = str(body.get("title", "")).strip(), str(body.get("description", "")).strip()
        if not 1 <= len(title) <= 256 or not 1 <= len(description) <= 2000:
            raise BridgeError(400, "Give the message a title (up to 256 characters) and a description (up to 2000).")
        color = None
        if str(body.get("color") or "").strip():
            value = parse_hex_color(str(body["color"]))
            if value is None:
                raise BridgeError(400, "Use a hex color like #5865F2, or leave it empty.")
            color = discord.Color(value)
        pairs = [p for p in (body.get("pairs") or []) if isinstance(p, dict) and str(p.get("emoji", "")).strip()]
        if not pairs or len(pairs) > self.RR_MAX_PAIRS:
            raise BridgeError(400, f"Add between 1 and {self.RR_MAX_PAIRS} emoji and role pairs.")
        if len({str(p["emoji"]).strip() for p in pairs}) != len(pairs):
            raise BridgeError(400, "Each emoji can only be used once per message.")
        # Check every role before posting anything, so a bad pair can't leave a
        # half-configured message in the channel.
        for pair in pairs:
            role = guild.get_role(int(pair["role_id"])) if is_digits(str(pair.get("role_id", ""))) else None
            if role is None:
                raise BridgeError(400, f"Choose a role for {pair['emoji']}.")
            problem = self._rr_role_problem(guild, role, member)
            if problem:
                raise BridgeError(403, problem)
        used = reaction_role_store.count_for_guild(self.storage, guild.id)
        if used + len(pairs) > tiers.limit("reaction_roles", guild.id):
            raise BridgeError(409, f"This server has {used} of {tiers.limit('reaction_roles', guild.id)} reaction roles." + tiers.vote_hint("reaction_roles", guild.id))
        channel = self._rr_channel(guild, body.get("channel_id"))

        embeds = getattr(self.bot, "embeds", None)
        embed = embeds.create(title=title, description=description, color=color) if embeds else discord.Embed(title=title, description=description, color=color)
        try:
            message = await channel.send(embed=embed)
        except discord.HTTPException as exc:
            raise BridgeError(409, f"The bot couldn't post in #{channel.name}: {exc}") from exc
        added, failed = [], []
        for pair in pairs:
            try:
                added.append(await self._rr_add_one(guild, message, str(pair["emoji"]), pair["role_id"], member))
            except (BridgeError, reaction_role_store.ReactionRoleError) as exc:
                failed.append({"emoji": str(pair["emoji"]), "error": getattr(exc, "message", str(exc))})
        if not added:
            # Nothing usable: don't leave an inert message behind.
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            raise BridgeError(400, failed[0]["error"] if failed else "No emoji could be added.")
        log.info("Panel created a reaction-role message in guild %s by user %s", guild.id, member.id)
        return web.json_response(
            {"ok": True, "message_id": str(message.id), "channel": channel.name, "added": added, "failed": failed,
             "url": f"https://discord.com/channels/{guild.id}/{channel.id}/{message.id}"}
        )

    async def h_rr_remove(self, request: web.Request) -> web.Response:
        """Remove one mapping, or every mapping on a message (emoji omitted).
        Also takes the bot's own reaction off, as /reactionrole remove does."""
        guild = self._guild(request)
        body = await self._json(request)
        self._rr_admin(guild, self._user_id(request, str(body.get("user_id", ""))))
        raw_message = str(body.get("message_id", ""))
        if not is_digits(raw_message):
            raise BridgeError(400, "message_id is required.")
        message_id, emoji_text = int(raw_message), str(body.get("emoji") or "")
        # Only this server's mappings are ever touched.
        rows = [r for r in reaction_role_store.list_for_message(self.storage, message_id) if r["guild_id"] == guild.id]
        if emoji_text:
            rows = [r for r in rows if r["emoji"] == emoji_text]
        if not rows:
            raise BridgeError(404, "That reaction role no longer exists.")
        for row in rows:
            reaction_role_store.remove_mapping(self.storage, message_id, row["emoji"])
        channel = guild.get_channel(rows[0]["channel_id"])
        if channel is not None and hasattr(channel, "fetch_message"):
            try:
                message = await channel.fetch_message(message_id)
                for row in rows:
                    await message.clear_reaction(discord.PartialEmoji.from_str(row["emoji"]))
            except discord.HTTPException:
                pass  # message gone or no permission: the mapping is removed either way
        log.info("Panel removed %s reaction role(s) in guild %s", len(rows), guild.id)
        return web.json_response({"ok": True, "removed": _stringify_ids(rows)})

    # ---------- newsletter (owner announcements by DM) ----------

    def _newsletter_audiences(self) -> dict[str, dict[str, Any]]:
        opted_out = newsletter_store.opted_out_ids(self.storage)
        result = {}
        for audience in newsletter_store.AUDIENCES:
            found = collect_recipients(self.bot.guilds, audience, opted_out)
            result[audience] = {"recipients": len(found["user_ids"]), "opted_out": found["opted_out"], "guilds": found["guilds"]}
        return result

    async def h_newsletter_overview(self, request: web.Request) -> web.Response:
        sends = newsletter_store.list_sends(self.storage)
        for send in sends:
            send["failures"] = newsletter_store.failure_summary(self.storage, send["id"]) if send["counts"]["failed"] else []
        return web.json_response(
            {
                "audiences": self._newsletter_audiences(),
                "opted_out_total": len(newsletter_store.opted_out_ids(self.storage)),
                "sends": sends,
                "running_id": self.newsletter.running_id,
                "note": self.newsletter.note,
                "limits": {"title": newsletter_store.MAX_TITLE_LENGTH, "body": newsletter_store.MAX_BODY_LENGTH},
            }
        )

    async def h_newsletter_test(self, request: web.Request) -> web.Response:
        """Send the draft to the bot owner only, exactly as recipients will see it."""
        body = await self._json(request)
        title, text, _ = newsletter_store.validate(str(body.get("title", "")), str(body.get("body", "")), "owners")
        try:
            await self.newsletter.send_test(title, text, self.bot.config.owner_id)
        except discord.Forbidden as exc:
            raise BridgeError(409, _dm_refused(exc)) from exc
        except discord.HTTPException as exc:
            raise BridgeError(502, f"Could not DM you the test: {exc}") from exc
        return web.json_response({"ok": True})

    async def h_newsletter_send(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        title, text, audience = newsletter_store.validate(
            str(body.get("title", "")), str(body.get("body", "")), str(body.get("audience", ""))
        )
        if self.newsletter.running_id is not None:
            raise BridgeError(409, "A newsletter is already being sent. Wait for it to finish or cancel it.")
        found = collect_recipients(self.bot.guilds, audience, newsletter_store.opted_out_ids(self.storage))
        if not found["user_ids"]:
            raise BridgeError(409, "There is nobody to send to.")
        # The panel shows a count before sending; refuse if it changed a lot
        # underneath (e.g. the member cache was still filling), so the owner
        # never sends to far more people than they confirmed.
        expected = body.get("expected")
        if isinstance(expected, int) and len(found["user_ids"]) > expected * 1.2 + 5:
            raise BridgeError(409, f"The audience grew to {len(found['user_ids'])} since you looked. Reload and confirm again.")
        send_id = newsletter_store.create_send(self.storage, title, text, audience, found["user_ids"])
        self.newsletter.start(send_id)
        log.info("Panel started newsletter %s to %s recipients (%s)", send_id, len(found["user_ids"]), audience)
        return web.json_response({"ok": True, "id": send_id, "recipients": len(found["user_ids"])})

    async def h_newsletter_resume(self, request: web.Request) -> web.Response:
        raw = request.match_info["send_id"]
        send = newsletter_store.get_send(self.storage, int(raw)) if is_digits(raw) else None
        if send is None:
            raise BridgeError(404, "No such newsletter.")
        if send["state"] not in newsletter_store.RESUMABLE_STATES or not send["counts"]["pending"]:
            raise BridgeError(409, "That newsletter has nothing left to send.")
        self.newsletter.start(send["id"])  # only still-pending recipients are messaged
        return web.json_response({"ok": True, "remaining": send["counts"]["pending"]})

    async def h_newsletter_cancel(self, request: web.Request) -> web.Response:
        if not self.newsletter.cancel():
            raise BridgeError(409, "No newsletter is being sent right now.")
        return web.json_response({"ok": True})


def _dm_refused(exc: discord.Forbidden) -> str:
    """Explain a refused DM to the owner. Discord does not say which privacy
    rule applied, so this names the usual one and how to change it."""
    return (
        f"Discord refused the DM to your account (error {exc.code}). The bot is working; this is decided by your "
        "Discord privacy settings. Turn on direct messages from server members for at least one server you share "
        "with the bot (right-click the server, Privacy Settings, Direct Messages), then try again."
    )


def _day(ts: int) -> str:
    """A UNIX time as a plain UTC date and time, for sentences in the owner's audit log."""
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _stringify_ids(value: Any) -> Any:
    """Make a stored record JSON-safe for any consumer: big ints become strings."""
    if isinstance(value, dict):
        return {key: _stringify_ids(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_stringify_ids(item) for item in value]
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) > 2**53:
        return str(value)
    return value


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PanelBridge(bot))
