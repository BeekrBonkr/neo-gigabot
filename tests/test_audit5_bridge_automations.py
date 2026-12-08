"""Audit 5, node editor and automation bridge (reviewer EDT): what the bridge
checks again when the website's own checks are skipped.

A test that shows a bug asserts the correct behavior and is a strict xfail;
the rest confirm what holds.
"""

from __future__ import annotations

import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

from test_automations_bridge import ADMIN, AUTH, GUILD, HELPER, MANAGER, world
from utils.automations import access, builtins, model, store
from utils.settings import update_guild_settings

OTHER_GUILD = 78


def run(storage, scenario):
    w = world(storage)
    posted = []

    class LogChannel:
        id, name = 11, "mod-log"

        def permissions_for(self, member):
            import discord

            return discord.Permissions(view_channel=True, send_messages=True)

        async def send(self, **kwargs):
            posted.append(kwargs["embed"])

    async def go():
        async with TestClient(TestServer(w.cog.build_app())) as client:
            async def call(method, path, user=ADMIN, **body):
                kwargs = {"headers": AUTH}
                if method == "GET":
                    kwargs["params"] = {"user_id": str(user)}
                else:
                    kwargs["json"] = {"user_id": str(user), **body}
                response = await client.request(method, path, **kwargs)
                try:
                    data = await response.json()
                except Exception:  # noqa: BLE001
                    data = None
                return response.status, data

            await scenario(w, call, posted)

    access.LOG_CHANNEL_OF = lambda guild: LogChannel()
    try:
        asyncio.run(go())
    finally:
        access.LOG_CHANNEL_OF = None


AUTOMATIONS = f"/v1/guilds/{GUILD}/automations"
PURGE = {"trigger": {"type": "message_sent"}, "steps": [{"type": "purge", "options": {"count": 10}}]}
HELLO = {"trigger": {"type": "message_sent"}, "steps": [{"type": "send_message", "options": {"channel": "10", "content": "hi"}}]}
PING = {"trigger": {"type": "message_sent"}, "steps": [{"type": "send_message", "options": {"channel": "10", "content": "hi", "ping_roles": True}}]}


def after(key, spot, steps):
    return {"trigger": {"type": builtins.socket_trigger(key, spot), "options": {}}, "steps": steps}


def gate(key):
    return {"v": 2, "trigger": {"type": builtins.socket_trigger(key, "gate"), "options": {}},
            "nodes": [{"id": "c1", "type": "is_bot", "options": {"value": False}}],
            "links": [{"from": "c1", "port": "out", "to": "trigger", "toPort": "only_if"}]}


# ---------- the risky-publish notice (bot 45a1d92) ----------

def test_a_risky_automation_published_in_one_step_is_announced(storage):
    async def scenario(w, call, posted):
        status, reply = await call("POST", AUTOMATIONS, action="save", name="Purge", rule=PURGE, confirmed=True)
        assert status == 200, reply
        assert len(posted) == 1 and "Purge" in posted[0].description

    run(storage, scenario)


def test_EDT_2_risky_notice_is_posted_when_a_draft_is_published(storage):
    async def scenario(w, call, posted):
        status, reply = await call("POST", AUTOMATIONS, action="draft", name="Purge", rule=PURGE)
        assert status == 200 and not posted, reply
        status, reply = await call("POST", AUTOMATIONS, action="save", name="Purge", rule=PURGE, confirmed=True,
                                   id=str(reply["id"]), updated_at=reply["version"])
        assert status == 200, reply
        assert store.get(w.storage, GUILD, reply["id"])["active"]  # it runs now
        assert len(posted) == 1  # staff are told about the first publish

    run(storage, scenario)


def test_EDT_3_risky_notice_is_posted_for_a_module_spot(storage):
    async def scenario(w, call, posted):
        from utils.automations import graph

        # the module editor sends node graphs (v2); a steps list counts as an empty spot
        rule = graph.ensure_v2(after("welcome", "after", [{"type": "purge", "options": {"channel": "10", "count": 50}}]))
        status, reply = await call("POST", f"/v1/guilds/{GUILD}/module-nodes/welcome", action="publish", spots={"after": {"rule": rule}})
        assert status == 409 and reply["field"] == "confirm", reply  # the tick is asked for a spot too
        status, reply = await call("POST", f"/v1/guilds/{GUILD}/module-nodes/welcome", action="publish", spots={"after": {"rule": rule}}, confirmed=True)
        assert status == 200, reply
        assert len(posted) == 1

    run(storage, scenario)


