"""The health scan: setups that will fail before a module trips on them.

One check per module in utils/modules.py, each reading only the guild cache
and the server's settings (no Discord calls), returning findings:

    {"module", "problem", "target_id", "level", "title", "detail", "fix"}

Levels: "broken" (a setting points at something that is gone, or a module
already failed), "warning" (it will fail when it tries), "tip" (switched on
but not set up, or a risky setup). A module is only checked while it is on,
using the same reads the module itself uses, so the scan never disagrees with
what the module does.

Used by the dashboard's Server health page, /debug and the problem recorder.
"""

from __future__ import annotations

from typing import Any, Callable

import discord

from utils import why
from utils.modules import MODULES, enabled_in
from utils.numbers import is_digits
from utils.settings import get_guild_settings

Finding = dict[str, Any]

SERVER = "server"  # findings about the server as a whole, not one module
NAMES = {**{module: name for module, (_, name, _) in MODULES.items()}, SERVER: "Server setup"}


def module_name(module: str) -> str:
    return NAMES.get(module, module.replace("_", " ").title())


def _finding(module: str, problem: str, target: Any, level: str, title: str, detail: str, fix: str = "") -> Finding:
    return {"module": module, "problem": problem, "target_id": int(getattr(target, "id", target) or 0), "level": level,
            "title": title, "detail": detail, "fix": fix}


def _channel(guild: Any, raw: Any) -> Any:
    if raw in (None, "", 0) or not is_digits(str(raw)):
        return None
    channel_id = int(raw)
    channel = guild.get_channel(channel_id)
    if channel is None and getattr(guild, "get_thread", None):
        channel = guild.get_thread(channel_id)
    return channel


def _role(guild: Any, raw: Any) -> Any:
    if raw in (None, "", 0) or not is_digits(str(raw)):
        return None
    return guild.get_role(int(raw))


def _cname(channel: Any) -> str:
    return f"#{getattr(channel, 'name', channel.id)}"


def _me(guild: Any) -> Any:
    return getattr(guild, "me", None)


def _server_missing(guild: Any, needs: tuple[str, ...]) -> list[str]:
    me = _me(guild)
    if me is None:
        return []
    perms = me.guild_permissions
    if perms.administrator:
        return []
    return [p for p in needs if not getattr(perms, p, False)]


def _list(permissions: list[str]) -> str:
    shown = [f"**{why.label(p)}**" for p in permissions]
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]


def _server_finding(guild: Any, module: str, needs: tuple[str, ...], purpose: str, level: str = "warning") -> list[Finding]:
    missing = _server_missing(guild, needs)
    if not missing:
        return []
    name = module_name(module)
    return [_finding(module, f"missing_{missing[0]}", 0, level, f"{name} is missing a permission",
                     f"I don't have {_list(missing)}, which {name} needs to {purpose}.",
                     f"Server Settings > Roles > my role: turn on {_list(missing)}.")]


def root_missing(trace: Any, needs: list[str]) -> list[str]:
    """What's missing, without what only fails because of something else
    missing: no View Channel hides the rest; no Send Messages takes embeds and files."""
    missing = trace.blocked(needs)
    if "view_channel" in missing:
        return ["view_channel"]
    if "send_messages" in missing:
        return [p for p in missing if p not in why.SEND_DEPENDENT]
    return missing


