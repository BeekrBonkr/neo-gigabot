"""Who may build an automation, and whether the person who last saved one may
still have it do what it does.

Every automation runs with the permissions of the person who last saved it,
as well as the bot's: nobody can have the bot do what they couldn't do
themselves, and no step touches a role at or above their top role or the
bot's.
"""

from __future__ import annotations

from typing import Any

from utils import site_access
from utils.automations import model
from utils.settings import get_guild_settings

PERMISSION_LABELS = {
    "manage_guild": "Manage Server", "manage_roles": "Manage Roles", "manage_channels": "Manage Channels",
    "manage_messages": "Manage Messages", "manage_nicknames": "Manage Nicknames", "send_messages": "Send Messages",
    "add_reactions": "Add Reactions", "read_message_history": "Read Message History", "moderate_members": "Timeout Members",
    "kick_members": "Kick Members", "ban_members": "Ban Members", "mention_everyone": "Mention @everyone",
}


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


def editor_problems(guild: Any, member: Any, rule: dict[str, Any]) -> list[str]:
    """What this person may not have the rule do, as sentences."""
    problems = []
    is_owner = guild.owner_id == member.id
    permissions = member.guild_permissions
    _, editor_needs = model.permissions_needed(rule)
    if not (is_owner or permissions.administrator):
        missing = sorted(p for p in editor_needs if not getattr(permissions, p, False))
        if missing:
            problems.append("You need " + ", ".join(label(p) for p in missing) + " for the steps of this automation.")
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
    return problems


def bot_warnings(guild: Any, rule: dict[str, Any]) -> list[str]:
    """Server-wide permissions the bot lacks for the rule's steps (channel overrides may differ)."""
    me = guild.me
    if me is None:
        return []
    bot_needs, _ = model.permissions_needed(rule)
    permissions = me.guild_permissions
    if permissions.administrator:
        return []
    missing = sorted(p for p in bot_needs if not getattr(permissions, p, False))
    return ["The bot is missing " + ", ".join(label(p) for p in missing) + ", so some steps will fail until it has them."] if missing else []


def runtime_problem(storage_path, guild: Any, automation: dict[str, Any]) -> str | None:
    """Why the automation must pause now, or None. Checked before each run."""
    editor = guild.get_member(int(automation["updated_by"]))
    if editor is None:
        return "The person who last saved it is no longer in the server. Someone who can build automations has to save it again."
    if not may_build(storage_path, guild, editor):
        return f"{editor.display_name}, who last saved it, can no longer build automations. Save it again to take it over."
    problems = editor_problems(guild, editor, automation["rule"])
    if problems:
        return f"{editor.display_name}, who last saved it, can't do this any more: {problems[0]}"
    return None
