"""Audit 3: reliability, errors and logging (node editor v2 on Beta).

Tests marked xfail(strict=True) show a finding that is still open; the rest
pin fixes and behavior that a server owner or the bot owner relies on.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord
import pytest

from cogs.automations import Automations, build_event
from test_automations_discord import setup_server
from utils.automations import flow, store
from utils.automations.engine import StepError
from utils.db import connect
from utils.settings import update_guild_settings

UTC = timezone.utc
THU = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)


def hourly(content, channel="70"):
    return {"trigger": {"type": "schedule", "options": {"every": "minutes", "minutes": 60}},
            "steps": [{"type": "send_message", "options": {"channel": channel, "content": content}}]}


def two_servers(storage):
    """Two servers sharing one bot and one automations cog."""
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    _bot2, guild2, channel2, mod2, _sam2, _low2, _high2 = setup_server(storage)
    guild2.id = 4343
    update_guild_settings(storage, guild2.id, {"automations_enabled": True})
    servers = {guild.id: guild, guild2.id: guild2}
    bot.get_guild = servers.get
    return bot, (guild, channel, mod), (guild2, channel2, mod2)


# ---------- REL-1: the schedule loop runs every server's automations one after another ----------

def test_a_stuck_scheduled_run_does_not_hold_up_other_servers(storage):
    bot, (guild, channel, mod), (guild2, channel2, mod2) = two_servers(storage)
    cog = Automations(bot)
    store.save(storage, guild.id, "Slow", hourly("slow"), mod.id)
    store.save(storage, guild2.id, "Other server", hourly("other"), mod2.id)

    async def stuck_send(*args, **kwargs):  # e.g. discord.py sleeping out a long 429 (no max_ratelimit_timeout is set)
        await asyncio.Event().wait()

    channel.send = stuck_send

    async def go():
        await cog.run_schedules(THU)  # learns the next times
        try:
            await asyncio.wait_for(cog.run_schedules(THU + timedelta(minutes=61)), timeout=1.0)
        except asyncio.TimeoutError:
            pass
        await asyncio.sleep(0)

    asyncio.run(go())
    assert [content for content, _, _ in channel2.sent] == ["other"]


def test_one_scheduled_automation_that_raises_does_not_stop_the_rest(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    first = store.save(storage, guild.id, "Broken", hourly("broken"), mod.id)
    store.save(storage, guild.id, "Fine", hourly("fine"), mod.id)
    real_run = cog.engine.run

    async def run(automation, event, **kwargs):
        if automation["id"] == first["id"]:
            raise RuntimeError("a bug")
        return await real_run(automation, event, **kwargs)

    cog.engine.run = run
    asyncio.run(cog.run_schedules(THU))
    assert asyncio.run(cog.run_schedules(THU + timedelta(minutes=61))) == 1
    assert [content for content, _, _ in channel.sent] == ["fine"]
    # its next time was written before it ran, so a crash can't make it run twice
    assert store.schedule_states(storage)[first["id"]]["next_at"] == THU + timedelta(minutes=120)


# ---------- REL-2: topic edits are not counted against Discord's channel limit ----------

def _topic_setup(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    edits = []

    async def edit(**kwargs):
        edits.append(kwargs)
        if "name" in kwargs:
            channel.name = kwargs["name"]

    channel.topic, channel.edit = "old", edit
    channel.permissions_for = lambda member: discord.Permissions.all()  # the saver may edit this channel (checked at run time since 2026-12-08)
    cog = Automations(bot)
    event = build_event("message_sent", guild, member=sam, channel=channel)
    automation = {"id": 1, "name": "T", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}
    return cog, event, automation, edits


def test_renames_stop_at_two_per_ten_minutes(storage):
    cog, event, automation, edits = _topic_setup(storage)
    results = [asyncio.run(cog.executor.perform({"type": "rename_channel", "options": {"name": f"name-{n}"}}, event, automation, lambda t: t))
               for n in range(3)]
    assert len(edits) == 2 and results[2].startswith("Skipped")


def test_topic_edits_count_against_the_same_limit_as_renames(storage):
    cog, event, automation, edits = _topic_setup(storage)
    for n in range(3):
        asyncio.run(cog.executor.perform({"type": "set_topic", "options": {"topic": f"topic {n}"}}, event, automation, lambda t: t))
    assert len(edits) <= 2


# ---------- REL-3: tables added by node editor v2 are left behind when a server is forgotten ----------

def test_forgetting_a_server_removes_its_variables_and_schedule_state(storage):
    from utils import departures

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    saved = store.save(storage, guild.id, "Hourly", hourly("x"), mod.id)
    store.define_variable(storage, guild.id, "points", "member", "number", "0", mod.id)
    store.set_schedule(storage, saved["id"], THU)
    departures.delete_guild_data(storage, guild.id)
    with connect(storage) as connection:
        defs = connection.execute("SELECT COUNT(*) FROM automation_var_defs WHERE guild_id = ?", (guild.id,)).fetchone()[0]
        schedules = connection.execute("SELECT COUNT(*) FROM automation_schedule WHERE automation_id = ?", (saved["id"],)).fetchone()[0]
    assert (defs, schedules) == (0, 0)


def test_forgetting_a_server_removes_its_automations_values_and_waits(storage):
    from utils import departures

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    saved = store.save(storage, guild.id, "Hourly", hourly("x"), mod.id)
    store.set_value(storage, guild.id, sam.id, "points", "3")
    store.add_pending(storage, saved, THU, [], {})
    store.log_run(storage, saved, "ok", "x", {})
    departures.delete_guild_data(storage, guild.id)
    with connect(storage) as connection:
        for table in ("automations", "automation_vars", "automation_pending", "automation_runs"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table} WHERE guild_id = ?", (guild.id,)).fetchone()[0] == 0, table
    assert store.index(storage) == {}


# ---------- REL-4: per-member values are kept for members who left, up to a cap ----------

def test_per_member_values_outlive_the_member_and_the_cap_then_refuses_new_members(storage, monkeypatch):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    monkeypatch.setattr(store, "MAX_MEMBER_VALUES", 2)
    store.set_value(storage, guild.id, 501, "points", "1")  # members who have since left
    store.set_value(storage, guild.id, 502, "points", "1")
    store.set_value(storage, guild.id, 501, "points", "2")  # an existing value can still change
    with pytest.raises(store.AutomationError, match="too many values"):
        store.set_value(storage, guild.id, sam.id, "points", "1")


# ---------- REL-5: a bug in a Discord step is logged as a warning only ----------

def test_a_bug_inside_a_step_reaches_the_owner_error_alerts(storage, caplog):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    store.save(storage, guild.id, "Hello", {"trigger": {"type": "member_join"}, "steps": [
        {"type": "send_message", "options": {"channel": "70", "content": "hi"}}]}, mod.id)

    async def broken_send(*args, **kwargs):
        raise AttributeError("'NoneType' object has no attribute 'id'")

    channel.send = broken_send
    with caplog.at_level(logging.WARNING):
        results = asyncio.run(cog.engine.process(build_event("member_join", guild, member=sam)))
    assert results[0]["status"] == "failed"
    assert any(record.levelno >= logging.ERROR and record.exc_info for record in caplog.records)


def test_a_discord_refusal_is_in_the_run_log_and_told_once_a_day(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    update_guild_settings(storage, guild.id, {"logging_channel_id": 71})
    log_channel = NS(id=71, sent=[])

    async def log_send(*args, **kwargs):
        log_channel.sent.append(kwargs)

    log_channel.send = log_send
    guild.get_channel = lambda cid: {70: channel, 71: log_channel}.get(cid)
    cog = Automations(bot)
    saved = store.save(storage, guild.id, "Hello", {"trigger": {"type": "member_join"}, "steps": [
        {"type": "send_message", "options": {"channel": "70", "content": "hi"}}]}, mod.id)

    async def refused(*args, **kwargs):
        raise discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing Permissions")

    channel.send = refused
    for _ in range(3):
        cog.executor._own.clear()
        asyncio.run(cog.engine.process(build_event("member_join", guild, member=sam)))
    runs = store.runs(storage, guild.id, saved["id"])
    assert [r["status"] for r in runs] == ["failed"] * 3
    assert all(not s["ok"] for r in runs for s in r["detail"]["steps"])
    assert len(log_channel.sent) == 1  # the log channel hears it once; the run log has every time


# ---------- REL-6: the startup migration to node graphs ----------

def test_one_malformed_old_rule_does_not_stop_the_startup_migration(storage):
    from utils.automations import migrate_v2

    store.ensure_tables(storage)
    good = {"trigger": {"type": "member_join"}, "steps": [{"type": "send_message", "options": {"channel": "70", "content": "hi"}}]}
    bad = {"trigger": {"type": "member_join"}, "conditions": 5, "steps": []}
    with connect(storage) as connection:
        for name, rule in (("Bad", bad), ("Good", good)):
            connection.execute("INSERT INTO automations (guild_id, name, rule, created_by, updated_by) VALUES (4242, ?, ?, 10, 10)",
                               (name, json.dumps(rule)))
    changed = migrate_v2.migrate(storage)
    assert len(changed) == 1


def test_the_startup_migration_keeps_the_old_rule_and_runs_once(storage):
    from utils.automations import graph, migrate_v2

    store.ensure_tables(storage)
    old = {"trigger": {"type": "member_join"}, "steps": [{"type": "send_message", "options": {"channel": "70", "content": "hi"}}]}
    with connect(storage) as connection:
        connection.execute("INSERT INTO automations (guild_id, name, rule, created_by, updated_by) VALUES (4242, 'Old', ?, 10, 10)", (json.dumps(old),))
    first = migrate_v2.migrate(storage)
    assert len(first) == 1 and migrate_v2.migrate(storage) == []
    entry = store.get(storage, 4242, first[0])
    assert graph.is_v2(entry["rule"])
    kept = store.migration_done(storage, 4242, f"v2:{first[0]}")
    assert kept["detail"]["rule"] == old


# ---------- REL-7: wired channel and role values ----------

def test_a_wired_channel_with_unicode_digits_is_refused_as_empty():
    assert flow.for_field({"key": "channel", "kind": "channel"}, "²³") == ""


def test_a_wired_channel_takes_an_object_id_or_plain_digits():
    assert flow.for_field({"key": "channel", "kind": "channel"}, NS(id=70)) == "70"
    assert flow.for_field({"key": "role", "kind": "role"}, "<@&12>") == "12"
    assert flow.for_field({"key": "role", "kind": "role"}, "twelve") == ""


# ---------- workers, waits and restores ----------

def test_a_servers_worker_keeps_going_after_a_failure(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    store.save(storage, guild.id, "Hello", {"trigger": {"type": "member_join"}, "steps": [
        {"type": "send_message", "options": {"channel": "70", "content": "hi {member.name}"}}]}, mod.id)
    real_process, calls = cog.engine.process, []

    async def process(event):
        calls.append(event.type)
        if len(calls) == 1:
            raise RuntimeError("a bug")
        return await real_process(event)

    cog.engine.process = process

    async def go():
        cog.engine.dispatch(build_event("member_join", guild, member=sam))
        cog.engine.dispatch(build_event("member_join", guild, member=sam))
        for _ in range(50):
            await asyncio.sleep(0.01)
            if channel.sent:
                break
        cog.engine.stop()

    asyncio.run(go())
    assert len(calls) == 2 and channel.sent[0][0] == "hi sam"


def test_a_wait_that_fails_after_resuming_shows_in_the_run_log(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    saved = store.save(storage, guild.id, "Later", {"trigger": {"type": "member_join"}, "steps": [
        {"type": "wait", "options": {"seconds": 3600}},
        {"type": "send_message", "options": {"channel": "70", "content": "later"}}]}, mod.id)
    asyncio.run(cog.engine.process(build_event("member_join", guild, member=sam)))

    async def resume(automation, event, steps):
        raise RuntimeError("a bug")

    cog.engine.resume = resume
    later = datetime.now(UTC) + timedelta(hours=2)
    assert asyncio.run(cog.resume_due(later)) == 0
    runs = store.runs(storage, guild.id, saved["id"])
    assert runs[0]["status"] == "failed" and "after the wait" in runs[0]["detail"]["error"]
    assert store.due_pending(storage, later) == []


def test_a_restore_also_resets_the_automation_index(storage):
    from utils.db import backup_database, restore_database
    from utils.storage import clear_caches

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    store.save(storage, guild.id, "Before", {"trigger": {"type": "member_join"}, "steps": [
        {"type": "send_message", "options": {"channel": "70", "content": "hi"}}]}, mod.id)
    snapshot = backup_database(storage)
    store.save(storage, guild.id, "After", {"trigger": {"type": "member_join"}, "steps": [
        {"type": "send_message", "options": {"channel": "70", "content": "hi"}}]}, mod.id)
    assert len(store.listening(storage, guild.id, "member_join")) == 2
    restore_database(storage, snapshot.name)
    clear_caches()
    assert [a["name"] for a in store.listening(storage, guild.id, "member_join")] == ["Before"]


def test_the_run_log_keeps_only_the_newest_runs_per_automation(storage, monkeypatch):
    from utils.automations import model

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    saved = store.save(storage, guild.id, "Hello", {"trigger": {"type": "member_join"}, "steps": [
        {"type": "send_message", "options": {"channel": "70", "content": "hi"}}]}, mod.id)
    monkeypatch.setitem(model.LIMITS, "log_per_automation", 5)
    for n in range(12):
        store.log_run(storage, saved, "ok", f"run {n}", {})
    with connect(storage) as connection:
        kept = connection.execute("SELECT COUNT(*) FROM automation_runs WHERE automation_id = ?", (saved["id"],)).fetchone()[0]
    assert kept == 5


def test_a_step_error_never_leaks_a_python_exception_for_a_missing_channel(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    event = build_event("member_join", guild, member=sam)
    automation = {"id": 1, "name": "T", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}
    with pytest.raises(StepError, match="doesn't exist any more"):
        asyncio.run(cog.executor.perform({"type": "send_message", "options": {"channel": "71", "content": "x"}}, event, automation, lambda t: t))


def test_ticket_status_renames_and_automation_edits_share_one_count(storage):
    from collections import deque

    from utils import ticket_names

    cog, event, automation, edits = _topic_setup(storage)
    renamer = ticket_names.Renamer(lambda channel_id: None)
    renamer.renames[event.objects["channel"].id] = deque([renamer.clock(), renamer.clock()])  # two ticket renames just now
    cog.bot.get_cog = lambda name: NS(service=NS(renamer=renamer)) if name == "Forms" else None
    result = asyncio.run(cog.executor.perform({"type": "set_topic", "options": {"topic": "new"}}, event, automation, lambda t: t))
    assert edits == [] and result.startswith("Skipped")


def test_at_the_cap_the_oldest_values_of_members_who_left_make_room(storage, monkeypatch):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    monkeypatch.setattr(store, "MAX_MEMBER_VALUES", 2)
    store.set_value(storage, guild.id, 501, "points", "1")  # left the server
    store.set_value(storage, guild.id, mod.id, "points", "1")  # still here
    store.set_value(storage, guild.id, sam.id, "points", "1", present=lambda someone: guild.get_member(someone) is not None)
    with store.connect(storage) as connection:
        members = {row[0] for row in connection.execute("SELECT member_id FROM automation_vars WHERE guild_id = ?", (guild.id,))}
    assert members == {mod.id, sam.id}


def test_a_long_rate_limit_is_a_skipped_block_not_a_bug(storage, caplog):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    store.save(storage, guild.id, "Hello", {"trigger": {"type": "member_join"}, "steps": [
        {"type": "send_message", "options": {"channel": "70", "content": "hi"}}]}, mod.id)

    async def limited(*args, **kwargs):
        raise discord.RateLimited(600.0)

    channel.send = limited
    with caplog.at_level(logging.WARNING):
        results = asyncio.run(cog.engine.process(build_event("member_join", guild, member=sam)))
    assert results[0]["status"] == "failed" and "wait too long" in results[0]["detail"]["steps"][0]["result"]
    assert not any(record.levelno >= logging.ERROR for record in caplog.records)
