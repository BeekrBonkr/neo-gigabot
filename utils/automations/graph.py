"""Automations as node graphs (rule version 2): what each node is, which sockets
it has, turning a version 1 rule into a graph, and checking a graph.

A rule, version 2:

    {"v": 2,
     "trigger": {"type": "message_sent", "options": {...}},   # the Event node; its id is always "trigger"
     "nodes": [{"id": "s1", "type": "send_message", "options": {...}}, ...],
     "links": [{"from": "trigger", "port": "next", "to": "s1", "toPort": "in"}, ...],
     "cooldown": {"scope": "member", "seconds": 300},
     "bot_actions": false,
     "layout": {"trigger": [0, 0], "s1": [360, 0]},   # where the editor draws each node; never behavior
     "collapsed": ["s1"]}                              # nodes drawn folded up; never behavior

Links come in two kinds, like Unreal Blueprints:

* flow links say what runs next. They go from a flow output (an Event's
  "next", a block's "next", an If's "then", "else" and "next") into a block's
  "in". Several flow links may end in the same "in" (branches meeting again).
* data links carry a value into an input. Reporters (conditions, operators)
  are worked out when a block needs their value. Almost every field of a block
  or reporter is also an input: with a wire plugged in, the wired value is used
  instead of what is typed in the field.

Nothing may loop: the links together never make a cycle (the owner chose no
loops for now, 2026-12-03).
"""

from __future__ import annotations

import copy
import re
from typing import Any

from utils.automations import builtins, model
from utils.automations.model import CONDITIONS, LIMITS, STEPS, TRIGGERS, RuleError, field

VERSION = 2
EVENT_ID = "trigger"
_ID = re.compile(r"^[a-z0-9]{1,16}$")

# ---------- socket types ----------
# flow: what runs next. The rest carry values. The website draws each with its
# own shape and color (see the editor's legend).
TYPES = ("flow", "boolean", "number", "text", "member", "channel", "role", "message", "any")
# A value of the first type can go into an input of the second (and is converted).
_CONVERTS = {("number", "boolean"), ("boolean", "number"), ("text", "number"), ("text", "boolean"), ("number", "text"),
             ("boolean", "text"), ("member", "text"), ("channel", "text"), ("role", "text"), ("message", "text")}

# A field's kind -> the type of its input socket; kinds not here stay fields only
# (choices, lists of channels or roles, names, time zones, commands, automations).
FIELD_SOCKETS = {"text": "text", "template": "text", "emoji": "text", "number": "number", "duration": "number", "decimal": "number",
                 "integer": "number", "bool": "boolean", "channel": "channel", "role": "role"}
# Fields that stay fields even though their kind could take a wire: they are checked when saving.
# Fields that only take a typed value: "match" changes how the text is read, and
# "ping_roles" decides whether saving needs Mention Everyone (review 2026-12-03).
NO_SOCKET = {"embed_color", "match", "ping_roles"}

# What a trigger gives -> the Event's data outputs.
EVENT_DATA = {"member": "member", "channel": "channel", "message": "message", "role": "role"}
# A block's or condition's "needs" -> its target input. Unwired, the target is
# the Event's (the member who set it off, the channel it happened in...).
TARGETS = {"member": ("@member", "member"), "message": ("@message", "message"), "channel": ("@channel", "channel"), "role": ("@role", "role")}
# Data a block gives once it has run: port -> (type, the key the executor leaves in event.objects).
STEP_GIVES = {
    "send_to_log": {"sent": ("message", "sent")},
    "send_message": {"sent": ("message", "sent")},
    "run_tag": {"sent": ("message", "sent")},
    "post_form_button": {"sent": ("message", "sent")},
    "post_answers": {"sent": ("message", "sent")},
    "reply": {"sent": ("message", "sent")},
    "dm_member": {"sent": ("message", "sent")},
    "cooldown": {"left": ("number", "cooldown_left")},  # seconds left (0 when ready)
    "create_channel": {"channel": ("channel", "created_channel")},
}
# What the editor writes beside a block's data output, when the type's name alone ("Number") says too little.
STEP_GIVES_LABELS = {("cooldown", "left"): "Left (seconds)", ("create_channel", "channel"): "New channel"}

# ---------- operators ----------
# Built-in reporters that aren't conditions. `group` places them in the
# editor's toolbox. More arrive with the new nodes (plan step 5).
GATE_INPUTS = 10


def _gate(label: str, help_text: str, default: bool) -> dict[str, Any]:
    fields = [field("inputs", "Inputs", "number", default=2, min=2, max=GATE_INPUTS, socket=False)]
    fields += [field(f"in{n}", f"Input {n}", "bool", default=default) for n in range(1, GATE_INPUTS + 1)]
    return {"label": label, "group": "Logic", "help": help_text, "output": "boolean", "fields": fields, "variadic": True}


def _op(label: str, group: str, output: str, help_text: str, *fields: dict[str, Any]) -> dict[str, Any]:
    return {"label": label, "group": group, "help": help_text, "output": output, "fields": list(fields)}


COMPARE_OPS = ("eq", "ne", "lt", "le", "gt", "ge")
MATH_OPS = ("add", "subtract", "multiply", "divide", "modulo", "power", "min", "max", "round", "floor", "ceil", "abs", "sqrt", "percent", "random")
MATH_ONE_INPUT = ("round", "floor", "ceil", "abs", "sqrt")
TEXT_TESTS = ("contains", "starts", "ends", "regex")
TEXT_CASES = ("upper", "lower", "title", "trim")
TIME_PARTS = ("hour", "minute", "weekday", "day", "month", "year")
TIME_FORMATS = ("relative", "date", "time", "datetime", "long")
TIME_UNITS = {"seconds": 1, "minutes": 60, "hours": 3600, "days": 86400, "weeks": 604800}
_A = field("a", "A", "decimal", default=0)
_B = field("b", "B", "decimal", default=0)
_TIME = field("time", "Time", "decimal", default=0, help="Seconds since 1970 (Unix time), as \"now\" gives.")