def test_the_notice_is_posted_again_when_someone_else_publishes_or_the_risks_change(storage):
    update_guild_settings(storage, GUILD, {})

    async def scenario(w, call, posted):
        status, reply = await call("POST", AUTOMATIONS, action="save", name="Hello", rule=HELLO)
        assert status == 200 and not posted
        automation_id = str(reply["id"])
        status, reply = await call("POST", AUTOMATIONS, action="save", name="Hello", rule=PURGE, confirmed=True, id=automation_id)
        assert status == 200 and len(posted) == 1
        status, reply = await call("POST", AUTOMATIONS, action="save", name="Hello", rule=PURGE, confirmed=True, id=automation_id)
        assert status == 200 and len(posted) == 1  # nothing risky changed, same saver
        # the notice never pings, whatever the name holds
        status, reply = await call("POST", AUTOMATIONS, action="save", name="@everyone [x](https://e.test)", rule=PURGE, confirmed=True)
        assert status == 200 and len(posted) == 2
        assert "\\[x](https://e.test)" in posted[1].description  # the masked link is escaped

    run(storage, scenario)


def test_EDT_7_risky_notices_are_limited(storage):
    async def scenario(w, call, posted):
        status, reply = await call("POST", AUTOMATIONS, action="save", name="Flip", rule=HELLO)
        automation_id = str(reply["id"])
        for _ in range(10):
            assert (await call("POST", AUTOMATIONS, action="save", name="Flip", rule=PING, confirmed=True, id=automation_id))[0] == 200
            assert (await call("POST", AUTOMATIONS, action="save", name="Flip", rule=HELLO, id=automation_id))[0] == 200
        assert len(posted) <= 3

    run(storage, scenario)


# ---------- confirmation ticks ----------

def test_ticks_are_asked_by_the_bot_for_every_risky_block(storage):
    async def scenario(w, call, posted):
        for name, steps in (("timeout", [{"type": "timeout_member", "options": {"seconds": 60}}]),
                            ("remove", [{"type": "remove_role", "options": {"role": "2"}}]),
                            ("lock", [{"type": "lock", "options": {"channel": "10"}}]),
                            ("delete", [{"type": "delete_channel", "options": {"channel": "10"}}]),
                            ("ping", PING["steps"])):
            rule = {"trigger": {"type": "message_sent"}, "steps": steps}
            status, reply = await call("POST", AUTOMATIONS, action="save", name=name, rule=rule)
            assert status == 409 and reply.get("field") == "confirm", (name, status, reply)
        assert store.list_for_guild(w.storage, GUILD) == []

    run(storage, scenario)


def test_EDT_5_toggle_role_asks_for_the_tick_like_remove_role(storage):
    rule = model.validate_rule({"trigger": {"type": "message_sent"}, "steps": [{"type": "toggle_role", "options": {"role": "2"}}]})
    assert model.STEPS["remove_role"]["danger"]
    assert model.dangers(rule)


def test_EDT_5_run_command_mute_asks_for_the_tick_like_the_timeout_block():
    from command_tree import bind_real_tree
    from utils.automations import commands

    bind_real_tree()
    assert commands.get("mute")["unattended"] is None  # automations may run it
    assert commands.get("kick")["danger"]
    assert commands.get("mute")["danger"]


def test_a_draft_cant_be_switched_on_without_publishing(storage):
    """The tick and the permission checks sit on publish, so a draft must never run."""
    async def scenario(w, call, posted):
        status, reply = await call("POST", AUTOMATIONS, user=MANAGER, action="draft", name="Purge", rule=PURGE)
        assert status == 200
        automation_id = str(reply["id"])
        status, reply = await call("POST", AUTOMATIONS, user=MANAGER, action="toggle", id=automation_id, enabled=True)
        assert status == 409, reply
        entry = store.get(w.storage, GUILD, int(automation_id))
        assert not entry["active"] and not entry["published"]
        assert store.listening(w.storage, GUILD, "message_sent") == []

    run(storage, scenario)


