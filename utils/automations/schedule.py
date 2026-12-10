"""The "On a schedule" event: when it runs next.

Options (the trigger's fields): every = minutes | daily | weekly | monthly | once,
minutes (at least 10), at ("HH:MM", for daily, weekly, monthly and once), days
(weekly), day (monthly; past the month's end it runs on its last day), date
("YYYY-MM-DD", for once) and timezone. The automations cog keeps each
automation's next run time; one missed while the bot was down runs once."""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from utils.automations.model import RuleError

KINDS = ("minutes", "daily", "weekly", "monthly", "once")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MIN_MINUTES = 10
MAX_MINUTES = 31 * 24 * 60
_CLOCK = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def check(options: dict[str, Any], where: str = "trigger") -> None:
    """Raises RuleError for a schedule that can't run."""
    kind = options.get("every") or "daily"
    if kind not in KINDS:
        raise RuleError("Choose how often it runs.", where=f"{where}.every")
    if kind == "minutes":
        minutes = int(options.get("minutes") or 0)
        if not MIN_MINUTES <= minutes <= MAX_MINUTES:
            raise RuleError(f"Every: give a number of minutes from {MIN_MINUTES} to {MAX_MINUTES}.", where=f"{where}.minutes")
        return
    if not _CLOCK.match(str(options.get("at") or "")):
        raise RuleError("At: give a time like 09:30 (24-hour clock).", where=f"{where}.at")
    if kind == "weekly" and not options.get("days"):
        raise RuleError("Choose at least one day.", where=f"{where}.days")
    if kind == "once":
        text = str(options.get("date") or "")
        try:
            if not _DATE.match(text):
                raise ValueError
            date.fromisoformat(text)
        except ValueError:
            raise RuleError("Date: give a date like 2027-01-31.", where=f"{where}.date") from None


def _zone(options: dict[str, Any]) -> ZoneInfo:
    try:
        return ZoneInfo(options.get("timezone") or "UTC")
    except Exception:  # noqa: BLE001 - checked when saving
        return ZoneInfo("UTC")


def _clock(options: dict[str, Any]) -> tuple[int, int]:
    found = _CLOCK.match(str(options.get("at") or "09:00")) or _CLOCK.match("09:00")
    return int(found.group(1)), int(found.group(2))


def _at(day: date, hour: int, minute: int, zone: ZoneInfo) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)


def next_run(options: dict[str, Any], after: datetime) -> datetime | None:
    """The first run strictly after `after` (aware, any zone), in UTC; None
    when a one-off schedule has passed."""
    kind = options.get("every") or "daily"
    after = after.astimezone(timezone.utc)
    if kind == "minutes":
        return after + timedelta(minutes=max(MIN_MINUTES, int(options.get("minutes") or 60)))
    zone = _zone(options)
    hour, minute = _clock(options)
    local = after.astimezone(zone)
    if kind == "once":
        try:
            when = _at(date.fromisoformat(str(options.get("date"))), hour, minute, zone)
        except ValueError:
            return None
        return when.astimezone(timezone.utc) if when > after else None
    for offset in range(0, 400):
        day = local.date() + timedelta(days=offset)
        if kind == "weekly" and WEEKDAYS[day.weekday()] not in (options.get("days") or WEEKDAYS):
            continue
        if kind == "monthly":
            wanted = min(int(options.get("day") or 1), calendar.monthrange(day.year, day.month)[1])
            if day.day != wanted:
                continue
        when = _at(day, hour, minute, zone)
        if when > after:
            return when.astimezone(timezone.utc)
    return None


def upcoming(options: dict[str, Any], after: datetime, count: int = 3) -> list[datetime]:
    """The next few run times, for the editor."""
    found, moment = [], after
    for _ in range(count):
        moment = next_run(options, moment)
        if moment is None:
            break
        found.append(moment)
    return found


def describe(options: dict[str, Any]) -> str:
    kind = options.get("every") or "daily"
    zone = options.get("timezone") or "UTC"
    at = options.get("at") or "09:00"
    if kind == "minutes":
        minutes = int(options.get("minutes") or 60)
        for size, unit in ((1440, "day"), (60, "hour")):
            if minutes % size == 0:
                count = minutes // size
                return f"every {unit}" if count == 1 else f"every {count} {unit}s"
        return f"every {minutes} minutes"
    if kind == "daily":
        return f"every day at {at} {zone}"
    if kind == "weekly":
        days = options.get("days") or list(WEEKDAYS)
        return f"every {', '.join(d.capitalize() for d in days)} at {at} {zone}"
    if kind == "monthly":
        return f"on day {int(options.get('day') or 1)} of every month at {at} {zone}"
    return f"once, on {options.get('date')} at {at} {zone}"
