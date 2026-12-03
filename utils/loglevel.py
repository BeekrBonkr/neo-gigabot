"""Changing the log level while the bot runs (/owner loglevel and the panel).

DEBUG is for a short look: it turns back to INFO after DEBUG_MINUTES, and
discord.py's gateway and HTTP loggers stay at INFO meanwhile, because at DEBUG
they write every gateway event and request body (message text included) to
the journal.
"""

from __future__ import annotations

import asyncio
import logging

DEBUG_MINUTES = 30
NOISY_LOGGERS = ("discord.gateway", "discord.http")

_revert: asyncio.TimerHandle | None = None


def _quiet_noisy(quiet: bool) -> None:
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.INFO if quiet else logging.NOTSET)


def _back_to_info() -> None:
    global _revert
    _revert = None
    logging.getLogger().setLevel(logging.INFO)
    _quiet_noisy(False)
    logging.getLogger(__name__).info("Log level turned back to INFO after %s minutes of DEBUG", DEBUG_MINUTES)


def set_level(level: str, *, debug_seconds: float = DEBUG_MINUTES * 60) -> str:
    """Set the root logger's level and return the previous one. DEBUG
    schedules the return to INFO; any other level cancels it."""
    global _revert
    root = logging.getLogger()
    previous = logging.getLevelName(root.getEffectiveLevel())
    if _revert is not None:
        _revert.cancel()
        _revert = None
    root.setLevel(level)
    if level == "DEBUG":
        _quiet_noisy(True)
        _revert = asyncio.get_running_loop().call_later(debug_seconds, _back_to_info)
    else:
        _quiet_noisy(False)
    return previous
