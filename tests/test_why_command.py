"""/why and /debug: the replies people see."""

from __future__ import annotations

import asyncio

import discord

from cogs.why import Why, root_blocked, steps_lines
from modfakes import make_bot, make_interaction, said
from utils import health, why
from utils.settings import update_guild_settings
from utils.storage import ensure_storage_layout
from whyfakes import P, World

O = discord.PermissionOverwrite


def _server(storage):
    ensure_storage_layout(storage)
    w = World()
    bot_role = w.role("Neo", P(manage_roles=True, embed_links=True, attach_files=True, manage_messages=True), position=5)
    me = w.member("Neo", bot_role, bot=True, member_id=999)
    mod = w.member("Mod", w.role("Mods", P(manage_roles=True, manage_guild=True), position=4))
    cog = Why(make_bot(storage))
    return w, me, bot_role, mod, cog


def embed_of(interaction):
    for _, kwargs in interaction.response.sent:
        if kwargs.get("embed") is not None:
            return kwargs["embed"]
    return interaction.followups[0]["embed"]


def test_why_member_names_the_override_and_the_fix(storage):
    w, me, _, mod, cog = _server(storage)
    sam = w.member("Sam", w.role("Member", position=2))
    general = w.text("general", {w.everyone: O(send_messages=False)})
    interaction = make_interaction(w.guild, mod, general)
    asyncio.run(Why.member.callback(cog, interaction, sam, None, "send"))
    text = said(interaction)
    assert "Sam can't send messages in #general" in text
    assert "@everyone override in #general denies **Send Messages**" in text
    assert "**Fix:**" in text and "@Member" in text
    assert interaction.response.sent[0][1]["ephemeral"] is True


def test_why_member_with_nothing_blocked_says_so(storage):
    w, me, _, mod, cog = _server(storage)
    sam = w.member("Sam", w.role("Member", position=2))
    general = w.text("general")
    interaction = make_interaction(w.guild, mod, general)
    asyncio.run(Why.member.callback(cog, interaction, sam, None, None))
    assert "Sam can do everything here" in said(interaction)


def test_a_hidden_channel_reports_only_view(storage):
    w, me, _, mod, cog = _server(storage)
    sam = w.member("Sam", w.role("Member", position=2))
    staff = w.text("staff", {w.everyone: O(view_channel=False)})
    trace = why.explain(staff, sam)
    assert root_blocked(trace, why.actions_for(staff)) == ["view"]
    interaction = make_interaction(w.guild, mod, staff)
    asyncio.run(Why.member.callback(cog, interaction, sam, None, None))
    assert "Sam can't see the channel in #staff" in said(interaction)


def test_a_mute_role_is_not_given_a_fix(storage):
    w, me, _, mod, cog = _server(storage)
    muted = w.role("Muted", position=3)
    sam = w.member("Sam", w.role("Member", position=2), muted)
    general = w.text("general", {muted: O(send_messages=False)})
    interaction = make_interaction(w.guild, mod, general)
    asyncio.run(Why.member.callback(cog, interaction, sam, None, "send"))
    assert "looks deliberate" in said(interaction)


def test_steps_list_each_layer(storage):
    w, me, _, mod, cog = _server(storage)
    member_role = w.role("Member", position=2)
    sam = w.member("Sam", member_role)
    general = w.text("general", {w.everyone: O(send_messages=False), member_role: O(send_messages=True)})
    lines = steps_lines(why.explain(general, sam), "send_messages")
    assert lines[0].startswith("1. Server roles: Send Messages from")
    assert any("denied for @everyone" in line for line in lines)
    assert any("allowed for @Member" in line for line in lines)
    assert lines[-1].endswith("Result: Send Messages allowed.")


def test_why_bot_role_above_me(storage):
    w, me, _, mod, cog = _server(storage)
    staff = w.role("Staff", position=9)
    interaction = make_interaction(w.guild, mod)
    asyncio.run(Why.bot_.callback(cog, interaction, None, staff))
    text = said(interaction)
    assert "I can't give @Staff" in text and "drag my role (@Neo) above @Staff" in text


def test_why_bot_channel_speaks_as_me(storage):
    w, me, bot_role, mod, cog = _server(storage)
    logs = w.text("logs", {bot_role: O(send_messages=False)})
    interaction = make_interaction(w.guild, mod)
    asyncio.run(Why.bot_.callback(cog, interaction, logs, None))
    text = said(interaction)
    assert "I can't send messages in #logs" in text and "none of my other roles" in text


def test_why_bot_with_nothing_picked_points_at_debug(storage):
    w, me, _, mod, cog = _server(storage)
    interaction = make_interaction(w.guild, mod)
    asyncio.run(Why.bot_.callback(cog, interaction, None, None))
    assert "/debug" in said(interaction)


def test_debug_lists_problems_and_stores_them(storage):
    w, me, bot_role, mod, cog = _server(storage)
    welcome = w.text("welcome", {bot_role: O(view_channel=False)})
    update_guild_settings(storage, w.guild.id, {"welcome_enabled": True, "welcome_channel_ids": [str(welcome.id)]})
    interaction = make_interaction(w.guild, mod)
    asyncio.run(Why.debug.callback(cog, interaction, None))
    text = said(interaction)
    assert "Welcome can't post in #welcome" in text and "**View Channel**" in text
    assert any(p["module"] == "welcome" for p in health.open_problems(storage, w.guild.id))


def test_debug_one_module_that_is_off(storage):
    w, me, _, mod, cog = _server(storage)
    interaction = make_interaction(w.guild, mod)
    asyncio.run(Why.debug.callback(cog, interaction, "starboard"))
    assert "turned off" in said(interaction)


def test_debug_clean_server(storage):
    w, me, _, mod, cog = _server(storage)
    interaction = make_interaction(w.guild, mod)
    asyncio.run(Why.debug.callback(cog, interaction, None))
    assert embed_of(interaction).title == "Everything checks out"


def test_the_fix_never_suggests_a_mute_role_as_the_example(storage):
    w, me, _, mod, cog = _server(storage)
    muted = w.role("Muted", position=3)
    sam = w.member("Sam", w.role("Member", position=2), muted)
    general = w.text("general", {w.everyone: O(send_messages=False)})
    fix = why.fix_for(why.explain(general, sam), "send_messages")
    assert "@Member" in fix and "@Muted" not in fix
