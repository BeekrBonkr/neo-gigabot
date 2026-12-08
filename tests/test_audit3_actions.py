"""Audit 3: automation actions and events in Discord (reviewer prefix ACT).

xfail tests show bugs that are still open; the others pin fixes and
behavior of the new actions and events.
"""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord
import pytest

from cogs.automations import Automations, build_event
from test_automations_discord import setup_server
from utils.automations import access, model, store
from utils.automations.engine import StepError, Text
from utils.settings import update_guild_settings


def v2(nodes, links=(), trigger="message_sent", options=None):
    """A graph whose blocks run in the order given, plus extra data links."""
    blocks = [n for n in nodes if n["type"] in model.STEPS]
    flow = [{"from": "trigger", "port": "next", "to": blocks[0]["id"], "toPort": "in"}]
    flow += [{"from": a["id"], "port": "next", "to": b["id"], "toPort": "in"} for a, b in zip(blocks, blocks[1:])]
    return {"v": 2, "trigger": {"type": trigger, "options": options or {}}, "nodes": list(nodes), "links": flow + list(links)}


class PrivateChannel:
    """A channel only roles with Administrator see (the test's mod can't)."""

    def __init__(self, channel_id=71, name="staff"):
        self.id, self.name, self.mention, self.category_id, self.sent = channel_id, name, f"<#{channel_id}>", 300, []

    async def send(self, content=None, embed=None, allowed_mentions=None, **_):
        self.sent.append((content, embed, allowed_mentions))
        return NS(id=2)

    def permissions_for(self, member):
        if member.guild_permissions.administrator:
            return discord.Permissions.all()
        return discord.Permissions.none()


def with_private(guild, channel):
    staff = PrivateChannel()
    guild.get_channel = lambda cid: {channel.id: channel, staff.id: staff}.get(cid)
    guild.channels = [channel, staff]
    return staff


def forbidden(code=50013, text="Missing Permissions"):
    return discord.Forbidden(NS(status=403, reason="Forbidden"), {"code": code, "message": text})


# ---------- open bugs ----------

