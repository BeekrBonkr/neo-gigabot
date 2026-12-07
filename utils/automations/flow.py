"""Running a node graph (rule version 2).

Blocks run along the flow wires from the Event. When a block runs, the value
of each wired input is worked out first: from the Event (the member who set it
off...), from a block that ran before it (the message it sent), or from a
reporter (a condition, and / or / not), which is worked out right then. Values
are worked out again for every block, so a variable changed by one block is
seen by the next.

An If runs its then or else wires, then its next. Waiting puts the rest aside:
the block to go on with, and the If nexts still to come.

The blocks themselves are carried out as before: the engine's flow blocks
(If, Wait, Broadcast...) and the executor for everything that acts on Discord,
which reads its target from the event. A block with a wired target (another
member, another channel) gets its own copy of the event with that target in.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import re
import time
from datetime import datetime, timezone
from typing import Any

from utils.automations import graph, model, patterns
from utils.automations.graph import EVENT_ID, kind_of, spec_of
from utils.numbers import is_digits

LOGGER = logging.getLogger(__name__)
_TRUE = ("1", "true", "yes", "on", "y")


# ---------- turning values into what an input takes ----------

def as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in _TRUE
    return value is not None


# Fact keys that describe the event's member or channel (cogs/automations.py member_facts, channel_facts).
_OWN_FACTS = {"member": ("member_",), "channel": ("channel_id", "category_id", "parent_id")}


def as_number(value: Any) -> float:
    """Always a finite number: nan is 0 and infinity is held at +/- 1e15, so
    nothing later raises on int() or round()."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    try:
        number = float(value) if isinstance(value, (int, float)) else float(str(value).replace(",", "").strip())
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if number != number:
        return 0.0
    return max(-1e15, min(1e15, number))


def as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return str(int(value)) if value == int(value) else f"{value:g}"
    if isinstance(value, (int, str)):
        return str(value)
    mention = getattr(value, "mention", None)
    if isinstance(mention, str):
        return mention
    content = getattr(value, "content", None)
    if isinstance(content, str):
        return content
    return str(getattr(value, "name", "") or getattr(value, "id", "") or "")


def for_field(spec_field: dict[str, Any], value: Any) -> Any:
    """A wired value as the field would hold it (ids as text, numbers in range)."""
    kind = spec_field["kind"]
    if kind == "bool":
        return as_bool(value)
    if kind == "decimal":
        number = as_number(value)
        number = max(-1e12, min(1e12, number)) if number == number else 0.0
        return int(number) if number == int(number) else number
    if kind in ("number", "duration", "integer"):
        number = int(round(as_number(value)))
        low = spec_field.get("min", 0 if kind != "integer" else -2**31)
        high = spec_field.get("max", 2**31)
        return max(low, min(high, number))
    if kind in ("channel", "role"):
        object_id = getattr(value, "id", None)
        if object_id is not None:
            return str(object_id)
        text = as_text(value).strip("<#@&>")
        return text if is_digits(text) else ""  # str.isdigit alone lets a superscript 2 through to int() (audit 3 F-141)
    return as_text(value)[: int(spec_field.get("max", model.LIMITS["text_length"]))]


