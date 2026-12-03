"""Audit 2 (2026-12-03), area AUT: automations. Tests either cover something
untested before or demonstrate a finding (xfail strict, passes once fixed)."""

from __future__ import annotations

import asyncio
import random
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord
import pytest

from cogs.automations import Automations, build_event
from modfakes import Member, Role
from test_automations_discord import setup_server
from test_automations_engine import NOW, Clock, FakeExecutor, event, make_engine, rule
from utils.automations import access, graph, hooks, model, store
from utils.automations.engine import Event, Text


def send(text, **options):
    return {"type": "send_message", "options": {"content": text, **options}}


def fails_condition_rule():
    return rule(conditions=[{"type": "message_text", "options": {"match": "contains", "text": "never-typed"}}])


# ---------- rate limits: counted before conditions ----------

def test_members_can_pause_an_automation_with_messages_that_fail_its_conditions(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Keyword reply", fails_condition_rule(), 5)
    for n in range(model.LIMITS["runs_per_minute"] + 1):
        asyncio.run(engine.process(event(content="ordinary chat", member_id=n)))
    assert executor.done == []  # it never had anything to do
    assert store.get(storage, 1, saved["id"])["paused_reason"] == ""


def test_spamming_a_blocked_command_switches_the_block_off(storage):
    engine = make_engine(storage, FakeExecutor())
    store.save(storage, 1, "No memes", {"trigger": {"type": "command_before", "options": {}},
                                        "steps": [{"type": "block_command", "options": {"message": "Not here."}}]}, 5)

    def use():
        e = Event(guild_id=1, type="command_before", facts={"member_id": 5, "member_role_ids": [], "channel_id": 70, "command_name": "meme"},
                  values={}, summary="sam used /meme")
        return asyncio.run(engine.decide(e))

    results = [use() for _ in range(model.LIMITS["runs_per_minute"] + 2)]
    assert all(r is not None for r in results), f"unblocked after {next(i for i, r in enumerate(results) if r is None)} uses"


def test_non_matching_messages_use_up_the_servers_hourly_runs(storage):
    clock = Clock()
    executor = FakeExecutor()
    engine = make_engine(storage, executor, clock=clock)
    store.save(storage, 1, "Keyword reply", fails_condition_rule(), 5)
    store.save(storage, 1, "Join role", rule("member_join", steps=[send("welcome", channel="70")]), 5)
    for n in range(model.LIMITS["runs_per_hour_guild"]):
        clock.t += 2.5  # about 24 a minute: never trips the per-automation pause
        asyncio.run(engine.process(event(content="chat", member_id=n)))
    result = asyncio.run(engine.process(event("member_join", member_id=9999)))[0]
    assert result["status"] == "ok", result


# ---------- mentions and text ----------

def test_ping_roles_lets_message_content_ping_everyone(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    message = NS(id=555, content="@everyone free nitro <@&3>", attachments=[])
    e = build_event("message_sent", guild, member=sam, channel=channel, message=message)
    step = send("New post by {member.name}: {message.content}", channel="70", ping_roles=True)
    asyncio.run(cog.executor.perform(step, e, {"id": 1, "name": "Repost"}, Text(e, random.Random())))
    content, _, mentions = channel.sent[0]
    assert not (mentions.everyone and "@everyone" in content), content


def test_a_nickname_from_member_name_gets_markdown_backslashes(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    sam.display_name = sam.name = "cool_guy"
    e = build_event("member_join", guild, member=sam)
    step = {"type": "set_nickname", "options": {"nickname": "{member.name}"}}
    asyncio.run(cog.executor.perform(step, e, {"id": 1, "name": "Nick"}, Text(e, random.Random())))
    assert sam.nick == "cool_guy", sam.nick


def test_ping_roles_allows_only_what_the_step_itself_names(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    message = NS(id=555, content="@here <@&2> <@123456789012345678>", attachments=[])
    e = build_event("message_sent", guild, member=sam, channel=channel, message=message)
    assert "@\u200bhere" in e.values["message.content"] and "<@\u200b123456789012345678>" in e.values["message.content"]
    assert e.facts["content"] == message.content  # matching still sees what was written
    step = send("@everyone <@&1> news: {message.content}", channel="70", ping_roles=True)
    asyncio.run(cog.executor.perform(step, e, {"id": 1, "name": "News"}, Text(e, random.Random())))
    _, _, mentions = channel.sent[0]
    assert mentions.everyone is True and [r.id for r in mentions.roles] == [1] and mentions.users == [sam]
    plain = send("news: {message.content}", channel="70", ping_roles=True)
    asyncio.run(cog.executor.perform(plain, e, {"id": 1, "name": "News"}, Text(e, random.Random())))
    _, _, mentions = channel.sent[1]
    assert mentions.everyone is False and mentions.roles is False


def test_a_signal_value_carries_no_mentions(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    store.save(storage, 1, "Sender", rule(steps=[{"type": "fire_signal", "options": {"signal": "relay", "value": "{message.content}"}}]), 5)
    store.save(storage, 1, "Receiver", rule("signal_received", options={"signal": "relay"}, steps=[send("got {signal.value}")]), 5)
    asyncio.run(engine.process(event(content="@everyone hi")))
    assert executor.done == [("send_message", "got @\u200beveryone hi")]


def test_thread_and_channel_names_show_names_as_written_but_messages_stay_escaped(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    sam.display_name = sam.name = "*star*_guy"
    made = []

    async def create_thread(name, reason=None):
        made.append(name)

    message = NS(id=555, content="hi", attachments=[], create_thread=create_thread)
    e = build_event("message_sent", guild, member=sam, channel=channel, message=message)
    asyncio.run(cog.executor.perform({"type": "create_thread", "options": {"name": "{member.name}'s thread"}}, e, {"id": 1, "name": "T"}, Text(e, random.Random())))
    assert made == ["*star*_guy's thread"]
    asyncio.run(cog.executor.perform(send("{member.name} said hi", channel="70"), e, {"id": 1, "name": "T"}, Text(e, random.Random())))
    assert channel.sent[0][0] == "\\*star\\*\\_guy said hi"  # in a message, Markdown in a name is still shown as typed by escaping it


def test_dm_and_ping_roles_off_never_let_member_text_ping(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    message = NS(id=555, content="@everyone <@&3>", attachments=[])
    e = build_event("message_sent", guild, member=sam, channel=channel, message=message)
    asyncio.run(cog.executor.perform(send("{message.content}", channel="70"), e, {"id": 1, "name": "Echo"}, Text(e, random.Random())))
    _, _, mentions = channel.sent[0]
    assert mentions.everyone is False and mentions.roles is False and mentions.users == [sam]


# ---------- who may have the bot do what ----------

def test_editor_problems_ignore_channels_the_editor_cannot_see(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    channel.permissions_for = lambda who: discord.Permissions.none() if who is mod else discord.Permissions.all()
    hidden = model.validate_rule({"trigger": {"type": "member_join"}, "steps": [send("posted by the bot", channel="70")]})
    assert access.editor_problems(guild, mod, hidden) != []


def test_channel_steps_need_the_editors_own_permissions_in_that_channel(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    seen = discord.Permissions(view_channel=True, send_messages=True)
    channel.permissions_for = lambda who: seen if who is mod else discord.Permissions.all()
    post = model.validate_rule({"trigger": {"type": "member_join"}, "steps": [send("hi", channel="70")]})
    assert access.editor_problems(guild, mod, post) == []
    for step in ({"type": "lock", "options": {"channel": "70"}}, {"type": "purge", "options": {"channel": "70", "count": 5}},
                 {"type": "rename_channel", "options": {"channel": "70", "name": "x"}}):
        cleaned = model.validate_rule({"trigger": {"type": "member_join"}, "steps": [{"type": "if", "options": {}, "conditions": [
            {"type": "chance", "options": {"percent": 50}}], "then": [step]}]})
        problems = access.editor_problems(guild, mod, cleaned)
        assert any("in #general" in p for p in problems), (step, problems)
    # The server owner and administrators aren't held back by channel overrides.
    guild.owner_id = mod.id
    assert access.editor_problems(guild, mod, model.validate_rule({"trigger": {"type": "member_join"}, "steps": [
        {"type": "lock", "options": {"channel": "70"}}]})) == []


def test_posting_a_button_needs_the_editor_to_post_there(storage):
    from cogs.automations import post_button
    from utils.automations.engine import StepError

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    channel.permissions_for = lambda who: discord.Permissions.none() if who is mod else discord.Permissions.all()
    saved = store.save(storage, guild.id, "Press", {"trigger": {"type": "button_pressed", "options": {"label": "Go"}}, "steps": [send("hi")]}, mod.id)
    with pytest.raises(StepError, match="View Channel, Send Messages in #general"):
        asyncio.run(post_button(saved, guild, channel, mod))
    assert channel.sent == []


def test_managed_and_default_roles_are_refused_on_save_and_at_run_time(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    managed = Role(6, "Booster", 2, managed=True)
    guild.get_role = lambda rid: {6: managed, 4242: guild.default_role, 1: low}.get(rid)
    cog = Automations(bot)
    for role_id in ("6", "4242"):
        cleaned = model.validate_rule({"trigger": {"type": "member_join"}, "steps": [{"type": "add_role", "options": {"role": role_id}}]})
        assert "can't be given or taken" in access.editor_problems(guild, mod, cleaned)[0]
        e = build_event("member_join", guild, member=sam)
        with pytest.raises(Exception, match="out of the bot's reach"):
            asyncio.run(cog.executor.perform(graph.flow_order(cleaned)[0], e, {"id": 1, "name": "x"}, Text(e, random.Random())))


def test_running_or_switching_on_needs_the_invokers_own_permissions(storage):
    from modfakes import make_interaction, said
    from test_automations_discord import welcome_rule

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    sam.roles.append(Role(5, "Helpers", 2, discord.Permissions(manage_guild=True)))  # may build, but can't give roles
    cog = Automations(bot)
    saved = store.save(storage, guild.id, "Welcome", welcome_rule(), mod.id)
    interaction = make_interaction(guild, sam, channel)
    asyncio.run(cog.test.callback(cog, interaction, "Welcome", True))
    assert "Manage Roles" in said(interaction) and low not in sam.roles and channel.sent == []
    store.set_enabled(storage, guild.id, saved["id"], False)
    interaction = make_interaction(guild, sam, channel)
    asyncio.run(cog.toggle.callback(cog, interaction, "Welcome"))
    assert "Manage Roles" in said(interaction) and not store.get(storage, guild.id, saved["id"])["active"]
    interaction = make_interaction(guild, mod, channel)  # the one who can still switches it on
    asyncio.run(cog.toggle.callback(cog, interaction, "Welcome"))
    assert store.get(storage, guild.id, saved["id"])["active"]


def test_moderation_roles_only_go_out_from_triggers_only_staff_set_off(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    guild.owner_id = mod.id  # rank is not the question here
    give_mods = {"type": "add_role", "options": {"role": "2"}}  # Mods: Manage Server and Manage Roles
    for trigger in ("member_join", "message_sent", "button_pressed", "signal_received", "role_added", "role_removed"):
        options = {"signal_received": {"signal": "go"}, "button_pressed": {"label": "Go"}}.get(trigger, {})
        cleaned = model.validate_rule({"trigger": {"type": trigger, "options": options}, "steps": [give_mods]})
        assert access.editor_problems(guild, mod, cleaned) == ["Mods carries moderation permissions, so it can't be given out automatically."], trigger
    staff = model.validate_rule({"trigger": {"type": "case_recorded", "options": {}}, "steps": [give_mods]})
    assert access.editor_problems(guild, mod, staff) == []
    take = model.validate_rule({"trigger": {"type": "member_join"}, "steps": [{"type": "remove_role", "options": {"role": "2"}}]})
    assert access.editor_problems(guild, mod, take) == []


def test_run_automation_cannot_reach_another_servers_automation(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    other = store.save(storage, 2, "Elsewhere", rule(steps=[send("other server")]), 5)
    store.save(storage, 1, "Start", rule(steps=[{"type": "run_automation", "options": {"automation": str(other["id"])}}]), 5)
    result = asyncio.run(engine.process(event()))[0]
    assert result["status"] == "failed" and executor.done == []
    assert "doesn't exist" in result["detail"]["steps"][0]["result"]


# ---------- waits, loops and isolation ----------

def test_a_wait_runs_the_old_steps_after_the_automation_is_edited(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    saved = store.save(storage, guild.id, "Later", {"trigger": {"type": "member_join"}, "steps": [
        {"type": "wait", "options": {"seconds": 60}}, send("old step", channel="70")]}, mod.id)
    assert asyncio.run(cog.engine.process(build_event("member_join", guild, member=sam)))[0]["status"] == "waiting"
    store.save(storage, guild.id, "Later", {"trigger": {"type": "member_join"}, "steps": [send("new step", channel="70")]}, mod.id, saved["id"])
    asyncio.run(cog.resume_due(datetime.now(timezone.utc) + timedelta(minutes=5)))
    assert all(content != "old step" for content, _, _ in channel.sent), channel.sent


def test_renaming_keeps_waits_and_waiting_steps_are_checked_again(storage):
    class Picky(FakeExecutor):
        def editor_problem(self, automation, event):
            kinds = {step["type"] for step in model.blocks(automation["rule"])}
            return "You need Kick Members for the blocks of this automation." if "kick_member" in kinds else None

    executor = Picky()
    engine = make_engine(storage, executor)
    later = {"trigger": {"type": "message_sent"}, "steps": [{"type": "wait", "options": {"seconds": 60}}, send("later")]}
    saved = store.save(storage, 1, "Later", later, 5)
    assert asyncio.run(engine.process(event()))[0]["status"] == "waiting"
    store.save(storage, 1, "Later, renamed", later, 5, saved["id"])  # same steps: the wait stays
    assert store.pending_count(storage, 1) == {saved["id"]: 1}
    # A wait whose steps the rule no longer has (queued before this fix) is checked on its own.
    due = store.take_due(storage, NOW + timedelta(days=1))[0]
    result = asyncio.run(engine.resume(store.get(storage, 1, saved["id"]), event(), [{"type": "kick_member", "options": {}}]))
    assert result["status"] == "skipped" and "Kick Members" in result["detail"]["error"] and executor.done == []
    nodes = {n["id"]: n for n in saved["rule"]["nodes"]}
    assert due["steps"]["v"] == 2 and nodes[due["steps"]["at"]]["options"]["content"] == "later"


def test_one_automation_raising_stops_the_others_for_that_event(storage, monkeypatch):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    store.save(storage, 1, "First", rule(steps=[send("first")]), 5)
    store.save(storage, 1, "Second", rule(steps=[send("second")]), 5)
    real = store.log_run
    calls = []

    def flaky(path, automation, *args, **kwargs):
        calls.append(automation["name"])
        if automation["name"] == "First":
            raise sqlite3.OperationalError("database is locked")
        return real(path, automation, *args, **kwargs)

    monkeypatch.setattr(store, "log_run", flaky)
    try:
        asyncio.run(engine.process(event()))
    except sqlite3.OperationalError:
        pass
    assert "Second" in calls


def test_a_message_the_bot_deleted_is_not_marked_as_its_own(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    store.save(storage, guild.id, "Deleted log", {"trigger": {"type": "message_deleted"}, "steps": [send("deleted: {message.content}", channel="70")]}, mod.id)

    async def delete():
        return None

    message = NS(id=556, content="bad word", attachments=[], author=sam, guild=guild, channel=channel, delete=delete)
    e = build_event("message_sent", guild, member=sam, channel=channel, message=message)
    asyncio.run(cog.executor.perform({"type": "delete_message", "options": {}}, e, {"id": 1, "name": "Filter"}, Text(e, random.Random())))
    seen = []
    cog.engine.dispatch = seen.append
    asyncio.run(cog.on_message_delete(message))
    assert seen and seen[0].by_bot is True


def test_a_member_the_automation_kicked_leaves_as_the_bots_own_doing(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    mod.roles.append(Role(7, "Kickers", 4, discord.Permissions(kick_members=True)))
    cog = Automations(bot)
    store.save(storage, guild.id, "Leave log", {"trigger": {"type": "member_leave"}, "steps": [send("left: {member.name}", channel="70")]}, mod.id)
    e = build_event("member_join", guild, member=sam)
    asyncio.run(cog.executor.perform({"type": "kick_member", "options": {"notify": False}}, e, {"id": 1, "name": "Kick", "updated_by": mod.id}, Text(e, random.Random())))
    assert sam.kicked
    seen = []
    cog.engine.dispatch = seen.append
    asyncio.run(cog.on_member_remove(sam))
    asyncio.run(cog.on_member_remove(mod))  # someone else leaving is theirs
    assert [e.by_bot for e in seen] == [True, False]


def test_a_wait_that_fails_on_resume_is_logged_and_the_rest_still_run(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    for name in ("First", "Second"):
        store.save(storage, guild.id, name, {"trigger": {"type": "member_join"}, "steps": [
            {"type": "wait", "options": {"seconds": 60}}, send(name, channel="70")]}, mod.id)
    asyncio.run(cog.engine.process(build_event("member_join", guild, member=sam)))
    real_restore = cog.restore_event

    def restore(guild, saved):
        if not getattr(restore, "failed", False):
            restore.failed = True
            raise KeyError("a saved event from an older version")
        return real_restore(guild, saved)

    cog.restore_event = restore
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    assert asyncio.run(cog.resume_due(later)) == 1
    assert [content for content, _, _ in channel.sent] == ["Second"] and store.take_due(storage, later) == []
    first = store.find(storage, guild.id, "First")
    assert store.runs(storage, guild.id, first["id"], 1)[0]["status"] == "failed"


def test_a_bot_actions_echo_loop_pauses_itself(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Echo", rule(steps=[send("echo")], bot_actions=True), 5)
    for _ in range(model.LIMITS["runs_per_minute"] + 5):
        asyncio.run(engine.process(event(by_bot=True)))
    assert len(executor.done) == model.LIMITS["runs_per_minute"] and store.get(storage, 1, saved["id"])["paused_reason"]


def test_what_a_step_sets_off_counts_as_the_bots_own_and_one_level_deeper():
    sent = []
    bot = NS(dispatch=lambda *args, **kwargs: sent.append((args, kwargs)), user=NS(id=999))
    guild = NS(id=1, get_member=lambda _id: None)
    token = hooks.RUNNING.set(2)
    try:
        hooks.suggestion_posted(bot, guild, None, None, {"text": "@everyone hi", "number": 3}, "link")
    finally:
        hooks.RUNNING.reset(token)
    args, kwargs = sent[0]
    assert args[:2] == ("automation_hook", "suggestion_posted") and kwargs["by_bot"] is True and kwargs["depth"] == 3
    assert "@​everyone" in kwargs["values"]["suggestion.text"]


# ---------- validation of what is stored ----------

def test_limits_hold_for_hand_written_json_the_editor_never_sends():
    many = [send(str(n)) for n in range(model.LIMITS["nodes_per_automation"] - 1)]
    nested = {"type": "if", "options": {}, "conditions": [{"type": "chance", "options": {"percent": 50}}], "then": [send("a"), send("b")]}
    with pytest.raises(model.RuleError, match="up to 60 nodes"):
        model.validate_rule(rule(steps=[*many, nested]))
    for bad in ([{"type": "ban_member", "options": {}}], "steps", [send("x" * 2001)], [{"type": "send_message", "options": "junk"}]):
        with pytest.raises(model.RuleError):
            model.validate_rule(rule(steps=bad))
    cleaned = model.validate_rule({**rule(steps=[{**send("x"), "id": "s1", "extra": "dropped"}]),
                                   "layout": {"s1": [1, 2], "ghost": [3, 4], "trigger": [1e9, 0]}, "evil": True})
    assert cleaned["layout"] == {"s1": [1, 2]} and "evil" not in cleaned and "extra" not in graph.flow_order(cleaned)[0]
    assert "ban_member" not in model.STEPS and not any("ban" in key for key in model.STEPS)
    # Hand-written graphs: unknown ports, loops and a second wire into one input are dropped or refused.
    loop = {"v": 2, "trigger": {"type": "message_sent", "options": {}},
            "nodes": [{"id": "a", "type": "send_message", "options": {"content": "a"}}, {"id": "b", "type": "send_message", "options": {"content": "b"}}],
            "links": [{"from": "trigger", "port": "next", "to": "a", "toPort": "in"}, {"from": "a", "port": "next", "to": "b", "toPort": "in"},
                      {"from": "b", "port": "next", "to": "a", "toPort": "in"}, {"from": "a", "port": "nope", "to": "b", "toPort": "in"}]}
    with pytest.raises(model.RuleError, match="circle"):
        model.validate_rule(loop)


def test_a_save_over_someone_elses_newer_save_is_refused(storage):
    saved = store.save(storage, 1, "Shared", rule(steps=[send("first")]), 5)
    opened = saved["updated_at"]
    store.save(storage, 1, "Shared", rule(steps=[send("theirs")]), 6, saved["id"], expected_updated_at=opened)
    with store.connect(storage) as connection:  # their save landed in a later second
        connection.execute("UPDATE automations SET updated_at = '2099-01-01 00:00:00' WHERE id = ?", (saved["id"],))
    with pytest.raises(store.AutomationConflict, match="Someone else changed this automation"):
        store.save(storage, 1, "Shared", rule(steps=[send("mine")]), 5, saved["id"], expected_updated_at=opened)
    assert graph.flow_order(store.get(storage, 1, saved["id"])["rule"])[0]["options"]["content"] == "theirs"
    store.save(storage, 1, "Shared", rule(steps=[send("mine")]), 5, saved["id"])  # Discord saves without a version still work


def test_one_name_per_server_even_past_the_check(storage):
    store.save(storage, 1, "Welcome", rule(), 5)
    with pytest.raises(store.AutomationError, match="already an automation called"):
        store.save(storage, 1, "welcome", rule(), 5)
    with store.connect(storage) as connection, pytest.raises(sqlite3.IntegrityError):
        connection.execute("INSERT INTO automations (guild_id, name, rule, created_by, updated_by) VALUES (1, 'WELCOME', '{}', 5, 5)")
    assert store.save(storage, 2, "Welcome", rule(), 5)["name"] == "Welcome"  # another server may use it


def test_bot_actions_false_as_text_stays_off():
    assert model.validate_rule({**rule(), "bot_actions": "false"})["bot_actions"] is False
    for raw, expected in (("true", False), (1, False), (True, True), (None, False)):
        assert model.validate_rule({**rule(), "bot_actions": raw})["bot_actions"] is expected, raw