def test_a_join_can_hand_out_a_moderation_role_through_run_automation(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    guild.owner_id = mod.id  # rank is not the question, as in the audit 2 test
    mods = guild.get_role(2)  # Manage Server + Manage Roles
    grant = model.validate_rule({"trigger": {"type": "case_recorded", "options": {}}, "steps": [{"type": "add_role", "options": {"role": "2"}}]})
    assert access.editor_problems(guild, mod, grant) == []  # allowed: only staff record cases
    saved = store.save(storage, guild.id, "Grant", grant, mod.id)
    join = model.validate_rule({"trigger": {"type": "member_join"}, "steps": [{"type": "run_automation", "options": {"automation": str(saved["id"])}}]})
    assert access.editor_problems(guild, mod, join) == []
    store.save(storage, guild.id, "Join", join, mod.id)
    cog = Automations(bot)
    result = asyncio.run(cog.engine.process(build_event("member_join", guild, member=sam)))[0]
    assert mods not in sam.roles  # a join can't reach the staff-only grant
    assert "moderation permissions" in result["detail"]["steps"][0]["result"]


def test_messages_from_a_channel_the_saver_cannot_see_are_not_relayed(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    staff = with_private(guild, channel)
    rule = model.validate_rule({"trigger": {"type": "message_sent", "options": {}},
                                "steps": [{"type": "send_message", "options": {"channel": "70", "content": "{member.name}: {message.content}"}}]})
    assert access.editor_problems(guild, mod, rule) == []
    store.save(storage, guild.id, "Relay", rule, mod.id)
    cog = Automations(bot)
    secret = NS(id=900, content="the ban list for tomorrow", attachments=[])
    asyncio.run(cog.engine.process(build_event("message_sent", guild, member=sam, channel=staff, message=secret)))
    assert channel.sent == []  # mod can't read #staff, but now reads it in #general


def test_a_trigger_cannot_listen_in_a_channel_the_saver_cannot_see(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    staff = with_private(guild, channel)
    rule = model.validate_rule({"trigger": {"type": "message_sent", "options": {"channels": [str(staff.id)]}},
                                "steps": [{"type": "send_message", "options": {"channel": "70", "content": "{message.content}"}}]})
    assert any("View Channel" in p for p in access.editor_problems(guild, mod, rule))


def test_a_wired_channel_that_finds_nothing_acts_on_the_events_channel(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    rule = v2([{"id": "f", "type": "find_channel", "options": {"query": "announcements"}},
               {"id": "s", "type": "send_message", "options": {"content": "hello"}}],
              [{"from": "f", "port": "out", "to": "s", "toPort": "channel"}])
    store.save(storage, guild.id, "Post", rule, mod.id)
    cog = Automations(bot)
    message = NS(id=901, content="hi", attachments=[])
    result = asyncio.run(cog.engine.process(build_event("message_sent", guild, member=sam, channel=channel, message=message)))[0]
    assert channel.sent == [] and result["status"] == "failed", (channel.sent, result)


def test_topic_edits_are_not_held_to_two_per_ten_minutes(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    edits = []

    async def edit(**kwargs):
        edits.append(kwargs)

    channel.topic, channel.edit = "", edit
    channel.permissions_for = lambda member: __import__("discord").Permissions.all()  # the saver may edit this channel
    cog = Automations(bot)
    event = build_event("message_sent", guild, member=sam, channel=channel)
    automation = {"id": 1, "name": "Topic", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}
    for n in range(3):
        asyncio.run(cog.executor.perform({"type": "set_topic", "options": {"topic": f"last message {n}"}}, event, automation, lambda t: t))
    assert len(edits) == 2  # a third edit waits out Discord's 10-minute bucket and holds up the server's automations


def test_closed_dms_are_reported_as_a_missing_permission(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    update_guild_settings(storage, guild.id, {"logging_channel_id": channel.id})

    async def closed(*args, **kwargs):
        raise forbidden(50007, "Cannot send messages to this user")

    sam.send = closed
    cog = Automations(bot)
    event = build_event("member_join", guild, member=sam)
    automation = {"id": 9, "name": "Welcome DM", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}
    with pytest.raises(StepError):
        asyncio.run(cog.executor.perform({"type": "dm_member", "options": {"content": "hi"}}, event, automation, Text(event, random.Random())))
    notes = [embed for _, embed, _ in channel.sent if embed is not None]
    assert notes == [], [n.description for n in notes]


def test_a_voice_move_the_automation_made_is_not_marked_as_its_own(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    lobby, afk = NS(id=80, name="lobby", bitrate=64000), NS(id=81, name="afk", bitrate=64000)
    guild.get_channel = lambda cid: {70: channel, 80: lobby, 81: afk}.get(cid)

    async def move_to(target, reason=None):
        sam.voice = NS(channel=target)

    sam.voice, sam.move_to = NS(channel=lobby), move_to
    store.save(storage, guild.id, "Mover", {"trigger": {"type": "voice_move"}, "steps": [{"type": "move_voice", "options": {"channel": "81"}}]}, mod.id)
    cog = Automations(bot)
    seen = []
    cog.engine.dispatch = lambda event: seen.append((event.type, event.by_bot))
    automation = {"id": 1, "name": "Mover", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}
    asyncio.run(cog.executor.perform({"type": "move_voice", "options": {"channel": "81"}}, build_event("voice_move", guild, member=sam, channel=lobby),
                                     automation, lambda t: t))
    asyncio.run(cog.on_voice_state_update(sam, NS(channel=lobby), NS(channel=afk)))
    assert seen == [("voice_move", True)]


def test_post_in_the_log_channel_ignores_the_savers_access(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    staff = with_private(guild, channel)
    update_guild_settings(storage, guild.id, {"logging_channel_id": staff.id})
    Automations(bot)  # it tells the permission checks where the log channel is
    rule = model.validate_rule({"trigger": {"type": "message_sent", "options": {}}, "steps": [{"type": "send_to_log", "options": {"content": "x"}}]})
    assert access.editor_problems(guild, mod, rule) != []


# ---------- fixes and behavior that hold ----------

def test_wired_member_text_still_cannot_ping_with_ping_roles_on(storage):
    """F-73 holds for v2 wires: wired text is put in as a value, so the step's
    own text (a placeholder) names no @everyone and no roles."""
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    guild.owner_id = mod.id  # ping_roles needs Mention Everyone; the owner has it
    rule = v2([{"id": "m", "type": "message_info", "options": {}},
               {"id": "s", "type": "send_message", "options": {"channel": "70", "content": "", "ping_roles": True}}],
              [{"from": "m", "port": "text", "to": "s", "toPort": "content"}])
    store.save(storage, guild.id, "Echo", rule, mod.id)
    cog = Automations(bot)
    message = NS(id=902, content="@everyone <@&3> free nitro", attachments=[])
    asyncio.run(cog.engine.process(build_event("message_sent", guild, member=sam, channel=channel, message=message)))
    content, _, mentions = channel.sent[0]
    assert "@everyone" in content and mentions.everyone is False and mentions.roles is False and mentions.users == [sam]


def test_a_wired_channel_the_saver_cannot_see_is_refused_at_run_time(storage):
    """F-74 for wires: a channel found while running gets the save-time check."""
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    staff = with_private(guild, channel)
    rule = v2([{"id": "f", "type": "find_channel", "options": {"query": "staff"}},
               {"id": "s", "type": "send_message", "options": {"content": "hello"}}],
              [{"from": "f", "port": "out", "to": "s", "toPort": "channel"}])
    store.save(storage, guild.id, "Post", rule, mod.id)
    cog = Automations(bot)
    message = NS(id=903, content="hi", attachments=[])
    result = asyncio.run(cog.engine.process(build_event("message_sent", guild, member=sam, channel=channel, message=message)))[0]
    assert staff.sent == [] and result["status"] == "failed"
    assert "#staff" in result["detail"]["steps"][0]["result"]


def test_wired_roles_get_the_rank_and_moderation_checks_at_run_time(storage):
    """A role found by name is held to the saver's rank, and a join can't hand
    out a moderation role through a wire either (F-94)."""
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    for query, owner, expected in (("Top", None, "at or above"), ("Mods", mod.id, "moderation permissions")):
        if owner:
            guild.owner_id = owner
        for old in store.list_for_guild(storage, guild.id):
            store.delete(storage, guild.id, old["id"])
        rule = v2([{"id": "f", "type": "find_role", "options": {"query": query}},
                   {"id": "r", "type": "add_role", "options": {"role": ""}}],
                  [{"from": "f", "port": "out", "to": "r", "toPort": "role"}], trigger="member_join")
        store.save(storage, guild.id, "Give", rule, mod.id)
        cog = Automations(bot)
        result = asyncio.run(cog.engine.process(build_event("member_join", guild, member=sam)))[0]
        assert result["status"] == "failed" and expected in result["detail"]["steps"][0]["result"], result
        assert guild.get_role(2) not in sam.roles and high not in sam.roles


def test_member_blocks_never_reach_the_owner_or_someone_above_the_saver(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    automation = {"id": 1, "name": "N", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}
    sam.voice = NS(channel=NS(id=80))

    async def edit(**kwargs):
        sam.edited = kwargs

    sam.edit = edit
    for kind, options in (("set_nickname", {"nickname": "x"}), ("voice_mute", {"mute": True}), ("disconnect_voice", {})):
        guild.owner_id = sam.id
        with pytest.raises(StepError, match="owner"):
            asyncio.run(cog.executor.perform({"type": kind, "options": options}, build_event("member_join", guild, member=sam), automation, lambda t: t))
        guild.owner_id = 77
        sam.roles.append(high)  # above the saver (and the bot)
        with pytest.raises(StepError, match="at or above"):
            asyncio.run(cog.executor.perform({"type": kind, "options": options}, build_event("member_join", guild, member=sam), automation, lambda t: t))
        sam.roles.remove(high)
    assert not hasattr(sam, "edited")


def test_a_refused_block_goes_the_failed_way_and_the_run_goes_on(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    guild.owner_id = mod.id

    class Shut(PrivateChannel):
        async def send(self, **kwargs):
            raise forbidden()

    shut = Shut(72, "news")
    guild.get_channel = lambda cid: {70: channel, 72: shut}.get(cid)
    rule = v2([{"id": "a", "type": "send_message", "options": {"channel": "72", "content": "news"}},
               {"id": "b", "type": "send_message", "options": {"channel": "70", "content": "fallback"}}])
    rule["links"] = [rule["links"][0], {"from": "a", "port": "failed", "to": "b", "toPort": "in"}]
    store.save(storage, guild.id, "F", rule, mod.id)
    cog = Automations(bot)
    message = NS(id=1, content="x", attachments=[])
    result = asyncio.run(cog.engine.process(build_event("message_sent", guild, member=sam, channel=channel, message=message)))[0]
    assert result["status"] == "ok" and [c for c, _, _ in channel.sent] == ["fallback"]
    assert result["detail"]["steps"][0]["handled"] is True


def test_renames_stop_at_two_per_ten_minutes(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    edits = []

    async def edit(**kwargs):
        edits.append(kwargs)
        channel.name = kwargs["name"]

    channel.edit = edit
    cog = Automations(bot)
    event = build_event("member_join", guild, member=sam)
    automation = {"id": 1, "name": "Count", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}
    said = [asyncio.run(cog.executor.perform({"type": "rename_channel", "options": {"channel": "70", "name": f"members-{n}"}}, event, automation,
                                             lambda t: t)) for n in range(3)]
    assert len(edits) == 2 and said[2].startswith("Skipped")


def test_names_in_a_topic_show_as_written(storage):
    """UX-49 also covers the new Set topic block."""
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    edits = []

    async def edit(**kwargs):
        edits.append(kwargs)

    channel.topic, channel.edit = "", edit
    sam.display_name = "cool_guy"
    cog = Automations(bot)
    event = build_event("member_join", guild, member=sam, channel=channel)
    automation = {"id": 1, "name": "T", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}
    asyncio.run(cog.executor.perform({"type": "set_topic", "options": {"channel": "70", "topic": "Newest: {member.name}"}}, event, automation,
                                     Text(event, random.Random())))
    assert edits[0]["topic"] == "Newest: cool_guy"


def test_join_automations_skip_members_antiraid_turns_away(storage):
    """Old F-23, as far as automations go."""
    from cogs import antiraid

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    update_guild_settings(storage, guild.id, {"antiraid_min_account_age_days": 7})
    store.save(storage, guild.id, "Hi", {"trigger": {"type": "member_join"}, "steps": [{"type": "send_message", "options": {"channel": "70", "content": "hi"}}]}, mod.id)
    cog = Automations(bot)
    seen = []
    cog.engine.dispatch = lambda event: seen.append(event.member_id if hasattr(event, "member_id") else event.facts["member_id"])
    sam.created_at = datetime.now(timezone.utc) - timedelta(days=1)
    asyncio.run(cog.on_member_join(sam))
    assert seen == [] and antiraid.turned_away(bot, sam)
    mod.created_at = datetime.now(timezone.utc) - timedelta(days=400)
    asyncio.run(cog.on_member_join(mod))
    assert seen == [mod.id]


def test_events_outside_a_server_start_nothing(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    store.save(storage, guild.id, "Any", {"trigger": {"type": "message_sent"}, "steps": [{"type": "react", "options": {"emoji": "👍"}}]}, mod.id)
    store.save(storage, guild.id, "R", {"trigger": {"type": "reaction_added"}, "steps": [{"type": "react", "options": {"emoji": "👍"}}]}, mod.id)
    cog = Automations(bot)
    seen = []
    cog.engine.dispatch = seen.append
    asyncio.run(cog.on_message(NS(guild=None, author=sam, channel=NS(id=1), content="hi", attachments=[])))
    asyncio.run(cog._reaction(NS(guild_id=None, user_id=sam.id, channel_id=1, message_id=1, emoji="👍", member=None), "reaction_added"))
    assert seen == []


def test_the_bots_own_nickname_and_role_changes_dont_restart_automations(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    store.save(storage, guild.id, "Nick", {"trigger": {"type": "nickname_changed"}, "steps": [{"type": "set_nickname", "options": {"nickname": "x"}}]}, mod.id)
    cog = Automations(bot)
    seen = []
    cog.engine.dispatch = lambda event: seen.append((event.type, event.by_bot))
    automation = {"id": 1, "name": "Nick", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}
    sam.nick = None
    asyncio.run(cog.executor.perform({"type": "set_nickname", "options": {"nickname": "x"}}, build_event("nickname_changed", guild, member=sam), automation,
                                     lambda t: t))
    before, after = NS(**{**vars(sam), "nick": None}), NS(**{**vars(sam), "nick": "x"})
    before.premium_since = after.premium_since = None
    asyncio.run(cog.on_member_update(before, after))
    assert seen == [("nickname_changed", True)]


def test_a_message_from_before_a_wait_is_fetched_again_or_left_empty(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    event = build_event("member_join", guild, member=sam)

    async def fetch(message_id):
        if message_id == 5:
            return NS(id=5, channel=channel)
        raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Message")

    channel.fetch_message = fetch
    found = asyncio.run(cog.executor.restore_message(event, channel.id, 5))
    gone = asyncio.run(cog.executor.restore_message(event, channel.id, 6))
    assert found.id == 5 and gone is None


def test_channels_the_bot_makes_or_deletes_count_as_its_own(storage):
    from utils.automations import hooks

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    store.save(storage, guild.id, "New channel", {"trigger": {"type": "channel_created"}, "steps": [
        {"type": "send_message", "options": {"channel": "70", "content": "hi"}}]}, mod.id)
    cog = Automations(bot)
    seen = []
    cog.engine.dispatch = lambda event: seen.append(event.by_bot)
    hooks.bot_channel(guild.id, name="ticket-sam")
    asyncio.run(cog.on_guild_channel_create(NS(id=91, name="ticket-sam", guild=guild)))
    asyncio.run(cog.on_guild_channel_create(NS(id=92, name="general-2", guild=guild)))
    assert seen == [True, False]


def test_bot_needs_embed_links_for_an_embed_and_history_to_reply_or_react():
    assert "embed_links" in access.bot_needs({"type": "send_message", "options": {"content": "x", "embed_title": "Hi"}})
    assert "embed_links" not in access.bot_needs({"type": "send_message", "options": {"content": "x"}})
    assert "read_message_history" in access.bot_needs({"type": "reply", "options": {}})
    assert "read_message_history" in access.bot_needs({"type": "react", "options": {}})
