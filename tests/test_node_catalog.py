"""Every node type the editor offers, straight from the catalogs (owner, 2026-12-06):
model.TRIGGERS, model.CONDITIONS, model.STEPS, graph.OPERATORS and builtins.BUILTINS.

- every type: an example of it validates, sits in a graph that compiles, and saves and loads unchanged;
- every action: runs through the engine against a fake server and does what it says;
- every condition: a case where it says yes and one where it says no.

Events and module spots are in test_node_events.py. node_coverage.py lists, for every
type, the test that shows what it does; test_every_node_type_has_a_test fails when a
new type is added without one."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import discord
import pytest

from cogs.automations import build_event
from nodeworld import Person, World, command_use
from node_coverage import COVERED, UNTESTABLE
from utils.automations import builtins, graph, model, store
from utils.warnings import count_warnings

HERE = Path(__file__).resolve().parent
CATALOGS = {"events": model.TRIGGERS, "conditions": model.CONDITIONS, "actions": model.STEPS, "operators": graph.OPERATORS,
            "modules": builtins.BUILTINS}

# ---------- example options from a type's fields ----------

EXAMPLES = {"tag": "rules", "tags": ["rules"], "form": "4", "channel": "70", "channels": ["70"], "role": "1", "roles": ["1"], "text": "hello", "template": "Hi {member.name}",
            "emoji": "👍", "name": "count", "timezone": "UTC", "duration": 60, "integer": 1, "number": 1, "decimal": 1}
# a few fields need one particular kind of value
SPECIAL = {("post_answers", "where"): "dm", ("wait_until", "at"): "09:00", ("move_voice", "channel"): "80", ("weekday", "days"): ["mon"], ("time_between", "end"): 23,
           ("music_volume", "percent"): 50, ("chance", "percent"): 50, ("run_command", "command"): "warn", ("music_play", "query"): "lofi",
           ("run_automation", "automation"): "Other", ("button_pressed", "label"): "Press",
           **{(t, "content"): "Hi {member.name}" for t in ("send_message", "reply", "dm_member")}}


def example_options(node_type, spec):
    options = {}
    for spec_field in spec.get("fields", []):
        key = (node_type, spec_field["key"])
        if key in SPECIAL:
            options[spec_field["key"]] = SPECIAL[key]
        elif spec_field.get("required"):
            options[spec_field["key"]] = EXAMPLES.get(spec_field["kind"], spec_field.get("default"))
    return options


def send(node_id="s", content="Hi {member.name}"):
    return {"id": node_id, "type": "send_message", "options": {"channel": "70", "content": content}}


def flow(a, b, port="next"):
    return {"from": a, "port": port, "to": b, "toPort": "in"}


def graph_with(kind, node_type):
    """The smallest graph a node of this type belongs in."""
    if kind == "events":
        spec = model.TRIGGERS[node_type]
        trigger = {"type": node_type, "options": example_options(node_type, spec)}
        if builtins.is_gate(node_type):  # a gate only decides: one condition into Only if
            return {"v": 2, "trigger": trigger, "nodes": [{"id": "c", "type": "chance", "options": {"percent": 50}}],
                    "links": [{"from": "c", "port": "out", "to": "trigger", "toPort": "only_if"}]}
        if node_type in model.DECIDING_TRIGGERS:
            return {"v": 2, "trigger": trigger, "nodes": [{"id": "b", "type": "block_command", "options": {}}], "links": [flow("trigger", "b")]}
        return {"v": 2, "trigger": trigger, "nodes": [send()], "links": [flow("trigger", "s")]}
    spec = CATALOGS[kind][node_type]
    trigger_type = ("command_used" if node_type == "command_option" else "command_before" if node_type == "block_command"
                    else "role_added" if spec.get("needs") == "role" else "form_submitted" if spec.get("needs") == "response" else "message_sent")
    node = {"id": "n", "type": node_type, "options": example_options(node_type, spec)}
    if node_type == "run_command":
        node["args"] = {"user": "{member}", "reason": "Too loud"}
    trigger = {"type": trigger_type, "options": {}}
    if kind == "conditions":
        return {"v": 2, "trigger": trigger, "nodes": [node, send()],
                "links": [{"from": "n", "port": "out", "to": "trigger", "toPort": "only_if"}, flow("trigger", "s")]}
    if kind == "operators":
        port = graph.outputs_of(node_type)[0]["port"]
        return {"v": 2, "trigger": trigger, "nodes": [node, send()],
                "links": [flow("trigger", "s"), {"from": "n", "port": port, "to": "s", "toPort": "content"}]}
    if node_type == "block_command":
        return {"v": 2, "trigger": trigger, "nodes": [node], "links": [flow("trigger", "n")]}
    return {"v": 2, "trigger": trigger, "nodes": [node, send()], "links": [flow("trigger", "n"), flow("n", "s")]}


ALL_TYPES = [(kind, key) for kind in ("events", "conditions", "actions", "operators") for key in CATALOGS[kind]]


@pytest.mark.parametrize("kind, node_type", ALL_TYPES, ids=[f"{k}:{t}" for k, t in ALL_TYPES])
def test_every_type_validates_compiles_and_saves_unchanged(storage, kind, node_type):
    world = World(storage)
    rule = graph_with(kind, node_type)
    if node_type == "run_automation":
        other = world.save({"v": 2, "trigger": {"type": "signal_received", "options": {"signal": "x"}}, "nodes": [send()], "links": [flow("trigger", "s")]}, "Other")
        rule["nodes"][0]["options"]["automation"] = str(other["id"])
    if node_type == "run_command":
        from command_tree import bind_real_tree

        bind_real_tree()
    cleaned, problems = graph.check(rule)
    errors = [p for p in problems if p["level"] == "error"]
    assert not errors, errors
    assert graph.flow_order(cleaned) is not None  # compiles into the order it runs in
    name = builtins.addon_name(*builtins.parse_trigger(node_type)) if builtins.is_socket(node_type) else "Node"
    saved = world.save(rule, name)
    loaded = store.get(storage, world.guild.id, saved["id"])
    assert loaded["rule"] == cleaned, "the rule changed on its way through the database"
    assert graph.check(loaded["rule"])[0] == cleaned  # and checking it again changes nothing


@pytest.mark.parametrize("key", list(builtins.BUILTINS))
def test_every_module_layout_has_its_spots_and_blocks(key):
    spec = builtins.BUILTINS[key]
    assert spec["sockets"], f"{key} has no spots"
    for socket_id in spec["sockets"]:
        assert builtins.socket_trigger(key, socket_id) in model.TRIGGERS
    for block in spec["blocks"]:
        assert block["label"] and block.get("about"), f"{key}: a block without a name or an explanation"


# ---------- the guard ----------

def _test_exists(reference):
    """'file.py::test_name' or 'file.py::test_name[case]': the test is really there."""
    file_name, _, test = reference.partition("::")
    test, _, case = test.partition("[")
    source = (HERE / file_name).read_text()
    if f"def {test}(" not in source:
        return False
    if case:
        case = case.rstrip("]")
        return f'"{case}"' in source or f"'{case}'" in source
    return True


def test_every_node_type_has_a_test():
    """Adding a node type without a test that shows what it does fails here.
    Add it to node_coverage.py COVERED with its test, or to UNTESTABLE with why."""
    for kind, catalog in CATALOGS.items():
        listed = set(COVERED[kind]) | set(UNTESTABLE.get(kind, {}))
        missing = sorted(set(catalog) - listed)
        assert not missing, (f"These {kind} have no test: {', '.join(missing)}. Write one that shows what each does, then list it in "
                             f"tests/node_coverage.py COVERED['{kind}'] (or in UNTESTABLE with the reason it can't be faked).")
        stale = sorted(listed - set(catalog))
        assert not stale, f"tests/node_coverage.py lists {kind} that no longer exist: {', '.join(stale)}"
    for kind, table in COVERED.items():
        for node_type, references in table.items():
            for reference in ([references] if isinstance(references, str) else references):
                assert _test_exists(reference), f"{kind} {node_type}: {reference} doesn't exist"
    for kind, table in UNTESTABLE.items():
        for node_type, why in table.items():
            assert len(why) > 20, f"{kind} {node_type}: say why it can't be tested"


# ---------- actions: each one does what it says ----------

def run_action(world, step_type, options=None, *, message=None, member=None, trigger="message_sent", setup=None):
    """Saves an automation whose one block is this action and sets it off; returns the run."""
    message = message if message is not None else world.message()
    node = {"id": "a", "type": step_type, "options": options or {}}
    world.save({"v": 2, "trigger": {"type": trigger, "options": {}}, "nodes": [node], "links": [flow("trigger", "a")]})
    if setup:
        setup(world)
    event = build_event(trigger, world.guild, member=member or world.sam, channel=world.channel, message=message)
    results = world.process(event)
    assert results and results[0]["status"] == "ok", results
    return results[0]


def own_message(world):
    return world.message(author=world.guild.me)


def in_voice(world):
    world.sam.voice = NS(channel=world.voice)


def timed_out(world):
    world.sam.timed_out_until = datetime.now(timezone.utc) + timedelta(hours=1)


def has_low(world):
    world.sam.roles.append(world.low)


# type -> (options, how to set it up, what it must have done)
ACTION_CASES = {
    "send_message": ({"channel": "70", "content": "Hi {member.name}"}, None, lambda w, m: w.channel.sent == ["Hi sam"]),
    "reply": ({"content": "Got it"}, None, lambda w, m: m.calls == [("reply", "Got it")]),
    "dm_member": ({"content": "Welcome"}, None, lambda w, m: w.sam.dms == ["Welcome"]),
    "react": ({"emoji": "👍"}, None, lambda w, m: m.calls == [("react", "👍")]),
    "delete_message": ({}, None, lambda w, m: m.calls == [("delete",)]),
    "pin_message": ({}, None, lambda w, m: m.calls == [("pin",)]),
    "unpin_message": ({}, None, lambda w, m: m.calls == [("unpin",)]),
    "edit_message": ({"content": "fixed"}, "own", lambda w, m: m.calls == [("edit", "fixed")]),
    "remove_reactions": ({"emoji": "👀"}, None, lambda w, m: m.calls == [("clear", "👀")]),
    "create_thread": ({"name": "About {member.name}"}, None, lambda w, m: m.calls == [("thread", "About sam")]),
    "publish_message": ({}, None, lambda w, m: m.calls == [("publish",)]),
    "add_role": ({"role": "1"}, None, lambda w, m: w.low in w.sam.roles),
    "remove_role": ({"role": "1"}, has_low, lambda w, m: w.low not in w.sam.roles),
    "set_nickname": ({"nickname": "Sammy"}, None, lambda w, m: w.sam.nick == "Sammy"),
    "lock": ({}, None, lambda w, m: w.channel.calls == [("permissions", 4242, False)]),
    "unlock": ({}, None, lambda w, m: w.channel.calls == [("permissions", 4242, None)]),
    "slowmode": ({"seconds": 30}, None, lambda w, m: w.channel.slowmode_delay == 30),
    "purge": ({"count": 5}, None, lambda w, m: w.channel.calls == [("purge", 5)]),
    "rename_channel": ({"name": "news"}, None, lambda w, m: w.channel.name == "news"),
    "warn_member": ({"reason": "Spam"}, None, lambda w, m: count_warnings(w.storage, w.guild.id, w.sam.id) == 1),
    "remove_timeout": ({}, timed_out, lambda w, m: w.sam.calls == [("timeout", None)] and w.sam.timed_out_until is None),
    "move_voice": ({"channel": "80"}, in_voice, lambda w, m: w.sam.calls == [("move", 80)]),
    "voice_mute": ({"mute": True}, in_voice, lambda w, m: w.sam.calls == [("edit", {"mute": True, "deafen": False})]),
    "disconnect_voice": ({}, in_voice, lambda w, m: w.sam.calls == [("move", None)]),
    "set_topic": ({"topic": "Today: {member.name}"}, None, lambda w, m: w.channel.topic == "Today: sam"),
    "send_to_log": ({"content": "{member.name} did it"}, None, lambda w, m: w.log.sent == ["sam did it"]),
    "timeout_member": ({"seconds": 600}, None, lambda w, m: w.sam.calls == [("timeout", timedelta(seconds=600))]),
    "kick_member": ({"reason": "Bye"}, None, lambda w, m: w.sam.kicked),
}


@pytest.mark.parametrize("step_type", list(ACTION_CASES))
def test_action_effect(storage, step_type):
    world = World(storage)
    options, setup, did = ACTION_CASES[step_type]
    message = own_message(world) if setup == "own" else world.message()
    result = run_action(world, step_type, options, message=message, setup=None if setup == "own" else setup)
    assert did(world, message), result


# ---------- the music blocks: each asks the Music cog for the right thing ----------

class MusicSpy:
    def __init__(self):
        self.calls = []

    async def automation_join(self, guild, channel, *, session, when_busy, announce_channel_id):
        self.calls.append(("join", channel.id, when_busy, announce_channel_id))
        return f"Joined {channel.name}"

    def get_state(self, guild_id):
        return NS(queue=[])

    def effective_queue_limit(self, guild_id):
        return 50

    async def automation_tracks(self, guild, user_id, *, query, playlist, room):
        self.calls.append(("search", query, playlist))
        return [NS(title=query)], None

    async def automation_play(self, guild, tracks, *, when, shuffle, requester):
        self.calls.append(("play", [t.title for t in tracks], when, requester))
        return "Queued"

    async def automation_control(self, guild, action, value=None):
        self.calls.append(("control", action, value))
        return "Done"


MUSIC_CASES = {
    "music_join": ({"channel": "80"}, [("join", 80, "idle", 80)]),
    "music_play": ({"query": "lofi {member.name}", "when": "next"}, [("search", "lofi sam", ""), ("play", ["lofi sam"], "next", "Automation: Test")]),
    "music_control": ({"action": "pause"}, [("control", "pause", None)]),
    "music_volume": ({"percent": 40}, [("control", "volume", 40)]),
    "music_loop": ({"mode": "queue"}, [("control", "loop", "queue")]),
    "music_autoplay": ({"mode": "on"}, [("control", "autoplay", "on")]),
    "music_leave": ({}, [("control", "leave", None)]),
}


@pytest.mark.parametrize("step_type", list(MUSIC_CASES))
def test_music_block_effect(storage, step_type):
    world = World(storage)
    world.cogs["Music"] = spy = MusicSpy()
    options, wanted = MUSIC_CASES[step_type]
    run_action(world, step_type, options)
    assert spy.calls == wanted


# ---------- flow blocks ----------

def run_graph(world, nodes, links, *, trigger="message_sent", trigger_options=None, event=None, name="Test"):
    world.save({"v": 2, "trigger": {"type": trigger, "options": trigger_options or {}}, "nodes": nodes, "links": links}, name)
    event = event or build_event(trigger, world.guild, member=world.sam, channel=world.channel, message=world.message())
    return world.process(event)


FLOW_CASES = ("if", "wait", "wait_until", "run_automation", "fire_signal", "set_variable", "change_variable", "stop", "block_command")


@pytest.mark.parametrize("step_type", FLOW_CASES)
def test_flow_block_effect(storage, step_type):
    world = World(storage)
    sent = world.channel.sent
    if step_type == "if":
        nodes = [{"id": "i", "type": "if", "options": {}}, {"id": "c", "type": "is_bot", "options": {"value": False}}, send("y", "yes"), send("n", "no")]
        links = [flow("trigger", "i"), {"from": "c", "port": "out", "to": "i", "toPort": "condition"}, flow("i", "y", "then"), flow("i", "n", "else")]
        run_graph(world, nodes, links)
        assert sent == ["yes"]
    elif step_type in ("wait", "wait_until"):
        options = {"seconds": 60} if step_type == "wait" else {"at": "09:00"}
        results = run_graph(world, [{"id": "w", "type": step_type, "options": options}, send("s", "later")], [flow("trigger", "w"), flow("w", "s")])
        assert sent == [] and results[0]["status"] == "waiting", results  # the rest is put aside, not lost
        assert store.due_pending(world.storage, datetime.now(timezone.utc) + timedelta(days=2))
    elif step_type == "run_automation":
        run_graph(world, [send("s", "from the other one")], [flow("trigger", "s")], trigger="signal_received", trigger_options={"signal": "x"}, name="Other")
        other = store.find(world.storage, world.guild.id, "Other")
        results = run_graph(world, [{"id": "r", "type": "run_automation", "options": {"automation": str(other["id"])}}], [flow("trigger", "r")])
        assert results[-1]["status"] == "ok" and sent == ["from the other one"], results
    elif step_type == "fire_signal":
        run_graph(world, [send("s", "heard {signal.value}")], [flow("trigger", "s")], trigger="signal_received", trigger_options={"signal": "ping"}, name="Ear")
        run_graph(world, [{"id": "f", "type": "fire_signal", "options": {"signal": "ping", "value": "it"}}], [flow("trigger", "f")])
        assert sent == ["heard it"], sent
    elif step_type in ("set_variable", "change_variable"):
        nodes = [{"id": "v", "type": "set_variable", "options": {"name": "count", "value": "4", "scope": "server"}}, send("s", "{var.count}")]
        links = [flow("trigger", "v")]
        if step_type == "change_variable":
            nodes.insert(1, {"id": "c", "type": "change_variable", "options": {"name": "count", "amount": 3, "scope": "server"}})
            links += [flow("v", "c"), flow("c", "s")]
        else:
            links.append(flow("v", "s"))
        run_graph(world, nodes, links)
        assert sent == (["7"] if step_type == "change_variable" else ["4"]), sent
    elif step_type == "stop":
        run_graph(world, [send("a", "before"), {"id": "x", "type": "stop", "options": {}}, send("b", "after")],
                  [flow("trigger", "a"), flow("a", "x"), flow("x", "b")])
        assert sent == ["before"]
    else:  # block_command: "A command is about to run" says no
        world.save({"v": 2, "trigger": {"type": "command_before", "options": {}}, "nodes": [{"id": "b", "type": "block_command", "options": {"message": "Not now"}}],
                    "links": [flow("trigger", "b")]})
        interaction, command = command_use(world, "say")
        blocked = asyncio.run(world.cog.before_command(interaction, command))
        assert blocked and interaction.response.sent[0][1]["embed"].description == "Not now"


# ---------- conditions: a yes case and a no case each ----------

def facts_event(world, *, content="hello there", channel=None, member=None, attachments=0):
    message = world.message(content)
    message.attachments = [object()] * attachments
    return build_event("message_sent", world.guild, member=member or world.sam, channel=channel or world.channel, message=message)


def boosting(world):
    world.sam.premium_since = datetime.now(timezone.utc)


def new_account(world):
    world.sam.created_at = datetime.now(timezone.utc) - timedelta(hours=2)


def joined_long_ago(world):
    world.sam.joined_at = datetime.now(timezone.utc) - timedelta(days=90)


def store_count(world):
    store.set_value(world.storage, world.guild.id, None, "count", "5")


# type -> (options, setup for yes, setup for no); event changes go through the fake server
CONDITION_CASES = {
    "has_role": ({"roles": ["1"]}, has_low, None),
    "lacks_role": ({"roles": ["1"]}, None, has_low),
    "account_age": ({"days": 30, "compare": "older"}, None, new_account),
    "member_age": ({"days": 30, "compare": "older"}, joined_long_ago, None),
    "is_bot": ({"value": False}, None, lambda w: setattr(w.sam, "bot", True)),
    "is_boosting": ({"value": True}, boosting, None),
    "in_channel": ({"channels": ["70"]}, None, "elsewhere"),
    "not_in_channel": ({"channels": ["90"]}, None, "elsewhere"),
    "message_text": ({"text": "hello", "match": "contains"}, None, "bye"),
    "message_has": ({"what": "attachment", "value": True}, "attachment", None),
    "message_length": ({"length": 5, "compare": "longer"}, None, "bye"),
    "time_between": ({"start": 0, "end": 24}, None, "closed"),
    "weekday": ({"days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]}, None, "never"),
    "variable": ({"name": "count", "compare": "eq", "value": "5", "scope": "server"}, store_count, None),
    "command_option": ({"name": "text", "compare": "eq", "value": "hi"}, "command", None),
    "chance": ({"percent": 99}, None, "never"),
}


@pytest.mark.parametrize("answer", ["yes", "no"])
@pytest.mark.parametrize("condition", list(CONDITION_CASES))
def test_condition_says_yes_and_no(storage, monkeypatch, condition, answer):
    world = World(storage)
    options, yes_setup, no_setup = CONDITION_CASES[condition]
    setup = yes_setup if answer == "yes" else no_setup
    options = dict(options)
    trigger, event_kwargs = "message_sent", {}
    if setup == "elsewhere":
        event_kwargs["channel"] = world.log
    elif setup == "bye":
        event_kwargs["content"] = "bye"
    elif setup == "attachment":
        event_kwargs["attachments"] = 1
    elif setup == "closed":  # an hour that is still to come
        hour = datetime.now(timezone.utc).hour
        options = {"start": (hour + 2) % 24, "end": (hour + 3) % 24}
    elif setup == "never":
        options = {"days": []} if condition == "weekday" else {"percent": 1}
        if condition == "weekday":
            options = {"days": ["mon"]} if datetime.now(timezone.utc).weekday() != 0 else {"days": ["tue"]}
    elif callable(setup):
        setup(world)
    if condition == "chance":  # every roll is 50
        world.cog.engine.rng = NS(randint=lambda a, b: 50, random=lambda: 0.5)
    if condition == "command_option":
        trigger = "command_used"
    node = {"id": "c", "type": condition, "options": options}
    world.save({"v": 2, "trigger": {"type": trigger, "options": {}}, "nodes": [node, send("s", "passed")],
                "links": [{"from": "c", "port": "out", "to": "trigger", "toPort": "only_if"}, flow("trigger", "s")]})
    if trigger == "command_used":
        event = world.cog.command_event("command_used", *command_use(world, "say", [("text", "hi" if answer == "yes" else "bye")]))
    else:
        event = facts_event(world, **event_kwargs)
    world.process(event)
    assert world.channel.sent == (["passed"] if answer == "yes" else []), (condition, answer)


# ---------- operators the operator tests don't run through a graph ----------

# type -> (options, what the message says when its output is wired into the text)
OPERATOR_CASES = {
    "and": ({"inputs": 2, "in1": True, "in2": True}, "yes"),
    "or": ({"inputs": 2, "in1": False, "in2": False}, "no"),
    "not": ({"in1": False}, "yes"),
    "find_member": ({"query": "SAM"}, "<@20>"),
    "find_channel": ({"query": "#log"}, "<#90>"),
}


@pytest.mark.parametrize("node_type", list(OPERATOR_CASES))
def test_operator_output(storage, node_type):
    world = World(storage)
    options, wanted = OPERATOR_CASES[node_type]
    run_graph(world, [{"id": "o", "type": node_type, "options": options}, send("s", "x")],
              [flow("trigger", "s"), {"from": "o", "port": "out", "to": "s", "toPort": "content"}])
    assert world.channel.sent == [wanted]


# ---------- blocks with their own branches (P-01): one branch, then Next ----------

def _branching(world, node, ports):
    """An automation: the block, one Send message per branch port and one after Next. Gives what was sent."""
    nodes = [node, *[send(f"b{n}", port) for n, port in enumerate(ports)], send("z", "next")]
    links = [flow("trigger", node["id"]), *[flow(node["id"], f"b{n}", port) for n, port in enumerate(ports)], flow(node["id"], "z")]
    return run_graph(world, nodes, links)


@pytest.mark.parametrize("has_it", [False, True])
def test_toggle_role_effect(storage, has_it):
    world = World(storage)
    if has_it:
        has_low(world)
    results = _branching(world, {"id": "t", "type": "toggle_role", "options": {"role": "1"}}, ["added", "removed"])
    assert results[0]["status"] == "ok", results
    assert (world.low in world.sam.roles) is (not has_it)
    assert world.channel.sent == (["removed", "next"] if has_it else ["added", "next"])
    assert results[0]["detail"]["steps"][0]["branch"] == ("removed" if has_it else "added")


def test_toggle_role_branches_survive_saving_and_show_in_the_catalog(storage):
    world = World(storage)
    outputs = [o["port"] for o in graph.outputs_of("toggle_role") if o["type"] == "flow"]
    assert outputs == ["added", "removed", "next", "failed"]
    saved = world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}},
                        "nodes": [{"id": "t", "type": "toggle_role", "options": {"role": "1"}}, send("a", "x")],
                        "links": [flow("trigger", "t"), flow("t", "a", "added")]})
    assert flow("t", "a", "added") in saved["rule"]["links"]
    assert [n["id"] for n in graph.flow_order(saved["rule"])] == ["t", "a"]


def test_toggle_role_cannot_hand_out_a_moderation_role_from_a_message(storage):
    from utils.automations import access

    world = World(storage)
    rule = model.validate_rule({"v": 2, "trigger": {"type": "message_sent", "options": {}},
                                "nodes": [{"id": "t", "type": "toggle_role", "options": {"role": "2"}}], "links": [flow("trigger", "t")]})
    assert any("moderation permissions" in p for p in access.elevated_problems(world.guild, rule))


def test_toggle_role_dry_run_says_which_way(storage):
    world = World(storage)
    has_low(world)
    world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}},
                "nodes": [{"id": "t", "type": "toggle_role", "options": {"role": "1"}}, send("r", "removed")],
                "links": [flow("trigger", "t"), flow("t", "r", "removed")]})
    automation = store.find(world.storage, world.guild.id, "Test")
    event = build_event("message_sent", world.guild, member=world.sam, channel=world.channel, message=world.message())
    result = asyncio.run(world.cog.engine.run(automation, event, dry=True))
    assert "then run Removed" in result["detail"]["steps"][0]["result"] and world.low in world.sam.roles
    assert result["detail"]["steps"][1]["result"].startswith("Would post")


# ---------- Cooldown block (N-05) ----------

def _cooldown_rule(per="member", seconds=600):
    nodes = [{"id": "c", "type": "cooldown", "options": {"per": per, "seconds": seconds}},
             send("r", "ready"), send("w", "wait {cooldown.left}"), send("n", "next")]
    links = [flow("trigger", "c"), flow("c", "r", "ready"), flow("c", "w", "cooling"), flow("c", "n")]
    return {"v": 2, "trigger": {"type": "message_sent", "options": {}}, "nodes": nodes, "links": links}


def _said(world, member=None):
    return build_event("message_sent", world.guild, member=member or world.sam, channel=world.channel, message=world.message(author=member))


def test_cooldown_effect(storage):
    world = World(storage)
    world.save(_cooldown_rule())
    world.process(_said(world))
    world.process(_said(world))
    assert world.channel.sent == ["ready", "next", "wait 10 minutes", "next"]
    world.process(_said(world, world.mod))  # another member isn't cooling
    assert world.channel.sent[-2:] == ["ready", "next"]
    # it is stored: a restarted bot (a new cog on the same database) still knows
    again = World(storage)
    again.process(_said(again))
    assert again.channel.sent == ["wait 10 minutes", "next"]
    # once it is over, ready again
    later = World(storage)
    later.cog.engine.now = lambda: datetime.now(timezone.utc) + timedelta(minutes=11)
    later.process(_said(later))
    assert later.channel.sent == ["ready", "next"]


def test_cooldown_for_the_whole_server_and_its_left_output(storage):
    world = World(storage)
    rule = _cooldown_rule("server", 3600)
    rule["nodes"][2]["options"]["content"] = "left {local.x}"
    rule["nodes"].append({"id": "v", "type": "set_variable", "options": {"name": "x", "scope": "local"}})
    rule["links"] = [flow("trigger", "c"), flow("c", "r", "ready"), flow("c", "v", "cooling"), flow("v", "w"),
                     {"from": "c", "port": "left", "to": "v", "toPort": "value"}]
    world.save(rule)
    world.process(_said(world))
    world.process(_said(world, world.mod))
    assert world.channel.sent[0] == "ready"
    assert world.channel.sent[1].startswith("left ") and 3500 < int(world.channel.sent[1].split()[1]) <= 3600


def test_cooldown_dry_run_does_not_start_it(storage):
    world = World(storage)
    world.save(_cooldown_rule())
    automation = store.find(world.storage, world.guild.id, "Test")
    result = asyncio.run(world.cog.engine.run(automation, _said(world), dry=True))
    assert "would start" in result["detail"]["steps"][0]["result"]
    world.process(_said(world))
    assert world.channel.sent[0] == "ready"


def test_cooldown_needs_what_it_counts_for():
    rule = _cooldown_rule("channel")
    rule["trigger"]["type"] = "member_join"
    rule["nodes"] = rule["nodes"][:1] + [{"id": "r", "type": "dm_member", "options": {"content": "hi"}}]
    rule["links"] = [flow("trigger", "c"), flow("c", "r", "ready")]
    _cleaned, problems = graph.check(rule)
    assert any(p["field"] == "per" for p in problems)
    rule["nodes"][0]["options"]["per"] = "server"
    assert not [p for p in graph.check(rule)[1] if p["level"] == "error"]


# ---------- Add role for (N-03): the role comes off on time, whatever happens meanwhile ----------

def _temp(world, seconds=3600, again="extend", content="until {role.until}"):
    nodes = [{"id": "t", "type": "temp_role", "options": {"role": "1", "seconds": seconds, "again": again}}, send("s", content)]
    world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}}, "nodes": nodes, "links": [flow("trigger", "t"), flow("t", "s")]})


def test_temp_role_effect(storage):
    world = World(storage)
    _temp(world)
    results = world.process(_said(world))
    assert results[0]["status"] == "ok" and world.low in world.sam.roles
    assert world.channel.sent[0].startswith("until <t:") and world.channel.sent[0].endswith(":R>")
    row = store.timed_role(storage, world.guild.id, world.sam.id, world.low.id)
    assert row and 3590 < (row["remove_at"] - datetime.now(timezone.utc)).total_seconds() <= 3600
    assert asyncio.run(world.cog.take_back_roles()) == 0 and world.low in world.sam.roles  # not yet
    # the bot restarts, and the automation is deleted: the role still comes off on time (owner, 2026-12-06)
    store.delete(storage, world.guild.id, store.find(storage, world.guild.id, "Test")["id"])
    again = World(storage)
    again.sam.roles.append(again.low)
    assert asyncio.run(again.cog.take_back_roles(datetime.now(timezone.utc) + timedelta(hours=2))) == 1
    assert again.low not in again.sam.roles
    assert store.timed_role(storage, again.guild.id, again.sam.id, again.low.id) is None


def test_temp_role_given_again_extends_or_keeps(storage):
    world = World(storage)
    _temp(world, 7200)
    world.process(_said(world))
    first = store.timed_role(storage, world.guild.id, world.sam.id, world.low.id)["remove_at"]
    store.delete(storage, world.guild.id, store.find(storage, world.guild.id, "Test")["id"])
    _temp(world, 600)  # a shorter time doesn't cut the earlier one short
    world.process(_said(world))
    assert store.timed_role(storage, world.guild.id, world.sam.id, world.low.id)["remove_at"] == first
    store.delete(storage, world.guild.id, store.find(storage, world.guild.id, "Test")["id"])
    _temp(world, 600, "restart")
    world.process(_said(world))
    assert store.timed_role(storage, world.guild.id, world.sam.id, world.low.id)["remove_at"] < first


def test_temp_role_never_takes_back_a_role_it_did_not_give(storage):
    world = World(storage)
    has_low(world)  # had it already, without a time limit
    _temp(world)
    results = world.process(_said(world))
    assert "left as it is" in results[0]["detail"]["steps"][0]["result"]
    assert store.timed_role(storage, world.guild.id, world.sam.id, world.low.id) is None
    asyncio.run(world.cog.take_back_roles(datetime.now(timezone.utc) + timedelta(days=40)))
    assert world.low in world.sam.roles


def test_temp_role_cannot_hand_out_a_moderation_role_from_a_message(storage):
    from utils.automations import access

    world = World(storage)
    rule = model.validate_rule({"v": 2, "trigger": {"type": "message_sent", "options": {}},
                                "nodes": [{"id": "t", "type": "temp_role", "options": {"role": "2", "seconds": 600}}], "links": [flow("trigger", "t")]})
    assert any("moderation permissions" in p for p in access.elevated_problems(world.guild, rule))


# ---------- Create a channel (N-01) ----------

def test_create_channel_effect(storage):
    world = World(storage)
    nodes = [{"id": "c", "type": "create_channel", "options": {"name": "{member.name} Room", "topic": "For {member.name}", "parent": "300", "roles": ["1"]}},
             {"id": "s", "type": "send_message", "options": {"content": "Welcome to {created.channel}"}}]
    links = [flow("trigger", "c"), flow("c", "s"), {"from": "c", "port": "channel", "to": "s", "toPort": "channel"}]
    results = run_graph(world, nodes, links)
    assert results[0]["status"] == "ok", results
    kind, name, made_with = world.created[0]
    assert (kind, name) == ("text", "sam-room") and made_with["topic"] == "For sam" and made_with["category"] is world.category
    seen = made_with["overwrites"]
    assert seen[world.guild.default_role].view_channel is False and seen[world.low].view_channel is True
    new = world.channels[600]
    assert new.sent == ["Welcome to <#600>"]  # the New channel output went into Send message


def test_create_channel_voice_and_category(storage):
    world = World(storage)
    run_graph(world, [{"id": "c", "type": "create_channel", "options": {"kind": "voice", "name": "Talk", "user_limit": 5}},
                      {"id": "d", "type": "create_channel", "options": {"kind": "category", "name": "Events"}}], [flow("trigger", "c"), flow("c", "d")])
    assert [(k, n) for k, n, _ in world.created] == [("voice", "Talk"), ("category", "Events")]
    assert world.created[0][2]["user_limit"] == 5 and "overwrites" not in world.created[0][2]


def test_create_channel_output_survives_a_wait(storage):
    world = World(storage)
    nodes = [{"id": "c", "type": "create_channel", "options": {"name": "later"}}, {"id": "w", "type": "wait", "options": {"seconds": 60}},
             {"id": "s", "type": "send_message", "options": {"content": "still here"}}]
    links = [flow("trigger", "c"), flow("c", "w"), flow("w", "s"), {"from": "c", "port": "channel", "to": "s", "toPort": "channel"}]
    results = run_graph(world, nodes, links)
    assert results[0]["status"] == "waiting"
    asyncio.run(world.cog.resume_due(datetime.now(timezone.utc) + timedelta(minutes=5)))
    assert world.channels[600].sent == ["still here"] and world.channel.sent == []


def test_create_channel_dry_run_names_the_new_channel_instead_of_failing(storage):
    world = World(storage)
    world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}},
                "nodes": [{"id": "c", "type": "create_channel", "options": {"name": "room"}}, send("s", "hello"),
                          {"id": "d", "type": "delete_channel", "options": {}}],
                "links": [flow("trigger", "c"), flow("c", "s"), {"from": "c", "port": "channel", "to": "s", "toPort": "channel"},
                          flow("s", "d"), {"from": "c", "port": "channel", "to": "d", "toPort": "channel"}]})
    automation = store.find(world.storage, world.guild.id, "Test")
    result = asyncio.run(world.cog.engine.run(automation, _said(world), dry=True))
    steps = result["detail"]["steps"]
    assert result["status"] == "ok", result
    assert steps[1]["result"] == "Would post in the new channel from Create channel: hello"
    assert steps[2]["result"] == "Would delete the new channel from Create channel (can't be undone)"
    assert world.created == [] and world.channel.sent == []


def test_a_wired_channel_that_is_really_empty_still_fails_in_a_dry_run(storage):
    world = World(storage)
    world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}},
                "nodes": [{"id": "c", "type": "create_channel", "options": {"name": "room"}}, send("s", "hello")],
                "links": [flow("trigger", "s"), {"from": "c", "port": "channel", "to": "s", "toPort": "channel"}]})
    automation = store.find(world.storage, world.guild.id, "Test")
    result = asyncio.run(world.cog.engine.run(automation, _said(world), dry=True))
    assert result["status"] == "failed" and "No channel came in on the wire" in result["detail"]["steps"][0]["result"]


def test_create_channel_cap_and_checks(storage):
    world = World(storage)
    world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}}, "nodes": [{"id": "c", "type": "create_channel", "options": {"name": "x"}}],
                "links": [flow("trigger", "c")]})
    import time

    world.cog.executor._made[(world.guild.id, "created")] = deque([time.monotonic()] * 9)  # nine made in the last 10 minutes
    assert world.process(_said(world))[0]["status"] == "ok"
    result = world.process(_said(world))[0]
    assert result["status"] == "failed" and "10 channels" in result["detail"]["steps"][0]["result"] and len(world.created) == 1
    rule = {"v": 2, "trigger": {"type": "message_sent", "options": {}},
            "nodes": [{"id": "c", "type": "create_channel", "options": {"kind": "category", "name": "x", "parent": "300"}}], "links": [flow("trigger", "c")]}
    assert any(p["field"] == "parent" for p in graph.check(rule)[1])
    rule["nodes"][0]["options"] = {"name": "x", "roles": ["1"]}
    bot, editor = model.permissions_needed(model.validate_rule(rule))
    assert "manage_roles" in bot and "manage_roles" in editor


# ---------- Delete a channel (N-02) ----------

def _deleter(world, options=None, saver=None):
    rule = {"v": 2, "trigger": {"type": "message_sent", "options": {}},
            "nodes": [{"id": "d", "type": "delete_channel", "options": options or {}}, send("s", "gone: {deleted.name}")],
            "links": [flow("trigger", "d"), flow("d", "s")]}
    return store.save(world.storage, world.guild.id, "Test", rule, (saver or world.mod).id)


def test_delete_channel_effect(storage):
    world = World(storage)
    _deleter(world, {"channel": "90", "reason": "Old {member.name}"})
    results = world.process(_said(world))
    assert results[0]["status"] == "ok", results
    assert world.log.calls == [("delete", "Old sam")] and world.channel.sent == ["gone: log"]
    assert "can't be undone" in model.dangers(store.find(storage, world.guild.id, "Test")["rule"])[0]


def test_delete_channel_needs_the_publisher_to_be_able_to_delete_that_channel(storage):
    world = World(storage)
    from modfakes import Role

    builder = Person(30, "builder", [world.guild.default_role, Role(6, "Builders", 2, discord.Permissions(manage_guild=True, manage_channels=True))])
    people = {m.id: m for m in (*world.guild.members, builder)}
    world.guild.get_member = people.get
    world.channel.denied = {builder.id: ("manage_channels",)}  # an overwrite on this channel takes it away from them
    _deleter(world, saver=builder)  # empty channel: the channel it happened in, which saving can't check
    results = world.process(_said(world))
    step = results[0]["detail"]["steps"][0]
    assert results[0]["status"] == "failed" and "can't delete #general themselves" in step["result"]
    assert ("delete", None) not in [c[:2] for c in world.channel.calls] and not getattr(world.channel, "deleted", False)


def test_delete_channel_cap_and_what_discord_refuses(storage):
    import time

    world = World(storage)
    world.log.refuse_code = 50074
    _deleter(world, {"channel": "90"})
    result = world.process(_said(world))[0]
    assert result["status"] == "failed" and "Community server needs it" in result["detail"]["steps"][0]["result"]
    world.cog.executor._made[(world.guild.id, "deleted")] = deque([time.monotonic()] * 5)
    world.log.refuse_code = None
    result = world.process(_said(world, world.mod))[0]
    assert result["status"] == "failed" and "5 channels" in result["detail"]["steps"][0]["result"] and not getattr(world.log, "deleted", False)


def test_delete_channel_dry_run_deletes_nothing(storage):
    world = World(storage)
    automation = _deleter(world, {"channel": "90"})
    result = asyncio.run(world.cog.engine.run(automation, _said(world), dry=True))
    assert result["detail"]["steps"][0]["result"] == "Would delete #log (can't be undone)" and world.log.calls == []


# ---------- mass moderation caps (hardening, 2026-12-08) ----------

@pytest.mark.parametrize("step_type,options,what,key", [
    ("kick_member", {"reason": "Bye"}, "kicked", "kicks_per_10_minutes_guild"),
    ("timeout_member", {"seconds": 600}, "timed_out", "timeouts_per_10_minutes_guild"),
    ("remove_role", {"role": "1"}, "role_removed", "roles_removed_per_10_minutes_guild"),
    ("purge", {"count": 5}, "purged", "messages_purged_per_10_minutes_guild"),
])
def test_mass_moderation_is_capped_per_server_and_skips_over_it(storage, step_type, options, what, key):
    """Over a cap the block is skipped and the automation stays on (owner, audit 5 F-208)."""
    import time

    world = World(storage)
    limit = model.LIMITS[key]
    world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}}, "nodes": [{"id": "a", "type": step_type, "options": options}],
                "links": [flow("trigger", "a")]})
    if step_type == "remove_role":
        ACTION_CASES["remove_role"][1](world)
    world.cog.executor._made[(world.guild.id, what)] = deque([time.monotonic()] * (limit - 1))  # one short of the cap
    first = world.process(_said(world))[0]
    if step_type == "purge":  # five more would go over
        assert first["status"] == "failed" and world.channel.calls == []
    else:
        assert first["status"] == "ok", first
        if step_type == "remove_role":
            ACTION_CASES["remove_role"][1](world)
        result = world.process(_said(world))[0]
        assert result["status"] == "failed" and "in the last 10 minutes, which is the most" in result["detail"]["steps"][-1]["result"], result
    assert store.find(storage, world.guild.id, "Test")["active"]


def test_dms_are_capped_per_server_and_bot_wide(storage):
    import time
    from cogs.automations import DiscordExecutor

    world = World(storage)
    DiscordExecutor._bot_dms.clear()
    world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}}, "nodes": [{"id": "a", "type": "dm_member", "options": {"content": "Hi"}}],
                "links": [flow("trigger", "a")]})
    limit = model.LIMITS["dms_per_minute_guild"]
    world.cog.executor._made[(world.guild.id, "dm")] = deque([time.monotonic()] * (limit - 1))
    assert world.process(_said(world))[0]["status"] == "ok" and world.sam.dms == ["Hi"]
    result = world.process(_said(world))[0]
    assert result["status"] == "failed" and "DMs in a minute" in result["detail"]["steps"][-1]["result"] and world.sam.dms == ["Hi"]
    assert store.find(storage, world.guild.id, "Test")["active"]  # skipped, not paused (audit 5, F-208)
    # Bot-wide: skipped too.
    world.cog.executor._made.clear()
    DiscordExecutor._bot_dms.extend([time.monotonic()] * model.LIMITS["dms_per_minute_bot"])
    try:
        assert world.cog.executor._dm_budget(world.guild.id) == "bot"
    finally:
        DiscordExecutor._bot_dms.clear()


def test_members_cant_make_automations_post_their_invites_or_scam_links(storage):
    """Hardening, 2026-12-08: a "repeat what they said" automation keeps the
    editor's own invite but takes out the member's, and won't post scam links."""
    from utils import scamlinks

    world = World(storage)
    world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}},
                "nodes": [{"id": "a", "type": "send_message", "options": {"channel": "70", "content": "Join discord.gg/ours. {member.name} said: {message.content}"}}],
                "links": [flow("trigger", "a")]})
    event = build_event("message_sent", world.guild, member=world.sam, channel=world.channel, message=world.message(content="free nitro https://discord.gg/theirs"))
    assert world.process(event)[0]["status"] == "ok"
    assert world.channel.sent == ["Join discord.gg/ours. sam said: free nitro [invite removed]"]
    scamlinks.replace_feed(storage, {"steam-gift.example"})
    scamlinks.clear_cache()
    event = build_event("message_sent", world.guild, member=world.sam, channel=world.channel, message=world.message(content="claim at steam-gift.example/x"))
    result = world.process(event)[0]
    assert result["status"] == "failed" and "scam list" in result["detail"]["steps"][-1]["result"] and len(world.channel.sent) == 1


