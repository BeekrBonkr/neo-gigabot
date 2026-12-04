"""Audit 3: what the bot accepts from the website's automation editor
(utils/bridge_automations.py and utils/automations/store.py): who may do what,
other servers' IDs, versions and drafts, and drafts that are kept as sent."""

from __future__ import annotations

import sqlite3

import pytest
from aiohttp.test_utils import TestClient, TestServer

from test_automations_bridge import ADMIN, AUTH, GUILD, MANAGER, SAM, WELCOME, run
from utils.automations import store

OLD = "2026-01-01 00:00:00"

PURGE_BUTTON = {"trigger": {"type": "button_pressed", "options": {"label": "Clean up"}},
                "steps": [{"type": "purge", "options": {"channel": "10", "count": 5}}]}
PURGE_JOIN = {"trigger": {"type": "member_join"}, "steps": [{"type": "purge", "options": {"channel": "10", "count": 5}}]}


def backdate(storage, automation_id, updated_at=OLD, draft_updated_at=None):
    """Saves in one test land in the same second; move one back so versions differ."""
    with sqlite3.connect(storage / "settings.db") as connection:
        connection.execute("UPDATE automations SET updated_at = ?" + (", draft_updated_at = ?" if draft_updated_at is not None else "") + " WHERE id = ?",
                           (updated_at, *((draft_updated_at,) if draft_updated_at is not None else ()), automation_id))


async def post_vars(w, body):
    async with TestClient(TestServer(w.cog.build_app())) as client:
        response = await client.post(f"/v1/guilds/{GUILD}/automation-variables", headers=AUTH, json=body)
        return response.status, await response.json(content_type=None)


# ---------- authorization ----------

def test_every_automation_action_needs_building_rights(storage):
    async def scenario(w, get, post):
        status, _ = await get(f"/v1/guilds/{GUILD}/automations", user_id=SAM)
        assert status == 403
        for action in ("save", "draft", "dryrun", "toggle", "delete", "post_button", "discard_draft"):
            status, reply = await post(user_id=SAM, action=action, id=1, name="x", rule=WELCOME)
            assert status == 403, action
        status, _ = await get(f"/v1/guilds/{GUILD}/automation-variables", user_id=SAM)
        assert status == 403
        status, _ = await post_vars(w, {"user_id": SAM, "action": "define", "name": "x", "scope": "server", "kind": "text"})
        assert status == 403
        # someone who isn't in the server at all
        status, _ = await post(user_id=424242, action="save", name="x", rule=WELCOME)
        assert status == 403

    run(storage, scenario)


def test_another_servers_automation_ids_are_refused(storage):
    elsewhere = store.save(storage, 1, "Elsewhere", WELCOME, 5)
    eid = elsewhere["id"]

    async def scenario(w, get, post):
        status, _ = await get(f"/v1/guilds/{GUILD}/automations/{eid}", user_id=MANAGER)
        assert status == 404
        for action in ("toggle", "delete", "discard_draft", "post_button"):
            status, _ = await post(user_id=MANAGER, action=action, id=eid, enabled=False, channel_id="10")
            assert status == 404, action
        status, reply = await post(user_id=MANAGER, action="save", id=eid, name="Took it", rule=WELCOME)
        assert status == 400 and "no longer exists" in reply["error"]
        status, reply = await post(user_id=MANAGER, action="draft", id=eid, name="Took it", rule=WELCOME)
        assert status == 400 and "no longer exists" in reply["error"]

    run(storage, scenario)
    kept = store.get(storage, 1, eid)
    assert kept["name"] == "Elsewhere" and kept["enabled"] and kept["draft"] is None


