"""Control nodes from the node editor v2 plan: the Failed path on blocks that
act on Discord, Comment notes, and Wait until."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from test_automations_engine import NOW, FakeExecutor, event, make_engine
from utils.automations import graph, model, store


def g(nodes, links, trigger="message_sent"):
    return {"v": 2, "trigger": {"type": trigger, "options": {}}, "nodes": nodes, "links": links}


def flow(a, b, port="next"):
    return {"from": a, "port": port, "to": b, "toPort": "in"}


def send(node_id, text):
    return {"id": node_id, "type": "send_message", "options": {"content": text}}


def test_a_failed_block_can_go_the_failed_way(storage):
    executor = FakeExecutor()
    executor.fail_on = "add_role"
    engine = make_engine(storage, executor)
    rule = g([{"id": "a", "type": "add_role", "options": {"role": "3"}}, send("ok", "gave it"), send("no", "couldn't: {member.name}"), send("end", "after")],
             [flow("trigger", "a"), flow("a", "ok"), flow("a", "no", "failed"), flow("no", "end")])
    store.save(storage, 1, "Careful", rule, 5)
    result = asyncio.run(engine.process(event()))[0]
    assert result["status"] == "ok" and [t for _, t in executor.done] == ["couldn't: Sam", "after"]
    first = result["detail"]["steps"][0]
    assert first["ok"] is False and first["handled"] is True and "Manage Roles" in first["result"]


def test_without_a_failed_wire_a_failure_still_stops_the_run(storage):
    executor = FakeExecutor()
    executor.fail_on = "add_role"
    engine = make_engine(storage, executor)
    store.save(storage, 1, "Plain", g([{"id": "a", "type": "add_role", "options": {"role": "3"}}, send("ok", "gave it")],
                                      [flow("trigger", "a"), flow("a", "ok")]), 5)
    assert asyncio.run(engine.process(event()))[0]["status"] == "failed" and executor.done == []


def test_only_blocks_that_act_on_discord_have_a_failed_way():
    assert [o["port"] for o in graph.outputs_of("kick_member") if o["type"] == "flow"] == ["next", "failed"]
    for node_type in ("wait", "set_variable", "run_automation", "if"):
        assert "failed" not in [o["port"] for o in graph.outputs_of(node_type)], node_type


def test_a_comment_is_kept_and_never_runs(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    rule = g([{"id": "n", "type": "comment", "options": {"text": "Greets people; ask Sam before changing"}}, send("s", "hi")], [flow("trigger", "s")])
    cleaned, problems = graph.check(rule)
    assert problems == [] and cleaned["nodes"][0] == {"id": "n", "type": "comment", "options": {
        "text": "Greets people; ask Sam before changing", "color": "yellow", "w": 280, "h": 200}}
    assert graph.weight(cleaned) == 6 and graph.category_of("comment") == "Control"
    store.save(storage, 1, "Noted", rule, 5)
    asyncio.run(engine.process(event()))
    assert executor.done == [("send_message", "hi")]
    assert model.catalog()["nodes"]["comment"]["kind"] == "note"


def test_a_sticky_note_keeps_markdown_size_and_color():
    text = "# Greeter\n\n  - **ask Sam** first\n" + "x" * 3000
    rule = g([{"id": "n", "type": "comment", "options": {"text": text, "color": "blue", "w": 500, "h": 320}}, send("s", "hi")], [flow("trigger", "s")])
    cleaned, problems = graph.check(rule)
    assert problems == [] and cleaned["nodes"][0]["options"] == {"text": text, "color": "blue", "w": 500, "h": 320}
    _cleaned, problems = graph.check(g([{"id": "n", "type": "comment", "options": {"color": "red", "w": 5}}, send("s", "hi")], [flow("trigger", "s")]))
    assert {p["field"] for p in problems if p["node"] == "n"} == {"color", "w"}


def test_wait_until_waits_for_the_next_time_the_clock_shows_it(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    at = (NOW + timedelta(hours=3)).strftime("%H:%M")
    rule = g([{"id": "w", "type": "wait_until", "options": {"at": at, "timezone": "UTC"}}, send("s", "later")], [flow("trigger", "w"), flow("w", "s")])
    saved = store.save(storage, 1, "Evening", rule, 5)
    assert asyncio.run(engine.process(event()))[0]["status"] == "waiting"
    due = store.take_due(storage, NOW + timedelta(days=2))
    assert len(due) == 1 and due[0]["steps"]["at"] == "s"
    run_at = due[0]["run_at"]
    assert str(run_at).startswith((NOW + timedelta(hours=3)).replace(second=0, microsecond=0).strftime("%Y-%m-%d %H:%M"))
    bad = g([{"id": "w", "type": "wait_until", "options": {"at": "7pm"}}, send("s", "x")], [flow("trigger", "w"), flow("w", "s")])
    assert any(p["field"] == "at" for p in graph.check(bad)[1])
    assert saved
