"""New actions and events from the node editor v2 plan."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from cogs.automations import Automations, build_event
from test_automations_discord import setup_server
from utils.automations import model, store
from utils.automations.engine import StepError
from utils.settings import update_guild_settings


class Message:
    def __init__(self, author_id, mid=50):
        self.id, self.author, self.calls = mid, NS(id=author_id), []

    async def edit(self, content=None, allowed_mentions=None):
        self.calls.append(("edit", content))

    async def unpin(self, reason=None):
        self.calls.append(("unpin",))

    async def clear_reactions(self):
        self.calls.append(("clear",))

    async def clear_reaction(self, emoji):
        self.calls.append(("clear", emoji))


def run_step(storage, step, *, message=None, member_attrs=None, rule_trigger="message_sent"):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    bot.user = NS(id=999)
    cog = Automations(bot)
    for key, value in (member_attrs or {}).items():
        setattr(sam, key, value)
    event = build_event(rule_trigger, guild, member=sam, channel=channel)
    event.objects["message"] = message
    automation = {"id": 1, "name": "Test", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}
    result = asyncio.run(cog.executor.perform({"type": step["type"], "options": step.get("options", {})}, event, automation, lambda t: t))
    return result, cog, guild, channel, sam


def test_edit_only_the_bots_own_messages(storage):
    own = Message(999)
    result, *_ = run_step(storage, {"type": "edit_message", "options": {"content": "fixed"}}, message=own)
    assert result == "Edited the message" and own.calls == [("edit", "fixed")]
    with pytest.raises(StepError, match="Only a message the bot sent"):
        run_step(storage, {"type": "edit_message", "options": {"content": "x"}}, message=Message(20))


def test_unpin_and_remove_reactions(storage):
    message = Message(20)
    run_step(storage, {"type": "unpin_message"}, message=message)
    run_step(storage, {"type": "remove_reactions", "options": {"emoji": "👀"}}, message=message)
    run_step(storage, {"type": "remove_reactions", "options": {}}, message=message)
    assert message.calls == [("unpin",), ("clear", "👀"), ("clear",)]


def test_lift_a_timeout(storage):
    calls = []

    async def timeout(until, reason=None):
        calls.append(until)

    result, *_ = run_step(storage, {"type": "remove_timeout"}, member_attrs={"timeout": timeout, "timed_out_until": datetime.now(timezone.utc) + timedelta(hours=1)})
    assert result.startswith("Lifted") and calls == [None]
    result, *_ = run_step(storage, {"type": "remove_timeout"}, member_attrs={"timeout": timeout, "timed_out_until": None})
    assert result.endswith("isn't timed out")


def test_voice_moves_and_disconnects(storage):
    moves = []

    async def move_to(channel, reason=None):
        moves.append(channel)

    in_voice = {"move_to": move_to, "voice": NS(channel=NS(id=71))}
    result, *_ = run_step(storage, {"type": "disconnect_voice"}, member_attrs=in_voice)
    assert result.startswith("Disconnected") and moves == [None]
    result, *_ = run_step(storage, {"type": "disconnect_voice"}, member_attrs={"move_to": move_to, "voice": None})
    assert result.endswith("isn't in a voice channel")
    with pytest.raises(StepError, match="isn't a voice channel"):
        run_step(storage, {"type": "move_voice", "options": {}}, member_attrs=in_voice)  # the text channel it happened in


def test_server_mute_and_deafen(storage):
    edits = []

    async def edit(**kwargs):
        edits.append(kwargs)

    result, *_ = run_step(storage, {"type": "voice_mute", "options": {"mute": True, "deafen": False}},
                          member_attrs={"edit": edit, "voice": NS(channel=NS(id=71))})
    assert edits == [{"mute": True, "deafen": False, "reason": "Automation: Test"}] and result.endswith("muted, undeafened")


def test_post_in_the_log_channel(storage):
    with pytest.raises(StepError, match="no logging channel"):
        run_step(storage, {"type": "send_to_log", "options": {"content": "hi"}})
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    update_guild_settings(storage, guild.id, {"logging_channel_id": channel.id})
    result, cog, guild, channel, sam = run_step(storage, {"type": "send_to_log", "options": {"content": "{x} logged"}})
    assert result == "Posted in #general" and channel.sent[-1][0] == "{x} logged"


def test_set_the_topic(storage):
    edits = []
    bot, guild, channel, mod, sam, low, high = setup_server(storage)

    async def edit(**kwargs):
        edits.append(kwargs)

    channel.topic, channel.edit = "old", edit
    channel.permissions_for = lambda member: __import__("discord").Permissions.all()  # the saver may edit this channel
    cog = Automations(bot)
    event = build_event("message_sent", guild, member=sam, channel=channel)
    automation = {"id": 1, "name": "T", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}
    asyncio.run(cog.executor.perform({"type": "set_topic", "options": {"topic": ""}}, event, automation, lambda t: t))
    assert edits[0]["topic"] is None


def test_new_events_reach_their_automations(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    seen = []
    cog.engine.dispatch = lambda event: seen.append((event.type, event.by_bot))
    for kind in ("timeout_started", "timeout_ended", "member_banned", "channel_created", "channel_deleted"):
        store.save(storage, guild.id, kind, {"trigger": {"type": kind}, "steps": [{"type": "send_message", "options": {"channel": "70", "content": "x"}}]}, mod.id)
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    before, after = NS(**vars(sam)), NS(**vars(sam))
    before.timed_out_until, after.timed_out_until = None, later
    after.guild = before.guild = guild
    before.nick = after.nick = None
    asyncio.run(cog.on_member_update(before, after))
    asyncio.run(cog.on_member_update(after, before))
    asyncio.run(cog.on_member_ban(guild, sam))
    channel.guild = guild
    asyncio.run(cog.on_guild_channel_create(channel))
    asyncio.run(cog.on_guild_channel_delete(channel))
    assert seen == [("timeout_started", False), ("timeout_ended", False), ("member_banned", False),
                    ("channel_created", False), ("channel_deleted", False)]


def test_the_new_nodes_check_out():
    for kind in ("member_banned", "timeout_started", "thread_created", "channel_created"):
        assert kind in model.TRIGGERS
    rule = {"trigger": {"type": "member_join"}, "steps": [{"type": "move_voice", "options": {}}]}
    with pytest.raises(model.RuleError, match="Voice channel"):
        model.validate_rule(rule)
    edit = {"trigger": {"type": "member_join"}, "steps": [{"type": "edit_message", "options": {"content": "x"}}]}
    with pytest.raises(model.RuleError):  # a join has no message; one has to be wired in
        model.validate_rule(edit)