class Run:
    """One run of one automation's graph."""

    def __init__(self, engine: Any, automation: dict[str, Any], event: Any, rule: dict[str, Any], *, dry: bool) -> None:
        self.engine = engine
        self.automation = automation
        self.event = event
        self.rule = rule
        self.dry = dry
        self.dry_ran: set[str] = set()  # blocks that acted only as a dry run, so their outputs are empty
        self.nodes = {n["id"]: n for n in rule.get("nodes", [])}
        links = rule.get("links", [])
        self.data_in = {(l["to"], l["toPort"]): (l["from"], l["port"]) for l in links if l["toPort"] != "in"}
        self.flow_out = {(l["from"], l["port"]): l["to"] for l in links if l["toPort"] == "in"}
        self.results: list[dict[str, Any]] = []
        self.outputs: dict[tuple[str, str], Any] = {}   # what blocks gave once they ran
        self.cache: dict[tuple[str, str], Any] = {}     # reporter values, for one block
        self.checks: list[dict[str, Any]] = []          # conditions checked for the current block
        self.evaluated = 0                              # nodes worked out, for the watchdog
        self.counted_evaluations = 0                    # of those, how many the server's minute budget has seen
        self.actions = 0                                # blocks that acted on Discord
        self.clock = getattr(getattr(engine, "limits", None), "clock", None) or time.monotonic
        self.started = self.clock()
        self.awaited = 0.0                              # time spent waiting on Discord and on chained automations

    def busy(self) -> float:
        """Seconds this run kept the bot busy: its time so far, less its waits on Discord."""
        return self.clock() - self.started - self.awaited

    # ---------- values ----------

    def input(self, node_id: str, port: str, default: Any = None) -> Any:
        source = self.data_in.get((node_id, port))
        return default if source is None else self.output(*source)

    def wired(self, node_id: str, port: str) -> bool:
        return (node_id, port) in self.data_in

    def output(self, node_id: str, port: str) -> Any:
        key = (node_id, port)
        if key in self.cache:
            return self.cache[key]
        if node_id == EVENT_ID:
            value = self._event_output(port)
        else:
            node = self.nodes.get(node_id)
            if node is None:
                value = None
            elif kind_of(node["type"]) == "reporter":
                self.cache[key] = None  # a guard; the checker refuses loops
                value = self._report(node)
                # each value counts on the watchdog, so one block's inputs can't keep the bot busy (audit 3 F-128)
                self.engine.watch_busy(self)
                if isinstance(value, dict) and (spec_of(node["type"]) or {}).get("outputs"):  # an info node: every output at once
                    for out_port, out_value in value.items():
                        self.cache[(node_id, out_port)] = out_value
                    value = value.get(port)
            else:
                value = self.outputs.get(key)  # None until that block has run
        self.cache[key] = value
        return value

    def _event_output(self, port: str) -> Any:
        if port == "value":
            return self.event.values.get("signal.value", "")
        if port.startswith(("opt:", "ans:")):  # a tag's option (graph.tag_option_port) or a form's answer (graph.answer_port)
            _, kind, name = port.split(":", 2)
            raw = (self.event.facts.get("tag_options" if port.startswith("opt:") else "form_answers") or {}).get(name)
            if isinstance(raw, list):
                raw = ", ".join(str(v) for v in raw)  # checkboxes
            if raw is None:
                return None
            guild = self.event.objects.get("guild")
            if kind in ("member", "channel", "role"):
                getter = {"member": "get_member", "channel": "get_channel", "role": "get_role"}[kind]
                found = getattr(guild, getter, None)
                return found(int(raw)) if found is not None and str(raw).isdigit() else None
            if kind == "number":
                try:
                    number = float(raw)
                except ValueError:
                    return None
                return int(number) if number.is_integer() else number
            if kind == "yes_no":
                return str(raw).lower() == "true"
            return str(raw)
        return self.event.objects.get(port)

    def options(self, node: dict[str, Any]) -> dict[str, Any]:
        """The node's options with every wired field filled in from its wire.
        Wired text for a {variables} field comes back as a placeholder for the
        value (see `template_values`), so it is put in, never read as a template."""
        spec = spec_of(node["type"]) or {"fields": []}
        options = dict(node.get("options") or {})
        for spec_field in spec["fields"]:
            key = spec_field["key"]
            if not self.wired(node["id"], key):
                continue
            value = for_field(spec_field, self.input(node["id"], key))
            options[key] = "{in.%s}" % key if spec_field["kind"] == "template" else value
        return options

    def _dry_stand_ins(self, node: dict[str, Any], options: dict[str, Any]) -> dict[str, str]:
        """In a dry run, the wired channel fields that came out empty only because
        the block giving them was itself a dry run (Create channel makes nothing),
        with the words to show in place of the channel."""
        if not self.dry:
            return {}
        found: dict[str, str] = {}
        for spec_field in (spec_of(node["type"]) or {"fields": []})["fields"]:
            key = spec_field["key"]
            source = self.data_in.get((node["id"], key))
            if spec_field["kind"] != "channel" or source is None or options.get(key) != "":
                continue
            giver = self.nodes.get(source[0])
            if giver is None or source[0] not in self.dry_ran or source[1] not in graph.STEP_GIVES.get(giver["type"], {}):
                continue
            output = (graph.STEP_GIVES_LABELS.get((giver["type"], source[1])) or source[1]).lower()
            found[key] = f"the {output} from {model.STEPS[giver['type']]['label']}"
        return found

    def _empty_wired_target(self, node: dict[str, Any], options: dict[str, Any]) -> str | None:
        """Why the block can't run, if a channel or role wired into it came out empty."""
        spec = spec_of(node["type"]) or {"fields": []}
        for spec_field in spec["fields"]:
            if spec_field["kind"] in ("channel", "role") and self.wired(node["id"], spec_field["key"]):
                if options.get(spec_field["key"]) == "":
                    return f"No {spec_field['kind']} came in on the wire, so nothing was done."
        return None

    def template_values(self, node: dict[str, Any]) -> dict[str, str]:
        spec = spec_of(node["type"]) or {"fields": []}
        return {f"in.{f['key']}": for_field(f, self.input(node["id"], f["key"])) for f in spec["fields"]
                if f["kind"] == "template" and self.wired(node["id"], f["key"])}

    def _report(self, node: dict[str, Any]) -> Any:
        self.evaluated += 1
        node_type = node["type"]
        options = self.options(node)
        if node_type == "get_variable":
            return self._variable(options)
        if node_type in graph.INFO:
            return self._sense(node, graph.INFO[node_type], options)
        if node_type in graph.OPERATORS:
            return _operate(node_type, options, self, node["id"])
        facts = self.event.facts
        spec = spec_of(node_type)
        if options.get("match") == "regex" and self.wired(node["id"], "text"):
            # a typed pattern was checked when saving; a wired one may come from a member, so it is plain text
            options = {**options, "text": re.escape(as_text(options.get("text")))}
        target = graph.TARGETS.get(spec.get("needs"), (None,))[0]
        if target and self.wired(node["id"], target):
            value = self.input(node["id"], target)
            found = self.engine.facts_for(spec["needs"], value)
            if not found:  # nobody/nothing came down the wire: don't fall back on the event's own member or channel
                entry = {"id": node["id"], "type": node_type, "label": spec["label"], "passed": False, "why": f"no {spec['needs']} came in"}
                if len(self.checks) < 50:
                    self.checks.append(entry)
                return False
            facts = {**facts, **found}
        passed, why = self.engine.check(node_type, options, facts)
        entry = {"id": node["id"], "type": node_type, "label": spec["label"], "passed": passed, "why": why}
        if len(self.checks) < 50:
            self.checks.append(entry)
        return passed

    def _sense(self, node: dict[str, Any], spec: dict[str, Any], options: dict[str, Any]) -> Any:
        """An info node's outputs (a dict), or what a find node found."""
        if spec.get("finds"):
            return self.engine.find(spec["finds"], as_text(options.get("query")), self.event)
        needs = spec.get("needs")
        if spec.get("reads") in ("form", "form_member"):  # forms info: which form is a field (owner, 2026-12-07)
            member = None
            if needs == "member":
                member = self.input(node["id"], graph.TARGETS["member"][0]) if self.wired(node["id"], graph.TARGETS["member"][0]) else self.event.objects.get("member")
            return self.engine.form_info(spec["reads"], str(options.get("form") or ""), member, self.event)
        if needs is None:
            target = self.event.objects.get("guild")
        elif self.wired(node["id"], graph.TARGETS[needs][0]):
            target = self.input(node["id"], graph.TARGETS[needs][0])
        else:
            target = self.event.objects.get(needs)
        return self.engine.info(spec["reads"], target, self.event)

    def _variable(self, options: dict[str, Any]) -> Any:
        """A variable's value, as its declared type (text when undeclared)."""
        name, scope = options.get("name") or "", options.get("scope") or "server"
        raw = (self.event.facts.get("vars") or {}).get(scope, {}).get(name)
        kind = (self.event.facts.get("var_kinds") or {}).get(name, "text")
        if kind == "number":
            return as_number(raw)
        if kind == "boolean":
            return as_bool(raw)
        return "" if raw is None else str(raw)

    # ---------- running ----------

    async def go(self, at: str | None, stack: list[str | None]) -> None:
        """Run from the block `at`, then each If next left on `stack` (last first)."""
        current = at
        stack = list(stack)
        while True:
            if current is None:
                if not stack:
                    return
                current = stack.pop()
                continue
            node = self.nodes.get(current)
            if node is None or kind_of(node["type"]) != "block":
                current = None
                continue
            current = await self._block(node, stack)
            if current is not None and current in stack:
                current = None  # a branch met an If's next again: that runs once, when its turn comes

    async def _block(self, node: dict[str, Any], stack: list[str | None]) -> str | None:
        """Run one block; the id of the block after it (or None)."""
        self.cache, self.checks = {}, []
        self.evaluated += 1
        self.engine.counted(self)
        first = len(self.results)
        try:
            after = await self._do(node, stack)
            self.engine.counted(self)  # what this block worked out, before going on (or ending)
            return after
        finally:
            if len(self.results) > first:
                entry = self.results[first]
                entry.setdefault("id", node["id"])
                if self.checks and "checks" not in entry:
                    entry["checks"] = list(self.checks)

    async def _do(self, node: dict[str, Any], stack: list[str | None]) -> str | None:
        from utils.automations import engine as engine_module

        node_id, node_type = node["id"], node["type"]
        nxt = self.flow_out.get((node_id, "next"))
        if node_type == "if":
            passed = as_bool(self.input(node_id, "condition", node.get("options", {}).get("condition", True)))
            why = "; ".join(f"{'yes' if c['passed'] else 'no'}: {c['label'].lower()} ({c['why']})" for c in self.checks)
            branch = "then" if passed else "else"
            self.results.append({"type": "if", "label": model.STEPS["if"]["label"], "ok": True, "branch": branch, "checks": list(self.checks),
                                 "result": (f"{'Yes' if passed else 'No'}, so {branch}" + (f" ({why})" if why else ""))[:300]})
            if nxt is not None and nxt not in stack:
                stack.append(nxt)
            return self.flow_out.get((node_id, branch))
        if node_type == "stop":
            self.results.append({"type": "stop", "label": model.STEPS["stop"]["label"], "ok": True, "result": "Stopped here"})
            raise engine_module.Stop
        options = self.options(node)
        step = {"type": node_type, "options": options, "id": node_id}
        if "args" in node:
            step["args"] = node["args"]
        view = self._view(node)
        text = engine_module.Text(view, self.engine.rng)
        if node_type == "wait":
            await self._wait(step, nxt, stack)  # raises Waiting when it really waits
            return nxt
        if node_type == "wait_until":
            from utils.automations import schedule

            now = self.engine.now()
            until = schedule.next_run({"every": "daily", "at": as_text(options.get("at")), "timezone": options.get("timezone")}, now)
            seconds = max(60, int((until - now).total_seconds() + 0.999)) if until else 86400
            await self._wait({**step, "options": {"seconds": seconds}}, nxt, stack)
            return nxt
        flow_block = engine_module.FLOW_STEPS.get(node_type)
        if flow_block is not None:
            began = self.clock()
            self.event.objects.pop("branch", None)
            try:
                await flow_block(self.engine, step, self.automation, self.event, self.results, self.dry, None, text)
            finally:
                self.awaited += self.clock() - began
            for port, (_type, key) in graph.STEP_GIVES.get(node_type, {}).items():
                self.outputs[(node_id, port)] = self.event.objects.get(key)
            return self._branch(node_id, self.event.objects.pop("branch", None), nxt, stack)
        failed = self.flow_out.get((node_id, "failed"))  # where to go when this block fails, if anywhere
        stand_ins = self._dry_stand_ins(node, options)
        if stand_ins:
            # nothing came on the wire because the block before only pretended to run: say so instead of failing
            options.update({key: None for key in stand_ins})
            step["dry_names"] = stand_ins
        empty = self._empty_wired_target(node, options)
        if empty:
            # A wired channel or role that found nothing must not fall back to the
            # event's own channel (audit 3 F-121).
            self.results.append({"type": node_type, "label": model.STEPS[node_type]["label"], "ok": False, "result": empty,
                                 **({"handled": True} if failed else {})})
            if failed is not None:
                return failed
            raise engine_module.StepError(empty)
        if view is not self.event:
            problem = self.engine.wired_problem(step, view, self.automation)
            if problem:
                self.results.append({"type": node_type, "label": model.STEPS[node_type]["label"], "ok": False, "result": problem[:300],
                                     **({"handled": True} if failed else {})})
                if failed is not None:
                    return failed
                raise engine_module.StepError(problem)
        self.actions += 1
        self.engine.acted(self, node_type)
        for _type, key in graph.STEP_GIVES.get(node_type, {}).values():
            view.objects.pop(key, None)  # an earlier block's message is not this one's
        view.objects.pop("branch", None)
        began = self.clock()
        try:
            await self.engine.perform_step(step, self.automation, view, self.results, self.dry, text)
            if self.dry:
                self.dry_ran.add(node_id)
        except engine_module.StepError as exc:
            if failed is None or isinstance(exc, engine_module.Budget):
                raise
            if self.results:
                self.results[-1]["handled"] = True  # the run log shows it failed and went the Failed way
            return failed
        finally:
            self.awaited += self.clock() - began
        for port, (_type, key) in graph.STEP_GIVES.get(node_type, {}).items():
            self.outputs[(node_id, port)] = view.objects.get(key)
        return self._branch(node_id, view.objects.pop("branch", None), nxt, stack)

    def _branch(self, node_id: str, branch: Any, nxt: str | None, stack: list[str | None]) -> str | None:
        """Where a block goes after it ran: one of its own branches (Toggle role's
        added or removed), then its next, like an If; else straight to its next."""
        node = self.nodes.get(node_id) or {}
        if not branch or branch not in graph.branch_ports(node.get("type", "")):
            return nxt
        if self.results:
            self.results[-1].setdefault("branch", branch)
        if nxt is not None and nxt not in stack:
            stack.append(nxt)
        return self.flow_out.get((node_id, branch))

    def _view(self, node: dict[str, Any]) -> Any:
        """The event as this block sees it: wired targets and wired text put in.
        The event itself when nothing is wired."""
        spec = spec_of(node["type"]) or {}
        objects, facts = None, None
        target = graph.TARGETS.get(spec.get("needs"), (None,))[0]
        if target and self.wired(node["id"], target):
            value = self.input(node["id"], target)
            objects = {**self.event.objects, spec["needs"]: value}
            found = self.engine.facts_for(spec["needs"], value) if spec["needs"] in ("member", "channel") else {}
            # the event's own facts about that kind of thing don't belong to what came in
            own = _OWN_FACTS.get(spec["needs"], ())
            facts = {**{k: v for k, v in self.event.facts.items() if not (own and k.startswith(own))}, **found}
            if spec["needs"] == "message":
                objects["message_id"] = getattr(value, "id", None)
                objects["channel"] = getattr(value, "channel", None) or self.event.objects.get("channel")
        values = self.template_values(node)
        wired_fields = any(self.wired(node["id"], f["key"]) for f in spec.get("fields", []))
        if objects is None and not values and not wired_fields:
            return self.event
        return dataclasses.replace(self.event, objects=objects or dict(self.event.objects), facts=facts or self.event.facts,
                                   values={**self.event.values, **values} if values else self.event.values)

    def _saved_outputs(self) -> list[dict[str, Any]]:
        """The messages earlier blocks gave, as ids, so wires from them still
        work after a Wait (audit 3 F-125)."""
        saved = []
        for (node_id, port), value in self.outputs.items():
            kind = graph.STEP_GIVES.get((self.nodes.get(node_id) or {}).get("type", ""), {}).get(port, ("message",))[0]
            if kind == "channel" and getattr(value, "id", None) is not None:
                saved.append({"node": node_id, "port": port, "kind": "channel", "channel": str(value.id)})
                continue
            if kind != "message":
                continue  # a number or an image isn't kept: a block after the Wait that wants it says so
            message_id = getattr(value, "id", None)
            channel_id = getattr(getattr(value, "channel", None), "id", None)
            if message_id is not None:
                saved.append({"node": node_id, "port": port, "message": str(message_id), "channel": str(channel_id or "")})
        return saved[:20]

    async def _wait(self, step: dict[str, Any], nxt: str | None, stack: list[str | None]) -> None:
        from utils.automations import engine as engine_module, store
        from utils.automations.variables import ago

        seconds = int(step["options"]["seconds"])
        if self.dry:
            self.results.append({"type": "wait", "label": "Wait", "ok": True, "result": f"Would wait {ago(seconds)}, then go on"})
            return
        if nxt is None and not any(stack):
            self.results.append({"type": "wait", "label": "Wait", "ok": True, "result": "Nothing comes after this wait"})
            return
        resume = {"v": graph.VERSION, "at": nxt, "stack": list(stack), "outputs": self._saved_outputs()}
        run_at = self.engine.now() + engine_module.timedelta(seconds=seconds)
        try:
            store.add_pending(self.engine.storage_path, self.automation, run_at, resume, engine_module.snapshot(self.event))
        except store.AutomationError as exc:
            self.results.append({"type": "wait", "label": "Wait", "ok": False, "result": str(exc)})
            raise engine_module.StepError(str(exc)) from exc
        if self.engine.on_wait is not None:
            self.engine.on_wait(run_at)  # a short wait gets its own wake-up (the cog's loop only looks every 30 s)
        self.results.append({"type": "wait", "label": "Wait", "ok": True, "result": f"Waiting {ago(seconds)}; the rest runs then"})
        raise engine_module.Waiting


