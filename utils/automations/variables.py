"""{placeholders} in an automation's text, and filling them in.

Values are put in as plain text in a single pass: a value that itself looks
like a {placeholder} stays as it is, so someone's message can't smuggle one
in. Mentions in values are not trusted either: the step runner sends with
mentions limited to the triggering member (utils/automations/runner.py).

Helpers, the only "logic" in text: {random:a|b|c} picks one, {upper:x} and
{lower:x} change case (x is a variable name or plain text), {number:x} adds
thousands separators, and {math:server.members - 10} works out a sum (see
calculate: numbers, variable names, + - * / % ^, brackets and a few
functions; never Python's eval).
"""

from __future__ import annotations

import random
import re
from typing import Any

# group -> [(name, what it is, sample value)]
CATALOG: dict[str, list[tuple[str, str, str]]] = {
    "server": [
        ("server", "The server's name", "Giga Server"),
        ("server.name", "The server's name", "Giga Server"),
        ("server.id", "The server's ID", "928933760597123072"),
        ("count", "How many members the server has", "1,204"),
        ("server.members", "How many members the server has", "1,204"),
    ],
    "member": [
        ("mention", "Pings the member", "@Sam"),
        ("member", "Pings the member", "@Sam"),
        ("member.mention", "Pings the member", "@Sam"),
        ("member.name", "The member's display name", "Sam"),
        ("member.username", "The member's username", "sam_123"),
        ("member.id", "The member's ID", "123456789012345678"),
        ("member.avatar", "Link to the member's avatar", "https://cdn.discordapp.com/embed/avatars/0.png"),
        ("member.created_ago", "How old the account is", "2 years"),
        ("member.joined_ago", "How long they have been in the server", "3 days"),
        ("user", "The member's username", "sam_123"),
        ("name", "The member's display name", "Sam"),
    ],
    "channel": [
        ("channel", "Links the channel", "#general"),
        ("channel.name", "The channel's name", "general"),
        ("channel.id", "The channel's ID", "928933760794247170"),
    ],
    "message": [
        ("message.content", "What the message says", "hello there"),
        ("message.link", "Link to the message", "https://discord.com/channels/1/2/3"),
        ("message.id", "The message's ID", "1300000000000000000"),
        ("message.attachments", "How many files are attached", "0"),
    ],
    "emoji": [("emoji", "The emoji of the reaction", "⭐")],
    "role": [
        ("role", "The role's name", "Member"),
        ("role.name", "The role's name", "Member"),
        ("role.id", "The role's ID", "928933760597123999"),
    ],
    "nickname": [
        ("nickname.before", "The old nickname", "Sammy"),
        ("nickname.after", "The new nickname", "Sam"),
    ],
    "case": [
        ("case.action", "What was done: warn, mute, kick, ban or unban", "warn"),
        ("case.reason", "The reason given", "Spamming"),
        ("case.moderator", "Who did it", "Alex"),
        ("case.count", "How many cases the member has now", "3"),
    ],
    "form": [("form.title", "The form's title", "Staff application"), ("form.id", "The form's number", "4"),
             ("answer.NAME", "One answer, by its question's ID in place of NAME (q1, q2...; the editor lists the questions once a form is picked)", "Sam"),
             ("answer.NAME.id", "The ID of a member, role or channel answer", "123456789012345678"),
             ("answer.NAME.name", "The name of a member, role or channel answer", "Sam")],
    "response": [("response.number", "The response's number on the form", "12"), ("response.status", "submitted, pending, approved or denied", "pending"),
                 ("response.outcome", "approved or denied (when one is decided)", "approved"), ("response.note", "The note given with the decision", "Welcome!"),
                 ("response.decided_by", "Who decided it", "@Alex"), ("response.from", "Who sent it (Someone on anonymous forms)", "Sam")],
    "ticket": [("ticket.state", "A ticket's new status: solved, closed, waiting staff or waiting member", "solved"),
                 ("ticket.by", "Who changed the ticket", "Alex"), ("ticket.reason", "Why it was closed", "Fixed"), ("ticket.number", "The ticket's number", "12")],
    "formstate": [("form.state", "opened or closed", "opened"), ("form.why", "Why it opened or closed", "on its schedule")],
    "suggestion": [
        ("suggestion.text", "What was suggested", "Add a music channel"),
        ("suggestion.number", "The suggestion's number", "12"),
        ("suggestion.link", "Link to the posted suggestion", "https://discord.com/channels/1/2/3"),
    ],
    "tag": [("tag.name", "The tag's name", "rules"), ("tag.text", "What the tag posts", "Read the rules in #rules first."),
            ("tag.uses", "How many times the tag was used", "12"),
            ("option.NAME", "One of the tag's options as the person filled it in (its name in place of NAME); members and channels link", "hello"),
            ("option.NAME.id", "The ID of a member, role or channel option", "123456789012345678"),
            ("option.NAME.name", "The name of a member, role or channel option", "Sam")],
    "voice": [("voice.before", "The voice channel they left", "Lounge")],
    "track": [
        ("track.title", "The song's title", "lofi hip hop radio"),
        ("track.link", "Link to the song", "https://www.youtube.com/watch?v=jfKfPfyJRdk"),
        ("track.requester", "Who asked for it (a member's name, an automation or Autoplay)", "Sam"),
        ("track.live", "yes for a livestream, no otherwise", "no"),
    ],
    "music": [("music.reason", "Why the bot left: disconnected, empty, idle or told", "disconnected")],
    "signal": [
        ("signal.name", "The signal's name", "raid-suspected"),
        ("signal.value", "The value sent with the signal", "3"),
    ],
    "command": [
        ("command.name", "The command's full name, groups included", "music play"),
        ("command.kind", "slash, or menu for a right-click menu", "slash"),
        ("command.options", "Every option the person typed, with its value", "query: lofi beats"),
        ("option.NAME", "One option the person typed (its name in place of NAME); members and channels link, roles show their name", "lofi beats"),
        ("option.NAME.id", "The ID of a member, role or channel option", "123456789012345678"),
        ("option.NAME.name", "The name of a member, role or channel option", "Sam"),
        ("command.result", "worked, refused, failed or blocked (after it ran)", "worked"),
        ("command.error", "Why it didn't work, when it didn't", "used outside the bot channels"),
        ("command.where", "The server's bot channels, if it has some", "#bot-commands"),
    ],
    "values": [
        ("var.NAME", "A value stored for the server (put its name in place of NAME)", "12"),
        ("member.var.NAME", "A value stored for the member (put its name in place of NAME)", "3"),
        ("local.NAME", "A local variable set earlier in this run (put its name in place of NAME)", "5"),
        ("created.channel", "The channel Create a channel made, as a mention (after it ran)", "#sam-room"),
        ("deleted.name", "The name of the channel Delete a channel deleted (after it ran)", "old-room"),
        ("role.until", "When a role given for a while comes off (after Add role for ran)", "<t:1767272400:R>"),
        ("cooldown.left", "How long until a Cooldown block is ready again (after one ran)", "4 minutes"),
    ],
    "time": [
        ("time", "The time now (UTC), shown in each reader's own time zone", "<t:1767268800:t>"),
        ("date", "Today's date (UTC)", "2026-12-01"),
    ],
}
from utils.automations.builtins import VARIABLES as _MODULE_VARIABLES  # noqa: E402 - plain data, no cycle

