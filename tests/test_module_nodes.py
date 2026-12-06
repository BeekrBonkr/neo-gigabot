"""Module node customizing (owner decisions 2026-12-05): modules keep their own
code as locked blocks, their settings as knobs, and offer spots (a gate and
After spots) where a server adds a little of its own. Customizations are not
automations: they don't count toward the cap and can't move between spots."""

from __future__ import annotations

import asyncio
import json
import random
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from utils.automations import builtins, graph, hooks, model, store
from utils.automations.engine import Engine, Event
from utils.db import connect

NOW = datetime(2026, 3, 2, 12, 0, tzinfo=timezone.utc)
GATE = builtins.socket_trigger("welcome", "gate")
AFTER = builtins.socket_trigger("welcome", "after")


class Executor:
    def __init__(self):
        self.done, self.pauses = [], []

    async def perform(self, step, event, automation, text):
        self.done.append(step["type"])
        return "done"

    def describe(self, step, event, automation, text):
        return step["type"]

    def editor_problem(self, automation, event):
        return None

    async def paused(self, automation, reason):
        self.pauses.append(reason)


def engine(storage):
    return Engine(storage, Executor(), rng=random.Random(1), now=lambda: NOW)


def gate_rule(is_bot=True):
    """A gate whose Only if says yes when the member is (or isn't) a bot."""
    return {"v": 2, "trigger": {"type": GATE, "options": {}},
            "nodes": [{"id": "c1", "type": "is_bot", "options": {"value": is_bot}}],
            "links": [{"from": "c1", "port": "out", "to": "trigger", "toPort": "only_if"}]}


def after_rule():
    return {"trigger": {"type": AFTER, "options": {}}, "steps": [{"type": "send_message", "options": {"content": "Hi {member.name}"}}]}


def event(kind, member_is_bot=False):
    facts = {"member_id": 5, "member_role_ids": [], "member_bot": member_is_bot, "channel_id": 70}
    return Event(guild_id=1, type=kind, facts=facts, values={"member.name": "Sam"}, summary="test")


# ---------- catalog and wording ----------

def test_every_spot_has_a_hidden_trigger_named_after_its_module_never_an_automation():
    for key, spec in builtins.BUILTINS.items():
        for socket_id in spec["sockets"]:
            trigger = model.TRIGGERS[builtins.socket_trigger(key, socket_id)]
            assert trigger["hidden"] and trigger["group"] == "Modules"
            assert "module" in trigger["label"] and "automation" not in trigger["label"].lower()
    from utils.modules import MODULES

    entries = model.catalog()["builtins"]
    assert {"welcome", "starboard", "tempvoice"} <= {b["key"] for b in entries}
    assert all(b["module"] in MODULES for b in entries)  # every layout is a real module, switched by its switch
    assert builtins.parse_trigger("builtin:welcome:nope") is None and builtins.parse_trigger("message_sent") is None


def test_knobs_are_the_modules_existing_settings_keys():
    from utils.settings import DEFAULT_GUILD_SETTINGS

    for spec in builtins.BUILTINS.values():
        for block in spec["blocks"]:
            for knob in block["knobs"]:
                assert knob in DEFAULT_GUILD_SETTINGS, knob  # never a new or renamed key: servers keep their settings


# ---------- validation ----------

def test_a_gate_only_decides_and_needs_a_condition():
    cleaned, problems = graph.check(gate_rule())
    assert not [p for p in problems if p["level"] == "error"]
    with_block = {**gate_rule(), "nodes": [*gate_rule()["nodes"], {"id": "s1", "type": "send_message", "options": {"content": "x"}}],
                  "links": [*gate_rule()["links"], {"from": "trigger", "port": "next", "to": "s1", "toPort": "in"}]}
    assert any("only decides" in p["message"] for p in graph.check(with_block)[1])
    empty = {"v": 2, "trigger": {"type": GATE, "options": {}}, "nodes": [], "links": []}
    assert any(p["field"] == "only_if" for p in graph.check(empty)[1])


