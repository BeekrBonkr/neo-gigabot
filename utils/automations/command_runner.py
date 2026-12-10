"""Running one of the bot's slash commands from an automation's "Run a command"
step.

There is no real interaction: the command gets a stand-in with the same
shape. Its user is the person who last saved the automation, with their
permissions in the channel the command runs in (and the bot's own for the
bot), so the command's own checks, role hierarchy rules and transformers
apply exactly as if they had typed it there. The server's blocked commands
and switched-off modules apply too.

What the command answers is caught and sent where the step says (the
channel the trigger happened in, a chosen channel, a DM to the member, or
nowhere). A private answer (ephemeral: normally only whoever ran the command
sees it) is never posted in the channel the trigger happened in: unless the
author chose a DM or a channel, it is held back and the run log says so. Things only a person could do fail at once with a clear reason
instead of waiting: a form (modal) ends the run, and buttons or menus that
wait for someone are left off the message and stopped. Nothing runs longer
than RUN_TIMEOUT seconds.

The command is called directly, not through the command tree, so it never
sets off "A command was used" or "A command is about to run" (no loops).
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

import discord
from discord import app_commands

from utils.automations.access import label as permission_label

RUN_TIMEOUT = 60
PRIVATE_HELD = ("Its reply was private, so it wasn't posted in the channel it happened in. "
                "To get it, send the reply by DM or to a channel you choose.")
_KEEP = ("content", "embed", "embeds", "file", "files", "view", "allowed_mentions", "suppress_embeds", "silent")
_EDIT_KEEP = ("content", "embed", "embeds", "view", "allowed_mentions", "attachments", "suppress")


class Unattended(Exception):
    """The command needs a person (a form to fill in)."""


class CommandFailed(Exception):
    """The command could not run or said no; the message is for the run log."""


def _text(kwargs: dict[str, Any]) -> str:
    parts = [str(kwargs.get("content") or "")]
    for embed in ([kwargs["embed"]] if kwargs.get("embed") else []) + list(kwargs.get("embeds") or []):
        parts += [embed.title or "", embed.description or ""]
    return " ".join(p.strip() for p in parts if p and p.strip())[:300]


def _is_refusal(kwargs: dict[str, Any], ephemeral: bool) -> bool:
    """An answer that means "no": a red error embed, or an orange warning only the person sees."""
    for embed in ([kwargs["embed"]] if kwargs.get("embed") else []) + list(kwargs.get("embeds") or []):
        color = getattr(embed, "color", None)
        if color == discord.Color.red() or (ephemeral and color == discord.Color.orange()):
            return True
    return False


class _Stub:
    """What original_response() gives when nothing was posted (the reply went nowhere)."""

    id = 0

    def __init__(self, run: "CommandRun") -> None:
        self._run = run

    async def edit(self, **kwargs: Any) -> Any:
        return await self._run.edit(kwargs)

    async def delete(self, **kwargs: Any) -> None:
        return None


class CommandRun:
    """Catches what a command answers and sends it on with `deliver`."""

    def __init__(self, deliver: Callable[[dict[str, Any]], Awaitable[Any]], *, private_ok: bool = True, ping_users: list | None = None) -> None:
        self.deliver = deliver
        self.ping_users = ping_users  # None: any user mention; else only these people can be pinged by the answer
        self.private_ok = private_ok  # False: the reply goes "here", where a private answer must never land
        self.private_defer = False  # the command deferred privately, so its first answer is private too
        self.message: Any = None
        self.replies: list[str] = []
        self.refusal: str | None = None
        self.notes: list[str] = []

    def _clean(self, kwargs: dict[str, Any], keep: tuple[str, ...]) -> dict[str, Any]:
        payload = {k: v for k, v in kwargs.items() if k in keep and v is not None}
        view = payload.pop("view", None)
        if view is not None:
            if view.timeout is None and view.is_persistent():
                payload["view"] = view  # buttons meant for everyone, for as long as the message exists
            else:
                view.stop()  # nobody would be there to press them: leave them off, and don't let the command wait
                if "Its buttons were left off: nobody would be there to press them." not in self.notes:
                    self.notes.append("Its buttons were left off: nobody would be there to press them.")
        if self.ping_users is not None:
            # From an automation: only the event's member and people named in the command's own options
            # can be pinged, never someone typed into the text (hardening, 2026-12-08).
            payload["allowed_mentions"] = discord.AllowedMentions(everyone=False, roles=False, users=self.ping_users or False)
        else:
            payload.setdefault("allowed_mentions", discord.AllowedMentions(everyone=False, roles=False, users=True))
        return payload

    async def reply(self, kwargs: dict[str, Any]) -> Any:
        ephemeral = bool(kwargs.get("ephemeral")) or self.private_defer
        self.private_defer = False  # only the answer that ends the "thinking…" inherits it; follow-ups say for themselves
        if _is_refusal(kwargs, ephemeral):
            self.refusal = self.refusal or _text(kwargs) or "it refused"
            return _Stub(self)
        if ephemeral and not self.private_ok:
            self.replies.append("(a private reply, held back)")
            if PRIVATE_HELD not in self.notes:
                self.notes.append(PRIVATE_HELD)
            return _Stub(self)
        self.replies.append(_text(kwargs) or "(a reply)")
        sent = await self.deliver(self._clean(kwargs, _KEEP))
        if self.message is None and sent is not None:
            self.message = sent
        return sent if sent is not None else _Stub(self)

    async def edit(self, kwargs: dict[str, Any]) -> Any:
        if _is_refusal(kwargs, True):
            self.refusal = self.refusal or _text(kwargs) or "it refused"
            return self.message or _Stub(self)
        if self.message is None:
            return await self.reply(kwargs)  # the first answer after "thinking…"
        self.replies.append(_text(kwargs) or "(an edit)")
        return await self.message.edit(**self._clean(kwargs, _EDIT_KEEP))


class _Response:
    def __init__(self, run: CommandRun) -> None:
        self._run, self._done = run, False

    def is_done(self) -> bool:
        return self._done

    async def send_message(self, content: Any = None, **kwargs: Any) -> None:
        self._done = True
        await self._run.reply({"content": content, **kwargs})

    async def defer(self, **kwargs: Any) -> None:
        self._done = True
        if kwargs.get("ephemeral"):
            self._run.private_defer = True

    async def edit_message(self, **kwargs: Any) -> None:
        self._done = True
        await self._run.edit(kwargs)

    async def send_modal(self, modal: Any) -> None:
        raise Unattended("It opens a form for a person to fill in, and an automation has nobody to fill it in.")

    async def autocomplete(self, choices: Any) -> None:
        return None

    async def pong(self) -> None:
        self._done = True


# While an automation runs a command: may it send this server's member a DM?
# Set by the executor so a command's own notices (/warn's "You Were Warned")
# count toward the automation DM caps (audit 5, F-214). None outside a run.
DM_GATE: ContextVar[Callable[[int], bool] | None] = ContextVar("automation_dm_gate", default=None)


def dm_allowed(guild_id: int) -> bool:
    gate = DM_GATE.get()
    return True if gate is None else bool(gate(int(guild_id)))


class _Followup:
    def __init__(self, run: CommandRun) -> None:
        self._run = run

    async def send(self, content: Any = None, **kwargs: Any) -> Any:
        return await self._run.reply({"content": content, **kwargs})


class RunInteraction:
    """A stand-in for discord.Interaction, as the bot's commands use it."""

    type = discord.InteractionType.application_command

    def __init__(self, bot: Any, command: Any, guild: Any, user: Any, channel: Any, namespace: Any, run: CommandRun,
                 *, automation_id: int = 0) -> None:
        self.client = bot
        self.command = command
        self.guild, self.guild_id = guild, guild.id
        self.user = user
        self.channel, self.channel_id = channel, channel.id
        self.namespace = namespace
        self.data = {"type": 1, "name": command.name, "options": []}
        self.extras: dict[str, Any] = {"automation_run": automation_id or True}
        self.command_failed = False
        self.message = None
        self.locale = self.guild_locale = discord.Locale.american_english
        self.id, self.token = 0, ""
        self.created_at = datetime.now(timezone.utc)
        self.permissions = channel.permissions_for(user)
        self.app_permissions = channel.permissions_for(guild.me) if guild.me is not None else discord.Permissions.none()
        self.context = app_commands.AppCommandContext(guild=True)
        self.response = _Response(run)
        self.followup = _Followup(run)
        self._run = run

    def is_guild_integration(self) -> bool:
        return True

    def is_user_integration(self) -> bool:
        return False

    def is_expired(self) -> bool:
        return False

    async def original_response(self) -> Any:
        return self._run.message or _Stub(self._run)

    async def edit_original_response(self, **kwargs: Any) -> Any:
        return await self._run.edit(kwargs)

    async def delete_original_response(self) -> None:
        if self._run.message is not None:
            await self._run.message.delete()


