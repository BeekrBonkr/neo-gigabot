"""Drafts (owner decision 2026-12-03): unfinished automations can be saved, a
draft never changes the version that runs, and only a finished, published
automation can be switched on."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from test_automations_bridge import GUILD, MANAGER, SAM, WELCOME, run
from test_automations_engine import rule, steps
from utils.automations import store


def send(text):
    return {"type": "send_message", "options": {"content": text}}


UNFINISHED = {"v": 2, "trigger": {"type": "member_join", "options": {}},
              "nodes": [{"id": "a", "type": "add_role", "options": {}}], "links": [{"from": "trigger", "port": "next", "to": "a", "toPort": "in"}]}


def test_a_new_draft_is_kept_switched_off_and_cannot_be_switched_on(storage):
    saved = store.save_draft(storage, 1, "Half done", UNFINISHED, 5)
    assert not saved["published"] and not saved["enabled"] and saved["draft"]["nodes"][0]["id"] == "a"
    assert store.listening(storage, 1, "member_join") == []
    with pytest.raises(store.AutomationError, match="still a draft"):
        store.set_enabled(storage, 1, saved["id"], True)
    with pytest.raises(store.AutomationError, match="never published"):
        store.discard_draft(storage, 1, saved["id"])


def test_a_draft_of_a_running_automation_leaves_what_runs_alone(storage):
    live = store.save(storage, 1, "Greeter", rule(steps=[send("hello")]), 5)
    store.add_pending(storage, live, datetime(2030, 1, 1, tzinfo=timezone.utc), {"v": 2, "at": None, "stack": []}, {})
    drafted = store.save_draft(storage, 1, "Greeter", rule(steps=[send("hello"), send("and more")]), 6, live["id"], expected_version=live["version"])
    assert [s["options"]["content"] for s in steps(drafted["rule"])] == ["hello"]       # still runs the old one
    assert [s["options"]["content"] for s in steps(drafted["draft"])] == ["hello", "and more"]
    assert drafted["updated_by"] == 5 and drafted["active"] and store.pending_count(storage, 1) == {live["id"]: 1}
    assert drafted["version"] != live["version"] or drafted["draft_updated_at"]
    with pytest.raises(store.AutomationConflict):
        store.save_draft(storage, 1, "Greeter", rule(), 6, live["id"], expected_version="2000-01-01 00:00:00")
    back = store.discard_draft(storage, 1, live["id"])
    assert back["draft"] is None and back["published"]


def test_publishing_replaces_what_runs_and_clears_the_draft(storage):
    saved = store.save_draft(storage, 1, "Later", rule(steps=[send("x")]), 5)
    published = store.save(storage, 1, "Later", saved["draft"], 5, saved["id"])
    assert published["published"] and published["draft"] is None
    assert store.set_enabled(storage, 1, saved["id"], True)["active"]


def test_an_automation_whose_rule_broke_cannot_be_switched_back_on(storage):
    saved = store.save(storage, 1, "Fine", rule(steps=[send("x")]), 5)
    store.set_enabled(storage, 1, saved["id"], False)
    with store.connect(storage) as connection:  # e.g. a step type the bot no longer has
        connection.execute("UPDATE automations SET rule = ? WHERE id = ?",
                           ('{"v": 2, "trigger": {"type": "member_join", "options": {}}, "nodes": [], "links": []}', saved["id"]))
    with pytest.raises(store.AutomationError, match="isn't finished"):
        store.set_enabled(storage, 1, saved["id"], True)


def test_drafts_through_the_website(storage):
    async def scenario(w, get, post):
        status, reply = await post(user_id=SAM, action="draft", name="Nope", rule=UNFINISHED)
        assert status == 403
        status, reply = await post(user_id=MANAGER, action="draft", name="Roles", rule=UNFINISHED)
        assert status == 200 and reply["published"] is False and any(p["node"] == "a" and p["level"] == "error" for p in reply["problems"])
        draft_id = reply["id"]
        status, reply = await post(user_id=MANAGER, action="toggle", id=draft_id, enabled=True)
        assert status == 409 and "draft" in reply["error"]
        status, detail = await get(f"/v1/guilds/{GUILD}/automations/{draft_id}", user_id=MANAGER)
        view = detail["automation"]
        assert view["published"] is False and view["draft"]["nodes"][0]["id"] == "a" and view["unfinished"]
        assert any(p["field"] == "role" for p in view["problems"])
        # finishing it and publishing
        status, reply = await post(user_id=MANAGER, action="save", id=draft_id, name="Roles", rule=WELCOME, version=view["version"])
        assert status == 200 and reply["detail"].startswith("Published")
        status, detail = await get(f"/v1/guilds/{GUILD}/automations/{draft_id}", user_id=MANAGER)
        assert detail["automation"]["published"] and detail["automation"]["draft"] is None and detail["automation"]["unfinished"] is None
        # a draft on top of it, then going back
        status, reply = await post(user_id=MANAGER, action="draft", id=draft_id, name="Roles", rule=UNFINISHED, version=detail["automation"]["version"])
        assert status == 200
        status, reply = await post(user_id=MANAGER, action="discard_draft", id=draft_id)
        assert status == 200 and store.get(w.storage, GUILD, draft_id)["draft"] is None

    run(storage, scenario)
