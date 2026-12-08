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

Each error is also kept on its own for the owner panel's Errors page (todo
board, 2026-12-08): where it came from (a listener, a background task or loop,
automations, music, a bridge route, or other), the server when the record names
one, the error type, the message, a trimmed traceback and the time. They go to
the panel in the same acknowledged batch as the alerts ("entries"), and at most
MAX_ENTRIES wait between collections.
"""

from __future__ import annotations

import logging
import re
import time
import traceback
from pathlib import Path
from typing import Any, Callable

WINDOW = 3600
MAX_KINDS = 200  # distinct kinds kept between collections; more are counted under one "other" kind
MAX_MESSAGE = 500
MAX_URGENT = 50  # urgent records kept between collections
EVENT_LOG_FORMAT = "events-%Y-%m-%d.log"
MAX_ENTRIES = 300  # single errors kept for the Errors page between collections (the oldest go first)
MAX_TRACEBACK = 4000  # characters of a traceback kept: its end, where the error is
SOURCES = ("listener", "task", "automations", "music", "bridge", "other")
_GUILD_IN_TEXT = re.compile(r"\bguild(?:_id)?[ =:]+(\d{17,20})\b", re.I)


def source_of(record: logging.LogRecord) -> str:
    """Where an error came from, for the Errors page: a record may say (extra={"source": ...}); otherwise its logger's
    name tells."""
    given = getattr(record, "source", None)
    if given in SOURCES:
        return given
    name = record.name or ""
    if name.startswith("listener."):
        return "listener"
    if name.startswith("discord.ext.tasks") or "background task" in str(record.msg).lower():
        return "task"
    if "automations" in name:
        return "automations"
    if "music" in name:
        return "music"
    if "panel_bridge" in name or name.endswith(".bridge"):
        return "bridge"
    return "other"


def _guild_of(record: logging.LogRecord, text: str) -> str:
    given = getattr(record, "guild_id", None)
    if given:
        return str(given)
    found = _GUILD_IN_TEXT.search(text)
    return found.group(1) if found else ""


def _entry(record: logging.LogRecord, now: float, seq: int) -> dict[str, Any]:
    try:
        text = record.getMessage()
    except Exception:  # noqa: BLE001
        text = str(record.msg)
    error, trace = "", ""
    if record.exc_info and record.exc_info[0] is not None:
        error = record.exc_info[0].__name__
        trace = "".join(traceback.format_exception(*record.exc_info))[-MAX_TRACEBACK:]
    return {"seq": seq, "ts": now, "source": source_of(record), "where": record.name, "guild_id": _guild_of(record, text),
            "error": error, "message": text[:MAX_MESSAGE], "traceback": trace, "level": record.levelname}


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
        # single errors for the Errors page: new ones, and the ones in the last batch until it is acknowledged
        self.entries: list[dict[str, Any]] = []
        self.unacked_entries: list[dict[str, Any]] = []
        self.seq = 0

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
            self.seq += 1
            self.entries.append(_entry(record, self.clock(), self.seq))
            del self.entries[:-MAX_ENTRIES]
        except Exception:  # noqa: BLE001 - never let the Errors page break logging
            self.handleError(record)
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
        missed = ack is None or int(ack) != self.batch_id
        self.unacked = ((self.unacked if missed else []) + self.take())[-200:]
        self.unacked_entries = ((self.unacked_entries if missed else []) + self.entries)[-MAX_ENTRIES:]
        self.entries = []
        self.batch_id += 1
        return {"id": self.batch_id, "errors": list(self.unacked), "entries": list(self.unacked_entries)}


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