CATALOG.update(_MODULE_VARIABLES)
ALWAYS = ("server", "time", "values")
HELPERS = ("random", "upper", "lower", "number", "math")
MAX_OUTPUT = 4000

_PLACEHOLDER = re.compile(r"\{([a-z_]+(?:\.[a-z0-9_]+)*)(?::([^{}]{0,500}))?\}")


def available(provides: list[str] | set[str]) -> list[tuple[str, str, str]]:
    """The variables a trigger fills in, for the builder's picker."""
    groups = [*ALWAYS, *[g for g in CATALOG if g in set(provides) and g not in ALWAYS]]
    return [item for group in groups for item in CATALOG.get(group, [])]


def samples(provides: list[str] | set[str]) -> dict[str, str]:
    return {name: sample for name, _, sample in available(provides)}


def render(template: str, values: dict[str, Any], *, rng: random.Random | None = None) -> str:
    """Fill in a template. Unknown placeholders are left as they are."""
    if not template or "{" not in template:
        return template or ""
    rng = rng or random

    def lookup(key: str) -> str | None:
        value = values.get(key)
        return None if value is None else str(value)

    def replace(match: re.Match) -> str:
        name, argument = match.group(1), match.group(2)
        if argument is not None and name in HELPERS:
            if name == "math":
                try:
                    return format_number(calculate(argument, values))
                except MathError:
                    return match.group(0)  # a broken sum stays as written, like an unknown placeholder
            if name == "random":
                choices = [c for c in argument.split("|")]
                return rng.choice(choices) if choices else ""
            inner = lookup(argument.strip())
            inner = argument if inner is None else inner
            if name == "upper":
                return inner.upper()
            if name == "lower":
                return inner.lower()
            try:
                return f"{float(inner.replace(',', '')):,.0f}" if "." not in inner else f"{float(inner):,.2f}"
            except ValueError:
                return inner
        if argument is not None:
            return match.group(0)
        value = lookup(name)
        return match.group(0) if value is None else value

    return _PLACEHOLDER.sub(replace, template)[:MAX_OUTPUT]


