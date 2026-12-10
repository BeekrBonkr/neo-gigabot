"""The module editor (owner decision 2026-12-05): the whole module on one
canvas for the website, and saving every spot at once through the bridge."""

from __future__ import annotations

import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

from test_automations_bridge import ADMIN, AUTH, GUILD, SAM, world
from utils.automations import builtins, graph, model, module_graph, store

AFTER = builtins.socket_trigger("welcome", "after")
GATE = builtins.socket_trigger("welcome", "gate")


def after_rule(text="Hi {member.name}"):
    return {"v": 2, "trigger": {"type": AFTER, "options": {}},
            "nodes": [{"id": "s1", "type": "send_message", "options": {"content": text}}],
            "links": [{"from": "trigger", "port": "next", "to": "s1", "toPort": "in"}],
            "layout": {"trigger": [5, 5], "s1": [405, 5]}}


def gate_rule():
    return {"v": 2, "trigger": {"type": GATE, "options": {}},
            "nodes": [{"id": "c1", "type": "is_bot", "options": {"value": False}}],
            "links": [{"from": "c1", "port": "out", "to": "trigger", "toPort": "only_if"}]}


# ---------- the canvas ----------

def test_the_canvas_holds_the_module_locked_and_each_spot_at_its_place():
    """B-12: one trigger per event (a lane) with its spots docked under it, no chained "when" nodes."""
    canvas = module_graph.compose("tempvoice", {"after": {**after_rule(), "trigger": {"type": builtins.socket_trigger("tempvoice", "after"), "options": {}}}})
    rule = canvas["rule"]
    assert rule["trigger"]["type"] == "module:tempvoice" and canvas["chain"] == []
    lane = canvas["lanes"][0]
    assert lane["node"] in [n["id"] for n in rule["nodes"]] and "module:tempvoice:make" in lane["blocks"]
    assert not [n for n in rule["nodes"] if n["type"].startswith("module:tempvoice:") and not n["type"].startswith("module:tempvoice:@")]  # blocks aren't nodes
    docked = [module_graph.spot_id(s) for lane in canvas["lanes"] for s in lane["spots"]]
    assert sorted(docked) == ["zpafter", "zpgate", "zpremoved"]
    # the customization sits where its spot is, kept relative to it, wired to the spot's node
    spot = rule["layout"]["zpafter"]
    assert rule["layout"]["s1"] == [spot[0] + 400, spot[1]]
    assert {"from": "zpafter", "port": "next", "to": "s1", "toPort": "in"} in rule["links"]
    assert canvas["spots"]["after"]["node"] == "zpafter" and canvas["spots"]["gate"]["node"] == "zpgate"


def test_clashing_ids_are_renamed_and_no_module_node_is_a_valid_rule():
    clash = {**after_rule(), "nodes": [{"id": "zmgreet", "type": "send_message", "options": {"content": "x"}}],
             "links": [{"from": "trigger", "port": "next", "to": "zmgreet", "toPort": "in"}]}
    rule = module_graph.compose("welcome", {"after": clash})["rule"]
    ids = [n["id"] for n in rule["nodes"]]
    assert len(ids) == len(set(ids)) and "zmgreet" in ids  # no block node holds that id any more (B-12)
    assert {"from": "zpafter", "port": "next", "to": "zmgreet", "toPort": "in"} in rule["links"]
    catalog = model.catalog()
    assert catalog["nodes"]["module:welcome:greet"]["locked"] and catalog["triggers"]["module:welcome"]["hidden"]
    assert catalog["nodes"]["module:welcome:@main"]["locked"] and catalog["nodes"]["module:welcome:@main"]["blocks"] == ["module:welcome:greet"]
    assert "module:welcome" not in model.TRIGGERS  # shown only: nothing can be saved with it
    assert graph.check({"v": 2, "trigger": {"type": "module:welcome", "options": {}}, "nodes": [], "links": []})[1]


# ---------- saving every spot ----------

def run(storage, scenario):
    w = world(storage)

    async def go():
        async with TestClient(TestServer(w.cog.build_app())) as client:
            async def save(key="welcome", **body):
                response = await client.post(f"/v1/guilds/{GUILD}/module-nodes/{key}", headers=AUTH, json={"user_id": str(ADMIN), **body})
                return response.status, await response.json()

            async def get(key="welcome", user=ADMIN):
                response = await client.get(f"/v1/guilds/{GUILD}/module-nodes/{key}", headers=AUTH, params={"user_id": str(user)})
                return response.status, await response.json()

            await scenario(w, save, get)

    asyncio.run(go())


