"""Running automations: does the trigger match, do the conditions pass, then
the steps in order, with cooldowns, rate limits and a log of every run.

Nothing in here talks to Discord. An event arrives as plain facts (for
matching and conditions), variable values (for text) and the Discord objects
it came with (for the executor). The executor (cogs/automations.py) is what
carries a step out; tests pass a fake one.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from utils.automations import hooks, model, store
from utils.automations.variables import render

LOGGER = logging.getLogger(__name__)
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_LINK = re.compile(r"https?://\S+", re.IGNORECASE)
# How long "A command is about to run" automations get to decide. Discord
# gives a command 3 seconds to answer, and the command needs the rest.
BEFORE_DEADLINE = 1.5
# Mentions in a signal's value don't ping (like discord.utils.escape_mentions; audit F-73).
_MENTION = re.compile(r"@(everyone|here|[!&]?[0-9]{17,20})")
_INVITE = re.compile(r"(?:discord(?:app)?\.com/invite|discord\.gg|dsc\.gg)/[A-Za-z0-9-]+", re.IGNORECASE)


@dataclass
class Event:
    guild_id: int
    type: str
    facts: dict[str, Any] = field(default_factory=dict)
    values: dict[str, Any] = field(default_factory=dict)
    objects: dict[str, Any] = field(default_factory=dict)
    by_bot: bool = False   # caused by the bot itself
    depth: int = 0         # how many automations deep this run is
    summary: str = ""      # for the run log: what happened
    block: dict[str, Any] | None = None  # set by a Block the command step


class StepError(Exception):
    """A step that could not be done, with a reason fit for the run log."""


class Stop(Exception):
    """The rest of the run is skipped (a Stop step)."""


class Waiting(Stop):
    """The rest of the run was put aside by a Wait step."""


class Executor(Protocol):
    async def perform(self, step: dict[str, Any], event: Event, automation: dict[str, Any], text: Any) -> str: ...
    def describe(self, step: dict[str, Any], event: Event, automation: dict[str, Any], text: Any) -> str: ...
    def editor_problem(self, automation: dict[str, Any], event: Event) -> str | None: ...
    async def paused(self, automation: dict[str, Any], reason: str) -> None: ...


def link_facts(content: str) -> dict[str, bool]:
    return {"has_link": bool(_LINK.search(content or "")), "has_invite": bool(_INVITE.search(content or ""))}


def text_matches(mode: str, pattern: str, content: str) -> bool:
    if not pattern:
        return True
    content = content or ""
    if mode == "regex":
        try:
            return re.search(pattern, content[:4000], re.IGNORECASE) is not None
        except re.error:
            return False
    low, needle = content.lower(), pattern.lower()
    if mode == "exact":
        return low.strip() == needle.strip()
    if mode == "starts":
        return low.startswith(needle)
    if mode == "word":
        return re.search(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", low) is not None
    return needle in low


def _in_places(wanted: list[str], facts: dict[str, Any]) -> bool:
    places = {str(facts.get(key)) for key in ("channel_id", "category_id", "parent_id") if facts.get(key)}
    return bool(places & set(wanted))


def trigger_matches(rule: dict[str, Any], event: Event) -> bool:
    trigger = rule.get("trigger", {})
    if trigger.get("type") != event.type:
        return False
    options, facts = trigger.get("options", {}), event.facts
    if options.get("text") and not text_matches(options.get("match", "contains"), options["text"], facts.get("content", "")):
        return False
    for flag in ("has_attachment", "has_link", "has_invite"):
        if options.get(flag) and not facts.get(flag):
            return False
    if options.get("channels") and not _in_places(options["channels"], facts):
        return False
    if options.get("roles") and str(facts.get("role_id")) not in set(options["roles"]):
        return False
    if options.get("emoji") and options["emoji"] != facts.get("emoji"):
        return False
    if options.get("message_id") and str(options["message_id"]) != str(facts.get("message_id")):
        return False
    if options.get("signal") and options["signal"] != facts.get("signal"):
        return False
    if options.get("action") not in (None, "", "any") and options["action"] != facts.get("case_action"):
        return False
    if options.get("form") and options["form"].strip().lower() != str(facts.get("form_title", "")).strip().lower():
        return False
    if event.type.startswith("voice_") and options.get("channel") and str(options["channel"]) != str(facts.get("channel_id")):
        return False
    if event.type.startswith("command_"):
        if options.get("command") and not command_matches(options["command"], str(facts.get("command_name", ""))):
            return False
        wanted = options.get("result")
        if wanted == "wrong_channel" and facts.get("command_error") != "wrong_channel":
            return False
        if wanted not in (None, "", "any", "wrong_channel") and wanted != facts.get("command_result"):
            return False
    return True


def command_matches(wanted: str, name: str) -> bool:
    """The command itself, or a group it is in ("music" matches "music play")."""
    return not wanted or name == wanted or name.startswith(wanted + " ")


def check_command_option(options: dict[str, Any], facts: dict[str, Any]) -> tuple[bool, str]:
    name = options["name"].strip()
    raw = str(facts.get("command_options", {}).get(name, ""))
    shown = str(facts.get("command_option_names", {}).get(name, raw))
    wanted, compare = (options.get("value") or "").strip(), options.get("compare", "eq")
    if compare == "set":
        return bool(raw), f"{name} is {shown or 'not given'}"
    if compare == "empty":
        return not raw, f"{name} is {shown or 'not given'}"
    if compare in ("gt", "lt"):
        try:
            left, right = float(raw), float(wanted)
        except ValueError:
            return False, f"{name} is {shown or 'not given'}, not a number"
        return (left > right if compare == "gt" else left < right), f"{name} is {shown}"
    lowered = wanted.lstrip("#@").lower()
    if compare == "contains":
        return lowered in shown.lower() or lowered in raw.lower(), f"{name} is {shown or 'not given'}"
    same = lowered in (raw.lower(), shown.lower()) or (wanted.strip("<@!&#>") == raw and raw != "")
    return (same if compare == "eq" else not same), f"{name} is {shown or 'not given'}"


def _days(moment: datetime | None, now: datetime) -> float | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (now - moment).total_seconds() / 86400


def check_condition(condition: dict[str, Any], facts: dict[str, Any], now: datetime, rng: random.Random) -> tuple[bool, str]:
    """(passed, why) for the run log."""
    kind, options = condition["type"], condition.get("options", {})
    roles = {str(r) for r in facts.get("member_role_ids", ())}
    if kind == "has_role":
        hit = roles & set(options["roles"])
        return bool(hit), "has the role" if hit else "doesn't have any of the roles"
    if kind == "lacks_role":
        hit = roles & set(options["roles"])
        return not hit, "doesn't have the roles" if not hit else "has one of the roles"
    if kind in ("account_age", "member_age"):
        days = _days(facts.get("member_created_at" if kind == "account_age" else "member_joined_at"), now)
        if days is None:
            return False, "the date is unknown"
        older = days >= options["days"]
        passed = older if options.get("compare", "older") == "older" else not older
        return passed, f"{days:.1f} days"
    if kind == "is_bot":
        actual = bool(facts.get("member_bot"))
        return actual == options.get("value", True), "is a bot" if actual else "is not a bot"
    if kind == "is_boosting":
        actual = bool(facts.get("member_boosting"))
        return actual == options.get("value", True), "is boosting" if actual else "is not boosting"
    if kind == "in_channel":
        hit = _in_places(options["channels"], facts)
        return hit, "in one of the channels" if hit else "somewhere else"
    if kind == "not_in_channel":
        hit = _in_places(options["channels"], facts)
        return not hit, "in one of the channels" if hit else "not in those channels"
    if kind == "message_text":
        hit = text_matches(options.get("match", "contains"), options["text"], facts.get("content", ""))
        return hit, "the text matches" if hit else "the text doesn't match"
    if kind == "message_has":
        actual = bool(facts.get("has_" + options.get("what", "attachment")))
        return actual == options.get("value", True), f"{'has' if actual else 'has no'} {options.get('what', 'attachment')}"
    if kind == "message_length":
        length = len(facts.get("content") or "")
        passed = length > options["length"] if options.get("compare", "longer") == "longer" else length < options["length"]
        return passed, f"{length} characters"
    if kind == "time_between":
        local = now.astimezone(ZoneInfo(options.get("timezone") or "UTC"))
        start, end, hour = options["start"], options["end"], local.hour
        passed = start <= hour < end if start < end else hour >= start or hour < end
        return passed, f"it is {local:%H:%M} {options.get('timezone') or 'UTC'}"
    if kind == "weekday":
        local = now.astimezone(ZoneInfo(options.get("timezone") or "UTC"))
        day = WEEKDAYS[local.weekday()]
        return day in options["days"], f"it is {day}"
    if kind == "variable":
        stored = facts.get("vars", {}).get(options.get("scope", "server"), {})
        actual = stored.get(options["name"], "")
        wanted, compare = options.get("value") or "", options.get("compare", "eq")
        try:
            left, right = float(actual or 0), float(wanted or 0)
            numeric = True
        except ValueError:
            left, right, numeric = actual, wanted, False
        if compare in ("gt", "lt") and not numeric:
            return False, f"{options['name']} is {actual or 'not set'}, not a number"
        passed = {"eq": left == right, "ne": left != right, "gt": numeric and left > right, "lt": numeric and left < right}[compare]
        return passed, f"{options['name']} is {actual or 'not set'}"
    if kind == "command_option":
        return check_command_option(options, facts)
    if kind == "chance":
        roll = rng.randint(1, 100)
        return roll <= options["percent"], f"rolled {roll}"
    extra = CONDITION_EXTRAS.get(kind)
    if extra:
        return extra(condition, facts, now)
    return False, "unknown condition"


# Condition types checked somewhere else (stored variables): type -> function.
CONDITION_EXTRAS: dict[str, Any] = {}


def conditions_pass(rule: dict[str, Any], facts: dict[str, Any], now: datetime, rng: random.Random) -> tuple[bool, list[dict[str, Any]]]:
    conditions = rule.get("conditions", [])
    if not conditions:
        return True, []
    results = []
    for condition in conditions:
        passed, why = check_condition(condition, facts, now, rng)
        entry = {"type": condition["type"], "label": model.CONDITIONS.get(condition["type"], {}).get("label", condition["type"]),
                 "passed": passed, "why": why}
        if condition.get("id"):
            entry["id"] = condition["id"]
        results.append(entry)
    flags = [r["passed"] for r in results]
    return (any(flags) if rule.get("match") == "any" else all(flags)), results


def unlimited(automation: dict[str, Any], event: Event) -> bool:
    """A run the rate limits don't apply to: an automation the /autorole
    migration made, started straight from a member joining."""
    return bool(automation.get("limit_exempt")) and event.depth == 0 and event.type in model.EXEMPT_TRIGGERS


class Limits:
    """Cooldowns and rate limits, kept in memory (they reset on restart, which is fine)."""

    def __init__(self, clock=time.monotonic) -> None:
        self.clock = clock
        self.cooldowns: dict[tuple, float] = {}
        self.runs: dict[int, deque] = {}
        self.guild_steps: dict[int, deque] = {}
        self.guild_runs: dict[int, deque] = {}
        self.member_runs: dict[tuple, deque] = {}

    @staticmethod
    def cooldown_key(automation: dict[str, Any], facts: dict[str, Any]) -> tuple | None:
        cooldown = automation["rule"].get("cooldown", {})
        scope = cooldown.get("scope", "none")
        if scope == "none" or not cooldown.get("seconds"):
            return None
        who = {"member": facts.get("member_id"), "channel": facts.get("channel_id"), "server": 0}.get(scope)
        return (automation["id"], scope, who)

    def cooling(self, automation: dict[str, Any], facts: dict[str, Any]) -> bool:
        key = self.cooldown_key(automation, facts)
        return key is not None and self.cooldowns.get(key, 0) > self.clock()

    def arm(self, automation: dict[str, Any], facts: dict[str, Any]) -> None:
        key = self.cooldown_key(automation, facts)
        if key is not None:
            self.cooldowns[key] = self.clock() + automation["rule"]["cooldown"]["seconds"]
            if len(self.cooldowns) > 50000:
                now = self.clock()
                self.cooldowns = {k: v for k, v in self.cooldowns.items() if v > now}

    def _count(self, table: dict, key: Any, window: float) -> deque:
        bucket = table.setdefault(key, deque())
        edge = self.clock() - window
        while bucket and bucket[0] <= edge:
            bucket.popleft()
        return bucket

    def member_throttled(self, automation: dict[str, Any], member_id: Any) -> bool:
        """A member already set this automation off as often as one minute allows."""
        bucket = self._count(self.member_runs, (automation["id"], member_id), 60)
        return len(bucket) >= model.LIMITS["runs_per_member_minute"]

    def run_allowed(self, automation: dict[str, Any], member_id: Any = None, *, loop_check: bool = False) -> str | None:
        """None, or why this run is refused. Only called for runs whose
        conditions passed, so it is those that count. With `loop_check` (the
        bot caused it), too many runs of one automation pauses it."""
        runs = self._count(self.runs, automation["id"], 60) if loop_check else None
        if runs is not None and len(runs) >= model.LIMITS["runs_per_minute"]:
            return "pause"
        hourly = self._count(self.guild_runs, automation["guild_id"], 3600)
        if len(hourly) >= model.LIMITS["runs_per_hour_guild"]:
            return "This server has reached its automation runs for this hour."
        if runs is not None:
            runs.append(self.clock())
        hourly.append(self.clock())
        if member_id is not None:
            self._count(self.member_runs, (automation["id"], member_id), 60).append(self.clock())
            if len(self.member_runs) > 50000:
                self.member_runs = {k: v for k, v in self.member_runs.items() if v and v[-1] > self.clock() - 60}
        return None

    def step_allowed(self, guild_id: int) -> bool:
        steps = self._count(self.guild_steps, guild_id, 60)
        if len(steps) >= model.LIMITS["steps_per_minute_guild"]:
            return False
        steps.append(self.clock())
        return True


class Text:
    """Fills in a step's text from the event's variables (read live, so a
    value stored by an earlier step shows up in later ones)."""

    def __init__(self, event: Event, rng: random.Random) -> None:
        self.values = event.values
        self.rng = rng

    def __call__(self, template: str) -> str:
        return render(template or "", self.values, rng=self.rng)


class Engine:
    def __init__(self, storage_path, executor: Executor, *, clock=None, rng: random.Random | None = None,
                 now=None) -> None:
        self.storage_path = storage_path
        self.executor = executor
        self.limits = Limits(clock or time.monotonic)
        self.rng = rng or random.Random()
        self.now = now or (lambda: datetime.now(timezone.utc))
        self._queues: dict[int, asyncio.Queue] = {}
        self._workers: dict[int, asyncio.Task] = {}

    # ---------- entry points ----------

    def wanted(self, guild_id: int, event_type: str) -> bool:
        """The hot-path check: is any automation in this server listening? A dictionary lookup."""
        return bool(store.listening(self.storage_path, guild_id, event_type))

    def dispatch(self, event: Event) -> None:
        """Queue an event for its server. Each server has one worker, so steps
        keep their order and one busy server never holds up the others."""
        if not self.wanted(event.guild_id, event.type):
            return
        queue = self._queues.get(event.guild_id)
        if queue is None:
            queue = self._queues[event.guild_id] = asyncio.Queue(maxsize=500)
        worker = self._workers.get(event.guild_id)
        if worker is None or worker.done():
            self._workers[event.guild_id] = asyncio.get_running_loop().create_task(self._work(event.guild_id, queue))
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            LOGGER.warning("Automation queue full in guild %s; dropped a %s event", event.guild_id, event.type)

    async def _work(self, guild_id: int, queue: asyncio.Queue) -> None:
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=300)
            except asyncio.TimeoutError:
                self._workers.pop(guild_id, None)
                return
            try:
                await self.process(event)
            except Exception:  # noqa: BLE001 - one bad automation must not stop the server's others
                LOGGER.exception("Automation run failed in guild %s", guild_id)

    async def decide(self, event: Event, deadline: float | None = None) -> dict[str, Any] | None:
        """Run the server's "A command is about to run" automations right away
        (not through the queue) and say whether one blocked the command:
        {"message": ..., "automation": ...} or None. Fails open: an error, or
        no decision within the deadline, lets the command run."""
        async def every() -> dict[str, Any] | None:
            for automation in list(store.listening(self.storage_path, event.guild_id, event.type)):
                await self.consider(automation, event)
                if event.block is not None:
                    return event.block
            return None

        try:
            return await asyncio.wait_for(every(), timeout=BEFORE_DEADLINE if deadline is None else deadline)
        except asyncio.TimeoutError:
            LOGGER.warning("Automations in guild %s took too long to decide on /%s; it runs as usual", event.guild_id, event.facts.get("command_name"))
        except Exception:  # noqa: BLE001 - failing open: a broken automation never stops a command
            LOGGER.exception("Automations in guild %s failed to decide on /%s; it runs as usual", event.guild_id, event.facts.get("command_name"))
        return None

    def stop(self) -> None:
        for worker in self._workers.values():
            worker.cancel()
        self._workers.clear()
        self._queues.clear()

    async def process(self, event: Event) -> list[dict[str, Any]]:
        """Run every automation of the event's server that listens for it."""
        results = []
        for automation in list(store.listening(self.storage_path, event.guild_id, event.type)):
            try:
                result = await self.consider(automation, event)
            except Exception:  # noqa: BLE001 - one bad automation must not stop the others for this event (audit F-83)
                LOGGER.exception("Automation %s failed on a %s event in guild %s", automation.get("id"), event.type, event.guild_id)
                continue
            if result is not None:
                results.append(result)
        return results

    async def consider(self, automation: dict[str, Any], event: Event) -> dict[str, Any] | None:
        """Run one automation for an event if its trigger, cooldown and limits
        allow. None when it was not its event at all (nothing is logged)."""
        rule = automation["rule"]
        if event.by_bot and not rule.get("bot_actions"):
            return None
        if not trigger_matches(rule, event):
            return None
        if event.depth >= model.LIMITS["chain_depth"]:
            return self._log(automation, event, "stopped", {"error": f"Stopped: automations started each other {model.LIMITS['chain_depth']} levels deep."})
        if self.limits.cooling(automation, event.facts):
            return None
        return await self.run(automation, event)

    async def run(self, automation: dict[str, Any], event: Event, *, dry: bool = False, skip_conditions: bool = False) -> dict[str, Any] | None:
        """Check conditions and run the steps. With `dry`, steps are only
        described. None when a member's throttle dropped the event."""
        rule = automation["rule"]
        limited = not dry and not unlimited(automation, event)
        # Who caused it decides how it is limited: a member gets a throttle of
        # their own (extra events are dropped quietly), and only what the bot
        # caused can look like a loop and pause the automation. A command
        # block is never throttled away: a blocked command stays blocked.
        deciding = event.type == "command_before"
        loop_check = event.by_bot or event.depth > 0
        member_id = None if loop_check or deciding else event.facts.get("member_id")
        if not dry:
            problem = self.executor.editor_problem(automation, event)
            if problem:
                await self._pause(automation, problem)
                return self._log(automation, event, "paused", {"error": problem})
        if limited and member_id is not None and self.limits.member_throttled(automation, member_id):
            return None
        self.load_values(automation, event)
        passed, checks = (True, []) if skip_conditions else conditions_pass(rule, event.facts, self.now(), self.rng)
        if not passed:
            return self._log(automation, event, "skipped", {"conditions": checks}, dry=dry)
        if limited:
            refusal = self.limits.run_allowed(automation, member_id, loop_check=loop_check)
            if refusal == "pause":
                reason = f"It ran more than {model.LIMITS['runs_per_minute']} times in a minute, which looks like a loop."
                await self._pause(automation, reason)
                return self._log(automation, event, "paused", {"error": reason})
            if refusal and not deciding:
                return self._log(automation, event, "skipped", {"error": refusal})
        if not dry:
            self.limits.arm(automation, event.facts)
        return await self._steps(automation, event, rule["steps"], {"conditions": checks}, dry=dry)

    async def _steps(self, automation: dict[str, Any], event: Event, steps: list[dict[str, Any]], detail: dict[str, Any], *, dry: bool) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        status = "ok"
        try:
            await self.run_steps(steps, automation, event, results, dry=dry)
        except Waiting:
            status = "waiting"
        except Stop:
            pass
        except StepError:
            status = "failed"
        return self._log(automation, event, status, {**detail, "steps": results}, dry=dry)

    async def resume(self, automation: dict[str, Any], event: Event, steps: list[dict[str, Any]]) -> dict[str, Any]:
        """Go on with the steps a Wait put aside."""
        problem = self.executor.editor_problem(automation, event)
        if problem:
            await self._pause(automation, problem)
            return self._log(automation, event, "paused", {"error": problem})
        # The steps that waited are checked too: they may not be in the rule any more (audit F-82).
        problem = self.executor.editor_problem({**automation, "rule": {**automation["rule"], "steps": steps}}, event)
        if problem:
            return self._log(automation, event, "skipped", {"error": f"The steps after the wait weren't run: {problem}"})
        self.load_values(automation, event)
        return await self._steps(automation, event, steps, {"resumed": True}, dry=False)

    def load_values(self, automation: dict[str, Any], event: Event) -> None:
        """Stored values, for text ({var.x}, {member.var.x}) and conditions."""
        if not store.variable_names(automation["rule"]):
            return
        stored = store.get_values(self.storage_path, event.guild_id, event.facts.get("member_id"))
        event.facts["vars"] = stored
        for name, value in stored["server"].items():
            event.values[f"var.{name}"] = value
        for name, value in stored["member"].items():
            event.values[f"member.var.{name}"] = value

    async def run_steps(self, steps: list[dict[str, Any]], automation: dict[str, Any], event: Event,
                        results: list[dict[str, Any]], *, dry: bool = False, tail: list[dict[str, Any]] | None = None) -> None:
        """Run steps in order. `tail` is what comes after them (when these are
        a branch), which a Wait has to put aside too."""
        text = Text(event, self.rng)
        for index, step in enumerate(steps):
            first = len(results)
            try:
                await self._run_step(index, step, steps, automation, event, results, dry, tail, text)
            finally:
                # the step's first log line says which step it was, for the website's node view
                if step.get("id") and len(results) > first and "id" not in results[first]:
                    results[first]["id"] = step["id"]

    async def _run_step(self, index: int, step: dict[str, Any], steps: list[dict[str, Any]], automation: dict[str, Any], event: Event,
                        results: list[dict[str, Any]], dry: bool, tail: list[dict[str, Any]] | None, text: Text) -> None:
        label = model.STEPS.get(step["type"], {}).get("label", step["type"])
        if step["type"] == "stop":
            results.append({"type": "stop", "label": label, "ok": True, "result": "Stopped here"})
            raise Stop
        flow = FLOW_STEPS.get(step["type"])
        if flow is not None:
            rest = list(steps[index + 1:]) + list(tail or [])
            await flow(self, step, automation, event, results, dry, rest, text)
            return
        if dry:
            results.append({"type": step["type"], "label": label, "ok": True, "result": self.executor.describe(step, event, automation, text)})
            return
        if not unlimited(automation, event) and not self.limits.step_allowed(event.guild_id):
            results.append({"type": step["type"], "label": label, "ok": False, "result": "This server ran too many automation steps this minute."})
            raise StepError("rate")
        running = hooks.RUNNING.set(event.depth)  # what the step sets off counts as the bot's own (hooks.py)
        try:
            done = await self.executor.perform(step, event, automation, text)
        except StepError as exc:
            results.append({"type": step["type"], "label": label, "ok": False, "result": str(exc)})
            raise
        except Exception as exc:  # noqa: BLE001 - reported in the run log
            LOGGER.warning("Automation %s step %s failed: %s", automation["id"], step["type"], exc)
            results.append({"type": step["type"], "label": label, "ok": False, "result": f"Failed: {exc}"[:300]})
            raise StepError(str(exc)) from exc
        finally:
            hooks.RUNNING.reset(running)
        results.append({"type": step["type"], "label": label, "ok": True, "result": done})

    async def _pause(self, automation: dict[str, Any], reason: str) -> None:
        store.pause(self.storage_path, automation["id"], reason)
        try:
            await self.executor.paused(automation, reason)
        except Exception:  # noqa: BLE001 - telling people is a courtesy
            LOGGER.exception("Could not report the pause of automation %s", automation["id"])

    def _log(self, automation: dict[str, Any], event: Event, status: str, detail: dict[str, Any], *, dry: bool = False) -> dict[str, Any]:
        entry = {"automation_id": automation["id"], "status": status, "trigger": event.summary, "detail": detail, "dry": dry}
        if not dry and automation.get("id"):
            store.log_run(self.storage_path, automation, status, event.summary, detail, self.now())
        return entry


