"""Running automations: does the trigger match, does its Only if pass, then
the blocks along the flow wires (utils/automations/flow.py), with cooldowns,
rate limits and a log of every run.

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

from utils.automations import builtins, flow, graph, hooks, model, patterns, sensing, store
from utils.automations.variables import render

LOGGER = logging.getLogger(__name__)
# Actions a minute every server keeps even at the bot-wide ceiling (audit 5, F-219).
BOT_CEILING_RESERVE = 5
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


class Budget(StepError):
    """A run went over one of its own budgets (the watchdog): the automation is paused."""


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
        return patterns.search(pattern, content)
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


def form_matches(picked: str, facts: dict[str, Any]) -> bool:
    """The "Only this form" field: a form's number, or (older automations) its title."""
    picked = picked.strip()
    if picked.isdigit():
        return picked == str(facts.get("form_id") or "")
    return picked.lower() == str(facts.get("form_title", "")).strip().lower()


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
    if options.get("form") and not form_matches(str(options["form"]), facts):
        return False
    if event.type == "form_decided" and options.get("outcome") not in (None, "", "any") and options["outcome"] != facts.get("form_outcome"):
        return False
    if event.type in ("form_ticket", "form_open_changed") and options.get("state") not in (None, "", "any") and options["state"] != facts.get("form_state"):
        return False
    if options.get("tags") and str(facts.get("tag_name", "")) not in options["tags"]:
        return False
    if event.type.startswith("voice_") and options.get("channel") and str(options["channel"]) != str(facts.get("channel_id")):
        return False
    if facts.get("startup") and not options.get("startup"):
        return False  # a member already in voice when the bot came online: only for automations that asked
    if event.type == "music_left" and options.get("reason") not in (None, "", "any") and options["reason"] != facts.get("music_reason"):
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


class _Checker:
    """Just enough of an engine for working out conditions outside a run."""

    def __init__(self, now: datetime, rng: random.Random) -> None:
        self.now, self.rng = (lambda: now), rng

    def check(self, condition_type: str, options: dict[str, Any], facts: dict[str, Any]) -> tuple[bool, str]:
        return check_condition({"type": condition_type, "options": options}, facts, self.now(), self.rng)

    def facts_for(self, kind: str, value: Any) -> dict[str, Any]:
        return {}

    def watch_busy(self, run: Any) -> None:
        pass


def conditions_pass(rule: dict[str, Any], facts: dict[str, Any], now: datetime, rng: random.Random) -> tuple[bool, list[dict[str, Any]]]:
    """Whether a rule's Only if passes for these facts, and the conditions checked
    (with their ids), as the run log shows them. Any rule version."""
    run = flow.Run(_Checker(now, rng), {}, Event(guild_id=0, type="", facts=facts), graph.ensure_v2(rule), dry=True)
    return _only_if(run)


def _only_if(run: "flow.Run") -> tuple[bool, list[dict[str, Any]]]:
    run.cache, run.checks = {}, []
    if not run.wired(graph.EVENT_ID, "only_if"):
        return True, []
    return flow.as_bool(run.input(graph.EVENT_ID, "only_if")), run.checks


def unlimited(automation: dict[str, Any], event: Event) -> bool:
    """A run the rate limits don't apply to: an automation the /autorole
    migration made, started straight from a member joining."""
    return bool(automation.get("limit_exempt")) and event.depth == 0 and event.type in model.EXEMPT_TRIGGERS


