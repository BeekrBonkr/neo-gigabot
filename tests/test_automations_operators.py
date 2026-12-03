"""Operators (node editor v2 plan, new nodes): logic gates, compare, math, text and time."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from test_automations_engine import NOW, FakeExecutor, event, make_engine
from utils.automations import graph, model, store


def said(storage, node_type, options, wires=()):
    """What a message says whose text is wired to one operator. `wires` plugs
    other operators in: (port, type, options)."""
    nodes = [{"id": "op", "type": node_type, "options": options}, {"id": "s", "type": "send_message", "options": {"content": "x"}}]
    links = [{"from": "trigger", "port": "next", "to": "s", "toPort": "in"}, {"from": "op", "port": "out", "to": "s", "toPort": "content"}]
    for n, (port, kind, opts) in enumerate(wires):
        nodes.append({"id": f"w{n}", "type": kind, "options": opts})
        links.append({"from": f"w{n}", "port": "out", "to": "op", "toPort": port})
    rule = {"v": 2, "trigger": {"type": "message_sent", "options": {}}, "nodes": nodes, "links": links}
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    for old in store.list_for_guild(storage, 1):
        store.delete(storage, 1, old["id"])
    store.save(storage, 1, "Op", rule, 5)
    asyncio.run(engine.process(event(content="Hello there")))
    return executor.done[0][1]


@pytest.mark.parametrize("gate, inputs, expected", [
    ("xor", [True, False], "yes"), ("xor", [True, True], "no"), ("xor", [True, True, True], "yes"),
    ("nand", [True, True], "no"), ("nand", [True, False], "yes"), ("nor", [False, False], "yes"), ("nor", [True, False], "no"),
    ("xnor", [True, True], "yes"), ("xnor", [True, False], "no"),
])
def test_logic_gates(storage, gate, inputs, expected):
    options = {"inputs": len(inputs), **{f"in{n + 1}": v for n, v in enumerate(inputs)}}
    assert said(storage, gate, options) == expected


@pytest.mark.parametrize("a, op, b, expected", [
    ("10", "gt", "9", "yes"),     # as numbers, not as text ("10" < "9")
    ("apple", "lt", "Banana", "yes"), ("Sam", "eq", "sam", "yes"), ("3", "ne", "3.0", "no"), ("2", "le", "2", "yes"), ("x", "ge", "y", "no"),
])
def test_compare(storage, a, op, b, expected):
    assert said(storage, "compare", {"a": a, "op": op, "b": b}) == expected


@pytest.mark.parametrize("op, a, b, expected", [
    ("add", 2, 3, "5"), ("subtract", 2, 3, "-1"), ("multiply", 2.5, 4, "10"), ("divide", 7, 2, "3.5"), ("divide", 1, 0, "0"),
    ("modulo", 7, 3, "1"), ("power", 2, 10, "1024"), ("power", 10, 400, "0"), ("min", 2, 3, "2"), ("max", 2, 3, "3"),
    ("round", 2.5, 0, "2"), ("floor", 2.7, 0, "2"), ("ceil", 2.1, 0, "3"), ("abs", -4, 0, "4"), ("sqrt", 9, 0, "3"), ("sqrt", -1, 0, "0"),
    ("percent", 10, 50, "5"), ("random", 4, 4, "4"),
])
def test_math(storage, op, a, b, expected):
    assert said(storage, "math", {"op": op, "a": a, "b": b}) == expected


def test_text_operators(storage):
    assert said(storage, "join", {"a": "Hello", "b": "world", "separator": ", "}) == "Hello, world"
    assert said(storage, "text_length", {"text": "four"}) == "4"
    assert said(storage, "text_test", {"text": "Hello there", "op": "starts", "pattern": "hello"}) == "yes"
    assert said(storage, "text_test", {"text": "Hello there", "op": "regex", "pattern": r"th[aeiou]re"}) == "yes"
    assert said(storage, "text_replace", {"text": "a-b-A", "find": "a", "with": "{var.x}"}) == "{var.x}-b-{var.x}"
    assert said(storage, "text_case", {"op": "title", "text": "hello there"}) == "Hello There"
    assert said(storage, "letter_of", {"index": 2, "text": "abc"}) == "b"
    assert said(storage, "letter_of", {"index": 9, "text": "abc"}) == ""
    assert said(storage, "split_part", {"text": "a,b,c", "separator": ",", "index": 3}) == "c"


def test_a_wired_regex_is_matched_as_plain_text(storage):
    # the message's own text ("Hello there") as the pattern: never run as a regular expression
    rule_said = said(storage, "text_test", {"text": "Hello there", "op": "regex"},
                     wires=[("pattern", "join", {"a": "(a+)+$", "b": ""})])
    assert rule_said == "no"
    with pytest.raises(model.RuleError, match="pattern"):
        model.validate_rule({"v": 2, "trigger": {"type": "message_sent", "options": {}},
                             "nodes": [{"id": "t", "type": "text_test", "options": {"op": "regex", "pattern": "(unclosed"}},
                                       {"id": "s", "type": "send_message", "options": {"content": "x"}}],
                             "links": [{"from": "trigger", "port": "next", "to": "s", "toPort": "in"},
                                       {"from": "t", "port": "out", "to": "s", "toPort": "content"}]})


def test_time_operators(storage):
    now = int(NOW.timestamp())
    assert said(storage, "time_now", {}) == str(now)
    stamp = int(datetime(2026, 12, 3, 14, 30, tzinfo=timezone.utc).timestamp())  # a Thursday
    assert said(storage, "time_part", {"part": "hour", "time": stamp, "timezone": "Europe/Lisbon"}) == "14"
    assert said(storage, "time_part", {"part": "weekday", "time": stamp, "timezone": "UTC"}) == "4"
    assert said(storage, "time_format", {"time": stamp, "style": "date"}) == f"<t:{stamp}:D>"
    assert said(storage, "time_since", {"time": now - 90}) == "90"
    assert said(storage, "time_add", {"time": stamp, "amount": 2, "unit": "days"}) == str(stamp + 2 * 86400)
    assert said(storage, "time_part", {"part": "hour"}, wires=[("time", "time_now", {})]) == str(NOW.hour)


def test_every_operator_is_in_the_catalog_under_operators():
    nodes = model.catalog()["nodes"]
    for node_type in graph.OPERATORS:
        if node_type in ("get_variable", "number"):
            assert nodes[node_type]["category"] == "Variables"
            continue
        if node_type in graph.INFO:
            assert nodes[node_type]["category"] == "Sensing"
            continue
        assert nodes[node_type]["category"] == "Operators" and nodes[node_type]["help"], node_type
    assert nodes["math"]["outputs"] == [{"port": "out", "type": "number"}] and nodes["join"]["outputs"][0]["type"] == "text"
    assert {i["port"] for i in nodes["math"]["inputs"]} == {"a", "b"}  # the operation is a dropdown, not a socket


def test_number_block_gives_its_number(storage):
    assert said(storage, "number", {"value": 42}) == "42"
    assert said(storage, "number", {"value": -7}) == "-7"
    assert said(storage, "math", {"op": "multiply"}, wires=[("a", "number", {"value": 6}), ("b", "number", {"value": 7})]) == "42"


def test_number_block_is_a_value_with_no_inputs():
    spec = graph.node_catalog()["number"]
    assert spec["kind"] == "reporter" and spec["category"] == "Variables"
    assert spec["inputs"] == [] and spec["outputs"] == [{"port": "out", "type": "number"}]
    rule = {"v": 2, "trigger": {"type": "message_sent", "options": {}},
            "nodes": [{"id": "n", "type": "number", "options": {"value": "12.5"}}, {"id": "s", "type": "send_message", "options": {"content": "x"}}],
            "links": [{"from": "trigger", "port": "next", "to": "s", "toPort": "in"}, {"from": "n", "port": "out", "to": "s", "toPort": "content"}]}
    _cleaned, problems = graph.check(rule)
    assert any(p["node"] == "n" and "whole number" in p["message"] for p in problems)