def post_problem(guild: Any, module: str, channel: Any, *, embed: bool = True, files: bool = False, purpose: str = "post there",
                 level: str = "warning", problem: str = "cant_post") -> Finding | None:
    """Why the bot can't post in `channel` (View Channel, Send Messages, and
    Embed Links or Attach Files when it needs them), or None."""
    me = _me(guild)
    if me is None or channel is None:
        return None
    needs = ["view_channel", "send_messages"] + (["embed_links"] if embed else []) + (["attach_files"] if files else [])
    if why.is_thread(channel):
        needs[1] = "send_messages_in_threads"
    try:
        trace = why.explain(channel, me, me=True)
    except Exception:  # noqa: BLE001 - an uncached thread parent: say nothing rather than guess
        return None
    missing = root_missing(trace, needs)
    if not missing:
        return None
    first = missing[0]
    reason = trace.reason(first)
    fix = why.fix_for(trace, first) or ""
    name = module_name(module)
    title = f"{name} can't {purpose.split(' ', 1)[0]} in {_cname(channel)}" if purpose.startswith("post") else f"{name} can't use {_cname(channel)}"
    detail = f"I'm missing {_list(missing)} in {_cname(channel)}, so {name} can't {purpose}. {reason.sentence}"
    return _finding(module, problem, channel, level, title, detail, fix)


def role_finding(guild: Any, module: str, role: Any, purpose: str, level: str = "warning") -> Finding | None:
    me = _me(guild)
    if me is None or role is None:
        return None
    problem = why.role_problem(role, me)
    if problem is None:
        return None
    return _finding(module, "cant_give_role", role, level, f"{module_name(module)} can't give @{role.name}",
                    f"{problem} Until that's fixed, {module_name(module)} can't {purpose.replace('{role}', '@' + role.name)}.", why.role_fix(role, me) or "")


def _gone(module: str, what: str, raw: Any, setting: str, level: str = "broken") -> Finding:
    name = module_name(module)
    return _finding(module, "channel_missing" if what == "channel" else "role_missing", int(raw), level,
                    f"{name} points at a deleted {what}",
                    f"The {setting} was deleted, so {name} has nothing to use.",
                    f"Pick a new {what} in {name}'s settings.")


def _unset(module: str, what: str) -> Finding:
    name = module_name(module)
    return _finding(module, "not_set_up", 0, "tip", f"{name} has no {what}",
                    f"{name} is turned on, but no {what} is chosen, so it does nothing yet.",
                    f"Choose a {what} in {name}'s settings, or turn it off.")


def _channel_setting(guild: Any, module: str, raw: Any, setting: str, *, embed: bool = True, files: bool = False,
                     purpose: str = "post there", required: bool = True, what: str = "channel") -> list[Finding]:
    if raw in (None, "", 0):
        return [_unset(module, what)] if required else []
    channel = _channel(guild, raw)
    if channel is None:
        return [_gone(module, "channel", raw, setting)]
    found = post_problem(guild, module, channel, embed=embed, files=files, purpose=purpose)
    return [found] if found else []


# ---------- one check per module ----------