class Limits:
    """Cooldowns and rate limits, kept in memory (they reset on restart, which is fine)."""

    def __init__(self, clock=time.monotonic) -> None:
        self.clock = clock
        self.ceiling_told = -1e9  # when the owner was last told the bot-wide ceiling was hit
        self.cooldowns: dict[tuple, float] = {}
        self.runs: dict[int, deque] = {}
        self.guild_steps: dict[int, deque] = {}
        self.guild_runs: dict[int, deque] = {}
        self.member_runs: dict[tuple, deque] = {}
        self.guild_evaluations: dict[int, list[float]] = {}
        self.guild_condition_evaluations: dict[int, list[float]] = {}
        self.busy_time: dict[int, list[float]] = {}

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
            return f"{_whose(automation)} have used up their runs for this hour." if builtins.customizes(automation) else "This server has reached its automation runs for this hour."
        if runs is not None:
            runs.append(self.clock())
        hourly.append(self.clock())
        if member_id is not None:
            self._count(self.member_runs, (automation["id"], member_id), 60).append(self.clock())
            if len(self.member_runs) > 50000:
                self.member_runs = {k: v for k, v in self.member_runs.items() if v and v[-1] > self.clock() - 60}
        return None

    def action_allowed(self, guild_id: int) -> bool:
        return self.action_refusal(guild_id) is None

    def action_refusal(self, guild_id: int) -> str | None:
        """Count one action of this server's automations: None when it may go ahead, else
        "server" (this server's own limit) or "bot" (the bot-wide ceiling)."""
        actions = self._count(self.guild_steps, guild_id, 60)
        if len(actions) >= model.LIMITS["actions_per_minute_guild"]:
            return "server"
        # Bot-wide (hardening, 2026-12-08): every server's actions share Discord's limits on the
        # bot. Near the ceiling, a server already doing a large share waits first, so a few busy
        # servers can't crowd out the rest. At the ceiling every server still gets its first few
        # actions a minute, so a handful of servers can't stop everyone's (audit 5, F-219).
        everyone = self._count(self.guild_steps, "*", 60)
        ceiling = model.LIMITS["actions_per_minute_bot"]
        reserved = len(actions) < BOT_CEILING_RESERVE
        if not reserved and (len(everyone) >= ceiling or (len(everyone) >= ceiling * 3 // 4 and len(actions) >= ceiling // 20)):
            if len(everyone) >= ceiling and self.clock() - self.ceiling_told >= 600:
                self.ceiling_told = self.clock()
                LOGGER.error("Automations hit the bot-wide ceiling of %s actions a minute; servers past their first %s actions wait",
                             ceiling, BOT_CEILING_RESERVE)
            return "bot"
        actions.append(self.clock())
        everyone.append(self.clock())
        return None

    def _minute(self, table: dict, key: Any) -> list[float]:
        """[start, amount] for this key's current minute."""
        now = self.clock()
        window = table.get(key)
        if window is None or now - window[0] >= 60:
            window = table[key] = [now, 0.0]
            if len(table) > 5000:
                for old in [k for k, w in table.items() if now - w[0] >= 60]:
                    del table[old]
        return window

    def add_evaluations(self, guild_id: int, amount: int) -> bool:
        """Count a server's evaluations; False once it is over its minute's budget."""
        window = self._minute(self.guild_evaluations, guild_id)
        window[1] += amount
        return window[1] <= model.LIMITS["evaluations_per_minute_guild"]

    def conditions_allowed(self, guild_id: int) -> bool:
        """Whether this server's Only-if checks that didn't pass are within their own minute's budget."""
        return self._minute(self.guild_condition_evaluations, guild_id)[1] <= model.LIMITS["condition_evaluations_per_minute_guild"]

    def add_condition_evaluations(self, guild_id: int, amount: int) -> None:
        self._minute(self.guild_condition_evaluations, guild_id)[1] += amount

    def add_busy(self, guild_id: int, seconds: float) -> None:
        if seconds > 0:
            self._minute(self.busy_time, guild_id)[1] += seconds

    def guild_busy(self, guild_id: int) -> bool:
        """This server's automations had their share of the bot's time this minute."""
        window = self.busy_time.get(guild_id)
        return bool(window) and self.clock() - window[0] < 60 and window[1] * 1000 > model.LIMITS["guild_busy_ms_per_minute"]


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
        self.on_wait = None  # called with when a wait ends, as a run starts waiting (the cog wakes up for short ones)
        self.limits = Limits(clock or time.monotonic)
        self.rng = rng or random.Random()
        self.now = now or (lambda: datetime.now(timezone.utc))
        self._queues: dict[int, asyncio.Queue] = {}
        self._workers: dict[int, asyncio.Task] = {}
        self._active = 0  # events being worked on right now, across servers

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
            self._active += 1
            try:
                await self.process(event)
            except Exception:  # noqa: BLE001 - one bad automation must not stop the server's others
                LOGGER.exception("Automation run failed in guild %s", guild_id)
            finally:
                self._active -= 1

    def busy(self) -> int:
        """Automation events being run or waiting in a queue right now (not ones paused on a Wait block, which
        carry on after a restart)."""
        return self._active + sum(queue.qsize() for queue in self._queues.values())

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

    async def gate(self, event: Event, mode: str = "only_if") -> bool:
        """Ask a module's gate (its customization's Only if) whether the module
        may act: True to act. With "skip_when" a yes means stand down. Fails
        open: no gate, an error or a gate over its budget lets it act."""
        automations = list(store.listening(self.storage_path, event.guild_id, event.type))
        if not automations:
            return True
        try:
            return self._gate(automations[0], event, mode)  # one customization per spot
        except Budget as exc:
            LOGGER.warning("A module gate in guild %s went over its budget (%s); the module acts as usual", event.guild_id, exc)
        except Exception:  # noqa: BLE001 - failing open: a broken gate never stops a module
            LOGGER.exception("A module gate in guild %s failed; the module acts as usual", event.guild_id)
        return True

    def _gate(self, automation: dict[str, Any], event: Event, mode: str) -> bool:
        """The gate itself. It runs while the module waits, so it has a tight
        budget of its own (watch_busy) and counts in the server's budgets (audit 4 F-161).
        A saver who may not build any more, or can't see the event's channel,
        decides nothing and nothing is logged (audit 4 F-162). Only a decision
        to stand down is logged."""
        if self.executor.editor_problem(automation, event):
            return True
        if hasattr(self.executor, "event_unseen") and self.executor.event_unseen(automation, event):
            return True
        if self.limits.guild_busy(event.guild_id) or not self.limits.conditions_allowed(event.guild_id):
            return True
        self.load_values(automation, event)
        run = flow.Run(self, automation, event, graph.ensure_v2(automation["rule"]), dry=True)
        run.gate = True
        try:
            passed, checks = _only_if(run)
        finally:
            self.limits.add_busy(event.guild_id, run.busy())
            self.limits.add_condition_evaluations(event.guild_id, run.evaluated)
        acts = passed if mode == "only_if" else not passed
        if not acts:
            self._log(automation, event, "skipped", {"conditions": checks, "gate": "The module stood down."})
        return acts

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
        rule = graph.ensure_v2(automation["rule"])
        limited = not dry and not unlimited(automation, event)
        # Who caused it decides how it is limited: a member gets a throttle of
        # their own (extra events are dropped quietly), and only what the bot
        # caused can look like a loop and pause the automation. A command
        # block is never throttled away: a blocked command stays blocked.
        deciding = event.type in model.DECIDING_TRIGGERS
        loop_check = event.by_bot or event.depth > 0
        member_id = None if loop_check or deciding else event.facts.get("member_id")
        if not dry:
            problem = self.executor.editor_problem(automation, event)
            if problem:
                await self._pause(automation, problem)
                return self._log(automation, event, "paused", {"error": problem})
            unseen = self.executor.event_unseen(automation, event) if hasattr(self.executor, "event_unseen") else None
            if unseen:
                return self._log(automation, event, "skipped", {"error": unseen})
        if limited and member_id is not None and self.limits.member_throttled(automation, member_id):
            return None
        if limited and not deciding and self.limits.guild_busy(event.guild_id):
            return self._log(automation, event, "skipped", {"error": f"{_whose(automation)} used their share of the bot's time this minute."})
        if limited and not deciding and not skip_conditions and not self.limits.conditions_allowed(event.guild_id):
            return self._log(automation, event, "skipped", {"error": f"{_whose(automation)} checked their Only if too many times this minute."})
        self.load_values(automation, event)
        run = flow.Run(self, automation, event, rule, dry=dry)
        try:
            passed, checks = (True, []) if skip_conditions else _only_if(run)
        except Budget as exc:  # its Only if alone went over the watchdog (audit 3 F-128)
            if limited:
                self.limits.add_busy(event.guild_id, run.busy())
            if not dry:
                await self._pause(automation, str(exc))
                return self._log(automation, event, "paused", {"error": str(exc), "steps": run.results})
            return self._log(automation, event, "failed", {"error": str(exc), "steps": run.results}, dry=dry)
        if not passed:
            if limited:  # working out "Only if" took time too (review 2026-12-03)
                self.limits.add_busy(event.guild_id, run.busy())
                # on a count of its own, so busy chat that doesn't match can't starve the
                # server's other automations of their budget (audit 3 F-124)
                self.limits.add_condition_evaluations(event.guild_id, run.evaluated)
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
        return await self._go(run, run.flow_out.get((graph.EVENT_ID, "next")), [], {"conditions": checks})

    async def _go(self, run: "flow.Run", at: str | None, stack: list[str | None], detail: dict[str, Any]) -> dict[str, Any]:
        status = "ok"
        try:
            await run.go(at, stack)
        except Waiting:
            status = "waiting"
        except Stop:
            pass
        except Budget as exc:
            status = "failed"
            if not run.dry:
                status = "paused"
                await self._pause(run.automation, str(exc))
        except StepError:
            status = "failed"
        except Exception:  # noqa: BLE001 - a bug must still show in the run log, and never fail open silently
            LOGGER.exception("Automation %s broke while running", run.automation.get("id"))
            status = "failed"
            run.results.append({"type": "error", "label": "Error", "ok": False, "result": "Something went wrong inside the bot while running this."})
        finally:
            if not run.dry and not unlimited(run.automation, run.event):
                self.limits.add_busy(run.event.guild_id, run.busy())
        return self._log(run.automation, run.event, status, {**detail, "steps": run.results}, dry=run.dry)

    async def resume(self, automation: dict[str, Any], event: Event, saved: Any) -> dict[str, Any]:
        """Go on with what a Wait put aside: a place in the graph (version 2),
        or a list of version 1 steps saved before the graphs came."""
        problem = self.executor.editor_problem(automation, event)
        if problem:
            await self._pause(automation, problem)
            return self._log(automation, event, "paused", {"error": problem})
        # the "publisher can see the channel" check of a fresh run, again after the wait (audit 5, F-220)
        unseen = self.executor.event_unseen(automation, event) if hasattr(self.executor, "event_unseen") else None
        if unseen:
            return self._log(automation, event, "skipped", {"error": f"The blocks after the wait weren't run: {unseen}"})
        if isinstance(saved, dict) and saved.get("v") == graph.VERSION:
            rule = graph.ensure_v2(automation["rule"])
            at, stack = saved.get("at"), [s for s in saved.get("stack") or [] if isinstance(s, str) or s is None]
            known = {n["id"] for n in rule.get("nodes", [])}
            if any(n is not None and n not in known for n in [at, *stack]):
                return self._log(automation, event, "skipped", {"error": "The blocks after the wait were changed, so the rest didn't run."})
        else:
            # The steps that waited are checked too: they may not be in the rule any more (audit F-82).
            rule = graph.to_v2({"trigger": graph.ensure_v2(automation["rule"]).get("trigger"), "steps": saved if isinstance(saved, list) else []})
            problem = self.executor.editor_problem({**automation, "rule": rule}, event)
            if problem:
                return self._log(automation, event, "skipped", {"error": f"The steps after the wait weren't run: {problem}"})
            at, stack = None, []
        self.load_values(automation, event)
        run = flow.Run(self, automation, event, rule, dry=False)
        if at is None and not stack:
            at = run.flow_out.get((graph.EVENT_ID, "next"))
        await self._restore_messages(run, event, saved.get("outputs") if isinstance(saved, dict) else None)
        return await self._go(run, at, stack, {"resumed": True})

    async def _restore_messages(self, run: "flow.Run", event: Event, outputs: Any) -> None:
        """Look up again the messages a run had before its Wait: what earlier
        blocks sent, and the event's own message (audit 3 F-125). One that was
        deleted meanwhile stays empty, and the block that wants it says so."""
        restore = getattr(self.executor, "restore_message", None)
        if restore is None:
            return

        async def fetch(channel_id: int | None, message_id: int) -> Any:
            try:
                return await restore(event, channel_id, message_id)
            except Exception:  # noqa: BLE001 - one message that can't be read must not stop the rest of the run
                LOGGER.warning("Could not fetch message %s again after a wait in guild %s", message_id, event.guild_id, exc_info=True)
                return None

        guild = event.objects.get("guild")
        for saved in outputs if isinstance(outputs, list) else []:
            if isinstance(saved, dict) and saved.get("kind") == "channel" and str(saved.get("channel", "")).isdigit():
                # a channel a block made (Create a channel): looked up again; one deleted meanwhile stays empty
                find = getattr(guild, "get_channel_or_thread", None) or getattr(guild, "get_channel", None)
                found = find(int(saved["channel"])) if find is not None else None
                if found is not None:
                    run.outputs[(str(saved.get("node")), str(saved.get("port")))] = found
                continue
            if not isinstance(saved, dict) or not str(saved.get("message", "")).isdigit():
                continue
            channel = str(saved.get("channel") or "")
            message = await fetch(int(channel) if channel.isdigit() else None, int(saved["message"]))
            if message is not None:
                run.outputs[(str(saved.get("node")), str(saved.get("port")))] = message
        if event.objects.get("message") is None and str(event.objects.get("message_id") or "").isdigit():
            message = await fetch(getattr(event.objects.get("channel"), "id", None), int(event.objects["message_id"]))
            if message is not None:
                event.objects["message"] = message

    def load_values(self, automation: dict[str, Any], event: Event) -> None:
        """Variables, for text ({var.x}, {member.var.x}, {local.x}), conditions
        and Get nodes. A declared variable that was never set has its default.
        Local ones come back from the event's values (a run that waited)."""
        local = {key[6:]: value for key, value in event.values.items() if key.startswith("local.")}
        if not store.variable_names(graph.ensure_v2(automation["rule"])):
            event.facts["vars"] = {"server": {}, "member": {}, "local": local}
            return
        member_id = event.facts.get("member_id")
        stored = store.get_values(self.storage_path, event.guild_id, member_id)
        kinds = {}
        for definition in store.variable_defs(self.storage_path, event.guild_id):
            kinds[definition["name"]] = definition["kind"]
            scope = definition["scope"]
            if scope == "member" and not member_id:
                continue
            stored[scope].setdefault(definition["name"], definition["default"])
        event.facts["vars"] = {**stored, "local": local}
        event.facts["var_kinds"] = kinds
        for name, value in stored["server"].items():
            event.values[f"var.{name}"] = value
        for name, value in stored["member"].items():
            event.values[f"member.var.{name}"] = value

    async def perform_step(self, step: dict[str, Any], automation: dict[str, Any], event: Event, results: list[dict[str, Any]],
                           dry: bool, text: Text) -> None:
        """Have the executor carry out one block that acts on Discord (or describe it in a dry run)."""
        label = model.STEPS.get(step["type"], {}).get("label", step["type"])
        if dry:
            results.append({"type": step["type"], "label": label, "ok": True, "result": self.executor.describe(step, event, automation, text)})
            return
        running = hooks.RUNNING.set(event.depth)  # what the step sets off counts as the bot's own (hooks.py)
        try:
            done = await self.executor.perform(step, event, automation, text)
        except StepError as exc:
            results.append({"type": step["type"], "label": label, "ok": False, "result": str(exc)})
            raise
        except Exception as exc:  # noqa: BLE001 - reported in the run log
            if type(exc).__name__ == "RateLimited":  # discord.py, over max_ratelimit_timeout (audit 3 F-115)
                LOGGER.warning("Automation %s step %s hit a long rate limit: %s", automation["id"], step["type"], exc)
                result = "Skipped: Discord asked the bot to wait too long before doing this again."
            elif type(exc).__module__.split(".")[0] == "discord" or isinstance(exc, asyncio.TimeoutError):
                LOGGER.warning("Automation %s step %s failed: %s", automation["id"], step["type"], exc)
                result = f"Failed: {exc}"
            else:
                # A bug in the bot: a traceback for the owner's error alerts, and no
                # Python text in the server's run log (audit 3 F-135).
                LOGGER.exception("Automation %s step %s broke", automation["id"], step["type"])
                result = "Failed: something went wrong inside the bot while doing this."
            results.append({"type": step["type"], "label": label, "ok": False, "result": result[:300]})
            raise StepError(result) from exc
        finally:
            hooks.RUNNING.reset(running)
        results.append({"type": step["type"], "label": label, "ok": True, "result": done})

    # ---------- what the graph runner asks of the engine ----------

    def check(self, condition_type: str, options: dict[str, Any], facts: dict[str, Any]) -> tuple[bool, str]:
        return check_condition({"type": condition_type, "options": options}, facts, self.now(), self.rng)

    def facts_for(self, kind: str, value: Any) -> dict[str, Any]:
        """Facts about a wired member, channel or message, for conditions about it."""
        if value is None:
            return {}
        if kind == "message":
            content = getattr(value, "content", "") or ""
            return {"content": content, "has_attachment": bool(getattr(value, "attachments", None)), **link_facts(content)}
        finder = getattr(self.executor, "facts_for", None)
        return finder(kind, value) if finder else {}

    def info(self, kind: str, value: Any, event: Event) -> dict[str, Any]:
        """An info node's outputs: what the object says, plus what the bot adds (warnings)."""
        found = sensing.info(kind, value, self.now())
        extra = getattr(self.executor, "info", None)
        if extra is not None and value is not None:
            found.update(extra(kind, value, event) or {})
        return found

    def form_info(self, kind: str, form: str, member: Any, event: Event) -> dict[str, Any]:
        reader = getattr(self.executor, "form_info", None)
        return (reader(kind, form, member, event) if reader is not None else None) or {}

    def find(self, kind: str, query: str, event: Event) -> Any:
        finder = getattr(self.executor, "find", None)
        if finder is not None:
            return finder(kind, query, event)
        return sensing.find(kind, query, event.objects.get("guild"))

    def wired_problem(self, step: dict[str, Any], event: Event, automation: dict[str, Any]) -> str | None:
        """Why a block with wired-in values may not run (a role above whoever saved
        it, a channel they can't use...). Saving checks typed-in values; wired
        ones are only known now."""
        finder = getattr(self.executor, "wired_problem", None)
        return finder(step, event, automation) if finder else None

    def call_problem(self, caller: dict[str, Any], target: dict[str, Any], event: Event) -> str | None:
        """Why a Call automation block may not run `target` for `caller`."""
        finder = getattr(self.executor, "call_problem", None)
        return finder(caller, target, event) if finder else None

    # ---------- the watchdog ----------

    @staticmethod
    def _tripped(run: "flow.Run", message: str, error: type = None) -> None:
        run.results.append({"type": "watchdog", "label": "Watchdog", "ok": False, "result": message})
        raise (error or Budget)(message)

    def watch_busy(self, run: "flow.Run") -> None:
        """Called after each value is worked out: the run's time budget, and a
        module gate's own tighter one (the module is waiting for its answer)."""
        if getattr(run, "gate", False) and (run.busy() * 1000 > model.LIMITS["gate_busy_ms"]
                                            or run.evaluated > model.LIMITS["gate_evaluations"]):
            self._tripped(run, "The gate took too long to decide, so the module went ahead.")
        seconds = model.LIMITS["run_busy_seconds"]
        if run.busy() > seconds:
            self._tripped(run, f"One run kept the bot busy for more than {seconds} seconds. {_smaller(run)}")

    def counted(self, run: "flow.Run") -> None:
        """Called before each block: the run's budgets, then the server's."""
        limit = model.LIMITS["evaluations_per_run"]
        if run.evaluated > limit:
            self._tripped(run, f"One run worked out more than {limit} blocks and values. {_smaller(run)}")
        seconds = model.LIMITS["run_busy_seconds"]
        if run.busy() > seconds:
            self._tripped(run, f"One run kept the bot busy for more than {seconds} seconds. {_smaller(run)}")
        if run.dry or unlimited(run.automation, run.event):
            return
        new, run.counted_evaluations = run.evaluated - run.counted_evaluations, run.evaluated
        if not self.limits.add_evaluations(run.event.guild_id, new):
            self._tripped(run, f"Not done: {_whose(run.automation).lower()} worked out too much this minute.", StepError)

    def acted(self, run: "flow.Run", node_type: str) -> None:
        """Called before each block that acts on Discord."""
        limit = model.LIMITS["actions_per_run"]
        if run.actions > limit:
            self._tripped(run, f"One run did more than {limit} things on Discord. " + (_smaller(run) if builtins.customizes(run.automation) else "Make the automation smaller, or split it."))
        # The /autorole exemption covers giving roles only: anything else added to such an automation
        # later (a DM, a kick) counts toward the limits like any other run (hardening, 2026-12-08).
        exempt = unlimited(run.automation, run.event) and node_type in model.GIVES_ROLE
        refusal = None if run.dry or exempt else self.limits.action_refusal(run.event.guild_id)
        if refusal == "server":
            self._tripped(run, f"Not done: {_whose(run.automation).lower()} did too much on Discord this minute.", StepError)
        if refusal == "bot":  # not this server's doing (audit 5, F-219)
            self._tripped(run, "Not done: the bot is very busy across all its servers right now. Try again in a minute.", StepError)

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


def _whose(automation: dict[str, Any]) -> str:
    """Whose shared budget ran out, as a run log says it (audit 4 UX-77)."""
    return "This server's automations and module nodes" if builtins.customizes(automation) else "This server's automations"


def _smaller(run: "flow.Run") -> str:
    """What to do about a run over its budget: a module's nodes are never an automation (audit 4 UX-77)."""
    return "Make the module's nodes smaller." if builtins.customizes(run.automation) else "Make the automation smaller."


def snapshot(event: Event) -> dict[str, Any]:
    """An event as plain data, to pick up again after a Wait."""
    objects = event.objects
    return {
        "type": event.type, "summary": event.summary, "depth": event.depth, "values": event.values,
        "facts": {k: v for k, v in event.facts.items() if k not in ("vars",) and not isinstance(v, datetime)},
        "ids": {key: getattr(objects.get(key), "id", None) for key in ("member", "channel", "role")} | {"message": objects.get("message_id")},
    }


def _child(event: Event, kind: str, extra_values: dict[str, Any] | None = None, extra_facts: dict[str, Any] | None = None, summary: str = "") -> Event:
    """The event an automation calls or broadcasts to. Local variables stay behind: they belong to one run."""
    values = {key: value for key, value in event.values.items() if not key.startswith("local.")}
    return Event(guild_id=event.guild_id, type=kind, facts={**event.facts, **(extra_facts or {})}, values={**values, **(extra_values or {})},
                 objects=dict(event.objects), by_bot=False, depth=event.depth + 1, summary=summary or event.summary)


def _automations_on(engine: Engine, automation: dict[str, Any], event: Event) -> bool:
    """Whether the Automations switch lets this run call or broadcast to automations.
    Only a module's spot can be running with it off: an automation never starts then."""
    from utils.modules import module_enabled

    return not automation.get("builtin") or module_enabled(engine.storage_path, event.guild_id, "automations")


async def _flow_run(engine: Engine, step, automation, event, results, dry, rest, text) -> None:
    label = model.STEPS["run_automation"]["label"]  # the editor's name, "Call automation" (audit 3 UX-67)
    target = store.get(engine.storage_path, event.guild_id, int(step["options"]["automation"]))
    if target is None:
        results.append({"type": "run_automation", "label": label, "ok": False, "result": "That automation doesn't exist any more."})
        raise StepError("missing")
    if target.get("builtin"):  # a module's customization runs with its module, never on a call (audit 4 F-152)
        results.append({"type": "run_automation", "label": label, "ok": False, "result": "A module's nodes can't be called."})
        raise StepError("refused")
    if dry:
        results.append({"type": "run_automation", "label": label, "ok": True, "result": f"Would run {target['name']} (its own conditions apply)"})
        return
    if not target["active"]:
        results.append({"type": "run_automation", "label": label, "ok": False, "result": f"{target['name']} is switched off or paused."})
        raise StepError("off")
    if not _automations_on(engine, automation, event):  # a spot ignores the Automations switch; what it calls doesn't (audit 4 F-153)
        results.append({"type": "run_automation", "label": label, "ok": False, "result": "Not run: the Automations module is switched off."})
        raise StepError("off")
    if event.depth + 1 >= model.LIMITS["chain_depth"]:
        results.append({"type": "run_automation", "label": label, "ok": False, "result": f"Stopped: automations started each other {model.LIMITS['chain_depth']} levels deep."})
        raise StepError("depth")
    problem = engine.call_problem(automation, target, event)
    if problem:
        results.append({"type": "run_automation", "label": label, "ok": False, "result": f"Not run: {problem}"})
        raise StepError("refused")
    child = _child(event, event.type, summary=f"Run by {automation['name']}")
    outcome = await engine.run(target, child)
    results.append({"type": "run_automation", "label": label, "ok": outcome["status"] in ("ok", "skipped", "waiting"),
                    "result": f"Ran {target['name']}: {outcome['status']}"})


async def _flow_signal(engine: Engine, step, automation, event, results, dry, rest, text) -> None:
    name, value = step["options"]["signal"], _MENTION.sub("@\u200b\\1", text(step["options"].get("value") or ""))
    label = model.STEPS["fire_signal"]["label"]
    listeners = [a for a in store.listening(engine.storage_path, event.guild_id, "signal_received") if a["rule"]["trigger"]["options"].get("signal") == name]
    if dry:
        results.append({"type": "fire_signal", "label": label, "ok": True, "result": f"Would broadcast {name}, which {len(listeners)} automation{'s' if len(listeners) != 1 else ''} listen{'s' if len(listeners) == 1 else ''} for"})
        return
    if event.depth + 1 >= model.LIMITS["chain_depth"]:
        results.append({"type": "fire_signal", "label": label, "ok": False, "result": f"Stopped: automations started each other {model.LIMITS['chain_depth']} levels deep."})
        raise StepError("depth")
    if not _automations_on(engine, automation, event):  # the listeners are automations, which the switch stops (audit 4 F-153)
        results.append({"type": "fire_signal", "label": label, "ok": False, "result": f"Not broadcast {name}: the Automations module is switched off."})
        return
    child = _child(event, "signal_received", {"signal.name": name, "signal.value": value}, {"signal": name}, summary=f"Broadcast {name} from {automation['name']}")
    outcomes = await engine.process(child)
    ran = sum(1 for o in outcomes if o["status"] in ("ok", "waiting"))
    results.append({"type": "fire_signal", "label": label, "ok": True, "result": f"Broadcast {name}: {ran} of {len(listeners)} listening automation{'s' if len(listeners) != 1 else ''} ran"})


def _typed(value: str, kind: str | None) -> str:
    """A value as a declared variable keeps it: numbers as numbers, yes/no as true/false."""
    from utils.automations.flow import as_bool, as_number

    if kind == "number":
        number = as_number(value)
        return str(int(number)) if number == int(number) else str(number)
    if kind == "boolean":
        return "true" if as_bool(value) else "false"
    return value


async def _flow_value(engine: Engine, step, automation, event, results, dry, rest, text) -> None:
    options = step["options"]
    name, scope = options["name"], options.get("scope", "server")
    member_id = event.facts.get("member_id") if scope == "member" else None
    label = model.STEPS[step["type"]]["label"]
    if scope == "member" and not member_id:
        results.append({"type": step["type"], "label": label, "ok": False, "result": "There is no member to keep this value for."})
        raise StepError("member")
    stored = event.facts.setdefault("vars", {"server": {}, "member": {}, "local": {}}).setdefault(scope, {})
    kind = None if scope == "local" else (event.facts.get("var_kinds") or {}).get(name)
    if step["type"] == "set_variable":
        value = _typed(text(options.get("value") or ""), kind)
    else:
        try:
            current = float(stored.get(name) or 0)
        except ValueError:
            current = 0
        total = current + int(options["amount"])
        value = str(int(total)) if total == int(total) else str(total)
    shown = f"{ {'member': 'per-member variable', 'local': 'local variable'}.get(scope, 'variable') } {name} = {value}"
    if scope == "local":
        results.append({"type": step["type"], "label": label, "ok": True, "result": f"{'Would set' if dry else 'Set'} {shown}"})
    elif dry:
        results.append({"type": step["type"], "label": label, "ok": True, "result": f"Would set {shown}"})
    else:
        try:
            guild = event.objects.get("guild")
            present = (lambda someone: guild.get_member(someone) is not None) if guild is not None and hasattr(guild, "get_member") else None
            store.set_value(engine.storage_path, event.guild_id, member_id, name, value, present=present)
        except store.AutomationError as exc:
            results.append({"type": step["type"], "label": label, "ok": False, "result": str(exc)})
            raise StepError(str(exc)) from exc
        results.append({"type": step["type"], "label": label, "ok": True, "result": f"Set {shown}"})
    stored[name] = value
    event.values[{"member": "member.var.", "local": "local."}.get(scope, "var.") + name] = value


async def _flow_block(engine: Engine, step, automation, event, results, dry, rest, text) -> None:
    message = text(step["options"].get("message") or "")[:500]
    shown = f" and tell them: {message}" if message else ""
    if dry:
        results.append({"type": "block_command", "label": "Block the command", "ok": True, "result": f"Would block /{event.facts.get('command_name', 'the command')}{shown}"[:300]})
    else:
        event.block = {"message": message, "automation": automation.get("name", "")}
        results.append({"type": "block_command", "label": "Block the command", "ok": True, "result": f"Blocked /{event.facts.get('command_name', 'the command')}{shown}"[:300]})
    raise Stop


async def _flow_cooldown(engine: Engine, step, automation, event, results, dry, rest, text) -> None:
    """Cooldown: Ready (and start it) unless this member, channel or server came through lately; then On cooldown."""
    from utils.automations.variables import ago

    options, label = step["options"], model.STEPS["cooldown"]["label"]
    per = options.get("per", "member")
    who = {"member": event.facts.get("member_id"), "channel": event.facts.get("channel_id"), "server": 0}.get(per)
    if who is None:
        results.append({"type": "cooldown", "label": label, "ok": False, "result": f"There is no {per} to keep a cooldown for."})
        raise StepError(per)
    now = engine.now()
    until = None if automation.get("id") is None else store.cooldown_until(engine.storage_path, automation["id"], step["id"], str(who))
    left = max(0, int((until - now).total_seconds() + 0.999)) if until else 0
    event.objects["cooldown_left"] = left
    event.values["cooldown.left"] = ago(left) if left else "0 seconds"
    whom = {"member": "this member", "channel": "this channel", "server": "the server"}[per]
    if left:
        event.objects["branch"] = "cooling"
        results.append({"type": "cooldown", "label": label, "ok": True, "result": f"On cooldown for {whom}: {ago(left)} left"})
        return
    event.objects["branch"] = "ready"
    if dry:
        results.append({"type": "cooldown", "label": label, "ok": True, "result": f"Ready; would start a {ago(options['seconds'])} cooldown for {whom}"})
        return
    store.arm_cooldown(engine.storage_path, automation["id"], step["id"], str(who), now + timedelta(seconds=int(options["seconds"])))
    results.append({"type": "cooldown", "label": label, "ok": True, "result": f"Ready; {whom} is on cooldown for {ago(options['seconds'])} now"})


# Blocks the engine carries out itself (chaining, variables, blocking): type -> coroutine function.
# If, Wait and Stop are the graph runner's own (flow.py).
FLOW_STEPS: dict[str, Any] = {
    "run_automation": _flow_run, "fire_signal": _flow_signal,
    "set_variable": _flow_value, "change_variable": _flow_value, "block_command": _flow_block,
    "cooldown": _flow_cooldown,
}
