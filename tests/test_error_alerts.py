"""F-104: errors outside slash commands reach the owner's panel alerts, one per kind per hour, with a count."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace as NS

from aiohttp.test_utils import TestClient, TestServer

from cogs.panel_bridge import PanelBridge
from utils import error_alerts
from utils.command_log import rotate_command_logs
from utils.error_alerts import ErrorAlerts

TOKEN = "t" * 40


def _logger(handler, name="cogs.schedules"):
    logger = logging.getLogger(f"test_error_alerts.{name}")
    logger.handlers = [handler]
    logger.propagate = False
    return logger


def _fail(logger, exc=RuntimeError("feed down")):
    try:
        raise exc
    except Exception:
        logger.exception("Scam feed sync failed")


def test_one_alert_per_kind_per_hour_with_a_count():
    now = [1000.0]
    handler = ErrorAlerts(clock=lambda: now[0])
    logger = _logger(handler)
    for _ in range(3):
        _fail(logger)
    taken = handler.take()
    assert len(taken) == 1 and taken[0]["count"] == 3 and "RuntimeError" in taken[0]["kind"]
    assert "feed down" in taken[0]["message"]

    now[0] += 60
    _fail(logger)
    _fail(logger)
    assert handler.take() == []  # inside the hour: held back, still counted
    now[0] += 3600
    taken = handler.take()
    assert len(taken) == 1 and taken[0]["count"] == 2
    assert handler.take() == []


def test_different_kinds_are_separate_and_warnings_do_not_count():
    handler = ErrorAlerts(clock=lambda: 0.0)
    logger = _logger(handler)
    _fail(logger, RuntimeError("a"))
    _fail(logger, KeyError("b"))
    logger.warning("only a warning")
    logger.error("no exception here")
    kinds = sorted(entry["kind"] for entry in handler.take())
    assert len(kinds) == 3 and any("KeyError" in kind for kind in kinds) and any("no exception here" in kind for kind in kinds)


def test_slash_command_errors_are_left_to_the_command_log():
    handler = ErrorAlerts(clock=lambda: 0.0)
    logger = _logger(handler)
    try:
        raise ValueError
    except ValueError:
        logger.exception("Unhandled app command error", extra={"alert": False})
    assert handler.take() == []


def test_a_listener_failure_is_logged_alerted_and_written_next_to_the_command_log(storage, monkeypatch):
    import main

    handler = ErrorAlerts(clock=lambda: 0.0)
    root = logging.getLogger("listener")
    root.addHandler(handler)
    bot = NS(storage_path=storage)
    try:
        try:
            raise KeyError("missing")
        except KeyError:
            asyncio.run(main.GigaBot.on_error(bot, "on_message"))
    finally:
        root.removeHandler(handler)
    taken = handler.take()
    assert [entry["kind"] for entry in taken] == ["listener.on_message: KeyError"]
    lines = list((storage / "logs").glob("events-*.log"))[0].read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and "event=on_message" in lines[0] and "error=KeyError" in lines[0]


def test_old_events_logs_rotate_with_the_command_logs(storage):
    logs = storage / "logs"
    logs.mkdir()
    (logs / "events-2000-01-01.log").write_text("x\n")
    (logs / "commands-2000-01-01.log").write_text("x\n")
    assert rotate_command_logs(storage) == 2


def test_the_bridge_hands_out_due_errors(storage, monkeypatch):
    handler = ErrorAlerts(clock=lambda: 0.0)
    monkeypatch.setattr(error_alerts, "HANDLER", handler)
    _fail(_logger(handler))
    cog = PanelBridge(NS(storage_path=storage, guilds=[], voice_clients=[], get_guild=lambda _id: None))
    cog._token = TOKEN

    async def run():
        async with TestClient(TestServer(cog.build_app())) as client:
            first = await (await client.post("/v1/errors/take", headers={"Authorization": f"Bearer {TOKEN}"}, json={})).json()
            second = await (await client.post("/v1/errors/take", headers={"Authorization": f"Bearer {TOKEN}"}, json={})).json()
            return first, second

    first, second = asyncio.run(run())
    assert len(first["errors"]) == 1 and first["errors"][0]["count"] == 1 and second["errors"] == []


def test_minors_related_alerts_go_out_at_once_each_on_its_own(storage):
    from utils import content_filter
    from utils.content_filter import Verdict

    now = [1000.0]
    handler = ErrorAlerts(clock=lambda: now[0])
    logger = logging.getLogger("content_filter.minor")
    logger.addHandler(handler)
    bot = NS(storage_path=storage, config=NS(owner_id=1), get_cog=lambda name: None)
    try:
        for user_id in (5, 6):
            asyncio.run(content_filter.handle_refusal(bot, Verdict(True, "minor", 0.85, 14.0), guild_id=10, channel_id=20,
                                                      user=NS(id=user_id), command="caption"))
        first = handler.take()
        assert [("user 5" in e["message"], "user 6" in e["message"]) for e in first] == [(True, False), (False, True)]
        now[0] += 60  # a third within the hour is not held back
        asyncio.run(content_filter.handle_refusal(bot, Verdict(True, "minor", 0.85, 14.0), guild_id=10, channel_id=20,
                                                  user=NS(id=7), command="caption"))
        assert [e["count"] for e in handler.take()] == [1] and handler.take() == []
    finally:
        logger.removeHandler(handler)
