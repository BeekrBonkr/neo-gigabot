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
"""

from __future__ import annotations

import logging

from discord import http
from discord.errors import RateLimited

LOGGER = logging.getLogger(__name__)
_applied = False


def apply() -> None:
    global _applied
    if _applied:
        return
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

    http.Ratelimit.acquire = acquire
    _applied = True


__all__ = ["apply", "RateLimited"]
