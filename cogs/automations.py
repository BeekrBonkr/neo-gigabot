"""Automations in Discord: the listeners that turn Discord events into
automation events, the executor that carries steps out, and /automation.

Building happens on the website; Discord gets listing, switching on and off,
the run log and a test run. The engine itself is in utils/automations/.
"""

from __future__ import annotations

import asyncio
import heapq
import logging
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils import content_filter
from utils import tiers
from utils.automations import builtins, access, model, store, templates
from utils.automations import commands as command_catalog
from utils.automations import hooks
from utils.automations.engine import Engine, Event, StepError, link_facts
from utils.automations.variables import ago, render
from utils.modules import module_enabled
from utils.settings import get_guild_settings, get_logging_channel_id, get_mod_log_channel_id, update_guild_settings
from utils.website import site_link
from utils.test_bots import is_bot

LOGGER = logging.getLogger(__name__)
MODULE = "automations"
# How long a change the bot made itself (a role it gave) is remembered, so the
# Discord event it causes doesn't start automations again.
OWN_ACTION_SECONDS = 15
# How long the schedule loop waits for this minute's runs before moving on (they keep going).
SCHEDULE_WAIT_SECONDS = 20
STATUS_ICONS = {"ok": "✅", "failed": "❌", "skipped": "⏭️", "paused": "⏸️", "stopped": "🛑"}


def _saved_this(automation: dict[str, Any]) -> str:
    """Who a run acts as, in run log wording: a module's nodes are never an automation (audit 4 UX-77)."""
    return "published the module's nodes" if builtins.customizes(automation) else "saved this automation"


def _plain(name: str) -> str:
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(name)))


# Undoes discord.utils.escape_markdown (and, for names, escape_mentions) on a
# value: fields that are not messages (a nickname, a thread or channel name, a
# command's argument) show Markdown as typed, so the backslashes would show.
_MARKDOWN_ESCAPED = re.compile(r"\\([_\\~|*`>#\-\[\]()])")


def _unescape(value: Any, *, mentions: bool) -> str:
    text = _MARKDOWN_ESCAPED.sub(r"\1", str(value))
    return text.replace("@\u200b", "@") if mentions else text


def unescaped_text(text: Any, *, mentions: bool = True) -> Any:
    """`text` (engine.Text), filling in values without the Markdown escaping
    meant for messages (audit UX-49). Only values change, never the template."""
    values = getattr(text, "values", None)
    if values is None:
        return text
    plain = {key: _unescape(value, mentions=mentions) if isinstance(value, str) else value for key, value in values.items()}
    return lambda template: render(template or "", plain, rng=text.rng)


def member_facts(member: Any, now: datetime) -> tuple[dict[str, Any], dict[str, Any]]:
    """(facts, variables) for a member."""
    created, joined = getattr(member, "created_at", None), getattr(member, "joined_at", None)
    facts = {
        "member_id": member.id,
        "member_role_ids": [role.id for role in getattr(member, "roles", [])],
        "member_created_at": created, "member_joined_at": joined,
        "member_bot": bool(getattr(member, "bot", False)),
        "member_boosting": getattr(member, "premium_since", None) is not None,
    }
    avatar = getattr(member, "display_avatar", None)
    values = {
        "mention": member.mention, "member": member.mention, "member.mention": member.mention,
        "member.name": _plain(getattr(member, "display_name", member.name)), "name": _plain(getattr(member, "display_name", member.name)),
        "member.username": _plain(member.name), "user": _plain(member.name), "member.id": str(member.id),
        "member.avatar": getattr(avatar, "url", "") if avatar else "",
        "member.created_ago": ago((now - created).total_seconds()) if created else "",
        "member.joined_ago": ago((now - joined).total_seconds()) if joined else "",
    }
    return facts, values