# ---------- a module's customization through the automation routes ----------

def test_EDT_4_automation_actions_refuse_a_module_customization(storage):
    async def scenario(w, call, posted):
        status, reply = await call("POST", f"/v1/guilds/{GUILD}/module-nodes/automod", user=ADMIN, action="publish", spots={"gate": {"rule": gate("automod")}})
        assert status == 200, reply
        row = store.customizations(w.storage, GUILD)[builtins.socket_trigger("automod", "gate")]
        # MANAGER has Manage Server only: the module route refuses them
        status, reply = await call("POST", f"/v1/guilds/{GUILD}/module-nodes/automod", user=MANAGER, action="publish",
                                   spots={"gate": {"rule": None, "version": row["version"]}})
        assert status == 403
        status, reply = await call("POST", AUTOMATIONS, user=MANAGER, action="toggle", id=str(row["id"]), enabled=False)
        assert status in (400, 403, 404), reply
        status, reply = await call("POST", AUTOMATIONS, user=MANAGER, action="delete", id=str(row["id"]))
        assert status in (400, 403, 404), reply
        assert builtins.socket_trigger("automod", "gate") in store.customizations(w.storage, GUILD)

    run(storage, scenario)


def test_save_and_draft_refuse_a_spot_and_cant_turn_a_customization_into_an_automation(storage):
    async def scenario(w, call, posted):
        status, reply = await call("POST", f"/v1/guilds/{GUILD}/module-nodes/automod", action="publish", spots={"gate": {"rule": gate("automod")}})
        row = store.customizations(w.storage, GUILD)[builtins.socket_trigger("automod", "gate")]
        for action in ("save", "draft"):
            status, reply = await call("POST", AUTOMATIONS, action=action, name="x", rule=gate("automod"))
            assert status == 400, reply
            status, reply = await call("POST", AUTOMATIONS, action=action, name="x", rule=HELLO, id=str(row["id"]))
            assert status == 400, reply
        assert store.get(w.storage, GUILD, row["id"])["rule"]["trigger"]["type"] == builtins.socket_trigger("automod", "gate")

    run(storage, scenario)


# ---------- ids, other servers, who may do what ----------

def test_another_servers_automation_id_is_not_found(storage):
    async def scenario(w, call, posted):
        other = store.save(w.storage, OTHER_GUILD, "Theirs", HELLO, 1)
        for action in ("toggle", "delete", "discard_draft", "post_button"):
            status, reply = await call("POST", AUTOMATIONS, action=action, id=str(other["id"]))
            assert status == 404, (action, reply)
        status, reply = await call("GET", f"{AUTOMATIONS}/{other['id']}")
        assert status == 404
        for action in ("save", "draft"):
            status, reply = await call("POST", AUTOMATIONS, action=action, name="Mine", rule=HELLO, id=str(other["id"]))
            assert status == 400, (action, reply)
        assert store.get(w.storage, OTHER_GUILD, other["id"])["name"] == "Theirs"
        # Call automation can't name it either: it simply isn't there when it runs, and it isn't listed
        status, reply = await call("GET", AUTOMATIONS)
        assert status == 200 and reply["automations"] == []

    run(storage, scenario)


def test_a_helper_gets_nothing_from_any_automation_route(storage):
    async def scenario(w, call, posted):
        saved = store.save(w.storage, GUILD, "Hello", HELLO, ADMIN)
        assert (await call("GET", AUTOMATIONS, user=HELPER))[0] == 403
        assert (await call("GET", f"{AUTOMATIONS}/{saved['id']}", user=HELPER))[0] == 403
        assert (await call("GET", f"/v1/guilds/{GUILD}/automation-variables", user=HELPER))[0] == 403
        assert (await call("GET", f"/v1/guilds/{GUILD}/module-nodes/welcome", user=HELPER))[0] == 403
        for body in ({"action": "save", "name": "x", "rule": HELLO}, {"action": "draft", "name": "x", "rule": HELLO},
                     {"action": "dryrun", "rule": HELLO}, {"action": "delete", "id": str(saved["id"])},
                     {"action": "toggle", "id": str(saved["id"]), "enabled": False}):
            assert (await call("POST", AUTOMATIONS, user=HELPER, **body))[0] == 403, body
        assert (await call("POST", f"/v1/guilds/{GUILD}/automation-variables", user=HELPER, action="define", name="x", scope="server", kind="number"))[0] == 403
        assert (await call("POST", f"/v1/guilds/{GUILD}/module-nodes/welcome", user=HELPER, action="dryrun", rules={}))[0] == 403
        assert store.get(w.storage, GUILD, saved["id"])["active"]

    run(storage, scenario)


