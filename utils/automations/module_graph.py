"""A module's whole node tree on one canvas, for the website's module editor
(owner decision 2026-12-05: Configure opens the full editor with the whole
module).

The canvas is one version 2 graph:

- the Event node (id "trigger") is the module itself ("module:<key>"), locked;
  the website doesn't draw it;
- each event the module acts on is one locked trigger node, a "lane"
  ("module:<key>:@<lane>"), listing what the module does then (its blocks,
  "module:<key>:<block>", which aren't nodes of their own any more);
- each spot is its own trigger node (builtin:<key>:<spot>), drawn docked under
  its lane as that trigger's "Only if" or "Afterwards" socket, where the server
  wires its conditions (a gate) or blocks (an After spot) (owner, B-12: one
  trigger instead of two "when" nodes chained together);
- everything else is the server's customizations, one per spot.

The website splits the canvas back into one rule per spot when it saves, and
each is checked and stored like any customization: the spots and their keys
are what they always were.

This is only for showing and editing: nothing here runs.
"""

from __future__ import annotations

import copy
import math
import re
from typing import Any

from utils.automations import builtins, graph

Y_STEP = 300  # the module's own nodes go top to bottom; customizations grow sideways
LANE_X = 1200  # each event's trigger (a lane) sits in its own column, its spots and customizations under it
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


def lane_type(key: str, lane: str) -> str:
    return f"module:{key}:@{lane}"


def lane_id(lane: str) -> str:
    return _short("zl", lane)


def lanes(key: str) -> list[dict[str, Any]]:
    """The events the module acts on, each with its blocks and spots in order. A module
    without "lanes" has one: its whole chain, named after its events."""
    spec = builtins.BUILTINS[key]
    raw = spec.get("lanes") or [{"id": "main", "label": "; ".join(spec["events"]), "chain": [item for _, item in chain(key)]}]
    return [{"id": lane["id"], "label": lane["label"], "chain": list(lane["chain"]),
             "blocks": [item for item in lane["chain"] if item not in spec["sockets"]],
             "spots": [item for item in lane["chain"] if item in spec["sockets"]]} for lane in raw]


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
        blocks = {b["id"]: b for b in spec["blocks"]}
        for lane in lanes(key):
            out[lane_type(key, lane["id"])] = {
                "kind": "block", "category": "Events", "group": "Modules", "label": lane["label"],
                "help": "What the module does: " + "; ".join(blocks[b]["label"] for b in lane["blocks"]) + "." if lane["blocks"] else lane["label"],
                "fields": [], "inputs": [], "outputs": [], "variadic": False, "weight": 0, "hidden": True, "locked": True,
                "module": key, "lane": lane["id"], "blocks": [block_type(key, b) for b in lane["blocks"]], "spots": list(lane["spots"]),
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
    order = [graph.EVENT_ID]  # every node the module brings, in drawing order
    taken = {graph.EVENT_ID}
    where: dict[str, tuple[int, int]] = {}
    lane_list = lanes(key)
    for column, lane in enumerate(lane_list):
        x = column * LANE_X
        node_id = lane_id(lane["id"])
        nodes.append({"id": node_id, "type": lane_type(key, lane["id"]), "options": {}})
        layout[node_id] = [x, 0]
        taken.add(node_id)
        order.append(node_id)
        for row, item in enumerate(lane["spots"], start=1):  # the website docks them under the lane
            node_id = spot_id(item)
            nodes.append({"id": node_id, "type": builtins.socket_trigger(key, item), "options": {}})
            layout[node_id] = [x, row * Y_STEP]
            where[item] = (x, row * Y_STEP)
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
        "chain": [],  # nothing is drawn between nodes any more: spots dock under their lane (B-12)
        "lanes": [{"id": lane["id"], "label": lane["label"], "node": lane_id(lane["id"]), "spots": list(lane["spots"]),
                   "blocks": [block_type(key, b) for b in lane["blocks"]]} for lane in lane_list],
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
