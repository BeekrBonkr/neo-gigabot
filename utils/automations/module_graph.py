"""A module's whole node tree on one canvas, for the website's module editor
(owner decision 2026-12-05: Configure opens the full editor with the whole
module).

The canvas is one version 2 graph:

- the Event node (id "trigger") is the module itself ("module:<key>"), locked;
- each of the module's own blocks is a locked node ("module:<key>:<block>");
- each spot is its own trigger node (builtin:<key>:<spot>), where the server
  wires its conditions (a gate) or blocks (an After spot);
- everything else is the server's customizations, one per spot.

Locked nodes have no sockets: the website draws the module's order between
them ("chain"). The website splits the canvas back into one rule per spot
when it saves, and each is checked and stored like any customization.

This is only for showing and editing: nothing here runs.
"""

from __future__ import annotations

import copy
import math
import re
from typing import Any

from utils.automations import builtins, graph

Y_STEP = 300  # the module's own nodes go top to bottom; customizations grow sideways
_ID = re.compile(r"^[a-z0-9]{1,16}$")


def event_type(key: str) -> str:
    return f"module:{key}"


def block_type(key: str, block: str) -> str:
    return f"module:{key}:{block}"


def _short(prefix: str, raw: str) -> str:
    return (prefix + re.sub(r"[^a-z0-9]", "", raw.lower()))[:16]


def block_id(block: str) -> str:
    return _short("zm", block)


def spot_id(spot: str) -> str:
    return _short("zp", spot)


def chain(key: str) -> list[tuple[str, str]]:
    """The module's order, as (kind, id): its gate(s) first, then its blocks with
    each After spot after the block it follows."""
    spec = builtins.BUILTINS[key]
    if spec.get("chain"):
        return [("spot" if item in spec["sockets"] else "block", item) for item in spec["chain"]]
    out = [("spot", s) for s, v in spec["sockets"].items() if v["kind"] == "gate"]
    out += [("block", b["id"]) for b in spec["blocks"]]
    out += [("spot", s) for s, v in spec["sockets"].items() if v["kind"] != "gate"]
    return out


def _events_text(spec: dict[str, Any]) -> str:
    """What the module listens for, as its when node's description (no "Starts on:" prefix, owner B-02)."""
    text = "; ".join(spec["events"])
    return (text[:1].upper() + text[1:] + ".") if text else ""


def node_types() -> dict[str, dict[str, Any]]:
    """The locked nodes, for the editor's catalog (catalog["nodes"])."""
    out = {}
    for key, spec in builtins.BUILTINS.items():
        out[event_type(key)] = {
            "kind": "event", "category": "Events", "group": "Modules", "label": f"{spec['name']} module",
            "help": _events_text(spec), "fields": [], "inputs": [], "outputs": [], "variadic": False,
            "weight": 0, "hidden": True, "locked": True, "module": key,
        }
        for block in spec["blocks"]:
            out[block_type(key, block["id"])] = {
                "kind": "block", "category": "Module", "group": spec["name"], "label": block["label"], "help": block["about"],
                "fields": [], "inputs": [], "outputs": [], "variadic": False, "weight": 0, "hidden": True, "locked": True,
                "module": key, "block": block["id"], "knobs": list(block["knobs"]),
            }
    return out


def triggers() -> dict[str, dict[str, Any]]:
    """The module events, for catalog["triggers"] (the builder looks the event
    up there). Never in model.TRIGGERS: no rule can be saved with one."""
    return {event_type(key): {"label": f"{spec['name']} module", "group": "Modules", "provides": [], "fields": [], "hidden": True,
                              "help": _events_text(spec), "module": key}
            for key, spec in builtins.BUILTINS.items()}


def compose(key: str, rules: dict[str, Any]) -> dict[str, Any]:
    """The module's canvas with each spot's customization (rules: spot id ->
    its rule, or None) placed at its spot. Ids that clash are renamed."""
    spec = builtins.BUILTINS[key]
    nodes: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    layout: dict[str, list[int]] = {graph.EVENT_ID: [0, 0]}
    collapsed: list[str] = []
    order = [graph.EVENT_ID]
    taken = {graph.EVENT_ID}
    where: dict[str, tuple[int, int]] = {}
    for index, (kind, item) in enumerate(chain(key), start=1):
        node_id = spot_id(item) if kind == "spot" else block_id(item)
        node_type = builtins.socket_trigger(key, item) if kind == "spot" else block_type(key, item)
        nodes.append({"id": node_id, "type": node_type, "options": {}})
        layout[node_id] = [0, index * Y_STEP]
        where[item] = (0, index * Y_STEP)
        taken.add(node_id)
        order.append(node_id)
    spots: dict[str, Any] = {}
    for spot in spec["sockets"]:
        raw = rules.get(spot)
        base = {"cooldown": {"scope": "none", "seconds": 0}, "bot_actions": False}
        if isinstance(raw, dict):
            rule = graph.ensure_v2(copy.deepcopy(raw))
            if isinstance(rule, dict) and graph.is_v2(rule):
                base = {"cooldown": rule.get("cooldown") or base["cooldown"], "bot_actions": bool(rule.get("bot_actions"))}
                _place(rule, spot_id(spot), where[spot], taken, nodes, links, layout, collapsed)
        spots[spot] = {"node": spot_id(spot), "base": base}
    return {
        "rule": {"v": graph.VERSION, "trigger": {"type": event_type(key), "options": {}}, "nodes": nodes, "links": links,
                 "layout": layout, **({"collapsed": sorted(collapsed)} if collapsed else {})},
        "chain": [[a, b] for a, b in zip(order, order[1:])],
        "spots": spots,
    }


def _place(rule: dict[str, Any], node_id: str, at: tuple[int, int], taken: set[str], nodes: list, links: list, layout: dict, collapsed: list) -> None:
    # a draft is kept as sent, so every part is type-checked here: one odd draft must not break the editor (audit 4 F-159)
    rename = {graph.EVENT_ID: node_id}
    for raw in _list(rule.get("nodes")):
        if not isinstance(raw, dict):
            continue
        old = raw.get("id")
        if not isinstance(old, str) or not _ID.match(old) or old == graph.EVENT_ID:
            continue
        new = old
        n = 1
        while new in taken:
            new = f"{old[:13]}{n}"
            n += 1
        taken.add(new)
        rename[old] = new
        nodes.append({**raw, "id": new})
    own = rule.get("layout") if isinstance(rule.get("layout"), dict) else {}
    origin = own.get(graph.EVENT_ID) if _point(own.get(graph.EVENT_ID)) else [0, 0]
    for old, point in own.items():
        if old in rename and old != graph.EVENT_ID and _point(point):
            layout[rename[old]] = [int(point[0] - origin[0] + at[0]), int(point[1] - origin[1] + at[1])]
    for link in _list(rule.get("links")):
        if isinstance(link, dict) and isinstance(link.get("from"), str) and isinstance(link.get("to"), str) \
                and link["from"] in rename and link["to"] in rename:
            links.append({**link, "from": rename[link["from"]], "to": rename[link["to"]]})
    collapsed.extend(rename[c] for c in _list(rule.get("collapsed")) if isinstance(c, str) and c in rename and c != graph.EVENT_ID)


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _point(value: Any) -> bool:
    """[x, y] with finite numbers."""
    return (isinstance(value, list) and len(value) == 2
            and all(isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n) for n in value))
