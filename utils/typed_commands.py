"""Typed slash commands for a test bot (beta builds only).

Discord doesn't let a bot use another bot's slash commands. On a beta build, a
bot listed in TEST_BOT_IDS (utils/test_bots.py) can type one instead:

    qa! /why member member:@lameeee channel:#general action:send
    qa! /debug module:welcome as:@lameeee

The message becomes a real discord.Interaction, run through the command tree
like one from Discord: the tree's gate, the command's checks, its error
handling and the command log (so it shows in the dashboard and owner panel).
Replies are posted in the channel, marked when they would have been private.
`as:@member` runs it as that member instead of the test bot. Modals can't be
shown; the reply says so.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import discord
from discord import app_commands
from discord.enums import AppCommandOptionType

from utils import test_bots

LOGGER = logging.getLogger(__name__)

PREFIX = "qa!"
_MENTION = re.compile(r"<(@!?|@&|#)(\d+)>")


class TypedCommandError(ValueError):
    """What is wrong with a typed command, said back in the channel."""


def enabled_for(author: Any) -> bool:
    return bool(getattr(author, "bot", False)) and getattr(author, "id", None) in test_bots.trusted_ids()


# ---------- parsing ----------

def find_command(tree: app_commands.CommandTree, guild: discord.Guild, words: list[str]) -> tuple[app_commands.Command, int]:
    """The command named by the first words, and how many words it took."""
    if not words:
        raise TypedCommandError("Type a command after `qa!`, such as `qa! /ping`.")
    root = tree.get_command(words[0].lstrip("/").lower(), guild=guild) or tree.get_command(words[0].lstrip("/").lower())
    if root is None:
        raise TypedCommandError(f"There is no `/{words[0].lstrip('/')}` command.")
    used, current = 1, root
    while isinstance(current, app_commands.Group):
        if used >= len(words):
            names = ", ".join(sorted(c.name for c in current.commands))
            raise TypedCommandError(f"`/{current.qualified_name}` needs a subcommand: {names}.")
        child = current.get_command(words[used].lower())
        if child is None:
            raise TypedCommandError(f"`/{current.qualified_name}` has no `{words[used]}`.")
        current, used = child, used + 1
    return current, used


def split_options(text: str, names: list[str]) -> dict[str, str]:
    """`key:value` pairs; a value runs until the next known `key:`."""
    if not text.strip():
        return {}
    known = sorted(set(names) | {"as"}, key=len, reverse=True)
    pattern = re.compile(r"(?:^|\s)(" + "|".join(re.escape(n) for n in known) + r"):")
    found = list(pattern.finditer(text))
    if not found or text[: found[0].start()].strip():
        raise TypedCommandError(f"Options go as `name:value`. This command takes: {', '.join(names) or 'no options'}.")
    values = {}
    for index, match in enumerate(found):
        end = found[index + 1].start() if index + 1 < len(found) else len(text)
        values[match.group(1)] = text[match.end():end].strip()
    return values


def _snowflake(value: str) -> int:
    match = _MENTION.fullmatch(value.strip())
    if match:
        return int(match.group(2))
    if value.strip().isdigit():
        return int(value.strip())
    raise TypedCommandError(f"`{value}` isn't a mention or an ID.")


# ---------- payloads, as Discord would send them ----------

def _user_json(user: Any) -> dict[str, Any]:
    return {"id": str(user.id), "username": user.name, "discriminator": getattr(user, "discriminator", "0") or "0",
            "global_name": getattr(user, "global_name", None), "avatar": getattr(getattr(user, "avatar", None), "key", None),
            "bot": bool(user.bot)}


def _member_json(member: discord.Member, channel: Any = None) -> dict[str, Any]:
    data = {"user": _user_json(member), "roles": [str(r.id) for r in member.roles if not r.is_default()],
            "joined_at": member.joined_at.isoformat() if member.joined_at else None, "nick": member.nick, "deaf": False, "mute": False,
            "flags": member.flags.value, "pending": False,
            "communication_disabled_until": member.timed_out_until.isoformat() if member.timed_out_until else None}
    if channel is not None:
        data["permissions"] = str(channel.permissions_for(member).value)
    return data


def _role_json(role: discord.Role) -> dict[str, Any]:
    return {"id": str(role.id), "name": role.name, "color": role.color.value, "hoist": role.hoist, "position": role.position,
            "permissions": str(role.permissions.value), "managed": role.managed, "mentionable": role.mentionable, "flags": 0}


def _channel_json(channel: Any, member: discord.Member) -> dict[str, Any]:
    data = {"id": str(channel.id), "name": channel.name, "type": channel.type.value,
            "permissions": str(channel.permissions_for(member).value),
            "parent_id": str(channel.parent_id) if getattr(channel, "parent_id", None) else (str(channel.category_id) if getattr(channel, "category_id", None) else None)}
    if isinstance(channel, discord.Thread):
        data["thread_metadata"] = {"archived": channel.archived, "auto_archive_duration": channel.auto_archive_duration,
                                   "archive_timestamp": discord.utils.utcnow().isoformat(), "locked": channel.locked}
    return data


def build_options(command: app_commands.Command, raw: dict[str, str], guild: discord.Guild, user: discord.Member,
                  channel: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    options: list[dict[str, Any]] = []
    resolved: dict[str, dict[str, Any]] = {}
    params = {p.display_name: p for p in command.parameters}
    for name in raw:
        if name != "as" and name not in params:
            raise TypedCommandError(f"`/{command.qualified_name}` has no `{name}` option. It takes: {', '.join(params) or 'none'}.")
    for name, param in params.items():
        if name not in raw:
            if param.required:
                raise TypedCommandError(f"`{name}` is required.")
            continue
        text, kind = raw[name], param.type
        option: dict[str, Any] = {"name": name, "type": kind.value}
        if param.choices:
            choice = next((c for c in param.choices if str(c.value).lower() == text.lower() or c.name.lower() == text.lower()), None)
            if choice is None:
                raise TypedCommandError(f"`{name}` must be one of: {', '.join(str(c.value) for c in param.choices)}.")
            option["value"] = choice.value
        elif kind is AppCommandOptionType.user:
            target = guild.get_member(_snowflake(text))
            if target is None:
                raise TypedCommandError(f"No member {text} in this server.")
            option["value"] = str(target.id)
            resolved.setdefault("users", {})[str(target.id)] = _user_json(target)
            resolved.setdefault("members", {})[str(target.id)] = {k: v for k, v in _member_json(target, channel).items() if k != "user"}
        elif kind is AppCommandOptionType.role:
            role = guild.get_role(_snowflake(text))
            if role is None:
                raise TypedCommandError(f"No role {text} in this server.")
            option["value"] = str(role.id)
            resolved.setdefault("roles", {})[str(role.id)] = _role_json(role)
        elif kind is AppCommandOptionType.channel:
            target = guild.get_channel_or_thread(_snowflake(text))
            if target is None:
                raise TypedCommandError(f"No channel {text} in this server.")
            option["value"] = str(target.id)
            resolved.setdefault("channels", {})[str(target.id)] = _channel_json(target, user)
        elif kind is AppCommandOptionType.mentionable:
            ident = _snowflake(text)
            target = guild.get_member(ident) or guild.get_role(ident)
            if target is None:
                raise TypedCommandError(f"No member or role {text} in this server.")
            option["value"] = str(target.id)
            if isinstance(target, discord.Role):
                resolved.setdefault("roles", {})[str(target.id)] = _role_json(target)
            else:
                resolved.setdefault("users", {})[str(target.id)] = _user_json(target)
                resolved.setdefault("members", {})[str(target.id)] = {k: v for k, v in _member_json(target, channel).items() if k != "user"}
        elif kind is AppCommandOptionType.integer:
            try:
                option["value"] = int(text)
            except ValueError as exc:
                raise TypedCommandError(f"`{name}` must be a whole number.") from exc
        elif kind is AppCommandOptionType.number:
            try:
                option["value"] = float(text)
            except ValueError as exc:
                raise TypedCommandError(f"`{name}` must be a number.") from exc
        elif kind is AppCommandOptionType.boolean:
            option["value"] = text.lower() in ("true", "yes", "on", "1")
        elif kind is AppCommandOptionType.attachment:
            raise TypedCommandError("Attachments can't be typed.")
        else:
            option["value"] = text
        options.append(option)
    return options, resolved


def build_payload(bot: Any, message: discord.Message, command: app_commands.Command, options: list[dict[str, Any]],
                  resolved: dict[str, Any], user: discord.Member) -> dict[str, Any]:
    """An INTERACTION_CREATE payload for the command, from the message."""
    guild, channel = message.guild, message.channel
    data: dict[str, Any] = {"id": "0", "name": command.root_parent.name if command.root_parent else command.name, "type": 1,
                            "resolved": resolved}
    nested: list[dict[str, Any]] = options
    if command.parent is not None:  # a subcommand, maybe inside a subcommand group
        nested = [{"name": command.name, "type": 1, "options": nested}]
        if command.parent.parent is not None:
            nested = [{"name": command.parent.name, "type": 2, "options": nested}]
    data["options"] = nested
    return {
        "id": str(discord.utils.time_snowflake(discord.utils.utcnow())), "application_id": str(bot.application_id or bot.user.id),
        "type": 2, "token": "typed-command", "version": 1, "data": data,
        "guild_id": str(guild.id), "channel_id": str(channel.id), "channel": {"id": str(channel.id), "type": channel.type.value},
        "member": _member_json(user, channel), "app_permissions": str(channel.permissions_for(guild.me).value),
        "locale": "en-US", "guild_locale": "en-US", "entitlements": [], "authorizing_integration_owners": {"0": str(guild.id)},
        "context": 0, "attachment_size_limit": 10 * 1024 * 1024,
    }


# ---------- replies go to the channel ----------

def _label(ephemeral: bool) -> str:
    return "-# 🧪 typed command reply" + (" (private: only the person who ran it would see this)" if ephemeral else "")


def _send_kwargs(content: Any, kwargs: dict[str, Any], ephemeral: bool) -> dict[str, Any]:
    text = _label(ephemeral) + (f"\n{content}" if content else "")
    out: dict[str, Any] = {"content": text[:2000], "allowed_mentions": discord.AllowedMentions.none()}
    for key in ("embed", "embeds", "file", "files", "view"):
        value = kwargs.get(key)
        if value not in (None, discord.utils.MISSING):
            out[key] = value
    return out


class TypedResponse:
    """Stands in for InteractionResponse: posts in the channel instead."""

    def __init__(self, interaction: "TypedInteraction") -> None:
        self._parent = interaction
        self._done = False
        self.type = None

    def is_done(self) -> bool:
        return self._done

    async def send_message(self, content: Any = None, *, ephemeral: bool = False, **kwargs: Any) -> None:
        self._done = True
        self.type = discord.InteractionResponseType.channel_message
        message = await self._parent.channel.send(**_send_kwargs(content, kwargs, ephemeral))
        self._parent._typed_original = message
        delete_after = kwargs.get("delete_after")
        if delete_after:
            await message.delete(delay=delete_after)

    async def defer(self, *, ephemeral: bool = False, thinking: bool = False) -> None:
        self._done = True
        self.type = discord.InteractionResponseType.deferred_channel_message
        self._parent._typed_ephemeral = ephemeral

    async def edit_message(self, **kwargs: Any) -> None:
        self._done = True
        await self._parent.edit_original_response(**kwargs)

    async def send_modal(self, modal: discord.ui.Modal) -> None:
        self._done = True
        await self._parent.channel.send(f"{_label(False)}\nThis command opens a form (\"{modal.title}\"), which a typed command can't fill in.",
                                        allowed_mentions=discord.AllowedMentions.none())

    async def pong(self) -> None:
        self._done = True

    async def autocomplete(self, choices: Any) -> None:
        self._done = True


class TypedFollowup:
    def __init__(self, interaction: "TypedInteraction") -> None:
        self._parent = interaction

    async def send(self, content: Any = None, *, ephemeral: bool = False, wait: bool = False, **kwargs: Any) -> discord.Message:
        message = await self._parent.channel.send(**_send_kwargs(content, kwargs, ephemeral or self._parent._typed_ephemeral))
        if self._parent._typed_original is None:
            self._parent._typed_original = message
        return message


class TypedInteraction(discord.Interaction):
    __slots__ = ("_typed_original", "_typed_ephemeral")

    def __init__(self, *, data: dict[str, Any], state: Any) -> None:
        super().__init__(data=data, state=state)
        self._typed_original: discord.Message | None = None
        self._typed_ephemeral = False
        self._cs_response = TypedResponse(self)
        self._cs_followup = TypedFollowup(self)

    def is_expired(self) -> bool:
        return False

    async def original_response(self) -> discord.Message:  # type: ignore[override]
        if self._typed_original is None:
            raise discord.NotFound(_FakeResponse(), "There is no reply yet.")
        return self._typed_original

    async def edit_original_response(self, *, content: Any = discord.utils.MISSING, **kwargs: Any) -> discord.Message:  # type: ignore[override]
        if self._typed_original is None:
            message = await self.channel.send(**_send_kwargs(None if content is discord.utils.MISSING else content, kwargs, self._typed_ephemeral))
            self._typed_original = message
            return message
        edit: dict[str, Any] = {k: v for k, v in kwargs.items() if k in ("embed", "embeds", "view", "attachments") and v is not discord.utils.MISSING}
        if content is not discord.utils.MISSING:
            edit["content"] = (_label(self._typed_ephemeral) + (f"\n{content}" if content else ""))[:2000]
        return await self._typed_original.edit(**edit)

    async def delete_original_response(self) -> None:  # type: ignore[override]
        if self._typed_original is not None:
            await self._typed_original.delete()


class _FakeResponse:
    status = 404
    reason = "Not Found"


# ---------- running one ----------

async def run(bot: Any, message: discord.Message) -> bool:
    """Run a typed command from a test bot's message. True when the message was one."""
    content = message.content.strip()
    if message.guild is None or not content.lower().startswith(PREFIX) or not enabled_for(message.author):
        return False
    try:
        words = content[len(PREFIX):].split()
        command, used = find_command(bot.tree, message.guild, words)
        rest = content[len(PREFIX):].strip().split(None, used)
        option_text = rest[used] if len(rest) > used else ""
        raw = split_options(option_text, [p.display_name for p in command.parameters])
        user = message.guild.get_member(message.author.id)
        if "as" in raw:
            user = message.guild.get_member(_snowflake(raw["as"]))
            if user is None:
                raise TypedCommandError(f"No member {raw['as']} in this server.")
        if user is None:
            raise TypedCommandError("I can't find you in this server's member list.")
        options, resolved = build_options(command, raw, message.guild, user, message.channel)
        payload = build_payload(bot, message, command, options, resolved, user)
    except TypedCommandError as exc:
        await message.reply(f"-# 🧪 typed command\n{exc}", mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        return True
    interaction = TypedInteraction(data=payload, state=bot._connection)
    LOGGER.info("Typed command from test bot %s in guild %s: /%s as %s", message.author.id, message.guild.id, command.qualified_name, user.id)
    bot.dispatch("interaction", interaction)
    started = time.monotonic()
    try:
        await bot.tree._call(interaction)
    except app_commands.AppCommandError as exc:
        await bot.tree._dispatch_error(interaction, exc)
    LOGGER.debug("Typed command /%s took %.2fs", command.qualified_name, time.monotonic() - started)
    return True