def test_a_module_dry_run_needs_modules_access_too(storage):
    async def scenario(w, call, posted):
        status, reply = await call("POST", f"/v1/guilds/{GUILD}/module-nodes/automod", user=MANAGER, action="dryrun", rules={})
        assert status == 403, reply

    run(storage, scenario)


# ---------- drafts of any shape ----------

ODD_DRAFTS = (
    {"v": 2, "trigger": {"type": "message_sent"}, "nodes": [7, "x", None, {"id": 5}], "links": [7, {"from": []}], "layout": {"trigger": ["a", "b"]}, "collapsed": 5},
    {"v": 2, "trigger": {"type": "button_pressed", "options": 3}, "nodes": [], "links": "no"},
    {"trigger": {"type": "button_pressed"}, "steps": "no", "conditions": {"a": 1}},
    {"v": 2, "trigger": {"type": "message_sent"}, "nodes": [{"id": "s1", "type": "send_message", "options": "hello"},
                                                             {"id": "s2", "type": "set_variable", "options": {"name": ["x"]}}], "links": []},
)
NO_EVENT_DRAFTS = ({}, {"v": 2}, {"v": 2, "trigger": {}, "nodes": [], "links": []}, {"v": 2, "trigger": {"type": "no_such_event"}, "nodes": []})


async def _every_route(call, automation_id, draft):
    assert (await call("GET", AUTOMATIONS))[0] == 200
    assert (await call("GET", f"{AUTOMATIONS}/{automation_id}"))[0] == 200
    assert (await call("GET", f"/v1/guilds/{GUILD}/automation-variables"))[0] == 200
    assert (await call("GET", f"/v1/guilds/{GUILD}/module-nodes/welcome"))[0] == 200
    assert (await call("POST", AUTOMATIONS, action="toggle", id=automation_id, enabled=True))[0] == 409
    assert (await call("POST", AUTOMATIONS, action="discard_draft", id=automation_id))[0] == 409
    assert (await call("POST", AUTOMATIONS, action="save", name="Odd", rule=draft, id=automation_id))[0] == 400
    assert (await call("POST", AUTOMATIONS, action="dryrun", rule=draft))[0] == 400
    assert (await call("POST", AUTOMATIONS, action="delete", id=automation_id))[0] == 200


@pytest.mark.parametrize("draft", ODD_DRAFTS)
def test_an_oddly_shaped_draft_never_breaks_a_route(storage, draft):
    async def scenario(w, call, posted):
        status, reply = await call("POST", AUTOMATIONS, action="draft", name="Odd", rule=draft)
        assert status in (200, 400), reply
        if status == 200:
            await _every_route(call, str(reply["id"]), draft)

    run(storage, scenario)


@pytest.mark.parametrize("draft", NO_EVENT_DRAFTS)
def test_EDT_6_a_draft_without_an_event_does_not_break_the_automations_list(storage, draft):
    async def scenario(w, call, posted):
        status, reply = await call("POST", AUTOMATIONS, user=MANAGER, action="draft", name="Odd", rule=draft)
        assert status in (200, 400), reply
        if status == 200:
            await _every_route(call, str(reply["id"]), draft)

    run(storage, scenario)


def test_EDT_9_an_unhashable_event_type_is_refused_cleanly(storage):
    async def scenario(w, call, posted):
        status, reply = await call("POST", AUTOMATIONS, action="draft", name="Odd", rule={"v": 2, "trigger": {"type": ["button_pressed"]}, "nodes": []})
        assert status in (200, 400), reply

    run(storage, scenario)


