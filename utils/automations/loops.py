"""Loops between automations (owner, 2026-12-06).

Inside one automation the wires can't go round in a circle (graph.py). This
catches the ways around that, between automations: Call automation, Run a tag
(and the automations that tag starts) and Broadcast (and the automations
listening for it). An automation that would end up setting itself off again
can't be published; the node that starts the round trip gets the problem.
"""

from __future__ import annotations

from typing import Any

from utils.automations import graph


def _nodes(rule: Any) -> list[dict[str, Any]]:
    try:
        rule = graph.ensure_v2(rule)
    except Exception:  # noqa: BLE001 - an unreadable rule starts nothing
        return []
    nodes = rule.get("nodes") if isinstance(rule, dict) else None
    return [n for n in nodes or [] if isinstance(n, dict)]


def _trigger(rule: Any) -> dict[str, Any]:
    trigger = rule.get("trigger") if isinstance(rule, dict) else None
    return trigger if isinstance(trigger, dict) else {}


def _sets_off(node: dict[str, Any]) -> tuple[str, str] | None:
    """What a node sets off: ("automation", id), ("tag", name) or ("signal", name)."""
    options = node.get("options") or {}
    kind = node.get("type")
    if kind == "run_automation" and str(options.get("automation") or "").isdigit():
        return "automation", str(options["automation"])
    if kind == "run_tag" and options.get("tag"):
        return "tag", str(options["tag"]).lower()
    if kind == "run_command" and options.get("command") == "tag" and str((node.get("args") or {}).get("name") or ""):
        return "tag", str(node["args"]["name"]).lower()  # /tag run by a block runs that tag too (audit 5, F-253)
    if kind == "fire_signal" and options.get("signal"):
        return "signal", str(options["signal"])
    return None


def _listeners(rules: dict[str, Any], what: tuple[str, str]) -> list[str]:
    kind, key = what
    if kind == "automation":
        return [key] if key in rules else []
    found = []
    for automation_id, rule in rules.items():
        trigger = _trigger(rule)
        options = trigger.get("options") or {}
        if kind == "tag" and trigger.get("type") in ("tag_used", "tag_before") and (not options.get("tags") or key in options["tags"]):
            found.append(automation_id)
        elif kind == "signal" and trigger.get("type") == "signal_received" and str(options.get("signal") or "") == key:
            found.append(automation_id)
    return found


def _say(what: tuple[str, str], names: dict[str, str]) -> str:
    kind, key = what
    if kind == "automation":
        return f"calls {names.get(key, 'an automation')}"
    return f"runs /tag {key}" if kind == "tag" else f"broadcasts {key}"


def problems(entries: list[dict[str, Any]], automation_id: Any, rule: Any) -> list[dict[str, Any]]:
    """Problems for `rule` (the automation `automation_id`, None for a new one) among the server's
    published automations: one per node that leads back to this automation."""
    me = str(automation_id) if automation_id else "new"
    rules: dict[str, Any] = {str(e["id"]): e["rule"] for e in entries
                             if e.get("published") and not e.get("builtin") and str(e["id"]) != me and e.get("rule")}
    names = {str(e["id"]): f"\"{e['name']}\"" for e in entries}
    rules[me] = rule
    names[me] = "this automation"

    def path_back(start: str, seen: set[str]) -> list[str] | None:
        """The steps from automation `start` back to this one, or None."""
        if start == me:
            return []
        if start in seen:
            return None
        seen.add(start)
        for node in _nodes(rules.get(start)):
            what = _sets_off(node)
            if what is None:
                continue
            for target in _listeners(rules, what):
                rest = path_back(target, seen)
                if rest is not None:
                    return [f"{names.get(start, 'an automation')} {_say(what, names)}", *rest]
        return None

    found = []
    for node in _nodes(rule):
        what = _sets_off(node)
        if what is None:
            continue
        for target in _listeners(rules, what):
            rest = path_back(target, set())
            if rest is not None:
                chain = ", then ".join([f"this {_say(what, names).replace('this automation', 'itself')}"] + rest)
                found.append({"level": "error", "node": node.get("id"), "field": None,
                              "message": f"This would loop: {chain}, which starts this automation again. Automations can't loop."})
                break
    return found
