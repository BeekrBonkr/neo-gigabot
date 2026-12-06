"""Module customizations as people see them in Discord: never called
automations (owner rule, 2026-12-05), and pointed at the module editor."""

from __future__ import annotations

import asyncio
import random
from types import SimpleNamespace as NS

import pytest

from cogs.automations import Automations
from test_automations_discord import setup_server
from cogs.automations import build_event
from test_automations_bridge import SAM
from test_module_editor import run as run_editor
from utils.automations import access, builtins, graph, store
from utils.automations.engine import Budget, Engine, Text
from utils.settings import update_guild_settings
from utils.warnings import list_warnings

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


# ---------- audit 4 UX-77: customizations are never called automations ----------

def test_a_customizations_warning_reason_does_not_say_automation(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    event = build_event(AFTER, guild, member=sam)
    step = {"type": "warn_member", "options": {"reason": "Be nice", "notify": False}}
    asyncio.run(cog.executor.perform(step, event, customization(guild, mod), Text(event, random.Random())))
    (warning,) = list_warnings(storage, guild.id, sam.id)
    assert "automation" not in warning["reason"].lower()
    assert warning["reason"] == "Be nice (Welcome module)"


def test_the_module_editor_refusal_does_not_talk_about_automations(storage):
    async def scenario(w, save, get):
        status, reply = await get(user=SAM)
        assert status == 403
        assert "automation" not in str(reply).lower() and "module's nodes" in str(reply)
    run_editor(storage, scenario)


def test_a_customizations_pause_reasons_talk_about_publishing_the_modules_nodes(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    gone = {**customization(guild, mod), "updated_by": 123456}
    assert "automation" not in access.runtime_problem(storage, guild, gone).lower()
    assert "publish the module's nodes again" in access.runtime_problem(storage, guild, gone).lower()
    plain = {**gone, "builtin": "", "rule": {"v": 2, "trigger": {"type": "member_join", "options": {}}, "nodes": [], "links": []}}
    assert "build automations" in access.runtime_problem(storage, guild, plain)


def test_the_watchdog_tells_a_customization_to_make_the_modules_nodes_smaller(storage):
    class Over:
        automation, event, dry, results = customization(NS(id=1), NS(id=7)), None, True, []
        evaluated, counted_evaluations = 10_000, 0

        def busy(self):
            return 0

    engine = Engine(storage, NS())
    with pytest.raises(Budget, match="Make the module's nodes smaller") as tripped:
        engine.counted(Over())
    assert "automation" not in str(tripped.value).lower()


def test_save_problems_for_a_customization_do_not_say_automation():
    looped = {"v": 2, "trigger": {"type": AFTER, "options": {}}, "nodes": [
        {"id": "a", "type": "math", "options": {}}, {"id": "b", "type": "math", "options": {}}],
        "links": [{"from": "a", "port": "out", "to": "b", "toPort": "a"}, {"from": "b", "port": "out", "to": "a", "toPort": "a"}]}
    messages = [p["message"] for p in graph.check(looped)[1]]
    assert any("circle" in m for m in messages) and not any("automation" in m.lower() for m in messages)
    assert "module spot" in store._clash("Welcome module: after the greeting", looped)  # the name clashes with a real automation
    assert "automation" not in store._changed(looped).lower() and "automation" not in store._gone(looped).lower()


def test_the_starboard_gate_help_matches_when_it_is_asked():
    """Audit 4 UX-85: a no is asked again on every later star, so the help doesn't say "asked once"."""
    import inspect

    from cogs import starboard

    code = inspect.getsource(starboard)
    help_text = builtins.BUILTINS["starboard"]["sockets"]["gate"]["help"]
    asked_again = "asked again on the next star" in code
    assert not (asked_again and "Asked once" in help_text)
    assert "asked again" in help_text
