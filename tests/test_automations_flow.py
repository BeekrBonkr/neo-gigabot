"""Chaining and logic: If/otherwise, waits that survive restarts, running other automations, signals and stored values."""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta, timezone

import pytest

from test_automations_engine import NOW, FakeExecutor, event, make_engine, rule, steps
from utils.automations import graph, model, store


def send(text, **extra):
    return {"type": "send_message", "options": {"content": text, **extra}}


def test_if_otherwise_picks_a_branch_and_branches_are_checked():
    cleaned = model.validate_rule(rule(steps=[{"type": "if", "options": {}, "conditions": [{"type": "has_role", "options": {"roles": ["9"]}}],
                                               "then": [send("member")], "otherwise": [send("guest")]}]))
    assert [s["options"].get("content") for s in steps(cleaned)] == [None, "member", "guest"]
    links = {(l["from"], l["port"]): l["to"] for l in cleaned["links"]}
    assert links[("s1", "then")] == "s2" and links[("s1", "else")] == "s3" and links[("c1", "out")] == "s1"
    # Blocks inside branches are checked like any other.
    bad = {"type": "if", "options": {}, "conditions": [{"type": "chance", "options": {"percent": 5}}], "then": [{"type": "reply", "options": {"content": "x"}}]}
    with pytest.raises(model.RuleError) as caught:
        model.validate_rule(rule("member_join", steps=[bad]))
    assert caught.value.where == "s2.@message", str(caught.value)
    # Blocks inside branches count towards the limit of nodes.
    with pytest.raises(model.RuleError, match="up to 60 nodes"):
        model.validate_rule(rule(steps=[{"type": "if", "options": {}, "conditions": [{"type": "chance", "options": {"percent": 5}}],
                                         "then": [send("a")] * 30, "otherwise": [send("b")] * 30}]))


def nest(depth, inner):
    """`depth` If steps inside each other, the innermost doing `inner`."""
    step = inner
    for _ in range(depth):
        step = {"type": "if", "options": {}, "conditions": [{"type": "chance", "options": {"percent": 50}}], "then": [step], "otherwise": []}
    return step


def test_ifs_sit_inside_each_other_as_deep_as_the_nodes_allow():
    cleaned = model.validate_rule(rule(steps=[nest(8, send("deep"))]))
    assert steps(cleaned)[-1]["options"]["content"] == "deep" and len(steps(cleaned)) == 9


def test_ids_and_the_node_layout_are_kept_and_cleaned():
    raw = rule(conditions=[{"id": "c1", "type": "chance", "options": {"percent": 50}}],
               steps=[{"id": "s1", "type": "if", "options": {}, "conditions": [{"id": "c2", "type": "chance", "options": {"percent": 5}}],
                       "then": [{"id": "s2", **send("a")}], "otherwise": [{"id": "s1", **send("dup")}]},
                      {"id": "Bad ID!", **send("b")}, {"id": "trigger", **send("c")}])
    raw["layout"] = {"trigger": [0, 0], "s1": [320.6, -40], "s2": [640, 0], "c1": ["x", 1], "gone": [1, 1],
                     "c2": [10 ** 9, 0], "s9": True}
    cleaned = model.validate_rule(raw)
    ids = [s["id"] for s in steps(cleaned)]
    assert ids[:2] == ["s1", "s2"] and len(set(ids)) == 5 and "trigger" not in ids  # repeated and bad ids get new ones
    assert {n["id"] for n in cleaned["nodes"] if n["type"] == "chance"} == {"c1", "c2"}
    assert cleaned["layout"] == {"trigger": [0, 0], "s1": [321, -40], "s2": [640, 0]}
    assert "layout" not in model.validate_rule(rule(steps=[send("x")]))


def test_branches_run_and_the_steps_after_them_too(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    store.save(storage, 1, "Branch", rule(steps=[{"type": "if", "options": {}, "conditions": [{"type": "has_role", "options": {"roles": ["9"]}}],
                                                  "then": [send("member")], "otherwise": [send("guest")]}, send("always")]), 5)
    asyncio.run(engine.process(event(member_role_ids=[9])))
    asyncio.run(engine.process(event(member_id=6)))
    assert [text for _, text in executor.done] == ["member", "always", "guest", "always"]


def test_the_run_log_says_which_step_and_condition_each_line_is(storage):
    engine = make_engine(storage, FakeExecutor())
    store.save(storage, 1, "Ids", rule(conditions=[{"id": "c1", "type": "has_role", "options": {"roles": ["9"]}}],
                                       steps=[{"id": "s1", "type": "if", "options": {},
                                               "conditions": [{"id": "c2", "type": "has_role", "options": {"roles": ["9"]}}],
                                               "then": [{"id": "s2", **send("member")}], "otherwise": [{"id": "s3", **send("guest")}]},
                                              {"id": "s4", **send("always")}, send("no id")]), 5)
    result = asyncio.run(engine.process(event(member_role_ids=[9])))[0]
    assert [c["id"] for c in result["detail"]["conditions"]] == ["c1"]
    steps = result["detail"]["steps"]
    assert [s.get("id") for s in steps][:3] == ["s1", "s2", "s4"] and steps[3]["id"] not in ("s1", "s2", "s3", "s4")
    assert steps[0]["branch"] == "then" and steps[0]["checks"][0]["id"] == "c2"


def test_a_wait_puts_the_rest_aside_and_it_runs_later(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Later", rule(steps=[send("now"), {"type": "if", "options": {}, "conditions": [{"type": "chance", "options": {"percent": 99}}],
                                                         "then": [{"type": "wait", "options": {"seconds": 600}}, send("in the branch")]}, send("after")]), 5)
    result = asyncio.run(engine.process(event()))[0]
    assert result["status"] == "waiting" and [text for _, text in executor.done] == ["now"]
    assert store.take_due(storage, NOW + timedelta(minutes=5)) == []
    due = store.take_due(storage, NOW + timedelta(minutes=11))
    nodes = {n["id"]: n for n in saved["rule"]["nodes"]}
    resume = due[0]["steps"]
    assert len(due) == 1 and resume["v"] == 2 and nodes[resume["at"]]["options"]["content"] == "in the branch"
    assert [nodes[n]["options"]["content"] for n in resume["stack"]] == ["after"]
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
    assert steps[0]["result"] == "Ran Punish: ok" and steps[1]["result"] == "Broadcast escalate: 1 of 1 listening automation ran"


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
    with pytest.raises(store.AutomationError, match="different variables"):
        store.set_value(storage, 1, None, "one_more", "x")
    assert keep