def _failure(name: str, user: Any, channel: Any, error: BaseException, timeout: float) -> str:
    who = getattr(user, "display_name", "whoever saved it")
    where = f"#{getattr(channel, 'name', channel.id)}"
    if isinstance(error, asyncio.TimeoutError):
        return f"/{name} didn't finish within {int(timeout)} seconds, so the automation stopped waiting for it."
    if isinstance(error, Unattended):
        return f"/{name} can't run from an automation: {error}"
    if isinstance(error, app_commands.BotMissingPermissions):
        return f"The bot is missing {', '.join(map(permission_label, error.missing_permissions))} in {where} for /{name}."
    if isinstance(error, app_commands.MissingPermissions):
        return f"{who}, who saved this automation, is missing {', '.join(map(permission_label, error.missing_permissions))} in {where} for /{name}."
    if isinstance(error, app_commands.CommandOnCooldown):
        return f"/{name} is on cooldown for {who} (try again in {error.retry_after:.0f}s)."
    if isinstance(error, app_commands.TransformerError):
        return f"/{name} doesn't take the value {str(error.value)[:60]!r}."
    if isinstance(error, app_commands.CheckFailure):
        return f"/{name} refused to run here for {who}."
    if isinstance(error, app_commands.CommandInvokeError):
        original = error.original
        if isinstance(original, Unattended):
            return f"/{name} can't run from an automation: {original}"
        return f"/{name} broke ({type(original).__name__})."
    return f"/{name} couldn't run ({type(error).__name__})."


