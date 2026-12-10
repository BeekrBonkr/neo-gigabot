"""Who may build an automation, and whether the person who last saved one may
still have it do what it does.

Every automation runs with the permissions of the person who last saved it,
as well as the bot's: nobody can have the bot do what they couldn't do
themselves, and no step touches a role at or above their top role or the
bot's.
"""

from __future__ import annotations

import time
from typing import Any

import discord

from utils import site_access
from utils.numbers import is_digits
from utils.automations import builtins, model
from utils.settings import get_guild_settings

PERMISSION_LABELS = {
    "manage_guild": "Manage Server", "manage_roles": "Manage Roles", "manage_channels": "Manage Channels",
    "manage_messages": "Manage Messages", "manage_nicknames": "Manage Nicknames", "send_messages": "Send Messages",
    "add_reactions": "Add Reactions", "read_message_history": "Read Message History", "moderate_members": "Timeout Members",
    "kick_members": "Kick Members", "ban_members": "Ban Members", "mention_everyone": "Mention @everyone",
    "view_channel": "View Channel", "connect": "Connect", "move_members": "Move Members", "mute_members": "Mute Members",
    "deafen_members": "Deafen Members", "create_public_threads": "Create Public Threads", "embed_links": "Embed Links",
    "speak": "Speak",
}

# What the person saving needs in a channel a step names (besides seeing it), by step and option (audit F-74).
CHANNEL_NEEDS: dict[str, dict[str, tuple[str, ...]]] = {
    "send_message": {"channel": ("send_messages",)}, "run_tag": {"channel": ("send_messages",)},
    "post_form_button": {"channel": ("send_messages",)}, "post_answers": {"channel": ("send_messages",)},
    "lock": {"channel": ("manage_channels",)}, "unlock": {"channel": ("manage_channels",)},
    "slowmode": {"channel": ("manage_channels",)}, "rename_channel": {"channel": ("manage_channels",)},
    "purge": {"channel": ("manage_messages", "read_message_history")},
    "run_command": {"channel": ("send_messages",), "reply_channel": ("send_messages",)},
    "move_voice": {"channel": ("view_channel", "connect")}, "set_topic": {"channel": ("manage_channels",)},
    "music_join": {"channel": ("connect",), "announce_channel": ("send_messages",)},
    "create_channel": {"parent": ("manage_channels",)}, "delete_channel": {"channel": ("manage_channels",)},
}


# The server's logging channel, for "Post in the log channel". Set by the
# Automations cog, which knows where the settings live; None in tools without it.
LOG_CHANNEL_OF: Any = None
LOG_NEEDS = ("send_messages",)


def _log_channel(guild: Any) -> Any:
    try:
        return LOG_CHANNEL_OF(guild) if LOG_CHANNEL_OF is not None else None
    except Exception:  # noqa: BLE001 - a settings read must not break a permission check
        return None


def label(permission: str) -> str:
    return PERMISSION_LABELS.get(permission, permission.replace("_", " ").title())


def may_build(storage_path, guild: Any, member: Any) -> bool:
    """Manage Server, or the website's Modules area (managing it) for this server."""
    if member is None:
        return False
    if guild.owner_id == member.id:
        return True
    permissions = member.guild_permissions
    if permissions.administrator or getattr(permissions, model.BUILD_PERMISSION, False):
        return True
    access = site_access.access_for(permissions, get_guild_settings(storage_path, guild.id), is_owner=False)
    return bool(access["modules"]["manage"])


def modules_access(storage_path, guild: Any, member: Any) -> dict[str, bool]:
    """The website's Modules area for this person: {"view": ..., "manage": ...}.
    A module's nodes (its spots, and its settings shown beside them) follow
    it, not the Manage Server that building automations needs (audit 4 F-150, F-151)."""
    if member is None:
        return {"view": False, "manage": False}
    access = site_access.access_for(member.guild_permissions, get_guild_settings(storage_path, guild.id), is_owner=guild.owner_id == member.id)
    return dict(access["modules"])


def _this(rule: Any) -> str:
    """How a sentence names the rule: a module's nodes are never an automation (audit 4 UX-77)."""
    return "the module's nodes" if builtins.customizes(rule) else "this automation"


# Form blocks and events follow the website's Forms area (audit 5, F-197):
# reading responses needs Forms view, changing forms or deciding needs manage.
FORMS_VIEW_TRIGGERS = ("form_submitted", "form_decided", "form_ticket", "form_before")
FORMS_VIEW_STEPS = ("post_answers",)
FORMS_MANAGE_STEPS = ("decide_response", "set_form_open", "post_form_button")