# ---------- {math:...} ----------

class MathError(ValueError):
    """A sum that can't be worked out; the message says why, for the editor."""


MATH_FUNCTIONS = {"round": (1, 2), "floor": (1, 1), "ceil": (1, 1), "abs": (1, 1), "sqrt": (1, 1), "min": (2, 10), "max": (2, 10)}
_MATH_TOKEN = re.compile(r"\s*(?:(\d+(?:\.\d+)?|\.\d+)|([a-z_][a-z0-9_]*(?:\.[a-z0-9_]+)*)|(.))", re.IGNORECASE)
_STORED = ("var.", "member.var.", "local.")  # a stored value not set yet counts as 0
MATH_MAX_TOKENS = 200
MATH_MAX_DEPTH = 20


def _number_of(text: Any) -> float | None:
    try:
        value = float(str(text).replace(",", "").strip())
    except ValueError:
        return None
    return value if value == value and abs(value) != float("inf") else None


def calculate(expression: str, values: dict[str, Any] | None = None) -> float:
    """Work out a {math:...} sum. Numbers, variable names (their values must be
    numbers), + - * / % ^ (power), brackets, and round(x[, places]), floor,
    ceil, abs, sqrt, min and max. Dividing by zero gives 0, as the math block
    does. Raises MathError for anything else."""
    import math

    values = {} if values is None else values  # not "or": the save check passes an empty-looking mapping
    tokens: list[tuple[str, Any]] = []
    for match in _MATH_TOKEN.finditer(str(expression or "")):
        number, name, symbol = match.groups()
        if number is not None:
            if _number_of(number) is None:  # hundreds of digits read as infinity
                raise MathError("A number in the sum has too many digits.")
            tokens.append(("num", float(number)))
        elif name is not None:
            tokens.append(("name", name.lower()))
        elif symbol is not None:
            if symbol not in "+-*/%^(),":
                raise MathError(f"\"{symbol}\" can't be used in a sum.")
            tokens.append(("op", symbol))
        if len(tokens) > MATH_MAX_TOKENS:
            raise MathError("That sum is too long.")
    if not tokens:
        raise MathError("Write a sum, like server.members - 10.")
    at = 0

    def peek() -> tuple[str, Any] | None:
        return tokens[at] if at < len(tokens) else None

    def take(symbol: str) -> bool:
        nonlocal at
        if peek() == ("op", symbol):
            at += 1
            return True
        return False

    def finite(value: float) -> float:
        if value != value or abs(value) > 1e15:
            raise MathError("The answer is too big.")
        return value

    def expr(depth: int) -> float:
        if depth > MATH_MAX_DEPTH:
            raise MathError("Too many brackets inside each other.")
        value = term(depth)
        while True:
            if take("+"):
                value = finite(value + term(depth))
            elif take("-"):
                value = finite(value - term(depth))
            else:
                return value

    def term(depth: int) -> float:
        value = unary(depth)
        while True:
            if take("*"):
                value = finite(value * unary(depth))
            elif take("/"):
                divisor = unary(depth)
                value = finite(value / divisor) if divisor else 0.0
            elif take("%"):
                divisor = unary(depth)
                value = finite(math.fmod(value, divisor)) if divisor else 0.0
            else:
                return value

    def power(depth: int) -> float:
        base = primary(depth)
        if take("^"):  # binds tighter than a minus in front (-2^2 is -4) and goes right to left
            exponent = unary(depth + 1)
            if abs(exponent) > 100:
                raise MathError("A power can be at most 100.")
            try:
                result = base ** exponent
            except (OverflowError, ZeroDivisionError):
                raise MathError("The answer is too big.") from None
            if isinstance(result, complex):
                raise MathError("That power has no real answer.")
            return finite(result)
        return base

    def unary(depth: int) -> float:
        if depth > MATH_MAX_DEPTH:
            raise MathError("Too many signs or brackets inside each other.")
        if take("-"):
            return -unary(depth + 1)
        if take("+"):
            return unary(depth + 1)
        return power(depth)

    def primary(depth: int) -> float:
        nonlocal at
        token = peek()
        if token is None:
            raise MathError("The sum stops too early.")
        if token[0] == "num":
            at += 1
            return token[1]
        if token == ("op", "("):
            at += 1
            value = expr(depth + 1)
            if not take(")"):
                raise MathError("A bracket isn't closed.")
            return value
        if token[0] == "name":
            at += 1
            name = token[1]
            if peek() == ("op", "("):
                if name not in MATH_FUNCTIONS:
                    raise MathError(f"There is no {name}(). Use round, floor, ceil, abs, sqrt, min or max.")
                at += 1
                args = [expr(depth + 1)]
                while take(","):
                    args.append(expr(depth + 1))
                if not take(")"):
                    raise MathError(f"{name}( isn't closed.")
                low, high = MATH_FUNCTIONS[name]
                if not low <= len(args) <= high:
                    raise MathError(f"{name}() takes {low}{'' if low == high else f' to {high}'} number{'s' if high > 1 else ''}.")
                if name == "round":
                    places = int(args[1]) if len(args) > 1 else 0
                    return round(args[0], max(0, min(10, places)))
                if name == "sqrt":
                    if args[0] < 0:
                        raise MathError("sqrt() of a number below 0 has no answer.")
                    return math.sqrt(args[0])
                return {"floor": math.floor, "ceil": math.ceil, "abs": abs, "min": min, "max": max}[name](*args) if name in ("min", "max") \
                    else float({"floor": math.floor, "ceil": math.ceil, "abs": abs}[name](args[0]))
            if name in MATH_FUNCTIONS:
                raise MathError(f"{name} needs brackets: {name}(...).")
            if name in values and values[name] is not None:
                number = _number_of(values[name])
                if number is None:
                    raise MathError(f"{name} isn't a number.")
                return number
            if name.startswith(_STORED):
                return 0.0
            raise MathError(f"{name} isn't a variable this automation has.")
        raise MathError(f"\"{token[1]}\" is in the wrong place.")

    try:
        result = expr(0)
    except MathError:
        raise
    except (OverflowError, ValueError):  # e.g. floor() of a number past what a float holds
        raise MathError("The answer is too big.") from None
    if at != len(tokens):
        raise MathError(f"\"{tokens[at][1]}\" is in the wrong place.")
    return finite(float(result))


