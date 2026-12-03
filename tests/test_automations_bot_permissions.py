"""Warnings when the bot lacks a permission an automation needs: in the
editor (per block, per channel), and named when Discord refuses at run time."""

from __future__ import annotations

import asyncio
import random
from types import SimpleNamespace as NS

import discord
import pytest

from cogs.automations import Automations, build_event
from test_automations_discord import setup_server
from utils.automations import access, graph
from utils.automations.engine import StepError, Text
from utils.settings import update_guild_settings


def v2(nodes):
    links = [{"from": "trigger", "port": "next", "to": nodes[0]["id"], "toPort": "in"}]
    links += [{"from": a["id"], "port": "next", "to": b["id"], "toPort": "in"} for a, b in zip(nodes, nodes[1:])]
    return {"v": 2, "trigger": {"type": "member_join", "options": {}}, "nodes": nodes, "links": links}


def limited(guild, **allowed):
    guild.me = NS(id=999, guild_permissions=discord.Permissions(**allowed), top_role=NS(position=8))
    return guild.me


def test_each_block_says_what_the_bot_lacks(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    limited(guild, send_messages=True, view_channel=True)
    rule = v2([{"id": "r", "type": "add_role", "options": {"role": "1"}},
               {"id": "s", "type": "send_message", "options": {"channel": "70", "content": "hi"}},
               {"id": "k", "type": "kick_member", "options": {}}])
    found = access.bot_problems(guild, rule)
    assert [(p["node"], p["level"]) for p in found] == [("r", "warning"), ("k", "warning")]
    assert "Manage Roles" in found[0]["message"] and "Kick Members" in found[1]["message"]
    assert access.bot_warnings(guild, rule) == [p["message"] for p in found]


def test_a_channel_setting_that_shuts_the_bot_out_is_named(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    limited(guild, send_messages=True, view_channel=True)
    channel.permissions_for = lambda member: discord.Permissions(view_channel=True)  # Send Messages taken away here
    found = access.bot_problems(guild, v2([{"id": "s", "type": "send_message", "options": {"channel": "70", "content": "hi"}}]))
    assert found == [{"level": "warning", "node": "s", "field": "channel",
                      "message": "The bot is missing Send Messages in #general (a channel setting), so this block will fail there."}]


def test_an_administrator_bot_has_no_warnings(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)  # the test bot is an administrator
    assert access.bot_problems(guild, v2([{"id": "r", "type": "add_role", "options": {"role": "1"}}])) == []


def test_a_refusal_names_the_permission_and_tells_the_log_channel_once(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    limited(guild, view_channel=True)
    update_guild_settings(storage, guild.id, {"logging_channel_id": channel.id})
    cog = Automations(bot)

    async def refuse(**kwargs):
        raise discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing Permissions")

    target = NS(id=71, name="news", permissions_for=lambda member: discord.Permissions(view_channel=True), send=refuse)
    guild.get_channel = lambda cid: {70: channel, 71: target}.get(cid)
    event = build_event("member_join", guild, member=sam)
    automation = {"id": 7, "name": "Greeter", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}
    step = {"type": "send_message", "options": {"channel": "71", "content": "hi"}}
    for _ in range(2):
        with pytest.raises(StepError, match=r"missing Send Messages in #news"):
            asyncio.run(cog.executor.perform(step, event, automation, Text(event, random.Random())))
    notes = [embed for _, embed, _ in channel.sent if embed is not None and "Permission" in (embed.title or "")]
    assert len(notes) == 1 and "Greeter" in notes[0].description


def test_the_editor_problems_include_the_bot(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    limited(guild, view_channel=True, send_messages=True)
    rule = v2([{"id": "r", "type": "add_role", "options": {"role": "1"}}])
    problems = graph.check(rule)[1] + access.bot_problems(guild, rule)
    assert any(p["node"] == "r" and p["level"] == "warning" for p in problems)
