"""A Wait inside a module customization follows the module's own switch, not the Automations one (audit 4 F-163)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from cogs.automations import Automations, build_event
from test_automations_discord import setup_server
from test_module_nodes import AFTER
from utils.automations import builtins, store
from utils.settings import update_guild_settings

UTC = timezone.utc


def waiting_spot(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    update_guild_settings(storage, guild.id, {"welcome_enabled": True})
    saved = store.save(storage, guild.id, builtins.addon_name("welcome", "after"), {"trigger": {"type": AFTER}, "steps": [
        {"type": "wait", "options": {"seconds": 3600}},
        {"type": "send_message", "options": {"channel": "70", "content": "later"}}]}, mod.id)
    asyncio.run(cog.engine.process(build_event(AFTER, guild, member=sam, channel=channel)))
    assert store.due_pending(storage, datetime.now(UTC) + timedelta(hours=2))
    return cog, guild, saved


def test_a_spot_wait_resumes_with_the_automations_module_off(storage):
    cog, guild, saved = waiting_spot(storage)
    update_guild_settings(storage, guild.id, {"automations_enabled": False})
    assert asyncio.run(cog.resume_due(datetime.now(UTC) + timedelta(hours=2))) == 1
    assert store.runs(storage, guild.id, saved["id"])[0]["status"] != "skipped"


def test_a_spot_wait_stops_when_its_own_module_is_switched_off(storage):
    cog, guild, saved = waiting_spot(storage)
    update_guild_settings(storage, guild.id, {"welcome_enabled": False})
    assert asyncio.run(cog.resume_due(datetime.now(UTC) + timedelta(hours=2))) == 0
    latest = store.runs(storage, guild.id, saved["id"])[0]
    assert latest["status"] == "skipped" and "switched off" in latest["detail"]["error"]
