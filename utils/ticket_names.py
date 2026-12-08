"""A ticket's status at the front of its thread or channel name, and renaming
it without running into Discord's limit of two name changes per channel every
ten minutes.

The status is stored with the response (utils/forms.py, ticket_state); the
name only shows it. Requests for the same channel are coalesced: one task per
channel waits for a free slot, then renames to whatever the status is by then,
so a busy ticket gets at most two renames per window and always ends on the
right name.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import Any, Callable

import discord

from utils import forms

log = logging.getLogger(__name__)

EMOJI = {forms.WAITING_ON_STAFF: "🔴", forms.WAITING_ON_THEM: "🟡", forms.SOLVED: "✅"}
LEGACY_PREFIX = "solved-"  # what a solved ticket's name started with before the emoji
RENAMES_PER_WINDOW, WINDOW_SECONDS = 2, 600.0


def strip_status(name: str) -> str:
    """The name without a status the bot put in front of it."""
    for emoji in EMOJI.values():
        if name.startswith(emoji):
            name = name[len(emoji):].lstrip(" -")
            break
    if name.startswith(LEGACY_PREFIX):
        name = name[len(LEGACY_PREFIX):]
    return name


def with_status(name: str, state: str, *, thread: bool) -> str:
    """The name with this status in front: "🔴 Help - robin" for a thread,
    "🔴-ticket-4" for a channel (whose names can't have spaces). A state with
    no emoji (closed, or none) leaves the bare name."""
    bare = strip_status(name)
    emoji = EMOJI.get(state)
    if not emoji:
        return bare[:100]
    return (emoji + (" " if thread else "-") + bare)[:100]


def is_thread(channel: Any) -> bool:
    return isinstance(channel, discord.Thread) or getattr(channel, "is_thread", False) is True


class Renamer:
    """Keeps ticket names in step with their status. `state_of(channel_id)`
    reads the current status each time, so the newest one always wins."""

    def __init__(self, state_of: Callable[[int], str | None], *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Any] = asyncio.sleep) -> None:
        self.state_of, self.clock, self.sleep = state_of, clock, sleep
        self.renames: dict[int, deque[float]] = {}  # channel -> when the bot renamed it, within the window
        self.tasks: dict[int, asyncio.Task[Any]] = {}
        self.channels: dict[int, Any] = {}  # channel -> the channel, while its task runs

    def request(self, channel: Any) -> None:
        """Bring this channel's name up to date, now or as soon as Discord allows."""
        self.prune()
        self.channels[channel.id] = channel
        if channel.id not in self.tasks:
            self.tasks[channel.id] = asyncio.get_running_loop().create_task(self._keep(channel.id))

    def wait_for(self, channel_id: int) -> float:
        """Seconds until this channel may be renamed again (0 if now)."""
        stamps = self.renames.get(channel_id)
        if not stamps:
            return 0.0
        now = self.clock()
        while stamps and now - stamps[0] >= WINDOW_SECONDS:
            stamps.popleft()
        if len(stamps) < RENAMES_PER_WINDOW:
            return 0.0
        return stamps[0] + WINDOW_SECONDS - now + 1.0

    def prune(self) -> None:
        """Forget the rename times that have left the window, and the channels
        that have none left, so closed tickets don't pile up for the life of the bot."""
        now = self.clock()
        for channel_id in list(self.renames):
            if channel_id in self.tasks:
                continue
            stamps = self.renames[channel_id]
            while stamps and now - stamps[0] >= WINDOW_SECONDS:
                stamps.popleft()
            if not stamps:
                del self.renames[channel_id]

    def forget(self, channel_id: int) -> None:
        """Drop everything kept about a channel whose ticket was closed."""
        task = self.tasks.pop(channel_id, None)
        if task is not None and not task.done():
            task.cancel()
        self.channels.pop(channel_id, None)
        self.renames.pop(channel_id, None)

    async def _keep(self, channel_id: int) -> None:
        try:
            await self._rename_until_right(channel_id)
        finally:
            # in the same step as finishing, so a request that comes after always starts a new task
            if self.tasks.get(channel_id) is asyncio.current_task():
                del self.tasks[channel_id]
            if channel_id not in self.tasks:
                self.channels.pop(channel_id, None)  # the next request hands it over again
            self.prune()

    async def _rename_until_right(self, channel_id: int) -> None:
        known: str | None = None  # the name the bot last gave it: the cache may not have caught up yet
        while True:
            channel = self.channels.get(channel_id)
            if channel is None:
                return  # forgotten: its ticket was closed
            state = self.state_of(channel_id)
            if state is None:
                return  # no longer a ticket
            current = known if known is not None else str(channel.name)
            wanted = with_status(current, state, thread=is_thread(channel))
            if wanted == current:
                return
            wait = self.wait_for(channel_id)
            if wait > 0:
                await self.sleep(wait)
                continue  # the status may have changed while waiting
            self.renames.setdefault(channel_id, deque()).append(self.clock())
            try:
                await channel.edit(name=wanted, reason="Ticket status")
            except discord.NotFound:
                return
            except discord.RateLimited as exc:
                # Discord's own count (a rename before a restart, by hand, by an automation): not an
                # HTTPException, so it is waited out here and tried again (audit 5, F-243)
                stamps = self.renames.get(channel_id)
                if stamps:
                    stamps.pop()  # refused, so it didn't count
                log.info("Ticket channel %s can be renamed again in %.0fs", channel_id, exc.retry_after)
                await self.sleep(float(exc.retry_after) + 1.0)
                continue
            except discord.HTTPException as exc:
                log.info("Could not rename ticket channel %s: %s", channel_id, exc)
                return
            known = wanted

    async def settle(self) -> None:
        """Wait until every pending rename is done (for tests and shutdown)."""
        while self.tasks:
            await asyncio.gather(*list(self.tasks.values()), return_exceptions=True)