def test_channel_blocks_in_the_events_own_channel_check_the_savers_rights_there(storage):
    """Hardening, 2026-12-08: a channel setting that takes Manage Messages away from
    whoever saved it stops a purge in that channel, as it would stop them by hand."""
    from modfakes import Role

    world = World(storage)
    builder = Person(30, "builder", [world.guild.default_role, Role(6, "Builders", 2, discord.Permissions(manage_guild=True, manage_messages=True))])
    people = {m.id: m for m in (*world.guild.members, builder)}
    world.guild.get_member = people.get
    store.save(storage, world.guild.id, "Test", {"v": 2, "trigger": {"type": "message_sent", "options": {}},
               "nodes": [{"id": "a", "type": "purge", "options": {"count": 5}}], "links": [flow("trigger", "a")]}, builder.id)
    world.channel.denied = {builder.id: ("manage_messages",)}
    result = world.process(_said(world))[0]
    assert result["status"] == "failed" and "missing Manage Messages in #general" in result["detail"]["steps"][-1]["result"]
    assert world.channel.calls == []


def test_an_automation_takes_a_role_from_higher_staff_when_discord_allows(storage):
    """Owner, 2026-12-08 (audit 5, UX-104): the role is what's checked (below the bot and whoever saved it), not the member."""
    world = World(storage)
    world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}}, "nodes": [{"id": "a", "type": "remove_role", "options": {"role": "1"}}],
                "links": [flow("trigger", "a")]})
    world.sam.roles.append(world.top)  # Top sits above the Mods role of whoever saved it
    world.sam.roles.append(world.low)
    result = world.process(_said(world))[0]
    assert result["status"] == "ok" and world.low not in world.sam.roles
