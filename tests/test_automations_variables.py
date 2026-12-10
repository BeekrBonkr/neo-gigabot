"""Variables (owner decision 2026-12-03): Local (one run), Global (one value
per server) and Per-member (one value per member), declared on the server's
Variables page with a type and a starting value."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from test_automations_bridge import GUILD, MANAGER, SAM, run
from test_automations_engine import FakeExecutor, event, make_engine, rule
from utils.automations import graph, model, store


def send(text):
    return {"type": "send_message", "options": {"content": text}}


def setv(name, value, scope="local"):
    return {"type": "set_variable", "options": {"name": name, "scope": scope, "value": value}}


def g(nodes, links, trigger="message_sent", options=None):
    return {"v": 2, "trigger": {"type": trigger, "options": options or {}}, "nodes": nodes, "links": links}


def flow(a, b, port="next"):
    return {"from": a, "port": port, "to": b, "toPort": "in"}


def data(a, port, b, to_port):
    return {"from": a, "port": port, "to": b, "toPort": to_port}


def test_a_local_variable_lives_for_one_run_and_is_never_stored(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    store.save(storage, 1, "Local", rule(steps=[setv("greeting", "hi {member.name}"), send("{local.greeting}!"),
                                               {"type": "change_variable", "options": {"name": "n", "scope": "local", "amount": 2}},
                                               {"type": "change_variable", "options": {"name": "n", "scope": "local", "amount": 3}},
                                               send("n={local.n}")]), 5)
    asyncio.run(engine.process(event()))
    asyncio.run(engine.process(event()))
    assert [t for _, t in executor.done] == ["hi Sam!", "n=5", "hi Sam!", "n=5"]  # starts again every run
    assert store.list_values(storage, 1) == [] and store.variable_defs(storage, 1) == []


def test_a_local_variable_survives_a_wait_but_not_a_call(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    helper = store.save(storage, 1, "Helper", rule("signal_received", options={"signal": "x"}, steps=[send("helper sees [{local.secret}]")]), 5)
    saved = store.save(storage, 1, "Waits", rule(steps=[setv("secret", "42"), {"type": "run_automation", "options": {"automation": str(helper["id"])}},
                                                        {"type": "wait", "options": {"seconds": 60}}, send("later {local.secret}")]), 5)
    asyncio.run(engine.process(event()))
    assert [t for _, t in executor.done] == ["helper sees [{local.secret}]"]
    due = store.take_due(storage, engine.now() + timedelta(days=1))[0]
    asyncio.run(engine.resume(store.get(storage, 1, saved["id"]), engine_event(due), due["steps"]))
    assert executor.done[-1] == ("send_message", "later 42")


def engine_event(due):
    """The event a wait put aside, as the bot rebuilds it (its plain values and facts)."""
    from utils.automations.engine import Event

    saved = due["event"]
    return Event(guild_id=1, type=saved["type"], facts=saved["facts"], values=saved["values"], summary=saved["summary"])


def test_a_declared_variable_has_a_type_and_a_starting_value(storage):
    store.define_variable(storage, 1, "Coins", "member", "number", "10", 5)
    store.define_variable(storage, 1, "open", "server", "boolean", "yes", 5)
    assert store.variable_defs(storage, 1) == [{"name": "coins", "scope": "member", "kind": "number", "default": "10", "auto": False},
                                               {"name": "open", "scope": "server", "kind": "boolean", "default": "true", "auto": False}]
    with pytest.raises(store.AutomationError, match="must be a number"):
        store.define_variable(storage, 1, "bad", "server", "number", "lots", 5)
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    store.save(storage, 1, "Pay", rule(steps=[{"type": "change_variable", "options": {"name": "coins", "scope": "member", "amount": 5}},
                                             setv("open", "0", "server"), send("{member.var.coins} {var.open}")]), 5)
    asyncio.run(engine.process(event()))
    assert executor.done == [("send_message", "15 false")]  # from 10; "0" kept as a yes/no


def test_get_variable_gives_the_declared_type_into_a_wire(storage):
    store.define_variable(storage, 1, "limit", "server", "number", "3", 5)
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    rule2 = g([{"id": "v", "type": "get_variable", "options": {"name": "limit", "scope": "server"}},
               {"id": "i", "type": "if", "options": {}}, {"id": "y", **send("yes")}],
              [data("v", "out", "i", "condition"), flow("trigger", "i"), flow("i", "y", "then")])
    store.save(storage, 1, "Typed", rule2, 5)
    asyncio.run(engine.process(event()))
    assert executor.done == [("send_message", "yes")]  # the number 3 is a yes
    catalog = model.catalog()["nodes"]["get_variable"]
    assert catalog["category"] == "Variables" and catalog["outputs"] == [{"port": "out", "type": "any"}]
    assert model.catalog()["nodes"]["set_variable"]["fields"][1]["choices"] == ["local", "server", "member"]


def test_publishing_declares_the_variables_it_uses_and_drafts_do_not(storage):
    store.save_draft(storage, 1, "Draft", rule(steps=[setv("seen", "x", "server")]), 5)
    assert store.variable_defs(storage, 1) == []
    store.save(storage, 1, "Count", rule(steps=[{"type": "change_variable", "options": {"name": "hits", "scope": "server", "amount": 1}},
                                               send("{member.var.badge}"), setv("tmp", "x")]), 5)
    assert {(d["name"], d["scope"], d["kind"]) for d in store.variable_defs(storage, 1)} == {("hits", "server", "number"), ("badge", "member", "text")}
    listing = {v["name"]: v for v in store.list_variables(storage, 1)}
    assert listing["hits"]["used_by"] == ["Count"] and listing["seen"]["declared"] is False and "tmp" not in listing


def test_deleting_and_resetting_variables(storage):
    saved = store.save(storage, 1, "Count", rule(steps=[{"type": "change_variable", "options": {"name": "hits", "scope": "server", "amount": 1}}]), 5)
    store.set_value(storage, 1, None, "hits", "7")
    with pytest.raises(store.AutomationError, match="uses this variable"):
        store.delete_variable(storage, 1, "hits")
    with pytest.raises(store.AutomationError, match="before changing"):
        store.define_variable(storage, 1, "hits", "member", "number", "", 5)
    assert store.reset_variable(storage, 1, "hits") == 1 and store.list_values(storage, 1) == []
    store.define_variable(storage, 1, "hits", "server", "number", "100", 5)  # saved on the Variables page: the server's own now
    other = store.save(storage, 1, "Other", rule(steps=[setv("gone", "x", "server")]), 5)
    store.delete(storage, 1, saved["id"])
    store.delete(storage, 1, other["id"])
    assert [d["name"] for d in store.variable_defs(storage, 1)] == ["hits"]  # an auto-declared one goes with its only automation
    store.delete_variable(storage, 1, "hits")
    assert store.variable_defs(storage, 1) == []


def test_the_variables_page_through_the_website(storage):
    async def scenario(w, get, post):
        status, _ = await get(f"/v1/guilds/{GUILD}/automation-variables", user_id=SAM)
        assert status == 403
        status, reply = await post_vars(w, MANAGER, action="define", name="Score", scope="server", kind="number", default="0")
        assert status == 200 and reply["variable"]["name"] == "score"
        status, reply = await post_vars(w, MANAGER, action="set", name="score", value="12.0")
        assert status == 200
        status, listing = await get(f"/v1/guilds/{GUILD}/automation-variables", user_id=MANAGER)
        assert listing["variables"][0] == {"name": "score", "scope": "server", "kind": "number", "default": "0", "declared": True,
                                           "value": "12", "members": 0, "used_by": [], "auto": False}
        status, reply = await post_vars(w, MANAGER, action="reset", name="score")
        assert status == 200 and store.list_values(w.storage, GUILD) == []
        status, reply = await post_vars(w, MANAGER, action="define", name="Bad name!", scope="server", kind="text")
        assert status == 400
        status, reply = await post_vars(w, MANAGER, action="delete", name="ghost")
        assert status == 404
        status, reply = await post_vars(w, MANAGER, action="delete", name="score")
        assert status == 200 and store.variable_defs(w.storage, GUILD) == []

    run(storage, scenario)


async def post_vars(w, user_id, **body):
    """A POST to the Variables page's address (run() only posts to the automations one)."""
    from aiohttp.test_utils import TestClient, TestServer
    from test_automations_bridge import AUTH

    body = {"user_id": user_id, **body}
    async with TestClient(TestServer(w.cog.build_app())) as client:
        response = await client.post(f"/v1/guilds/{GUILD}/automation-variables", headers=AUTH, json=body)
        return response.status, await response.json()