def test_a_customization_has_a_smaller_weight_cap():
    heavy = {"trigger": {"type": AFTER, "options": {}}, "steps": [{"type": "purge", "options": {"count": 5}}, {"type": "rename_channel", "options": {"name": "x"}},
                                                                 {"type": "rename_channel", "options": {"name": "y"}}]}
    problems = graph.check(heavy)[1]
    assert any(p.get("field") == "weight" and "50" in p["message"] for p in problems)


# ---------- storage ----------

def test_customizations_dont_count_toward_the_cap_and_each_spot_holds_one(storage, monkeypatch):
    monkeypatch.setitem(model.LIMITS, "automations_per_guild", 1)
    store.save(storage, 1, "Mine", {"trigger": {"type": "member_join"}, "steps": [{"type": "send_message", "options": {"channel": "9", "content": "hi"}}]}, 7)
    saved = store.save(storage, 1, builtins.addon_name("welcome", "after"), after_rule(), 7)  # the cap is full, a customization still fits
    assert saved["builtin"] == AFTER
    with pytest.raises(store.AutomationError, match="already has a customization"):
        store.save(storage, 1, "Second", after_rule(), 7)
    with pytest.raises(store.AutomationError, match="stays in its spot"):
        store.save(storage, 1, saved["name"], {"trigger": {"type": "member_join"}, "steps": [{"type": "send_message", "options": {"channel": "9", "content": "x"}}]}, 7, saved["id"])
    assert set(store.customizations(storage, 1)) == {AFTER}


def test_old_automations_and_settings_survive_the_new_column(storage):
    """Promotion safety (owner, 2026-12-05): a database from before module
    customizing keeps every row; the new column only adds an empty default."""
    store.ensure_tables(storage)
    with connect(storage) as connection:
        connection.execute("DROP TABLE automations")
        connection.execute("CREATE TABLE automations (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, name TEXT NOT NULL,"
                           " enabled INTEGER NOT NULL DEFAULT 1, rule TEXT NOT NULL, schema_version INTEGER NOT NULL DEFAULT 1,"
                           " created_by INTEGER NOT NULL, updated_by INTEGER NOT NULL, paused_reason TEXT NOT NULL DEFAULT '',"
                           " limit_exempt INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,"
                           " updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, draft_rule TEXT NOT NULL DEFAULT '',"
                           " draft_updated_at TEXT NOT NULL DEFAULT '', published INTEGER NOT NULL DEFAULT 1, draft_name TEXT NOT NULL DEFAULT '')")
        connection.execute("INSERT INTO automations (guild_id, name, rule, created_by, updated_by) VALUES (1, 'Old one', ?, 7, 7)",
                           (json.dumps({"trigger": {"type": "member_join"}, "steps": []}),))
        connection.commit()
    store._ready.clear()
    store.clear_cache()
    entries = store.list_for_guild(storage, 1)
    assert [(e["name"], e["builtin"], e["enabled"]) for e in entries] == [("Old one", "", True)]


# ---------- running ----------

def test_no_gate_lets_the_module_act_and_a_gate_can_stop_it(storage):
    run = engine(storage)
    assert asyncio.run(run.gate(event(GATE))) is True  # nothing in the spot
    store.save(storage, 1, builtins.addon_name("welcome", "gate"), gate_rule(is_bot=False), 7)  # only greet humans
    assert asyncio.run(run.gate(event(GATE, member_is_bot=False))) is True
    assert asyncio.run(run.gate(event(GATE, member_is_bot=True))) is False
    # "skip when" turns it round: a yes makes the module stand down
    assert asyncio.run(run.gate(event(GATE, member_is_bot=False), mode="skip_when")) is False
    logged = store.runs(storage, 1, store.customizations(storage, 1)[GATE]["id"])
    assert [r["status"] for r in logged] == ["skipped", "skipped"]  # only decisions to stand down are logged (audit 4 F-161)


def test_a_broken_gate_never_stops_the_module(storage, monkeypatch):
    run = engine(storage)
    store.save(storage, 1, builtins.addon_name("welcome", "gate"), gate_rule(), 7)

    def boom(*args, **kwargs):
        raise RuntimeError("broken")

    monkeypatch.setattr("utils.automations.engine._only_if", boom)
    assert asyncio.run(run.gate(event(GATE, member_is_bot=False))) is True


