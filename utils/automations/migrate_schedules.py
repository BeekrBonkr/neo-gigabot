"""/schedule became the "On a schedule" automation event (owner decision
2026-12-03). At start-up each scheduled action still stored becomes a switched-on
automation that does the same thing, made as the person who scheduled it, and
its row is removed. An action that can't become one (its rule doesn't check
out) is left in place, logged, and tried again at the next start.

When this was written live and Beta had no scheduled actions, so this is a
safety net, not a data move."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from utils import schedules as old
from utils.automations import graph, model, schedule, store
from utils.modules import enabled_in
from utils.settings import get_guild_settings, update_guild_settings

LOGGER = logging.getLogger(__name__)
WEEKDAYS = schedule.WEEKDAYS


def trigger_for(entry: dict[str, Any]) -> dict[str, Any]:
    """The schedule options that repeat like the old row did."""
    first = old.parse_utc(entry["next_run_at"])
    at = f"{first:%H:%M}" if first else "09:00"
    minutes = int(entry.get("interval_minutes") or 0)
    if not minutes:
        return {"every": "once", "at": at, "date": f"{first:%Y-%m-%d}" if first else "", "timezone": "UTC"}
    if minutes == 1440:
        return {"every": "daily", "at": at, "timezone": "UTC"}
    if minutes == 10080 and first:
        return {"every": "weekly", "at": at, "days": [WEEKDAYS[first.weekday()]], "timezone": "UTC"}
    return {"every": "minutes", "minutes": max(schedule.MIN_MINUTES, min(schedule.MAX_MINUTES, minutes)), "timezone": "UTC"}


def rule_for(entry: dict[str, Any]) -> dict[str, Any]:
    """The old action as blocks after the schedule event."""
    action, options, content = entry.get("action") or "message", entry.get("options") or {}, entry.get("content") or ""
    channel = str(entry.get("channel_id") or "")
    note = {"type": "send_message", "options": {"channel": channel, "content": content, "ping_roles": bool(options.get("pings"))}}
    nodes: list[dict[str, Any]] = []
    links: list[dict[str, str]] = []
    if action in ("role_add", "role_remove"):
        nodes += [{"id": "f1", "type": "find_member", "options": {"query": str(options.get("user_id", ""))}},
                  {"id": "s1", "type": "add_role" if action == "role_add" else "remove_role", "options": {"role": str(options.get("role_id", ""))}}]
        links.append({"from": "f1", "port": "out", "to": "s1", "toPort": "@member"})
    elif action == "message":
        nodes.append({"id": "s1", **note})
    else:
        step = {"lock": {}, "unlock": {}, "slowmode": {"seconds": int(options.get("seconds", 0))},
                "purge": {"count": max(1, min(100, int(options.get("count", 1))))}}[action]
        nodes.append({"id": "s1", "type": action, "options": {"channel": channel, **step}})
        if content:  # the old note came before a lock and after the rest
            nodes.append({"id": "s2", **note})
            if action == "lock":
                nodes[0]["id"], nodes[1]["id"] = "s2", "s1"
    order = sorted((n for n in nodes if n["id"].startswith("s")), key=lambda n: n["id"])
    links.append({"from": graph.EVENT_ID, "port": "next", "to": order[0]["id"], "toPort": "in"})
    for before, after in zip(order, order[1:]):
        links.append({"from": before["id"], "port": "next", "to": after["id"], "toPort": "in"})
    return {"v": graph.VERSION, "trigger": {"type": "schedule", "options": trigger_for(entry)}, "nodes": nodes, "links": links}


def _name(storage_path: Path, guild_id: int, entry: dict[str, Any]) -> str:
    taken = {a["name"].lower() for a in store.list_for_guild(storage_path, guild_id)}
    base = f"Scheduled #{entry['id']}: {old.ACTIONS.get(entry.get('action') or 'message', {}).get('label', 'action')}"[: model.LIMITS["name_length"]]
    name, n = base, 2
    while name.lower() in taken:
        name = f"{base[: model.LIMITS['name_length'] - 4]} ({n})"
        n += 1
    return name


def migrate(storage_path: Path) -> list[int]:
    """Every stored scheduled action as an automation; the ids made."""
    old.ensure_table(storage_path)
    with store.connect(storage_path) as connection:
        guilds = [int(r[0]) for r in connection.execute("SELECT DISTINCT guild_id FROM scheduled_messages")]
    made = []
    for guild_id in guilds:
        # Schedules that ran before keep running: the Automations module is
        # switched on for them. A server that had Scheduled actions switched off
        # gets them as switched-off automations instead (audit 3 UX-57).
        running = enabled_in(get_guild_settings(storage_path, guild_id), "schedules")
        made_here = 0
        for entry in old.list_for_guild(storage_path, guild_id):
            key = f"schedule:{entry['id']}"
            if store.migration_done(storage_path, guild_id, key):
                old.remove(storage_path, guild_id, entry["id"])
                continue
            try:
                saved = store.save(storage_path, guild_id, _name(storage_path, guild_id, entry), rule_for(entry), int(entry["created_by"]),
                                   enabled=running, bypass_limit=True)
            except (model.RuleError, store.AutomationError) as exc:
                # ERROR, so the owner's error alerts hear of it: the row stays, never
                # runs, and is tried again at each start until it is fixed (audit 3 F-143)
                LOGGER.error("Scheduled action %s in guild %s could not become an automation and won't run: %s", entry["id"], guild_id, exc)
                continue
            minutes = int(entry.get("interval_minutes") or 0)
            if 0 < minutes < schedule.MIN_MINUTES:
                LOGGER.info("Scheduled action %s in guild %s repeated every %d minutes; its automation repeats every %d, the least there is",
                            entry["id"], guild_id, minutes, schedule.MIN_MINUTES)
            first = old.parse_utc(entry["next_run_at"])
            if first is not None:  # keep its next run time
                store.set_schedule(storage_path, saved["id"], first)
            store.mark_migration(storage_path, guild_id, key, [saved["id"]], {"entry": entry})
            old.remove(storage_path, guild_id, entry["id"])
            made.append(saved["id"])
            made_here += 1
        if made_here and running and not get_guild_settings(storage_path, guild_id).get("automations_enabled"):
            update_guild_settings(storage_path, guild_id, {"automations_enabled": True})
    return made