def snapshot(event: Event) -> dict[str, Any]:
    """An event as plain data, to pick up again after a Wait."""
    objects = event.objects
    return {
        "type": event.type, "summary": event.summary, "depth": event.depth, "values": event.values,
        "facts": {k: v for k, v in event.facts.items() if k not in ("vars",) and not isinstance(v, datetime)},
        "ids": {key: getattr(objects.get(key), "id", None) for key in ("member", "channel", "role")} | {"message": objects.get("message_id")},
    }


def _child(event: Event, kind: str, extra_values: dict[str, Any] | None = None, extra_facts: dict[str, Any] | None = None, summary: str = "") -> Event:
    return Event(guild_id=event.guild_id, type=kind, facts={**event.facts, **(extra_facts or {})}, values={**event.values, **(extra_values or {})},
                 objects=dict(event.objects), by_bot=False, depth=event.depth + 1, summary=summary or event.summary)


async def _flow_if(engine: Engine, step, automation, event, results, dry, rest, text) -> None:
    passed, checks = conditions_pass({"conditions": step.get("conditions", []), "match": step["options"].get("match", "all")},
                                     event.facts, engine.now(), engine.rng)
    why = "; ".join(f"{'yes' if c['passed'] else 'no'}: {c['label'].lower()} ({c['why']})" for c in checks)
    branch = step.get("then" if passed else "otherwise") or []
    results.append({"type": "if", "label": "If", "ok": True, "result": f"{'Yes' if passed else 'No'}, so {'the first' if passed else 'the otherwise'} branch ({why})"[:300],
                    "branch": "then" if passed else "otherwise", "checks": checks})
    await engine.run_steps(branch, automation, event, results, dry=dry, tail=rest)


