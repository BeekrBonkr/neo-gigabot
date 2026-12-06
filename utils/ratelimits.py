"""Discord's long rate limits, said in words.

discord.py raises discord.RateLimited (not an HTTPException) when Discord asks
the bot to wait longer than max_ratelimit_timeout (main.py). Creating channels
is the usual one: Discord allows only a few new channels per server in a while,
and then may ask for hours. These helpers turn that into a short warning in the
log and a sentence a server member can read.
"""

from __future__ import annotations

import time

import discord


def is_long_wait(exc: BaseException) -> bool:
    return isinstance(exc, discord.RateLimited)


def retry_after(exc: BaseException) -> float:
    return float(getattr(exc, "retry_after", 0) or 0)


def rough_wait(seconds: float) -> str:
    """'about 14 hours', 'about 20 minutes', 'a minute or so'."""
    seconds = max(0, int(seconds))
    if seconds >= 5400:
        return f"about {round(seconds / 3600)} hours"
    if seconds >= 3000:
        return "about an hour"
    if seconds >= 90:
        return f"about {round(seconds / 60)} minutes"
    return "a minute or so"


def when_text(seconds: float, upper: bool = True) -> str:
    """When it should work again: 'within about 14 hours (by <t:...:t>)'. discord.py keeps its own copy of the
    limit, which can outlast Discord's, so by default this is said as an upper bound."""
    if upper:
        return f"within {rough_wait(seconds)} (by <t:{int(time.time() + seconds)}:t>), maybe sooner"
    return f"in {rough_wait(seconds)} (<t:{int(time.time() + seconds)}:t>)"


def channel_limit_text(exc: BaseException) -> str:
    """For people: why a channel could not be made, and when it should work again."""
    return ("Discord is limiting how many channels the bot can make in this server right now. "
            f"It should work again {when_text(retry_after(exc))}.")