@pytest.mark.xfail(strict=True, reason="EDT-8: post_button posts the button of a never-published draft, which sits in the channel and can't run")
def test_EDT_8_a_button_of_a_draft_is_not_posted(storage):
    rule = {"trigger": {"type": "button_pressed", "options": {"label": "Go"}}, "steps": [{"type": "send_message", "options": {"channel": "10", "content": "hi"}}]}

    async def scenario(w, call, posted):
        status, reply = await call("POST", AUTOMATIONS, action="draft", name="Button", rule=rule)
        assert status == 200, reply
        status, reply = await call("POST", AUTOMATIONS, action="post_button", id=str(reply["id"]), channel_id="10")
        assert status in (400, 409), reply
        assert not getattr(w.guild.get_channel(10), "sent", [])

    run(storage, scenario)


# ---------- stale pages ----------

def test_a_stale_page_cant_overwrite_and_publish_takes_a_version(storage):
    async def scenario(w, call, posted):
        status, first = await call("POST", AUTOMATIONS, action="save", name="Hello", rule=HELLO)
        automation_id, opened = str(first["id"]), first["version"]
        status, reply = await call("POST", AUTOMATIONS, user=MANAGER, action="draft", name="Hello", rule=HELLO, id=automation_id, version=opened)
        assert status == 200
        for body in ({"action": "save", "updated_at": opened}, {"action": "draft", "version": opened}):
            status, reply = await call("POST", AUTOMATIONS, name="Hello", rule=HELLO, id=automation_id, **body)
            assert status == 409, reply
        status, reply = await call("POST", AUTOMATIONS, action="discard_draft", id=automation_id, version=opened)
        assert status == 409, reply
        assert store.get(w.storage, GUILD, int(automation_id))["draft"]

    run(storage, scenario)


def test_a_loop_is_refused_on_publish_but_a_draft_of_it_is_kept(storage):
    async def scenario(w, call, posted):
        status, a = await call("POST", AUTOMATIONS, action="save", name="A", rule=HELLO)
        calls_a = {"trigger": {"type": "message_sent"}, "steps": [{"type": "run_automation", "options": {"automation": str(a["id"])}}]}
        status, b = await call("POST", AUTOMATIONS, action="save", name="B", rule=calls_a)
        assert status == 200, b
        calls_b = {"trigger": {"type": "message_sent"}, "steps": [{"type": "run_automation", "options": {"automation": str(b["id"])}}]}
        status, reply = await call("POST", AUTOMATIONS, action="save", name="A", rule=calls_b, id=str(a["id"]))
        assert status == 400 and "loop" in reply["error"], reply
        status, reply = await call("POST", AUTOMATIONS, action="draft", name="A", rule=calls_b, id=str(a["id"]))
        assert status == 200 and any("loop" in p["message"] for p in reply["problems"])
        assert store.get(w.storage, GUILD, a["id"])["rule"] != calls_b

    run(storage, scenario)


# ---------- forms in automations and the website's Forms access ----------

FORM_RULES = {
    "read the answers": {"trigger": {"type": "form_submitted", "options": {"form": "1"}},
                         "steps": [{"type": "post_answers", "options": {"where": "channel", "channel": "10"}}]},
    "quote an answer": {"trigger": {"type": "form_submitted", "options": {"form": "1"}},
                        "steps": [{"type": "send_message", "options": {"channel": "10", "content": "{member.name}: {answer.q1}"}}]},
    "approve it": {"trigger": {"type": "form_submitted", "options": {"form": "1"}},
                   "steps": [{"type": "decide_response", "options": {"decision": "approve"}}]},
    "open or close": {"trigger": {"type": "message_sent"}, "steps": [{"type": "set_form_open", "options": {"form": "1", "state": "closed"}}]},
}


@pytest.mark.parametrize("what", sorted(FORM_RULES))
def test_EDT_11_form_blocks_need_the_forms_access_the_website_asks_for(storage, what):
    from utils import site_access

    async def scenario(w, call, posted):
        manager = w.people[MANAGER]
        forms_access = site_access.access_for(manager.guild_permissions, {}, is_owner=False)["forms"]
        assert forms_access == {"view": False, "manage": False}  # the Forms pages are closed to them
        status, reply = await call("POST", AUTOMATIONS, user=MANAGER, action="save", name=what, rule=FORM_RULES[what], confirmed=True)
        assert status == 403, reply

    run(storage, scenario)


