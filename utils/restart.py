"""Restarting the bot from /owner restart or the panel, and other work that
outlives the request that started it."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

_tasks: set[asyncio.Task[Any]] = set()  # kept until done: the event loop holds only weak references to tasks


def keep(work: Any) -> asyncio.Task[Any]:
    """Start `work` as a task and hold a reference until it finishes, so it
    cannot be garbage-collected halfway."""
    task = asyncio.get_running_loop().create_task(work)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def _exit() -> None:
    logging.shutdown()  # flush the last log lines; os._exit skips that
    os._exit(1)


async def _shut_down(bot: Any, delay: float) -> None:
    await asyncio.sleep(delay)  # let the reply reach Discord or the panel first
    try:
        await bot.close()  # graceful: voice disconnects, session close
    finally:
        # The unit uses Restart=on-failure, so a clean exit(0) would stay
        # down; exit non-zero to make systemd bring the bot back.
        _exit()


def restart(bot: Any, *, delay: float = 0.5) -> asyncio.Task[Any]:
    """Close the bot after `delay` seconds and exit so systemd starts it again."""
    return keep(_shut_down(bot, delay))