OPERATORS: dict[str, dict[str, Any]] = {
    "and": _gate("and", "Yes when every input is yes.", True),
    "or": _gate("or", "Yes when any input is yes.", False),
    "not": {"label": "not", "group": "Logic", "help": "Yes when the input is no, and no when it is yes.", "output": "boolean",
            "fields": [field("in1", "Input", "bool", default=False)]},
    "xor": _gate("xor", "Yes when an odd number of inputs are yes (with two: when exactly one is).", False),
    "nand": _gate("nand", "No only when every input is yes.", True),
    "nor": _gate("nor", "Yes only when every input is no.", False),
    "xnor": _gate("xnor", "Yes when an even number of inputs are yes (with two: when both match).", False),
    "compare": _op("compare", "Compare", "boolean", "Compares two values: as numbers when both are numbers, otherwise as text (any case).",
                   field("a", "A", "text", max=500), field("op", "Is", "choice", default="eq", choices=list(COMPARE_OPS)),
                   field("b", "B", "text", max=500)),
    "math": _op("math", "Math", "number", "Works out a number. Round, floor, ceil, abs and sqrt use only A; random gives a whole number from A to B. Dividing by zero (or its remainder) gives 0.",
                field("op", "Operation", "choice", default="add", choices=list(MATH_OPS)), _A, _B),
    "join": _op("join", "Text", "text", "Puts two pieces of text together.",
                field("a", "Text", "text", max=1000), field("b", "And", "text", max=1000),
                field("separator", "Between them", "text", max=20, socket=False, strip=False)),
    "text_length": _op("length of", "Text", "number", "How many characters a text has.", field("text", "Text", "text", max=2000)),
    "text_test": _op("text test", "Text", "boolean", "Yes when the text contains, starts with, ends with or matches (a regular expression) the other. Any case. A pattern wired in from another block is matched as plain text, so member text can't become a pattern.",
                     field("text", "Text", "text", max=2000), field("op", "Test", "choice", default="contains", choices=list(TEXT_TESTS)),
                     field("pattern", "This", "text", max=200)),
    "text_replace": _op("replace", "Text", "text", "Swaps every copy of one piece of text for another (any case).",
                        field("text", "Text", "text", max=2000), field("find", "Find", "text", max=200), field("with", "With", "text", max=200)),
    "text_case": _op("change text", "Text", "text", "Capitals, small letters, Title Case, or the spaces trimmed off the ends.",
                     field("op", "Make it", "choice", default="upper", choices=list(TEXT_CASES)), field("text", "Text", "text", max=2000)),
    "letter_of": _op("letter of", "Text", "text", "The letter at a place in the text (1 is the first). Empty past the end.",
                     field("index", "Letter", "integer", default=1, min=1, max=2000), field("text", "Text", "text", max=2000)),
    "split_part": _op("part of", "Text", "text", "Splits the text at each separator and gives part N (1 is the first). Empty past the end.",
                      field("text", "Text", "text", max=2000), field("separator", "Split at", "text", max=20, default=" ", strip=False),
                      field("index", "Part", "integer", default=1, min=1, max=500)),
    "time_now": _op("now", "Time", "number", "The time it is now, in seconds since 1970 (Unix time). Wire it into the other time blocks."),
    "time_part": _op("part of time", "Time", "number", "The hour, minute, weekday (1 is Monday), day, month or year of a time, in a time zone.",
                     field("part", "Part", "choice", default="hour", choices=list(TIME_PARTS)), _TIME,
                     field("timezone", "Time zone", "timezone", default="UTC")),
    "time_format": _op("format time", "Time", "text", "A time as Discord shows it to each reader in their own time zone (relative: \"in 2 hours\").",
                       _TIME, field("style", "Style", "choice", default="relative", choices=list(TIME_FORMATS))),
    "time_since": _op("time since", "Time", "number", "Seconds from a time until now (less than 0 when it is still to come).", _TIME),
    "time_add": _op("add time", "Time", "number", "A time moved on (or back, with a minus) by an amount.",
                    _TIME, field("amount", "Amount", "decimal", default=1), field("unit", "Unit", "choice", default="hours", choices=list(TIME_UNITS))),
    "number": {"label": "number", "group": "Values", "output": "number",
               "help": "Just a number, to wire into any input that takes one. Change it here and every input it is wired to follows.",
               "fields": [field("value", "Number", "integer", default=0, min=-1_000_000_000, max=1_000_000_000, socket=False)]},
    "get_variable": {"label": "variable", "group": "Values", "output": "any",
                     "help": "The value of a variable: a number, text or yes/no, as the Variables page declares it (text when it isn't declared).",
                     "fields": [field("name", "Name", "name", required=True),
                                field("scope", "Kept", "choice", default="server", choices=list(model.VARIABLE_SCOPES))]},
}

# ---------- Sensing: info and find ----------
# An info node reads what Discord knows about its target (the Event's member,
# channel, message or role unless one is wired in): one typed output each.


def _info(label: str, group: str, needs: str | None, help_text: str, outputs: list[tuple[str, str, str]]) -> dict[str, Any]:
    return {"label": label, "group": group, "needs": needs, "help": help_text, "fields": [], "reads": group.lower(),
            "outputs": [{"port": port, "type": kind, "label": text} for port, kind, text in outputs]}


def _find(kind: str) -> dict[str, Any]:
    return {"label": f"find {kind}", "group": "Find", "output": kind, "finds": kind,
            "help": f"The server's {kind} with this mention, ID or name (any case); nothing when there is none.",
            "fields": [field("query", "Name or ID", "text", max=100)]}