def _numeric(text: Any) -> float | None:
    if isinstance(text, bool):
        return None
    if isinstance(text, (int, float)):
        return float(text)
    try:
        return float(str(text).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _compare(a: Any, op: str, b: Any) -> bool:
    left, right = _numeric(a), _numeric(b)
    if left is None or right is None:
        left, right = as_text(a).strip().casefold(), as_text(b).strip().casefold()
    return {"eq": left == right, "ne": left != right, "lt": left < right, "le": left <= right, "gt": left > right, "ge": left >= right}[op]


def _math(op: str, a: float, b: float, rng: Any) -> float:
    if op == "add":
        return a + b
    if op == "subtract":
        return a - b
    if op == "multiply":
        return a * b
    if op == "divide":
        return a / b if b else 0.0
    if op == "modulo":
        return a % b if b else 0.0
    if op == "power":
        try:
            result = a ** b
        except (OverflowError, ZeroDivisionError):
            return 0.0
        return result if isinstance(result, float | int) and abs(result) <= 1e12 else 0.0
    if op == "min":
        return min(a, b)
    if op == "max":
        return max(a, b)
    if op == "round":
        return float(round(a))
    if op == "floor":
        return float(math.floor(a))
    if op == "ceil":
        return float(math.ceil(a))
    if op == "abs":
        return abs(a)
    if op == "sqrt":
        return math.sqrt(a) if a >= 0 else 0.0
    if op == "percent":
        return a * b / 100
    if op == "random":
        low, high = sorted((int(math.ceil(a)), int(math.floor(b))))
        return float(rng.randint(low, high)) if low <= high else float(low)
    raise ValueError(op)


def _when(seconds: Any, timezone_name: str | None = None) -> datetime:
    from zoneinfo import ZoneInfo

    stamp = max(-62135596800.0, min(253402300799.0, as_number(seconds)))
    moment = datetime.fromtimestamp(stamp, tz=timezone.utc)
    try:
        return moment.astimezone(ZoneInfo(timezone_name or "UTC"))
    except Exception:  # noqa: BLE001 - an unknown zone was refused when saving; wired ones fall back
        return moment


def _operate(node_type: str, options: dict[str, Any], run: "Run", node_id: str = "") -> Any:
    """Work out a built-in reporter (graph.OPERATORS) from its inputs."""
    if node_type == "not":
        return not as_bool(options.get("in1"))
    if node_type in ("and", "or", "xor", "nand", "nor", "xnor"):
        values = [as_bool(options.get(f"in{n}")) for n in range(1, graph.shown_inputs(options) + 1)]
        return {"and": all(values), "or": any(values), "nand": not all(values), "nor": not any(values),
                "xor": sum(values) % 2 == 1, "xnor": sum(values) % 2 == 0}[node_type]
    if node_type == "number":
        return float(as_number(options.get("value")))
    if node_type == "compare":
        return _compare(options.get("a"), options.get("op", "eq"), options.get("b"))
    if node_type == "math":
        result = _math(options.get("op", "add"), as_number(options.get("a")), as_number(options.get("b")), run.engine.rng)
        return result if result == result and abs(result) != float("inf") else 0.0
    text = as_text(options.get("text"))
    if node_type == "join":
        return (as_text(options.get("a")) + (options.get("separator") or "") + as_text(options.get("b")))[:model.LIMITS["text_length"]]
    if node_type == "text_length":
        return float(len(text))
    if node_type == "text_test":
        pattern, op = as_text(options.get("pattern")), options.get("op", "contains")
        if op == "regex":
            # a typed pattern was checked when saving; a wired one is matched as plain text (no slow patterns from members)
            regex = pattern if not run.wired(node_id, "pattern") else re.escape(pattern)
            return patterns.search(regex, text)
        folded, wanted = text.casefold(), pattern.casefold()
        return {"contains": wanted in folded, "starts": folded.startswith(wanted), "ends": folded.endswith(wanted)}[op]
    if node_type == "text_replace":
        find = as_text(options.get("find"))
        if not find:
            return text
        return re.sub(re.escape(find), lambda _m: as_text(options.get("with")), text, flags=re.IGNORECASE)[:model.LIMITS["text_length"]]
    if node_type == "text_case":
        return {"upper": text.upper(), "lower": text.lower(), "title": text.title(), "trim": text.strip()}[options.get("op", "upper")]
    if node_type == "letter_of":
        index = int(as_number(options.get("index")) or 1)
        return text[index - 1] if 1 <= index <= len(text) else ""
    if node_type == "split_part":
        parts = text.split(options.get("separator") or " ")
        index = int(as_number(options.get("index")) or 1)
        return parts[index - 1] if 1 <= index <= len(parts) else ""
    now = run.engine.now()
    if node_type == "time_now":
        return float(int(now.timestamp()))
    if node_type == "time_part":
        moment = _when(options.get("time"), options.get("timezone"))
        part = options.get("part", "hour")
        return float(moment.isoweekday() if part == "weekday" else getattr(moment, part))
    if node_type == "time_format":
        stamp = int(as_number(options.get("time")))
        return f"<t:{stamp}:{ {'relative': 'R', 'date': 'D', 'time': 't', 'datetime': 'f', 'long': 'F'}.get(options.get('style'), 'R') }>"
    if node_type == "time_since":
        return float(int(now.timestamp() - as_number(options.get("time"))))
    if node_type == "time_add":
        return as_number(options.get("time")) + as_number(options.get("amount")) * graph.TIME_UNITS.get(options.get("unit"), 3600)
    raise ValueError(node_type)