def test_a_draft_keeps_the_spots_and_publishing_makes_them_run(storage):
    async def scenario(w, save, get):
        status, reply = await save(action="draft", spots={"after": {"rule": after_rule()}})
        assert status == 200 and reply["spots"]["after"]["version"]
        entry = store.customizations(storage, GUILD)[AFTER]
        assert not entry["published"] and entry["name"] == builtins.addon_name("welcome", "after")
        status, reply = await save(action="publish", spots={"after": {"rule": after_rule(), "version": reply["spots"]["after"]["version"]},
                                                            "gate": {"rule": gate_rule()}})
        assert status == 200, reply
        found = store.customizations(storage, GUILD)
        assert found[AFTER]["published"] and found[AFTER]["enabled"] and found[GATE]["published"]
        status, page = await get()
        assert page["canvas"]["spots"]["after"]["version"] and any(n["type"] == "send_message" for n in page["canvas"]["rule"]["nodes"])
        assert store.list_for_guild(storage, GUILD) and not [e for e in store.list_for_guild(storage, GUILD) if not e["builtin"]]  # no automations made

    run(storage, scenario)


def test_publishing_checks_every_spot_before_storing_any(storage):
    async def scenario(w, save, get):
        broken = {"v": 2, "trigger": {"type": GATE, "options": {}}, "nodes": [{"id": "s1", "type": "send_message", "options": {"content": "x"}}],
                  "links": [{"from": "trigger", "port": "next", "to": "s1", "toPort": "in"}]}
        status, reply = await save(action="publish", spots={"after": {"rule": after_rule()}, "gate": {"rule": broken}})
        assert status == 400 and reply["error"].startswith("Only greet if") and reply["field"].startswith("gate|")
        assert store.customizations(storage, GUILD) == {}  # the good spot wasn't stored either
        wrong = {**after_rule(), "trigger": {"type": "member_join", "options": {}}}
        status, reply = await save(action="publish", spots={"after": {"rule": wrong}})
        assert status == 400 and "stays in its spot" in reply["error"]

    run(storage, scenario)


def test_an_emptied_spot_is_cleared_on_publish_but_a_draft_keeps_what_runs(storage):
    async def scenario(w, save, get):
        status, reply = await save(action="publish", spots={"after": {"rule": after_rule()}})
        version = reply["spots"]["after"]["version"]
        status, reply = await save(action="draft", spots={"after": {"rule": None}})
        assert status == 200 and AFTER in store.customizations(storage, GUILD)  # a draft never removes what runs
        status, reply = await save(action="publish", spots={"after": {"rule": None}})
        assert status == 409 and AFTER in store.customizations(storage, GUILD)  # no version sent: someone else may have filled it
        status, reply = await save(action="publish", spots={"after": {"rule": None, "version": version}})
        assert status == 200 and store.customizations(storage, GUILD) == {}

    run(storage, scenario)


def test_only_builders_may_save_and_unknown_modules_are_refused(storage):
    async def scenario(w, save, get):
        status, _ = await save(action="draft", spots={}, user_id=str(SAM))
        assert status == 403
        status, _ = await save(key="nope", action="draft", spots={})
        assert status == 404
        status, _ = await save(action="dance", spots={})
        assert status == 400

    run(storage, scenario)


# ---------- versions (audit 4 F-156) ----------

def test_publishing_a_stale_module_page_is_refused(storage):
    async def scenario(w, save, get):
        status, reply = await save(action="publish", spots={"after": {"rule": after_rule("A")}})
        assert status == 200
        opened = reply["spots"]["after"]["version"]
        status, _ = await save(action="publish", spots={"after": {"rule": after_rule("B"), "version": opened}})  # the other admin
        assert status == 200
        status, _ = await save(action="publish", spots={"after": {"rule": after_rule("C"), "version": opened}})  # stale page
        assert status == 409
        assert store.customizations(storage, GUILD)[AFTER]["rule"]["nodes"][0]["options"]["content"] == "B"

    run(storage, scenario)


def test_module_publish_with_an_old_version_does_not_wipe_a_newer_draft(storage):
    async def scenario(w, save, get):
        status, reply = await save(action="draft", spots={"after": {"rule": after_rule("first")}})
        old = reply["spots"]["after"]["version"]
        # someone else (another tab or admin) saves a newer draft of the same spot
        status, reply = await save(action="draft", spots={"after": {"rule": after_rule("theirs"), "version": old}})
        assert status == 200
        status, reply = await save(action="publish", spots={"after": {"rule": after_rule("mine"), "version": old}})
        assert status == 409, reply

    run(storage, scenario)


def test_module_draft_into_a_spot_someone_filled_since_conflicts(storage):
    async def scenario(w, save, get):
        await save(action="draft", spots={"after": {"rule": after_rule("theirs")}})  # the other admin
        status, reply = await save(action="draft", spots={"after": {"rule": after_rule("mine"), "version": None}})  # page opened before
        assert status == 409, reply
        status, reply = await save(action="publish", spots={"after": {"rule": after_rule("mine")}})
        assert status == 409, reply

    run(storage, scenario)


