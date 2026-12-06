"""Module customizations as people see them in Discord: never called
automations (owner rule, 2026-12-05), and pointed at the module editor."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

from cogs.automations import Automations
from test_automations_discord import setup_server
from utils.automations import builtins, store
from utils.settings import update_guild_settings

AFTER = builtins.socket_trigger("welcome", "after")


def customization(guild, mod):
    return {"id": 9, "name": builtins.addon_name("welcome", "after"), "guild_id": guild.id, "updated_by": mod.id,
            "builtin": AFTER, "rule": {"v": 2, "trigger": {"type": AFTER, "options": {}}, "nodes": [], "links": []}}


def notes(channel):
    return [embed for _, embed, _ in channel.sent if embed is not None]


def after_text(text):
    return {"v": 2, "trigger": {"type": AFTER, "options": {}},
            "nodes": [{"id": "s1", "type": "send_message", "options": {"channel": "70", "content": text}}],
            "links": [{"from": "trigger", "port": "next", "to": "s1", "toPort": "in"}]}


# ---------- audit 4 UX-74: a paused customization is not a dead end ----------

def test_a_paused_customization_is_not_sent_to_automation_toggle(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    update_guild_settings(storage, guild.id, {"logging_channel_id": channel.id})
    cog = Automations(bot)
    asyncio.run(cog.executor.paused(customization(guild, mod), "The person who last saved it is no longer in the server."))
    (embed,) = notes(channel)
    text = f"{embed.title} {embed.description}"
    assert "/automation" not in text and "automation" not in text.lower()


def test_a_paused_customization_is_not_called_an_automation(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    sent = []

    async def capture(*args, **kwargs):
        sent.append((args, kwargs))

    channel.send = capture
    update_guild_settings(storage, guild.id, {"mod_log_channel_id": channel.id})
    cog = Automations(bot)
    entry = store.save(storage, guild.id, builtins.addon_name("welcome", "after"), after_text("hi"), mod.id)
    asyncio.run(cog.executor.paused(entry, "It ran too often."))
    embed = sent[0][1]["embed"]
    text = f"{embed.title} {embed.description}"
    assert "Automation" not in text and "/automation toggle" not in text


def test_a_paused_module_customization_names_the_module_and_links_its_nodes(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    bot.config = NS(website_url="https://example.test")
    update_guild_settings(storage, guild.id, {"logging_channel_id": 71})
    log = NS(id=71, sent=[])

    async def log_send(*args, **kwargs):
        log.sent.append(kwargs)

    log.send = log_send
    guild.get_channel = lambda cid: {70: channel, 71: log}.get(cid)
    cog = Automations(bot)
    asyncio.run(cog.executor.paused(customization(guild, mod), "It ran more than 30 times in a minute, which looks like a loop."))
    embed = log.sent[0]["embed"]
    assert "automation" not in (embed.title + embed.description).lower()
    assert "Welcome" in embed.title and "Publish the module's nodes again" in embed.description
    assert f"https://example.test/app/{guild.id}/settings/welcome/nodes" in embed.description


def test_a_customizations_missing_permission_note_does_not_call_it_an_automation(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    update_guild_settings(storage, guild.id, {"logging_channel_id": channel.id})
    cog = Automations(bot)
    asyncio.run(cog.executor._tell_missing(customization(guild, mod), guild, "the bot is missing Manage Roles."))
    (embed,) = notes(channel)
    assert "automation" not in f"{embed.title} {embed.description}".lower()
    assert "Welcome" in embed.title and "module's nodes" in embed.description


def test_an_automations_pause_notice_still_points_at_the_command(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    update_guild_settings(storage, guild.id, {"logging_channel_id": channel.id})
    cog = Automations(bot)
    plain = {**customization(guild, mod), "name": "Greeter", "builtin": ""}
    asyncio.run(cog.executor.paused(plain, "It ran too often."))
    (embed,) = notes(channel)
    assert embed.title == "Automation Paused" and "/automation toggle" in embed.description