def forms_level_needed(rule: dict[str, Any]) -> str | None:
    """"manage", "view" or None: the Forms access the rule's form parts need."""
    types = {step["type"] for step in model.blocks(rule)}
    if types & set(FORMS_MANAGE_STEPS):
        return site_access.MANAGE
    if types & set(FORMS_VIEW_STEPS) or rule.get("trigger", {}).get("type") in FORMS_VIEW_TRIGGERS or "{answer." in str(rule):
        return site_access.VIEW
    return None


def forms_problems(storage_path: Any, guild: Any, member: Any, rule: dict[str, Any]) -> list[str]:
    level = forms_level_needed(rule)
    if level is None:
        return []
    try:
        settings = get_guild_settings(storage_path, guild.id) if storage_path is not None else {}
    except Exception:  # noqa: BLE001 - unreadable settings: the default (Administrator) applies
        settings = {}
    forms = site_access.access_for(member.guild_permissions, settings, is_owner=guild.owner_id == member.id)["forms"]
    if forms.get(level):
        return []
    what = "change forms or decide responses" if level == site_access.MANAGE else "read form responses"
    return [f"You need the website's Forms access ({'managing' if level == site_access.MANAGE else 'viewing'}) to have {_this(rule)} {what}."]


def editor_problems(guild: Any, member: Any, rule: dict[str, Any], storage_path: Any = None) -> list[str]:
    """What this person may not have the rule do, as sentences. `storage_path`
    finds the server's website access settings; without it the default
    (Administrator) applies."""
    problems = []
    is_owner = guild.owner_id == member.id
    permissions = member.guild_permissions
    _, editor_needs = model.permissions_needed(rule)
    if not (is_owner or permissions.administrator):
        missing = sorted(p for p in editor_needs if not getattr(permissions, p, False))
        if missing:
            problems.append("You need " + ", ".join(label(p) for p in missing) + f" for the blocks of {_this(rule)}.")
        problems += forms_problems(storage_path, guild, member, rule)
        problems += channel_problems(guild, member, rule)
    me = guild.me
    for role_id in sorted(model.role_ids(rule)):
        role = guild.get_role(role_id)
        if role is None:
            problems.append(f"The role {role_id} doesn't exist any more.")
            continue
        if role.is_default() or role.managed:
            problems.append(f"{role.name} can't be given or taken by anyone.")
        elif me is not None and role >= me.top_role:
            problems.append(f"{role.name} is at or above the bot's highest role.")
        elif not is_owner and role >= member.top_role:
            problems.append(f"{role.name} is at or above your own highest role.")
    problems += elevated_problems(guild, rule)
    problems += voice_problems(guild, rule)
    return problems


def voice_problems(guild: Any, rule: dict[str, Any]) -> list[str]:
    """A music Join block names a channel that isn't a voice channel (for anyone saving it)."""
    problems: list[str] = []
    for step in model.blocks(rule):
        if step["type"] != "music_join":
            continue
        channel = _find_channel(guild, step.get("options", {}).get("channel"))
        if channel is not None and not hasattr(channel, "bitrate"):
            problem = f"#{getattr(channel, 'name', channel.id)} isn't a voice channel: the bot can only play music in one."
            if problem not in problems:
                problems.append(problem)
    return problems


# Triggers only staff can set off. Any other trigger (a join, a message, a
# button, a signal) can be caused by anyone, so its automation may not give
# out roles with moderation permissions: /autorole refused that too (audit F-94).
# "Gets a role" and "loses a role" are not here: members cause them themselves
# through the Verify button, role menus, reaction roles and forms (audit 3 F-113).
STAFF_TRIGGERS = ("case_recorded",)


def elevated_problems(guild: Any, rule: dict[str, Any]) -> list[str]:
    if rule.get("trigger", {}).get("type") in STAFF_TRIGGERS:
        return []
    elevated = discord.Permissions.elevated().value
    problems = []
    for step in model.blocks(rule):
        role_id = step.get("options", {}).get("role")
        if step["type"] not in model.GIVES_ROLE or not role_id or not is_digits(str(role_id)):
            continue
        role = guild.get_role(int(role_id))
        if role is not None and role.permissions.value & elevated:
            problem = f"{role.name} carries moderation permissions, so it can't be given out automatically."
            if problem not in problems:
                problems.append(problem)
    return problems


