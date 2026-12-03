"""Fixes from the 2026-12-03 review of node editor v2 (bot side)."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace as NS

from test_automations_engine import FakeExecutor, event, make_engine
from utils.automations import graph, sensing, store
from utils.automations.flow import as_number, for_field


def g(nodes, links, trigger="message_sent"):
    return {"v": 2, "trigger": {"type": trigger, "options": {}}, "nodes": nodes, "links": links}


def flow(a, b, port="next"):
    return {"from": a, "port": port, "to": b, "toPort": "in"}


def data(a, port, b, to_port):
    return {"from": a, "port": port, "to": b, "toPort": to_port}


def send(node_id, text):
    return {"id": node_id, "type": "send_message", "options": {"content": text}}


def test_a_wired_regex_pattern_is_plain_text(storage):
    """A member's text can't be a slow regular expression; it is matched as written."""
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    slow = "(x+x+)+$" + "x" * 30 + "!"
    rule = g([{"id": "j", "type": "join", "options": {"a": slow, "b": ""}},
              {"id": "c", "type": "message_text", "options": {"match": "regex", "text": ""}},
              {"id": "i", "type": "if", "options": {}}, send("y", "yes"), send("n", "no")],
             [data("j", "out", "c", "text"), data("c", "out", "i", "condition"), flow("trigger", "i"), flow("i", "y", "then"), flow("i", "n", "else")])
    store.save(storage, 1, "Regex", rule, 5)
    began = time.monotonic()
    asyncio.run(engine.process(event(content=slow)))
    assert time.monotonic() - began < 2 and executor.done == [("send_message", "yes")]  # it contains itself, read literally


def test_ping_roles_takes_only_a_typed_value():
    assert "ping_roles" not in [i.get("field") for i in graph.inputs_of("send_message")]


def test_a_branch_that_meets_its_ifs_next_runs_it_once(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    rule = g([{"id": "i", "type": "if", "options": {"condition": True}}, send("a", "A"), send("n", "N")],
             [flow("trigger", "i"), flow("i", "a", "then"), flow("a", "n"), flow("i", "n")])
    store.save(storage, 1, "Meet", rule, 5)
    asyncio.run(engine.process(event()))
    assert [t for _, t in executor.done] == ["A", "N"]


def test_numbers_are_always_finite():
    assert as_number("nan") == 0.0 and as_number("1e999") == 1e15 and as_number(float("-inf")) == -1e15
    assert for_field({"kind": "duration", "min": 60, "max": 600}, "inf") == 600


def test_find_ignores_digits_int_refuses():
    guild = NS(get_member=lambda _id: None, members=[NS(name="²", display_name="", global_name=None)])
    assert sensing.find("member", "²", guild).name == "²"  # by name, without int() raising


def test_a_condition_on_an_empty_wire_is_no(storage):
    """has role, wired from a find that found nobody, doesn't check the author instead."""
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    rule = g([{"id": "f", "type": "find_member", "options": {"query": "nobody here"}},
              {"id": "c", "type": "is_bot", "options": {"value": False}},
              {"id": "i", "type": "if", "options": {}}, send("y", "yes"), send("n", "no")],
             [data("f", "out", "c", "@member"), data("c", "out", "i", "condition"), flow("trigger", "i"), flow("i", "y", "then"), flow("i", "n", "else")])
    store.save(storage, 1, "Empty", rule, 5)
    asyncio.run(engine.process(event()))
    assert executor.done == [("send_message", "no")]
