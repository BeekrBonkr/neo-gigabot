from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta, timezone

import pytest

from utils.automations import graph, model, store
from utils.automations.engine import Engine, Event, StepError, conditions_pass, text_matches, trigger_matches
from utils.automations.variables import render, samples

NOW = datetime(2026, 3, 2, 12, 0, tzinfo=timezone.utc)  # a Monday


def steps(rule):
    """A saved (graph) rule's blocks in the order they read: what "steps" was in a version 1 rule."""
    return graph.flow_order(rule)


def rule(trigger="message_sent", options=None, steps=None, **extra):
    return {"trigger": {"type": trigger, "options": options or {}},
            "steps": steps or [{"type": "send_message", "options": {"content": "Hi {member.name}"}}], **extra}


class FakeExecutor:
    def __init__(self):
        self.done, self.problem, self.pauses, self.fail_on = [], None, [], None

    async def perform(self, step, event, automation, text):
        if step["type"] == self.fail_on:
            raise StepError("Missing permission: Manage Roles")
        self.done.append((step["type"], text(step["options"].get("content", ""))))
        return f"did {step['type']}"

    def describe(self, step, event, automation, text):
        return f"would {step['type']}: {text(step['options'].get('content', ''))}"

    def editor_problem(self, automation, event):
        return self.problem

    async def restore_message(self, event, channel_id, message_id):
        from types import SimpleNamespace

        return SimpleNamespace(id=message_id, channel=SimpleNamespace(id=channel_id) if channel_id else None)

    async def paused(self, automation, reason):
        self.pauses.append(reason)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def event(kind="message_sent", content="hello", member_id=5, by_bot=False, **facts):
    base = {"member_id": member_id, "member_role_ids": [], "channel_id": 70, "content": content}
    base.update(facts)
    return Event(guild_id=1, type=kind, facts=base, values={"member.name": "Sam", "message.content": content}, by_bot=by_bot, summary="test")


def make_engine(storage, executor=None, clock=None):
    return Engine(storage, executor or FakeExecutor(), clock=clock or Clock(), rng=random.Random(4), now=lambda: NOW)


# ---------- model ----------

def test_a_rule_is_normalized_and_bad_rules_say_where_they_are_wrong():
    cleaned = model.validate_rule(rule(options={"text": " hi ", "channels": ["70", "70", "71"]}))
    assert cleaned["v"] == 2 and cleaned["trigger"]["options"]["text"] == "hi" and cleaned["trigger"]["options"]["channels"] == ["70", "71"]
    assert cleaned["cooldown"] == {"scope": "none", "seconds": 0} and cleaned["bot_actions"] is False
    assert [s["type"] for s in steps(cleaned)] == ["send_message"]
    bad = [
        ({"trigger": {"type": "nope"}, "steps": []}, "trigger"),
        ({"trigger": {"type": "message_sent"}, "steps": []}, "trigger.next"),
        (rule(steps=[{"type": "send_message", "options": {}}]), "s1.content"),
        (rule("member_join", steps=[{"type": "reply", "options": {"content": "x"}}]), "s1.@message"),
        (rule(options={"match": "regex", "text": "(unclosed"}), "trigger.text"),
        (rule(conditions=[{"type": "has_role", "options": {}}]), "c1.roles"),
        (rule("member_join", cooldown={"scope": "channel", "seconds": 60},
              steps=[{"type": "send_message", "options": {"channel": "70", "content": "x"}}]), "cooldown"),
        (rule("member_join"), "s1.channel"),  # a join happens in no channel, so the message needs one
        (rule(steps=[{"type": "add_role", "options": {"role": "abc"}}]), "s1.role"),
        (rule(steps=[{"type": "send_message", "options": {"content": "x"}}] * 61), None),
        (rule(conditions=[{"type": "time_between", "options": {"start": 5, "end": 5}}]), "c1.start"),
        (rule(conditions=[{"type": "weekday", "options": {"days": ["mon"], "timezone": "Mars/Base"}}]), "c1.timezone"),
    ]
    for candidate, where in bad:
        with pytest.raises(model.RuleError) as caught:
            model.validate_rule(candidate)
        assert caught.value.where == where, (candidate, str(caught.value))


