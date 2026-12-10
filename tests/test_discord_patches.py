import asyncio

import pytest
from discord import http
from discord.errors import RateLimited

from utils import discord_patches


async def _acquire(remaining, reset_after):
    discord_patches.apply()
    bucket = http.Ratelimit(30.0)
    bucket.limit, bucket.remaining, bucket.reset_after = 5, remaining, reset_after
    bucket.expires = bucket._loop.time() + reset_after
    await bucket.acquire()
    return bucket


def test_a_long_window_with_requests_left_is_not_refused_early():
    bucket = asyncio.run(_acquire(4, 50000))      # discord.py 2.7 alone raises RateLimited(50000) here
    assert bucket.remaining == 3 and bucket._max_ratelimit_timeout == 30.0


def test_a_used_up_bucket_with_a_long_wait_is_still_refused():
    with pytest.raises(RateLimited):
        asyncio.run(_acquire(0, 50000))


def test_F_268_a_discord_py_without_the_fields_is_left_unpatched():
    """Audit 5, F-268: the patch checks the private Ratelimit fields it uses before touching anything."""
    from discord import http

    from utils import discord_patches

    assert discord_patches.fits(http.Ratelimit)

    class Renamed:
        __slots__ = ("remaining", "expires", "_loop")

        async def acquire(self): ...

    assert not discord_patches.fits(Renamed)
