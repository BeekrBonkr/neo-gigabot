"""Automations as node graphs (rule version 2): turning version 1 rules into
graphs, wired values, gates, branches that meet again, problems for drafts, the
startup migration, and waits saved before the graphs came."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest

from test_automations_engine import NOW, FakeExecutor, event, make_engine, rule, steps
from utils.automations import graph, migrate_v2, model, store
from utils.automations.engine import conditions_pass


def send(text, **extra):
    return {"type": "send_message", "options": {"content": text, **extra}}


def g(nodes, links, trigger="message_sent", options=None):
    return {"v": 2, "trigger": {"type": trigger, "options": options or {}}, "nodes": nodes, "links": links}


def flow(a, b, port="next"):
    return {"from": a, "port": port, "to": b, "toPort": "in"}


def data(a, port, b, to_port):
    return {"from": a, "port": port, "to": b, "toPort": to_port}


def test_a_version_1_rule_becomes_a_graph_that_runs_the_same(storage):
    old = rule(conditions=[{"type": "has_role", "options": {"roles": ["9"]}}, {"type": "chance", "options": {"percent": 99}}], match="any",
               steps=[{"type": "if", "options": {"match": "all"}, "conditions": [{"type": "has_role", "options": {"roles": ["9"]}}],
                       "then": [send("member")], "otherwise": [send("guest")]}, send("always")])
    converted = graph.to_v2(old)
    types = {n["id"]: n["type"] for n in converted["nodes"]}
    assert types == {"c1": "has_role", "c2": "chance", "g1": "or", "s1": "if", "c3": "has_role", "s2": "send_message", "s3": "send_message", "s4": "send_message"}
    assert data("g1", "out", "trigger", "only_if") in converted["links"] and data("c3", "out", "s1", "condition") in converted["links"]
    assert flow("s1", "s4") in converted["links"] and flow("s1", "s2", "then") in converted["links"] and flow("s1", "s3", "else") in converted["links"]
    assert graph.ensure_v2(converted) is converted and model.validate_rule(old) == model.validate_rule(converted)
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    store.save(storage, 1, "Converted", old, 5)
    asyncio.run(engine.process(event(member_role_ids=[9])))
    assert [text for _, text in executor.done] == ["member", "always"]


def test_gates_combine_conditions_and_not_turns_them_round(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    rule2 = g([{"id": "r", "type": "has_role", "options": {"roles": ["9"]}}, {"id": "n", "type": "not", "options": {}},
               {"id": "i", "type": "if", "options": {}}, {"id": "y", **send("yes")}, {"id": "o", **send("no")}],
              [data("r", "out", "n", "in1"), data("n", "out", "i", "condition"), flow("trigger", "i"), flow("i", "y", "then"), flow("i", "o", "else")])
    store.save(storage, 1, "Not", rule2, 5)
    asyncio.run(engine.process(event(member_role_ids=[9])))
    asyncio.run(engine.process(event(member_id=6)))
    assert [text for _, text in executor.done] == ["no", "yes"]


def test_an_unwired_gate_input_uses_its_own_box():
    cleaned = model.validate_rule(g([{"id": "a", "type": "and", "options": {"inputs": 3, "in2": False}}, {"id": "s", **send("x")}],
                                    [data("a", "out", "trigger", "only_if"), flow("trigger", "s")]))
    gate = cleaned["nodes"][0]["options"]
    assert gate["inputs"] == 3 and gate["in1"] is True and gate["in2"] is False
    assert conditions_pass(cleaned, {}, NOW, None)[0] is False


def test_wired_text_is_put_in_as_it_is_never_read_as_a_template(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    rule2 = g([{"id": "s", **send("unused")}], [flow("trigger", "s"), data("trigger", "value", "s", "content")], trigger="signal_received",
              options={"signal": "ping"})
    saved = store.save(storage, 1, "Echo", rule2, 5)
    ev = event("signal_received", signal="ping")
    ev.values.update({"signal.value": "{member.name} and {var.secret}", "var.secret": "hunter2"})
    asyncio.run(engine.run(saved, ev))
    assert executor.done == [("send_message", "{member.name} and {var.secret}")]


def test_what_a_block_gave_can_be_wired_into_a_later_one(storage):
    class Sending(FakeExecutor):
        def __init__(self):
            super().__init__()
            self.targets = []

        async def perform(self, step, event, automation, text):
            if step["type"] == "send_message":
                event.objects["sent"] = NS(id=77, content=text(step["options"]["content"]), channel="c")
            else:
                self.targets.append(event.objects.get("message"))
            return await super().perform(step, event, automation, text)

    executor = Sending()
    engine = make_engine(storage, executor)
    rule2 = g([{"id": "s", **send("hello", channel="70")}, {"id": "r", "type": "react", "options": {"emoji": "👀"}}],
              [flow("trigger", "s"), flow("s", "r"), data("s", "sent", "r", "@message")], trigger="member_join")
    cleaned = model.validate_rule(rule2)  # a join has no message of its own, but one is wired in
    store.save(storage, 1, "React to my own message", cleaned, 5)
    asyncio.run(engine.process(event("member_join")))
    assert [m.id for m in executor.targets] == [77]


def test_a_wired_role_is_checked_as_it_runs(storage):
    class Careful(FakeExecutor):
        def wired_problem(self, step, event, automation):
            return "Not done: Admin is at or above your own highest role." if step["options"].get("role") == "1" else None

    executor = Careful()
    engine = make_engine(storage, executor)
    role = NS(id=1, mention="<@&1>")
    rule2 = g([{"id": "a", "type": "add_role", "options": {}}], [flow("trigger", "a"), data("trigger", "role", "a", "role")], trigger="role_added")
    saved = store.save(storage, 1, "Copy a role", rule2, 5)
    ev = event("role_added", role_id=1)
    ev.objects["role"] = role
    result = asyncio.run(engine.run(saved, ev))
    assert result["status"] == "failed" and "highest role" in result["detail"]["steps"][0]["result"] and executor.done == []


def test_branches_that_meet_again_run_the_shared_block_once(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    rule2 = g([{"id": "i", "type": "if", "options": {"condition": False}}, {"id": "a", **send("then")}, {"id": "b", **send("else")},
               {"id": "m", **send("met")}],
              [flow("trigger", "i"), flow("i", "a", "then"), flow("i", "b", "else"), flow("a", "m"), flow("b", "m")])
    store.save(storage, 1, "Meet", rule2, 5)
    asyncio.run(engine.process(event()))
    assert [text for _, text in executor.done] == ["else", "met"]


def test_problems_list_everything_so_a_draft_can_be_saved_and_shown():
    cleaned, problems = graph.check(g([{"id": "a", "type": "add_role", "options": {}}, {"id": "loose", **send("x")},
                                       {"id": "c", "type": "has_role", "options": {}}],
                                      [flow("trigger", "a")], trigger="member_join"))
    by_node = {(p["node"], p["level"]) for p in problems}
    assert ("a", "error") in by_node and ("loose", "warning") in by_node and ("c", "error") in by_node and ("c", "warning") in by_node
    assert [n["id"] for n in cleaned["nodes"]] == ["a", "loose", "c"]  # nothing is thrown away
    refused = graph.check(g([{"id": "s", **send("x")}], [flow("trigger", "s"), data("trigger", "member", "s", "channel")]))[1]
    assert any("can't go into" in p["message"] and p["node"] == "s" for p in refused)


def test_the_catalog_describes_every_node_with_its_sockets():
    catalog = model.catalog()
    nodes = catalog["nodes"]
    assert catalog["version"] == 2 and set(catalog["socket_types"]) >= {"flow", "boolean", "member"}
    assert nodes["message_sent"]["kind"] == "event" and {o["port"] for o in nodes["message_sent"]["outputs"]} == {"next", "member", "channel", "message"}
    assert nodes["if"]["category"] == "Control" and [o["port"] for o in nodes["if"]["outputs"]] == ["then", "else", "next"]
    assert {"port": "condition", "type": "boolean", "field": "condition", "label": "Condition"} in nodes["if"]["inputs"]
    assert nodes["and"]["category"] == "Operators" and nodes["has_role"]["category"] == "Sensing"
    assert any(i["port"] == "@member" for i in nodes["add_role"]["inputs"]) and any(i["port"] == "role" for i in nodes["add_role"]["inputs"])
    assert not any(i["port"] == "embed_color" for i in nodes["send_message"]["inputs"])


def test_saved_version_1_automations_become_graphs_once_and_keep_a_backup(storage):
    store.ensure_tables(storage)
    old = rule(steps=[send("hi")])
    with store.connect(storage) as connection:
        connection.execute("INSERT INTO automations (guild_id, name, rule, created_by, updated_by) VALUES (1, 'Old', ?, 5, 5)", (json.dumps(old),))
    assert migrate_v2.migrate(storage) == [1]
    assert migrate_v2.migrate(storage) == []
    saved = store.get(storage, 1, 1)
    assert saved["rule"]["v"] == 2 and steps(saved["rule"])[0]["options"]["content"] == "hi"
    assert store.migration_done(storage, 1, "v2:1")["detail"]["rule"] == old


def test_a_wait_saved_before_the_graphs_still_goes_on(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Old wait", rule(steps=[send("x")]), 5)
    result = asyncio.run(engine.resume(saved, event(), [send("after the old wait")]))
    assert result["status"] == "ok" and [text for _, text in executor.done] == ["after the old wait"]


def test_a_wait_whose_blocks_were_removed_does_not_go_on(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    saved = store.save(storage, 1, "Gone", rule(steps=[send("x")]), 5)
    result = asyncio.run(engine.resume(saved, event(), {"v": 2, "at": "ghost", "stack": []}))
    assert result["status"] == "skipped" and executor.done == []
    assert store.take_due(storage, NOW + timedelta(days=1)) == []