def test_dangerous_steps_and_permissions_are_listed():
    cleaned = model.validate_rule(rule(steps=[{"type": "purge", "options": {"count": 50}},
                                              {"type": "add_role", "options": {"role": "9"}},
                                              {"type": "send_message", "options": {"content": "x", "ping_roles": True}}]))
    assert model.dangers(cleaned) == [model.STEPS["purge"]["danger"], model.PING_DANGER]  # role pings ask too (hardening, 2026-12-08)
    bot, editor = model.permissions_needed(cleaned)
    assert {"manage_messages", "manage_roles", "mention_everyone"} <= editor and "send_messages" in bot
    assert model.role_ids(cleaned) == {9}


def test_the_summary_reads_as_a_sentence():
    cleaned = model.validate_rule(rule("member_join", conditions=[{"type": "account_age", "options": {"compare": "newer", "days": 7}}],
                                       steps=[{"type": "add_role", "options": {"role": "9"}}, {"type": "send_message", "options": {"channel": "70", "content": "new"}}]))
    assert model.summary(cleaned, {"9": "Quarantine", "70": "mod-log"}) == (
        "When a member joins, if the account's age: give the member a role @Quarantine, then send a message in #mod-log.")


# ---------- variables ----------

def test_placeholders_fill_in_once_and_never_from_what_people_wrote():
    values = {"member.name": "Sam", "message.content": "{server} @everyone", "server": "Giga", "count": "1204"}
    assert render("Hi {member.name}, you said: {message.content}", values) == "Hi Sam, you said: {server} @everyone"
    assert render("{unknown} {member.name", values) == "{unknown} {member.name"
    assert render("{upper:member.name} {lower:LOUD} {number:count}", values) == "SAM loud 1,204"
    assert render("{random:a|b|c}", values, rng=random.Random(1)) in ("a", "b", "c")
    assert "member.name" in samples(["member"]) and "message.content" not in samples(["member"])


# ---------- matching and conditions ----------

def test_text_matching_modes():
    assert text_matches("contains", "hel", "Hello") and not text_matches("word", "hel", "Hello")
    assert text_matches("word", "hi", "oh hi there") and text_matches("exact", "hi", " HI ")
    assert text_matches("starts", "!rules", "!rules please") and text_matches("regex", r"\bfree nitro\b", "get FREE nitro now")
    assert text_matches("contains", "", "anything")


def test_triggers_filter_on_text_place_role_and_emoji():
    cleaned = model.validate_rule(rule(options={"text": "hi", "match": "word", "channels": ["99"]}))
    assert trigger_matches(cleaned, event(content="hi all", category_id=99))
    assert not trigger_matches(cleaned, event(content="hi all")) and not trigger_matches(cleaned, event(content="high", channel_id=99))
    role_rule = model.validate_rule(rule("role_added", options={"roles": ["9"]}, steps=[{"type": "add_role", "options": {"role": "10"}}]))
    assert trigger_matches(role_rule, event("role_added", role_id=9)) and not trigger_matches(role_rule, event("role_added", role_id=8))
    emoji_rule = model.validate_rule(rule("reaction_added", options={"emoji": "⭐"}, steps=[{"type": "react", "options": {"emoji": "👀"}}]))
    assert trigger_matches(emoji_rule, event("reaction_added", emoji="⭐")) and not trigger_matches(emoji_rule, event("reaction_added", emoji="👍"))


