"""Limits (owner decision 2026-12-03, numbers from the node editor v2 plan):
10 automations per server, node weights with a cap, and the runtime watchdog
(per-run budgets pause an automation; per-server budgets only refuse)."""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from test_automations_engine import FakeExecutor, event, make_engine, rule
from utils.automations import graph, model, store


def send(text):
    return {"type": "send_message", "options": {"content": text}}


def test_a_server_keeps_up_to_ten_automations_drafts_included(storage):
    assert model.LIMITS["automations_per_guild"] == 10
    for n in range(9):
        store.save(storage, 1, f"A{n}", rule(steps=[send("x")]), 5)
    store.save_draft(storage, 1, "Draft", rule(), 5)
    with pytest.raises(store.AutomationError, match="10 of 10 automations"):
        store.save(storage, 1, "Eleventh", rule(steps=[send("x")]), 5)
    with pytest.raises(store.AutomationError, match="10 of 10 automations"):
        store.save_draft(storage, 1, "Eleventh", rule(), 5)


def test_nodes_have_weights_and_publishing_is_refused_over_the_cap(storage):
    nodes = model.catalog()["nodes"]
    assert nodes["member_join"]["weight"] == 0 and nodes["has_role"]["weight"] == 2 and nodes["and"]["weight"] == 2
    assert nodes["send_message"]["weight"] == 6 and nodes["wait"]["weight"] == 4 and nodes["run_command"]["weight"] == 10
    assert nodes["rename_channel"]["weight"] == 16 and nodes["purge"]["weight"] == 30
    heavy = rule(steps=[{"type": "purge", "options": {"count": 5}}] * 4)
    assert graph.weight(heavy) == 120
    _cleaned, problems = graph.check(heavy)
    assert any(p["field"] == "weight" and p["level"] == "error" and "120" in p["message"] for p in problems)
    with pytest.raises(model.RuleError) as caught:
        model.validate_rule(heavy)
    assert caught.value.where == "weight"
    draft = store.save_draft(storage, 1, "Heavy", heavy, 5)  # a draft may go over
    assert graph.weight(draft["draft"]) == 120


def test_a_run_over_its_evaluations_pauses_the_automation(storage, monkeypatch):
    monkeypatch.setitem(model.LIMITS, "evaluations_per_run", 3)
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Long", rule(steps=[send(str(n)) for n in range(6)]), 5)
    result = asyncio.run(engine.process(event()))[0]
    assert result["status"] == "paused" and len(executor.done) == 3
    assert "worked out more than 3" in store.get(storage, 1, saved["id"])["paused_reason"]
    assert executor.pauses and result["detail"]["steps"][-1]["type"] == "watchdog"


def test_a_run_over_its_discord_actions_pauses_the_automation(storage, monkeypatch):
    monkeypatch.setitem(model.LIMITS, "actions_per_run", 2)
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Chatty", rule(steps=[send("a"), send("b"), send("c")]), 5)
    assert asyncio.run(engine.process(event()))[0]["status"] == "paused"
    assert [t for _, t in executor.done] == ["a", "b"] and not store.get(storage, 1, saved["id"])["active"]


def test_a_run_that_keeps_the_bot_busy_too_long_is_paused(storage, monkeypatch):
    monkeypatch.setitem(model.LIMITS, "run_busy_seconds", 5)
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    real = engine.check

    def slow_check(*args):
        engine.limits.clock.t += 6  # a condition that took six seconds
        return real(*args)

    engine.check = slow_check
    store.save(storage, 1, "Slow", rule(conditions=[{"type": "is_bot", "options": {"value": False}}], steps=[send("x")]), 5)
    result = asyncio.run(engine.process(event()))[0]
    assert result["status"] == "paused" and executor.done == []
    assert engine.limits.guild_busy(1)  # and the server has used its share of the bot's time
    assert asyncio.run(engine.process(event())) == []  # paused, so not listening any more


def test_the_servers_minute_budgets_refuse_without_pausing(storage, monkeypatch):
    monkeypatch.setitem(model.LIMITS, "actions_per_minute_guild", 2)
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Three", rule(steps=[send("a"), send("b"), send("c")]), 5)
    result = asyncio.run(engine.process(event()))[0]
    assert result["status"] == "failed" and len(executor.done) == 2 and store.get(storage, 1, saved["id"])["active"]
    monkeypatch.setitem(model.LIMITS, "actions_per_minute_guild", 100)
    monkeypatch.setitem(model.LIMITS, "evaluations_per_minute_guild", 1)
    engine2 = make_engine(storage, FakeExecutor())
    assert asyncio.run(engine2.process(event()))[0]["status"] == "failed" and store.get(storage, 1, saved["id"])["active"]


def test_a_busy_server_has_its_runs_skipped_and_others_are_not(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    store.save(storage, 1, "Here", rule(steps=[send("1")]), 5)
    store.save(storage, 2, "There", rule(steps=[send("2")]), 5)
    engine.limits.add_busy(1, 1.0)
    assert asyncio.run(engine.process(event()))[0]["detail"]["error"].startswith("This server's automations used their share")
    other = dataclasses.replace(event(), guild_id=2)
    assert asyncio.run(engine.process(other))[0]["status"] == "ok" and executor.done == [("send_message", "2")]
    engine.limits.clock.t += 61
    assert asyncio.run(engine.process(event()))[0]["status"] == "ok"


def test_dry_runs_never_pause(storage, monkeypatch):
    monkeypatch.setitem(model.LIMITS, "actions_per_run", 1)
    engine = make_engine(storage, FakeExecutor())
    saved = store.save(storage, 1, "Dry", rule(steps=[send("a"), send("b")]), 5)
    result = asyncio.run(engine.run(saved, event(), dry=True))
    assert result["status"] == "failed" and store.get(storage, 1, saved["id"])["active"]