def test_another_servers_variables_are_not_touched(storage):
    store.define_variable(storage, 1, "coins", "server", "number", "0", 5)
    store.set_value(storage, 1, None, "coins", "7")

    async def scenario(w, get, post):
        for action in ("delete", "reset", "set"):
            status, _ = await post_vars(w, {"user_id": MANAGER, "action": action, "name": "coins", "value": "0"})
            assert status == 404, action

    run(storage, scenario)
    assert store.get_values(storage, 1, None)["server"]["coins"] == "7" and store.variable_defs(storage, 1)


def test_switching_on_checks_whoever_switches_it_on(storage):
    """Audit 2 F-85: an admin's purge automation can't be switched back on by a builder without Manage Messages."""
    async def scenario(w, get, post):
        status, reply = await post(user_id=ADMIN, action="save", name="Purge", rule=PURGE_JOIN, confirmed=True)
        assert status == 200
        automation_id = reply["id"]
        assert (await post(user_id=ADMIN, action="toggle", id=automation_id, enabled=False))[0] == 200
        status, reply = await post(user_id=MANAGER, action="toggle", id=automation_id, enabled=True)
        assert status == 409 and "Manage Messages" in reply["error"]
        assert not store.get(w.storage, GUILD, automation_id)["enabled"]

    run(storage, scenario)


def test_posting_a_button_checks_whoever_posts_it(storage):
    async def scenario(w, get, post):
        status, reply = await post(user_id=ADMIN, action="save", name="Clean", rule=PURGE_BUTTON, confirmed=True)
        assert status == 200
        status, reply = await post(user_id=MANAGER, action="post_button", id=reply["id"], channel_id="10")
        # MANAGER has no Manage Messages, yet puts a button that purges with the admin's rights in front of every member
        assert status == 409, reply

    run(storage, scenario)


# ---------- what the browser sends ----------

def test_publishing_checks_the_graph_itself(storage):
    async def scenario(w, get, post):
        unknown = {"v": 2, "trigger": {"type": "member_join", "options": {}},
                   "nodes": [{"id": "a", "type": "nuke_server", "options": {}}], "links": [{"from": "trigger", "port": "next", "to": "a", "toPort": "in"}]}
        status, reply = await post(user_id=MANAGER, action="save", name="Unknown", rule=unknown)
        assert status == 400
        # a text output into a role field: wrong socket type, refused
        wrong = {"v": 2, "trigger": {"type": "message_sent", "options": {}},
                 "nodes": [{"id": "a", "type": "add_role", "options": {"role": "2"}}, {"id": "b", "type": "compare", "options": {}}],
                 "links": [{"from": "trigger", "port": "next", "to": "a", "toPort": "in"}, {"from": "b", "port": "out", "to": "a", "toPort": "role"}],
                 "weight": 1}
        status, reply = await post(user_id=MANAGER, action="save", name="Wrong", rule=wrong)
        assert status in (200, 400)
        if status == 200:  # the bad wire is dropped, never kept
            saved = store.get(w.storage, GUILD, reply["id"])
            assert all(link["toPort"] != "role" for link in saved["rule"]["links"]) and "weight" not in saved["rule"]
        # too heavy: 34 blocks of weight 6
        heavy = {"v": 2, "trigger": {"type": "member_join", "options": {}},
                 "nodes": [{"id": f"n{i}", "type": "add_role", "options": {"role": "2"}} for i in range(34)],
                 "links": [{"from": "trigger" if i == 0 else f"n{i - 1}", "port": "next", "to": f"n{i}", "toPort": "in"} for i in range(34)], "weight": 1}
        status, reply = await post(user_id=MANAGER, action="save", name="Heavy", rule=heavy)
        assert status == 400 and "weighs" in reply["error"]

    run(storage, scenario)


def test_a_draft_too_big_to_keep_is_refused(storage):
    async def scenario(w, get, post):
        big = {"v": 2, "trigger": {"type": "member_join", "options": {}}, "nodes": [], "links": [], "junk": "x" * 250_000}
        status, reply = await post(user_id=MANAGER, action="draft", name="Big", rule=big)
        assert status == 400 and "too big" in reply["error"]
        assert store.list_for_guild(w.storage, GUILD) == []

    run(storage, scenario)


