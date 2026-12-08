"""/schedule became the "On a schedule" automation event (owner decision
2026-12-03): what was still scheduled moves into automations at start-up."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

from cogs.schedules import Schedules
from utils import schedules as old
from utils.automations import graph, migrate_schedules, store

FIRST = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2)


def add(storage, action="message", content="hi", interval=0, guild=1, pings=False, **options):
    return old.add(storage, guild, 70, content, FIRST, interval, 5, action=action, options=options or None, pings=pings)


def test_each_scheduled_action_becomes_an_automation_that_does_the_same(storage):
    message = add(storage, content="@everyone daily news", interval=1440, pings=True)
    lock = add(storage, action="lock", content="Closing for the night", interval=10080)
    role = add(storage, action="role_add", content="", role_id=3, user_id=20)
    purge = add(storage, action="purge", content="", interval=90, count=400)
    made = migrate_schedules.migrate(storage)
    assert len(made) == 4 and old.list_for_guild(storage, 1) == []
    by_name = {a["name"]: a for a in store.list_for_guild(storage, 1)}
    news = by_name[f"Scheduled #{message['id']}: Post a message"]
    assert news["active"] and news["updated_by"] == 5
    assert news["rule"]["trigger"]["options"] == {**news["rule"]["trigger"]["options"], "every": "daily", "at": f"{FIRST:%H:%M}"}
    send = graph.flow_order(news["rule"])[0]
    assert send["options"]["content"] == "@everyone daily news" and send["options"]["ping_roles"] is True and send["options"]["channel"] == "70"
    night = by_name[f"Scheduled #{lock['id']}: Lock a channel"]
    assert night["rule"]["trigger"]["options"]["days"] == [migrate_schedules.WEEKDAYS[FIRST.weekday()]]
    assert [s["type"] for s in graph.flow_order(night["rule"])] == ["send_message", "lock"]  # the note before the lock, as before
    give = by_name[f"Scheduled #{role['id']}: Give a role"]
    assert give["rule"]["trigger"]["options"]["every"] == "once"
    assert {"from": "f1", "port": "out", "to": "s1", "toPort": "@member"} in give["rule"]["links"]
    clean = by_name[f"Scheduled #{purge['id']}: Clear recent messages"]
    assert clean["rule"]["trigger"]["options"]["minutes"] == 90 and graph.flow_order(clean["rule"])[0]["options"]["count"] == 100
    assert store.schedule_states(storage)[news["id"]]["next_at"] == FIRST  # it keeps its next run
    assert migrate_schedules.migrate(storage) == []


def test_moving_ignores_the_five_automation_limit_and_keeps_what_cant_move(storage):
    for n in range(5):
        store.save(storage, 1, f"A{n}", {"trigger": {"type": "member_join"}, "steps": [{"type": "add_role", "options": {"role": "3"}}]}, 5)
    fine = add(storage, content="ok")
    broken = add(storage, action="slowmode", content="", seconds=0)
    with store.connect(storage) as connection:  # a row made before channels were checked
        connection.execute("UPDATE scheduled_messages SET channel_id = 0 WHERE id = ?", (broken["id"],))
    made = migrate_schedules.migrate(storage)
    assert len(made) == 1 and len(store.list_for_guild(storage, 1)) == 6
    assert [e["id"] for e in old.list_for_guild(storage, 1)] == [broken["id"]]  # kept, and tried again next start
    assert fine


def test_the_schedule_commands_point_to_automations(storage):
    told = []

    async def respond(interaction, embed=None, ephemeral=False):
        told.append(embed)

    bot = NS(storage_path=storage, config=NS(website_url="https://site.test"),
             embeds=NS(respond=respond, info_embed=lambda title, text: (title, text)))
    cog = Schedules(bot)
    add(storage, content="moved at start")
    asyncio.run(cog.cog_load())
    assert old.list_for_guild(storage, 1) == [] and len(store.list_for_guild(storage, 1)) == 1
    asyncio.run(Schedules.schedule.callback(cog, NS(guild=NS(id=1))))  # one /schedule pointer since UX-109
    title, text = told[0]
    assert title == "Moved to Automations" and "When the schedule fires" in text and "/app/1/automations" in text


def test_a_scheduled_action_that_cannot_move_is_logged_as_an_error(storage, caplog, monkeypatch):
    import logging

    from utils import schedules as old
    from utils.automations import migrate_schedules, model

    old.add(storage, 1, 70, "hello", datetime.now(timezone.utc) + timedelta(hours=1), 1440, 5)

    def broken(*args, **kwargs):
        raise model.RuleError("broken")

    monkeypatch.setattr(migrate_schedules.store, "save", broken)
    with caplog.at_level(logging.WARNING):
        assert migrate_schedules.migrate(storage) == []
    assert any(record.levelno == logging.ERROR and "won't run" in record.getMessage() for record in caplog.records)