def call_problems(guild: Any, caller_editor: Any, target_rule: dict[str, Any], event_type: str, storage_path: Any = None) -> list[str]:
    """Why "Call automation" may not run another automation: whoever saved the
    caller must be allowed to save what it calls, judged by the event that
    started the chain, not the called automation's own trigger (audit 3 F-113)."""
    rule = {**target_rule, "trigger": {**target_rule.get("trigger", {}), "type": event_type}}
    return editor_problems(guild, caller_editor, rule, storage_path)


def _find_channel(guild: Any, raw: Any) -> Any:
    if not raw or not is_digits(str(raw)):
        return None
    channel_id = int(raw)
    getter = getattr(guild, "get_channel", None)
    channel = getter(channel_id) if getter else None
    if channel is None and getattr(guild, "get_thread", None):
        channel = guild.get_thread(channel_id)
    return channel


def missing_in_channel(channel: Any, member: Any, needs: tuple[str, ...] | list[str]) -> list[str]:
    """Labels of what `member` lacks in `channel`: View Channel and `needs`."""
    permissions = channel.permissions_for(member)
    return [label(p) for p in ("view_channel", *needs) if not getattr(permissions, p, False)]


def channel_problems(guild: Any, member: Any, rule: dict[str, Any]) -> list[str]:
    """Fixed channels in the rule's steps the person can't see, or can't do
    there what the step has the bot do. A channel that is gone is left to the
    step itself, which reports it when it runs."""
    problems: list[str] = []
    # "Only in these channels" on the trigger: the automation reads what happens
    # there, so the person saving it must be able to see those channels (audit 3 F-114).
    for raw in rule.get("trigger", {}).get("options", {}).get("channels") or []:
        channel = _find_channel(guild, raw)
        if channel is not None and missing_in_channel(channel, member, ()):
            problem = f"You need View Channel in #{getattr(channel, 'name', channel.id)} to have {_this(rule)} listen there."
            if problem not in problems:
                problems.append(problem)
    for step in model.blocks(rule):
        options = step.get("options", {})
        if step["type"] == "send_to_log":
            # the log channel is often staff-only: posting there needs the saver's access too (audit 3 F-123)
            channel = _log_channel(guild)
            missing = missing_in_channel(channel, member, LOG_NEEDS) if channel is not None else []
            if missing:
                problem = f"You need {', '.join(dict.fromkeys(missing))} in #{getattr(channel, 'name', channel.id)}, the log channel, to post there."
                if problem not in problems:
                    problems.append(problem)
        for key, needs in CHANNEL_NEEDS.get(step["type"], {}).items():
            channel = _find_channel(guild, options.get(key))
            if channel is None:
                continue
            command = model._command(step) or {} if key == "channel" else {}
            missing = missing_in_channel(channel, member, (*needs, *command.get("permissions", [])))
            if missing:
                problem = f"You need {', '.join(dict.fromkeys(missing))} in #{getattr(channel, 'name', channel.id)} for the blocks of {_this(rule)}."
                if problem not in problems:
                    problems.append(problem)
    return problems


def bot_needs(step: dict[str, Any]) -> list[str]:
    """Permissions the bot itself needs for one block."""
    needs = list(model.STEPS.get(step["type"], {}).get("bot", []))
    options = step.get("options", {})
    if options.get("ping_roles"):
        needs.append("mention_everyone")
    if options.get("embed_title") or options.get("embed_description"):
        needs.append("embed_links")  # without it Discord drops the embed (audit 3 UX-63)
    return needs


def bot_problems(guild: Any, rule: dict[str, Any]) -> list[dict[str, Any]]:
    """What the bot lacks for each block, as editor warnings (level, message,
    node, field): its server-wide permissions, and what it needs in a channel
    a block names. A channel the event happens in is only known as it runs."""
    me = getattr(guild, "me", None)
    if me is None or me.guild_permissions.administrator:
        return []
    found: list[dict[str, Any]] = []
    for step in model.blocks(rule):
        node_id, options = step.get("id"), step.get("options", {})
        missing = [label(p) for p in dict.fromkeys(bot_needs(step)) if not getattr(me.guild_permissions, p, False)]
        if missing:
            found.append({"level": "warning", "node": node_id, "field": None,
                          "message": f"The bot is missing {', '.join(missing)}, so this block will fail until it has {'it' if len(missing) == 1 else 'them'}."})
        targets = [(key, _find_channel(guild, options.get(key)), needs) for key, needs in CHANNEL_NEEDS.get(step["type"], {}).items()]
        if step["type"] == "send_to_log":
            targets.append((None, _log_channel(guild), LOG_NEEDS))
        for key, channel, needs in targets:
            if channel is None:
                continue
            lacking = missing_in_channel(channel, me, needs)
            lacking = [p for p in lacking if p not in missing]
            if lacking:
                found.append({"level": "warning", "node": node_id, "field": key,
                              "message": f"The bot is missing {', '.join(lacking)} in #{getattr(channel, 'name', channel.id)} (a channel setting), so this block will fail there."})
    return found