def test_a_malformed_draft_does_not_break_the_editor(storage):
    odd = {"v": 2, "trigger": {"type": "member_join", "options": {}},
           "nodes": [{"id": "a", "type": "send_message", "options": "hello"}], "links": [{"from": "trigger", "port": "next", "to": "a", "toPort": "in"}]}

    async def scenario(w, get, post):
        status, reply = await post(user_id=MANAGER, action="draft", name="Odd", rule=odd)
        saved = store.list_for_guild(w.storage, GUILD)
        assert saved and saved[0]["draft"]["nodes"][0]["options"] == "hello"  # it was kept
        status_open, _ = await get(f"/v1/guilds/{GUILD}/automations/{saved[0]['id']}", user_id=MANAGER)
        assert (status, status_open) == (200, 200)

    run(storage, scenario)


def test_a_malformed_draft_does_not_break_the_variables_page(storage):
    odd = {"v": 2, "trigger": {"type": "member_join", "options": {}},
           "nodes": [{"id": "a", "type": "set_variable", "options": {"name": ["x"], "scope": "server", "value": "1"}}],
           "links": [{"from": "trigger", "port": "next", "to": "a", "toPort": "in"}]}

    async def scenario(w, get, post):
        status, _ = await post(user_id=MANAGER, action="draft", name="Odd", rule=odd)
        assert status == 200
        status, _ = await get(f"/v1/guilds/{GUILD}/automation-variables", user_id=MANAGER)
        assert status == 200

    run(storage, scenario)


def test_the_variables_page_lists_names_from_drafts_as_sent(storage):
    """Names in a draft are not checked: the website must escape them (it does: Jinja autoescape)."""
    odd = {"v": 2, "trigger": {"type": "member_join", "options": {}},
           "nodes": [{"id": "a", "type": "set_variable", "options": {"name": "<img src=x>", "scope": "server", "value": "1"}}],
           "links": [{"from": "trigger", "port": "next", "to": "a", "toPort": "in"}]}
    store.save_draft(storage, GUILD, "Odd", odd, MANAGER)
    assert any(v["name"] == "<img src=x>" for v in store.list_variables(storage, GUILD))


# ---------- versions, drafts and races ----------

def test_a_stale_version_is_refused_for_drafts_and_publishing(storage):
    async def scenario(w, get, post):
        status, reply = await post(user_id=MANAGER, action="save", name="Welcome", rule=WELCOME)
        automation_id = reply["id"]
        backdate(w.storage, automation_id)
        current = store.get(w.storage, GUILD, automation_id)["version"]
        status, reply = await post(user_id=MANAGER, action="draft", id=automation_id, name="Welcome", rule=WELCOME, version="2025-01-01 00:00:00")
        assert status == 409
        status, reply = await post(user_id=MANAGER, action="save", id=automation_id, name="Welcome", rule=WELCOME, updated_at="2025-01-01 00:00:00")
        assert status == 409
        status, reply = await post(user_id=MANAGER, action="draft", id=automation_id, name="Welcome", rule=WELCOME, version=current)
        assert status == 200

    run(storage, scenario)


def test_publishing_does_not_wipe_a_newer_draft_by_someone_else(storage):
    async def scenario(w, get, post):
        status, reply = await post(user_id=MANAGER, action="save", name="Welcome", rule=WELCOME)
        automation_id = reply["id"]
        backdate(w.storage, automation_id)
        opened = store.get(w.storage, GUILD, automation_id)["version"]  # what MANAGER's editor holds
        assert opened == OLD
        # ADMIN opens it too and saves a draft (a newer version)
        status, _ = await post(user_id=ADMIN, action="draft", id=automation_id, name="Welcome", rule=PURGE_JOIN, version=opened)
        assert status == 200 and store.get(w.storage, GUILD, automation_id)["draft"]
        # MANAGER publishes from the page opened before that draft
        status, reply = await post(user_id=MANAGER, action="save", id=automation_id, name="Welcome", rule=WELCOME, updated_at=opened)
        assert status == 409, "ADMIN's draft was thrown away: " + str(store.get(w.storage, GUILD, automation_id)["draft"])

    run(storage, scenario)