async def _flow_wait(engine: Engine, step, automation, event, results, dry, rest, text) -> None:
    from utils.automations.variables import ago  # here: variables imports nothing from the engine, but keep the top light

    seconds = int(step["options"]["seconds"])
    if dry:
        results.append({"type": "wait", "label": "Wait", "ok": True, "result": f"Would wait {ago(seconds)}, then go on"})
        return
    if not rest:
        results.append({"type": "wait", "label": "Wait", "ok": True, "result": "Nothing comes after this wait"})
        return
    try:
        store.add_pending(engine.storage_path, automation, engine.now() + timedelta(seconds=seconds), rest, snapshot(event))
    except store.AutomationError as exc:
        results.append({"type": "wait", "label": "Wait", "ok": False, "result": str(exc)})
        raise StepError(str(exc)) from exc
    results.append({"type": "wait", "label": "Wait", "ok": True, "result": f"Waiting {ago(seconds)}; the {len(rest)} step{'s' if len(rest) != 1 else ''} after this run then"})
    raise Waiting


async def _flow_run(engine: Engine, step, automation, event, results, dry, rest, text) -> None:
    label = "Run another automation"
    target = store.get(engine.storage_path, event.guild_id, int(step["options"]["automation"]))
    if target is None:
        results.append({"type": "run_automation", "label": label, "ok": False, "result": "That automation doesn't exist any more."})
        raise StepError("missing")
    if dry:
        results.append({"type": "run_automation", "label": label, "ok": True, "result": f"Would run {target['name']} (its own conditions apply)"})
        return
    if not target["active"]:
        results.append({"type": "run_automation", "label": label, "ok": False, "result": f"{target['name']} is switched off or paused."})
        raise StepError("off")
    if event.depth + 1 >= model.LIMITS["chain_depth"]:
        results.append({"type": "run_automation", "label": label, "ok": False, "result": f"Stopped: automations started each other {model.LIMITS['chain_depth']} levels deep."})
        raise StepError("depth")
    child = _child(event, event.type, summary=f"Run by {automation['name']}")
    outcome = await engine.run(target, child)
    results.append({"type": "run_automation", "label": label, "ok": outcome["status"] in ("ok", "skipped", "waiting"),
                    "result": f"Ran {target['name']}: {outcome['status']}"})


