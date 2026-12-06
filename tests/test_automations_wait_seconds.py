"""Wait in seconds (owner request 2026-12-03): from 1 second, and a short wait wakes the bot on time."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from cogs.automations import Automations
from test_audit3_engine import flow, g, send
from test_audit3_reliability import two_servers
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


def bare_cog():
    cog = Automations.__new__(Automations)
    cog._wake_times, cog._wake_task, cog._wake_changed = [], None, None
    woke = []

    async def resume_due(now=None):
        woke.append(datetime.now(timezone.utc))
        return 0

    cog.resume_due = resume_due
    return cog, woke


def test_a_short_wait_gets_a_wake_up_and_a_long_one_waits_for_the_loop():
    cog, woke = bare_cog()

    async def go():
        cog._wake_at(datetime.now(timezone.utc) + timedelta(seconds=0.1))
        cog._wake_at(datetime.now(timezone.utc) + timedelta(seconds=120))
        assert cog._wake_task is not None and len(cog._wake_times) == 1
        await asyncio.sleep(0.4)
        assert cog._wake_task.done()

    asyncio.run(go())
    assert len(woke) == 1


def test_short_waits_share_one_wake_up_task_and_a_sooner_one_is_not_held_back():
    cog, woke = bare_cog()

    async def go():
        start = datetime.now(timezone.utc)
        cog._wake_at(start + timedelta(seconds=0.6))
        task = cog._wake_task
        cog._wake_at(start + timedelta(seconds=0.1))  # sooner than the one being slept for
        for _ in range(50):
            cog._wake_at(start + timedelta(seconds=0.3))
        assert cog._wake_task is task  # one task for every short wait
        await asyncio.sleep(0.25)
        assert len(woke) == 1  # the 0.1 s wait woke on time
        await asyncio.sleep(0.6)
        assert task.done()

    asyncio.run(go())
    assert len(woke) == 3  # 0.1 s, the 0.3 s ones together, 0.6 s


def test_a_stuck_resumed_wait_does_not_hold_up_other_servers(storage):
    bot, (guild, channel, mod), (guild2, channel2, mod2) = two_servers(storage)
    cog = Automations(bot)
    waits = g([{"id": "w", "type": "wait", "options": {"seconds": 60}}, send("s", "after", channel="70")], [flow("trigger", "w"), flow("w", "s")])
    first = store.save(storage, guild.id, "Slow", waits, mod.id)
    second = store.save(storage, guild2.id, "Other server", waits, mod2.id)
    resume = {"v": graph.VERSION, "at": "s", "stack": [], "outputs": []}
    snap = {"type": "message_sent", "summary": "x", "depth": 0, "values": {}, "facts": {}, "ids": {}}
    store.add_pending(storage, first, NOW, resume, snap)
    store.add_pending(storage, second, NOW + timedelta(seconds=1), resume, snap)

    async def stuck_send(*args, **kwargs):  # e.g. a 429 slept out (up to 30 s with max_ratelimit_timeout) or a slow Call chain
        await asyncio.Event().wait()

    channel.send = stuck_send

    async def go():
        try:
            await asyncio.wait_for(cog.resume_due(NOW + timedelta(minutes=5)), timeout=1.0)
        except asyncio.TimeoutError:
            pass

    asyncio.run(go())
    assert [content for content, _, _ in channel2.sent] == ["after"]