async def run(bot: Any, command: Any, guild: Any, user: Any, channel: Any, values: dict[str, Any],
              deliver: Callable[[dict[str, Any]], Awaitable[Any]], *, automation_id: int = 0, timeout: float | None = None,
              private_ok: bool = True, ping_users: list | None = None) -> CommandRun:
    """Run `command` as `user` in `channel` with option `values` (already
    turned into what the command expects). Returns what it answered; raises
    CommandFailed with a reason for the run log. With private_ok False (the
    reply goes to the channel it happened in) private answers are held back."""
    name = command.qualified_name
    timeout = RUN_TIMEOUT if timeout is None else timeout
    outcome = CommandRun(deliver, private_ok=private_ok, ping_users=ping_users)
    interaction = RunInteraction(bot, command, guild, user, channel, SimpleNamespace(**values), outcome, automation_id=automation_id)
    gate = getattr(bot, "command_gate", None)
    if gate is not None and not await gate(interaction, name):
        raise CommandFailed(f"/{name} is switched off in this server: {outcome.refusal or 'blocked or its module is off'}.")
    try:
        await asyncio.wait_for(command._invoke_with_namespace(interaction, interaction.namespace), timeout=timeout)
    except (asyncio.TimeoutError, Unattended, app_commands.AppCommandError) as exc:
        raise CommandFailed(_failure(name, user, channel, exc, timeout)) from exc
    if outcome.refusal:
        raise CommandFailed(f"/{name} said no: {outcome.refusal}")
    return outcome
