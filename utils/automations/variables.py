"""{placeholders} in an automation's text, and filling them in.

Values are put in as plain text in a single pass: a value that itself looks
like a {placeholder} stays as it is, so someone's message can't smuggle one
in. Mentions in values are not trusted either: the step runner sends with
mentions limited to the triggering member (utils/automations/runner.py).

Helpers, the only "logic" in text: {random:a|b|c} picks one, {upper:x} and
{lower:x} change case (x is a variable name or plain text), {number:x} adds
thousands separators.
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
    "form": [("form.title", "The form's title", "Staff application"), ("form.id", "The form's number", "4")],
    "suggestion": [
        ("suggestion.text", "What was suggested", "Add a music channel"),
        ("suggestion.number", "The suggestion's number", "12"),
        ("suggestion.link", "Link to the posted suggestion", "https://discord.com/channels/1/2/3"),
    ],
    "voice": [("voice.before", "The voice channel they left", "Lounge")],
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
    ],
    "time": [
        ("time", "The time now (UTC), shown in each reader's own time zone", "<t:1767268800:t>"),
        ("date", "Today's date (UTC)", "2026-12-01"),
    ],
}
ALWAYS = ("server", "time", "values")
HELPERS = ("random", "upper", "lower", "number")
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


def ago(seconds: float) -> str:
    """A rough length of time: "5 minutes", "3 days", "2 years"."""
    seconds = max(0, int(seconds))
    for size, unit in ((365 * 86400, "year"), (30 * 86400, "month"), (86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            count = seconds // size
            return f"{count} {unit}{'s' if count != 1 else ''}"
    return f"{seconds} second{'s' if seconds != 1 else ''}"