def test_conditions_explain_themselves_and_combine_with_all_or_any():
    rng = random.Random(3)
    facts = {"member_role_ids": [9], "member_created_at": NOW - timedelta(days=2), "channel_id": 70, "content": "hello"}
    cleaned = model.validate_rule(rule(conditions=[
        {"type": "has_role", "options": {"roles": ["9"]}},
        {"type": "account_age", "options": {"compare": "older", "days": 7}},
    ]))
    passed, results = conditions_pass(cleaned, facts, NOW, rng)
    assert not passed and [r["passed"] for r in results] == [True, False] and results[1]["why"] == "2.0 days"
    next(n for n in cleaned["nodes"] if n["type"] == "and")["type"] = "or"  # all -> any
    assert conditions_pass(cleaned, facts, NOW, rng)[0]
    timed = model.validate_rule(rule(conditions=[{"type": "time_between", "options": {"start": 22, "end": 6, "timezone": "Asia/Tokyo"}},
                                                 {"type": "weekday", "options": {"days": ["mon"], "timezone": "Asia/Tokyo"}}]))
    # 12:00 UTC is 21:00 Monday in Tokyo: the right day, an hour before the window opens.
    passed, results = conditions_pass(timed, facts, NOW, rng)
    assert [r["passed"] for r in results] == [False, True] and "21:00" in results[0]["why"]
    assert conditions_pass(timed, facts, NOW + timedelta(hours=1), rng)[0]


# ---------- running ----------

