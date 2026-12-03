"""Audit 3 (2026-12-03), area ENG: the automations engine after node editor v2.
Tests either pin a fix or something untested, or demonstrate a finding
(xfail strict: it passes once the finding is fixed)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord
import pytest

from cogs.automations import Automations, build_event
from modfakes import Member, Role
from test_automations_discord import setup_server
from test_automations_engine import NOW, Clock, FakeExecutor, event, make_engine
from utils.automations import access, graph, migrate_v2, model, store
from utils.automations.engine import Event


def g(nodes, links, trigger="message_sent", options=None, **extra):
    return {"v": 2, "trigger": {"type": trigger, "options": options or {}}, "nodes": nodes, "links": links, **extra}


def flow(a, b, port="next"):
    return {"from": a, "port": port, "to": b, "toPort": "in"}


def data(a, port, b, to_port):
    return {"from": a, "port": port, "to": b, "toPort": to_port}


def send(node_id, text, **options):
    return {"id": node_id, "type": "send_message", "options": {"content": text, **options}}


def said_event(guild, member, channel, text):
    message = NS(id=555, content=text, attachments=[], channel=channel, author=member)
    return build_event("message_sent", guild, member=member, channel=channel, message=message)


def with_builder(storage):
    """The usual fake server plus a member who may build automations (Manage
    Server) and nothing else, and a role with a moderation permission."""
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    everyone = guild.default_role
    builder_role = Role(6, "Builders", 2, discord.Permissions(manage_guild=True))
    helper = Role(7, "Helpers", 3, discord.Permissions(manage_messages=True))  # elevated, below Mods (5)
    builder = Member(30, "builder", [everyone, builder_role])
    builder.display_name = "builder"
    builder.guild = guild
    members = [*guild.members, builder]
    guild.members = members
    guild.get_member = lambda member_id: next((m for m in members if m.id == member_id), None)
    roles = [everyone, low, builder_role, helper, *[r for r in guild.roles if r.id in (2, 3, 8)]]
    guild.roles = roles
    guild.get_role = lambda role_id: next((r for r in roles if r.id == role_id), None)
    return bot, guild, channel, mod, sam, builder, helper


# ---------- ENG-1: Call automation runs another admin's automation as that admin, skipping its trigger ----------

def test_call_automation_cannot_give_an_elevated_role_from_a_message(storage):
    bot, guild, channel, mod, sam, builder, helper = with_builder(storage)
    cog = Automations(bot)
    # A moderator's automation: when a moderation case is recorded, give Helpers (allowed: only staff record cases).
    staff = store.save(storage, guild.id, "Promote", g([{"id": "a", "type": "add_role", "options": {"role": "7"}}], [flow("trigger", "a")],
                                                        trigger="case_recorded"), mod.id)
    assert access.editor_problems(guild, mod, staff["rule"]) == []
    # A builder with only Manage Server: anyone saying !promote calls it.
    caller = g([{"id": "r", "type": "run_automation", "options": {"automation": str(staff["id"])}}], [flow("trigger", "r")],
               options={"text": "!promote"})
    cleaned = model.validate_rule(caller)
    assert access.editor_problems(guild, builder, cleaned) == []  # saving is allowed today
    store.save(storage, guild.id, "Caller", cleaned, builder.id)
    asyncio.run(cog.engine.process(said_event(guild, sam, channel, "!promote")))
    assert helper not in sam.roles  # sam never got Low, and Helpers carries Manage Messages


# ---------- ENG-2: a typed regular expression can freeze the whole bot ----------

def test_a_slow_typed_pattern_cannot_freeze_the_bot():
    import time
    from utils.automations import engine as engine_module, patterns
    # patterns that backtrack exponentially in Python's re are fine to save: RE2 matches in linear time
    for rule in (g([send("s", "hi")], [flow("trigger", "s")], options={"match": "regex", "text": "(a+)+$"}),
                 g([{"id": "c", "type": "message_text", "options": {"match": "regex", "text": "(x|x)*y"}}, send("s", "hi")],
                   [data("c", "out", "trigger", "only_if"), flow("trigger", "s")])):
        assert not [p for p in graph.check(rule)[1] if p["level"] == "error"]
    started = time.monotonic()
    assert not engine_module.text_matches("regex", "(a+)+$", "a" * 3000 + "!")
    assert not patterns.search("(x|x)*y", "x" * 5000)
    assert time.monotonic() - started < 0.5
    assert engine_module.text_matches("regex", "h.llo", "HELLO there")


def test_a_pattern_re2_cannot_run_is_refused_when_saving():
    rule = g([send("s", "hi")], [flow("trigger", "s")], options={"match": "regex", "text": "(?<=a)b"})
    errors = [p for p in graph.check(rule)[1] if p["level"] == "error"]
    assert errors and "pattern" in errors[0]["message"].lower()


# ---------- ENG-3 (F-72 changed): failed Only if runs still use up the server's minute budget ----------

def test_failed_only_if_runs_do_not_starve_other_automations(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    conditions = [{"id": f"c{n}", "type": "message_text", "options": {"match": "contains", "text": "never-typed"}} for n in range(1, 11)]
    gate = {"id": "gate", "type": "and", "options": {"inputs": 10}}
    keyword = g([*conditions, gate, send("s", "matched")],
                [*[data(f"c{n}", "out", "gate", f"in{n}") for n in range(1, 11)], data("gate", "out", "trigger", "only_if"), flow("trigger", "s")])
    store.save(storage, 1, "Keyword", keyword, 5)
    store.save(storage, 1, "Welcome", g([send("w", "welcome", channel="70")], [flow("trigger", "w")], trigger="member_join"), 5)
    for n in range(140):  # 140 ordinary messages in a minute, from many members
        asyncio.run(engine.process(event(content="ordinary chat", member_id=1000 + n)))
    result = asyncio.run(engine.process(event("member_join", member_id=7)))[0]
    assert result["status"] == "ok", result["detail"]


# ---------- ENG-4: a Wait loses what earlier blocks gave ----------

class Recorder(FakeExecutor):
    async def perform(self, step, event, automation, text):
        if step["type"] == "send_message":
            event.objects["sent"] = NS(id=123, content="first")
        self.done.append((step["type"], getattr(event.objects.get("message"), "id", None)))
        return "ok"


def test_edit_after_a_wait_still_has_the_sent_message(storage):
    executor = Recorder()
    engine = make_engine(storage, executor)
    rule = g([send("s", "first"), {"id": "w", "type": "wait", "options": {"seconds": 60}},
              {"id": "e", "type": "edit_message", "options": {"content": "edited"}}],
             [flow("trigger", "s"), flow("s", "w"), flow("w", "e"), data("s", "sent", "e", "@message")])
    saved = store.save(storage, 1, "Showcase-like", rule, 5)
    assert asyncio.run(engine.process(event()))[0]["status"] == "waiting"
    pending = store.take_due(storage, NOW + timedelta(minutes=5))
    restored = Event(guild_id=1, type=pending[0]["event"]["type"], facts=pending[0]["event"]["facts"], values=pending[0]["event"]["values"])
    asyncio.run(engine.resume(store.get(storage, 1, saved["id"]), restored, pending[0]["steps"]))
    assert executor.done[-1] == ("edit_message", 123)


# ---------- review leftovers (node editor v2 note, "Open follow-ups") ----------

class Ticking:
    """datetime stand-in for store: every now() is one second later, so versions differ."""
    t = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        cls.t += timedelta(seconds=1)
        return cls.t

    @staticmethod
    def strptime(*args):
        return datetime.strptime(*args)


def test_publish_with_an_old_version_does_not_clear_someone_elses_draft(storage, monkeypatch):
    monkeypatch.setattr(store, "datetime", Ticking)
    rule = g([send("s", "v1")], [flow("trigger", "s")])
    first = store.save(storage, 1, "Shared", rule, 5)
    opened = first["updated_at"]  # admin A opens the editor
    store.save_draft(storage, 1, "Shared", g([send("s", "B's long draft")], [flow("trigger", "s")]), 6, first["id"], expected_version=first["version"])
    with pytest.raises(store.AutomationConflict):
        store.save(storage, 1, "Shared", g([send("s", "A's publish")], [flow("trigger", "s")]), 5, first["id"], expected_updated_at=opened)


def test_two_saves_in_the_same_second_conflict(storage):
    rule = g([send("s", "v1")], [flow("trigger", "s")])
    first = store.save(storage, 1, "Race", rule, 5)
    store.save(storage, 1, "Race", g([send("s", "C's change")], [flow("trigger", "s")]), 6, first["id"], expected_updated_at=first["updated_at"])
    with pytest.raises(store.AutomationConflict):
        store.save(storage, 1, "Race", g([send("s", "B's change")], [flow("trigger", "s")]), 5, first["id"], expected_updated_at=first["updated_at"])


def test_a_layout_only_save_keeps_pending_waits(storage):
    engine = make_engine(storage, FakeExecutor())
    rule = g([{"id": "w", "type": "wait", "options": {"seconds": 600}}, send("s", "later")], [flow("trigger", "w"), flow("w", "s")],
             layout={"trigger": [0, 0], "w": [300, 0], "s": [600, 0]})
    saved = store.save(storage, 1, "Later", rule, 5)
    asyncio.run(engine.process(event()))
    assert store.pending_count(storage, 1) == {saved["id"]: 1}
    store.save(storage, 1, "Later", {**rule, "layout": {"trigger": [0, 0], "w": [300, 40], "s": [600, 40]}}, 5, saved["id"])
    assert store.pending_count(storage, 1) == {saved["id"]: 1}


def test_a_migrated_automation_can_be_switched_back_on_after_a_pause(storage):
    store.ensure_tables(storage)
    v1 = {"v": 1, "trigger": {"type": "message_sent", "options": {"text": "!clean"}},
          "steps": [{"type": "purge", "options": {"channel": "70", "count": 10}} for _ in range(8)]}  # weight 120
    with store.connect(storage) as connection:
        connection.execute("INSERT INTO automations (guild_id, name, rule, created_by, updated_by) VALUES (1, 'Old', ?, 5, 5)", (json.dumps(v1),))
    migrate_v2.migrate(storage)
    entry = store.find(storage, 1, "Old")
    assert entry["active"]  # it keeps running after the migration
    store.pause(storage, entry["id"], "It ran more than 30 times in a minute, which looks like a loop.")
    store.set_enabled(storage, 1, entry["id"], True)  # raises: "This automation weighs 120"


class SlowMembers:
    """A member list that takes the bot ten seconds to read (a very big server)."""

    def __init__(self, clock):
        self.clock = clock

    def __iter__(self):
        self.clock.t += 10
        return iter([])


def test_the_watchdog_stops_a_block_whose_values_take_too_long(storage):
    clock = Clock()
    executor = FakeExecutor()
    engine = make_engine(storage, executor, clock=clock)
    guild = NS(get_member=lambda _id: None, members=SlowMembers(clock))
    rule = g([{"id": "f", "type": "find_member", "options": {"query": "someone"}}, send("s", "{in.content}")],
             [data("f", "out", "s", "content"), flow("trigger", "s")])
    store.save(storage, 1, "Finder", rule, 5)
    e = event()
    e.objects["guild"] = guild
    asyncio.run(engine.process(e))
    assert executor.done == []  # the block ran after its inputs kept the bot busy for 10 s


# ---------- ENG-10: schedules ----------

def schedule_bot(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    rule = g([send("s", "daily note", channel="70")], [flow("trigger", "s")], trigger="schedule",
             options={"every": "daily", "at": "09:00", "timezone": "UTC"})
    saved = store.save(storage, guild.id, "Daily", rule, mod.id)
    return cog, guild, channel, saved


def test_a_schedule_toggled_right_after_it_ran_does_not_run_again(storage):
    cog, guild, channel, saved = schedule_bot(storage)
    day = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
    asyncio.run(cog.run_schedules(day + timedelta(hours=8, minutes=59, seconds=0.5)))   # learns 09:00
    assert asyncio.run(cog.run_schedules(day + timedelta(hours=9, seconds=0.5))) == 1  # runs at 09:00:00.5
    store.set_enabled(cog.bot.storage_path, guild.id, saved["id"], False)
    store.set_enabled(cog.bot.storage_path, guild.id, saved["id"], True)
    assert asyncio.run(cog.run_schedules(day + timedelta(hours=9, minutes=1, seconds=0.5))) == 0


def test_a_schedule_runs_once_per_day_across_restarts_and_dst(storage):
    cog, guild, channel, saved = schedule_bot(storage)
    store.save(storage, guild.id, "Daily", g([send("s", "daily note", channel="70")], [flow("trigger", "s")], trigger="schedule",
                                            options={"every": "daily", "at": "01:30", "timezone": "America/New_York"}), saved["updated_by"], saved["id"])
    start = datetime(2026, 10, 31, 12, 0, tzinfo=timezone.utc)  # DST ends 2026-11-01 in New York (01:30 happens twice)
    ran = 0
    for minute in range(0, 3 * 24 * 60):
        ran += asyncio.run(cog.run_schedules(start + timedelta(minutes=minute, seconds=5)))
        if minute == 1800:
            cog.engine.limits = type(cog.engine.limits)(cog.engine.limits.clock)  # a restart forgets limits; the schedule row stays
    assert ran == 3 and len(channel.sent) == 3


def test_a_schedule_missed_while_down_runs_once(storage):
    cog, guild, channel, saved = schedule_bot(storage)
    day = datetime(2026, 12, 4, tzinfo=timezone.utc)
    asyncio.run(cog.run_schedules(day + timedelta(hours=8)))
    assert asyncio.run(cog.run_schedules(day + timedelta(days=3, hours=12))) == 1  # down for three days: once
    assert asyncio.run(cog.run_schedules(day + timedelta(days=3, hours=12, minutes=1))) == 0


def test_old_f18_schedule_pings_need_the_savers_mention_everyone(storage):
    """F-18 was /schedule pinging @everyone with only Manage Server; the schedule event checks the saver."""
    bot, guild, channel, mod, sam, builder, helper = with_builder(storage)
    rule = model.validate_rule(g([send("s", "@everyone wake up", channel="70", ping_roles=True)], [flow("trigger", "s")], trigger="schedule",
                                 options={"every": "daily", "at": "09:00"}))
    assert any("Mention @everyone" in p for p in access.editor_problems(guild, builder, rule))
    # and a schedule rule without ping_roles never lets @everyone through
    cog = Automations(bot)
    store.save(storage, guild.id, "Plain", model.validate_rule(g([send("s", "@everyone hi", channel="70")], [flow("trigger", "s")], trigger="schedule",
                                                                  options={"every": "daily", "at": "09:00"})), builder.id)
    asyncio.run(cog.engine.run(store.find(storage, guild.id, "Plain"), build_event("schedule", guild, now=NOW)))
    assert channel.sent and channel.sent[0][2].everyone is False and channel.sent[0][2].roles is False


# ---------- pinned fixes: wired values ----------

def test_a_wired_role_with_moderation_permissions_is_refused_at_run_time(storage):
    """A role found from a member's message can't be an elevated one (F-94 for wired values)."""
    bot, guild, channel, mod, sam, builder, helper = with_builder(storage)
    cog = Automations(bot)
    rule = g([{"id": "f", "type": "find_role", "options": {"query": ""}}, {"id": "a", "type": "add_role", "options": {}}],
             [data("trigger", "message", "f", "query"), data("f", "out", "a", "role"), flow("trigger", "a")])
    store.save(storage, guild.id, "Self roles", rule, mod.id)
    results = asyncio.run(cog.engine.process(said_event(guild, sam, channel, "Helpers")))
    assert helper not in sam.roles and "moderation permissions" in json.dumps(results[0]["detail"])
    asyncio.run(cog.engine.process(said_event(guild, sam, channel, "Low")))
    assert any(r.name == "Low" for r in sam.roles)  # an ordinary role still works


def test_a_wired_channel_needs_the_savers_access(storage):
    bot, guild, channel, mod, sam, builder, helper = with_builder(storage)
    secret = NS(id=71, name="secret", mention="<#71>", category_id=None, sent=[])

    async def secret_send(content=None, embed=None, allowed_mentions=None):
        secret.sent.append(content)
        return NS(id=2)

    secret.send = secret_send
    secret.permissions_for = lambda member: discord.Permissions(view_channel=member.id == 999, send_messages=member.id == 999)
    guild.get_channel = lambda cid: {70: channel, 71: secret}.get(cid)
    guild.channels = [channel, secret]
    cog = Automations(bot)
    rule = g([{"id": "f", "type": "find_channel", "options": {"query": "secret"}}, send("s", "hello")],
             [data("f", "out", "s", "channel"), flow("trigger", "s")])
    store.save(storage, guild.id, "Leak", rule, builder.id)
    asyncio.run(cog.engine.process(said_event(guild, sam, channel, "x")))
    assert secret.sent == []


def test_wired_text_in_a_regex_text_test_is_plain_text(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    rule = g([{"id": "t", "type": "text_test", "options": {"op": "regex", "text": "a.c"}}, {"id": "i", "type": "if", "options": {}},
              send("y", "yes"), send("n", "no")],
             [data("trigger", "message", "t", "pattern"), data("t", "out", "i", "condition"), flow("trigger", "i"), flow("i", "y", "then"), flow("i", "n", "else")])
    store.save(storage, 1, "Text test", rule, 5)
    e = event(content=".*")
    e.objects["message"] = NS(content=".*", id=1)
    asyncio.run(engine.process(e))
    assert executor.done == [("send_message", "no")]  # ".*" as written isn't in "a.c"


def test_a_block_never_hands_on_an_earlier_blocks_message(storage):
    executor = Recorder()
    engine = make_engine(storage, executor)
    rule = g([send("a", "first"), {"id": "r", "type": "react", "options": {"emoji": "👍"}}, {"id": "e", "type": "edit_message", "options": {"content": "x"}}],
             [flow("trigger", "a"), flow("a", "r"), flow("r", "e"), data("a", "sent", "e", "@message")])
    store.save(storage, 1, "Gives", rule, 5)
    asyncio.run(engine.process(event()))
    assert executor.done[-1] == ("edit_message", 123)


def test_the_hourly_budget_counts_only_runs_that_pass(storage):
    """F-72 as it was: 600 non-matching messages don't use the 500 runs an hour."""
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    store.save(storage, 1, "Keyword", g([{"id": "c", "type": "message_text", "options": {"match": "contains", "text": "never"}}, send("s", "x")],
                                        [data("c", "out", "trigger", "only_if"), flow("trigger", "s")]), 5)
    for n in range(600):
        engine.limits.guild_evaluations.clear()  # spread over many minutes
        asyncio.run(engine.process(event(content="chat", member_id=n)))
    assert len(engine.limits.guild_runs.get(1, [])) == 0