def test_a_slow_gate_lets_the_module_act(storage):
    """Audit 4 F-161: the gate has a tight budget of its own that really stops
    it (the old 1.5 s deadline could not interrupt anything), and logs nothing."""
    ticks = iter(range(0, 10_000))
    run = Engine(storage, Executor(), clock=lambda: next(ticks) * 1.0, rng=random.Random(1), now=lambda: NOW)  # every look at the clock: a second on
    store.save(storage, 1, builtins.addon_name("welcome", "gate"), gate_rule(is_bot=True), 7)  # says no for humans
    assert asyncio.run(run.gate(event(GATE, member_is_bot=False))) is True
    assert store.runs(storage, 1, store.customizations(storage, 1)[GATE]["id"]) == []


def test_a_gate_counts_in_the_servers_budgets(storage, monkeypatch):
    run = engine(storage)
    store.save(storage, 1, builtins.addon_name("welcome", "gate"), gate_rule(is_bot=True), 7)
    assert asyncio.run(run.gate(event(GATE, member_is_bot=False))) is False
    assert run.limits.guild_condition_evaluations[1][1] >= 1 and 1 in run.limits.busy_time
    monkeypatch.setitem(model.LIMITS, "condition_evaluations_per_minute_guild", 0)  # the server used its Only if checks up
    assert asyncio.run(run.gate(event(GATE, member_is_bot=False))) is True


def test_a_gate_whose_saver_is_gone_lets_the_module_act(storage):
    """Audit 4 F-162: the saver's rights and the event's channel are checked, as for After spots."""
    store.save(storage, 1, builtins.addon_name("welcome", "gate"), gate_rule(is_bot=True), 7)
    run = engine(storage)
    run.executor.editor_problem = lambda automation, ev: "The person who last saved it is no longer in the server."
    assert asyncio.run(run.gate(event(GATE, member_is_bot=False))) is True
    run.executor.editor_problem = lambda automation, ev: None
    run.executor.event_unseen = lambda automation, ev: "The person who last saved it can't see that channel."
    assert asyncio.run(run.gate(event(GATE, member_is_bot=False))) is True
    assert store.runs(storage, 1, store.customizations(storage, 1)[GATE]["id"]) == []  # nothing about the channel leaks into the log
    del run.executor.event_unseen
    assert asyncio.run(run.gate(event(GATE, member_is_bot=False))) is False


def test_an_after_spot_runs_its_blocks(storage):
    run = engine(storage)
    store.save(storage, 1, builtins.addon_name("welcome", "after"), after_rule(), 7)
    asyncio.run(run.process(event(AFTER)))
    assert run.executor.done == ["send_message"]


def test_the_hooks_fail_open_without_the_automations_cog():
    bot = SimpleNamespace(get_cog=lambda name: None, dispatch=lambda *a, **k: None)
    assert asyncio.run(hooks.gate(bot, SimpleNamespace(id=1), "welcome", member=None)) is True
    sent = []
    bot = SimpleNamespace(dispatch=lambda *a, **k: sent.append((a, k)))
    hooks.after(bot, SimpleNamespace(id=1), "tempvoice", "removed", channel="room")
    assert sent[0][0][:2] == ("automation_hook", builtins.socket_trigger("tempvoice", "removed"))


def test_every_layout_is_whole_and_its_spots_are_wired_into_the_module():
    """Each module's order names its blocks and spots once, and its code asks
    the gate and runs every After spot (a spot nothing calls would never run)."""
    import re
    from pathlib import Path

    code = "\n".join(p.read_text() for folder in ("cogs", "utils") for p in Path(folder).glob("*.py"))
    for key, spec in builtins.BUILTINS.items():
        names = [b["id"] for b in spec["blocks"]] + list(spec["sockets"])
        assert sorted(spec["chain"]) == sorted(names), key
        if "gate" in spec["sockets"]:
            assert re.search(rf'hooks\.gate\([^\n]*?"{key}"', code), f"{key}: nothing asks its gate"
        for socket_id, socket in spec["sockets"].items():
            if socket["kind"] == "after":
                pattern = rf'hooks\.after\([^\n]*?"{key}"' + ("" if socket_id == "after" else rf', "{socket_id}"')
                assert re.search(pattern, code), f"{key}: nothing runs {socket_id}"