INFO: dict[str, dict[str, Any]] = {
    "member_info": _info("member", "Member", "member", "What Discord knows about a member.", [
        ("name", "text", "Username"), ("nickname", "text", "Shown name"), ("id", "text", "ID"), ("mention", "text", "Mention"),
        ("account_days", "number", "Account age (days)"), ("server_days", "number", "Days in the server"), ("is_bot", "boolean", "Is a bot"),
        ("is_boosting", "boolean", "Is boosting"), ("top_role", "role", "Highest role"), ("role_count", "number", "Roles"),
        ("timed_out", "boolean", "Is timed out"), ("warnings", "number", "Warnings")]),
    "channel_info": _info("channel", "Channel", "channel", "What Discord knows about a channel.", [
        ("name", "text", "Name"), ("id", "text", "ID"), ("mention", "text", "Mention"), ("category", "text", "Category"),
        ("voice_count", "number", "People in voice"), ("is_thread", "boolean", "Is a thread")]),
    "message_info": _info("message", "Message", "message", "What Discord knows about a message.", [
        ("text", "text", "Text"), ("length", "number", "Length"), ("author", "member", "Author"), ("channel", "channel", "Channel"),
        ("has_attachment", "boolean", "Has an attachment"), ("has_link", "boolean", "Has a link"), ("has_invite", "boolean", "Has an invite"),
        ("mentions", "number", "Mentions"), ("id", "text", "ID")]),
    "server_info": _info("server", "Server", None, "What Discord knows about this server.", [
        ("name", "text", "Name"), ("id", "text", "ID"), ("member_count", "number", "Members"), ("boost_level", "number", "Boost level"),
        ("boosts", "number", "Boosts")]),
    "role_info": _info("role", "Role", "role", "What Discord knows about a role.", [
        ("name", "text", "Name"), ("id", "text", "ID"), ("mention", "text", "Mention"), ("member_count", "number", "Members"),
        ("color", "text", "Color")]),
    "find_member": _find("member"), "find_channel": _find("channel"), "find_role": _find("role"),
    # Forms (owner, 2026-12-07): read from the forms tables (cogs/automations.py DiscordExecutor.form_info).
    "form_info": {**_info("form", "Forms", None, "One of the server's forms: open or not, and its responses.", [
        ("open", "boolean", "Is open"), ("title", "text", "Title"), ("responses", "number", "Responses"), ("waiting", "number", "Waiting for review"),
        ("link", "text", "Link")]), "reads": "form", "fields": [field("form", "Form", "form", required=True)]},
    "form_member": {**_info("form history", "Forms", "member", "Whether a member has sent a form before, and how it went.", [
        ("sent", "boolean", "Has sent it"), ("count", "number", "Times sent"), ("last_status", "text", "Last response's status"),
        ("last_number", "number", "Last response's number")]), "reads": "form_member", "fields": [field("form", "Form", "form", required=True)]},
    # Reads the music cog's state too (cogs/automations.py DiscordExecutor.info).
    "music_info": {**_info("music", "Music", None, "What the bot is playing in this server's voice right now.", [
        ("in_voice", "boolean", "Is in voice"), ("playing", "boolean", "Is playing"), ("paused", "boolean", "Is paused"),
        ("title", "text", "Song title"), ("link", "text", "Song link"), ("live", "boolean", "Is a livestream"),
        ("requested_by", "text", "Asked for by"), ("queue_length", "number", "Songs queued"), ("voice_channel", "channel", "Voice channel"),
        ("listeners", "number", "People listening"), ("by_automation", "boolean", "Started by an automation")]), "reads": "music"},
}
OPERATORS.update(INFO)

# Notes: sticky notes on the canvas for people, never run, no sockets. The text is
# Markdown (the editor shows it formatted); w and h are its size in the editor.
NOTE_COLORS = ("yellow", "pink", "blue", "green", "purple")
NOTES: dict[str, dict[str, Any]] = {
    "comment": {"label": "sticky note", "group": "Notes",
                "help": "A sticky note for people reading these nodes. Markdown works. It never runs.",
                "fields": [field("text", "Note", "text", max=4000, socket=False, strip=False),
                           field("color", "Color", "choice", default="yellow", choices=list(NOTE_COLORS)),
                           field("w", "Width", "number", default=280, min=160, max=1200, socket=False),
                           field("h", "Height", "number", default=200, min=100, max=1200, socket=False)]},
}

# Toolbox category of each group (Scratch's words, owner decision 2026-12-03).
CATEGORY_OF_GROUP = {"Flow": "Control", "Values": "Variables", "Logic": "Operators", "Compare": "Operators", "Math": "Operators",
                     "Text": "Operators", "Time": "Operators"}


def kind_of(node_type: Any) -> str | None:
    """event, reporter or block (a statement), or None for an unknown type."""
    if not isinstance(node_type, str):
        return None
    if node_type in TRIGGERS:
        return "event"
    if node_type in NOTES:
        return "note"
    if node_type in STEPS:
        return "block"
    if node_type in CONDITIONS or node_type in OPERATORS:
        return "reporter"
    return None


def spec_of(node_type: Any) -> dict[str, Any] | None:
    if not isinstance(node_type, str):
        return None
    return TRIGGERS.get(node_type) or STEPS.get(node_type) or CONDITIONS.get(node_type) or OPERATORS.get(node_type) or NOTES.get(node_type)


def field_socket(spec_field: dict[str, Any]) -> str | None:
    if spec_field.get("socket") is False or spec_field["key"] in NO_SOCKET:
        return None
    return FIELD_SOCKETS.get(spec_field["kind"])


def flow_outputs(node_type: str) -> list[str]:
    kind = kind_of(node_type)
    if kind == "event":
        return ["next"]
    if kind != "block":
        return []
    if node_type == "if":
        return ["then", "else", "next"]
    if node_type in ("stop", "block_command"):
        return []
    # A block with branches (Toggle role: added / removed) goes one of them, then
    # its next, like an If; the block itself says which (flow.Run._do, "branch").
    branches = [b["port"] for b in STEPS[node_type].get("branches", [])]
    if node_type in model.FLOW_TYPES:
        return [*branches, "next"]
    return [*branches, "next", "failed"]  # a block that acts on Discord can go another way when that fails


def branch_ports(node_type: str) -> list[str]:
    """The flow outputs a block runs before its next: an If's then and else, a branching block's own."""
    if node_type == "if":
        return ["then", "else"]
    return [b["port"] for b in (STEPS.get(node_type) or {}).get("branches", [])]


def shown_inputs(options: dict[str, Any] | None) -> int:
    try:
        return max(2, min(GATE_INPUTS, int((options or {}).get("inputs") or 2)))
    except (TypeError, ValueError):
        return 2