def bot_warnings(guild: Any, rule: dict[str, Any]) -> list[str]:
    """bot_problems as sentences, each once."""
    return list(dict.fromkeys(p["message"] for p in bot_problems(guild, rule)))


def missing_for_step(guild: Any, step: dict[str, Any], channel: Any) -> list[str]:
    """Labels of what the bot lacks for a block that Discord just refused,
    in the channel it acted in when there is one."""
    me = getattr(guild, "me", None)
    if me is None:
        return []
    needs = [*bot_needs(step), *CHANNEL_NEEDS.get(step["type"], {}).get("channel", ())]
    permissions = channel.permissions_for(me) if channel is not None and hasattr(channel, "permissions_for") else me.guild_permissions
    if permissions.administrator:
        return []
    return [label(p) for p in dict.fromkeys(needs) if not getattr(permissions, p, False)]


def runtime_problem(storage_path, guild: Any, automation: dict[str, Any]) -> str | None:
    """Why the automation must pause now, or None. Checked before each run."""
    editor = guild.get_member(int(automation["updated_by"]))
    module = builtins.customizes(automation)
    if editor is None:
        if module:
            return "The person who last published it is no longer in the server. Someone who can change modules has to publish the module's nodes again."
        return "The person who last saved it is no longer in the server. Someone who can build automations has to save it again."
    if not may_build(storage_path, guild, editor):
        if module:
            return f"{editor.display_name}, who last published it, can no longer change modules. Publish the module's nodes again to take it over."
        return f"{editor.display_name}, who last saved it, can no longer build automations. Save it again to take it over."
    problems = editor_problems(guild, editor, automation["rule"], storage_path)
    if problems:
        return f"{editor.display_name}, who last saved it, can't do this any more: {problems[0]}"
    return None


RISKY_NOTICES_PER_WINDOW = 3
RISKY_WINDOW_SECONDS = 600
_risky_told: dict[int, list[float]] = {}  # server -> when its last notices went out
_risky_held: dict[int, int] = {}  # server -> notices held back since


async def tell_risky_publish(guild: Any, member: Any, saved: dict[str, Any], rule: dict[str, Any], before: dict[str, Any] | None) -> None:
    """Post in the log channel when an automation (or a module's spot) with risky blocks (the
    ones that ask for a confirmation tick) is published, or its risks or its saver change, so
    staff see it even if someone else built it (hardening, 2026-12-08). Every publish path
    calls it: the website, /automation new and the module node editor (audit 5, F-218)."""
    risks = model.dangers(rule)
    if not risks:
        return
    # a row that was never published (saved as a draft first, the editor's usual order) counts as new (audit 5, F-209)
    if before is not None and not before.get("published"):
        before = None
    if before is not None and model.dangers(before.get("rule") or {}) == risks and int(before.get("updated_by") or 0) == member.id:
        return
    channel = _log_channel(guild)
    if channel is None:
        return
    # At most RISKY_NOTICES_PER_WINDOW a server in 10 minutes, so flipping a risky option on
    # each publish can't flood the log channel or bury a real notice (audit 5, F-222).
    now = time.monotonic()
    told = [t for t in _risky_told.get(guild.id, []) if now - t < RISKY_WINDOW_SECONDS]
    if len(told) >= RISKY_NOTICES_PER_WINDOW:
        _risky_told[guild.id] = told
        _risky_held[guild.id] = _risky_held.get(guild.id, 0) + 1
        return
    _risky_told[guild.id] = told + [now]
    held = _risky_held.pop(guild.id, 0)
    more = (f"\n({held} more risky publish{'es' if held != 1 else ''} in this server went unannounced in the last 10 minutes: "
            "see the automations page.)") if held else ""
    embed = discord.Embed(title="Automation with risky blocks published", color=discord.Color.orange(),
                          description=f"**{discord.utils.escape_markdown(saved['name'])}**, published by {member.mention}. It runs with their permissions.\n"
                                      + "\n".join(f"• {risk}" for risk in risks) + more)
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except (discord.HTTPException, AttributeError):
        pass  # the log channel is gone or closed to the bot: the save still stands