# ---------- a variable used only inside {math:...} (audit 4 F-166) ----------

def test_math_reads_a_stored_variable_used_only_inside_the_sum(storage):
    executor = FakeExecutor()
    engine = make_engine(storage, executor)
    store.set_value(storage, 1, None, "score", "7")
    store.save(storage, 1, "Stats", rule(steps=[{"type": "send_message", "options": {"content": "Score next: {math:var.score + 1}"}}]), 5)
    asyncio.run(engine.process(event()))
    assert executor.done == [("send_message", "Score next: 8")]


def test_a_variable_used_only_in_a_sum_cannot_be_deleted(storage):
    store.define_variable(storage, 1, "score", "server", "number", "0", 5)
    store.save(storage, 1, "Stats", rule(steps=[{"type": "send_message", "options": {"content": "{math:var.score * 2}"}}]), 5)
    with pytest.raises(store.AutomationError):
        store.delete_variable(storage, 1, "score")


def test_sums_name_their_variables_with_the_right_scope():
    text = rule(steps=[send("{math:var.a + member.var.b * 2} {math:max(var.c, 1)} {math:local.d + 1}")])
    assert store.variable_uses(text) == {"a": "server", "b": "member", "c": "server"}
    assert {"a", "b", "c"} <= store.variable_names(text)


def test_a_sticky_note_does_not_count_as_using_a_variable(storage):
    """A note that mentions {var.x} neither declares it nor keeps it from being deleted (audit 4 F-184)."""
    store.define_variable(storage, 1, "score", "server", "number", "0", 5)
    note = {"id": "n", "type": "comment", "options": {"text": "Old version used {var.score}; this one doesn't."}}
    hello = g([note, {"id": "s", **send("hi")}], [flow("trigger", "s")])
    assert store.variable_uses(hello) == {} and store.variable_names(hello) == set()
    store.save(storage, 1, "Hello", hello, 5)
    store.delete_variable(storage, 1, "score")
    assert store.variable_defs(storage, 1) == []

