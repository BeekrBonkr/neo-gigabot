"""F-62: DEBUG set at run time turns back to INFO, and discord.py's gateway and HTTP loggers stay at INFO."""

from __future__ import annotations

import asyncio
import logging

import pytest

from utils import loglevel


@pytest.fixture(autouse=True)
def _restore_levels():
    root = logging.getLogger()
    before = root.level
    yield
    root.setLevel(before)
    for name in loglevel.NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.NOTSET)


def test_debug_keeps_the_gateway_quiet_and_turns_back_to_info():
    async def run():
        loglevel.set_level("INFO")
        assert loglevel.set_level("DEBUG", debug_seconds=0.05) == "INFO"
        assert logging.getLogger().level == logging.DEBUG
        assert all(logging.getLogger(name).getEffectiveLevel() == logging.INFO for name in loglevel.NOISY_LOGGERS)
        assert logging.getLogger("cogs.music").getEffectiveLevel() == logging.DEBUG
        await asyncio.sleep(0.1)
        assert logging.getLogger().level == logging.INFO
        assert all(logging.getLogger(name).level == logging.NOTSET for name in loglevel.NOISY_LOGGERS)

    asyncio.run(run())


def test_choosing_another_level_cancels_the_return_to_info():
    async def run():
        loglevel.set_level("DEBUG", debug_seconds=0.05)
        loglevel.set_level("WARNING")
        await asyncio.sleep(0.1)
        assert logging.getLogger().level == logging.WARNING

    asyncio.run(run())