class _AnyName(dict):
    """For checking a sum when saving: every name is there and is 1."""

    def __contains__(self, key: object) -> bool:
        return True

    def __getitem__(self, key: Any) -> str:
        return "1"


_MATH_PART = re.compile(r"\{math:([^{}]{0,500})\}")


def math_problems(template: Any) -> list[str]:
    """Why each {math:...} in a text can't be worked out (its wording only:
    which variables exist depends on the run)."""
    found = []
    for match in _MATH_PART.finditer(str(template or "")):
        try:
            calculate(match.group(1), _AnyName())
        except MathError as exc:
            if "too big" not in str(exc):  # with every name as 1 an answer can't really overflow; leave it to the run
                found.append(f"{{math:{match.group(1)}}}: {exc}")
    return found


def format_number(value: float) -> str:
    """A sum's answer as text: whole numbers without .0, others to at most 6 places."""
    if value == int(value):
        return str(int(value))
    return f"{value:.6f}".rstrip("0").rstrip(".")


def ago(seconds: float) -> str:
    """A rough length of time: "5 minutes", "3 days", "2 years"."""
    seconds = max(0, int(seconds))
    for size, unit in ((365 * 86400, "year"), (30 * 86400, "month"), (86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            count = seconds // size
            return f"{count} {unit}{'s' if count != 1 else ''}"
    return f"{seconds} second{'s' if seconds != 1 else ''}"