def test_a_dry_run_walks_through_waits_and_branches(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Dry", rule(steps=[{"type": "wait", "options": {"seconds": 3600}}, {"type": "change_variable", "options": {"name": "n", "amount": 2}}, send("n is {var.n}")]), 5)
    result = asyncio.run(engine.run(saved, event(), dry=True))
    assert [s["result"] for s in result["detail"]["steps"]] == ["Would wait 1 hour, then go on", "Would set variable n = 2", "would send_message: n is 2"]
    assert store.get_values(storage, 1, None)["server"] == {} and store.take_due(storage, NOW + timedelta(days=2)) == []


def test_only_migrated_join_automations_skip_the_rate_limits(storage):
    from utils.automations.engine import Event, unlimited

    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    give = {"type": "add_role", "options": {"role": "9"}}
    migrated = store.save(storage, 1, "Auto roles (from /autorole)", rule("member_join", steps=[give, send("migrated", channel="70")]), 5)
    store.set_limit_exempt(storage, 1, migrated["id"])
    built = store.save(storage, 1, "Hand-built join", rule("member_join", steps=[send("built", channel="70")]), 5)
    for member in range(200):
        asyncio.run(engine.process(event("member_join", member_id=1000 + member)))
    kinds = [kind for kind, _ in executor.done]
    sent = [text for kind, text in executor.done if kind == "send_message"]
    # Joins are member-caused, so the hand-built one never pauses as a loop
    # (audit F-71): it stops at the server's steps-per-minute limit instead.
    # The migrated one skips that limit for giving roles only: a message added
    # to it later counts like any other (hardening, 2026-12-08).
    assert kinds.count("add_role") == 200 and store.get(storage, 1, migrated["id"])["active"]
    assert sent.count("migrated") + sent.count("built") == model.LIMITS["actions_per_minute_guild"] and store.get(storage, 1, built["id"])["active"]
    assert store.get(storage, 1, built["id"])["paused_reason"] == "" and len(engine.limits.guild_runs[1]) == 200
    # Saving it again (as the website or Discord would) keeps the mark.
    resaved = store.save(storage, 1, "Auto roles (from /autorole)", rule("member_join", steps=[send("edited", channel="70")]), 5, migrated["id"])
    assert resaved["limit_exempt"] is True and store.get(storage, 1, built["id"])["limit_exempt"] is False
    # Only straight from a join: what it chains into, or another trigger, is limited as usual.
    exempt = store.get(storage, 1, migrated["id"])
    assert unlimited(exempt, Event(guild_id=1, type="member_join", facts={}, values={}, objects={}))
    assert not unlimited(exempt, Event(guild_id=1, type="member_join", facts={}, values={}, objects={}, depth=1))
    assert not unlimited(exempt, Event(guild_id=1, type="message_sent", facts={}, values={}, objects={}))


def test_a_bot_wide_ceiling_slows_the_busiest_servers_first():
    """Hardening, 2026-12-08: every server's actions share one bot-wide budget."""
    from utils.automations.engine import Limits

    limits = Limits(clock=lambda: 1000.0)
    ceiling, share = model.LIMITS["actions_per_minute_bot"], model.LIMITS["actions_per_minute_bot"] // 20
    guild = 0
    while len(limits.guild_steps.get("*", ())) < ceiling * 3 // 4:  # many servers, each doing a little
        guild += 1
        for _ in range(10):
            assert limits.action_allowed(guild)
    busy = 10_000
    for _ in range(share):  # near the ceiling, a server can still do its share...
        if not limits.action_allowed(busy):
            break
    assert not limits.action_allowed(busy)  # ...then waits, while a quiet one goes on
    assert limits.action_allowed(guild + 1)
    from utils.automations.engine import BOT_CEILING_RESERVE

    everyone = limits.guild_steps["*"]
    everyone.extend([1000.0] * (ceiling - len(everyone)))  # at the ceiling
    assert not limits.action_allowed(guild)  # a server past its first few a minute waits
    quiet = guild + 99
    for _ in range(BOT_CEILING_RESERVE):  # every server keeps its first few a minute (audit 5, F-219)
        assert limits.action_allowed(quiet)
    assert not limits.action_allowed(quiet)