def test_a_member_is_throttled_but_never_pauses_an_automation(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Reply", g([send("s", "hi")], [flow("trigger", "s")]), 5)
    for _ in range(40):
        asyncio.run(engine.process(event(member_id=5)))
    assert len(executor.done) == model.LIMITS["runs_per_member_minute"] and store.get(storage, 1, saved["id"])["active"]


def test_a_signal_loop_pauses_itself(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    fires = [{"id": f"f{n}", "type": "fire_signal", "options": {"signal": "boom"}} for n in range(1, 6)]
    loop = g(fires, [flow("trigger", "f1"), *[flow(f"f{n}", f"f{n + 1}") for n in range(1, 5)]], trigger="signal_received", options={"signal": "boom"})
    saved = store.save(storage, 1, "Boom", loop, 5)
    store.save(storage, 1, "Start", g([{"id": "f", "type": "fire_signal", "options": {"signal": "boom"}}], [flow("trigger", "f")]), 5)
    asyncio.run(engine.process(event()))
    assert not store.get(storage, 1, saved["id"])["active"]
    assert sum(1 for r in store.runs(storage, 1, saved["id"]) if r["status"] == "ok") <= model.LIMITS["runs_per_minute"]


def test_drafts_never_run_and_publish_validates(storage):
    engine = make_engine(storage, FakeExecutor())
    draft = store.save_draft(storage, 1, "Half done", g([{"id": "s", "type": "send_message", "options": {}}], [flow("trigger", "s")]), 5)
    assert not draft["published"] and not draft["active"] and not engine.wanted(1, "message_sent")
    with pytest.raises(store.AutomationError):
        store.set_enabled(storage, 1, draft["id"], True)
    with pytest.raises(model.RuleError):
        store.save(storage, 1, "Half done", draft["draft"], 5, draft["id"])
    # a draft of a published automation doesn't change what runs
    live = store.save(storage, 1, "Live", g([send("s", "live")], [flow("trigger", "s")]), 5)
    store.save_draft(storage, 1, "Live", g([send("s", "draft text")], [flow("trigger", "s")]), 6, live["id"])
    assert graph.flow_order(store.get(storage, 1, live["id"])["rule"])[0]["options"]["content"] == "live"
    assert store.get(storage, 1, live["id"])["updated_by"] == 5


def test_a_variable_a_draft_uses_cant_be_deleted(storage):
    live = store.save(storage, 1, "Counter", g([send("s", "hi")], [flow("trigger", "s")]), 5)
    store.save_draft(storage, 1, "Counter", g([{"id": "c", "type": "change_variable", "options": {"name": "points", "amount": 1}}], [flow("trigger", "c")]), 5, live["id"])
    with pytest.raises(store.AutomationError):
        store.delete_variable(storage, 1, "points")


def test_bot_actions_text_false_stays_off_in_graphs():
    rule = g([send("s", "x")], [flow("trigger", "s")], bot_actions="false")
    assert graph.check(rule)[0]["bot_actions"] is False


def test_a_v2_wait_whose_blocks_changed_does_not_run_the_old_ones(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    rule = g([{"id": "w", "type": "wait", "options": {"seconds": 60}}, send("s", "old step")], [flow("trigger", "w"), flow("w", "s")])
    saved = store.save(storage, 1, "Edit", rule, 5)
    asyncio.run(engine.process(event()))
    pending = store.due_pending(storage, NOW + timedelta(hours=1))
    store.save(storage, 1, "Edit", g([send("t", "new step")], [flow("trigger", "t")]), 5, saved["id"])
    assert store.pending_count(storage, 1) == {}  # F-82: the wait was dropped on save
    # even if a stale one were picked up, its node is gone
    result = asyncio.run(engine.resume(store.get(storage, 1, saved["id"]), event(), pending[0]["steps"]))
    assert result["status"] == "skipped" and executor.done == []


# ---------- ENG-11: /automation test for_real runs a draft that was never published ----------

def test_test_for_real_refuses_a_draft_that_was_never_published(storage):
    from modfakes import make_interaction

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    draft = g([send("s", "from a draft", channel="70"), {"id": "b", "type": "block_command", "options": {}}], [flow("trigger", "s")])
    saved = store.save_draft(storage, guild.id, "Half done", draft, mod.id)
    assert not saved["published"] and store.unfinished(saved)
    asyncio.run(cog.test.callback(cog, make_interaction(guild, mod, channel), "Half done", True))
    assert channel.sent == []


def test_failed_only_if_work_still_has_a_cap_of_its_own(storage, monkeypatch):
    monkeypatch.setitem(model.LIMITS, "condition_evaluations_per_minute_guild", 30)
    engine = make_engine(storage, FakeExecutor())
    rule = g([{"id": "c", "type": "message_text", "options": {"match": "contains", "text": "never-typed"}}, send("s", "matched")],
             [data("c", "out", "trigger", "only_if"), flow("trigger", "s")])
    store.save(storage, 1, "Keyword", rule, 5)
    results = [asyncio.run(engine.process(event(content="chat", member_id=1000 + n)))[0] for n in range(40)]
    assert "too many times" in results[-1]["detail"].get("error", "")


def test_a_message_that_cannot_be_fetched_after_a_wait_does_not_stop_the_run(storage):
    class Broken(Recorder):
        async def restore_message(self, event, channel_id, message_id):
            raise KeyError(message_id)

    executor = Broken()
    engine = make_engine(storage, executor)
    rule = g([send("s", "first"), {"id": "w", "type": "wait", "options": {"seconds": 60}}, send("t", "second")],
             [flow("trigger", "s"), flow("s", "w"), flow("w", "t")])
    saved = store.save(storage, 1, "Keeps going", rule, 5)
    asyncio.run(engine.process(event()))
    pending = store.take_due(storage, NOW + timedelta(minutes=5))
    restored = Event(guild_id=1, type=pending[0]["event"]["type"], facts=pending[0]["event"]["facts"], values=pending[0]["event"]["values"])
    result = asyncio.run(engine.resume(store.get(storage, 1, saved["id"]), restored, pending[0]["steps"]))
    assert result["status"] == "ok" and executor.done[-1][0] == "send_message"
