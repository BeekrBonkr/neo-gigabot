"""Wait in seconds (owner request 2026-12-03): from 1 second, and a short wait wakes the bot on time."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from cogs.automations import Automations
from test_audit3_engine import flow, g, send
from test_automations_engine import NOW, FakeExecutor, event, make_engine
from utils.automations import graph, store


def test_a_wait_can_be_a_few_seconds(storage):
    rule = g([{"id": "w", "type": "wait", "options": {"seconds": 5}}, send("s", "later")], [flow("trigger", "w"), flow("w", "s")])
    _cleaned, problems = graph.check(rule)
    assert not [p for p in problems if p["node"] == "w"]
    _cleaned, problems = graph.check(g([{"id": "w", "type": "wait", "options": {"seconds": 0}}, send("s", "x")], [flow("trigger", "w"), flow("w", "s")]))
    assert [p for p in problems if p["node"] == "w"]


def test_the_engine_says_when_a_wait_ends(storage):
    engine = make_engine(storage, FakeExecutor())
    told = []
    engine.on_wait = told.append
    store.save(storage, 1, "Soon", g([{"id": "w", "type": "wait", "options": {"seconds": 5}}, send("s", "later")], [flow("trigger", "w"), flow("w", "s")]), 5)
    asyncio.run(engine.process(event()))
    assert told == [NOW + timedelta(seconds=5)]


def test_a_short_wait_gets_its_own_wake_up_and_a_long_one_waits_for_the_loop():
    cog = Automations.__new__(Automations)
    cog._wakeups = set()
    woke = []

    async def resume_due(now=None):
        woke.append(datetime.now(timezone.utc))
        return 0

    cog.resume_due = resume_due

    async def go():
        cog._wake_at(datetime.now(timezone.utc) + timedelta(seconds=0.1))
        cog._wake_at(datetime.now(timezone.utc) + timedelta(seconds=120))
        assert len(cog._wakeups) == 1
        await asyncio.sleep(0.4)

    asyncio.run(go())
    assert len(woke) == 1 and not cog._wakeups