def test_a_stale_page_cannot_clear_a_spot_changed_since(storage):
    async def scenario(w, save, get):
        status, reply = await save(action="publish", spots={"after": {"rule": after_rule("one")}})
        opened = reply["spots"]["after"]["version"]
        status, _ = await save(action="publish", spots={"after": {"rule": after_rule("newer"), "version": opened}})
        assert status == 200
        status, _ = await save(action="publish", spots={"after": {"rule": None, "version": opened}})
        texts = [n["options"]["content"] for n in store.customizations(storage, GUILD)[AFTER]["rule"]["nodes"]]
        assert status == 409 and texts == ["newer"]

    run(storage, scenario)


# ---------- all or nothing (audit 4 F-157) ----------

def test_a_refused_module_draft_changes_nothing(storage):
    async def scenario(w, save, get):
        await save(action="draft", spots={"gate": {"rule": gate_rule()}, "after": {"rule": after_rule("a")}})
        _, page = await get()
        gate_v, after_v = page["canvas"]["spots"]["gate"]["version"], page["canvas"]["spots"]["after"]["version"]
        await save(action="draft", spots={"after": {"rule": after_rule("someone else"), "version": after_v}})
        before = store.customizations(storage, GUILD)[GATE]["draft"]
        changed = {**gate_rule(), "nodes": [{"id": "c1", "type": "is_bot", "options": {"value": True}}]}
        status, reply = await save(action="draft", spots={"gate": {"rule": changed, "version": gate_v},
                                                          "after": {"rule": after_rule("mine"), "version": after_v}})
        assert status == 409
        assert store.customizations(storage, GUILD)[GATE]["draft"] == before
        too_big = after_rule("x" * (store.MAX_DRAFT_BYTES + 1))
        status, reply = await save(action="draft", spots={"gate": {"rule": changed, "version": gate_v},
                                                          "after": {"rule": too_big, "version": store.customizations(storage, GUILD)[AFTER]["version"]}})
        assert status == 400 and store.customizations(storage, GUILD)[GATE]["draft"] == before

    run(storage, scenario)


def test_a_publish_refused_halfway_stores_nothing(storage):
    async def scenario(w, save, get):
        status, reply = await save(action="publish", spots={"gate": {"rule": gate_rule()}})
        assert status == 200
        gate_id = store.customizations(storage, GUILD)[GATE]["id"]
        calls_the_gate = {"v": 2, "trigger": {"type": AFTER, "options": {}},
                          "nodes": [{"id": "r1", "type": "run_automation", "options": {"automation": str(gate_id)}}],
                          "links": [{"from": "trigger", "port": "next", "to": "r1", "toPort": "in"}]}
        status, reply = await save(action="publish", spots={"gate": {"rule": None, "version": reply["spots"]["gate"]["version"]},
                                                            "after": {"rule": calls_the_gate}})
        assert status == 400, reply
        assert GATE in store.customizations(storage, GUILD) and AFTER not in store.customizations(storage, GUILD)

    run(storage, scenario)


def test_emptying_a_published_spot_in_a_draft_keeps_its_version(storage):
    async def scenario(w, save, get):
        status, reply = await save(action="publish", spots={"after": {"rule": after_rule()}})
        assert status == 200
        status, reply = await save(action="draft", spots={"after": {"rule": None, "version": None}})
        assert AFTER in store.customizations(storage, GUILD)  # still runs (by design)
        # the editor sends a spot on publish only if it has nodes or a version: the kept row's version lets Publish clear it
        version = reply["spots"]["after"]["version"]
        assert version == store.customizations(storage, GUILD)[AFTER]["version"]
        status, reply = await save(action="publish", spots={"after": {"rule": None, "version": version}})
        assert status == 200 and AFTER not in store.customizations(storage, GUILD)
        assert reply["spots"]["after"]["version"] is None

    run(storage, scenario)


@pytest.mark.parametrize("draft_extra", [
    {"layout": {"trigger": ["a", "b"], "s1": [1, 2]}},
    {"layout": ["not", "a", "dict"]},
    {"links": [{"from": "trigger", "port": "next", "to": "s1", "toPort": "in"}, 7]},
    {"links": [{"from": ["x"], "to": "s1"}]},
    {"collapsed": 5},
    {"collapsed": [["s1"]]},
    {"nodes": [{"id": "s1", "type": "send_message", "options": {"content": "hi"}}, "junk"]},
], ids=["string-layout", "list-layout", "non-dict-link", "list-link-end", "int-collapsed", "list-in-collapsed", "non-dict-node"])
def test_a_malformed_module_draft_does_not_break_the_module_editor(storage, draft_extra):
    async def scenario(w, save, get):
        status, reply = await save(action="draft", spots={"after": {"rule": {**after_rule(), **draft_extra}}})
        assert status == 200, reply  # kept as sent
        status, page = await get()
        assert status == 200, page
        assert page["canvas"]["spots"]["after"]["version"]

    run(storage, scenario)


