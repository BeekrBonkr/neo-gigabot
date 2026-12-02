"""Chaining and logic: If/otherwise, waits that survive restarts, running other automations, signals and stored values."""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta, timezone

import pytest

from test_automations_engine import NOW, FakeExecutor, event, make_engine, rule
from utils.automations import model, store


def send(text):
    return {"type": "send_message", "options": {"content": text}}


def test_if_otherwise_picks_a_branch_and_branches_are_checked():
    cleaned = model.validate_rule(rule(steps=[{"type": "if", "options": {}, "conditions": [{"type": "has_role", "options": {"roles": ["9"]}}],
                                               "then": [send("member")], "otherwise": [send("guest")]}]))
    assert cleaned["steps"][0]["then"][0]["options"]["content"] == "member"
    for bad, where in (
        ({"type": "if", "options": {}, "conditions": [], "then": [send("x")]}, "steps.0.conditions"),
        ({"type": "if", "options": {}, "conditions": [{"type": "chance", "options": {"percent": 5}}], "then": [], "otherwise": []}, "steps.0.then"),
        ({"type": "if", "options": {}, "conditions": [{"type": "chance", "options": {"percent": 5}}],
          "then": [{"type": "if", "options": {}, "conditions": [], "then": []}]}, "steps.0.then"),
        ({"type": "if", "options": {}, "conditions": [{"type": "chance", "options": {"percent": 5}}], "then": [{"type": "reply", "options": {"content": "x"}}]}, "steps.0.then.0"),
    ):
        with pytest.raises(model.RuleError) as caught:
            model.validate_rule(rule("member_join", steps=[bad]))
        assert caught.value.where == where, (bad, str(caught.value))
    # Steps inside branches count towards the limit.
    with pytest.raises(model.RuleError, match="up to 15 steps"):
        model.validate_rule(rule(steps=[{"type": "if", "options": {}, "conditions": [{"type": "chance", "options": {"percent": 5}}],
                                         "then": [send("a")] * 8, "otherwise": [send("b")] * 8}]))


def test_branches_run_and_the_steps_after_them_too(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    store.save(storage, 1, "Branch", rule(steps=[{"type": "if", "options": {}, "conditions": [{"type": "has_role", "options": {"roles": ["9"]}}],
                                                  "then": [send("member")], "otherwise": [send("guest")]}, send("always")]), 5)
    asyncio.run(engine.process(event(member_role_ids=[9])))
    asyncio.run(engine.process(event(member_id=6)))
    assert [text for _, text in executor.done] == ["member", "always", "guest", "always"]


def test_a_wait_puts_the_rest_aside_and_it_runs_later(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Later", rule(steps=[send("now"), {"type": "if", "options": {}, "conditions": [{"type": "chance", "options": {"percent": 99}}],
                                                         "then": [{"type": "wait", "options": {"seconds": 600}}, send("in the branch")]}, send("after")]), 5)
    result = asyncio.run(engine.process(event()))[0]
    assert result["status"] == "waiting" and [text for _, text in executor.done] == ["now"]
    assert store.take_due(storage, NOW + timedelta(minutes=5)) == []
    due = store.take_due(storage, NOW + timedelta(minutes=11))
    assert len(due) == 1 and [s["options"]["content"] for s in due[0]["steps"]] == ["in the branch", "after"]
    assert due[0]["event"]["values"]["member.name"] == "Sam" and store.take_due(storage, NOW + timedelta(days=1)) == []  # taken once
    resumed = asyncio.run(engine.resume(saved, event(), due[0]["steps"]))
    assert resumed["status"] == "ok" and [text for _, text in executor.done] == ["now", "in the branch", "after"]
    # Deleting the automation drops its waits.
    asyncio.run(engine.process(event(member_id=7)))
    store.delete(storage, 1, saved["id"])
    assert store.take_due(storage, NOW + timedelta(days=1)) == []


