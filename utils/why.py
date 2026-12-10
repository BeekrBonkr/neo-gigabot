"""Why someone can or can't do something in a channel, in plain words.

Re-runs Discord's permission order one step at a time and keeps a trace, so
an answer can name the step (and the roles or override) that decided each
permission: the server owner, the server roles, the channel override for
@everyone, the overrides for the member's roles, the member's own override,
a timeout, and the channel type's own rules (no View Channel hides the
channel, no Send Messages also takes embeds and files, no Connect takes every
other voice permission).

The order is discord.py's `GuildChannel.permissions_for` (discord/abc.py),
and every trace checks itself against it: if they ever disagree, the answer
uses discord.py's value and says it couldn't trace this one. The explanation
can be wrong, never the verdict.

Used by /why, /debug, the health scan and the problem recorder.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Iterable

import discord

LOGGER = logging.getLogger(__name__)

# Discord's own names, as its settings screens show them.
LABELS = {
    "administrator": "Administrator", "view_channel": "View Channel", "manage_channels": "Manage Channels",
    "manage_roles": "Manage Roles", "manage_guild": "Manage Server", "manage_messages": "Manage Messages",
    "manage_threads": "Manage Threads", "manage_nicknames": "Manage Nicknames", "manage_webhooks": "Manage Webhooks",
    "send_messages": "Send Messages", "send_messages_in_threads": "Send Messages in Threads",
    "create_public_threads": "Create Public Threads", "create_private_threads": "Create Private Threads",
    "embed_links": "Embed Links", "attach_files": "Attach Files", "add_reactions": "Add Reactions",
    "use_external_emojis": "Use External Emojis", "mention_everyone": "Mention @everyone, @here and All Roles",
    "read_message_history": "Read Message History", "send_tts_messages": "Send Text-to-Speech Messages",
    "use_application_commands": "Use Application Commands", "connect": "Connect", "speak": "Speak",
    "stream": "Video", "use_voice_activation": "Use Voice Activity", "priority_speaker": "Priority Speaker",
    "mute_members": "Mute Members", "deafen_members": "Deafen Members", "move_members": "Move Members",
    "kick_members": "Kick Members", "ban_members": "Ban Members", "moderate_members": "Timeout Members",
    "view_audit_log": "View Audit Log", "send_voice_messages": "Send Voice Messages", "send_polls": "Create Polls",
}

# The everyday words /why takes, and the permission each one checks.
ACTIONS: dict[str, str] = {
    "send": "send_messages", "view": "view_channel", "read": "read_message_history", "react": "add_reactions",
    "attach": "attach_files", "embed": "embed_links", "connect": "connect", "speak": "speak", "stream": "stream",
    "threads": "send_messages_in_threads", "mention": "mention_everyone", "commands": "use_application_commands",
}
ACTION_TITLES = {
    "send": "Send messages", "view": "See the channel", "read": "Read old messages", "react": "Add reactions",
    "attach": "Attach files", "embed": "Post embeds and link previews", "connect": "Join voice", "speak": "Speak in voice",
    "stream": "Share their screen or camera", "threads": "Talk in threads", "mention": "Mention @everyone and roles",
    "commands": "Use slash commands",
}
TEXT_ACTIONS = ("view", "send", "read", "react", "attach", "embed", "threads", "mention", "commands")
VOICE_ACTIONS = ("view", "connect", "speak", "stream", "send", "commands")

SEND_DEPENDENT = ("send_tts_messages", "mention_everyone", "embed_links", "attach_files")


def label(permission: str) -> str:
    return LABELS.get(permission, permission.replace("_", " ").title())


def bit(permission: str) -> int:
    return getattr(discord.Permissions, permission).flag


def is_voice(channel: Any) -> bool:
    return isinstance(channel, (discord.VoiceChannel, discord.StageChannel)) or getattr(channel, "type", None) in (
        discord.ChannelType.voice, discord.ChannelType.stage_voice)


def is_thread(channel: Any) -> bool:
    return isinstance(channel, discord.Thread) or getattr(channel, "parent_id", None) is not None and getattr(channel, "type", None) in (
        discord.ChannelType.public_thread, discord.ChannelType.private_thread, discord.ChannelType.news_thread)


def actions_for(channel: Any) -> tuple[str, ...]:
    return VOICE_ACTIONS if is_voice(channel) else TEXT_ACTIONS


# What "check everything" covers: what members normally do. Pinging @everyone
# and starting threads are usually off on purpose, so only asked about by name.
EVERYDAY_TEXT = ("view", "send", "read", "react", "attach", "embed", "commands")


def everyday_actions(channel: Any) -> tuple[str, ...]:
    return VOICE_ACTIONS if is_voice(channel) else EVERYDAY_TEXT


def permission_for(action: str, channel: Any) -> str:
    """The permission an everyday word checks here: in a thread, "send" means Send Messages in Threads."""
    permission = ACTIONS[action]
    if permission == "send_messages" and is_thread(channel):
        return "send_messages_in_threads"
    return permission


@dataclass
class Step:
    kind: str  # base | admin | owner | everyone | roles | member | timeout | implicit
    title: str
    # (who, allow bits, deny bits): roles at base, overrides on the channel
    parts: list[tuple[str, int, int]] = field(default_factory=list)
    before: int = 0
    after: int = 0


@dataclass
class Reason:
    step: Step | None
    who: list[str]
    allowed: bool
    sentence: str


@dataclass
class Trace:
    target: Any
    channel: Any
    steps: list[Step]
    final: discord.Permissions
    traced: bool  # False when our steps disagreed with discord.py's own answer
    shortcut: str | None = None  # "owner" or "admin": everything allowed, overrides skipped
    is_me: bool = False  # the bot explaining itself: "I" and "my" instead of its name

    @property
    def subject(self) -> str:
        return "I" if self.is_me else self.target_name

    @property
    def possessive(self) -> str:
        return "my" if self.is_me else f"{self.target_name}'s"

    @property
    def target_name(self) -> str:
        return _name(self.target)

    @property
    def channel_name(self) -> str:
        return f"#{getattr(self.channel, 'name', self.channel.id)}"

    def allows(self, permission: str) -> bool:
        return bool(getattr(self.final, permission, False))

    def reason(self, permission: str) -> Reason:
        return _reason(self, permission)

    def blocked(self, permissions: Iterable[str]) -> list[str]:
        return [p for p in permissions if not self.allows(p)]


def _name(obj: Any) -> str:
    if isinstance(obj, discord.Role) or hasattr(obj, "is_default") and not hasattr(obj, "top_role"):
        return "@everyone" if obj.is_default() else f"@{obj.name}"
    return getattr(obj, "display_name", None) or getattr(obj, "name", str(getattr(obj, "id", "?")))


def _role_name(role: Any) -> str:
    return "@everyone" if role.is_default() else f"@{role.name}"


def _apply(value: int, allow: int, deny: int) -> int:
    return (value & ~deny) | allow


def _overwrites(channel: Any) -> list[Any]:
    return list(getattr(channel, "_overwrites", []) or [])


def explain(channel: Any, target: Any, *, me: bool = False) -> Trace:
    """The trace for a member (or role) in a channel or thread. `me`: the bot
    explaining itself, so sentences say "I" and "my"."""
    place = channel
    if is_thread(channel):
        place = channel.parent
        if place is None:
            raise ValueError("thread parent not cached")
    guild = place.guild
    is_role = isinstance(target, discord.Role) or not hasattr(target, "top_role")
    steps: list[Step] = []
    final = channel.permissions_for(target)

    if not is_role and guild.owner_id == target.id:
        steps.append(Step("owner", "Server owner", before=0, after=discord.Permissions.all().value))
        return Trace(target, channel, steps, final, True, shortcut="owner", is_me=me)

    default = guild.default_role
    roles = [default] if default is not None else []
    if is_role:
        if not target.is_default():
            roles.append(target)
    else:
        roles += [r for r in getattr(target, "roles", []) if not r.is_default()]
    base_parts = [(_role_name(r), r.permissions.value, 0) for r in roles]
    value = 0
    for _, allow, _deny in base_parts:
        value |= allow
    steps.append(Step("base", "Server roles", base_parts, 0, value))
    if value & discord.Permissions.administrator.flag:
        steps.append(Step("admin", "Administrator", before=value, after=discord.Permissions.all().value))
        return Trace(target, channel, steps, final, True, shortcut="admin", is_me=me)

    overwrites = _overwrites(place)
    everyone = next((ow for ow in overwrites if ow.id == guild.id), None)
    if everyone is not None:
        after = _apply(value, everyone.allow, everyone.deny)
        steps.append(Step("everyone", f"#{place.name}, @everyone override", [("@everyone", everyone.allow, everyone.deny)], value, after))
        value = after

    if is_role:
        if not target.is_default():
            own = next((ow for ow in overwrites if ow.is_role() and ow.id == target.id), None)
            if own is not None:
                after = _apply(value, own.allow, own.deny)
                steps.append(Step("roles", f"#{place.name}, {_role_name(target)} override", [(_role_name(target), own.allow, own.deny)], value, after))
                value = after
    else:
        member_role_ids = {r.id for r in roles if not r.is_default()}
        parts = []
        allows = denies = 0
        for ow in overwrites:
            if ow.id != guild.id and ow.is_role() and ow.id in member_role_ids:
                role = guild.get_role(ow.id)
                parts.append((_role_name(role) if role is not None else f"role {ow.id}", ow.allow, ow.deny))
                allows |= ow.allow
                denies |= ow.deny
        if parts:
            after = _apply(value, allows, denies)
            steps.append(Step("roles", f"#{place.name}, role overrides", parts, value, after))
            value = after
        own = next((ow for ow in overwrites if ow.is_member() and ow.id == target.id), None)
        if own is not None:
            after = _apply(value, own.allow, own.deny)
            steps.append(Step("member", f"#{place.name}, {_name(target)}'s own override", [(_name(target), own.allow, own.deny)], value, after))
            value = after
        timed_out = getattr(target, "is_timed_out", None)
        if callable(timed_out) and timed_out():
            after = value & discord.Permissions._timeout_mask()
            steps.append(Step("timeout", "Timed out", before=value, after=after))
            value = after

    # discord.py's answer before the channel type's rules, to check ours against
    try:
        expected = discord.abc.GuildChannel.permissions_for(place, target).value
    except Exception:  # noqa: BLE001 - fakes and odd channels: fall back to comparing the final value
        expected = value
    traced = expected == value
    if not traced:
        LOGGER.warning("why: trace disagrees with discord.py in guild %s channel %s (%s != %s)", guild.id, place.id, value, expected)
    if final.value != value:
        steps.append(Step("implicit", "Channel type rules", before=value, after=final.value))
    return Trace(target, channel, steps, final, traced, is_me=me)


def _touch(step: Step, flag: int, want: bool) -> list[str]:
    """Who in this step pushed the bit the way it ended up (allow when `want`)."""
    who = []
    for name, allow, deny in step.parts:
        if want and allow & flag:
            who.append(name)
        if not want and deny & flag:
            who.append(name)
    return who


def _reason(trace: Trace, permission: str) -> Reason:
    flag = bit(permission)
    allowed = trace.allows(permission)
    target, where, perm = trace.subject, trace.channel_name, f"**{label(permission)}**"
    owns = trace.possessive
    if not trace.traced:
        verb = ("have" if trace.is_me else "has") if allowed else ("don't have" if trace.is_me else "doesn't have")
        return Reason(None, [], allowed, f"{target} {verb} {perm} in {where}. I couldn't trace which setting decides it.")
    if trace.shortcut and not allowed:
        return Reason(None, [], False, f"{perm} doesn't apply to this kind of channel.")
    if trace.shortcut == "owner":
        return Reason(trace.steps[0], [], True, f"{target} owns the server, so they can do everything.")
    if trace.shortcut == "admin":
        admins = _touch(trace.steps[0], discord.Permissions.administrator.flag, True)
        return Reason(trace.steps[-1], admins, True, f"{', '.join(admins) or 'A role'} has **Administrator**, which allows everything and skips channel overrides.")
    for step in reversed(trace.steps):
        if step.kind == "implicit":
            if bool(step.before & flag) and not bool(step.after & flag):
                return Reason(step, [], False, _implicit_sentence(trace, permission))
            continue
        if step.kind == "timeout":
            # A timeout outranks any override that also blocks: changing the override wouldn't help until it ends.
            if not allowed and not (discord.Permissions._timeout_mask() & flag):
                return Reason(step, [], False, f"{target} {'am' if trace.is_me else 'is'} timed out, so {'I' if trace.is_me else 'they'} can only see and read channels until it ends.")
            continue
        who = _touch(step, flag, allowed)
        if not who:
            continue
        names = _join(who)
        if step.kind == "base":
            return Reason(step, who, True, f"{names} {'gives' if len(who) == 1 else 'give'} {perm} server-wide, and no override in {where} takes it away.")
        if step.kind == "everyone":
            if allowed:
                return Reason(step, who, True, f"The @everyone override in {where} allows {perm}.")
            return Reason(step, who, False, f"The @everyone override in {where} denies {perm}, and none of {owns} roles allow it there.")
        if step.kind == "roles":
            if allowed:
                return Reason(step, who, True, f"The override for {names} in {where} allows {perm}. When roles disagree in a channel, the allow wins.")
            return Reason(step, who, False, f"The override for {names} in {where} denies {perm}, and none of {owns} other roles allow it there.")
        if step.kind == "member":
            return Reason(step, who, allowed, f"{owns[0].upper() + owns[1:]} own override in {where} {'allows' if allowed else 'denies'} {perm}. A member's own override beats every role.")
    if allowed:  # pragma: no cover - something allowed it; the base step always names who
        return Reason(None, [], True, f"{target} has {perm} in {where}.")
    return Reason(trace.steps[0] if trace.steps else None, [], False, f"None of {owns} roles give {perm}, and no override in {where} allows it.")


def _implicit_sentence(trace: Trace, permission: str) -> str:
    target, where = trace.subject, trace.channel_name
    final = trace.final
    if permission != "view_channel" and not final.view_channel:
        inner = trace.reason("view_channel").sentence
        return f"{target} can't see {where} at all, so nothing else there counts. {inner}"
    if permission in SEND_DEPENDENT and not final.send_messages:
        return f"{target} can't send messages in {where}, and **{label(permission)}** needs that. {trace.reason('send_messages').sentence}"
    if is_voice(trace.channel) and permission != "connect" and not final.connect:
        return f"{target} can't join {where}, and **{label(permission)}** needs that. {trace.reason('connect').sentence}"
    if is_thread(trace.channel):
        return f"In threads, **{label(permission)}** depends on the parent channel. {trace.reason('send_messages_in_threads').sentence}"
    return f"**{label(permission)}** doesn't apply to this kind of channel."


def _join(names: list[str]) -> str:
    names = list(dict.fromkeys(names))
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def looks_deliberate(trace: Trace, reason: Reason) -> bool:
    """A block a mod set on purpose: a timeout, or a role named like a mute role."""
    if reason.step is None:
        return False
    if reason.step.kind == "timeout":
        return True
    return any(_is_mute_name(name) for name in reason.who)


def fix_for(trace: Trace, permission: str) -> str | None:
    """The smallest change that would allow it, in Discord's own words, or None
    when the block looks deliberate or nothing simple would fix it."""
    reason = trace.reason(permission)
    if reason.allowed or not trace.traced or looks_deliberate(trace, reason):
        return None
    step, where, perm = reason.step, trace.channel_name, f"**{label(permission)}**"
    owns = trace.possessive
    has = "one of my roles" if trace.is_me else f"a role {trace.target_name} has"
    if step is None:
        return None
    if step.kind == "implicit":
        if permission != "view_channel" and not trace.final.view_channel:
            return fix_for(trace, "view_channel")
        if permission in SEND_DEPENDENT and not trace.final.send_messages:
            return fix_for(trace, "send_messages")
        if is_voice(trace.channel) and not trace.final.connect:
            return fix_for(trace, "connect")
        if is_thread(trace.channel):
            return fix_for(trace, "send_messages_in_threads")
        return None
    if step.kind == "member":
        return f"Edit {where} > Permissions and remove the deny on {perm} in {owns} own override."
    if step.kind == "roles":
        return f"Edit {where} > Permissions and remove the deny on {perm} for {_join(reason.who)}, or allow it for {'another of my roles' if trace.is_me else f'another role {trace.target_name} has'}."
    top = _top_role_name(trace.target)
    if step.kind == "everyone":
        return f"Edit {where} > Permissions and allow {perm} for {has}{f' (such as {top})' if top else ''}."
    if trace.is_me:
        return f"Server Settings > Roles > my role: turn on {perm}, or allow it for my role in {where} > Permissions."
    return f"Give {trace.target_name} a role that has {perm}, or allow it for one of their roles in {where} > Permissions."


def _is_mute_name(name: str) -> bool:
    return "mute" in name.lower() or "jail" in name.lower()


def _top_role_name(target: Any) -> str | None:
    """Their highest role to name as an example, never a mute or jail role."""
    roles = [r for r in getattr(target, "roles", []) if not r.is_default() and not _is_mute_name(r.name)]
    if not roles:
        return None
    return _role_name(max(roles, key=lambda r: r.position))


def role_problem(role: Any, me: Any) -> str | None:
    """Why the bot can't give or take `role`, or None when it can."""
    if role.is_default():
        return "@everyone belongs to every member; it can't be given or taken."
    if getattr(role, "managed", False):
        return f"@{role.name} is managed by an integration (a bot's own role, server boosts or a linked app), so no bot can give it."
    if not me.guild_permissions.administrator and not me.guild_permissions.manage_roles:
        return "I don't have **Manage Roles**, so I can't give or take any role."
    top = me.top_role
    if role >= top:
        return (f"@{role.name} sits above (or level with) my highest role, @{top.name}. "
                "Discord only lets a bot manage roles below its own.")
    return None


def role_fix(role: Any, me: Any) -> str | None:
    problem = role_problem(role, me)
    if problem is None or role.is_default() or getattr(role, "managed", False):
        return None
    if "Manage Roles" in problem:
        return "Server Settings > Roles > my role: turn on **Manage Roles**."
    return f"Server Settings > Roles: drag my role (@{me.top_role.name}) above @{role.name}."
