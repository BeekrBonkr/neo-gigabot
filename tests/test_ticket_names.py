"""A ticket's status in its name, and renaming within Discord's limit of two name changes per ten minutes."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import discord

from utils import forms
from utils.ticket_names import Renamer, strip_status, with_status


def test_the_status_goes_in_front_of_the_name_and_replaces_the_old_one():
    assert with_status("ticket-4", forms.WAITING_ON_STAFF, thread=False) == "🔴-ticket-4"
    assert with_status("🔴-ticket-4", forms.WAITING_ON_THEM, thread=False) == "🟡-ticket-4"
    assert with_status("🟡 Help - robin", forms.SOLVED, thread=True) == "✅ Help - robin"
    assert with_status("solved-ticket-4", forms.SOLVED, thread=False) == "✅-ticket-4"            # the old way of marking it
    assert with_status("✅-ticket-4", forms.CLOSED, thread=False) == "ticket-4" == strip_status("🔴-ticket-4")
    assert len(with_status("x" * 100, forms.SOLVED, thread=True)) == 100


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds
        await asyncio.sleep(0)


def channel(name="🔴-ticket-1"):
    room = NS(id=55, name=name, edits=[])

    async def edit(name, reason=None):
        room.edits.append((clock_now[0](), name))
        room.name = name

    room.edit = edit
    return room


clock_now = [None]


def test_a_busy_ticket_is_renamed_at_most_twice_in_ten_minutes_and_ends_on_the_right_name():
    clock = Clock()
    clock_now[0] = clock
    state = {"value": forms.WAITING_ON_STAFF}
    renamer = Renamer(lambda cid: state["value"], clock=clock, sleep=clock.sleep)
    room = channel()

    async def scenario():
        renamer.request(room)                                    # already right: nothing to do
        await renamer.settle()
        assert room.edits == []
        for value in (forms.WAITING_ON_THEM, forms.WAITING_ON_STAFF, forms.WAITING_ON_THEM, forms.WAITING_ON_STAFF, forms.WAITING_ON_THEM):
            state["value"] = value
            renamer.request(room)                                # five changes in a row, while the first rename is still going
            await asyncio.sleep(0)
        await renamer.settle()
        assert room.name == "🟡-ticket-1"
        times = [when for when, _name in room.edits]
        assert all(sum(1 for other in times if 0 <= when - other < 600) <= 2 for when in times)   # never three in one window
        state["value"] = forms.SOLVED
        renamer.request(room)
        await renamer.settle()
        assert room.name == "✅-ticket-1" and room.edits[-1][0] - room.edits[-3][0] >= 600
        state["value"] = None                                    # closed while waiting: left alone
        renamer.request(room)
        await renamer.settle()
        assert room.name == "✅-ticket-1"

    asyncio.run(scenario())


def test_a_deleted_or_refused_channel_stops_the_renames():
    clock = Clock()
    clock_now[0] = clock
    renamer = Renamer(lambda cid: forms.SOLVED, clock=clock, sleep=clock.sleep)
    room = channel()
    calls = []

    async def gone(name, reason=None):
        calls.append(name)
        raise discord.NotFound(NS(status=404, reason="x"), "Unknown Channel")

    room.edit = gone

    async def scenario():
        renamer.request(room)
        await renamer.settle()
        assert calls == ["✅-ticket-1"] and renamer.tasks == {}

    asyncio.run(scenario())
