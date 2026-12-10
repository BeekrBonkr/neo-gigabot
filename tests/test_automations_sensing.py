"""Sensing info and find nodes (node editor v2 plan, new nodes)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest

from test_automations_engine import NOW, FakeExecutor, event, make_engine
from utils.automations import graph, model, sensing, store

EVERYONE = NS(id=1, name="@everyone", position=0, is_default=lambda: True)
MOD = NS(id=2, name="Mod", position=5, is_default=lambda: False, mention="<@&2>", members=[1, 2, 3], color="#ff0000")
HELPER = NS(id=3, name="Helper", position=2, is_default=lambda: False, mention="<@&3>", members=[], color="#00ff00")
SAM = NS(id=5, name="sam", display_name="Sam!", mention="<@5>", bot=False, premium_since=None, roles=[EVERYONE, HELPER, MOD],
         created_at=NOW - timedelta(days=400), joined_at=NOW - timedelta(days=10), timed_out_until=NOW + timedelta(minutes=5))
GENERAL = NS(id=70, name="general", mention="<#70>", category=NS(name="Chat"))
GUILD = NS(id=1, name="Server", member_count=42, premium_tier=2, premium_subscription_count=9, members=[SAM], channels=[GENERAL],
           roles=[EVERYONE, HELPER, MOD], get_member={5: SAM}.get, get_channel={70: GENERAL}.get, get_role={2: MOD, 3: HELPER}.get)


def said(storage, nodes, links, kind="message_sent", executor=None, **objects):
    rule = {"v": 2, "trigger": {"type": kind, "options": {}}, "nodes": [*nodes, {"id": "s", "type": "send_message", "options": {"content": "x"}}],
            "links": [{"from": "trigger", "port": "next", "to": "s", "toPort": "in"}, *links]}
    executor = executor or FakeExecutor()
    engine = make_engine(storage, executor)
    for old in store.list_for_guild(storage, 1):
        store.delete(storage, 1, old["id"])
    store.save(storage, 1, "Sense", rule, 5)
    ev = event(kind)
    ev.objects.update({"guild": GUILD, "member": SAM, "channel": GENERAL, **objects})
    asyncio.run(engine.process(ev))
    return executor.done[0][1]


def into_text(node_id, port):
    return {"from": node_id, "port": port, "to": "s", "toPort": "content"}


@pytest.mark.parametrize("port, expected", [
    ("name", "sam"), ("nickname", "Sam!"), ("mention", "<@5>"), ("account_days", "400"), ("server_days", "10"), ("is_bot", "no"),
    ("top_role", "<@&2>"), ("role_count", "2"), ("timed_out", "yes"),
])
def test_member_info_reads_the_events_member(storage, port, expected):
    assert said(storage, [{"id": "m", "type": "member_info", "options": {}}], [into_text("m", port)]) == expected


def test_info_reads_a_wired_target_and_a_missing_one_gives_empty_values(storage):
    message = NS(id=9, content="see https://x.test", author=SAM, channel=GENERAL, attachments=[], mentions=[1, 2])
    nodes = [{"id": "g", "type": "message_info", "options": {}}, {"id": "m", "type": "member_info", "options": {}}]
    links = [{"from": "g", "port": "author", "to": "m", "toPort": "@member"}, into_text("m", "nickname")]
    assert said(storage, nodes, links, message=message) == "Sam!"
    assert said(storage, [{"id": "g", "type": "message_info", "options": {}}], [into_text("g", "has_link")], message=message) == "yes"
    assert said(storage, [{"id": "g", "type": "message_info", "options": {}}], [into_text("g", "mentions")], message=message) == "2"
    assert said(storage, [{"id": "g", "type": "message_info", "options": {}}], [into_text("g", "text")], message=None) == ""


def test_server_channel_and_role_info(storage):
    assert said(storage, [{"id": "g", "type": "server_info", "options": {}}], [into_text("g", "boost_level")]) == "2"
    assert said(storage, [{"id": "c", "type": "channel_info", "options": {}}], [into_text("c", "category")]) == "Chat"
    nodes = [{"id": "m", "type": "member_info", "options": {}}, {"id": "r", "type": "role_info", "options": {}}]
    links = [{"from": "m", "port": "top_role", "to": "r", "toPort": "@role"}, into_text("r", "member_count")]
    assert said(storage, nodes, links) == "3"


def test_find_by_mention_id_or_name(storage):
    assert sensing.find("role", "mod", GUILD) is MOD and sensing.find("role", "<@&3>", GUILD) is HELPER
    assert sensing.find("member", "sam!", GUILD) is SAM and sensing.find("channel", "#general", GUILD) is GENERAL
    assert sensing.find("member", "nobody", GUILD) is None and sensing.find("role", "", GUILD) is None
    nodes = [{"id": "f", "type": "find_role", "options": {"query": "helper"}}]
    assert said(storage, nodes, [into_text("f", "out")]) == "<@&3>"


def test_the_executor_adds_warnings(storage):
    class Counting(FakeExecutor):
        def info(self, kind, value, event):
            return {"warnings": 3.0} if kind == "member" else {}

    assert said(storage, [{"id": "m", "type": "member_info", "options": {}}], [into_text("m", "warnings")], executor=Counting()) == "3"


def test_info_nodes_in_the_catalog_and_a_role_needs_one():
    nodes = model.catalog()["nodes"]
    assert nodes["member_info"]["category"] == "Sensing" and nodes["member_info"]["inputs"] == [{"port": "@member", "type": "member", "label": "Member"}]
    assert {"port": "top_role", "type": "role", "label": "Highest role"} in nodes["member_info"]["outputs"]
    assert nodes["find_channel"]["outputs"] == [{"port": "out", "type": "channel"}]
    rule = {"v": 2, "trigger": {"type": "message_sent", "options": {}},
            "nodes": [{"id": "r", "type": "role_info", "options": {}}, {"id": "s", "type": "send_message", "options": {"content": "x"}}],
            "links": [{"from": "trigger", "port": "next", "to": "s", "toPort": "in"}, into_text("r", "name")]}
    problems = graph.check(rule)[1]
    assert any(p["node"] == "r" and p["level"] == "error" for p in problems)  # a message has no role of its own