async def _flow_signal(engine: Engine, step, automation, event, results, dry, rest, text) -> None:
    name, value = step["options"]["signal"], _MENTION.sub("@\u200b\\1", text(step["options"].get("value") or ""))
    label = "Fire a signal"
    listeners = [a for a in store.listening(engine.storage_path, event.guild_id, "signal_received") if a["rule"]["trigger"]["options"].get("signal") == name]
    if dry:
        results.append({"type": "fire_signal", "label": label, "ok": True, "result": f"Would fire {name}, which {len(listeners)} automation{'s' if len(listeners) != 1 else ''} listen{'s' if len(listeners) == 1 else ''} for"})
        return
    if event.depth + 1 >= model.LIMITS["chain_depth"]:
        results.append({"type": "fire_signal", "label": label, "ok": False, "result": f"Stopped: automations started each other {model.LIMITS['chain_depth']} levels deep."})
        raise StepError("depth")
    child = _child(event, "signal_received", {"signal.name": name, "signal.value": value}, {"signal": name}, summary=f"Signal {name} from {automation['name']}")
    outcomes = await engine.process(child)
    ran = sum(1 for o in outcomes if o["status"] in ("ok", "waiting"))
    results.append({"type": "fire_signal", "label": label, "ok": True, "result": f"Fired {name}: {ran} of {len(listeners)} listening automation{'s' if len(listeners) != 1 else ''} ran"})