def test_an_admin_can_publish_form_automations(storage):
    async def scenario(w, call, posted):
        for what, rule in FORM_RULES.items():
            status, reply = await call("POST", AUTOMATIONS, user=ADMIN, action="save", name=what, rule=rule, confirmed=True)
            assert status == 200, (what, reply)

    run(storage, scenario)


# ---------- variables in text ----------

def test_EDT_10_a_hyphenated_option_name_is_filled_in():
    """Owner (2026-12-08): new names have no hyphens (spaces become _), so every name is one a placeholder reads."""
    from utils import tags
    from utils.automations import variables

    name = tags.clean_options([{"name": "User Name", "type": "text"}])[0]["name"]
    assert name == "user_name" and not model.VARIABLE_NAME.match("my-count")
    assert variables.render("{option.%s}" % name, {"option.user_name": "Sam"}) == "Sam"
    with pytest.raises(tags.TagError):
        tags.clean_options([{"name": "user-name", "type": "text"}])
    with pytest.raises(model.RuleError):
        model._clean_value({"kind": "name", "label": "Name", "key": "name"}, "my-count", "a")
    assert model._clean_value({"kind": "name", "label": "Name", "key": "name"}, "My count", "a") == "my_count"
    assert model._clean_value({"kind": "name", "label": "Signal", "key": "signal"}, "go-now", "a") == "go-now"  # signals aren't placeholders


def test_EDT_10_saved_hyphenated_names_are_migrated_with_their_references(storage):
    import json

    from utils import tags
    from utils.automations import migrate_hyphens
    from utils.db import connect

    tags.ensure_table(storage)
    store.ensure_tables(storage)
    with connect(storage) as connection:
        connection.execute("INSERT INTO tags (guild_id, name, content, created_by, options) VALUES (?, ?, ?, ?, ?)",
                           (GUILD, "greet", "Hi {option.user-name}, count {var.my-count} {math:var.my-count - 1}", 1,
                            json.dumps([{"name": "user-name", "type": "text", "required": False, "description": ""}])))
        connection.execute("INSERT INTO automation_vars (guild_id, member_id, name, value) VALUES (?, 0, 'my-count', '3')", (GUILD,))
        connection.execute("INSERT INTO automation_var_defs (guild_id, name) VALUES (?, 'my-count')", (GUILD,))
    rule = {"v": 2, "trigger": {"type": "message_sent", "options": {}},
            "nodes": [{"id": "a", "type": "set_variable", "options": {"name": "my-count", "scope": "server", "value": "{member.var.best-score:0}"}}],
            "wires": [{"from": "opt:text:user-name", "to": "a"}]}
    with connect(storage) as connection:
        connection.execute("INSERT INTO automations (guild_id, name, rule, created_by, updated_by) VALUES (?, 'x', ?, 1, 1)", (GUILD, json.dumps(rule)))
    counts = migrate_hyphens.migrate(storage)
    assert counts == {"automations": 1, "tags": 1, "variables": 2}
    with connect(storage) as connection:
        tag = connection.execute("SELECT content, options FROM tags").fetchone()
        saved = json.loads(connection.execute("SELECT rule FROM automations").fetchone()[0])
        names = {row[0] for row in connection.execute("SELECT name FROM automation_vars UNION SELECT name FROM automation_var_defs")}
        kept = connection.execute("SELECT COUNT(*) FROM automation_migrations WHERE key LIKE 'hyphens:%'").fetchone()[0]
    assert tag[0] == "Hi {option.user_name}, count {var.my_count} {math:var.my_count - 1}"
    assert json.loads(tag[1])[0]["name"] == "user_name"
    assert saved["nodes"][0]["options"] == {"name": "my_count", "scope": "server", "value": "{member.var.best_score:0}"}
    assert saved["wires"][0]["from"] == "opt:text:user_name"
    assert names == {"my_count"} and kept == 2
    assert migrate_hyphens.migrate(storage) == {"automations": 0, "tags": 0, "variables": 0}


def test_an_underscore_option_name_is_filled_in():
    from utils.automations import variables

    assert variables.render("{option.user_name} {var.my_count}", {"option.user_name": "Sam", "var.my_count": "3"}) == "Sam 3"