def test_matching_automations_run_their_steps_and_log_it(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Greeter", rule(options={"text": "hello"}), 5)
    store.save(storage, 1, "Other", rule(options={"text": "bye"}), 5)
    results = asyncio.run(engine.process(event()))
    assert [r["status"] for r in results] == ["ok"] and executor.done == [("send_message", "Hi Sam")]
    log = store.runs(storage, 1, saved["id"])
    assert log[0]["status"] == "ok" and log[0]["detail"]["steps"][0]["result"] == "did send_message"
    assert store.run_stats(storage, 1, NOW)[saved["id"]]["today"] == 1


def test_cooldowns_bot_actions_and_the_depth_limit(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    store.save(storage, 1, "Slow", rule(cooldown={"scope": "member", "seconds": 60}), 5)
    asyncio.run(engine.process(event(member_id=5)))
    asyncio.run(engine.process(event(member_id=5)))
    asyncio.run(engine.process(event(member_id=6)))
    assert len(executor.done) == 2  # the second message from member 5 was inside the cooldown
    engine.limits.clock.t += 61
    asyncio.run(engine.process(event(member_id=5)))
    assert len(executor.done) == 3
    # What the bot did itself starts nothing, unless the automation asks for that.
    assert asyncio.run(engine.process(event(member_id=7, by_bot=True))) == [] and len(executor.done) == 3
    deep = event(member_id=8)
    deep.depth = model.LIMITS["chain_depth"]
    assert asyncio.run(engine.process(deep))[0]["status"] == "stopped" and len(executor.done) == 3


def test_a_runaway_automation_pauses_itself(storage):
    # Only what the bot caused can look like a loop (owner decision 2026-12-03, audit F-71).
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Loop", rule(bot_actions=True), 5)
    for n in range(model.LIMITS["runs_per_minute"] + 3):
        asyncio.run(engine.process(event(member_id=n, by_bot=True)))
    assert len(executor.done) == model.LIMITS["runs_per_minute"]
    assert "loop" in executor.pauses[0] and store.listening(storage, 1, "message_sent") == []
    assert store.get(storage, 1, saved["id"])["paused_reason"]
    store.set_enabled(storage, 1, saved["id"], True)  # switching it back on clears the pause
    assert store.listening(storage, 1, "message_sent")[0]["id"] == saved["id"]


def test_one_member_is_throttled_quietly_and_never_pauses_it(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Reply", rule(conditions=[{"type": "message_text", "options": {"match": "contains", "text": "hi"}}]), 5)
    for _ in range(20):  # messages that fail the conditions use up nothing
        asyncio.run(engine.process(event(content="chat", member_id=5)))
    results = [asyncio.run(engine.process(event(content="hi", member_id=5))) for _ in range(8)]
    per_member = model.LIMITS["runs_per_member_minute"]
    assert len(executor.done) == per_member and all(r == [] for r in results[per_member:])
    assert asyncio.run(engine.process(event(content="hi", member_id=6)))[0]["status"] == "ok"  # someone else still can
    assert store.get(storage, 1, saved["id"])["paused_reason"] == "" and executor.pauses == []
    assert len(store.runs(storage, 1, saved["id"], 100)) == 20 + per_member + 1  # the dropped ones aren't logged
    engine.limits.clock.t += 61
    assert asyncio.run(engine.process(event(content="hi", member_id=5)))[0]["status"] == "ok"


def test_an_editor_who_lost_permissions_pauses_it(storage):
    executor = FakeExecutor()
    executor.problem = "Sam can't do this any more"
    engine = make_engine(storage, executor)
    store.save(storage, 1, "Roles", rule(), 5)
    result = asyncio.run(engine.process(event()))
    assert result[0]["status"] == "paused" and executor.done == [] and executor.pauses == ["Sam can't do this any more"]


def test_a_failed_step_stops_the_run_and_stop_ends_it_quietly(storage):
    executor = FakeExecutor()
    executor.fail_on = "add_role"
    engine = make_engine(storage, executor)
    store.save(storage, 1, "Fails", rule(steps=[{"type": "add_role", "options": {"role": "9"}}, {"type": "send_message", "options": {"content": "after"}}]), 5)
    result = asyncio.run(engine.process(event()))[0]
    assert result["status"] == "failed" and result["detail"]["steps"][0]["result"] == "Missing permission: Manage Roles" and executor.done == []
    store.clear_cache()
    for entry in store.list_for_guild(storage, 1):
        store.delete(storage, 1, entry["id"])
    store.save(storage, 1, "Stops", rule(steps=[{"type": "send_message", "options": {"content": "one"}}, {"type": "stop", "options": {}},
                                                {"type": "send_message", "options": {"content": "two"}}]), 5)
    executor.fail_on = None
    assert asyncio.run(engine.process(event()))[0]["status"] == "ok" and executor.done == [("send_message", "one")]


def test_a_dry_run_describes_without_doing_or_logging(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Dry", rule(), 5)
    result = asyncio.run(engine.run(saved, event(), dry=True))
    assert result["detail"]["steps"][0]["result"] == "would send_message: Hi Sam" and executor.done == []
    assert store.runs(storage, 1, saved["id"]) == []


def test_the_hot_path_is_a_lookup_and_dispatch_keeps_order(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    assert not engine.wanted(1, "message_sent")
    store.save(storage, 1, "Echo", rule(steps=[{"type": "send_message", "options": {"content": "{message.content}"}}]), 5)
    assert engine.wanted(1, "message_sent") and not engine.wanted(2, "message_sent") and not engine.wanted(1, "member_join")

    async def go():
        for n in range(5):
            engine.dispatch(event(content=f"m{n}", member_id=n))
        engine.dispatch(event(kind="member_join"))  # nothing listens: never queued
        await asyncio.sleep(0.05)
        engine.stop()

    asyncio.run(go())
    assert [text for _, text in executor.done] == ["m0", "m1", "m2", "m3", "m4"]


def test_names_limits_and_the_run_log_cap(storage):
    first = store.save(storage, 1, "  Welcome   new  ", rule(), 5)
    assert first["name"] == "Welcome new" and store.find(storage, 1, "welcome NEW")["id"] == first["id"]
    assert store.find(storage, 1, str(first["id"]))["id"] == first["id"]
    with pytest.raises(store.AutomationError, match="already"):
        store.save(storage, 1, "WELCOME NEW", rule(), 5)
    for n in range(model.LIMITS["automations_per_guild"] - 1):
        store.save(storage, 1, f"a{n}", rule(), 5)
    with pytest.raises(store.AutomationError, match="of [0-9]* automations"):
        store.save(storage, 1, "one more", rule(), 5)
    assert store.save(storage, 1, "Renamed", rule(), 6, first["id"])["updated_by"] == 6
    for n in range(model.LIMITS["log_per_automation"] + 30):
        store.log_run(storage, first, "ok", f"run {n}", {})
    kept = store.runs(storage, 1, first["id"], 1000)
    assert len(kept) == model.LIMITS["log_per_automation"] and kept[0]["trigger"] == f"run {model.LIMITS['log_per_automation'] + 29}"
    assert store.delete(storage, 1, first["id"])["name"] == "Renamed" and store.runs(storage, 1, first["id"]) == []