def channel_facts(channel: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    if channel is None:
        return {}, {}
    parent = getattr(channel, "parent", None)  # a thread's channel
    category = getattr(parent or channel, "category_id", None)
    return (
        {"channel_id": channel.id, "category_id": category, "parent_id": getattr(parent, "id", None)},
        {"channel": getattr(channel, "mention", f"<#{channel.id}>"), "channel.name": _plain(getattr(channel, "name", "")), "channel.id": str(channel.id)},
    )


def guild_values(guild: Any, now: datetime) -> dict[str, Any]:
    count = f"{getattr(guild, 'member_count', 0) or 0:,}"
    return {"server": _plain(guild.name), "server.name": _plain(guild.name), "server.id": str(guild.id), "count": count,
            "server.members": count, "time": f"<t:{int(now.timestamp())}:t>", "date": now.strftime("%Y-%m-%d")}


def build_event(kind: str, guild: Any, *, member: Any = None, channel: Any = None, message: Any = None, content: str | None = None,
                emoji: str | None = None, role: Any = None, message_id: int | None = None, by_bot: bool = False,
                extra_values: dict[str, Any] | None = None, now: datetime | None = None) -> Event:
    now = now or datetime.now(timezone.utc)
    facts: dict[str, Any] = {}
    values = guild_values(guild, now)
    objects: dict[str, Any] = {"guild": guild}
    if member is not None:
        member_f, member_v = member_facts(member, now)
        facts.update(member_f)
        values.update(member_v)
        objects["member"] = member
    if channel is not None:
        channel_f, channel_v = channel_facts(channel)
        facts.update(channel_f)
        values.update(channel_v)
        objects["channel"] = channel
    if message is not None or message_id is not None:
        text = content if content is not None else (getattr(message, "content", "") or "")
        mid = getattr(message, "id", None) or message_id
        attachments = len(getattr(message, "attachments", []) or [])
        facts.update({"content": text, "message_id": mid, "has_attachment": attachments > 0, **link_facts(text)})
        # What members wrote never pings anyone, whatever the step allows (audit F-73).
        values.update({"message.content": discord.utils.escape_mentions(text), "message.id": str(mid), "message.attachments": str(attachments),
                       "message.link": f"https://discord.com/channels/{guild.id}/{getattr(channel, 'id', 0)}/{mid}"})
        objects["message"] = message
        objects["message_id"] = mid
    if emoji is not None:
        facts["emoji"] = emoji
        values["emoji"] = emoji
    if role is not None:
        facts["role_id"] = role.id
        values.update({"role": _plain(role.name), "role.name": _plain(role.name), "role.id": str(role.id)})
        objects["role"] = role
    values.update(extra_values or {})
    who = getattr(member, "display_name", None) or getattr(member, "name", None)
    summary = model.TRIGGERS.get(kind, {}).get("phrase", kind) + (f": {who}" if who else "")
    if channel is not None and getattr(channel, "name", None):
        summary += f" in #{channel.name}"
    if role is not None:
        summary += f" ({role.name})"
    return Event(guild_id=guild.id, type=kind, facts=facts, values=values, objects=objects, by_bot=by_bot, summary=summary[:300])


def sample_event(automation: dict[str, Any], guild: Any, member: Any, channel: Any, storage_path: Any = None) -> Event:
    """An event as if `member` had just set the trigger off in `channel`."""
    trigger = automation["rule"]["trigger"]
    provides = model.provides(trigger["type"])
    role = None
    if "role" in provides:
        wanted = trigger["options"].get("roles") or []
        role = guild.get_role(int(wanted[0])) if wanted else None
        role = role or getattr(member, "top_role", None)
    sample_text = trigger["options"].get("text") if trigger["options"].get("match") != "regex" else ""
    event = build_event(
        trigger["type"], guild, member=member if "member" in provides else None, channel=channel if "channel" in provides or "message" in provides else None,
        message=None, message_id=getattr(channel, "last_message_id", None) or 0 if "message" in provides else None,
        content=(sample_text or "This is a test message.") if "message" in provides else None,
        emoji=trigger["options"].get("emoji") or "⭐" if "emoji" in provides else None, role=role,
    )
    event.objects["message_id"] = None  # a test never acts on someone's real message
    if trigger["type"].startswith("tag_"):
        from utils import tags as tag_store

        picked = (trigger["options"].get("tags") or [None])[0]
        found = None
        if storage_path is not None:
            found = tag_store.get_tag(storage_path, guild.id, picked) if picked else next(iter(tag_store.list_tags(storage_path, guild.id)), None)
        tag = found or {"name": picked or "rules", "content": "Read the rules first.", "uses": 0}
        event.values.update(hooks.tag_values(tag))
        event.facts["tag_name"] = tag["name"]
    if trigger["type"].startswith("form_"):
        event.values.update(sample_form_values(trigger, guild, member, storage_path, event))
    if trigger["type"].startswith("command_"):
        facts, values = command_catalog.sample_context(trigger["options"].get("command") or "", trigger["options"].get("result"),
                                                       before=trigger["type"] == "command_before")
        event.facts.update(facts)
        event.values.update(values)
        event.values.setdefault("command.where", "any channel")
    event.summary = f"Test by {getattr(member, 'display_name', member)}"
    return event


def sample_form_values(trigger: dict[str, Any], guild: Any, member: Any, storage_path: Any, event: Event) -> dict[str, str]:
    """A test run of a form event: the picked form (or the server's first) and made-up answers.
    The response is never a real one, so Approve / deny and Post the answers only say what they would do."""
    from utils import forms as form_store

    picked = str(trigger["options"].get("form") or "").strip()
    form = None
    if storage_path is not None:
        listed = form_store.list_forms(storage_path, guild.id)
        form = next((f for f in listed if (str(f["id"]) == picked if picked.isdigit() else f["title"].strip().lower() == picked.lower())), None) \
            if picked else next(iter(listed), None)
    form = form or {"id": 0, "title": picked or "Staff application", "items": [], "options": {}}
    samples = {"number": 5, "scale": 3, "date": "2026-12-24", "member": getattr(member, "id", ""), "role": getattr(getattr(member, "top_role", None), "id", ""),
               "channel": getattr(event.objects.get("channel"), "id", "")}
    answers = []
    for item in form_store.questions(form.get("items") or []):
        value = samples.get(item["kind"], (item.get("options") or ["An answer"])[0])
        shown = getattr(member, "display_name", "") if item["kind"] == "member" else str(value)
        answers.append({"id": item["id"], "kind": item["kind"], "question": item["text"], "answer": shown, "value": value})
    response = {"id": 0, "number": 1, "status": "pending", "user_id": getattr(member, "id", 0), "user_name": getattr(member, "display_name", "")}
    values, facts = hooks.form_context(form, answers, response if trigger["type"] != "form_before" else None)
    facts.pop("response_id", None)  # a made-up response: nothing may decide or post it
    facts["form_outcome"], facts["form_state"] = "approved", {"form_ticket": "solved", "form_open_changed": "opened"}.get(trigger["type"], "")
    event.facts.update(facts)
    values.update({"response.outcome": "approved", "ticket.state": "solved", "form.state": "opened"})
    return values


FORM_STEPS = ("decide_response", "set_form_open", "post_form_button", "post_answers")

BUTTON_STYLES = {"primary": discord.ButtonStyle.primary, "secondary": discord.ButtonStyle.secondary,
                 "success": discord.ButtonStyle.success, "danger": discord.ButtonStyle.danger}


class AutomationButton(discord.ui.DynamicItem[discord.ui.Button], template=r"gauto:(?P<automation_id>\d+)"):
    """A button an automation posted. It carries the automation's ID, so it
    keeps working after a restart and for as long as the automation exists."""

    def __init__(self, automation_id: int, options: dict[str, Any] | None = None) -> None:
        options = options or {}
        super().__init__(discord.ui.Button(label=(options.get("label") or "Press me")[:80], emoji=options.get("button_emoji") or None,
                                           style=BUTTON_STYLES.get(options.get("style"), discord.ButtonStyle.primary),
                                           custom_id=f"gauto:{automation_id}"))
        self.automation_id = automation_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]) -> "AutomationButton":
        return cls(int(match["automation_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("Automations")
        if cog is not None:
            await cog.pressed(interaction, self.automation_id)


def button_message(automation: dict[str, Any], guild: Any) -> tuple[str | None, discord.ui.View]:
    """What the bot posts for a button automation: its text and the button."""
    options = automation["rule"]["trigger"]["options"]
    view = discord.ui.View(timeout=None)
    view.add_item(AutomationButton(automation["id"], options))
    from utils.automations.variables import render  # the server's name and count can go in the text

    text = render(options.get("message") or "", guild_values(guild, datetime.now(timezone.utc)))
    return text[:2000] or None, view


async def post_button(automation: dict[str, Any], guild: Any, channel: Any, editor: Any = None, storage_path: Any = None) -> Any:
    """Post the button in `channel`. `editor` (whoever asked) has to be able
    to post there themselves (audit F-74)."""
    if editor is not None and guild.owner_id != editor.id and not editor.guild_permissions.administrator:
        missing = access.missing_in_channel(channel, editor, ("send_messages",))
        if missing:
            raise StepError(f"You need {', '.join(missing)} in #{channel.name} to post the button there.")
        # Anyone may press it, and it runs with the publisher's rights, so whoever
        # posts it must be able to do what it does themselves (audit F-85, audit 3 F-117).
        problems = access.editor_problems(guild, editor, automation["rule"], storage_path)
        if problems:
            raise StepError(f"You can't post this button: {problems[0]}")
    permissions = channel.permissions_for(guild.me) if guild.me else discord.Permissions.none()
    if not (permissions.view_channel and permissions.send_messages):
        raise StepError(f"The bot can't post in #{channel.name}.")
    content, view = button_message(automation, guild)
    try:
        return await channel.send(content=content, view=view, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as exc:
        raise StepError(f"Discord refused: {exc.text or exc.status}") from exc


class DiscordExecutor:
    """Carries steps out in Discord, describes them for dry runs, and checks
    the permissions of whoever saved the automation (utils/automations/engine.py Executor)."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._renames: dict[int, list[float]] = {}
        self._told_missing: dict[int, float] = {}  # automation id -> when the log channel last heard it lacks a permission
        self._own: dict[tuple, float] = {}
        self._made: dict[tuple[int, str], deque] = {}  # (server, "created" or "deleted") -> when, for the per-server caps
        self._cap_told: dict[tuple[int, str], float] = {}  # (server, cap) -> when the log channel last heard it was reached

    def _under_cap(self, guild_id: int, what: str, limit: int, window: float = 600, weight: int = 1) -> bool:
        """Count `weight` more of something this server's automations did (a channel made, a member
        kicked, messages purged); False, counting nothing, when that would go over the cap."""
        now = time.monotonic()
        stamps = self._made.setdefault((guild_id, what), deque())
        while stamps and stamps[0] <= now - window:
            stamps.popleft()
        if len(stamps) + weight > limit:
            return False
        stamps.extend([now] * weight)
        return True

    MASS = {"kicked": ("kicks_per_10_minutes_guild", "kicked {n} members"),
            "timed_out": ("timeouts_per_10_minutes_guild", "timed out {n} members"),
            "role_removed": ("roles_removed_per_10_minutes_guild", "took a role from members {n} times"),
            "purged": ("messages_purged_per_10_minutes_guild", "cleared {n} messages")}

    MASS_COMMANDS = {"kick": "kicked", "mute": "timed_out"}
    _bot_dms: deque = deque()  # every server's automation DMs, for the bot-wide cap

    def _dm_budget(self, guild_id: int) -> str | None:
        """Count one DM from this server's automations: None when it may go out, "server" or "bot"
        for the cap that stops it (hardening, 2026-12-08). Discord flags bots that send many
        unsolicited DMs, which would hurt the bot in every server."""
        now, bot_dms = time.monotonic(), DiscordExecutor._bot_dms
        while bot_dms and bot_dms[0] <= now - 60:
            bot_dms.popleft()
        if len(bot_dms) >= model.LIMITS["dms_per_minute_bot"]:
            return "bot"
        if not self._under_cap(guild_id, "dm", model.LIMITS["dms_per_minute_guild"], window=60):
            return "server"
        bot_dms.append(now)
        return None

    def _dm_or_stop(self, guild_id: int) -> None:
        over = self._dm_budget(guild_id)
        if over == "server":
            self._over_cap(guild_id, "dm", f"sent {model.LIMITS['dms_per_minute_guild']} DMs in a minute", "minute", 60)
        if over == "bot":
            raise StepError("Skipped: the bot is sending a lot of DMs right now. Try again in a minute.")

    def _dm_allowed(self, guild_id: int) -> bool:
        """Like _dm_or_stop for a DM that is a side effect (a command's own notice or
        reply): False instead of raising, so the command still does the rest (audit 5, F-214)."""
        try:
            self._dm_or_stop(guild_id)
        except StepError:
            return False
        return True

    def _mass_cap(self, guild_id: int, what: str, weight: int = 1) -> None:
        """Mass moderation caps (hardening, 2026-12-08), so a compromised or careless automation
        can't empty a server. Over a cap the block is skipped, the log channel hears of it once,
        and blocks act again when the window frees up: the automation stays on (owner, audit 5 F-208)."""
        key, said = self.MASS[what]
        limit = model.LIMITS[key]
        if not self._under_cap(guild_id, what, limit, weight=weight):
            self._over_cap(guild_id, what, said.format(n=limit), "10 minutes", 600)

    def _over_cap(self, guild_id: int, what: str, said: str, window_name: str, window: float) -> None:
        """Skip the block (StepError), telling the log channel once per window."""
        now = time.monotonic()
        key = (guild_id, what)
        if now - self._cap_told.get(key, -1e9) >= window:
            self._cap_told[key] = now
            text = (f"This server's automations {said}, which is the most for {window_name}. Until that frees up, blocks that would go "
                    "over it are skipped (each skip is in the automation's run log); the automations stay on. "
                    "If that many was not expected, check none of them is misfiring.")
            try:
                asyncio.get_running_loop().create_task(self._tell_log_channel(guild_id, "Automation Limit Reached", text))
            except RuntimeError:  # no event loop (a tool or a test without one)
                pass
        raise StepError(f"Skipped: this server's automations {said} in the last {window_name}, which is the most. "
                        "It acts again when that frees up.")

    async def _tell_log_channel(self, guild_id: int, title: str, text: str) -> None:
        guild = self.bot.get_guild(guild_id) if hasattr(self.bot, "get_guild") else None
        if guild is None:
            return
        channel_id = get_mod_log_channel_id(self.bot.storage_path, guild.id) or get_logging_channel_id(self.bot.storage_path, guild.id)
        channel = guild.get_channel(channel_id) if channel_id else None
        if channel is None:
            return
        try:
            await channel.send(embed=self.bot.embeds.warning_embed(title, text))
        except Exception:  # noqa: BLE001 - a notice that can't be posted changes nothing
            LOGGER.info("Could not tell the log channel of %s: %s", guild_id, title)

    def remember_own(self, *key: Any) -> None:
        now = time.monotonic()
        self._own[key] = now + OWN_ACTION_SECONDS
        if len(self._own) > 5000:
            self._own = {k: v for k, v in self._own.items() if v > now}

    def was_own(self, *key: Any) -> bool:
        return self._own.get(key, 0) > time.monotonic()

    def _ticket_renamer(self) -> Any:
        forms = self.bot.get_cog("Forms") if hasattr(self.bot, "get_cog") else None
        return getattr(getattr(forms, "service", None), "renamer", None)

    def _channel_edit_allowed(self, channel: Any) -> bool:
        """Discord allows two name or topic edits per channel per 10 minutes. One
        count is shared by renames, topic edits and the ticket status renames, so
        none of them waits out a 429 that holds up the server (audit 3 F-116)."""
        renamer = self._ticket_renamer()
        if renamer is not None:
            return renamer.wait_for(channel.id) <= 0
        recent = [t for t in self._renames.get(channel.id, []) if time.monotonic() - t < 600]
        self._renames[channel.id] = recent
        return len(recent) < 2

    def _count_channel_edit(self, channel: Any) -> None:
        renamer = self._ticket_renamer()
        if renamer is not None:
            from collections import deque

            renamer.renames.setdefault(channel.id, deque()).append(renamer.clock())
        else:
            self._renames.setdefault(channel.id, []).append(time.monotonic())

    async def restore_message(self, event: Event, channel_id: int | None, message_id: int) -> Any:
        """A message a run had before its Wait, fetched again; None if it is gone
        or can't be read (audit 3 F-125)."""
        guild = event.objects.get("guild") or self.bot.get_guild(event.guild_id)
        channel = None
        if channel_id is not None:
            channel = (guild.get_channel(channel_id) or guild.get_thread(channel_id)) if guild is not None else None
            if channel is None and hasattr(self.bot, "get_partial_messageable"):
                channel = self.bot.get_partial_messageable(channel_id)  # a DM the run sent
        if channel is None or not hasattr(channel, "fetch_message"):
            return None
        try:
            return await channel.fetch_message(message_id)
        except (discord.HTTPException, ValueError):
            return None

    def editor_problem(self, automation: dict[str, Any], event: Event) -> str | None:
        guild = event.objects.get("guild") or self.bot.get_guild(event.guild_id)
        if guild is None:
            return "The bot is not in this server any more."
        return access.runtime_problem(self.bot.storage_path, guild, automation)

    def event_unseen(self, automation: dict[str, Any], event: Event) -> str | None:
        """An automation acts with the rights of whoever saved it, so it skips
        events in channels that person can't see: otherwise it could copy a
        private channel's messages out, or act there (audit 3 F-114). The
        channel isn't named, since the run log is read by people who can't see it."""
        channel = event.objects.get("channel")
        guild = event.objects.get("guild") or self.bot.get_guild(event.guild_id)
        if channel is None or guild is None or not hasattr(channel, "permissions_for"):
            return None
        editor = guild.get_member(int(automation["updated_by"]))
        if editor is None or channel.permissions_for(editor).view_channel:
            return None
        return f"It happened in a channel the person who last {_saved_this(automation)} can't see, so it didn't run there."

    def facts_for(self, kind: str, value: Any) -> dict[str, Any]:
        """Facts about a member or channel wired into a condition or block."""
        if kind == "member" and hasattr(value, "roles"):
            return member_facts(value, datetime.now(timezone.utc))[0]
        if kind == "channel" and getattr(value, "id", None) is not None:
            return channel_facts(value)[0]
        return {}

    def _reachable(self, guild: Any, member: Any, automation: dict[str, Any]) -> None:
        """Blocks that act on a member (which may be wired in, so picked at run
        time) only reach someone below both the bot and whoever saved it."""
        if member is None or not hasattr(member, "top_role"):
            raise StepError("The member is no longer in the server.")
        if member.id == guild.owner_id:
            raise StepError(("Module nodes" if builtins.customizes(automation) else "Automations") + " don't act on the server owner this way.")
        if guild.me is not None and member.top_role >= guild.me.top_role and member.id != guild.me.id:
            raise StepError("The member's highest role is at or above the bot's.")
        saver = automation.get("updated_by")
        editor = guild.get_member(int(saver)) if saver else None
        if editor is not None and editor.id != guild.owner_id and member.id != editor.id and member.top_role >= editor.top_role:
            raise StepError(f"The member's highest role is at or above that of whoever {_saved_this(automation)}.")

    def wired_problem(self, step: dict[str, Any], event: Event, automation: dict[str, Any]) -> str | None:
        """Saving checks the roles and channels typed into a block; wired ones are
        only known as it runs, so the same checks happen here, for this block with
        its values filled in."""
        guild = event.objects.get("guild") or self.bot.get_guild(event.guild_id)
        editor = guild.get_member(int(automation["updated_by"])) if guild else None
        if guild is None or editor is None:
            return "The person who last saved it is no longer in the server."
        node = {"id": "w", "type": step["type"], "options": step["options"], **({"args": step["args"]} if "args" in step else {})}
        rule = {"v": 2, "trigger": automation["rule"].get("trigger", {}), "nodes": [node],
                "links": [{"from": "trigger", "port": "next", "to": "w", "toPort": "in"}]}
        problems = access.editor_problems(guild, editor, rule, self.bot.storage_path)
        return f"Not done: {problems[0]}" if problems else None

    def call_problem(self, caller: dict[str, Any], target: dict[str, Any], event: Event) -> str | None:
        """Call automation runs another automation with its own saver's rights, so
        whoever saved the caller must be allowed to save what it calls, for the
        event that started the chain (audit 3 F-113)."""
        guild = event.objects.get("guild") or self.bot.get_guild(event.guild_id)
        editor = guild.get_member(int(caller["updated_by"])) if guild else None
        if guild is None or editor is None:
            return "the person who last saved it is no longer in the server."
        problems = access.call_problems(guild, editor, target["rule"], event.type, self.bot.storage_path)
        return problems[0] if problems else None

    def info(self, kind: str, value: Any, event: Event) -> dict[str, Any]:
        """What an info node needs from storage or the bot: a member's warning
        count, what the music cog is playing."""
        if kind == "music":
            music = self.bot.get_cog("Music")
            reader = getattr(music, "automation_info", None)
            return reader(value) if reader is not None else {}
        if kind != "member":
            return {}
        from utils.warnings import count_warnings

        try:
            return {"warnings": float(count_warnings(self.bot.storage_path, event.guild_id, int(value.id)))}
        except Exception:  # noqa: BLE001 - a missing count is shown as 0
            return {}

    def find(self, kind: str, query: str, event: Event) -> Any:
        from utils.automations import sensing

        return sensing.find(kind, query, event.objects.get("guild") or self.bot.get_guild(event.guild_id))

    async def _tell_missing(self, automation: dict[str, Any], guild: Any, problem: str) -> None:
        """Once a day per automation, say in the log channel that a block failed
        for lack of a permission; the run log has every time."""
        if not automation.get("id"):
            return  # a dry run or a test
        now = time.monotonic()
        if now - self._told_missing.get(automation["id"], -1e9) < 86400:
            return
        self._told_missing[automation["id"]] = now
        channel_id = get_mod_log_channel_id(self.bot.storage_path, guild.id) or get_logging_channel_id(self.bot.storage_path, guild.id)
        channel = guild.get_channel(channel_id) if channel_id else None
        if channel is None:
            return
        module = builtins.module_of(automation)
        if module is not None:  # a module customization: never called an automation (audit 4 UX-74)
            where = site_link(self.bot, "the website", f"/app/{guild.id}/settings/{module['settings']}/nodes")
            title = f"{module['name']} Module Customization Needs a Permission"
            change = f", or change the module's nodes on {where}." if where else ", or change the module's nodes."
        else:
            where = site_link(self.bot, "the website", f"/app/{guild.id}/automations/{automation['id']}")
            title = "Automation Needs a Permission"
            change = f", or change the automation on {where}." if where else ", or change the automation."
        text = (f"**{_plain(automation['name'])}** couldn't do a block: {problem}\nGive the bot that permission"
                + change + " (Said at most once a day; every failure is in its run log.)")
        try:
            await channel.send(embed=self.bot.embeds.warning_embed(title, text))
        except discord.HTTPException:
            LOGGER.info("Could not post the missing-permission note for automation %s", automation["id"])

    async def paused(self, automation: dict[str, Any], reason: str) -> None:
        guild = self.bot.get_guild(automation["guild_id"])
        if guild is None:
            return
        channel_id = get_mod_log_channel_id(self.bot.storage_path, guild.id) or get_logging_channel_id(self.bot.storage_path, guild.id)
        channel = guild.get_channel(channel_id) if channel_id else None
        if channel is None:
            return
        module = builtins.module_of(automation)
        if module is not None:  # /automation toggle can't see customizations; publishing clears the pause (audit 4 UX-74)
            where = site_link(self.bot, "the website", f"/app/{guild.id}/settings/{module['settings']}/nodes")
            title = f"{module['name']} Module Customization Paused"
            text = (f"**{_plain(automation['name'])}** was paused: {reason}\nPublish the module's nodes again"
                    + (f" on {where}" if where else " on the website") + " to switch it back on.")
        else:
            where = site_link(self.bot, "the website", f"/app/{guild.id}/automations")
            title = "Automation Paused"
            text = f"**{_plain(automation['name'])}** was paused: {reason}\nFix it and switch it back on with `/automation toggle`" + (f" or on {where}." if where else ".")
        try:
            await channel.send(embed=self.bot.embeds.warning_embed(title, text))
        except discord.HTTPException:
            pass

    def _mentions(self, step: dict[str, Any], event: Event) -> discord.AllowedMentions:
        """Only the member the automation is about can be pinged, unless the
        step lets the admin's own @everyone and role mentions through: only
        those written into the step itself, never ones that came in with a
        value (audit F-73)."""
        member = event.objects.get("member")
        users = [member] if member is not None else False
        if not step["options"].get("ping_roles"):
            return discord.AllowedMentions(everyone=False, roles=False, users=users, replied_user=True)
        written = " ".join(str(step["options"].get(key) or "") for key in ("content", "embed_title", "embed_description"))
        everyone = "@everyone" in written or "@here" in written
        roles = [discord.Object(id=int(rid)) for rid in dict.fromkeys(re.findall(r"<@&(\d+)>", written))]
        if (everyone or roles) and not self._under_cap(event.guild_id, "pinged", model.LIMITS["role_pings_per_10_minutes_guild"]):
            # Over the cap the message still goes out, without the @everyone and role pings (hardening, 2026-12-08)
            event.objects["pings_dropped"] = True
            return discord.AllowedMentions(everyone=False, roles=False, users=users, replied_user=True)
        return discord.AllowedMentions(everyone=everyone, roles=roles or False, users=users, replied_user=True)

    @staticmethod
    def _message_parts(step: dict[str, Any], text: Any) -> dict[str, Any]:
        options = step["options"]
        content = text(options.get("content") or "")
        embed = None
        if options.get("embed_title") or options.get("embed_description"):
            color = options.get("embed_color")
            embed = discord.Embed(title=text(options.get("embed_title") or "")[:256] or None,
                                  description=text(options.get("embed_description") or "")[:4000] or None,
                                  color=discord.Color(int(color.lstrip("#"), 16)) if color else None)
        return {"content": content[:2000] or None, "embed": embed}

    @staticmethod
    def _no_adult_links(channel: Any, *texts: Any) -> None:
        """Refuse to post a link to an adult site outside an NSFW channel (utils/content_filter.py).
        A DM to a member (`channel` is the member) is sent by the server, to anyone
        who joins, say, so it is never treated as age-restricted (owner decision 2026-12-05)."""
        to_member = isinstance(channel, (discord.Member, discord.User)) or hasattr(channel, "display_name")
        if not to_member and content_filter.channel_allows_adult(channel):
            return
        for value in texts:
            if isinstance(value, discord.Embed):
                value = f"{value.title or ''} {value.description or ''}"
            if value and content_filter.adult_domain(str(value)):
                raise StepError("The message links to an adult site, which the bot only posts in age-restricted channels.")

    def _member_links_out(self, step: dict[str, Any], parts: dict[str, Any]) -> None:
        """What members wrote can't make the bot post their links (hardening, 2026-12-08):
        a Discord invite that isn't typed into the block itself is taken out, and a message
        with a link on the bot's scam list isn't sent at all, whoever wrote it."""
        from utils import scamlinks
        from utils.automod import INVITE_PATTERN

        # what the block itself says (any of its texts, a command's arguments too): an invite typed there stays
        typed = " ".join(str(value) for value in [*step.get("options", {}).values(), *step.get("args", {}).values()] if isinstance(value, str)).lower()
        invite = re.compile(r"(?:<?https?://)?(?:www\.)?" + INVITE_PATTERN.pattern + ">?", re.IGNORECASE)

        def code(found: str) -> str:
            return found.rstrip(">").rsplit("/", 1)[-1].lower()

        allowed = {code(m.group(0)) for m in invite.finditer(typed)}  # whole invites, not parts of one (audit 5, F-252)

        def clean(value: str | None) -> str | None:
            if not value:
                return value
            return invite.sub(lambda m: m.group(0) if code(m.group(0)) in allowed else "[invite removed]", value)

        content = clean(parts.get("content"))
        parts["content"] = content[:2000] if content else content  # a replacement can't push it past Discord's limit
        embed = parts.get("embed")
        if embed is not None:
            embed.title, embed.description = clean(embed.title), clean(embed.description)
        storage = getattr(getattr(self, "bot", None), "storage_path", None)
        scams = scamlinks.load(storage) if storage is not None else scamlinks.ScamList()
        for value in (parts.get("content"), embed and embed.title, embed and embed.description):
            if value and scams.match(str(value)):
                raise StepError("The message links to a site on the bot's scam list, so it wasn't sent.")

    def _clean_text(self, step: dict[str, Any], value: str | None) -> str | None:
        """_member_links_out for a single text (a topic, an edit, the log channel) (audit 5, F-215)."""
        parts = {"content": value}
        self._member_links_out(step, parts)
        return parts["content"]

    def _channel(self, step: dict[str, Any], event: Event, automation: dict[str, Any] | None = None) -> Any:
        guild = event.objects["guild"]
        raw = step["options"].get("channel")
        channel = (guild.get_channel(int(raw)) or guild.get_thread(int(raw))) if raw else event.objects.get("channel")
        if channel is None:
            raise StepError("The channel doesn't exist any more." if raw else "This event happened outside a channel; choose one in the step.")
        needs = access.CHANNEL_NEEDS.get(step.get("type"), {}).get("channel")
        if automation is not None and not raw and needs:
            # The channel it happened in can't be checked on saving: the person who saved it must
            # be able to do this there too, channel settings included (hardening, 2026-12-08).
            editor = guild.get_member(int(automation["updated_by"]))
            if editor is not None and editor.id != guild.owner_id:
                lacking = access.missing_in_channel(channel, editor, needs)
                if lacking:
                    raise StepError(f"Not done: whoever {_saved_this(automation)} is missing {', '.join(lacking)} in #{getattr(channel, 'name', channel.id)}.")
        return channel

    def _may_in_message_channel(self, message: Any, event: Event, automation: dict[str, Any], needs: tuple[str, ...]) -> None:
        """The message blocks act in the message's own channel: whoever published the automation
        must be able to do it there, channel settings included (audit 5, F-216)."""
        guild = event.objects["guild"]
        channel = getattr(message, "channel", None) or event.objects.get("channel")
        editor = guild.get_member(int(automation.get("updated_by") or 0)) if automation else None
        if channel is None or editor is None or editor.id == guild.owner_id:
            return
        lacking = access.missing_in_channel(channel, editor, needs)
        if lacking:
            raise StepError(f"Not done: whoever {_saved_this(automation)} is missing {', '.join(lacking)} in #{getattr(channel, 'name', channel.id)}.")

    async def _message(self, event: Event) -> Any:
        message = event.objects.get("message")
        if message is not None:
            return message
        channel, message_id = event.objects.get("channel"), event.objects.get("message_id")
        if channel is None or not message_id or event.type == "message_deleted":
            raise StepError("There is no message to act on.")
        try:
            message = await channel.fetch_message(int(message_id))
        except discord.HTTPException as exc:
            raise StepError("The message could not be found.") from exc
        event.objects["message"] = message
        return message

    def _role(self, step: dict[str, Any], event: Event) -> Any:
        guild = event.objects["guild"]
        role = guild.get_role(int(step["options"]["role"]))
        if role is None:
            raise StepError("The role doesn't exist any more.")
        if guild.me is None or role >= guild.me.top_role or role.managed or role.is_default():
            raise StepError(f"{role.name} is out of the bot's reach (it has to be below the bot's highest role).")
        return role

    def describe(self, step: dict[str, Any], event: Event, automation: dict[str, Any], text: Any) -> str:
        kind, options = step["type"], step["options"]
        guild = event.objects.get("guild")

        def channel_name() -> str:
            if "channel" in step.get("dry_names", {}):  # wired from a block that only pretended to run
                return step["dry_names"]["channel"]
            raw = options.get("channel")
            if raw and guild is not None:
                channel = guild.get_channel(int(raw))
                return f"#{channel.name}" if channel else f"channel {raw} (missing)"
            return "the channel it happened in"

        def role_name() -> str:
            role = guild.get_role(int(options["role"])) if guild is not None else None
            return role.name if role else f"role {options['role']} (missing)"

        def message_text() -> str:
            parts = self._message_parts(step, text)
            shown = parts["content"] or ""
            if parts["embed"] is not None:
                shown += f" [embed: {parts['embed'].title or ''} {parts['embed'].description or ''}]".rstrip()
            return shown.strip()[:300]

        who = event.values.get("member.name", "the member")
        if kind == "send_message":
            return f"Would post in {channel_name()}: {message_text()}"
        if kind == "run_tag":
            return f"Would run the tag {options['tag']} in {channel_name()}"
        if kind == "decide_response":
            return f"Would {'approve' if options.get('decision', 'approve') == 'approve' else 'deny'} the response"
        if kind == "set_form_open":
            return f"Would {'open' if options.get('state', 'open') == 'open' else 'close'} a form"
        if kind == "post_form_button":
            return f"Would post a form's button in {channel_name()}"
        if kind == "post_answers":
            return f"Would send {who} the answers" if options.get("where") == "dm" else f"Would post the answers in {channel_name()}"
        if kind == "reply":
            return f"Would reply: {message_text()}"
        if kind == "dm_member":
            return f"Would DM {who}: {message_text()}"
        if kind == "react":
            return f"Would react with {options['emoji']}"
        simple = {"unpin_message": "Would unpin the message", "edit_message": f"Would edit the message to: {text(options.get('content') or '')[:200]}",
                  "remove_reactions": f"Would remove {'the ' + options['emoji'] if options.get('emoji') else 'every'} reaction",
                  "remove_timeout": f"Would lift {who}'s timeout",
                  "voice_mute": f"Would set {who} to {'muted' if options.get('mute') else 'unmuted'}, {'deafened' if options.get('deafen') else 'undeafened'}", "disconnect_voice": f"Would disconnect {who} from voice",
                  "move_voice": f"Would move {who} to {channel_name()}", "set_topic": f"Would set the topic of {channel_name()}",
                  "send_to_log": f"Would post in the log channel: {text(options.get('content') or '')[:200]}"}
        if kind in simple:
            return simple[kind]
        if kind in ("add_role", "remove_role"):
            return f"Would {'give' if kind == 'add_role' else 'take'} {role_name()} {'to' if kind == 'add_role' else 'from'} {who}"
        if kind == "delete_channel":
            return f"Would delete {channel_name()} (can't be undone)"
        if kind == "create_channel":
            what = {"category": "a category", "voice": "a voice channel"}.get(options.get("kind"), "a text channel")
            return f"Would create {what} called {unescaped_text(text)(options['name'])[:100]}" + (" that only some roles can see" if options.get("roles") else "")
        if kind == "temp_role":
            from utils.automations.variables import ago

            return f"Would give {role_name()} to {who} for {ago(options['seconds'])}, then take it back"
        if kind == "toggle_role":
            member = event.objects.get("member")
            role = guild.get_role(int(options["role"])) if guild is not None else None
            if member is not None and role is not None and role in getattr(member, "roles", []):
                event.objects["branch"] = "removed"
                return f"Would take {role_name()} from {who} (they have it), then run Removed"
            event.objects["branch"] = "added"
            return f"Would give {role_name()} to {who}, then run Added"
        if kind == "create_thread":
            return f"Would start the thread {unescaped_text(text)(options['name'])[:100]}"
        if kind == "set_nickname":
            return f"Would rename {who} to {unescaped_text(text)(options['nickname'])[:32]}"
        if kind == "slowmode":
            return f"Would set slowmode in {channel_name()} to {options['seconds']}s"
        if kind == "purge":
            return f"Would clear the last {options['count']} messages in {channel_name()}"
        if kind in ("lock", "unlock"):
            return f"Would {kind} {channel_name()}"
        if kind in model.MUSIC_STEPS:
            return self._describe_music(kind, options, text)
        if kind == "run_command":
            typed = " ".join(f"{name}:{text(value)}" for name, value in step.get("args", {}).items())
            where = {"here": "the channel it happened in", "channel": "#" + (getattr(guild.get_channel(int(options["reply_channel"])), "name", "?")
                                                                         if guild is not None and options.get("reply_channel") else "?"),
                     "dm": f"a DM to {who}", "none": "nowhere"}.get(options.get("reply", "here"), "the channel it happened in")
            run_in = f" in {channel_name()}" if options.get("channel") else ""
            return f"Would run /{options['command']} {typed}".rstrip()[:200] + f"{run_in}, its reply going to {where}"
        return f"Would {model.STEPS.get(kind, {}).get('label', kind).lower()}"

    @staticmethod
    def _describe_music(kind: str, options: dict[str, Any], text: Any) -> str:
        if kind == "music_join":
            stays = [] if options.get("leave_when_empty", True) else ["when everyone leaves"]
            stays += [] if options.get("leave_when_idle", True) else ["when the queue runs out"]
            where = f"channel {options['channel']}" if options.get("channel") else "the member's voice channel"
            return f"Would join {where}" + (f", staying {' and '.join(stays)}" if stays else "")
        if kind == "music_play":
            what = (f"the playlist {options.get('playlist')}" if options.get("source") == "playlist"
                    else str(text(options.get("query") or ""))[:200])
            return f"Would play {what} ({dict(queue='at the end of the queue', next='next', now='now', idle='if nothing is playing').get(options.get('when'), 'at the end of the queue')})"
        if kind == "music_control":
            return {"skip": "Would skip the song", "pause": "Would pause the music", "resume": "Would resume the music",
                    "stop": "Would stop the music and clear the queue", "shuffle": "Would shuffle the queue"}.get(options.get("action"), "Would skip the song")
        if kind == "music_volume":
            return f"Would set the music volume to {options.get('percent')}%"
        if kind == "music_loop":
            return f"Would set music looping to {options.get('mode')}"
        if kind == "music_autoplay":
            return f"Would set autoplay to {options.get('mode')} for this session"
        return "Would leave the voice channel"

    def _reply_to(self, options: dict[str, Any], event: Event, step: dict[str, Any] | None = None) -> Any:
        """Where a command's reply goes, as a coroutine taking the message's parts (None: nowhere)."""
        guild, member = event.objects["guild"], event.objects.get("member")
        where = options.get("reply", "here")
        if where == "none":
            async def nowhere(payload: dict[str, Any]) -> None:
                return None
            return nowhere
        if where == "dm":
            if member is None or getattr(member, "bot", False):
                raise StepError("There is no member to send the reply to.")
            target = member
        elif where == "channel":
            target = guild.get_channel(int(options["reply_channel"])) if options.get("reply_channel") else None
            if target is None:
                raise StepError("The reply channel doesn't exist any more.")
        else:
            target = event.objects.get("channel")
            if target is None:
                raise StepError("This event happened outside a channel; choose where the reply goes.")

        async def send(payload: dict[str, Any]) -> Any:
            # a command's answer (/say {message.content}) follows the same link rules as a message block (audit 5, F-215)
            self._member_links_out(step or {"options": options}, payload)
            self._no_adult_links(target, payload.get("content"), payload.get("embed"))
            if where == "dm" and not self._dm_allowed(guild.id):  # the DM caps count a reply by DM too (audit 5, F-214)
                return None
            return await target.send(**payload)
        return send

    async def _run_command(self, step: dict[str, Any], event: Event, automation: dict[str, Any], text: Any) -> str:
        """Run one of the bot's commands as whoever saved the automation (utils/automations/command_runner.py)."""
        from utils.automations import command_runner

        options, guild = step["options"], event.objects["guild"]
        name = options["command"]
        spec, command = command_catalog.get(name), command_catalog.find(name)
        if spec is None or command is None:
            raise StepError(f"The bot has no command /{name} any more.")
        if spec["unattended"]:  # checked on save too; this catches a command that changed since
            raise StepError(f"/{name} can't run from an automation: {spec['unattended']}")
        editor = guild.get_member(int(automation["updated_by"]))
        if editor is None:
            raise StepError("The person who last saved it is no longer in the server.")
        if name in self.MASS_COMMANDS:  # /kick and /mute count toward the same caps as the blocks
            self._mass_cap(guild.id, self.MASS_COMMANDS[name])
        # the publisher must be able to post where the answer goes "here" (audit 5, F-216)
        channel = self._channel({"type": "run_command" if options.get("reply", "here") == "here" else "", "options": {"channel": options.get("channel")}},
                                event, automation)
        values = {}
        args_text = unescaped_text(text, mentions=False)  # a name typed into an argument has to match as written (audit UX-49)
        for option in spec["options"]:
            raw = step.get("args", {}).get(option["name"])
            if raw in (None, ""):
                continue
            filled = args_text(raw) if "{" in raw else raw
            if not filled.strip() and not option["required"]:
                continue
            try:
                values[option["name"]] = command_catalog.convert(option, filled, guild)
            except command_catalog.OptionError as exc:
                raise StepError(f"/{name}: {exc}") from exc
        deliver = self._reply_to(options, event, step)
        gate = command_runner.DM_GATE.set(self._dm_allowed)  # the command's own DMs count toward the caps (audit 5, F-214)
        try:
            outcome = await command_runner.run(self.bot, command, guild, editor, channel, values, deliver, automation_id=automation.get("id", 0),
                                               private_ok=options.get("reply", "here") != "here",
                                               ping_users=[u for u in [event.objects.get("member"), *values.values()] if isinstance(u, (discord.Member, discord.User))])
        except command_runner.CommandFailed as exc:
            raise StepError(str(exc)) from exc
        finally:
            command_runner.DM_GATE.reset(gate)
        said = "; ".join(outcome.replies)[:150]
        where = {"none": " (its reply went nowhere)", "dm": " (reply sent as a DM)"}.get(options.get("reply", "here"), "")
        return (f"Ran /{name}" + (f": {said}" if said else "") + where + (" " + " ".join(outcome.notes) if outcome.notes else ""))[:300]

    async def _moderate(self, kind: str, options: dict[str, Any], event: Event, automation: dict[str, Any], text: Any) -> str:
        """Warn, time out or kick, recorded as a case and in the mod-log like
        a moderator's own action, with the person who saved the automation
        as the moderator."""
        from cogs.moderation import MAX_TIMEOUT  # the cog module is loaded by then
        from utils.warnings import add_warning, count_warnings

        guild, member = event.objects["guild"], event.objects.get("member")
        if member is None or not hasattr(member, "top_role"):
            raise StepError("The member is no longer in the server.")
        editor = guild.get_member(int(automation["updated_by"]))
        module = builtins.module_of(automation)  # a module customization: named after its module (audit 4 UX-77)
        if member.bot or member.id == guild.owner_id:
            raise StepError(("Module nodes" if module else "Automations") + " don't moderate bots or the server owner.")
        if guild.me is not None and member.top_role >= guild.me.top_role:
            raise StepError("The member's highest role is at or above the bot's.")
        if editor is not None and editor.id != guild.owner_id and member.top_role >= editor.top_role:
            raise StepError(f"The member's highest role is at or above that of whoever {_saved_this(automation)}.")
        moderator = editor or self.bot.user
        self.remember_own(guild.id, member.id, "case")  # so "A moderator acts on a member" doesn't start from this
        reason = (text(options.get("reason") or "") or "No reason given")[:450] + (f" ({module['name']} module)" if module else f" (automation: {automation['name']})")
        source = f"{module['name']} Module" if module else "Automation"
        moderation = self.bot.get_cog("Moderation")
        embeds = self.bot.embeds
        if kind == "warn_member":
            add_warning(self.bot.storage_path, guild.id, member.id, moderator.id, reason)
            total = count_warnings(self.bot.storage_path, guild.id, member.id)
            if moderation is not None:
                if options.get("notify", True) and self._dm_budget(guild.id) is None:  # over a DM cap: warned without the notice
                    await moderation._try_dm(member, embeds.warning_embed("You Were Warned", f"You were warned in **{guild.name}**.\nReason: {reason}"), guild_id=guild.id)
                await moderation._log_mod_action(guild, event="warn", title=f"⚠️ {source} Warning", color=embeds.warning_color,
                                                 target=member, moderator=moderator, reason=reason)
                await moderation.escalate_warning(guild, member, total)
            return f"Warned {member.display_name} (warning {total})"
        if kind == "timeout_member":
            from utils.automations.variables import ago, render

            seconds = int(options["seconds"])
            delta = min(timedelta(seconds=seconds), MAX_TIMEOUT)
            self._mass_cap(guild.id, "timed_out")
            await member.timeout(delta, reason=reason)
            if moderation is not None:
                if options.get("notify", True):
                    await moderation._try_dm(member, embeds.warning_embed("You Were Muted", f"You were muted in **{guild.name}** for {ago(seconds)}.\nReason: {reason}"), guild_id=guild.id)
                await moderation._log_mod_action(guild, event="mute", title=f"🔇 {source} Timeout", color=embeds.warning_color,
                                                 target=member, moderator=moderator, reason=reason, duration=ago(seconds))
            return f"Timed out {member.display_name} for {ago(seconds)}"
        self._mass_cap(guild.id, "kicked")
        notified = False
        if moderation is not None and options.get("notify", True):
            notified = await moderation._try_dm(member, embeds.warning_embed("You Were Kicked", f"You were kicked from **{guild.name}**.\nReason: {reason}"), guild_id=guild.id)
        self.remember_own(guild.id, member.id, "kicked")  # so "A member leaves" knows the bot did it (audit F-84)
        try:
            await member.kick(reason=reason)
        except Exception:
            # the notice went out first, while the bot could still DM them: take it back (audit 3 F-132)
            if moderation is not None:
                await moderation._take_back_dm(member, guild, "kicked", bool(notified))
            raise
        if moderation is not None:
            await moderation._log_mod_action(guild, event="kick", title=f"👢 {source} Kick", color=embeds.warning_color,
                                             target=member, moderator=moderator, reason=reason)
        return f"Kicked {member.display_name}"

    def _voice_channel(self, step: dict[str, Any], event: Event, automation: dict[str, Any]) -> Any:
        """The voice channel a Join block names, else the one the event happened
        in, else the one the member is in. One it wasn't given must be one the
        person who last saved the automation can see and join (audit 4 F-168)."""
        guild, raw = event.objects["guild"], step["options"].get("channel")
        if raw:
            channel = guild.get_channel(int(raw))
            if channel is None:
                raise StepError("The voice channel doesn't exist any more.")
        else:
            channel = event.objects.get("channel")
            if not hasattr(channel, "bitrate"):
                member = event.objects.get("member")
                channel = getattr(getattr(member, "voice", None), "channel", None)
                if channel is None:
                    raise StepError("No voice channel was chosen, and the member isn't in one.")
        if not hasattr(channel, "bitrate"):
            raise StepError(f"#{getattr(channel, 'name', channel)} isn't a voice channel.")
        if not raw:
            editor = guild.get_member(int(automation.get("updated_by") or 0))
            if editor is None or access.missing_in_channel(channel, editor, ("connect",)):
                raise StepError("The person who last saved this automation can't see or join that voice channel, so the bot didn't join it.")
        return channel

    async def _music(self, step: dict[str, Any], event: Event, automation: dict[str, Any], text: Any) -> str:
        """The music blocks, carried out by the Music cog (cogs/music.py automation_*)."""
        kind, options, guild = step["type"], step["options"], event.objects["guild"]
        music = self.bot.get_cog("Music")
        if music is None or not hasattr(music, "automation_join"):
            raise StepError("Music isn't available right now.")
        if not get_guild_settings(self.bot.storage_path, guild.id).get("music_enabled", True):
            raise StepError("Music is turned off in this server's settings.")
        try:
            if kind == "music_join":
                from cogs.music import AutomationSession

                channel = self._voice_channel(step, event, automation)
                announce = options.get("announce") or "voice_chat"
                announce_id = channel.id if announce == "voice_chat" else None
                if announce == "channel":
                    target = guild.get_channel(int(options["announce_channel"])) if options.get("announce_channel") else None
                    if target is None:
                        raise StepError("The channel for \"Now playing\" doesn't exist any more.")
                    announce_id = target.id
                session = AutomationSession(automation_id=int(automation.get("id") or 0), automation_name=str(automation.get("name") or "an automation"),
                                            leave_when_empty=bool(options.get("leave_when_empty", True)),
                                            leave_when_idle=bool(options.get("leave_when_idle", True)),
                                            control=options.get("control") if options.get("control") in model.MUSIC_CONTROL else "everyone")
                return await music.automation_join(guild, channel, session=session, when_busy=options.get("when_busy") or "idle",
                                                   announce_channel_id=announce_id)
            if kind == "music_play":
                playlist = str(options.get("playlist") or "") if options.get("source") == "playlist" else ""
                query = "" if playlist else text(options.get("query") or "").strip()
                if not playlist and not query:
                    raise StepError("There was nothing to search for: the search came out empty.")
                state = music.get_state(guild.id)
                room = max(1, music.effective_queue_limit(guild.id) - len(state.queue))
                tracks, _ = await music.automation_tracks(guild, int(automation["updated_by"]), query=query, playlist=playlist, room=room)
                return await music.automation_play(guild, tracks, when=options.get("when") or "queue", shuffle=bool(options.get("shuffle")),
                                                   requester=f"Automation: {automation.get('name') or ''}"[:100])
            if kind == "music_control":
                return await music.automation_control(guild, options.get("action") or "skip")
            if kind == "music_volume":
                return await music.automation_control(guild, "volume", int(options.get("percent") or 0))
            if kind == "music_loop":
                return await music.automation_control(guild, "loop", options.get("mode") or "off")
            if kind == "music_autoplay":
                return await music.automation_control(guild, "autoplay", options.get("mode") or "server")
            return await music.automation_control(guild, "leave")
        except RuntimeError as exc:
            raise StepError(str(exc)[:300]) from exc

    async def _temp_role(self, options: dict[str, Any], event: Event, automation: dict[str, Any], text: Any, reason: str) -> str:
        """Add role for: give it and keep when it comes off (automation_timed_roles), so the
        cog's wait loop takes it back on time, after a restart, and even once the automation is gone."""
        guild, member = event.objects["guild"], event.objects.get("member")
        if member is None or not hasattr(member, "add_roles"):
            raise StepError("The member is no longer in the server.")
        role = self._role({"options": options}, event)
        path = self.bot.storage_path
        now = datetime.now(timezone.utc)
        until = now + timedelta(seconds=int(options["seconds"]))
        timer = store.timed_role(path, guild.id, member.id, role.id)
        if role in member.roles:
            if timer is None:
                return f"{member.display_name} already has {role.name} without a time limit, so it was left as it is"
            again = options.get("again", "extend")
            if again == "keep" or (again == "extend" and timer["remove_at"] and timer["remove_at"] >= until):
                until = timer["remove_at"] or until
                event.values["role.until"] = f"<t:{int(until.timestamp())}:R>"
                return f"{member.display_name} already has {role.name} until {until:%Y-%m-%d %H:%M} UTC; left as it is"
            store.set_timed_role(path, guild.id, member.id, role.id, until, automation_id=automation.get("id") or 0)
            event.values["role.until"] = f"<t:{int(until.timestamp())}:R>"
            return f"{member.display_name} keeps {role.name} until {until:%Y-%m-%d %H:%M} UTC"
        why = (unescaped_text(text)(options.get("reason") or "")[:400] or reason)[:500]
        self.remember_own(guild.id, member.id, role.id, "role_added")
        await member.add_roles(role, reason=why)
        store.set_timed_role(path, guild.id, member.id, role.id, until, automation_id=automation.get("id") or 0)
        event.values["role.until"] = f"<t:{int(until.timestamp())}:R>"
        return f"Gave {role.name} to {member.display_name} until {until:%Y-%m-%d %H:%M} UTC"

    async def _create_channel(self, step: dict[str, Any], event: Event, text: Any, reason: str) -> str:
        """Create a channel: text, voice or a category, with the rendered name and topic, in a category,
        seen only by some roles if asked. The new channel goes out of the New channel output."""
        options, guild = step["options"], event.objects["guild"]
        kind = options.get("kind") or "text"
        name = unescaped_text(text)(options["name"]).strip()[:100]
        if not name:
            raise StepError("The name came out empty.")
        parent = None
        if options.get("parent") and kind != "category":
            parent = guild.get_channel(int(options["parent"]))
            if parent is None or getattr(parent, "type", None) != discord.ChannelType.category:
                raise StepError("The category it should go in doesn't exist any more.")
        overwrites = None
        if options.get("roles"):
            roles = [r for r in (guild.get_role(int(x)) for x in options["roles"]) if r is not None]
            if not roles:
                raise StepError("None of the roles that should see it exist any more.")
            seen = discord.PermissionOverwrite(view_channel=True, connect=True) if kind == "voice" else discord.PermissionOverwrite(view_channel=True)
            overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False), **{r: seen for r in roles}}
            if guild.me is not None:
                overwrites[guild.me] = discord.PermissionOverwrite(view_channel=True, manage_channels=True, send_messages=True, connect=True)
        if not self._under_cap(guild.id, "created", model.LIMITS["channels_created_per_10_minutes_guild"]):
            raise StepError(f"Skipped: this server's automations made {model.LIMITS['channels_created_per_10_minutes_guild']} channels in the last 10 minutes, which is the most.")
        extra: dict[str, Any] = {"reason": reason}
        if overwrites is not None:
            extra["overwrites"] = overwrites
        hooks.bot_channel(guild.id, name=name)  # so "A channel is created" knows the bot made it
        if kind == "category":
            made = await guild.create_category(name, **extra)
        elif kind == "voice":
            made = await guild.create_voice_channel(name, category=parent, user_limit=int(options.get("user_limit") or 0), **extra)
        else:
            topic = self._clean_text(step, unescaped_text(text)(options.get("topic") or "")[:1024]) or None
            made = await guild.create_text_channel(name, category=parent, topic=topic, slowmode_delay=int(options.get("slowmode") or 0), **extra)
        hooks.bot_channel(guild.id, channel_id=made.id)
        event.objects["created_channel"] = made
        event.values["created.channel"] = getattr(made, "mention", f"#{made.name}")
        word = {"category": "the category", "voice": "the voice channel"}.get(kind, "#")
        return f"Created {word}{'' if word == '#' else ' '}{made.name}" + (f" in {parent.name}" if parent is not None else "")

    async def _delete_channel(self, step: dict[str, Any], event: Event, automation: dict[str, Any], text: Any, reason: str) -> str:
        """Delete a channel: any channel whoever published the automation could delete by hand (owner,
        2026-12-06), checked on the real channel every time, so the channel's own permission overwrites
        count also when it is the event's channel or comes in on a wire. Nothing else is refused: what
        Discord itself refuses (a Community server's rules and updates channels) says so."""
        guild = event.objects["guild"]
        channel = self._channel(step, event)
        editor = guild.get_member(int(automation.get("updated_by") or 0))
        if editor is None:
            raise StepError(f"Not done: whoever {_saved_this(automation)} is no longer in the server.")
        if editor.id != guild.owner_id and not editor.guild_permissions.administrator:
            permissions = channel.permissions_for(editor)
            needed = "manage_threads" if isinstance(channel, discord.Thread) else "manage_channels"
            if not (permissions.view_channel and getattr(permissions, needed, False)):
                raise StepError(f"Not done: whoever {_saved_this(automation)} can't delete #{channel.name} themselves "
                                f"(it needs View Channel and {access.label(needed)} there).")
        if not self._under_cap(guild.id, "deleted", model.LIMITS["channels_deleted_per_10_minutes_guild"]):
            raise StepError(f"Skipped: this server's automations deleted {model.LIMITS['channels_deleted_per_10_minutes_guild']} channels in the last 10 minutes, which is the most.")
        why = (unescaped_text(text)(step["options"].get("reason") or "")[:400] or reason)[:500]
        name, is_category = channel.name, getattr(channel, "type", None) == discord.ChannelType.category
        hooks.bot_channel(guild.id, channel_id=channel.id)  # so "A channel is deleted" knows the bot did it
        try:
            await channel.delete(reason=why)
        except discord.HTTPException as exc:
            if getattr(exc, "code", 0) == 50074:
                raise StepError(f"Discord won't delete #{name}: a Community server needs it (rules or community updates).") from exc
            raise
        event.values["deleted.name"] = name
        return f"Deleted the category {name} (its channels stay)" if is_category else f"Deleted #{name}"

    # ---------- forms (owner, 2026-12-07) ----------

    def _form_named(self, guild: Any, picked: str) -> dict[str, Any] | None:
        """A form of the server by its number, or (older automations) its title."""
        from utils import forms as form_store

        picked = str(picked or "").strip()
        if picked.isdigit():
            return form_store.get_form(self.bot.storage_path, guild.id, int(picked))
        return next((f for f in form_store.list_forms(self.bot.storage_path, guild.id) if f["title"].strip().lower() == picked.lower()), None)

    def form_info(self, kind: str, picked: str, member: Any, event: Event) -> dict[str, Any]:
        """The Form and Form history info nodes."""
        from utils import forms as form_store
        from utils.forms_service import FormsService

        guild = event.objects.get("guild") or self.bot.get_guild(event.guild_id)
        form = self._form_named(guild, picked) if guild is not None else None
        if form is None:
            return {}
        if kind == "form":
            listed = next((f for f in form_store.list_forms(self.bot.storage_path, guild.id) if f["id"] == form["id"]), form)
            total = form_store.count_responses(self.bot.storage_path, form["id"])
            return {"open": form_store.is_open(form, total)[0], "title": form["title"], "responses": float(total),
                    "waiting": float(listed.get("waiting") or 0), "link": FormsService(self.bot).link(form)}
        if member is None or form["options"].get("anonymous"):
            return {"sent": False, "count": 0.0, "last_status": "", "last_number": 0.0}
        mine = [r for r in form_store.responses_of(self.bot.storage_path, form["id"], int(member.id)) if not r.get("test")]
        last = max(mine, key=lambda r: r["id"]) if mine else None
        return {"sent": bool(mine), "count": float(len(mine)), "last_status": last["status"] if last else "",
                "last_number": float(last.get("number") or 0) if last else 0.0}

    async def _form_step(self, kind: str, options: dict[str, Any], step: dict[str, Any], event: Event, guild: Any, member: Any, text: Any,
                         automation: dict[str, Any] | None = None) -> str:
        from utils import forms as form_store
        from utils.forms_service import FormError, FormsService

        service = FormsService(self.bot)
        if kind in ("decide_response", "post_answers"):
            response = form_store.get_response(self.bot.storage_path, guild.id, int(event.facts.get("response_id") or 0))
            form = form_store.get_form(self.bot.storage_path, guild.id, int(response["form_id"])) if response else None
            if response is None or form is None:
                raise StepError("That response no longer exists.")
            if kind == "decide_response":
                approve = options.get("decision", "approve") == "approve"
                if approve and form["kind"] == form_store.APPEAL:
                    # approving a ban appeal unbans: automations never ban or unban (audit 5, F-196)
                    raise StepError("Automations can't approve ban appeals: approving one unbans the person. Decide appeals on the website or in Discord.")
                if response["status"] != form_store.PENDING:
                    raise StepError("That response isn't waiting for a decision (the form may not review responses, or it was already decided).")
                try:
                    await service.decide(guild, form, response["id"], approve, guild.me, text(options.get("note") or "")[:500])
                except FormError as exc:
                    raise StepError(str(exc)) from None
                return f"{'Approved' if approve else 'Denied'} response #{response.get('number') or response['id']} to {form['title']}"
            embed = service.summary_embed(guild, form, response, {"text": text(options.get("text") or "")})
            if options.get("where") == "dm":
                if member is None:
                    raise StepError("There's no member to send the answers to (an anonymous form, or they left).")
                self._dm_or_stop(guild.id)  # counts toward the DM caps (audit 5, F-214)
                try:
                    sent = await member.send(embed=embed)
                except discord.HTTPException:
                    raise StepError(f"{member.display_name} doesn't accept DMs from the bot.") from None
                event.objects["sent"] = sent
                return f"Sent {member.display_name} their answers"
            channel = self._channel(step, event, automation)
            sent = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            event.objects["sent"] = sent
            return f"Posted the answers in #{getattr(channel, 'name', channel.id)}"
        form = self._form_named(guild, options.get("form"))
        if form is None:
            raise StepError("That form no longer exists.")
        if kind == "set_form_open":
            status = form_store.OPEN if options.get("state", "open") == "open" else form_store.CLOSED
            try:
                form_store.update_form(self.bot.storage_path, guild.id, form["id"], status=status)
            except FormError as exc:
                raise StepError(str(exc)) from None
            return f"{'Opened' if status == form_store.OPEN else 'Closed'} the form {form['title']}"
        # post_form_button
        if form["status"] != form_store.OPEN:
            raise StepError(f"The form {form['title']} is closed: open it before posting its button.")
        from cogs.forms import form_message

        channel = self._channel(step, event, automation)
        content, embed, view = form_message(self.bot, form)
        sent = await channel.send(content, embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        event.objects["sent"] = sent
        return f"Posted the button of {form['title']} in #{getattr(channel, 'name', channel.id)}"

    async def perform(self, step: dict[str, Any], event: Event, automation: dict[str, Any], text: Any) -> str:
        kind, options = step["type"], step["options"]
        guild = event.objects["guild"]
        reason = f"Automation: {automation['name']}"[:500]
        member = event.objects.get("member")
        try:
            if kind == "run_tag":
                from utils import tags as tag_store

                channel = self._channel(step, event, automation)
                tag = tag_store.get_tag(self.bot.storage_path, guild.id, options["tag"], count_use=True)
                if tag is None:
                    raise StepError(f"This server has no tag called {options['tag']} any more.")
                sent = None
                if tag.get("reply", 1):
                    self._no_adult_links(channel, tag["content"], None)
                    sent = await channel.send(tag["content"], allowed_mentions=discord.AllowedMentions.none())
                    event.objects["sent"] = sent
                hooks.tag_used(self.bot, guild, member, channel, tag, sent)
                return f"Ran the tag {tag['name']}" + (f" in #{getattr(channel, 'name', channel.id)}" if sent is not None else " (it has no reply)")
            if kind in FORM_STEPS:
                return await self._form_step(kind, options, step, event, guild, member, text, automation)
            if kind == "send_message":
                channel = self._channel(step, event, automation)
                parts = self._message_parts(step, text)
                self._member_links_out(step, parts)
                self._no_adult_links(channel, parts["content"], parts["embed"])
                sent = await channel.send(**parts, allowed_mentions=self._mentions(step, event))
                event.objects["sent"] = sent
                return f"Posted in #{getattr(channel, 'name', channel.id)}" + (" without its pings: this server's automations already pinged @everyone or roles twice in 10 minutes" if event.objects.pop("pings_dropped", False) else "")
            if kind == "reply":
                message = await self._message(event)
                parts = self._message_parts(step, text)
                self._member_links_out(step, parts)
                self._no_adult_links(getattr(message, "channel", None) or event.objects.get("channel"), parts["content"], parts["embed"])
                event.objects["sent"] = await message.reply(**parts, allowed_mentions=self._mentions(step, event))
                return "Replied" + (" without its pings: this server's automations already pinged @everyone or roles twice in 10 minutes" if event.objects.pop("pings_dropped", False) else "")
            if kind == "dm_member":
                if member is None or getattr(member, "bot", False):
                    raise StepError("There is no member to DM.")
                parts = self._message_parts(step, text)
                self._member_links_out(step, parts)
                self._no_adult_links(member, parts["content"], parts["embed"])
                self._dm_or_stop(guild.id)
                event.objects["sent"] = await member.send(**parts, allowed_mentions=discord.AllowedMentions.none())
                return f"Sent a DM to {member.display_name}"
            if kind == "react":
                message = await self._message(event)
                await message.add_reaction(options["emoji"])
                return f"Reacted with {options['emoji']}"
            if kind == "delete_message":
                message = await self._message(event)
                self._may_in_message_channel(message, event, automation, ("manage_messages",))
                self.remember_own(guild.id, message.id, "deleted")  # so "A message is deleted" knows the bot did it (audit F-84)
                await message.delete()
                return "Deleted the message"
            if kind == "create_thread":
                message = await self._message(event)
                self._may_in_message_channel(message, event, automation, ("create_public_threads",))
                name = unescaped_text(text)(options["name"])[:100] or "Thread"
                await message.create_thread(name=name, reason=reason)
                return f"Started the thread {name}"
            if kind == "publish_message":
                message = await self._message(event)
                await message.publish()
                return "Published the message"
            if kind == "pin_message":
                message = await self._message(event)
                self._may_in_message_channel(message, event, automation, ("manage_messages",))
                await message.pin(reason=reason)
                return "Pinned the message"
            if kind == "unpin_message":
                message = await self._message(event)
                await message.unpin(reason=reason)
                return "Unpinned the message"
            if kind == "edit_message":
                message = await self._message(event)
                if self.bot.user is None or getattr(message.author, "id", None) != self.bot.user.id:
                    raise StepError("Only a message the bot sent can be edited.")
                content = self._clean_text(step, text(options["content"])[:2000]) or ""
                if not content.strip():
                    raise StepError("The new text came out empty.")
                self._no_adult_links(getattr(message, "channel", None) or event.objects.get("channel"), content)
                await message.edit(content=content, allowed_mentions=discord.AllowedMentions.none())
                return "Edited the message"
            if kind == "remove_reactions":
                message = await self._message(event)
                if options.get("emoji"):
                    await message.clear_reaction(options["emoji"])
                    return f"Removed the {options['emoji']} reactions"
                await message.clear_reactions()
                return "Removed every reaction"
            if kind in ("remove_timeout", "voice_mute", "move_voice", "disconnect_voice", "set_nickname"):
                self._reachable(guild, member, automation)
            if kind == "remove_timeout":
                if member is None or not hasattr(member, "timeout"):
                    raise StepError("The member is no longer in the server.")
                if getattr(member, "timed_out_until", None) is None:
                    return f"{member.display_name} isn't timed out"
                self.remember_own(guild.id, member.id, "case")
                await member.timeout(None, reason=reason)
                return f"Lifted {member.display_name}'s timeout"
            if kind == "voice_mute":
                if member is None or not hasattr(member, "edit"):
                    raise StepError("The member is no longer in the server.")
                if getattr(member, "voice", None) is None or member.voice.channel is None:
                    return f"{member.display_name} isn't in a voice channel"
                mute, deafen = bool(options.get("mute")), bool(options.get("deafen"))
                await member.edit(mute=mute, deafen=deafen, reason=reason)
                return f"{member.display_name}: {'muted' if mute else 'unmuted'}, {'deafened' if deafen else 'undeafened'}"
            if kind in ("move_voice", "disconnect_voice"):
                if member is None or not hasattr(member, "move_to"):
                    raise StepError("The member is no longer in the server.")
                if getattr(member, "voice", None) is None or member.voice.channel is None:
                    return f"{member.display_name} isn't in a voice channel"
                self.remember_own(guild.id, member.id, "voice")  # so the voice events know the bot did it (audit 3 F-122)
                if kind == "disconnect_voice":
                    await member.move_to(None, reason=reason)
                    return f"Disconnected {member.display_name} from voice"
                channel = self._channel(step, event)
                if not hasattr(channel, "bitrate"):
                    raise StepError("That isn't a voice channel.")
                self._channel(step, event, automation)  # then the publisher's rights there (audit 5, F-216)
                await member.move_to(channel, reason=reason)
                return f"Moved {member.display_name} to {channel.name}"
            if kind == "set_topic":
                channel = self._channel(step, event, automation)
                if not hasattr(channel, "topic"):
                    raise StepError("That channel has no topic.")
                topic = self._clean_text(step, unescaped_text(text)(options.get("topic") or "")[:1024]) or ""
                if (channel.topic or "") == topic:
                    return f"#{channel.name} already has that topic"
                if not self._channel_edit_allowed(channel):
                    return f"Skipped: #{channel.name} had its name or topic changed twice in the last 10 minutes, which is all Discord allows"
                await channel.edit(topic=topic or None, reason=reason)
                self._count_channel_edit(channel)
                return f"Set the topic of #{channel.name}" if topic else f"Cleared the topic of #{channel.name}"
            if kind == "send_to_log":
                channel_id = get_logging_channel_id(self.bot.storage_path, guild.id)
                channel = guild.get_channel(channel_id) if channel_id else None
                if channel is None:
                    raise StepError("This server has no logging channel set.")
                content = self._clean_text(step, text(options["content"])[:2000])
                self._no_adult_links(channel, content)
                sent = await channel.send(content, allowed_mentions=discord.AllowedMentions.none())
                event.objects["sent"] = sent
                return f"Posted in #{channel.name}"
            if kind in ("add_role", "remove_role"):
                if member is None or not hasattr(member, "add_roles"):
                    raise StepError("The member is no longer in the server.")
                role = self._role(step, event)
                if kind == "add_role":
                    if role in member.roles:
                        return f"{member.display_name} already has {role.name}"
                    self.remember_own(guild.id, member.id, role.id, "role_added")
                    await member.add_roles(role, reason=reason)
                    return f"Gave {role.name} to {member.display_name}"
                if role not in member.roles:
                    return f"{member.display_name} doesn't have {role.name}"
                # works on anyone Discord allows, the owner and staff above the bot included (owner, 2026-12-08, audit 5 UX-104);
                # the role itself was checked above (below the bot and whoever saved it), and the removal cap still applies
                self._mass_cap(guild.id, "role_removed")
                self.remember_own(guild.id, member.id, role.id, "role_removed")
                await member.remove_roles(role, reason=reason)
                store.drop_timed_role(self.bot.storage_path, guild.id, member.id, role.id)  # its timer goes with it (audit 5, F-217)
                return f"Took {role.name} from {member.display_name}"
            if kind == "create_channel":
                return await self._create_channel(step, event, text, reason)
            if kind == "delete_channel":
                return await self._delete_channel(step, event, automation, text, reason)
            if kind == "temp_role":
                return await self._temp_role(options, event, automation, text, reason)
            if kind == "toggle_role":
                if member is None or not hasattr(member, "add_roles"):
                    raise StepError("The member is no longer in the server.")
                role = self._role(step, event)
                why = (unescaped_text(text)(options.get("reason") or "")[:400] or reason)[:500]
                if role in member.roles:
                    # taking it away follows Take a role's rules: the removal cap (audit 5, F-207; UX-104)
                    self._mass_cap(guild.id, "role_removed")
                    self.remember_own(guild.id, member.id, role.id, "role_removed")
                    await member.remove_roles(role, reason=why)
                    store.drop_timed_role(self.bot.storage_path, guild.id, member.id, role.id)  # its timer goes with it (audit 5, F-217)
                    event.objects["branch"] = "removed"
                    return f"Took {role.name} from {member.display_name}"
                self.remember_own(guild.id, member.id, role.id, "role_added")
                await member.add_roles(role, reason=why)
                event.objects["branch"] = "added"
                return f"Gave {role.name} to {member.display_name}"
            if kind == "set_nickname":
                if member is None or not hasattr(member, "edit"):
                    raise StepError("The member is no longer in the server.")
                if member.id == guild.owner_id or (guild.me is not None and member.top_role >= guild.me.top_role):
                    raise StepError("The bot can't rename someone at or above its highest role, or the server owner.")
                nick = unescaped_text(text)(options["nickname"])[:32] or None
                self.remember_own(guild.id, member.id, "nick")
                await member.edit(nick=nick, reason=reason)
                return f"Renamed {member.name} to {nick}"
            if kind == "rename_channel":
                channel = self._channel(step, event, automation)
                name = unescaped_text(text)(options["name"]).strip()[:100]
                if not name:
                    raise StepError("The new name came out empty.")
                if name == channel.name:
                    return f"#{channel.name} already has that name"
                if not self._channel_edit_allowed(channel):
                    return f"Skipped: #{channel.name} had its name or topic changed twice in the last 10 minutes, which is all Discord allows"
                await channel.edit(name=name, reason=reason)
                self._count_channel_edit(channel)
                return f"Renamed the channel to {name}"
            if kind in ("warn_member", "timeout_member", "kick_member"):
                return await self._moderate(kind, options, event, automation, text)
            if kind == "run_command":
                return await self._run_command(step, event, automation, text)
            if kind in ("lock", "unlock"):
                channel = self._channel(step, event, automation)
                overwrite = channel.overwrites_for(guild.default_role)
                overwrite.send_messages = False if kind == "lock" else None
                await channel.set_permissions(guild.default_role, overwrite=overwrite, reason=reason)
                return f"{'Locked' if kind == 'lock' else 'Unlocked'} #{channel.name}"
            if kind == "slowmode":
                channel = self._channel(step, event, automation)
                await channel.edit(slowmode_delay=int(options["seconds"]), reason=reason)
                return f"Set slowmode in #{channel.name} to {options['seconds']}s"
            if kind == "purge":
                channel = self._channel(step, event, automation)
                self._mass_cap(guild.id, "purged", int(options["count"]))  # counted up front: the most it may clear
                removed = await channel.purge(limit=int(options["count"]), check=lambda m: not m.pinned, reason=reason)
                return f"Cleared {len(removed)} messages in #{channel.name}"
            if kind in model.MUSIC_STEPS:
                return await self._music(step, event, automation, text)
        except discord.Forbidden as exc:
            # Some refusals are about the member, not the bot: no permission would help,
            # so the mod log isn't told to give one (audit 3 UX-58).
            code = getattr(exc, "code", 0)
            if code == 50007 or kind == "dm_member":  # a DM needs no bot permission: they closed their DMs
                raise StepError("Their DMs are closed, so the message wasn't sent.") from exc
            if code == 90001:
                raise StepError("That member has blocked the bot, so it couldn't react.") from exc
            channel = None
            try:
                channel = self._channel(step, event)
            except StepError:
                pass
            missing = access.missing_for_step(guild, step, channel)
            where = f" in #{channel.name}" if missing and channel is not None and getattr(channel, "name", None) else ""
            problem = (f"The bot is missing {', '.join(missing)}{where} for this block." if missing
                       else "Discord refused: the bot is missing a permission for this block, or the target is above its highest role.")
            await self._tell_missing(automation, guild, problem)
            raise StepError(problem) from exc
        except discord.HTTPException as exc:
            raise StepError(f"Discord refused: {exc.text or exc.status}"[:300]) from exc
        raise StepError("This step isn't supported yet.")



# "The bot comes online" (owner decision 2026-12-03): sent a few seconds after the
# ready, so the voice states are in; not again within ONLINE_EVERY seconds. At most
# STARTUP_VOICE_JOINS members already in voice count as joining again, per server.
ONLINE_DELAY_SECONDS = 5
ONLINE_EVERY = 300
STARTUP_VOICE_JOINS = 50


class Automations(commands.Cog):
    """When something happens in the server, check some conditions and do some steps."""

    automation = app_commands.Group(
        name="automation", description="Rules that make the bot act on its own when something happens.", guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.executor = DiscordExecutor(bot)
        self.engine = Engine(bot.storage_path, self.executor)
        self.engine.on_wait = self._wake_at
        self._wake_times: list[datetime] = []  # when short waits end (a heap); one task wakes for all of them
        self._wake_task: asyncio.Task | None = None
        self._wake_changed: asyncio.Event | None = None
        self._resume_runs: dict[int, asyncio.Task] = {}  # a server's resumed waits still going
        self._schedule_runs: dict[int, asyncio.Task] = {}  # a server's scheduled runs still going
        self._form_open: dict[tuple[int, int], bool] = {}  # (guild, form) -> open when last seen, for "A form opens or closes"
        self._online_task: asyncio.Task | None = None
        self._online_at = -1e9  # when "The bot comes online" last went out (monotonic)
        access.LOG_CHANNEL_OF = self._log_channel

    async def cog_load(self) -> None:
        command_catalog.bind(self.bot.tree)
        self.bot.add_dynamic_items(AutomationButton)
        self._waits.start()
        self._schedules.start()

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(AutomationButton)
        self._waits.cancel()
        self._schedules.cancel()
        if self._wake_task is not None:
            self._wake_task.cancel()
        if self._online_task is not None:
            self._online_task.cancel()
        self.engine.stop()

    async def pressed(self, interaction: discord.Interaction, automation_id: int) -> None:
        """Someone pressed a button an automation posted: run it for them."""
        guild = interaction.guild
        automation = store.get(self.bot.storage_path, guild.id, automation_id) if guild else None
        if automation is None or automation["rule"]["trigger"]["type"] != "button_pressed":
            await interaction.response.send_message("This button doesn't do anything any more.", ephemeral=True)
            return
        if not automation["active"] or not module_enabled(self.bot.storage_path, guild.id, MODULE):
            await interaction.response.send_message("This button is switched off right now.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        event = build_event("button_pressed", guild, member=interaction.user, channel=interaction.channel, by_bot=interaction.user.bot)
        result = await self.engine.consider(automation, event)
        if result is None:
            text = "Slow down: try again in a little while."
        elif result["status"] == "skipped":
            text = "You can't use this button right now."
        elif result["status"] in ("failed", "paused"):
            text = "Something went wrong. The server's admins can see why in the automation's run log."
        else:
            from utils.automations.variables import render

            text = render(automation["rule"]["trigger"]["options"].get("reply") or "Done!", event.values) or "Done!"
        await interaction.followup.send(text[:2000], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    WAIT_LOOP_SECONDS = 30

    def _wake_at(self, run_at: datetime) -> None:
        """A wait that ends before the loop next looks gets the bot woken up on
        time, so a 5 second wait takes 5 seconds. One task wakes for every short
        wait (not one task each). Only in memory: after a restart the loop picks
        them up. Resuming twice is safe (drop_pending claims each wait)."""
        if (run_at - datetime.now(timezone.utc)).total_seconds() >= self.WAIT_LOOP_SECONDS:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no running event loop: the loop picks it up
        heapq.heappush(self._wake_times, run_at)
        if self._wake_task is None or self._wake_task.done():
            self._wake_changed = asyncio.Event()
            self._wake_task = loop.create_task(self._wake_up())
        elif self._wake_changed is not None:
            self._wake_changed.set()  # it may be sooner than the one being slept for

    async def _wake_up(self) -> None:
        changed = self._wake_changed
        while self._wake_times:
            delay = (self._wake_times[0] - datetime.now(timezone.utc)).total_seconds() + 0.05
            if delay > 0:
                changed.clear()
                try:
                    await asyncio.wait_for(changed.wait(), timeout=delay)
                    continue  # a new wait came in: look at the soonest again
                except asyncio.TimeoutError:
                    pass
            now = datetime.now(timezone.utc)
            while self._wake_times and self._wake_times[0] <= now:
                heapq.heappop(self._wake_times)
            try:
                await self.resume_due()
            except Exception:  # noqa: BLE001 - the loop tries again
                LOGGER.exception("Resuming a short automation wait failed")

    @tasks.loop(seconds=WAIT_LOOP_SECONDS)
    async def _waits(self) -> None:
        try:
            await self.resume_due()
        except Exception:  # noqa: BLE001 - one bad wait must not stop the others
            LOGGER.exception("Resuming automation waits failed")
        try:
            await self.take_back_roles()
        except Exception:  # noqa: BLE001 - the next pass tries again
            LOGGER.exception("Taking back roles given for a while failed")

    async def take_back_roles(self, now: datetime | None = None) -> int:
        """Take off the roles "Add role for" gave whose time is up. This undoes the
        bot's own change, so it happens with the bot's permissions even when the
        automation was deleted or whoever published it left (owner, 2026-12-06).
        A member who left, a role that is gone or was taken off by hand: nothing
        to do. Discord refusing for good (missing permission, role now above the
        bot) drops it with a log line; anything else is tried again next pass."""
        path, taken = self.bot.storage_path, 0
        for row in store.due_timed_roles(path, now):
            guild = self.bot.get_guild(int(row["guild_id"]))
            member = guild.get_member(int(row["member_id"])) if guild is not None else None
            role = guild.get_role(int(row["role_id"])) if guild is not None else None
            if member is None or role is None or role not in member.roles:
                store.drop_timed_role(path, row["guild_id"], row["member_id"], row["role_id"])
                continue
            try:
                self.executor.remember_own(guild.id, member.id, role.id, "role_removed")
                await member.remove_roles(role, reason="Automation: the time for this role is up")
            except discord.Forbidden:
                LOGGER.warning("Could not take back role %s from %s in guild %s: missing permission", role.id, member.id, guild.id)
            except discord.HTTPException:
                LOGGER.warning("Taking back role %s from %s in guild %s failed; trying again next pass", role.id, member.id, guild.id, exc_info=True)
                continue
            store.drop_timed_role(path, row["guild_id"], row["member_id"], row["role_id"])
            taken += 1
        return taken

    @_waits.before_loop
    async def _wait_until_ready(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(seconds=60)
    async def _schedules(self) -> None:
        try:
            await self.run_schedules()
        except Exception:  # noqa: BLE001 - the next minute tries again
            LOGGER.exception("Running scheduled automations failed")
        try:
            await self.watch_forms()
        except Exception:  # noqa: BLE001
            LOGGER.exception("Watching forms for automations failed")

    @_schedules.before_loop
    async def _schedules_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def run_schedules(self, now: datetime | None = None) -> int:
        """Run the "On a schedule" automations that are due. A new or changed
        one first gets its next run time; a run missed while the bot was down
        happens once, and the next time counts from now."""
        from utils.automations import schedule

        now = now or datetime.now(timezone.utc)
        path = self.bot.storage_path
        states = store.schedule_states(path)
        due: dict[int, list[tuple[dict[str, Any], Event]]] = {}
        for guild_id, triggers in list(store.index(path).items()):
            for automation in triggers.get("schedule", []):
                options = automation["rule"]["trigger"].get("options", {})
                state = states.get(automation["id"])
                if state is None or state.get("relearn"):
                    # from the last tick, so a time that fell between it and this one isn't skipped
                    since = now if options.get("every") == "minutes" else now - timedelta(seconds=61)
                    last = state.get("last_at") if state else None
                    if last is not None and since <= last:
                        since = last  # never again at or before the time it last ran (audit 3 F-142)
                    state = {"done": False, "next_at": schedule.next_run(options, since)}
                    store.set_schedule(path, automation["id"], state["next_at"])
                if state["done"] or state["next_at"] is None or state["next_at"] > now:
                    continue
                following = schedule.next_run(options, state["next_at"])  # counted from when it was due, so it doesn't drift
                if following is not None and following <= now:
                    following = schedule.next_run(options, now)  # the bot was down: a missed run happens once
                store.set_schedule(path, automation["id"], following, now)  # first, so a crash can't run it twice
                guild = self.bot.get_guild(guild_id)
                if guild is None or not module_enabled(path, guild_id, MODULE):
                    continue
                event = build_event("schedule", guild, now=now)
                event.summary = "When the schedule fires: " + schedule.describe(options)
                due.setdefault(guild_id, []).append((automation, event))
        # Each server's runs go in a task of their own, so one server's slow run
        # (say, Discord making it wait out a rate limit) never holds up another
        # server's schedules (audit 3 F-115). A run still going next minute is
        # left to finish, and that server's new runs wait for it.
        started = []
        for guild_id, runs in due.items():
            previous = self._schedule_runs.get(guild_id)
            task = asyncio.get_running_loop().create_task(self._run_scheduled(guild_id, runs, previous))
            self._schedule_runs[guild_id] = task
            task.add_done_callback(lambda done, g=guild_id: self._forget_schedule_run(g, done))
            started.append(task)
        if not started:
            return 0
        done, _ = await asyncio.wait(started, timeout=SCHEDULE_WAIT_SECONDS)
        return sum(task.result() for task in done if not task.cancelled() and task.exception() is None)

    def _log_channel(self, guild: Any) -> Any:
        channel_id = get_logging_channel_id(self.bot.storage_path, guild.id)
        return guild.get_channel(channel_id) if channel_id else None

    def _forget_schedule_run(self, guild_id: int, task: asyncio.Task) -> None:
        if self._schedule_runs.get(guild_id) is task:
            del self._schedule_runs[guild_id]

    async def _run_scheduled(self, guild_id: int, runs: list[tuple[dict[str, Any], Event]], previous: asyncio.Task | None) -> int:
        """Run one server's due automations in order; how many ran without an error."""
        if previous is not None and not previous.done():
            await asyncio.wait([previous])
        ran = 0
        for automation, event in runs:
            try:
                await self.engine.run(automation, event)
                ran += 1
            except Exception:  # noqa: BLE001 - one automation must not hold up the rest
                LOGGER.exception("Scheduled automation %s in guild %s failed", automation["id"], guild_id)
        return ran

    def restore_event(self, guild: Any, saved: dict[str, Any]) -> Event:
        """An event put aside by a Wait, with its Discord objects looked up again."""
        ids = saved.get("ids", {})
        member = guild.get_member(int(ids["member"])) if ids.get("member") else None
        channel = (guild.get_channel(int(ids["channel"])) or guild.get_thread(int(ids["channel"]))) if ids.get("channel") else None
        role = guild.get_role(int(ids["role"])) if ids.get("role") else None
        facts = dict(saved.get("facts", {}))
        if member is not None:
            facts.update(member_facts(member, datetime.now(timezone.utc))[0])  # roles may have changed while it waited
        objects = {"guild": guild, "member": member, "channel": channel, "role": role, "message": None, "message_id": ids.get("message")}
        return Event(guild_id=guild.id, type=saved.get("type", ""), facts=facts, values=dict(saved.get("values", {})),
                     objects={k: v for k, v in objects.items() if v is not None or k == "message"}, depth=int(saved.get("depth", 0)),
                     summary=(saved.get("summary") or "") + " (after a wait)")

    async def resume_due(self, now: datetime | None = None) -> int:
        """Go on with the waits that are over. Each server's go in a task of
        their own, in order, so one server's slow run (a rate limit slept out,
        a slow Call chain) never holds up another server's waits (audit 4
        F-169). A server whose earlier waits are still going is left to them;
        its newer ones are picked up next time."""
        due: dict[int, list[dict[str, Any]]] = {}
        for pending in store.due_pending(self.bot.storage_path, now):
            due.setdefault(pending["guild_id"], []).append(pending)
        started = []
        for guild_id, waits in due.items():
            previous = self._resume_runs.get(guild_id)
            if previous is not None and not previous.done():
                continue
            task = asyncio.get_running_loop().create_task(self._resume_server(waits))
            self._resume_runs[guild_id] = task
            task.add_done_callback(lambda done, g=guild_id: self._forget_resume_run(g, done))
            started.append(task)
        if not started:
            return 0
        done, _ = await asyncio.wait(started, timeout=SCHEDULE_WAIT_SECONDS)
        return sum(task.result() for task in done if not task.cancelled() and task.exception() is None)

    @staticmethod
    def _switch_of(automation: dict[str, Any]) -> str:
        """The module whose switch an automation follows: a module customization
        follows its own module, not the Automations switch (audit 4 F-163)."""
        spot = builtins.parse_trigger(automation.get("builtin") or "")
        return builtins.BUILTINS[spot[0]]["module"] if spot else MODULE

    def _forget_resume_run(self, guild_id: int, task: asyncio.Task) -> None:
        if self._resume_runs.get(guild_id) is task:
            del self._resume_runs[guild_id]

    async def _resume_server(self, waits: list[dict[str, Any]]) -> int:
        """One server's waits that are over, in order; how many went on."""
        resumed = 0
        for pending in waits:
            # Each wait leaves the table only as it is handed on, and one that
            # fails is logged without holding up the rest (audit F-106).
            if not store.drop_pending(self.bot.storage_path, pending["id"]):
                continue
            automation = None
            try:
                guild = self.bot.get_guild(pending["guild_id"])
                automation = store.get(self.bot.storage_path, pending["guild_id"], pending["automation_id"]) if guild else None
                if guild is None or automation is None:
                    continue  # the server or the automation is gone
                event = self.restore_event(guild, pending["event"])
                if not automation["active"] or not module_enabled(self.bot.storage_path, guild.id, self._switch_of(automation)):
                    store.log_run(self.bot.storage_path, automation, "skipped", event.summary, {"error": "It was switched off while it waited, so the rest didn't run."})
                    continue
                await self.engine.resume(automation, event, pending["steps"])
                resumed += 1
            except Exception:  # noqa: BLE001 - one bad wait must not lose the others
                LOGGER.exception("Resuming wait %s of automation %s failed", pending["id"], pending["automation_id"])
                if automation is not None:
                    try:
                        store.log_run(self.bot.storage_path, automation, "failed", str(pending["event"].get("summary") or "")[:280] + " (after a wait)",
                                      {"error": "Something went wrong going on after the wait, so the rest didn't run."})
                    except Exception:  # noqa: BLE001 - the log is a courtesy
                        LOGGER.exception("Could not log the failed wait %s", pending["id"])
        return resumed

    # ---------- turning Discord events into automation events ----------

    def _listening(self, guild: Any, kind: str) -> bool:
        """Hot path: a dictionary lookup first, the module switch only when something listens.
        A module's customizations belong to that module, so the Automations switch doesn't
        apply to them (the module only reaches its spots while it is on)."""
        return (guild is not None and self.engine.wanted(guild.id, kind)
                and (builtins.is_socket(kind) or module_enabled(self.bot.storage_path, guild.id, MODULE)))

    def _by_bot(self, user: Any) -> bool:
        return is_bot(user)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not self._listening(message.guild, "message_sent"):
            return
        self.engine.dispatch(build_event("message_sent", message.guild, member=message.author, channel=message.channel, message=message,
                                         by_bot=self._by_bot(message.author)))

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if before.content == after.content or not self._listening(after.guild, "message_edited"):
            return
        self.engine.dispatch(build_event("message_edited", after.guild, member=after.author, channel=after.channel, message=after,
                                         by_bot=self._by_bot(after.author), extra_values={"message.before": discord.utils.escape_mentions(before.content or "")}))

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        if not self._listening(message.guild, "message_deleted"):
            return
        event = build_event("message_deleted", message.guild, member=message.author, channel=message.channel, message=message,
                            by_bot=self._by_bot(message.author) or self.executor.was_own(message.guild.id, message.id, "deleted"))
        event.objects["message"] = None  # gone: nothing can reply to it or react on it
        self.engine.dispatch(event)

    async def _reaction(self, payload: discord.RawReactionActionEvent, kind: str) -> None:
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        if not self._listening(guild, kind):
            return
        member = payload.member or guild.get_member(payload.user_id)
        if member is None:
            return
        channel = guild.get_channel(payload.channel_id) or guild.get_thread(payload.channel_id)
        own = self.bot.user is not None and payload.user_id == self.bot.user.id
        event = build_event(kind, guild, member=member, channel=channel, message_id=payload.message_id, content="", emoji=str(payload.emoji),
                            by_bot=own or member.bot)
        event.objects["message"] = None  # fetched only if a step needs it
        self.engine.dispatch(event)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        await self._reaction(payload, "reaction_added")

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        await self._reaction(payload, "reaction_removed")

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        from cogs import antiraid

        if self._listening(member.guild, "member_join") and not antiraid.turned_away(self.bot, member):
            self.engine.dispatch(build_event("member_join", member.guild, member=member))

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if self._listening(member.guild, "member_leave"):
            self.engine.dispatch(build_event("member_leave", member.guild, member=member,
                                             by_bot=self.executor.was_own(member.guild.id, member.id, "kicked")))

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        guild = after.guild
        if guild is None:
            return
        if before.roles != after.roles:
            # a timed role that came off early (by hand, a block, a role menu) loses its timer, so
            # the role given again later, for good, isn't taken back by the old one (audit 5, F-217)
            for role in before.roles:
                if role not in after.roles:
                    try:
                        store.drop_timed_role(self.bot.storage_path, guild.id, after.id, role.id)
                    except Exception:  # noqa: BLE001 - a database hiccup must not stop the event
                        LOGGER.exception("Could not drop the timer of role %s for %s", role.id, after.id)
        if guild.id not in store.index(self.bot.storage_path):
            return
        if before.roles != after.roles:
            gained = [r for r in after.roles if r not in before.roles]
            lost = [r for r in before.roles if r not in after.roles]
            for kind, roles in (("role_added", gained), ("role_removed", lost)):
                if roles and self._listening(guild, kind):
                    for role in roles:
                        own = self.executor.was_own(guild.id, after.id, role.id, kind)
                        self.engine.dispatch(build_event(kind, guild, member=after, role=role, by_bot=own))
        if before.premium_since is None and after.premium_since is not None and self._listening(guild, "boost_start"):
            self.engine.dispatch(build_event("boost_start", guild, member=after))
        if before.premium_since is not None and after.premium_since is None and self._listening(guild, "boost_stop"):
            self.engine.dispatch(build_event("boost_stop", guild, member=after))
        was, now = getattr(before, "timed_out_until", None), getattr(after, "timed_out_until", None)
        if was != now:
            stamp = datetime.now(timezone.utc)
            started = now is not None and now > stamp and (was is None or was <= stamp)
            ended = was is not None and was > stamp and (now is None or now <= stamp)
            kind = "timeout_started" if started else "timeout_ended" if ended else None
            if kind and self._listening(guild, kind):
                self.engine.dispatch(build_event(kind, guild, member=after, by_bot=self.executor.was_own(guild.id, after.id, "case")))
        if before.nick != after.nick and self._listening(guild, "nickname_changed"):
            own = self.executor.was_own(guild.id, after.id, "nick")
            self.engine.dispatch(build_event("nickname_changed", guild, member=after, by_bot=own, extra_values={
                "nickname.before": _plain(before.nick or before.name), "nickname.after": _plain(after.nick or after.name)}))

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User | discord.Member) -> None:
        if self._listening(guild, "member_banned"):
            self.engine.dispatch(build_event("member_banned", guild, member=user))

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User) -> None:
        if self._listening(guild, "member_unbanned"):
            self.engine.dispatch(build_event("member_unbanned", guild, member=user))

    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread) -> None:
        if self._listening(thread.guild, "thread_created"):
            owner = thread.owner or (thread.guild.get_member(thread.owner_id) if thread.owner_id else None)
            self.engine.dispatch(build_event("thread_created", thread.guild, member=owner, channel=thread,
                                             by_bot=owner is not None and self._by_bot(owner)))

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        if self._listening(channel.guild, "channel_created"):
            self.engine.dispatch(build_event("channel_created", channel.guild, channel=channel, by_bot=hooks.is_bot_channel(channel.guild.id, channel)))

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if self._listening(channel.guild, "channel_deleted"):
            self.engine.dispatch(build_event("channel_deleted", channel.guild, channel=channel, by_bot=hooks.is_bot_channel(channel.guild.id, channel)))

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Move each server's /autorole roles into an automation, once (utils/automations/migrate_autoroles.py),
        then tell automations the bot came online."""
        from utils.automations.migrate_autoroles import migrate_bot

        try:
            migrate_bot(self.bot)
        except Exception:  # noqa: BLE001 - startup must go on
            LOGGER.exception("Moving /autorole roles to automations failed")
        if self._online_task is None or self._online_task.done():
            self._online_task = asyncio.create_task(self.came_online(), name="automations-online")

    async def came_online(self, *, delay: float = ONLINE_DELAY_SECONDS) -> int:
        """"The bot comes online" for every server listening, and "A member joins
        a voice channel" again for members already in voice, for the automations
        that asked (their startup switch). At most every ONLINE_EVERY seconds:
        Discord can send several readies when the connection is shaky.
        Returns how many events were sent."""
        await asyncio.sleep(delay)
        now = time.monotonic()
        if now - self._online_at < ONLINE_EVERY:
            return 0
        self._online_at = now
        sent = 0
        index = store.index(self.bot.storage_path)
        for guild in list(getattr(self.bot, "guilds", [])):
            if guild.id not in index:
                continue
            try:
                if self._listening(guild, "bot_online"):
                    self.engine.dispatch(build_event("bot_online", guild))
                    sent += 1
                if self._listening(guild, "voice_join") and any(
                        (a["rule"].get("trigger", {}).get("options") or {}).get("startup")
                        for a in store.listening(self.bot.storage_path, guild.id, "voice_join")):
                    sent += self._startup_voice_joins(guild)
            except Exception:  # noqa: BLE001 - one server must not stop the rest
                LOGGER.exception("Could not tell automations in guild %s that the bot came online", guild.id)
        return sent

    def _startup_voice_joins(self, guild: Any) -> int:
        count = 0
        for channel in [*getattr(guild, "voice_channels", []), *getattr(guild, "stage_channels", [])]:
            for member in channel.members:
                if member.bot or count >= STARTUP_VOICE_JOINS:
                    continue
                event = build_event("voice_join", guild, member=member, channel=channel)
                event.facts["startup"] = True
                event.summary = f"{getattr(member, 'display_name', member)} was already in #{channel.name} when the bot came online"[:300]
                self.engine.dispatch(event)
                count += 1
        return count

    @commands.Cog.listener()
    async def on_automation_hook(self, kind: str, guild: Any, member: Any = None, channel: Any = None,
                                 values: dict[str, Any] | None = None, facts: dict[str, Any] | None = None, by_bot: bool = False,
                                 depth: int = 0, message: Any = None) -> None:
        """Other features tell automations what happened through
        bot.dispatch("automation_hook", ...) (see utils/automations/hooks.py)."""
        if guild is None or guild.id not in store.index(self.bot.storage_path) or not self._listening(guild, kind):
            return
        if not hasattr(member, "roles"):
            member = None  # someone no longer in the server (a ban): no member steps
        if kind == "case_recorded" and member is not None and self.executor.was_own(guild.id, member.id, "case"):
            by_bot = True
        event = build_event(kind, guild, member=member, channel=channel, message=message, by_bot=by_bot, extra_values=values)
        event.facts.update(facts or {})
        event.depth = depth  # set off by an automation's step: one level deeper (hooks.RUNNING)
        self.engine.dispatch(event)

    async def module_gate(self, guild: Any, kind: str, mode: str, *, member: Any = None, channel: Any = None, message: Any = None,
                          values: dict[str, Any] | None = None) -> bool:
        """A module asks its gate whether to act (utils/automations/hooks.py gate). True: act."""
        try:
            if guild is None or not self._listening(guild, kind):
                return True
            if not hasattr(member, "roles"):
                member = None
            event = build_event(kind, guild, member=member, channel=channel, message=message, extra_values=values)
        except Exception:  # noqa: BLE001 - failing open
            LOGGER.exception("Could not ask a module gate in guild %s", getattr(guild, "id", "?"))
            return True
        return await self.engine.gate(event, mode)

    def command_event(self, kind: str, interaction: Any, command: Any, *, error: str | None = None, error_text: str = "") -> Event:
        """The event of a command someone used: who, where, the options they typed and how it went."""
        guild = interaction.guild
        member = interaction.user if hasattr(interaction.user, "roles") else guild.get_member(interaction.user.id)
        facts, values, objects, summary = command_catalog.context(interaction, command, guild, error=error, error_text=error_text,
                                                                  before=kind == "command_before")
        bot_channels = [guild.get_channel(int(c)) for c in get_guild_settings(self.bot.storage_path, guild.id).get("bot_channels") or []]
        values["command.where"] = ", ".join(c.mention for c in bot_channels if c is not None) or "any channel"
        event = build_event(kind, guild, member=member, channel=interaction.channel, extra_values=values)
        event.facts.update(facts)
        event.objects.update(objects)
        who = getattr(member, "display_name", None) or getattr(interaction.user, "name", "someone")
        where = f" in #{interaction.channel.name}" if getattr(interaction.channel, "name", None) else ""
        event.summary = f"{who} used {summary}{where}" + (f" ({facts['command_result']})" if facts.get("command_result", "worked") != "worked" else "")
        return event

    async def before_command(self, interaction: Any, command: Any) -> bool:
        """Whether a "A command is about to run" automation blocks this use of a
        command. Called from the command tree's check (main.py) before the
        command runs; tells the person privately when it does. Fails open."""
        guild = interaction.guild
        try:
            if guild is None or not interaction.is_guild_integration() or not self._listening(guild, "command_before"):
                return False
            if not command_catalog.blockable(command_catalog.command_name(command)):
                return False
            event = self.command_event("command_before", interaction, command)
        except Exception:  # noqa: BLE001 - failing open
            LOGGER.exception("Could not check command automations")
            return False
        block = await self.engine.decide(event)
        if block is None:
            return False
        try:
            embed = self.bot.embeds.warning_embed("Not Now", block["message"] or "An automation in this server stopped this command.")
            await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass  # still blocked; Discord shows the person that the command didn't answer
        hooks.command_used(self.bot, interaction, command, "blocked", f"blocked by {block['automation']}")
        return True

    async def before_tag(self, interaction: Any, tag: dict[str, Any]) -> bool:
        """Whether a "A tag is about to run" automation blocks this use of a tag
        (cogs/tags.py asks before posting it). Tells the person privately. Fails open."""
        guild = interaction.guild
        try:
            if guild is None or not self._listening(guild, "tag_before"):
                return False
            member = interaction.user if hasattr(interaction.user, "roles") else guild.get_member(interaction.user.id)
            running = hooks.RUNNING.get()  # an automation ran /tag: one level deeper, as its other events (audit 5, F-253)
            event = build_event("tag_before", guild, member=member, channel=interaction.channel, extra_values=hooks.tag_values(tag),
                                by_bot=running is not None)
            if running is not None:
                event.depth = running + 1
            event.facts.update(hooks.tag_facts(tag))
            who = getattr(member, "display_name", None) or getattr(interaction.user, "name", "someone")
            event.summary = f"{who} used the tag {tag.get('name')}"
        except Exception:  # noqa: BLE001 - failing open
            LOGGER.exception("Could not check tag automations")
            return False
        block = await self.engine.decide(event)
        if block is None:
            return False
        try:
            embed = self.bot.embeds.warning_embed("Not Now", block["message"] or "An automation in this server stopped this tag.")
            await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass
        return True

    async def before_form(self, guild: Any, form: dict[str, Any], user_id: int, answers: list[dict[str, Any]]) -> str | None:
        """Whether a "Someone is about to send a form" automation refuses these answers: its message, or None.
        utils/forms_service.py respond() asks before taking them. Fails open."""
        try:
            if guild is None or not self._listening(guild, "form_before"):
                return None
            member = None if form.get("options", {}).get("anonymous") else guild.get_member(int(user_id))
            values, facts = hooks.form_context(form, answers)
            event = build_event("form_before", guild, member=member, extra_values=values)
            event.facts.update(facts)
            event.summary = f"{getattr(member, 'display_name', 'Someone')} sent the form {form.get('title')}"
        except Exception:  # noqa: BLE001 - failing open
            LOGGER.exception("Could not check form automations")
            return None
        block = await self.engine.decide(event)
        if block is None:
            return None
        return block["message"] or "An automation in this server stopped these answers."

    async def watch_forms(self) -> int:
        """"A form opens or closes": each minute, every form of the servers listening for it is checked
        against how it was last seen. Seeing a form the first time (or after a restart) fires nothing."""
        from utils import forms as form_store

        fired = 0
        for guild_id in store.index(self.bot.storage_path):
            guild = self.bot.get_guild(guild_id)
            if guild is None or not self._listening(guild, "form_open_changed"):
                continue
            for form in form_store.list_forms(self.bot.storage_path, guild.id):
                is_open, why = form_store.is_open(form, form.get("responses") or 0)
                key = (guild.id, form["id"])
                before = self._form_open.get(key)
                self._form_open[key] = is_open
                if before is None or before == is_open:
                    continue
                if is_open:
                    why = "it was opened"
                hooks.form_open_changed(self.bot, guild, form, is_open, why.removeprefix("This form ").rstrip(".") if not is_open else why)
                fired += 1
        return fired

    @commands.Cog.listener()
    async def on_automation_command(self, interaction: Any, command: Any, error: str | None = None, error_text: str = "") -> None:
        """A command someone used has finished, or was refused or blocked (utils/automations/hooks.py command_used)."""
        if not self._listening(interaction.guild, "command_used"):
            return
        self.engine.dispatch(self.command_event("command_used", interaction, command, error=error, error_text=error_text))

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        guild = member.guild
        if guild is None or guild.id not in store.index(self.bot.storage_path) or before.channel == after.channel:
            return
        if before.channel is None:
            kind, channel = "voice_join", after.channel
        elif after.channel is None:
            kind, channel = "voice_leave", before.channel
        else:
            kind, channel = "voice_move", after.channel
        if self._listening(guild, kind):
            extra = {"voice.before": _plain(before.channel.name)} if kind == "voice_move" else None
            own = self.executor.was_own(guild.id, member.id, "voice")
            self.engine.dispatch(build_event(kind, guild, member=member, channel=channel, by_bot=member.bot or own, extra_values=extra))

    # ---------- /automation ----------

    async def _pick(self, interaction: discord.Interaction, name: str) -> dict[str, Any] | None:
        entry = store.find(self.bot.storage_path, interaction.guild.id, name)
        if entry is not None and entry.get("builtin"):
            entry = None  # a module customization is changed with its module, not as an automation
        if entry is None:
            await self.bot.embeds.error_interaction(interaction, "Not Found", "There is no automation with that name here. See `/automation list`.", ephemeral=True)
        return entry

    async def _names(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []
        entries = [e for e in store.list_for_guild(self.bot.storage_path, interaction.guild.id) if not e.get("builtin")]
        return [app_commands.Choice(name=e["name"][:100], value=e["name"][:100]) for e in entries if current.lower() in e["name"].lower()][:25]

    def _website_line(self, guild_id: int) -> str:
        where = site_link(self.bot, "the website", f"/app/{guild_id}/automations")
        return f"Build and change automations on {where}." if where else "Automations are built on the bot's website."

    @automation.command(name="list", description="List this server's automations.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def list_automations(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        entries = [e for e in store.list_for_guild(self.bot.storage_path, guild.id) if not e.get("builtin")]  # automations only
        stats = store.run_stats(self.bot.storage_path, guild.id)
        names = {str(c.id): c.name for c in guild.channels} | {str(r.id): r.name for r in guild.roles}
        lines = []
        for entry in entries:
            state = "🟢" if entry["active"] else ("⏸️" if entry["paused_reason"] else "⚪")
            runs = stats.get(entry["id"], {}).get("today", 0)
            if not entry["published"]:  # a draft never ran: say so instead of an empty summary (audit 3 UX-61)
                lines.append(f"📝 **{_plain(entry['name'])}** · Draft, not published yet: publish it on the website to make it run")
                continue
            line = f"{state} **{_plain(entry['name'])}** · {runs} run{'s' if runs != 1 else ''} today"
            if entry["draft"] is not None:
                line += " · Unpublished changes"
            line += f"\n> {model.summary(entry['rule'], names)[:200]}"
            if entry["paused_reason"]:
                line += f"\n> ⏸️ {entry['paused_reason'][:150]}"
            lines.append(line)
        text = "\n".join(lines) or "No automations yet."
        if not module_enabled(self.bot.storage_path, guild.id, MODULE):
            text = "⚠️ The Automations module is turned off in this server, so none of these run.\n\n" + text
        text += "\n\n" + self._website_line(guild.id)
        title = f"Automations ({len(entries)}/{tiers.limit('automations', guild.id)})"
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed(title, text[:4000]), ephemeral=True)

    @automation.command(name="new", description="Make an automation from a template. For anything bigger, use the website.")
    @app_commands.describe(
        template="Which template.", name="A name for it (default: the template's).", channel="The channel the template asks for.",
        role="The role the template asks for.", text="The word or phrase the template looks for.", message="What the bot should say.",
    )
    @app_commands.checks.has_permissions(manage_guild=True)
    async def new(self, interaction: discord.Interaction, template: str, name: str | None = None,
                  channel: discord.TextChannel | discord.VoiceChannel | discord.StageChannel | None = None,
                  role: discord.Role | None = None, text: app_commands.Range[str, 1, 500] | None = None,
                  message: app_commands.Range[str, 1, 2000] | None = None) -> None:
        guild, member = interaction.guild, interaction.user
        found = templates.get(template) or next((t for t in templates.TEMPLATES if t["name"].lower() == template.lower()), None)
        if found is None:
            await self.bot.embeds.error_interaction(interaction, "Unknown Template", "Pick one of the templates from the list.", ephemeral=True)
            return
        values = {"channel": channel.id if channel else None, "role": role.id if role else None, "text": text,
                  "message": message.replace("\\n", "\n") if message else None}
        try:
            rule = model.validate_rule(templates.fill(found["key"], values))
        except (templates.TemplateError, model.RuleError) as exc:
            asks = ", ".join(f"`{a['slot']}` ({a['label'].lower()})" for a in found["ask"] if not a.get("optional"))
            await self.bot.embeds.error_interaction(interaction, "Something's Missing", f"{exc}\nThis template needs: {asks or 'nothing'}.", ephemeral=True)
            return
        problems = access.editor_problems(guild, member, rule, self.bot.storage_path)
        if problems:
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", problems[0], ephemeral=True)
            return
        first = not store.list_for_guild(self.bot.storage_path, guild.id)
        try:
            saved = store.save(self.bot.storage_path, guild.id, name or found["name"], rule, member.id)
        except store.AutomationError as exc:
            await self.bot.embeds.error_interaction(interaction, "Not Saved", str(exc), ephemeral=True)
            return
        if first and not get_guild_settings(self.bot.storage_path, guild.id).get("automations_enabled"):
            update_guild_settings(self.bot.storage_path, guild.id, {"automations_enabled": True})
        await access.tell_risky_publish(guild, member, saved, rule, None)  # like the website's publish (audit 5, F-218)
        names = {str(c.id): c.name for c in guild.channels} | {str(r.id): r.name for r in guild.roles}
        lines = [f"**{_plain(saved['name'])}** is on.", f"> {model.summary(rule, names)[:300]}"]
        if not module_enabled(self.bot.storage_path, guild.id, MODULE):  # switched off on the website (audit UX-52)
            lines[0] += " The Automations module is off in this server, so it won't run until that is on too."
        lines += [f"⚠️ {w}" for w in access.bot_warnings(guild, rule)]
        where = site_link(self.bot, "the website", f"/app/{guild.id}/automations/{saved['id']}")
        lines.append(f"Try it with `/automation test`, change it on {where}." if where else "Try it with `/automation test`.")
        await self.bot.embeds.success_interaction(interaction, "Automation Created", "\n".join(lines), ephemeral=True)

    @new.autocomplete("template")
    async def _templates(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        words = current.lower().split()
        hits = [t for t in templates.TEMPLATES if all(w in (t["name"] + " " + t["category"]).lower() for w in words)]
        return [app_commands.Choice(name=f"{t['category']}: {t['name']}"[:100], value=t["key"]) for t in hits][:25]

    @automation.command(name="button", description="Post the button of a \"When a button is pressed\" automation in a channel.")
    @app_commands.describe(name="Which automation.", channel="Where to post the button.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def button(self, interaction: discord.Interaction, name: str, channel: discord.TextChannel) -> None:
        entry = await self._pick(interaction, name)
        if entry is None:
            return
        if entry["rule"]["trigger"]["type"] != "button_pressed":
            await self.bot.embeds.error_interaction(interaction, "Not a Button", "That automation doesn't start with \"When a button is pressed\".", ephemeral=True)
            return
        try:
            await post_button(entry, interaction.guild, channel, interaction.user, self.bot.storage_path)
        except StepError as exc:
            await self.bot.embeds.error_interaction(interaction, "Not Posted", str(exc), ephemeral=True)
            return
        await self.bot.embeds.success_interaction(interaction, "Button Posted", f"The button for **{_plain(entry['name'])}** is in {channel.mention}.", ephemeral=True)

    button.autocomplete("name")(_names)

    @automation.command(name="toggle", description="Switch an automation on or off.")
    @app_commands.describe(name="Which automation.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def toggle(self, interaction: discord.Interaction, name: str) -> None:
        entry = await self._pick(interaction, name)
        if entry is None:
            return
        turn_on = not entry["active"]
        if turn_on:
            # Whoever switches it on must be able to do its steps themselves too (audit F-85).
            problem = access.runtime_problem(self.bot.storage_path, interaction.guild, entry) or next(
                iter(access.editor_problems(interaction.guild, interaction.user, entry["rule"], self.bot.storage_path)), None)
            if problem:
                await self.bot.embeds.error_interaction(interaction, "Can't Switch On", problem, ephemeral=True)
                return
        try:
            store.set_enabled(self.bot.storage_path, interaction.guild.id, entry["id"], turn_on)
        except store.AutomationError as exc:
            await self.bot.embeds.error_interaction(interaction, "Can't Switch On", str(exc), ephemeral=True)
            return
        note = "" if module_enabled(self.bot.storage_path, interaction.guild.id, MODULE) else "\nThe Automations module is off in this server, so it won't run until that is on too."
        await self.bot.embeds.success_interaction(
            interaction, "Automation Switched", f"**{_plain(entry['name'])}** is now {'on' if turn_on else 'off'}.{note}", ephemeral=True)

    toggle.autocomplete("name")(_names)

    @automation.command(name="log", description="The last runs of an automation, and what each step did.")
    @app_commands.describe(name="Which automation.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def log(self, interaction: discord.Interaction, name: str) -> None:
        entry = await self._pick(interaction, name)
        if entry is None:
            return
        lines = []
        for run in store.runs(self.bot.storage_path, interaction.guild.id, entry["id"], 10):
            moment = datetime.strptime(run["at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            line = f"{STATUS_ICONS.get(run['status'], '•')} {discord.utils.format_dt(moment, 'R')} · {_plain(run['trigger'])[:80]}"
            detail = run["detail"]
            failed = [c for c in detail.get("conditions", []) if not c["passed"]]
            if run["status"] == "skipped" and failed:
                line += f"\n> Condition not met: {failed[0]['label']} ({failed[0]['why']})"
            for step in detail.get("steps", []):
                if not step.get("ok"):
                    line += f"\n> {step['label']}: {_plain(step['result'])[:120]}"
            if detail.get("error"):
                line += f"\n> {_plain(detail['error'])[:150]}"
            lines.append(line)
        text = "\n".join(lines) or "It hasn't run yet."
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed(f"Runs of {entry['name'][:200]}", text[:4000]), ephemeral=True)

    log.autocomplete("name")(_names)

    @automation.command(name="test", description="Try an automation on yourself, here. Without for_real it only says what it would do.")
    @app_commands.describe(name="Which automation.", for_real="Actually do the steps, with you as the member (default: no).")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def test(self, interaction: discord.Interaction, name: str, for_real: bool = False) -> None:
        entry = await self._pick(interaction, name)
        if entry is None:
            return
        event = sample_event(entry, interaction.guild, interaction.user, interaction.channel, self.bot.storage_path)
        if for_real:
            # Running it for real needs the invoker's own permissions for its steps too (audit F-85),
            # and only what was published runs for real; a draft can still be tried as a dry run (audit 3 F-129).
            problem = store.unfinished(entry) or access.runtime_problem(self.bot.storage_path, interaction.guild, entry) or next(
                iter(access.editor_problems(interaction.guild, interaction.user, entry["rule"], self.bot.storage_path)), None)
            if problem:
                await self.bot.embeds.error_interaction(interaction, "Can't Run", problem, ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
        result = await self.engine.run(entry, event, dry=not for_real)
        if result is None:
            await self.bot.embeds.error_interaction(interaction, "Try Again Soon", "You set this automation off often in the last minute. Try again in a minute.", ephemeral=True)
            return
        lines = [f"{'✅' if c['passed'] else '❌'} {c['label']}: {c['why']}" for c in result["detail"].get("conditions", [])]
        lines += [f"{'▶️' if s.get('ok') else '⚠️'} {_plain(s['result'])[:200]}" for s in result["detail"].get("steps", [])]
        if result["detail"].get("error"):
            lines.append(_plain(result["detail"]["error"]))
        if result["status"] == "skipped":
            lines.append("The conditions didn't pass for you here, so no steps ran.")
        title = ("Ran " if for_real else "Dry Run of ") + entry["name"][:200]
        embed = self.bot.embeds.info_embed(title, "\n".join(lines)[:4000] or "Nothing to show.")
        await self.bot.embeds.respond(interaction, embed=embed, ephemeral=True)

    test.autocomplete("name")(_names)

async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Automations(bot))
