"""F-111: restart and self-reload tasks are kept until they finish, and logs are flushed before exiting."""

from __future__ import annotations

import asyncio
import gc

from utils import restart


def test_a_kept_task_survives_garbage_collection_and_is_dropped_when_done():
    async def run():
        done = asyncio.Event()

        async def work():
            await asyncio.sleep(0.01)
            done.set()

        restart.keep(work())
        gc.collect()
        assert len(restart._tasks) == 1
        await asyncio.wait_for(done.wait(), 1)
        await asyncio.sleep(0)
        assert restart._tasks == set()

    asyncio.run(run())


def test_restart_closes_the_bot_flushes_logs_and_exits_non_zero(monkeypatch):
    calls = []
    monkeypatch.setattr(restart.logging, "shutdown", lambda: calls.append("logs flushed"))
    monkeypatch.setattr(restart.os, "_exit", lambda code: calls.append(f"exit {code}"))

    class Bot:
        async def close(self):
            calls.append("closed")

    async def run():
        await restart.restart(Bot(), delay=0)

    asyncio.run(run())
    assert calls == ["closed", "logs flushed", "exit 1"]