# ---------- Call automation and module customizations (audit 4) ----------

def _v2(trigger, nodes, links):
    return {"v": 2, "trigger": {"type": trigger, "options": {}}, "nodes": nodes, "links": links}


def _after_text(text):
    return _v2(AFTER, [{"id": "s1", "type": "send_message", "options": {"channel": "70", "content": text}}],
               [{"from": "trigger", "port": "next", "to": "s1", "toPort": "in"}])


def _call_rule(trigger, target_id):
    return _v2(trigger, [{"id": "r1", "type": "run_automation", "options": {"automation": str(target_id)}}],
               [{"from": "trigger", "port": "next", "to": "r1", "toPort": "in"}])


def test_call_automation_cannot_target_a_customization(storage):
    spot = store.save(storage, 1, builtins.addon_name("welcome", "after"), _after_text("from the spot"), 7)
    with pytest.raises((store.AutomationError, model.RuleError)):
        store.save(storage, 1, "Caller", _call_rule("member_join", spot["id"]), 7)


def test_a_call_to_a_customization_stored_before_the_check_is_refused_when_it_runs(storage):
    spot = store.save(storage, 1, builtins.addon_name("welcome", "after"), _after_text("from the spot"), 7)
    caller = store.save(storage, 1, "Caller", _call_rule("member_join", 999), 7)
    with connect(storage) as connection:  # saved before the save-time check existed
        connection.execute("UPDATE automations SET rule = ? WHERE id = ?", (json.dumps(_call_rule("member_join", spot["id"])), caller["id"]))
    store.clear_cache()
    run = engine(storage)
    outcome = asyncio.run(run.run(store.get(storage, 1, caller["id"]), event("member_join")))
    assert "send_message" not in run.executor.done and outcome["status"] != "ok"


def test_a_spot_cannot_run_automations_while_the_automations_module_is_off(storage):
    from utils.settings import update_guild_settings

    update_guild_settings(storage, 1, {"automations_enabled": False})
    target = store.save(storage, 1, "Target", _v2("member_join", [{"id": "s1", "type": "send_message", "options": {"channel": "70", "content": "automation ran"}}],
                                                 [{"from": "trigger", "port": "next", "to": "s1", "toPort": "in"}]), 7)
    store.save(storage, 1, builtins.addon_name("welcome", "after"), _call_rule(AFTER, target["id"]), 7)
    run = engine(storage)
    asyncio.run(run.process(event(AFTER)))
    assert "send_message" not in run.executor.done
    update_guild_settings(storage, 1, {"automations_enabled": True})
    asyncio.run(run.process(event(AFTER)))
    assert run.executor.done == ["send_message"]  # with the module on, the call goes through


def test_a_spots_broadcast_reaches_no_automation_while_the_automations_module_is_off(storage):
    from utils.settings import update_guild_settings

    update_guild_settings(storage, 1, {"automations_enabled": False})
    listener = {"v": 2, "trigger": {"type": "signal_received", "options": {"signal": "ping"}},
                "nodes": [{"id": "s1", "type": "send_message", "options": {"channel": "70", "content": "heard"}}],
                "links": [{"from": "trigger", "port": "next", "to": "s1", "toPort": "in"}]}
    store.save(storage, 1, "Listener", listener, 7)
    store.save(storage, 1, builtins.addon_name("welcome", "after"),
               _v2(AFTER, [{"id": "f1", "type": "fire_signal", "options": {"signal": "ping"}}], [{"from": "trigger", "port": "next", "to": "f1", "toPort": "in"}]), 7)
    run = engine(storage)
    asyncio.run(run.process(event(AFTER)))
    assert "send_message" not in run.executor.done
