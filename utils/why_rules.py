"""Neogigabot's own rules that act on a member in a channel, for /why: automod,
verification, the honeypot, slowmode and the bot's user ban list. Also why a
member can't use one of the bot's commands. Each reads the same settings and
helpers the module itself uses."""

from __future__ import annotations

from typing import Any

import discord

from utils import bans, why
from utils.modules import MODULES, disabled_module_for, enabled_in
from utils.numbers import is_digits
from utils.settings import blocking_entry, get_guild_settings

AUTOMOD_NAMES = {
    "scam": "scam links", "scampost": "scam posts", "invites": "invite links", "words": "banned words",
    "mentions": "mass mentions", "crosspost": "the same message in many channels", "spam": "spam",
}
ACTION_WORDS = {"delete": "deletes the message", "warn": "deletes it and warns", "mute": "deletes it and times them out"}


def _is_staff(member: Any, guild: Any) -> bool:
    return guild.owner_id == member.id or bool(getattr(member.guild_permissions, "manage_messages", False))


def rules(storage_path: Any, guild: Any, member: Any, channel: Any) -> list[str]:
    """Plain lines, one per rule that applies here."""
    from utils.automod import RULES, rule_action, staff_rules

    settings = get_guild_settings(storage_path, guild.id)
    lines: list[str] = []
    name = getattr(member, "display_name", None) or getattr(member, "name", "They")

    # automod: the same exemptions as cogs/automod.py
    if enabled_in(settings, "automod") and not getattr(member, "bot", False):
        on = {rule: rule_action(settings, rule) for rule in RULES if rule_action(settings, rule) != "off"}
        exempt_channels = {str(c) for c in settings.get("automod_exempt_channels") or []}
        exempt_roles = {str(r) for r in settings.get("automod_exempt_roles") or []}
        parent = getattr(channel, "parent_id", None) or getattr(channel, "category_id", None)
        if on:
            if str(channel.id) in exempt_channels or (parent and str(parent) in exempt_channels):
                lines.append(f"Automod skips {why_channel(channel)} (an exempt channel).")
            elif any(str(r.id) in exempt_roles for r in getattr(member, "roles", [])):
                lines.append(f"Automod skips {name}: they have an exempt role.")
            else:
                applying = on
                if _is_staff(member, guild):
                    staff = staff_rules(settings)
                    applying = {rule: action for rule, action in on.items() if rule in staff}
                    if not applying:
                        lines.append(f"{name} is staff (Manage Messages), so automod's rules don't apply to them.")
                if applying:
                    parts = [f"{AUTOMOD_NAMES.get(rule, rule)} ({ACTION_WORDS.get(action, action)})" for rule, action in applying.items()]
                    lines.append(f"Automod acts on {name}'s messages here for: " + "; ".join(parts) + ".")

    # verification
    if enabled_in(settings, "verification"):
        raw = str(settings.get("verify_role_id") or "")
        role = guild.get_role(int(raw)) if is_digits(raw) else None
        if role is not None and role not in getattr(member, "roles", []):
            gated = any(getattr(ow, "id", None) == role.id and ow.allow & discord.Permissions.view_channel.flag for ow in getattr(_place(channel), "_overwrites", []))
            if gated:
                lines.append(f"{name} hasn't verified yet, and {why_channel(channel)} is opened up for @{role.name}.")
            else:
                lines.append(f"{name} hasn't verified yet (no @{role.name}), which may hide channels opened up for verified members.")

    # honeypot
    if enabled_in(settings, "honeypot") and str(settings.get("honeypot_channel_id") or "") == str(channel.id):
        action = settings.get("honeypot_action", "ban")
        lines.append(f"{why_channel(channel)} is the honeypot: posting here gets {name} {'kicked' if action == 'kick' else 'banned'}.")

    # slowmode (Discord's own setting)
    delay = int(getattr(channel, "slowmode_delay", 0) or 0)
    if delay:
        lines.append(f"Slowmode is {_seconds(delay)} in {why_channel(channel)}. Manage Messages or Manage Channels skip it.")

    # the bot's own user bans
    try:
        if bans.user_ban(storage_path, member.id):
            lines.append(f"{name} is on neogigabot's user ban list, so its commands and buttons ignore them.")
    except Exception:  # noqa: BLE001 - a ban lookup must not break the answer
        pass
    return lines


def _place(channel: Any) -> Any:
    return getattr(channel, "parent", None) if why.is_thread(channel) else channel


def why_channel(channel: Any) -> str:
    return f"#{getattr(channel, 'name', channel.id)}"


def _seconds(delay: int) -> str:
    if delay % 3600 == 0:
        return f"{delay // 3600} hour{'s' if delay != 3600 else ''}"
    if delay % 60 == 0:
        return f"{delay // 60} minute{'s' if delay != 60 else ''}"
    return f"{delay} second{'s' if delay != 1 else ''}"


# Setup groups that run even while their module is off (tests/test_modules.py).
ALWAYS_RUN = {"honeypot", "verification", "suggestion"}


def command_steps(storage_path: Any, guild: Any, member: Any, command: Any) -> list[tuple[bool, str]]:
    """The bot's own gate for a command, in its order (main.py command_gate):
    blocked list, module switch, the command's own permission check."""
    from utils.checks import required_permissions

    settings = get_guild_settings(storage_path, guild.id)
    name = command.qualified_name
    steps: list[tuple[bool, str]] = []
    entry = blocking_entry(name, settings.get("blocked_commands"))
    steps.append((entry is None, f"Blocked in this server: {'yes, by `/' + entry + '`' if entry else 'no'}."))
    module = disabled_module_for(name, settings)
    root = name.split(" ", 1)[0]
    if module is None and root in ALWAYS_RUN:
        steps.append((True, "Module switch: setup commands like this one run even while their module is off."))
    else:
        steps.append((module is None, f"Module: {'**' + module + '** is turned off' if module else 'on (or the command has no module)'}."))
    needed = required_permissions(command)
    if needed:
        perms = member.guild_permissions
        missing = [p for p in needed if not getattr(perms, p, False)] if not perms.administrator and guild.owner_id != member.id else []
        shown = ", ".join(f"**{why.label(p)}**" for p in needed)
        steps.append((not missing, f"Needs {shown}: {'has it' if not missing else 'missing ' + ', '.join('**' + why.label(p) + '**' for p in missing)}."))
    else:
        steps.append((True, "Needs no special permission."))
    return steps


def module_names() -> dict[str, str]:
    return {module: name for module, (_, name, _) in MODULES.items()}