def inputs_of(node_type: str, options: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """[{port, type, field?, label}] for a node type. An and/or gate has as
    many inputs as its "inputs" field says."""
    kind, spec = kind_of(node_type), spec_of(node_type)
    if spec is None:
        return []
    if kind == "event":
        return [{"port": "only_if", "type": "boolean", "label": "Only if"}]
    found = [{"port": "in", "type": "flow", "label": ""}] if kind == "block" else []
    needs = spec.get("needs")
    if needs in TARGETS:
        port, socket_type = TARGETS[needs]
        found.append({"port": port, "type": socket_type, "label": needs.capitalize()})
    shown = shown_inputs(options) if spec.get("variadic") else None
    for spec_field in spec["fields"]:
        socket_type = field_socket(spec_field)
        if socket_type is None:
            continue
        if shown is not None and spec_field["key"].startswith("in") and int(spec_field["key"][2:]) > shown:
            continue
        found.append({"port": spec_field["key"], "type": socket_type, "field": spec_field["key"], "label": spec_field["label"]})
    return found


def outputs_of(node_type: str) -> list[dict[str, Any]]:
    """[{port, type}]: flow outputs first, then data outputs."""
    kind, spec = kind_of(node_type), spec_of(node_type)
    if spec is None:
        return []
    labels = {b["port"]: b["label"] for b in spec.get("branches", [])} if kind == "block" else {}
    found = [{"port": port, "type": "flow", **({"label": labels[port]} if port in labels else {})} for port in flow_outputs(node_type)]
    if kind == "event":
        for group in spec.get("provides", []):
            if group in EVENT_DATA:
                found.append({"port": group, "type": EVENT_DATA[group]})
        if "signal" in spec.get("provides", []):
            found.append({"port": "value", "type": "text"})
    elif kind == "reporter" and spec.get("outputs"):
        found.extend({"port": o["port"], "type": o["type"], "label": o["label"]} for o in spec["outputs"])
    elif kind == "reporter":
        found.append({"port": "out", "type": spec.get("output", "boolean")})
    else:
        for port, (socket_type, _key) in STEP_GIVES.get(node_type, {}).items():
            label = STEP_GIVES_LABELS.get((node_type, port))
            found.append({"port": port, "type": socket_type, **({"label": label} if label else {})})
    return found


TAG_OPTION_PORT = re.compile(r"^opt:(text|number|member|channel|role|yes_no):([a-z0-9_-]{1,32})$")


def tag_option_port(port: str) -> dict[str, Any] | None:
    """A tag event's output for one of the tag's options ("opt:<type>:<name>", owner 2026-12-06). The tag's
    options can change, so the type rides in the port's name; an option that is gone gives nothing."""
    from utils.tags import OPTION_WIRE

    found = TAG_OPTION_PORT.match(port or "")
    return {"port": port, "type": OPTION_WIRE[found.group(1)]} if found else None


ANSWER_PORT = re.compile(r"^ans:(text|number|member|channel|role):(q\d{1,4})$")
FORM_ANSWER_EVENTS = ("form_submitted", "form_before", "form_decided")


def answer_port(port: str) -> dict[str, Any] | None:
    """A form event's output for one answer ("ans:<type>:<question id>", owner 2026-12-07). The form can change,
    so the type rides in the port's name; a question that is gone gives nothing."""
    found = ANSWER_PORT.match(port or "")
    return {"port": port, "type": found.group(1)} if found else None


def event_port(trigger_type: Any, port: str) -> dict[str, Any] | None:
    """An event output that depends on what the server made: a tag's options, a form's answers."""
    if str(trigger_type).startswith("tag_"):
        return tag_option_port(port)
    if trigger_type in FORM_ANSWER_EVENTS:
        return answer_port(port)
    return None


def can_carry(source: str, target: str) -> bool:
    if source == "flow" or target == "flow":
        return source == target
    return source == target or target == "any" or source == "any" or (source, target) in _CONVERTS


def category_of(node_type: str) -> str:
    kind, group = kind_of(node_type), (spec_of(node_type) or {}).get("group", "")
    if kind == "event":
        return "Events"
    if kind == "note":
        return "Control"
    return CATEGORY_OF_GROUP.get(group, "Sensing" if kind == "reporter" else "Actions")


# How heavy each node is: an automation's nodes may weigh up to
# LIMITS["weight_per_automation"] together. Not listed: 2 for values and
# conditions, 6 for a block that acts on Discord. (Owner decision 2026-12-03:
# every weight doubled from the plan's numbers, the cap stayed at 100.)
WEIGHTS: dict[str, int] = {
    "if": 2, "block_command": 2,
    "wait": 4, "wait_until": 4, "fire_signal": 4, "stop": 4, "set_variable": 4, "change_variable": 4, "cooldown": 4,
    "run_automation": 10, "run_command": 10, "lock": 10, "unlock": 10, "slowmode": 10, "create_thread": 10,
    "move_voice": 10, "disconnect_voice": 10, "set_topic": 10,
    "find_member": 10, "find_channel": 10, "find_role": 10,  # each may read the whole member list (audit 3 F-128)
    "music_join": 10, "music_play": 10,  # a voice connection; a lookup on YouTube and the like
    "rename_channel": 16, "create_channel": 16,
    "purge": 30, "delete_channel": 30,
}


def weight_of(node_type: str) -> int:
    if node_type in TRIGGERS or node_type in NOTES:
        return 0
    if node_type in WEIGHTS:
        return WEIGHTS[node_type]
    return 6 if kind_of(node_type) == "block" else 2


def weight(rule: Any) -> int:
    """What a rule's nodes weigh together."""
    return sum(weight_of(n.get("type")) for n in nodes_of(rule))


def node_catalog() -> dict[str, dict[str, Any]]:
    """Every node type with its sockets, for the website's editor and toolbox."""
    out = {}
    for node_type in [*TRIGGERS, *CONDITIONS, *OPERATORS, *STEPS, *NOTES]:
        spec = spec_of(node_type)
        out[node_type] = {
            "kind": kind_of(node_type), "category": category_of(node_type), "group": spec.get("group", ""),
            "label": spec["label"], "help": spec.get("help", ""), "fields": spec["fields"],
            "inputs": inputs_of(node_type, {"inputs": GATE_INPUTS}), "outputs": outputs_of(node_type),
            "variadic": bool(spec.get("variadic")),
            "weight": weight_of(node_type),
            # a module spot: never in the event list; "gate" or "after" (utils/automations/builtins.py)
            "hidden": bool(spec.get("hidden")), "socket_kind": spec.get("socket_kind"),
        }
    return out


# ---------- version 1 -> version 2 ----------

def is_v2(rule: Any) -> bool:
    return isinstance(rule, dict) and rule.get("v") == VERSION


def ensure_v2(rule: Any) -> Any:
    """A version 2 rule as it is; a version 1 rule turned into one. Anything
    else (not a rule at all) is returned unchanged for the checker to refuse."""
    if not isinstance(rule, dict) or is_v2(rule) or rule.get("v", 1) != 1:
        return rule
    return to_v2(rule)


def to_v2(rule: dict[str, Any]) -> dict[str, Any]:
    """A version 1 rule (trigger, conditions with all/any, steps with nested
    Ifs) as the same automation in a graph. Ids are kept, missing ones are made
    up, and the layout is kept for the parts that had one. The all/any choice
    becomes an and/or node; a single condition is wired straight in."""
    taken: set[str] = {EVENT_ID}
    for part in _v1_parts(rule):
        part_id = part.get("id")
        if isinstance(part_id, str) and _ID.match(part_id):
            taken.add(part_id)
    used: set[str] = {EVENT_ID}
    counters: dict[str, int] = {}

    def new_id(prefix: str) -> str:
        while True:
            counters[prefix] = counters.get(prefix, 0) + 1
            candidate = f"{prefix}{counters[prefix]}"
            if candidate not in taken and candidate not in used:
                used.add(candidate)
                return candidate

    def own_id(part: dict[str, Any], prefix: str) -> str:
        part_id = part.get("id")
        if isinstance(part_id, str) and _ID.match(part_id) and part_id not in used:
            used.add(part_id)
            return part_id
        return new_id(prefix)

    nodes: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []

    def wire_conditions(conditions: Any, match: str, to: str, port: str) -> None:
        sources = []
        for condition in conditions if isinstance(conditions, list) else []:
            if not isinstance(condition, dict):
                continue
            node_id = own_id(condition, "c")
            nodes.append({"id": node_id, "type": condition.get("type"), "options": copy.deepcopy(condition.get("options") or {})})
            sources.append(node_id)
        if not sources:
            return
        if len(sources) == 1:
            links.append({"from": sources[0], "port": "out", "to": to, "toPort": port})
            return
        gate = "or" if match == "any" else "and"
        while len(sources) > GATE_INPUTS:  # more conditions than one gate takes: gates feed a gate
            first, sources = sources[:GATE_INPUTS], sources[GATE_INPUTS:]
            inner = new_id("g")
            nodes.append({"id": inner, "type": gate, "options": {"inputs": len(first)}})
            links.extend({"from": s, "port": "out", "to": inner, "toPort": f"in{n}"} for n, s in enumerate(first, 1))
            sources.insert(0, inner)
        gate_id = new_id("g")
        nodes.append({"id": gate_id, "type": gate, "options": {"inputs": len(sources)}})
        links.extend({"from": s, "port": "out", "to": gate_id, "toPort": f"in{n}"} for n, s in enumerate(sources, 1))
        links.append({"from": gate_id, "port": "out", "to": to, "toPort": port})

    def chain(steps: Any, source: str, port: str) -> None:
        for step in steps if isinstance(steps, list) else []:
            if not isinstance(step, dict):
                continue
            node_id = own_id(step, "s")
            node: dict[str, Any] = {"id": node_id, "type": step.get("type"), "options": copy.deepcopy(step.get("options") or {})}
            if "args" in step:
                node["args"] = copy.deepcopy(step["args"])
            links.append({"from": source, "port": port, "to": node_id, "toPort": "in"})
            nodes.append(node)
            if step.get("type") == "if":
                match = node["options"].pop("match", "all")
                node["options"]["condition"] = True
                wire_conditions(step.get("conditions"), match, node_id, "condition")
                chain(step.get("then"), node_id, "then")
                chain(step.get("otherwise"), node_id, "else")
            source, port = node_id, "next"

    trigger = rule.get("trigger") if isinstance(rule.get("trigger"), dict) else {}
    wire_conditions(rule.get("conditions"), rule.get("match", "all"), EVENT_ID, "only_if")
    chain(rule.get("steps"), EVENT_ID, "next")
    converted: dict[str, Any] = {
        "v": VERSION,
        "trigger": {"type": trigger.get("type"), "options": copy.deepcopy(trigger.get("options") or {})},
        "nodes": nodes, "links": links,
        "cooldown": copy.deepcopy(rule.get("cooldown") or {"scope": "none", "seconds": 0}),
        "bot_actions": rule.get("bot_actions") is True,
    }
    layout = rule.get("layout")
    if isinstance(layout, dict):
        converted["layout"] = {key: point for key, point in layout.items() if key in used}
    if _template_key(rule.get("template")):
        converted["template"] = rule["template"]
    return converted


def _v1_parts(rule: dict[str, Any]):
    for condition in rule.get("conditions") or []:
        if isinstance(condition, dict):
            yield condition

    def walk(steps: Any):
        for step in steps if isinstance(steps, list) else []:
            if not isinstance(step, dict):
                continue
            yield step
            for condition in step.get("conditions") or []:
                if isinstance(condition, dict):
                    yield condition
            yield from walk(step.get("then"))
            yield from walk(step.get("otherwise"))

    yield from walk(rule.get("steps"))


# ---------- checking a graph ----------

class Problems:
    """What is wrong with a graph, node by node. Errors stop it being
    published or switched on; warnings are only shown."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, message: str, node: str | None = None, port: str | None = None, *, level: str = "error") -> None:
        self.items.append({"level": level, "message": message, "node": node, "field": port})

    def error(self, exc: RuleError, node_id: str | None) -> None:
        """A field check's error; its where (node.field, node.args.name) keeps the part after the node."""
        port = exc.where.split(".", 1)[1] if exc.where and "." in exc.where else None
        self.add(str(exc), node_id, port)


def where_of(problem: dict[str, Any]) -> str | None:
    """A problem's place as one string (RuleError.where): node, node.field, or a rule field."""
    if problem["node"] is None:
        return problem["field"]
    return problem["node"] + (f".{problem['field']}" if problem["field"] else "")


def _clean_options(spec: dict[str, Any], options: Any, node_id: str, wired: set[str], problems: Problems) -> dict[str, Any]:
    options = options if isinstance(options, dict) else {}
    cleaned = {}
    for spec_field in spec["fields"]:
        key = spec_field["key"]
        if key in wired:
            spec_field = {**spec_field, "required": False}  # the wire gives it
        try:
            cleaned[key] = model._clean_value(spec_field, options.get(key), f"{node_id}.{key}")
        except RuleError as exc:
            problems.error(exc, node_id)
            default = spec_field.get("default")
            cleaned[key] = list(default) if isinstance(default, list) else default
    return cleaned


def _template_key(value: Any) -> str:
    """A template key worth keeping on a rule (lowercase letters, digits and dashes), or ''."""
    return value if isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", value) else ""


def check(rule: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """(the rule cleaned as far as it goes, its problems). Raises RuleError only
    for something that isn't a rule at all, never for what someone built."""
    if not isinstance(rule, dict):
        raise RuleError("What was sent must be a JSON object.")
    rule = ensure_v2(rule)
    if rule.get("v") != VERSION:
        raise RuleError(f"{'These nodes were' if builtins.customizes(rule) else 'This automation was'} made for a newer version ({rule.get('v')}).")
    problems = Problems()

    # the Event
    trigger = rule.get("trigger") if isinstance(rule.get("trigger"), dict) else {}
    trigger_type = trigger.get("type") if trigger.get("type") in TRIGGERS else None
    trigger_options: dict[str, Any] = {}
    if trigger_type is None:
        problems.add("Choose what starts this automation.", EVENT_ID)
    else:
        trigger_options = _clean_options(TRIGGERS[trigger_type], trigger.get("options"), EVENT_ID, set(), problems)
        try:
            model._check_text_match(trigger_options, f"{EVENT_ID}.text")
        except RuleError as exc:
            problems.error(exc, EVENT_ID)
        if trigger_type == "schedule":
            from utils.automations import schedule

            try:
                schedule.check(trigger_options, EVENT_ID)
            except RuleError as exc:
                problems.error(exc, EVENT_ID)
        if trigger_type == "command_before" and trigger_options.get("command"):
            from utils.automations.commands import blockable

            if not blockable(trigger_options["command"]):
                problems.add(f"/{trigger_options['command']} can never be blocked, so a server can always fix its automations.", EVENT_ID, "command")
    have = model.provides(trigger_type) if trigger_type else set()

    # the nodes
    raw_nodes = [n for n in rule.get("nodes") or [] if isinstance(n, dict)] if isinstance(rule.get("nodes"), list) else []
    if len(raw_nodes) > LIMITS["nodes_per_automation"]:
        problems.add(f"{'A module customization' if builtins.customizes(rule) else 'An automation'} can have up to {LIMITS['nodes_per_automation']} nodes.", None)
        raw_nodes = raw_nodes[:LIMITS["nodes_per_automation"]]
    seen: dict[str, dict[str, Any]] = {}
    for raw in raw_nodes:
        node_id = raw.get("id")
        if not isinstance(node_id, str) or not _ID.match(node_id) or node_id == EVENT_ID or node_id in seen:
            continue  # the website gives every node a fresh id; a bad or repeated one is dropped
        if kind_of(raw.get("type")) in (None, "event"):
            problems.add("This isn't something the bot knows how to do (any more).", node_id)
            continue
        seen[node_id] = raw

    # the links (which inputs are wired decides which fields are needed)
    raw_links = rule.get("links") if isinstance(rule.get("links"), list) else []
    links: list[dict[str, str]] = []
    taken_inputs: set[tuple[str, str]] = set()
    taken_flows: set[tuple[str, str]] = set()
    types = {EVENT_ID: trigger_type, **{node_id: raw["type"] for node_id, raw in seen.items()}}
    for raw in raw_links[:LIMITS["nodes_per_automation"] * 12]:
        if not isinstance(raw, dict):
            continue
        source, port, target, to_port = (str(raw.get(k, "")) for k in ("from", "port", "to", "toPort"))
        if types.get(source) is None or types.get(target) is None or source == target:
            continue
        out = next((o for o in outputs_of(types[source]) if o["port"] == port), None) or (event_port(trigger_type, port) if source == EVENT_ID else None)
        options = seen[target].get("options") if target in seen else None
        inp = next((i for i in inputs_of(types[target], options) if i["port"] == to_port), None)
        if out is None or inp is None:
            continue
        if not can_carry(out["type"], inp["type"]):
            problems.add(f"A {out['type']} can't go into {inp['label'] or to_port} (it takes a {inp['type']}).", target, to_port)
            continue
        if out["type"] == "flow":
            if (source, port) in taken_flows:
                continue  # one wire per flow output: the first counts
            taken_flows.add((source, port))
        else:
            if (target, to_port) in taken_inputs:
                continue  # one wire per input
            taken_inputs.add((target, to_port))
        links.append({"from": source, "port": port, "to": target, "toPort": to_port})
    if _has_cycle(links):
        problems.add("The wires go round in a circle somewhere. " + ("Nodes can't loop." if builtins.customizes(rule) else "Automations can't loop."), None)
        links = _break_cycles(links)

    wired = {(link["to"], link["toPort"]) for link in links if link["toPort"] != "in"}
    nodes: list[dict[str, Any]] = []
    for node_id, raw in seen.items():
        spec = spec_of(raw["type"])
        node_wired = {port for (n, port) in wired if n == node_id}
        node: dict[str, Any] = {"id": node_id, "type": raw["type"], "options": _clean_options(spec, raw.get("options"), node_id, node_wired, problems)}
        if kind_of(raw["type"]) != "note":
            _check_node(node, raw, spec, trigger_type, have, node_wired, problems)
        nodes.append(node)

    # what runs
    reached = _reached(links)
    blocks = [n for n in nodes if kind_of(n["type"]) == "block"]
    for node in blocks:
        if node["id"] not in reached:
            problems.add("Not connected: nothing runs this block, so it is left out.", node["id"], level="warning")
    feeding = {link["from"] for link in links}
    for node in nodes:
        if kind_of(node["type"]) == "reporter" and node["id"] not in feeding:
            problems.add("Not connected: this value goes nowhere.", node["id"], level="warning")
    gate = builtins.is_gate(trigger_type)
    if gate:
        # A gate only decides (conditions into Only if); acting is for the module's After spots.
        for node in blocks:
            problems.add("A gate only decides: wire conditions into Only if. Put actions in one of the module's After spots.", node["id"])
        if not any(link["to"] == EVENT_ID and link["toPort"] == "only_if" for link in links):
            problems.add("Wire a condition into Only if: that is what this gate checks.", EVENT_ID, "only_if")
    elif not any(n["id"] in reached for n in blocks):
        problems.add("Add at least one block and wire it to the event.", EVENT_ID, "next")
    total = sum(weight_of(n["type"]) for n in nodes)
    cap = LIMITS["weight_per_customization"] if builtins.is_socket(trigger_type) else LIMITS["weight_per_automation"]
    if total > cap:
        problems.add(f"This weighs {total}, and the most is {cap}. Take some blocks out"
                     + (" or split it into two automations." if cap == LIMITS["weight_per_automation"] else "."), None, "weight")

    # cooldown and the rest, as in version 1
    cooldown = rule.get("cooldown") if isinstance(rule.get("cooldown"), dict) else {}
    scope = str(cooldown.get("scope") or "none")
    if scope not in model.COOLDOWN_SCOPES:
        problems.add("Choose who the cooldown applies to.", None, "cooldown")
        scope = "none"
    seconds_raw = str(cooldown.get("seconds") or 0)
    seconds = 0
    if not model.is_digits(seconds_raw) or int(seconds_raw) > model.MAX_COOLDOWN_SECONDS:
        problems.add("A cooldown is a number of seconds, up to a week.", None, "cooldown")
    elif scope != "none":
        seconds = int(seconds_raw)
    if seconds and (scope == "member" and "member" not in have or scope == "channel" and "channel" not in have):
        problems.add(f"This trigger has no {scope} to keep a cooldown for.", None, "cooldown")
    cleaned: dict[str, Any] = {
        "v": VERSION,
        "trigger": {"type": trigger_type, "options": trigger_options},
        "nodes": nodes, "links": links,
        "cooldown": {"scope": scope if seconds else "none", "seconds": seconds},
        "bot_actions": rule.get("bot_actions") is True,  # only a real true (audit F-108)
    }
    ids = {EVENT_ID, *seen}
    layout = model._layout(rule.get("layout"), ids)
    if layout:
        cleaned["layout"] = layout
    template = _template_key(rule.get("template"))
    if template:  # the template it was started from, so the editor's Reset can go back to it (owner, B-19)
        cleaned["template"] = template
    collapsed = rule.get("collapsed")
    if isinstance(collapsed, list):
        kept = sorted({n for n in collapsed if isinstance(n, str) and n in ids})
        if kept:
            cleaned["collapsed"] = kept
    return cleaned, problems.items


def _check_node(node: dict[str, Any], raw: dict[str, Any], spec: dict[str, Any], trigger_type: str | None, have: set[str],
                wired: set[str], problems: Problems) -> None:
    node_id, node_type, options = node["id"], node["type"], node["options"]
    needs = spec.get("needs")
    target = TARGETS.get(needs, (None,))[0]
    if node_type == "block_command" and "block" not in have:
        problems.add("Only an \"about to\" event (a command, a tag or a form about to be sent) can block.", node_id)
    elif needs and needs not in have and target not in wired:
        problems.add(f"Needs a {needs}: wire one in, or pick a trigger that has one.", node_id, target)
    if trigger_type in model.DECIDING_TRIGGERS and kind_of(node_type) == "block" and node_type not in model.BEFORE_STEPS:
        what, after = {"tag_before": ("a tag runs", "A tag is used"), "form_before": ("a form is sent", "Someone sends a form")}.get(
            trigger_type, ("a command runs", "A command was used"))
        problems.add(f"\"{spec['label']}\" can't come before {what}: there is only a moment to decide. "
                     f"Use Block it, If, Stop and variables here, and a \"{after}\" automation for the rest.", node_id)
    # A channel left empty means the event's own; some events don't happen in one (a join, a schedule).
    if (kind_of(node_type) == "block" and node_type not in ("run_command", "music_join") and "channel" not in have
            and not (node_type == "post_answers" and options.get("where") == "dm") and "channel" not in wired
            and not options.get("channel") and any(f["key"] == "channel" and f["kind"] == "channel" for f in spec["fields"])):
        problems.add("Choose a channel: this event doesn't happen in one.", node_id, "channel")
    if node_type == "music_join":
        if not options.get("channel") and "channel" not in wired and not {"channel", "member"} & have:
            problems.add("Choose a voice channel: this event has no voice channel or member to follow.", node_id, "channel")
        if options.get("announce") == "channel" and not options.get("announce_channel") and "announce_channel" not in wired:
            problems.add("Choose the channel for \"Now playing\", or pick another place for it.", node_id, "announce_channel")
    if node_type == "music_play":
        if options.get("source") == "playlist" and not options.get("playlist") and "playlist" not in wired:
            problems.add("Name the playlist to play.", node_id, "playlist")
        elif options.get("source") != "playlist" and not options.get("query") and "query" not in wired:
            problems.add("Write what to search for, or paste a link.", node_id, "query")
    if node_type == "create_channel" and options.get("kind") == "category" and (options.get("parent") or "parent" in wired):
        problems.add("A category can't go inside another category.", node_id, "parent")
    if node_type == "cooldown" and options.get("per") in ("member", "channel") and options["per"] not in have:
        problems.add(f"This event has no {options['per']} to keep a cooldown for: pick another, or \"The whole server\".", node_id, "per")
    if options.get("scope") == "member" and "member" not in have:
        problems.add("This trigger has no member to keep a value for.", node_id, "scope")
    if node_type in ("send_message", "reply", "dm_member") and not (
            options.get("content") or options.get("embed_description") or options.get("embed_title")
            or {"content", "embed_description", "embed_title"} & wired):
        problems.add("Write the message, or an embed title or text.", node_id, "content")
    if node_type in CONDITIONS:
        if "text" not in wired:
            try:
                model._check_text_match(options, f"{node_id}.text")
            except RuleError as exc:
                problems.error(exc, node_id)
        if node_type == "time_between" and not {"start", "end"} & wired and options.get("start") is not None and options.get("start") == options.get("end"):
            problems.add("The start and end hour can't be the same.", node_id, "start")
    for spec_field in spec["fields"]:
        if spec_field["kind"] == "template" and spec_field["key"] not in wired:
            from utils.automations.variables import math_problems

            for message in math_problems(options.get(spec_field["key"])):
                problems.add(message, node_id, spec_field["key"])
    if node_type == "wait_until" and "at" not in wired:
        from utils.automations import schedule

        if not schedule._CLOCK.match(str(options.get("at") or "")):
            problems.add("Time: give a time like 18:00 (24-hour clock).", node_id, "at")
    if node_type == "text_test" and options.get("op") == "regex" and "pattern" not in wired:
        try:
            model._check_text_match({"match": "regex", "text": options.get("pattern")}, f"{node_id}.pattern")
        except RuleError as exc:
            problems.error(exc, node_id)
    if node_type == "run_command":
        try:
            extra = model._run_command_extras({**raw, "options": options}, trigger_type or "", node_id, [0], 0)
        except RuleError as exc:
            problems.error(exc, node_id)
            extra = {"args": {}}
        node["args"] = extra["args"]


def _has_cycle(links: list[dict[str, str]]) -> bool:
    edges: dict[str, set[str]] = {}
    for link in links:
        edges.setdefault(link["from"], set()).add(link["to"])
    state: dict[str, int] = {}

    def visit(node: str) -> bool:
        state[node] = 1
        for nxt in edges.get(node, ()):
            if state.get(nxt) == 1 or (state.get(nxt) is None and visit(nxt)):
                return True
        state[node] = 2
        return False

    return any(state.get(n) is None and visit(n) for n in list(edges))


def _break_cycles(links: list[dict[str, str]]) -> list[dict[str, str]]:
    """The links in order, leaving out each one that would close a circle."""
    kept: list[dict[str, str]] = []
    for link in links:
        if not _has_cycle([*kept, link]):
            kept.append(link)
    return kept


def _reached(links: list[dict[str, str]]) -> set[str]:
    """Nodes a flow wire reaches from the Event."""
    flows: dict[str, list[str]] = {}
    for link in links:
        if link["toPort"] == "in":
            flows.setdefault(link["from"], []).append(link["to"])
    found, todo = set(), [EVENT_ID]
    while todo:
        for nxt in flows.get(todo.pop(), []):
            if nxt not in found:
                found.add(nxt)
                todo.append(nxt)
    return found


def validate(rule: Any) -> dict[str, Any]:
    """The rule, checked and cleaned, or RuleError for its first error
    (what publishing and switching on need)."""
    cleaned, problems = check(rule)
    errors = [p for p in problems if p["level"] == "error"]
    if errors:
        raise RuleError(errors[0]["message"], where=where_of(errors[0]))
    return cleaned


# ---------- reading a graph ----------

def nodes_of(rule: Any, kind: str | None = None) -> list[dict[str, Any]]:
    rule = ensure_v2(rule)
    nodes = rule.get("nodes") if isinstance(rule, dict) and isinstance(rule.get("nodes"), list) else []
    # A draft is kept as sent, so a node's options may be anything: readers get a dict (audit 3 F-120).
    return [n if isinstance(n.get("options", {}), dict) else {**n, "options": {}}
            for n in nodes if isinstance(n, dict) and isinstance(n.get("type"), str) and (kind is None or kind_of(n.get("type")) == kind)]


def flow_order(rule: Any) -> list[dict[str, Any]]:
    """Blocks in the order a person reads them: depth first from the Event,
    an If's then before its else before its next, each block once."""
    rule = ensure_v2(rule)
    by_id = {n["id"]: n for n in nodes_of(rule)}
    nxt = {(l["from"], l["port"]): l["to"] for l in rule.get("links", []) if l.get("toPort") == "in"}
    order: list[dict[str, Any]] = []
    seen: set[str] = set()

    def walk(source: str, port: str) -> None:
        node_id = nxt.get((source, port))
        while node_id and node_id not in seen and node_id in by_id:
            seen.add(node_id)
            node = by_id[node_id]
            order.append(node)
            for port in branch_ports(node["type"]):
                walk(node_id, port)
            node_id = nxt.get((node_id, "next"))

    walk(EVENT_ID, "next")
    return order


def upstream(rule: Any, node_id: str, port: str) -> list[dict[str, Any]]:
    """Every node whose value flows (directly or through others) into one input."""
    rule = ensure_v2(rule)
    by_id = {n["id"]: n for n in nodes_of(rule)}
    into: dict[tuple[str, str], str] = {(l["to"], l["toPort"]): l["from"] for l in rule.get("links", []) if l.get("toPort") != "in"}
    found, todo, seen = [], [into.get((node_id, port))], set()
    while todo:
        current = todo.pop(0)
        if not current or current in seen or current not in by_id:
            continue
        seen.add(current)
        found.append(by_id[current])
        todo.extend(source for (target, _port), source in into.items() if target == current)
    return found


def main_chain(rule: Any) -> list[dict[str, Any]]:
    """The blocks every run reaches: from the Event along next wires, stepping
    over an If's branches to its next."""
    rule = ensure_v2(rule)
    by_id = {n["id"]: n for n in nodes_of(rule)}
    nxt = {(l["from"], l["port"]): l["to"] for l in rule.get("links", []) if l.get("toPort") == "in"}
    chain, seen = [], set()
    node_id = nxt.get((EVENT_ID, "next"))
    while node_id and node_id in by_id and node_id not in seen:
        seen.add(node_id)
        chain.append(by_id[node_id])
        node_id = nxt.get((node_id, "next"))
    return chain