def check_welcome(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    ids = [i for i in settings.get("welcome_channel_ids") or [] if i]
    if not ids:
        return [] if settings.get("welcome_dm_message") else [_unset("welcome", "channel")]
    found: list[Finding] = []
    for raw in ids:
        found += _channel_setting(guild, "welcome", raw, "welcome channel", files=True, purpose="post welcome messages")
    return found


def check_leave(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    ids = [i for i in settings.get("leave_channel_ids") or [] if i] or [i for i in settings.get("welcome_channel_ids") or [] if i]
    if not ids:
        return [_unset("leave", "channel")]
    found: list[Finding] = []
    for raw in ids:
        found += _channel_setting(guild, "leave", raw, "leave channel", purpose="post leave messages")
    return found


def check_member_roles(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    if not settings.get("sticky_roles"):
        return []
    return _server_finding(guild, "member_roles", ("manage_roles",), "give roles back to members who rejoin")


def check_moderation(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    action = settings.get("warn_action", "none")
    needs = {"mute": ("moderate_members",), "kick": ("kick_members",), "ban": ("ban_members",)}.get(action)
    if not needs or int(settings.get("warn_threshold") or 0) <= 0:
        return []
    return _server_finding(guild, "moderation", needs, f"{'time out' if action == 'mute' else action} members who reach the warning limit")


def check_automod(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    from utils.automod import RULES, rule_action

    actions = {rule: rule_action(settings, rule) for rule in RULES}
    on = [rule for rule, action in actions.items() if action != "off"]
    if not on:
        return [_finding("automod", "not_set_up", 0, "tip", "Automod has no rules on",
                         "Automod is turned on, but every rule is off, so it does nothing.",
                         "Turn on a rule on the dashboard's Automod page, or turn Automod off.")]
    found = _server_finding(guild, "automod", ("manage_messages",), "delete messages that break a rule")
    if any(action == "mute" for action in actions.values()):
        found += _server_finding(guild, "automod", ("moderate_members",), "time out members who break a rule")
    if actions.get("words") != "off" and not str(settings.get("automod_banned_words") or "").strip():
        found.append(_finding("automod", "empty_words", 0, "tip", "The banned words rule has no words",
                              "The banned words rule is on, but its word list is empty, so it never matches.",
                              "Add words on the dashboard's Automod page, or turn the rule off."))
    for raw in settings.get("automod_exempt_channels") or []:
        if _channel(guild, raw) is None and is_digits(str(raw)):
            found.append(_finding("automod", "exempt_missing", int(raw), "tip", "An automod exempt channel was deleted",
                                  "One of automod's exempt channels no longer exists.", "Remove it from automod's exempt channels."))
    for raw in settings.get("automod_exempt_roles") or []:
        if _role(guild, raw) is None and is_digits(str(raw)):
            found.append(_finding("automod", "exempt_missing", int(raw), "tip", "An automod exempt role was deleted",
                                  "One of automod's exempt roles no longer exists.", "Remove it from automod's exempt roles."))
    return found


def check_antiraid(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    found = _server_finding(guild, "antiraid", ("kick_members",), "kick raiders and too-new accounts") if (
        settings.get("antiraid_enabled") or int(settings.get("antiraid_min_account_age_days") or 0) > 0) else []
    alert = _channel(guild, settings.get("mod_log_channel_id")) or _channel(guild, settings.get("logging_channel_id"))
    if alert is None:
        found.append(_finding("antiraid", "no_alert_channel", 0, "tip", "Anti-raid has nowhere to send alerts",
                              "Anti-raid alerts go to the mod log channel, or the activity log channel, and neither is set.",
                              "Set a mod log channel on the dashboard's Moderation page."))
    else:
        problem = post_problem(guild, "antiraid", alert, purpose="post raid alerts")
        if problem:
            found.append(problem)
    return found


def check_verification(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    raw = settings.get("verify_role_id")
    if not raw:
        return [_unset("verification", "role")]
    role = _role(guild, raw)
    if role is None:
        return [_gone("verification", "role", raw, "verified role")]
    found = role_finding(guild, "verification", role, "give {role} to members who verify")
    if found:
        return [found]
    if role.permissions.value & discord.Permissions.elevated().value:
        return [_finding("verification", "elevated_role", role, "warning", f"@{role.name} carries moderation permissions",
                         f"@{role.name} has moderation permissions, so the verify button refuses to hand it out.",
                         f"Give verification a plain role without moderation permissions.")]
    return []


def check_honeypot(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    raw = settings.get("honeypot_channel_id")
    if not raw:
        return [_unset("honeypot", "channel")]
    channel = _channel(guild, raw)
    if channel is None:
        return [_gone("honeypot", "channel", raw, "trap channel")]
    action = settings.get("honeypot_action", "ban")
    needs = ("ban_members",) if action in ("ban", "softban") else ("kick_members",)
    found = _server_finding(guild, "honeypot", needs, f"{'ban' if action != 'kick' else 'kick'} accounts that post in the trap")
    me = _me(guild)
    if me is not None:
        try:
            trace = why.explain(channel, me, me=True)
            if not trace.allows("manage_messages") or not trace.allows("view_channel"):
                missing = trace.blocked(["view_channel", "manage_messages"])
                found.append(_finding("honeypot", "cant_delete", channel, "warning", f"Honeypot can't clean up {_cname(channel)}",
                                      f"I'm missing {_list(missing)} in {_cname(channel)}, so I can't see or delete what gets posted there. "
                                      f"{trace.reason(missing[0]).sentence}", (why.fix_for(trace, missing[0]) or "")))
        except Exception:  # noqa: BLE001
            pass
    return found


def check_appeals(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    if not settings.get("appeals_enabled"):
        return []
    raw = settings.get("appeals_channel_id") or settings.get("mod_log_channel_id")
    found = _server_finding(guild, "appeals", ("ban_members",), "read the ban list and unban approved appeals")
    if not raw:
        found.append(_finding("appeals", "not_set_up", 0, "tip", "Ban appeals have nowhere to be announced",
                              "New appeals are announced in the appeals channel, or the mod log channel, and neither is set.",
                              "Choose an appeals channel on the dashboard's Moderation page."))
        return found
    return found + _channel_setting(guild, "appeals", raw, "appeals channel", purpose="announce new appeals")


def check_modlog(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    return _channel_setting(guild, "modlog", settings.get("mod_log_channel_id"), "mod log channel", purpose="post moderation actions")


def check_logging(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    found = _channel_setting(guild, "logging", settings.get("logging_channel_id"), "activity log channel", purpose="post log entries")
    if settings.get("logging_channel_id"):
        missing = _server_missing(guild, ("view_audit_log",))
        if missing:
            found.append(_finding("logging", "no_audit_log", 0, "tip", "The activity log can't say who did things",
                                  "I don't have **View Audit Log**, so log entries can't name who deleted a message or changed a role.",
                                  "Server Settings > Roles > my role: turn on **View Audit Log**."))
    return found


def check_suggestions(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    return _channel_setting(guild, "suggestions", settings.get("suggestions_channel_id"), "suggestions channel", purpose="post suggestions")


def check_tempvoice(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    raw = settings.get("tempvoice_hub_channel_id")
    if not raw:
        return [_unset("tempvoice", "hub channel")]
    hub = _channel(guild, raw)
    if hub is None:
        return [_gone("tempvoice", "channel", raw, "hub channel")]
    me = _me(guild)
    if me is None:
        return []
    place = getattr(hub, "category", None) or hub
    try:
        place_trace, hub_trace = why.explain(place, me, me=True), why.explain(hub, me, me=True)
    except Exception:  # noqa: BLE001
        return []
    missing = place_trace.blocked(["manage_channels", "move_members"]) + [p for p in hub_trace.blocked(["view_channel", "connect"])]
    if not missing:
        return []
    first = missing[0]
    trace = place_trace if first in ("manage_channels", "move_members") else hub_trace
    where = f"the {_cname(place)} category" if place is not hub else _cname(hub)
    return [_finding("tempvoice", "cant_create_room", hub, "warning", "Temporary voice can't make rooms",
                     f"I'm missing {_list(missing)} in {where}, so joining {_cname(hub)} can't make a room and move people into it. "
                     f"{trace.reason(first).sentence}", (why.fix_for(trace, first) or ""))]


def check_starboard(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    found = _channel_setting(guild, "starboard", settings.get("starboard_channel_id"), "starboard channel", purpose="post starred messages")
    return found + _server_finding(guild, "starboard", ("read_message_history",), "read the messages people star", level="tip")


def check_music(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    found: list[Finding] = []
    raw = settings.get("music_djadmin_role_id")
    if raw and _role(guild, raw) is None:
        found.append(_gone("music", "role", raw, "DJ admin role", level="tip"))
    if settings.get("music_dj_enabled"):
        name = str(settings.get("music_dj_role_name") or "DJ")
        if not any(getattr(r, "name", "").lower() == name.lower() for r in getattr(guild, "roles", [])):
            found.append(_finding("music", "dj_role_missing", 0, "tip", f"There is no role named {name}",
                                  f"DJ mode is on and looks for a role named \"{name}\", but the server has none, so only admins can control music.",
                                  f"Create a role named {name}, or change the DJ role name on the dashboard's Music settings."))
    return found


def check_stickies(guild: Any, settings: dict[str, Any], storage_path: Any = None) -> list[Finding]:
    if storage_path is None:
        return []
    from utils import stickies

    found: list[Finding] = []
    for row in stickies.list_for_guild(storage_path, guild.id):
        if not row.get("active", 1):
            continue
        channel = _channel(guild, row["channel_id"])
        if channel is None:
            continue  # its channel is gone: nothing will ever post it
        problem = post_problem(guild, "stickies", channel, embed=bool(row.get("embed")), purpose="post its sticky message")
        if problem:
            found.append(problem)
    return found


def check_rolemenus(guild: Any, settings: dict[str, Any], storage_path: Any = None) -> list[Finding]:
    if storage_path is None:
        return []
    from utils import rolemenus

    found: list[Finding] = []
    seen: set[int] = set()
    for menu in rolemenus.list_menus(storage_path, guild.id):
        for role_id in menu["role_ids"]:
            role = guild.get_role(int(role_id))
            if role is None or role.id in seen:
                continue
            seen.add(role.id)
            problem = role_finding(guild, "rolemenus", role, f"hand out {{role}} from the \"{menu['title']}\" menu")
            if problem:
                found.append(problem)
    return found


def check_reactionroles(guild: Any, settings: dict[str, Any], storage_path: Any = None) -> list[Finding]:
    if storage_path is None:
        return []
    from utils import reactionroles

    found: list[Finding] = []
    seen: set[int] = set()
    for row in reactionroles.list_for_guild(storage_path, guild.id):
        role = guild.get_role(int(row["role_id"]))
        if role is None or role.id in seen:
            continue
        seen.add(role.id)
        problem = role_finding(guild, "reactionroles", role, "give {role} when people react")
        if problem:
            found.append(problem)
    return found


def check_forms(guild: Any, settings: dict[str, Any], storage_path: Any = None) -> list[Finding]:
    if storage_path is None:
        return []
    from utils import forms

    found: list[Finding] = []
    for form in forms.list_forms(storage_path, guild.id):
        options = form.get("options") or {}
        raw = options.get("channel_id")
        if raw:
            channel = _channel(guild, raw)
            if channel is None:
                found.append(_finding("forms", "channel_missing", int(raw), "broken", f"\"{form['title']}\" posts to a deleted channel",
                                      f"The form \"{form['title']}\" announces responses in a channel that no longer exists.",
                                      "Pick a new channel in the form's settings on the dashboard."))
            else:
                problem = post_problem(guild, "forms", channel, purpose=f"announce \"{form['title']}\" responses")
                if problem:
                    found.append(problem)
        role_raw = options.get("require_role_id")
        if role_raw and _role(guild, role_raw) is None:
            found.append(_finding("forms", "role_missing", int(role_raw), "tip", f"\"{form['title']}\" needs a deleted role",
                                  f"The form \"{form['title']}\" is only open to a role that no longer exists, so nobody can answer it.",
                                  "Pick a new role in the form's settings on the dashboard."))
    return found


def check_server(guild: Any, settings: dict[str, Any]) -> list[Finding]:
    found: list[Finding] = []
    everyone = getattr(guild, "default_role", None)
    if everyone is not None:
        perms = everyone.permissions
        if perms.administrator:
            found.append(_finding(SERVER, "everyone_admin", everyone, "warning", "@everyone has Administrator",
                                  "Every member of the server has **Administrator**: anyone can delete channels, ban people or change any setting.",
                                  "Server Settings > Roles > @everyone: turn off **Administrator**."))
        elif perms.mention_everyone:
            found.append(_finding(SERVER, "everyone_mentions", everyone, "tip", "Anyone can ping @everyone",
                                  "@everyone has **Mention @everyone, @here and All Roles**, so any member can ping the whole server.",
                                  "Server Settings > Roles > @everyone: turn off **Mention @everyone, @here and All Roles**."))
    me = _me(guild)
    if me is not None and any(r.permissions.administrator for r in getattr(me, "roles", []) if not r.is_default()):
        found.append(_finding(SERVER, "bot_admin", me, "tip", f"{getattr(me, 'display_name', None) or me.name} has Administrator",
                              "My role has **Administrator**. Everything works, but it's more than I need: if my account were ever misused, it could do anything.",
                              "Give my role only the permissions its modules need (the bot's invite link asks for those), then turn off **Administrator**."))
    return found


CHECKS: dict[str, Callable[..., list[Finding]]] = {
    "welcome": check_welcome, "leave": check_leave, "member_roles": check_member_roles, "moderation": check_moderation,
    "automod": check_automod, "antiraid": check_antiraid, "verification": check_verification, "honeypot": check_honeypot,
    "appeals": check_appeals, "modlog": check_modlog, "logging": check_logging, "suggestions": check_suggestions,
    "tempvoice": check_tempvoice, "starboard": check_starboard, "music": check_music, "stickies": check_stickies,
    "rolemenus": check_rolemenus, "reactionroles": check_reactionroles, "forms": check_forms,
}
NEEDS_STORAGE = {"stickies", "rolemenus", "reactionroles", "forms"}
# Modules whose flag is read directly by their cog (default off when missing), not by enabled_in.
FLAG_READS = {"logging": ("logging_enabled", False), "modlog": ("mod_log_enabled", False)}
# Modules the scan has nothing to check for (no setup that can be wrong).
NOTHING_TO_CHECK = {"tags", "schedules", "snipe", "automations"}


def is_on(settings: dict[str, Any], module: str) -> bool:
    if module in FLAG_READS:
        key, default = FLAG_READS[module]
        return bool(settings.get(key, default))
    if module == SERVER:
        return True
    return enabled_in(settings, module) if module in MODULES else False


def checkable() -> list[str]:
    return [m for m in MODULES if m in CHECKS]


def run_module(guild: Any, module: str, settings: dict[str, Any], storage_path: Any = None) -> list[Finding]:
    if module == SERVER:
        return check_server(guild, settings)
    check = CHECKS.get(module)
    if check is None:
        return []
    if module in NEEDS_STORAGE:
        return check(guild, settings, storage_path)
    return check(guild, settings)


# What a recorded refusal needed, so a scan can look whether the cause is still there.
RECORDED_NEEDS = {
    "cant_post": ("view_channel", "send_messages", "embed_links"),
    "cant_delete": ("view_channel", "manage_messages"),
    "cant_kick": ("kick_members",), "cant_ban": ("ban_members",), "cant_timeout": ("moderate_members",),
    "cant_create_room": ("manage_channels", "move_members"), "cant_move": ("move_members",),
}


def still_refused(guild: Any, row: dict[str, Any]) -> bool:
    """Whether the cause of a recorded refusal is still there."""
    me = _me(guild)
    if me is None:
        return True
    target_id = int(row["target_id"])
    if row["problem"] == "cant_give_role":
        role = guild.get_role(target_id)
        return role is not None and why.role_problem(role, me) is not None
    needs = RECORDED_NEEDS.get(row["problem"])
    if needs is None:
        return True
    channel = _channel(guild, target_id) if target_id else None
    if channel is not None:
        try:
            trace = why.explain(channel, me, me=True)
        except Exception:  # noqa: BLE001
            return True
        if why.is_thread(channel):
            needs = tuple("send_messages_in_threads" if p == "send_messages" else p for p in needs)
        return bool(trace.blocked(list(needs)))
    if target_id:
        return False  # the channel is gone: nothing left to fail in
    return bool(_server_missing(guild, needs))


def scan(guild: Any, storage_path: Any, *, modules: list[str] | None = None) -> tuple[list[Finding], list[str]]:
    """Findings for every module that is on (or just `modules`), and the list
    of modules covered (for marking rows the scan no longer finds as fixed)."""
    settings = get_guild_settings(storage_path, guild.id)
    targets = modules if modules is not None else [*checkable(), SERVER]
    findings: list[Finding] = []
    covered: list[str] = []
    for module in targets:
        covered.append(module)
        if not is_on(settings, module):
            continue
        try:
            findings += run_module(guild, module, settings, storage_path)
        except Exception:  # noqa: BLE001 - one module's check failing must not hide the others
            import logging

            logging.getLogger(__name__).exception("Health check for %s failed in guild %s", module, guild.id)
    findings += _recorded_still_refused(guild, storage_path, set(covered), {(f["module"], f["problem"], int(f["target_id"])) for f in findings})
    return findings, covered


def _recorded_still_refused(guild: Any, storage_path: Any, covered: set[str], found: set[tuple[str, str, int]]) -> list[Finding]:
    """Recorded refusals whose cause is still there, as findings, so the scan keeps them open."""
    from utils import health

    kept: list[Finding] = []
    for row in health.open_problems(storage_path, guild.id, include_ignored=True):
        key = (row["module"], row["problem"], int(row["target_id"]))
        if row["source"] != "recorded" or row["module"] not in covered or key in found or row["problem"] not in health.SCAN_COVERS:
            continue
        try:
            if still_refused(guild, row):
                kept.append({k: row[k] for k in ("module", "problem", "level", "title", "detail", "fix")} | {"target_id": key[2]})
        except Exception:  # noqa: BLE001 - keep it open when unsure
            kept.append({k: row[k] for k in ("module", "problem", "level", "title", "detail", "fix")} | {"target_id": key[2]})
    return kept


# What a refusal was trying to do, for its title ("Automod couldn't delete a message in #general").
REFUSED_VERBS = {"cant_post": "post in", "cant_delete": "delete a message in", "cant_create_room": "make a room in"}


def describe_refusal(guild: Any, module: str, problem: str, target: Any = None, *, needs: tuple[str, ...] = (),
                     title: str | None = None, level: str = "broken") -> dict[str, Any]:
    """A recorded failure as a row for utils.health.record, with the cause."""
    name = module_name(module)
    if target is not None and (isinstance(target, discord.Role) or hasattr(target, "is_default") and not hasattr(target, "permissions_for")):
        me = _me(guild)
        cause = why.role_problem(target, me) if me is not None else None
        return {"module": module, "problem": problem, "target_id": int(target.id), "level": level,
                "title": title or f"{name} couldn't give @{target.name}",
                "detail": f"Discord refused when {name} tried to give or take @{target.name}. " + (cause or "My role may have moved, or I lost Manage Roles."),
                "fix": (why.role_fix(target, me) if me is not None else "") or ""}
    if target is not None and hasattr(target, "permissions_for"):
        me = _me(guild)
        detail = f"Discord refused when {name} tried to use {_cname(target)}."
        fix = ""
        if me is not None:
            try:
                trace = why.explain(target, me, me=True)
                check = list(needs) or ["view_channel", "send_messages"]
                missing = root_missing(trace, ["view_channel", *[p for p in check if p != "view_channel"]])
                if missing:
                    detail = f"Discord refused when {name} tried to use {_cname(target)}: I'm missing {_list(missing)} there. {trace.reason(missing[0]).sentence}"
                    fix = (why.fix_for(trace, missing[0]) or "")
            except Exception:  # noqa: BLE001
                pass
        return {"module": module, "problem": problem, "target_id": int(target.id), "level": level,
                "title": title or f"{name} couldn't {REFUSED_VERBS.get(problem, 'use')} {_cname(target)}", "detail": detail, "fix": fix}
    missing = _server_missing(guild, needs) if needs else []
    detail = f"Discord refused something {name} tried to do."
    fix = ""
    if missing:
        detail = f"Discord refused {name}: I'm missing {_list(missing)}."
        fix = f"Server Settings > Roles > my role: turn on {_list(missing)}."
    return {"module": module, "problem": problem, "target_id": int(getattr(target, "id", 0) or 0), "level": level,
            "title": title or f"{name} was refused by Discord", "detail": detail, "fix": fix}