def test_running_another_automation_and_signals_go_one_level_deeper(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    helper = store.save(storage, 1, "Punish", rule("signal_received", options={"signal": "unused"}, steps=[send("punished {member.name}")]), 5)
    store.save(storage, 1, "Escalate", rule("signal_received", options={"signal": "escalate"}, steps=[send("escalated: {signal.value}")]), 5)
    store.save(storage, 1, "Other signal", rule("signal_received", options={"signal": "other"}, steps=[send("never")]), 5)
    store.save(storage, 1, "Start", rule(steps=[{"type": "run_automation", "options": {"automation": str(helper["id"])}},
                                                {"type": "fire_signal", "options": {"signal": "escalate", "value": "{message.content}"}}]), 5)
    results = asyncio.run(engine.process(event(content="three warnings")))
    assert [text for _, text in executor.done] == ["punished Sam", "escalated: three warnings"]
    steps = results[0]["detail"]["steps"]
    assert steps[0]["result"] == "Ran Punish: ok" and steps[1]["result"] == "Fired escalate: 1 of 1 listening automation ran"


def test_a_signal_loop_stops_at_the_depth_limit(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    store.save(storage, 1, "Ping", rule("signal_received", options={"signal": "loop"}, steps=[send("ping"), {"type": "fire_signal", "options": {"signal": "loop"}}]), 5)
    store.save(storage, 1, "Start", rule(steps=[{"type": "fire_signal", "options": {"signal": "loop"}}]), 5)
    asyncio.run(engine.process(event()))
    assert len(executor.done) == model.LIMITS["chain_depth"] - 1


def test_stored_values_count_show_in_text_and_can_be_checked(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    store.save(storage, 1, "Count", rule(conditions=[{"type": "variable", "options": {"name": "warnings", "scope": "member", "compare": "lt", "value": "3"}}], steps=[
        {"type": "change_variable", "options": {"name": "warnings", "scope": "member", "amount": 1}},
        {"type": "change_variable", "options": {"name": "total", "amount": 1}},
        {"type": "set_variable", "options": {"name": "last", "value": "{member.name}"}},
        send("{member.name} has {member.var.warnings} (server: {var.total}, last {var.last})"),
    ]), 5)
    for _ in range(4):
        asyncio.run(engine.process(event()))
    asyncio.run(engine.process(event(member_id=6)))
    assert [text for _, text in executor.done] == [
        "Sam has 1 (server: 1, last Sam)", "Sam has 2 (server: 2, last Sam)", "Sam has 3 (server: 3, last Sam)", "Sam has 1 (server: 4, last Sam)"]
    assert store.get_values(storage, 1, 5) == {"server": {"total": "4", "last": "Sam"}, "member": {"warnings": "3"}}
    assert {v["name"]: v["members"] for v in store.list_values(storage, 1)} == {"last": 0, "total": 0, "warnings": 2}


def test_values_only_one_automation_used_go_when_it_is_deleted(storage):
    keep = store.save(storage, 1, "Keeps", rule(steps=[send("{var.shared}")]), 5)
    gone = store.save(storage, 1, "Goes", rule(steps=[{"type": "set_variable", "options": {"name": "shared", "value": "1"}},
                                                      {"type": "set_variable", "options": {"name": "own", "value": "1"}}]), 5)
    store.set_value(storage, 1, None, "shared", "1")
    store.set_value(storage, 1, None, "own", "1")
    store.delete(storage, 1, gone["id"])
    assert store.get_values(storage, 1, None)["server"] == {"shared": "1"}
    for n in range(store.MAX_VARIABLE_NAMES - 1):
        store.set_value(storage, 1, None, f"v{n}", "x")
    with pytest.raises(store.AutomationError, match="different stored values"):
        store.set_value(storage, 1, None, "one_more", "x")
    assert keep


def test_a_dry_run_walks_through_waits_and_branches(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Dry", rule(steps=[{"type": "wait", "options": {"seconds": 3600}}, {"type": "change_variable", "options": {"name": "n", "amount": 2}}, send("n is {var.n}")]), 5)
    result = asyncio.run(engine.run(saved, event(), dry=True))
    assert [s["result"] for s in result["detail"]["steps"]] == ["Would wait 1 hour, then go on", "Would set value n = 2", "would send_message: n is 2"]
    assert store.get_values(storage, 1, None)["server"] == {} and store.take_due(storage, NOW + timedelta(days=2)) == []


def test_only_migrated_join_automations_skip_the_rate_limits(storage):
    from utils.automations.engine import Event, unlimited

    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    migrated = store.save(storage, 1, "Auto roles (from /autorole)", rule("member_join", steps=[send("migrated")]), 5)
    store.set_limit_exempt(storage, 1, migrated["id"])
    built = store.save(storage, 1, "Hand-built join", rule("member_join", steps=[send("built")]), 5)
    for member in range(200):
        asyncio.run(engine.process(event("member_join", member_id=1000 + member)))
    sent = [text for _, text in executor.done]
    # The migrated one ran for every join and is still on; the hand-built one paused at the per-minute limit.
    assert sent.count("migrated") == 200 and store.get(storage, 1, migrated["id"])["active"]
    assert sent.count("built") == model.LIMITS["runs_per_minute"] and not store.get(storage, 1, built["id"])["active"]
    assert "loop" in store.get(storage, 1, built["id"])["paused_reason"]
    # Saving it again (as the website or Discord would) keeps the mark.
    resaved = store.save(storage, 1, "Auto roles (from /autorole)", rule("member_join", steps=[send("edited")]), 5, migrated["id"])
    assert resaved["limit_exempt"] is True and store.get(storage, 1, built["id"])["limit_exempt"] is False
    # Only straight from a join: what it chains into, or another trigger, is limited as usual.
    exempt = store.get(storage, 1, migrated["id"])
    assert unlimited(exempt, Event(guild_id=1, type="member_join", facts={}, values={}, objects={}))
    assert not unlimited(exempt, Event(guild_id=1, type="member_join", facts={}, values={}, objects={}, depth=1))
    assert not unlimited(exempt, Event(guild_id=1, type="message_sent", facts={}, values={}, objects={}))