async def _flow_value(engine: Engine, step, automation, event, results, dry, rest, text) -> None:
    options = step["options"]
    name, scope = options["name"], options.get("scope", "server")
    member_id = event.facts.get("member_id") if scope == "member" else None
    label = model.STEPS[step["type"]]["label"]
    if scope == "member" and not member_id:
        results.append({"type": step["type"], "label": label, "ok": False, "result": "There is no member to keep this value for."})
        raise StepError("member")
    stored = event.facts.setdefault("vars", {"server": {}, "member": {}}).setdefault(scope, {})
    if step["type"] == "set_variable":
        value = text(options.get("value") or "")
    else:
        try:
            current = float(stored.get(name) or 0)
        except ValueError:
            current = 0
        total = current + int(options["amount"])
        value = str(int(total)) if total == int(total) else str(total)
    shown = f"{'member ' if scope == 'member' else ''}value {name} = {value}"
    if dry:
        results.append({"type": step["type"], "label": label, "ok": True, "result": f"Would set {shown}"})
    else:
        try:
            store.set_value(engine.storage_path, event.guild_id, member_id, name, value)
        except store.AutomationError as exc:
            results.append({"type": step["type"], "label": label, "ok": False, "result": str(exc)})
            raise StepError(str(exc)) from exc
        results.append({"type": step["type"], "label": label, "ok": True, "result": f"Set {shown}"})
    stored[name] = value
    event.values[("member.var." if scope == "member" else "var.") + name] = value


async def _flow_block(engine: Engine, step, automation, event, results, dry, rest, text) -> None:
    message = text(step["options"].get("message") or "")[:500]
    shown = f" and tell them: {message}" if message else ""
    if dry:
        results.append({"type": "block_command", "label": "Block the command", "ok": True, "result": f"Would block /{event.facts.get('command_name', 'the command')}{shown}"[:300]})
    else:
        event.block = {"message": message, "automation": automation.get("name", "")}
        results.append({"type": "block_command", "label": "Block the command", "ok": True, "result": f"Blocked /{event.facts.get('command_name', 'the command')}{shown}"[:300]})
    raise Stop


# Steps the engine carries out itself (branches, waits, chaining): type -> coroutine function.
FLOW_STEPS: dict[str, Any] = {
    "if": _flow_if, "wait": _flow_wait, "run_automation": _flow_run, "fire_signal": _flow_signal,
    "set_variable": _flow_value, "change_variable": _flow_value, "block_command": _flow_block,
}