# ---------- names (audit 4 UX-86) ----------

def test_an_automation_named_like_a_spot_does_not_block_the_spot(storage):
    name = builtins.addon_name("welcome", "after")
    plain = store.save(storage, GUILD, name, {"trigger": {"type": "member_join"},
                       "steps": [{"type": "send_message", "options": {"channel": "10", "content": "hi"}}]}, 1, enabled=True)

    async def scenario(w, save, get):
        status, reply = await save(action="draft", spots={"after": {"rule": after_rule("draft")}})
        assert status == 200, reply
        status, reply = await save(action="publish", spots={"after": {"rule": after_rule(), "version": reply["spots"]["after"]["version"]}})
        assert status == 200, reply

    run(storage, scenario)
    assert store.find(storage, GUILD, name)["id"] == plain["id"]  # /automation finds the automation, not the spot
    with pytest.raises(store.AutomationError, match="already an automation"):
        store.save(storage, GUILD, name.upper(), {"trigger": {"type": "member_join"},
                   "steps": [{"type": "send_message", "options": {"channel": "10", "content": "hi"}}]}, 1)


def test_an_old_name_index_is_remade_for_automations_only(storage):
    import sqlite3

    from utils.db import connect

    store.ensure_tables(storage)
    with connect(storage) as connection:
        connection.execute("DROP INDEX automations_guild_name")
        connection.execute("CREATE UNIQUE INDEX automations_guild_name ON automations (guild_id, name COLLATE NOCASE)")
    store.clear_cache()
    store.ensure_tables(storage)
    with connect(storage) as connection:
        connection.execute("INSERT INTO automations (guild_id, name, rule, created_by, updated_by, builtin) VALUES (5, 'Same', '{}', 1, 1, 'x')")
        connection.execute("INSERT INTO automations (guild_id, name, rule, created_by, updated_by, builtin) VALUES (5, 'Same', '{}', 1, 1, '')")
        try:
            connection.execute("INSERT INTO automations (guild_id, name, rule, created_by, updated_by, builtin) VALUES (5, 'same', '{}', 1, 1, '')")
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("two automations got one name")


def test_music_has_a_tree_per_event_and_old_spots_keep_their_keys():
    """B-11: every music event is its own lane; "after" (a song starts) keeps its key, the rest are new."""
    canvas = module_graph.compose("music", {})
    lanes = {lane["label"]: lane["spots"] for lane in canvas["lanes"]}
    assert lanes == {"A song starts playing": ["after"], "A song is skipped": ["skipped"], "The queue runs out": ["queue_ended"],
                     "The queue is cleared": ["cleared"], "The bot leaves voice": ["left"]}
    assert canvas["lanes"][0]["blocks"] == ["module:music:play"]
    assert "music_track_skipped" in model.TRIGGERS and "music_queue_cleared" in model.TRIGGERS
    xs = {canvas["rule"]["layout"][lane["node"]][0] for lane in canvas["lanes"]}
    assert len(xs) == len(canvas["lanes"])  # side by side


def test_a_module_dry_run_goes_through_every_event_in_order_and_sends_nothing(storage):
    """B-01 (owner: the whole module at once): the gate is asked, the blocks say whether they'd act, After spots dry-run."""
    async def scenario(w, save, get):
        status, reply = await save(action="dryrun", rules={"after": after_rule(), "gate": gate_rule()})
        assert status == 200, reply
        lane = reply["lanes"][0]
        kinds = [(i["kind"], i.get("acts")) for i in lane["items"]]
        assert kinds[0] == ("gate", True) and kinds[1] == ("block", True)
        assert lane["items"][2]["result"] == "Would run" and lane["items"][2]["run"]["detail"]["steps"][0]["result"].startswith("Would post")
        assert store.customizations(storage, GUILD) == {}  # nothing stored
        stand_down = gate_rule()
        stand_down["nodes"][0]["options"]["value"] = True  # "is a bot": a person isn't
        status, reply = await save(action="dryrun", rules={"after": after_rule(), "gate": stand_down})
        items = reply["lanes"][0]["items"]
        assert items[0]["result"] == "The module would stand down" and not items[1]["acts"] and items[2].get("skipped")
        status, reply = await save(action="dryrun", rules={})
        assert reply["lanes"][0]["items"][0]["empty"] and reply["lanes"][0]["acts"]

    run(storage, scenario)
