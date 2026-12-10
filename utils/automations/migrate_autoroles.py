"""Moving each server's /autorole roles into an automation (owner decision 2026-12-02).

Each server's `autoroles` setting becomes a "member joins" automation that
skips bots and gives those roles, as /autorole did. It runs as the server's
owner, the only person every check lets through, since /autorole kept no
record of who set it. The `autoroles` setting itself is left as it was.

Safe to run again: a server is done once its marker row exists, and roles an
existing join automation already gives (including one this migration made
before a crash) are not given twice. plan() decides from plain data, so it is
tested without Discord; snapshot() turns a discord.py guild into that data.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import discord

from utils.automations import graph, model, store
from utils.modules import enabled_in
from utils.numbers import is_digits
from utils.settings import get_guild_settings, update_guild_settings

LOGGER = logging.getLogger(__name__)
KEY = "autoroles-v1"
NAME = "Auto roles (from /autorole)"
STEPS_PER_AUTOMATION = model.LIMITS["steps_per_automation"]


def snapshot(guild: Any, bot_member: Any) -> dict[str, Any]:
    """What plan() needs to know about a server, as plain data."""
    elevated = discord.Permissions.elevated().value
    return {
        "id": guild.id, "owner_id": guild.owner_id,
        "bot_top": max((role.position for role in getattr(bot_member, "roles", []) or []), default=0),
        "roles": {role.id: {"name": role.name, "position": role.position, "managed": bool(role.managed),
                            "default": role.is_default(), "elevated": bool(role.permissions.value & elevated)}
                  for role in guild.roles},
    }


def _covered(automations: list[dict[str, Any]]) -> set[int]:
    """Roles a server's join automations already give everyone who joins."""
    roles = set()
    for automation in automations:
        rule = graph.ensure_v2(automation["rule"])
        if rule.get("trigger", {}).get("type") != "member_join":
            continue
        if not (automation["enabled"] or automation.get("limit_exempt")):
            continue
        filters = graph.upstream(rule, graph.EVENT_ID, "only_if")
        if any(n["type"] != "and" and not (n["type"] == "is_bot" and n["options"].get("value") is False) for n in filters):
            continue  # only some members get these
        roles |= {int(s["options"]["role"]) for s in graph.main_chain(rule) if s["type"] == "add_role" and is_digits(str(s["options"].get("role")))}
    return roles


def join_roles(storage_path: Path, guild_id: int) -> set[int]:
    """Roles every new member gets from the server's switched-on join
    automations (what /prune's "default" mode treats as default roles)."""
    return _covered([a for a in store.list_for_guild(storage_path, guild_id) if a["active"]])


def _why_skipped(role: dict[str, Any] | None, bot_top: int) -> str | None:
    if role is None:
        return "deleted"
    if role["default"] or role["managed"]:
        return "managed by Discord or an integration"
    if role["elevated"]:
        return "has moderation permissions"
    if role["position"] >= bot_top:
        return "at or above the bot's highest role"
    return None


def plan(settings: dict[str, Any], guild: dict[str, Any], automations: list[dict[str, Any]]) -> dict[str, Any]:
    """What to create for one server. Pure: no database, no Discord."""
    stored = [int(r) for r in settings.get("autoroles") or [] if is_digits(str(r))]
    stored = list(dict.fromkeys(stored))  # keep order, drop repeats
    kept, skipped = [], {}
    for role_id in stored:
        why = _why_skipped(guild["roles"].get(role_id), guild["bot_top"])
        if why:
            skipped[str(role_id)] = why
        else:
            kept.append(role_id)
    covered = _covered(automations)
    already = [r for r in kept if r in covered]
    todo = [r for r in kept if r not in covered]
    taken = {a["name"].lower() for a in automations}
    creates = []
    for start in range(0, len(todo), STEPS_PER_AUTOMATION):
        number, name = 1, NAME
        while name.lower() in taken:
            number += 1
            name = f"{NAME} {number}"
        taken.add(name.lower())
        rule = {"trigger": {"type": "member_join", "options": {}},
                "conditions": [{"type": "is_bot", "options": {"value": False}}],
                "steps": [{"type": "add_role", "options": {"role": str(r)}} for r in todo[start:start + STEPS_PER_AUTOMATION]]}
        creates.append({"name": name, "rule": rule})
    enabled = enabled_in(settings, "member_roles")
    outcome = "create" if creates else ("covered" if already else ("nothing" if not stored else "all-skipped"))
    return {"guild_id": guild["id"], "owner_id": guild["owner_id"], "stored": stored, "kept": kept, "skipped": skipped,
            "already_covered": already, "creates": creates, "enabled": enabled, "outcome": outcome}


def apply(storage_path: Path, result: dict[str, Any]) -> list[int]:
    """Create the automations a plan asked for and write the marker."""
    created = []
    for item in result["creates"]:
        saved = store.save(storage_path, result["guild_id"], item["name"], item["rule"], result["owner_id"],
                           enabled=result["enabled"], bypass_limit=True, limit_exempt=True)
        created.append(saved["id"])
    if created and result["enabled"] and not get_guild_settings(storage_path, result["guild_id"]).get("automations_enabled"):
        update_guild_settings(storage_path, result["guild_id"], {"automations_enabled": True})
    detail = {k: result[k] for k in ("stored", "kept", "skipped", "already_covered", "enabled", "outcome")}
    store.mark_migration(storage_path, result["guild_id"], KEY, created, detail)
    return created


def migrate_guild(storage_path: Path, guild_snapshot: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any] | None:
    """Migrate one server, or None when it was done before or has nothing stored."""
    guild_id = guild_snapshot["id"]
    if not guild_snapshot.get("owner_id"):
        return None  # an unavailable server: try again next start
    if store.migration_done(storage_path, guild_id, KEY):
        return None
    settings = get_guild_settings(storage_path, guild_id)
    result = plan(settings, guild_snapshot, store.list_for_guild(storage_path, guild_id))
    if result["outcome"] == "nothing":
        return None  # no marker: nothing to do, and nothing to remember
    result["created_ids"] = [] if dry_run else apply(storage_path, result)
    return result


def migrate_bot(bot: Any) -> list[dict[str, Any]]:
    """Every server the bot is in (run at startup)."""
    results = []
    for guild in list(bot.guilds):
        try:
            result = migrate_guild(bot.storage_path, snapshot(guild, guild.me))
        except Exception:  # noqa: BLE001 - one server must not stop the others
            LOGGER.exception("Moving /autorole roles to automations failed in guild %s", guild.id)
            continue
        if result is not None:
            results.append(result)
            LOGGER.info("Moved /autorole roles to automations in guild %s: %s, created %s, skipped %s",
                        guild.id, result["outcome"], result["created_ids"], result["skipped"])
    return results
