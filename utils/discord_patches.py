"""Fixes for discord.py behavior that hurts the bot. Applied once at startup (main.py).

Rate limit buckets with a long window (found 2026-12-06): Discord's bucket for
creating channels in a server allows several creates per window, but the
window is many hours long, so its X-RateLimit-Reset-After is huge even while
X-RateLimit-Remaining is above zero. discord.py 2.7's RateLimit.acquire raises
RateLimited before sending whenever the bucket's reset is further away than
max_ratelimit_timeout, without looking at `remaining`. So after one channel
create, the bot refused every further create for the rest of the window
without Discord ever being asked (no 429 was logged), and only a restart, which
forgets the bucket, let it make another. With this patch the early refusal only
happens when the bucket really is used up; a real 429 is still raised as
RateLimited by discord.py when Discord asks for a long wait.

A used-up long bucket is also remembered (audit 5, F-244): discord.py's
_refresh resets a bucket it won't sleep on (remaining back to the limit,
expiry forgotten), so every further request went to Discord as a real 429.
Now such a bucket keeps remaining = 0 and its expiry, and acquire refuses
locally until the window ends.
"""

from __future__ import annotations

import logging

import discord
from discord import http
from discord.errors import RateLimited

LOGGER = logging.getLogger(__name__)
_applied = False

# What the patch reads and calls on discord.py's Ratelimit. They are private, and Ratelimit uses
# __slots__: a renamed field would make every Discord request fail while the bot looks healthy,
# so a discord.py without all of them is left unpatched, with an error for the owner (audit 5, F-268).
NEEDED_FIELDS = ("remaining", "expires", "_last_request", "_max_ratelimit_timeout", "_loop", "_pending_requests")
NEEDED_METHODS = ("acquire", "_refresh", "_wake", "is_expired", "reset")
TESTED_VERSIONS = ("2.7.",)


def fits(ratelimit: type | None = None) -> bool:
    """Whether this discord.py's Ratelimit has everything the patch uses."""
    ratelimit = ratelimit or http.Ratelimit
    slots = set(getattr(ratelimit, "__slots__", ()))
    return all(name in slots for name in NEEDED_FIELDS) and all(callable(getattr(ratelimit, name, None)) for name in NEEDED_METHODS)


def apply() -> None:
    global _applied
    if _applied:
        return
    if not fits():
        LOGGER.error("discord.py %s changed the rate limit internals the bot patches; it runs without the long-bucket fix",
                     discord.__version__)
        return
    if not discord.__version__.startswith(TESTED_VERSIONS):
        LOGGER.warning("The rate limit patch was written for discord.py 2.7; this is %s", discord.__version__)
    original = http.Ratelimit.acquire

    async def acquire(self) -> None:
        self._last_request = self._loop.time()
        if self.is_expired():
            self.reset()
        if self.remaining > 0:
            # Requests are left in this window: go ahead, however far away the window's end is.
            limit, self._max_ratelimit_timeout = self._max_ratelimit_timeout, None
            try:
                await original(self)
            finally:
                self._max_ratelimit_timeout = limit
            return
        await original(self)

    original_refresh = http.Ratelimit._refresh

    async def _refresh(self) -> None:
        left = self.expires - self._loop.time() if self.expires is not None else 0.0  # what is really left, not the first answer
        if self._max_ratelimit_timeout and left > self._max_ratelimit_timeout and self.remaining <= 0:
            # used up for longer than the bot will wait: keep it that way until it expires
            self._wake(max(1, len(self._pending_requests)), exception=RateLimited(left))
            return
        await original_refresh(self)

    http.Ratelimit.acquire = acquire
    http.Ratelimit._refresh = _refresh
    _applied = True


__all__ = ["apply", "RateLimited"]