def test_discarding_a_draft_checks_the_version(storage):
    async def scenario(w, get, post):
        status, reply = await post(user_id=MANAGER, action="save", name="Welcome", rule=WELCOME)
        automation_id = reply["id"]
        status, _ = await post(user_id=MANAGER, action="draft", id=automation_id, name="Welcome", rule=WELCOME)
        backdate(w.storage, automation_id, OLD, OLD)
        opened = store.get(w.storage, GUILD, automation_id)["version"]
        status, _ = await post(user_id=ADMIN, action="draft", id=automation_id, name="Welcome", rule=PURGE_JOIN, version=opened)
        assert status == 200
        # MANAGER's page still shows the older draft; Discard sends no version at all
        status, _ = await post(user_id=MANAGER, action="discard_draft", id=automation_id, version=opened)
        assert status == 409

    run(storage, scenario)


def test_a_draft_does_not_change_who_the_automation_runs_as(storage):
    async def scenario(w, get, post):
        status, reply = await post(user_id=ADMIN, action="save", name="Purge", rule=PURGE_JOIN, confirmed=True)
        automation_id = reply["id"]
        backdate(w.storage, automation_id)
        status, _ = await post(user_id=MANAGER, action="draft", id=automation_id, name="Purge", rule=WELCOME, version=OLD)
        entry = store.get(w.storage, GUILD, automation_id)
        assert status == 200 and entry["updated_by"] == ADMIN and entry["rule"]["nodes"][0]["type"] == "purge"
        # publishing it is refused for MANAGER while it purges
        status, reply = await post(user_id=MANAGER, action="save", id=automation_id, name="Purge", rule=PURGE_JOIN, confirmed=True)
        assert status == 403 and "Manage Messages" in reply["error"]

    run(storage, scenario)


def test_two_saves_in_one_second_still_conflict(storage, monkeypatch):
    monkeypatch.setattr(store, "_iso", lambda moment: "2026-12-03 12:00:00")
    saved = store.save(storage, GUILD, "Welcome", WELCOME, MANAGER)
    opened = saved["version"]  # a second editor opens the page now
    store.save_draft(storage, GUILD, "Welcome", PURGE_JOIN, ADMIN, saved["id"], expected_version=opened)
    with pytest.raises(store.AutomationConflict):
        store.save_draft(storage, GUILD, "Welcome", WELCOME, MANAGER, saved["id"], expected_version=opened)


def test_a_name_in_a_draft_waits_for_publish(storage):
    saved = store.save(storage, GUILD, "Welcome", WELCOME, MANAGER)
    drafted = store.save_draft(storage, GUILD, "Greeter", WELCOME, MANAGER, saved["id"], expected_version=saved["version"])
    assert drafted["name"] == "Welcome" and drafted["draft_name"] == "Greeter"
    published = store.save(storage, GUILD, "Greeter", WELCOME, MANAGER, saved["id"], expected_updated_at=drafted["version"])
    assert published["name"] == "Greeter" and published["draft"] is None and published["draft_name"] == "Greeter"


def test_publish_switches_a_switched_off_automation_on(storage):
    async def scenario(w, get, post):
        status, reply = await post(user_id=MANAGER, action="save", name="Welcome", rule=WELCOME)
        automation_id = reply["id"]
        store.set_enabled(w.storage, GUILD, automation_id, False)
        status, reply = await post(user_id=MANAGER, action="save", id=automation_id, name="Welcome", rule=WELCOME)
        assert status == 200 and store.get(w.storage, GUILD, automation_id)["active"]

    run(storage, scenario)
