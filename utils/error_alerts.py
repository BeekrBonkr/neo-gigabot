"""Errors outside slash commands, gathered for the owner's panel alerts.

A logging handler at ERROR and above counts each kind of error (the logger's
name plus the exception type, or the message when there is no exception). The
web panel collects them through the bridge (POST /v1/errors/take) and turns
each into an owner alert. A kind is handed out at most once per WINDOW
seconds, with the number of times it happened since it was last handed out,
so a loop failing every minute makes one alert an hour, not sixty.

A record logged with extra={"urgent": True} (the content filter's
minors-related refusals) skips that: each one is handed out on its own at the
next collection, with its full message.

Slash command failures are left out (log them with extra={"alert": False}):
the command log and the panel's "Command error spike" rule already cover them.

Listener failures are also written to a daily events log next to the command
log (storage/logs/events-YYYY-MM-DD.log), which the command log rotation
keeps to the same 30 days.
"""

from __future__ import annotations

import logging
import time
import traceback
from pathlib import Path
from typing import Any, Callable

WINDOW = 3600
MAX_KINDS = 200  # distinct kinds kept between collections; more are counted under one "other" kind
MAX_MESSAGE = 500
MAX_URGENT = 50  # urgent records kept between collections
EVENT_LOG_FORMAT = "events-%Y-%m-%d.log"


def _kind(record: logging.LogRecord) -> str:
    if record.exc_info and record.exc_info[0] is not None:
        return f"{record.name}: {record.exc_info[0].__name__}"
    return f"{record.name}: {str(record.msg)[:120]}"


def _message(record: logging.LogRecord) -> str:
    try:
        text = record.getMessage()
    except Exception:  # noqa: BLE001 - a bad format string still deserves an alert
        text = str(record.msg)
    if record.exc_info and record.exc_info[1] is not None:
        last = traceback.format_exception_only(record.exc_info[0], record.exc_info[1])[-1].strip()
        text = f"{text}\n{last}"
    return text[:MAX_MESSAGE]


class ErrorAlerts(logging.Handler):
    def __init__(self, *, window: int = WINDOW, clock: Callable[[], float] = time.time) -> None:
        super().__init__(level=logging.ERROR)
        self.window = window
        self.clock = clock
        self.kinds: dict[str, dict[str, Any]] = {}
        self.urgent: list[dict[str, Any]] = []
        # the last batch handed out, kept until the panel says it has it (audit 5, F-246)
        self.batch_id = 0
        self.unacked: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "alert", True) is False:
            return
        if getattr(record, "urgent", False):
            try:
                now = self.clock()
                self.urgent.append({"kind": _kind(record), "count": 1, "first": now, "last": now, "level": record.levelname,
                                    "message": _message(record), "urgent": True})
                del self.urgent[:-MAX_URGENT]
            except Exception:  # noqa: BLE001 - never let alerting break logging
                self.handleError(record)
            return
        try:
            kind = _kind(record)
            if kind not in self.kinds and len(self.kinds) >= MAX_KINDS:
                kind = "other: more kinds of error than can be listed"
            now = self.clock()
            entry = self.kinds.setdefault(kind, {"count": 0, "first": now, "reported": None})
            if entry["count"] == 0:
                entry["first"] = now
            entry["count"] += 1
            entry["last"] = now
            entry["level"] = record.levelname
            entry["message"] = _message(record)
        except Exception:  # noqa: BLE001 - never let alerting break logging
            self.handleError(record)

    def take(self) -> list[dict[str, Any]]:
        """The kinds due for an alert: seen since they were last handed out,
        and not handed out in the last `window` seconds. Each is marked as
        handed out, and its count starts again."""
        now = self.clock()
        due, self.urgent = self.urgent, []  # urgent ones each go out at once, outside the hourly batching
        for kind, entry in list(self.kinds.items()):
            if not entry["count"]:
                if entry["reported"] is not None and now - entry["reported"] >= self.window:
                    del self.kinds[kind]  # quiet for a whole window: forget it
                continue
            if entry["reported"] is not None and now - entry["reported"] < self.window:
                continue
            due.append({"kind": kind, "count": entry["count"], "first": entry["first"], "last": entry["last"],
                        "level": entry["level"], "message": entry["message"]})
            entry["count"], entry["reported"] = 0, now
        return due

    def take_batch(self, ack: int | None) -> dict[str, Any]:
        """take() with a two-step hand-over: the batch keeps an id, and until the
        caller sends that id back (`ack`, on its next call) the batch is handed
        out again with the new one, so an answer lost on the way loses nothing."""
        if ack is None or int(ack) != self.batch_id:
            kept = self.unacked
        else:
            kept = []
        self.unacked = (kept + self.take())[-200:]
        self.batch_id += 1
        return {"id": self.batch_id, "errors": list(self.unacked)}


HANDLER = ErrorAlerts()


def install(logger: logging.Logger | None = None) -> ErrorAlerts:
    """Attach the shared handler to the root logger (once)."""
    logger = logger or logging.getLogger()
    if HANDLER not in logger.handlers:
        logger.addHandler(HANDLER)
    return HANDLER


def record_event_error(storage_path: Path, event: str, error: BaseException | None) -> None:
    """One line in today's events log for a listener that raised."""
    from datetime import datetime, timezone

    from utils.command_log import _log_dir, one_line as _one_line

    moment = datetime.now(timezone.utc)
    name = type(error).__name__ if error is not None else "unknown"
    detail = _one_line(str(error))[:200] if error is not None else ""
    line = f"{moment:%Y-%m-%d %H:%M:%S} UTC | event={_one_line(event)} | status=ERROR | error={name}" + (f": {detail}" if detail else "")
    try:
        with (_log_dir(storage_path) / moment.strftime(EVENT_LOG_FORMAT)).open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass  # a logging failure must not raise from the error handler
