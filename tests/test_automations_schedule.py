"""The "On a schedule" event (owner decision 2026-12-03: it replaces /schedule)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from cogs.automations import Automations
from test_automations_discord import setup_server
from utils.automations import model, schedule, store

UTC = timezone.utc
THU = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)  # a Thursday morning


def at(*parts):
    return datetime(*parts, tzinfo=UTC)


@pytest.mark.parametrize("options, after, expected", [
    ({"every": "minutes", "minutes": 30}, THU, THU + timedelta(minutes=30)),
    ({"every": "minutes", "minutes": 1}, THU, THU + timedelta(minutes=10)),                  # never more often than every 10 minutes
    ({"every": "daily", "at": "09:30"}, THU, at(2026, 12, 3, 9, 30)),
    ({"every": "daily", "at": "07:00"}, THU, at(2026, 12, 4, 7, 0)),                         # already past today
    ({"every": "daily", "at": "09:00"}, at(2026, 12, 3, 9, 0), at(2026, 12, 4, 9, 0)),       # strictly after
    ({"every": "daily", "at": "09:00", "timezone": "America/New_York"}, THU, at(2026, 12, 3, 14, 0)),
    ({"every": "weekly", "at": "09:00", "days": ["mon", "fri"]}, THU, at(2026, 12, 4, 9, 0)),
    ({"every": "weekly", "at": "07:00", "days": ["thu"]}, THU, at(2026, 12, 10, 7, 0)),
    ({"every": "monthly", "at": "12:00", "day": 31}, at(2027, 2, 1, 0, 0), at(2027, 2, 28, 12, 0)),  # the month's last day
    ({"every": "once", "at": "10:00", "date": "2026-12-25"}, THU, at(2026, 12, 25, 10, 0)),
    ({"every": "once", "at": "10:00", "date": "2026-01-01"}, THU, None),                     # passed
])
def test_next_run(options, after, expected):
    assert schedule.next_run(options, after) == expected


def test_daylight_saving_keeps_the_local_time():
    options = {"every": "daily", "at": "09:00", "timezone": "Europe/Lisbon"}
    runs = schedule.upcoming(options, at(2027, 3, 26, 12, 0), 2)  # the clocks go forward on the 28th
    assert [r.astimezone(UTC).hour for r in runs] == [9, 8]  # 09:00 local on both sides of the change


def test_a_schedule_that_cant_run_is_refused():
    base = {"trigger": {"type": "schedule", "options": {}}, "steps": [{"type": "send_message", "options": {"channel": "70", "content": "x"}}]}
    for options, where in (({"every": "daily", "at": "25:00"}, "trigger.at"), ({"every": "weekly", "at": "09:00"}, "trigger.days"),
                           ({"every": "once", "at": "09:00", "date": "2027-02-30"}, "trigger.date"), ({"every": "minutes", "minutes": 5}, "trigger.minutes")):
        with pytest.raises(model.RuleError) as caught:
            model.validate_rule({**base, "trigger": {"type": "schedule", "options": options}})
        assert caught.value.where == where, options
    reply = {**base, "steps": [{"type": "reply", "options": {"content": "x"}}]}
    with pytest.raises(model.RuleError):  # a schedule has no message to reply to
        model.validate_rule(reply)
    cleaned = model.validate_rule({**base, "trigger": {"type": "schedule", "options": {"every": "weekly", "at": "18:00", "days": ["fri"]}}})
    assert model.summary(cleaned).startswith("On a schedule (every Fri at 18:00 UTC)")


def test_the_scheduler_runs_due_automations_once_and_counts_from_now(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    rule = {"trigger": {"type": "schedule", "options": {"every": "minutes", "minutes": 60}},
            "steps": [{"type": "send_message", "options": {"channel": "70", "content": "Hourly in {server}"}}]}
    saved = store.save(storage, guild.id, "Hourly", rule, mod.id)
    assert asyncio.run(cog.run_schedules(THU)) == 0  # first it learns when to run
    assert store.schedule_states(storage)[saved["id"]]["next_at"] == THU + timedelta(hours=1)
    assert asyncio.run(cog.run_schedules(THU + timedelta(minutes=59))) == 0
    late = THU + timedelta(hours=5)  # the bot was down for four runs
    assert asyncio.run(cog.run_schedules(late)) == 1 and [c for c, _, _ in channel.sent] == ["Hourly in Server"]
    state = store.schedule_states(storage)[saved["id"]]
    assert state["next_at"] == late + timedelta(hours=1) and state["last_at"] == late
    assert asyncio.run(cog.run_schedules(late + timedelta(minutes=1))) == 0
    runs = store.runs(storage, guild.id, saved["id"])
    assert runs[0]["status"] == "ok" and runs[0]["trigger"].startswith("When the schedule fires: every hour")


def test_a_one_off_runs_once_and_switching_back_on_skips_missed_runs(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    once = store.save(storage, guild.id, "Once", {"trigger": {"type": "schedule", "options": {"every": "once", "at": "09:00", "date": "2026-12-03"}},
                                                "steps": [{"type": "send_message", "options": {"channel": "70", "content": "once"}}]}, mod.id)
    daily = store.save(storage, guild.id, "Daily", {"trigger": {"type": "schedule", "options": {"every": "daily", "at": "09:00"}},
                                                  "steps": [{"type": "send_message", "options": {"channel": "70", "content": "daily"}}]}, mod.id)
    asyncio.run(cog.run_schedules(THU))
    asyncio.run(cog.run_schedules(at(2026, 12, 3, 9, 0)))
    assert sorted(c for c, _, _ in channel.sent) == ["daily", "once"]
    assert store.schedule_states(storage)[once["id"]]["done"]
    store.set_enabled(storage, guild.id, daily["id"], False)
    asyncio.run(cog.run_schedules(at(2026, 12, 6, 9, 0)))   # off: nothing runs
    store.set_enabled(storage, guild.id, daily["id"], True)
    assert asyncio.run(cog.run_schedules(at(2026, 12, 6, 9, 30))) == 0  # back on: the next time counts from now
    assert store.schedule_states(storage)[daily["id"]]["next_at"] == at(2026, 12, 7, 9, 0)
    assert len(channel.sent) == 2
