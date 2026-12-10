from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils import health
from utils.numbers import is_digits
from utils.checks import may_manage_channel, server_permissions
from utils.automations import hooks
from utils.cases import add_case, count_cases
from utils.website import site_link
from utils.durations import format_duration, parse_duration
from utils.automations import command_runner
from utils.tempbans import add_tempban, due_tempbans, remove_tempban
from utils.settings import (
    dm_on_mod_action_enabled,
    get_guild_settings,
    get_mod_log_channel_id,
    is_mod_log_enabled,
    is_mod_log_event_enabled,
    update_guild_settings,
)
from utils.modules import enabled_in
from utils.sticky_roles import pop_roles as pop_sticky_roles
from utils.sticky_roles import save_roles as save_sticky_roles
from utils.warnings import add_warning, clear_warnings, count_warnings, get_warning, list_warnings, remove_warning

LOGGER = logging.getLogger(__name__)

MAX_TIMEOUT = timedelta(days=28)

MASS_ACTION_DELAY_SECONDS = 0.5
MASS_ACTION_PROGRESS_INTERVAL = 10
MAX_MASS_ACTION_TARGETS = 300
# A reason goes into an embed and into Discord's audit log, which keeps 512 characters
# including the moderator's name in front of it.
MAX_REASON_LENGTH = 400

PRUNE_MODE_CHOICES = [
    app_commands.Choice(name="Only the default roles", value="default"),
    app_commands.Choice(name="Has the role", value="specific"),
    app_commands.Choice(name="Lacks the role", value="exclude"),
]
ROLE_ACTION_CHOICES = [
    app_commands.Choice(name="Add", value="add"),
    app_commands.Choice(name="Remove", value="remove"),
]


class ConfirmView(discord.ui.View):
    """Generic Confirm/Cancel view for destructive actions - replaces the old
    bot's "type yes to confirm" plain-message prompts, which don't map to
    slash commands well.

    Either await `wait()` and read `value`, or pass `on_confirm` (and
    `on_cancel`, also run on timeout) so the command can return at once."""

    def __init__(self, *, author_id: int, timeout: float = 30.0, on_confirm=None, on_cancel=None) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.value: bool | None = None
        self.message: discord.Message | None = None
        self.confirmed_action, self.cancelled_action = on_confirm, on_cancel

        confirm_button = discord.ui.Button(label="Confirm", style=discord.ButtonStyle.danger)
        confirm_button.callback = self._on_confirm
        cancel_button = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        cancel_button.callback = self._on_cancel
        self.add_item(confirm_button)
        self.add_item(cancel_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This confirmation isn't yours.", ephemeral=True)
            return False
        return True

    async def _finish(self, interaction: discord.Interaction, value: bool) -> None:
        self.value = value
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)
        self.stop()
        action = self.confirmed_action if value else self.cancelled_action
        if action is not None:
            await action()

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        await self._finish(interaction, True)

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        await self._finish(interaction, False)

    async def on_timeout(self) -> None:
        self.value = False
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass
        if self.cancelled_action is not None:
            await self.cancelled_action()


POLL_NUMBER_EMOJIS = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣")
POLL_MAX_HOURS = 7 * 24
POLL_DEFAULT = "1d"


def poll_hours(text: str | None) -> int | None:
    """Whole hours a poll stays open (Discord counts poll lengths in hours),
    rounded up: from 1 hour to 7 days. None if `text` isn't a duration in that range."""
    delta = parse_duration((text or POLL_DEFAULT).strip())
    if delta is None or delta.total_seconds() <= 0:
        return None
    hours = -(-int(delta.total_seconds()) // 3600)
    return hours if hours <= POLL_MAX_HOURS else None


MAX_SLOWMODE_SECONDS = 21600  # Discord's limit: six hours


def parse_slowmode(value: str) -> int | None:
    """Seconds for a slowmode option: "off"/"0" is 0, a bare number is seconds,
    otherwise a duration like 10s or 2m. None if it isn't one or is over 6 hours."""
    text = (value or "").strip().lower()
    if text in ("off", "none", "0"):
        return 0
    if is_digits(text):
        seconds = int(text)
    else:
        delta = parse_duration(text)
        if delta is None:
            return None
        seconds = int(delta.total_seconds())
    return seconds if 0 <= seconds <= MAX_SLOWMODE_SECONDS else None


def format_seconds(seconds: int) -> str:
    parts = [(seconds // 3600, "h"), (seconds % 3600 // 60, "m"), (seconds % 60, "s")]
    return " ".join(f"{amount}{unit}" for amount, unit in parts if amount) or "0s"


class Moderation(commands.Cog):
    """Moderation commands: member actions, channel/message cleanup, and mass
    role management."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self._process_due_tempbans.start()

    async def cog_unload(self) -> None:
        self._process_due_tempbans.cancel()

    @tasks.loop(seconds=60)
    async def _process_due_tempbans(self) -> None:
        # tasks.loop stops for good on any error that is not a dropped connection, and bans that
        # should have ended would then quietly last forever: nothing may escape a pass.
        try:
            due = due_tempbans(self.bot.storage_path)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Could not read the tempbans that are due; trying again in a minute")
            return
        for entry in due:
            try:
                await self._expire_tempban(entry)
            except Exception:  # noqa: BLE001
                LOGGER.exception("Ending the tempban of user %s in guild %s failed", entry.get("user_id"), entry.get("guild_id"))

    async def _expire_tempban(self, entry: dict) -> None:
        guild = self.bot.get_guild(entry["guild_id"])
        if guild is None:
            # Bot is no longer in that guild - the schedule can't be honored.
            remove_tempban(self.bot.storage_path, entry["guild_id"], entry["user_id"])
            return

        try:
            await guild.unban(
                discord.Object(id=entry["user_id"]),
                reason=f"Tempban expired (banned by moderator {entry['moderator_id']})",
            )
        except discord.NotFound:
            pass  # already unbanned manually - nothing left to do
        except discord.Forbidden:
            # Retrying every minute won't grant us the permission; drop the
            # row and leave a trail instead of spinning forever.
            LOGGER.warning("Cannot unban user %s in guild %s (missing permissions)", entry["user_id"], guild.id)
        except discord.HTTPException as exc:
            LOGGER.warning("Transient error unbanning user %s in guild %s: %s", entry["user_id"], guild.id, exc)
            return  # keep the row; retry next tick

        remove_tempban(self.bot.storage_path, entry["guild_id"], entry["user_id"])

        target = await self._fetch_user_quiet(entry["user_id"])
        if target is not None:
            await self._log_mod_action(
                guild, event="ban", title="🔓 Tempban Expired", color=self.bot.embeds.success_color,
                target=target, moderator=self.bot.user, reason=entry["reason"] or None,
            )

    @_process_due_tempbans.before_loop
    async def _before_tempban_loop(self) -> None:
        await self.bot.wait_until_ready()

    def _invoker_outranks(self, interaction: discord.Interaction, target: discord.Member) -> bool:
        """True if the invoking moderator is allowed to act on `target` by role
        hierarchy: the server owner outranks everyone, otherwise the invoker's
        top role must be strictly above the target's. Discord's own moderation
        UI enforces the same rule; without this, anyone with e.g. Kick Members
        could kick mods ranked above them as long as the target sat below the
        *bot's* top role."""
        if interaction.guild.owner_id == interaction.user.id:
            return True
        if target.id == interaction.guild.owner_id:
            return False  # nobody outranks the owner, whatever roles the owner does or does not hold
        own_top = getattr(interaction.user, "top_role", None)  # a plain User (no roles) outranks nobody
        return own_top is not None and own_top > target.top_role

    def _as_member(self, interaction: discord.Interaction, user: discord.abc.User) -> discord.Member | None:
        """`user` as a member of this server, or None once they have left."""
        if isinstance(user, discord.Member):
            return user
        return interaction.guild.get_member(user.id)

    async def _refuse_by_rank(self, interaction: discord.Interaction, member: discord.Member | None) -> bool:
        """Tell the moderator and return True when `member` ranks at or above
        them or the bot. Someone who already left has no rank to check."""
        if member is None:
            return False
        if member.top_role >= interaction.guild.me.top_role:
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", "That member's highest role is above (or equal to) mine.", ephemeral=True)
            return True
        if not self._invoker_outranks(interaction, member):
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", "That member's highest role is above (or equal to) yours.", ephemeral=True)
            return True
        return False

    def _role_problem(self, interaction: discord.Interaction, role: discord.Role, *, automatic: bool = False) -> str | None:
        """Why the invoker may not have the bot hand out (or take away) `role`,
        or None when they may. Discord never lets someone with Manage Roles
        touch a role at or above their own; the bot must not do it for them.
        `automatic` is for roles given without anyone choosing each time:
        those may not carry moderation permissions at all."""
        if role.is_default() or role.managed:
            return "That role can't be given or removed by a bot."
        if role >= interaction.guild.me.top_role:
            return "That role is above (or equal to) my highest role."
        if interaction.guild.owner_id != interaction.user.id and role >= interaction.user.top_role:
            return "That role is above (or equal to) your highest role."
        if automatic and self._role_is_elevated(role):
            return "That role carries moderation permissions, so it can't be given out automatically."
        return None

    def _appeal_note(self, guild: discord.Guild) -> str:
        """A line for ban DMs pointing at the appeal form, when this server
        takes appeals and the bot has a website to host the form."""
        settings = get_guild_settings(self.bot.storage_path, guild.id)
        link = site_link(self.bot, "Appeal this ban", f"/appeal/{guild.id}")
        return f"\n\nIf you think this was a mistake: {link}." if settings.get("appeals_enabled") and link else ""

    async def _try_dm(self, user: discord.abc.User, embed: discord.Embed, *, guild_id: int | None = None) -> bool:
        """DM someone, quietly. True if the message went out.
        Guild-scoped DMs (kick/ban/mute/warn notices) can be turned off per
        guild; pass no guild_id for DMs that aren't moderation notices."""
        if guild_id is not None and not dm_on_mod_action_enabled(self.bot.storage_path, guild_id):
            return False
        if guild_id is not None and not command_runner.dm_allowed(guild_id):
            return False  # run by an automation over its DM caps (audit 5, F-214)
        try:
            await user.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            return False
        return True

    async def _take_back_dm(self, user: discord.abc.User, guild: discord.Guild, action: str, notified: bool) -> None:
        """The notice DM goes out before a kick or ban, while the member still
        shares a server with the bot. When the action then fails, say so, so
        they don't believe they were removed."""
        if notified:
            await self._try_dm(
                user,
                self.bot.embeds.info_embed("Correction", f"You were **not** {action} from **{guild.name}** after all. Please ignore the previous message."),
            )

    async def _log_mod_action(
        self,
        guild: discord.Guild,
        *,
        event: str,
        title: str,
        color: discord.Color,
        target: discord.abc.User,
        moderator: discord.abc.User,
        reason: str | None,
        duration: str | None = None,
    ) -> None:
        """Send a moderation action to the configured mod-log channel, if enabled.
        Deliberately separate from cogs/logging.py's activity log - that's a
        general audit trail admins opt into per-channel/per-user; this is
        specifically for kick/ban/mute/warn actions, which nothing previously
        recorded anywhere persistent. `event` is the filterable action kind
        ("warn"/"mute"/"kick"/"ban") admins can toggle from the dashboard.

        Every action is also recorded as a case first, mod log or not, so a
        member's history exists even in servers that never set a channel."""
        try:
            add_case(
                self.bot.storage_path, guild.id, target.id, moderator.id,
                title.lstrip("".join(ch for ch in title if not ch.isascii())).strip() or event, reason, duration,
            )
        except Exception:  # noqa: BLE001 - history is a record of the action, never a reason to fail it
            LOGGER.exception("Could not record a moderation case in guild %s", guild.id)
        try:
            action = "unban" if title.startswith("🔓") else event
            hooks.case_recorded(self.bot, guild, target, moderator, action, reason, count_cases(self.bot.storage_path, guild.id, target.id))
        except Exception:  # noqa: BLE001 - automations hearing about it must never fail the action
            LOGGER.exception("Could not tell automations about a case in guild %s", guild.id)
        if not is_mod_log_enabled(self.bot.storage_path, guild.id):
            return
        if not is_mod_log_event_enabled(self.bot.storage_path, guild.id, event):
            return
        values = {"case.action": "unban" if title.startswith("🔓") else event, "case.reason": hooks._plain(reason or "No reason given"),
                  "case.moderator": hooks._plain(getattr(moderator, "display_name", None) or getattr(moderator, "name", ""))}
        if not await hooks.gate(self.bot, guild, "modlog", member=target if hasattr(target, "roles") else None, values=values):
            return  # the server's "don't post when" said so (module nodes); the case is recorded above
        channel_id = get_mod_log_channel_id(self.bot.storage_path, guild.id)
        channel = guild.get_channel(channel_id) if channel_id else None
        if not isinstance(channel, discord.TextChannel):
            return

        description = f"**Member:** {target.mention} (`{target.id}`)\n**Moderator:** {moderator.mention}"
        if duration:
            description += f"\n**Duration:** {duration}"
        description += f"\n**Reason:** {reason or 'No reason provided.'}"

        try:
            await channel.send(embed=self.bot.embeds.create(title=title, description=description, color=color, timestamp=True))
        except discord.Forbidden:
            health.refused(self.bot, guild, "modlog", "cant_post", channel, needs=("send_messages", "embed_links"))
        except discord.HTTPException:
            pass

    async def _maybe_escalate_warning(self, interaction: discord.Interaction, user: discord.Member, warning_count: int) -> None:
        async def announce(title: str, description: str) -> None:
            await self.bot.embeds.info_interaction(interaction, title, description, ephemeral=True)

        await self.escalate_warning(interaction.guild, user, warning_count, announce)

    async def escalate_warning(self, guild: discord.Guild, user: discord.Member, warning_count: int, announce=None) -> None:
        """Automatically mute/kick/ban a member once their warning count reaches
        this guild's configured threshold. A no-op unless an admin has opted in
        via the settings dashboard (warn_threshold > 0 and warn_action != "none").
        `announce(title, description)` tells whoever caused the warning what
        happened; automatic warnings (automod) pass their own or none."""
        if announce is None:
            async def announce(title: str, description: str) -> None:
                return None
        settings = get_guild_settings(self.bot.storage_path, guild.id)
        threshold = int(settings.get("warn_threshold", 0) or 0)
        action = settings.get("warn_action", "none")
        if threshold <= 0 or action == "none":
            return
        # With a window configured, escalate on recent warnings only - old
        # infractions age out instead of counting against the member forever.
        window_days = int(settings.get("warn_window_days", 0) or 0)
        if window_days > 0:
            warning_count = count_warnings(self.bot.storage_path, guild.id, user.id, within_days=window_days)
        if warning_count < threshold:
            return
        if user.top_role >= guild.me.top_role:
            return
        if action == "ban" and hooks.RUNNING.get() is not None:
            # A warning an automation gave (its own step, or a /warn it ran): automations never ban (owner decision 2026-12-02).
            LOGGER.info("Skipped the ban escalation for user %s in guild %s: the warning came from an automation", user.id, guild.id)
            return

        reason = f"Automatic action: reached {warning_count} warning(s) (threshold {threshold})"
        values = {"warning.count": str(warning_count), "warning.action": str(action)}
        if not await hooks.gate(self.bot, guild, "moderation", member=user, values=values):
            return  # the server's "don't act when" said so (module nodes)

        if action == "mute":
            delta = parse_duration(str(settings.get("warn_mute_duration", "1h"))) or timedelta(hours=1)
            if delta > MAX_TIMEOUT:
                delta = MAX_TIMEOUT
            try:
                await user.timeout(delta, reason=reason)
            except discord.Forbidden:
                return
            await self._try_dm(
                user,
                self.bot.embeds.warning_embed(
                    "You Were Muted", f"You were automatically muted in **{guild.name}** after reaching {warning_count} warnings."
                ),
                guild_id=guild.id,
            )
            await announce("Auto-Escalation", f"{user.mention} reached {warning_count} warning(s) and has been automatically muted.")
            await self._log_mod_action(
                guild, event="mute", title="🔇 Auto-Muted (Warning Threshold)", color=self.bot.embeds.warning_color,
                target=user, moderator=self.bot.user, reason=reason,
            )
        elif action == "kick":
            try:
                await user.kick(reason=reason)
            except discord.Forbidden:
                return
            await announce("Auto-Escalation", f"{user.mention} reached {warning_count} warning(s) and has been automatically kicked.")
            await self._log_mod_action(
                guild, event="kick", title="👢 Auto-Kicked (Warning Threshold)", color=self.bot.embeds.warning_color,
                target=user, moderator=self.bot.user, reason=reason,
            )
        elif action == "ban":
            try:
                await user.ban(reason=reason)
            except discord.Forbidden:
                return
            await announce("Auto-Escalation", f"{user.mention} reached {warning_count} warning(s) and has been automatically banned.")
            await self._log_mod_action(
                guild, event="ban", title="🔨 Auto-Banned (Warning Threshold)", color=self.bot.embeds.error_color,
                target=user, moderator=self.bot.user, reason=reason,
            )
        else:
            return
        hooks.after(self.bot, guild, "moderation", member=user, values=values)

    # ---------- basic member actions ----------

    @app_commands.command(name="say", description="Send an embed containing your message.")
    @app_commands.describe(message="What the bot should say.")
    @app_commands.checks.has_permissions(manage_messages=True)
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    async def say(self, interaction: discord.Interaction, message: app_commands.Range[str, 1, 4000]) -> None:
        embed = self.bot.embeds.create(
            title="Message",
            description=message,
            author_name=str(interaction.user),
            author_icon_url=interaction.user.display_avatar.url,
        )
        await self.bot.embeds.respond(interaction, embed=embed)

    @staticmethod
    async def _ban(interaction: discord.Interaction, user: discord.abc.User, member: discord.Member | None, **kwargs) -> None:
        if member is not None:
            await member.ban(**kwargs)
        else:  # already left: ban by ID
            await interaction.guild.ban(user, **kwargs)

    @app_commands.command(name="kick", description="Kick a member from the server.")
    @app_commands.describe(user="Member to kick.", reason="Reason (shown to the member and in the audit log).")
    @app_commands.checks.has_permissions(kick_members=True)
    @app_commands.default_permissions(kick_members=True)
    @app_commands.checks.bot_has_permissions(kick_members=True)
    @app_commands.guild_only()
    async def kick(self, interaction: discord.Interaction, user: discord.Member, reason: app_commands.Range[str, 1, MAX_REASON_LENGTH] | None = None) -> None:
        if user.id == interaction.user.id:
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", "You can't kick yourself.", ephemeral=True)
            return
        if user.top_role >= interaction.guild.me.top_role:
            await self.bot.embeds.error_interaction(
                interaction, "Not Allowed", "That member's highest role is above (or equal to) mine.", ephemeral=True
            )
            return
        if not self._invoker_outranks(interaction, user):
            await self.bot.embeds.error_interaction(
                interaction, "Not Allowed", "That member's highest role is above (or equal to) yours.", ephemeral=True
            )
            return

        notified = await self._try_dm(
            user,
            self.bot.embeds.warning_embed("You Were Kicked", f"You were kicked from **{interaction.guild.name}**.\nReason: {reason or 'No reason provided.'}"),
            guild_id=interaction.guild.id,
        )

        try:
            await user.kick(reason=f"By {interaction.user} ({interaction.user.id}): {reason or 'No reason provided.'}")
        except discord.HTTPException as error:
            await self._take_back_dm(user, interaction.guild, "kicked", notified)
            text = "I don't have permission to kick that member." if isinstance(error, discord.Forbidden) else "Discord refused the kick. Try again in a moment."
            await self.bot.embeds.error_interaction(interaction, "Kick Failed", text, ephemeral=True)
            return

        await self.bot.embeds.success_interaction(interaction, "Member Kicked", f"{user.mention} has been kicked.\nReason: {reason or 'No reason provided.'}", ephemeral=True)
        await self._log_mod_action(
            interaction.guild, event="kick", title="👢 Member Kicked", color=self.bot.embeds.warning_color,
            target=user, moderator=interaction.user, reason=reason,
        )

    @app_commands.command(name="ban", description="Ban a member from the server, or someone who already left.")
    @app_commands.describe(
        user="Member to ban, or a user ID for someone who already left.",
        reason="Reason (shown to the member and in the audit log).",
        delete_message_days="Delete this many days of their recent messages (0-7, default 0).",
    )
    @app_commands.checks.has_permissions(ban_members=True)
    @app_commands.default_permissions(ban_members=True)
    @app_commands.checks.bot_has_permissions(ban_members=True)
    @app_commands.guild_only()
    async def ban(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        reason: app_commands.Range[str, 1, MAX_REASON_LENGTH] | None = None,
        delete_message_days: app_commands.Range[int, 0, 7] = 0,
    ) -> None:
        if user.id == interaction.user.id:
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", "You can't ban yourself.", ephemeral=True)
            return
        member = self._as_member(interaction, user)
        if await self._refuse_by_rank(interaction, member):
            return

        # only someone in the server now is told: a typed ID could be anyone the bot can reach (audit 5, F-201)
        notified = None
        if member is not None:
            notified = await self._try_dm(
                user,
                self.bot.embeds.error_embed(
                    "You Were Banned",
                    f"You were banned from **{interaction.guild.name}**.\nReason: {reason or 'No reason provided.'}" + self._appeal_note(interaction.guild),
                ),
                guild_id=interaction.guild.id,
            )

        try:
            await self._ban(
                interaction, user, member,
                reason=f"By {interaction.user} ({interaction.user.id}): {reason or 'No reason provided.'}",
                delete_message_seconds=delete_message_days * 86400,
            )
        except discord.HTTPException as error:
            await self._take_back_dm(user, interaction.guild, "banned", notified)
            text = "I don't have permission to ban that member." if isinstance(error, discord.Forbidden) else "Discord refused the ban. Try again in a moment."
            await self.bot.embeds.error_interaction(interaction, "Ban Failed", text, ephemeral=True)
            return
        # a permanent ban replaces a temp ban: its scheduled unban must not lift this one (audit 5, F-200)
        remove_tempban(self.bot.storage_path, interaction.guild.id, user.id)

        await self.bot.embeds.success_interaction(interaction, "Member Banned", f"{user.mention} has been banned.\nReason: {reason or 'No reason provided.'}", ephemeral=True)
        await self._log_mod_action(
            interaction.guild, event="ban", title="🔨 Member Banned", color=self.bot.embeds.error_color,
            target=user, moderator=interaction.user, reason=reason,
        )

    @app_commands.command(name="tempban", description="Ban a member (or someone who left) and automatically unban them after a duration.")
    @app_commands.describe(
        user="Member to ban, or a user ID for someone who already left.",
        duration="How long the ban lasts, like 12h, 3d or 1w.",
        reason="Reason (shown to the member and in the audit log).",
        delete_message_days="Delete this many days of their recent messages (0-7, default 0).",
    )
    @app_commands.checks.has_permissions(ban_members=True)
    @app_commands.default_permissions(ban_members=True)
    @app_commands.checks.bot_has_permissions(ban_members=True)
    @app_commands.guild_only()
    async def tempban(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        duration: str,
        reason: app_commands.Range[str, 1, MAX_REASON_LENGTH] | None = None,
        delete_message_days: app_commands.Range[int, 0, 7] = 0,
    ) -> None:
        delta = parse_duration(duration)
        if delta is None:
            await self.bot.embeds.error_interaction(
                interaction, "Invalid Duration", "Use something like `12h`, `3d`, `1w`, or `1d12h`.", ephemeral=True
            )
            return
        if user.id == interaction.user.id:
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", "You can't ban yourself.", ephemeral=True)
            return
        member = self._as_member(interaction, user)
        if await self._refuse_by_rank(interaction, member):
            return

        unban_at = discord.utils.utcnow() + delta
        # only someone in the server now is told: a typed ID could be anyone the bot can reach (audit 5, F-201)
        notified = None
        if member is not None:
            notified = await self._try_dm(
                user,
                self.bot.embeds.error_embed(
                    "You Were Banned",
                    f"You were banned from **{interaction.guild.name}** until {discord.utils.format_dt(unban_at, 'F')}.\n"
                    f"Reason: {reason or 'No reason provided.'}" + self._appeal_note(interaction.guild),
                ),
                guild_id=interaction.guild.id,
            )

        try:
            await self._ban(
                interaction, user, member,
                reason=f"Tempban ({format_duration(delta)}) by {interaction.user} ({interaction.user.id}): {reason or 'No reason provided.'}",
                delete_message_seconds=delete_message_days * 86400,
            )
        except discord.HTTPException as error:
            await self._take_back_dm(user, interaction.guild, "banned", notified)
            text = "I don't have permission to ban that member." if isinstance(error, discord.Forbidden) else "Discord refused the ban. Try again in a moment."
            await self.bot.embeds.error_interaction(interaction, "Ban Failed", text, ephemeral=True)
            return

        add_tempban(self.bot.storage_path, interaction.guild.id, user.id, interaction.user.id, reason or "", unban_at)

        await self.bot.embeds.success_interaction(
            interaction,
            "Member Temp-Banned",
            f"{user.mention} has been banned until {discord.utils.format_dt(unban_at, 'F')} "
            f"({discord.utils.format_dt(unban_at, 'R')}).\nReason: {reason or 'No reason provided.'}",
            ephemeral=True,
        )
        await self._log_mod_action(
            interaction.guild, event="ban", title="🔨 Member Temp-Banned", color=self.bot.embeds.error_color,
            target=user, moderator=interaction.user, reason=reason, duration=format_duration(delta),
        )

    @app_commands.command(name="unban", description="Unban a user by their ID.")
    @app_commands.describe(user_id="The banned user's ID.", reason="Reason (optional).")
    @app_commands.checks.has_permissions(ban_members=True)
    @app_commands.default_permissions(ban_members=True)
    @app_commands.checks.bot_has_permissions(ban_members=True)
    @app_commands.guild_only()
    async def unban(self, interaction: discord.Interaction, user_id: str, reason: app_commands.Range[str, 1, MAX_REASON_LENGTH] | None = None) -> None:
        if not is_digits(user_id):
            await self.bot.embeds.error_interaction(interaction, "Invalid ID", "That doesn't look like a valid user ID.", ephemeral=True)
            return

        try:
            user = await self.bot.fetch_user(int(user_id))
        except discord.NotFound:
            await self.bot.embeds.error_interaction(interaction, "Not Found", "No Discord user has that ID.", ephemeral=True)
            return

        try:
            await interaction.guild.unban(user, reason=f"By {interaction.user} ({interaction.user.id}): {reason or 'No reason provided.'}")  # as /ban (audit 5, F-231)
        except discord.NotFound:
            await self.bot.embeds.error_interaction(interaction, "Not Banned", f"{user} isn't banned here.", ephemeral=True)
            return
        except discord.Forbidden:
            await self.bot.embeds.error_interaction(interaction, "Unban Failed", "I don't have permission to unban.", ephemeral=True)
            return

        # Cancel any pending automatic unban so the loop doesn't try again later.
        remove_tempban(self.bot.storage_path, interaction.guild.id, user.id)

        await self.bot.embeds.success_interaction(interaction, "Member Unbanned", f"{user} has been unbanned.", ephemeral=True)
        await self._log_mod_action(
            interaction.guild, event="ban", title="🔓 Member Unbanned", color=self.bot.embeds.success_color,
            target=user, moderator=interaction.user, reason=reason,
        )

    @app_commands.command(name="softban", description="Kick a member and delete their recent messages (a ban that is lifted right away).")
    @app_commands.describe(
        user="Member to softban.",
        reason="Reason (shown to the member and in the audit log).",
        delete_message_days="Delete this many days of their recent messages (1-7, default 1).",
    )
    @app_commands.checks.has_permissions(ban_members=True)
    @app_commands.default_permissions(ban_members=True)
    @app_commands.checks.bot_has_permissions(ban_members=True)
    @app_commands.guild_only()
    async def softban(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        reason: app_commands.Range[str, 1, MAX_REASON_LENGTH] | None = None,
        delete_message_days: app_commands.Range[int, 1, 7] = 1,
    ) -> None:
        if user.id == interaction.user.id:
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", "You can't softban yourself.", ephemeral=True)
            return
        if user.top_role >= interaction.guild.me.top_role:
            await self.bot.embeds.error_interaction(
                interaction, "Not Allowed", "That member's highest role is above (or equal to) mine.", ephemeral=True
            )
            return
        if not self._invoker_outranks(interaction, user):
            await self.bot.embeds.error_interaction(
                interaction, "Not Allowed", "That member's highest role is above (or equal to) yours.", ephemeral=True
            )
            return

        notified = await self._try_dm(
            user,
            self.bot.embeds.warning_embed(
                "You Were Removed",
                f"You were removed from **{interaction.guild.name}** and your recent messages were deleted. You can rejoin with an invite.\n"
                f"Reason: {reason or 'No reason provided.'}",
            ),
            guild_id=interaction.guild.id,
        )
        audit_reason = f"Softban by {interaction.user} ({interaction.user.id}): {reason or 'No reason provided.'}"
        try:
            await user.ban(reason=audit_reason, delete_message_seconds=delete_message_days * 86400)
        except discord.HTTPException as error:
            await self._take_back_dm(user, interaction.guild, "removed", notified)
            text = "I don't have permission to ban that member." if isinstance(error, discord.Forbidden) else "Discord refused the softban. Try again in a moment."
            await self.bot.embeds.error_interaction(interaction, "Softban Failed", text, ephemeral=True)
            return
        try:
            await interaction.guild.unban(user, reason=audit_reason)
        except discord.HTTPException:
            # The ban landed but lifting it didn't: say so, or the member stays banned without anyone knowing.
            await self.bot.embeds.warning_interaction(
                interaction, "Softban Incomplete", f"{user.mention} was banned, but I couldn't lift the ban. Use `/unban {user.id}` to finish.",
                ephemeral=True,
            )
            return

        await self.bot.embeds.success_interaction(
            interaction, "Member Softbanned",
            f"{user.mention} was removed and {delete_message_days} day(s) of their messages deleted. They can rejoin.\nReason: {reason or 'No reason provided.'}",
            ephemeral=True,
        )
        await self._log_mod_action(
            interaction.guild, event="kick", title="🧹 Member Softbanned", color=self.bot.embeds.warning_color,
            target=user, moderator=interaction.user, reason=reason,
        )

    @app_commands.command(name="slowmode", description="Set how often members can send a message in a channel.")
    @app_commands.describe(
        delay="Time between messages, like 10s, 2m or 1h. Use 0 or off to turn slowmode off.",
        channel="Channel to change (defaults to the current channel).",
    )
    @app_commands.checks.has_permissions(manage_channels=True)
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.checks.bot_has_permissions(manage_channels=True)
    @app_commands.guild_only()
    async def slowmode(self, interaction: discord.Interaction, delay: str, channel: discord.TextChannel | None = None) -> None:
        target = channel or interaction.channel
        if not hasattr(target, "slowmode_delay"):
            await self.bot.embeds.error_interaction(interaction, "Not Supported", "Slowmode can't be set on this kind of channel.", ephemeral=True)
            return
        if not may_manage_channel(interaction, target):
            await self.bot.embeds.error_interaction(interaction, "Missing Permissions", f"You need Manage Channel in {target.mention} to do that.", ephemeral=True)
            return
        seconds = parse_slowmode(delay)
        if seconds is None:
            await self.bot.embeds.error_interaction(
                interaction, "Invalid Delay", "Give a time like `10s`, `2m` or `1h` (up to 6 hours), or `off`.", ephemeral=True
            )
            return
        try:
            await target.edit(slowmode_delay=seconds, reason=f"Slowmode set by {interaction.user} ({interaction.user.id})")
        except discord.Forbidden:
            await self.bot.embeds.error_interaction(interaction, "Slowmode Failed", "I don't have permission to edit that channel.", ephemeral=True)
            return
        if seconds:
            await self.bot.embeds.success_interaction(interaction, "Slowmode Set", f"Members can send one message every **{format_seconds(seconds)}** in {target.mention}.")
        else:
            await self.bot.embeds.success_interaction(interaction, "Slowmode Off", f"Slowmode is off in {target.mention}.")

    @app_commands.command(name="mute", description="Temporarily prevent a member from sending messages or speaking.")
    @app_commands.describe(user="Member to mute.", duration="How long the mute lasts, like 10m, 2h or 1d (up to 28 days).", reason="Reason (optional).")
    @app_commands.checks.has_permissions(moderate_members=True)
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.checks.bot_has_permissions(moderate_members=True)
    @app_commands.guild_only()
    async def mute(self, interaction: discord.Interaction, user: discord.Member, duration: str, reason: app_commands.Range[str, 1, MAX_REASON_LENGTH] | None = None) -> None:
        delta = parse_duration(duration)
        if delta is None:
            await self.bot.embeds.error_interaction(
                interaction, "Invalid Duration", "Use something like `10m`, `2h`, `1d`, or `1d12h`.", ephemeral=True
            )
            return
        if delta > MAX_TIMEOUT:
            await self.bot.embeds.error_interaction(interaction, "Too Long", "Discord timeouts can't exceed 28 days.", ephemeral=True)
            return
        if user.top_role >= interaction.guild.me.top_role:
            await self.bot.embeds.error_interaction(
                interaction, "Not Allowed", "That member's highest role is above (or equal to) mine.", ephemeral=True
            )
            return
        if not self._invoker_outranks(interaction, user):
            await self.bot.embeds.error_interaction(
                interaction, "Not Allowed", "That member's highest role is above (or equal to) yours.", ephemeral=True
            )
            return

        until = discord.utils.utcnow() + delta
        try:
            await user.timeout(delta, reason=f"By {interaction.user} ({interaction.user.id}): {reason or 'No reason provided.'}")
        except discord.Forbidden:
            await self.bot.embeds.error_interaction(interaction, "Mute Failed", "I don't have permission to time out that member.", ephemeral=True)
            return

        await self._try_dm(
            user,
            self.bot.embeds.warning_embed(
                "You Were Muted",
                f"You were muted in **{interaction.guild.name}** for {format_duration(delta)}, until {discord.utils.format_dt(until, 'F')}.\n"
                f"Reason: {reason or 'No reason provided.'}",
            ),
            guild_id=interaction.guild.id,
        )
        await self.bot.embeds.success_interaction(
            interaction, "Member Muted", f"{user.mention} has been muted for {format_duration(delta)} (until {discord.utils.format_dt(until, 'R')}).",
            ephemeral=True,
        )
        await self._log_mod_action(
            interaction.guild, event="mute", title="🔇 Member Muted", color=self.bot.embeds.warning_color,
            target=user, moderator=interaction.user, reason=reason, duration=format_duration(delta),
        )

    @app_commands.command(name="unmute", description="Remove an active mute from a member.")
    @app_commands.describe(user="Member to unmute.", reason="Reason (optional).")
    @app_commands.checks.has_permissions(moderate_members=True)
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.checks.bot_has_permissions(moderate_members=True)
    @app_commands.guild_only()
    async def unmute(self, interaction: discord.Interaction, user: discord.Member, reason: app_commands.Range[str, 1, MAX_REASON_LENGTH] | None = None) -> None:
        if not user.is_timed_out():
            await self.bot.embeds.info_interaction(interaction, "Not Muted", f"{user.mention} isn't currently muted.", ephemeral=True)
            return
        if user.id != interaction.user.id and not self._invoker_outranks(interaction, user):
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", "You can't unmute someone at or above your highest role.", ephemeral=True)
            return

        try:
            await user.timeout(None, reason=f"By {interaction.user} ({interaction.user.id}): {reason or 'No reason provided.'}")
        except discord.Forbidden:
            await self.bot.embeds.error_interaction(interaction, "Unmute Failed", "I don't have permission to do that.", ephemeral=True)
            return

        await self.bot.embeds.success_interaction(interaction, "Member Unmuted", f"{user.mention} has been unmuted.", ephemeral=True)
        await self._log_mod_action(
            interaction.guild, event="mute", title="🔊 Member Unmuted", color=self.bot.embeds.success_color,
            target=user, moderator=interaction.user, reason=reason,
        )

    @app_commands.command(name="warn", description="Issue a warning to a member.")
    @app_commands.describe(user="Member to warn.", reason="Reason for the warning.")
    @app_commands.checks.has_permissions(moderate_members=True)
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.guild_only()
    async def warn(self, interaction: discord.Interaction, user: discord.Member, reason: app_commands.Range[str, 1, MAX_REASON_LENGTH]) -> None:
        if user.id == interaction.user.id:
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", "You can't warn yourself.", ephemeral=True)
            return
        if user.bot:
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", "Bots can't be warned.", ephemeral=True)
            return
        # Same hierarchy rule as kick/ban/mute - a warning can auto-escalate
        # into a mute/kick/ban, so letting a junior mod warn a senior one would
        # bypass the hierarchy checks on those actions.
        if not self._invoker_outranks(interaction, user):
            await self.bot.embeds.error_interaction(
                interaction, "Not Allowed", "That member's highest role is above or equal to yours.", ephemeral=True
            )
            return
        add_warning(self.bot.storage_path, interaction.guild.id, user.id, interaction.user.id, reason)
        warning_count = count_warnings(self.bot.storage_path, interaction.guild.id, user.id)

        await self._try_dm(
            user,
            self.bot.embeds.warning_embed("You Were Warned", f"You were warned in **{interaction.guild.name}**.\nReason: {reason}"),
            guild_id=interaction.guild.id,
        )
        await self.bot.embeds.success_interaction(
            interaction, "Member Warned", f"{user.mention} has been warned.\nReason: {reason}\n\n({warning_count} total warning(s))",
            ephemeral=True,
        )
        await self._log_mod_action(
            interaction.guild, event="warn", title="⚠️ Member Warned", color=self.bot.embeds.warning_color,
            target=user, moderator=interaction.user, reason=reason,
        )
        await self._maybe_escalate_warning(interaction, user, warning_count)

    warnings_group = app_commands.Group(
        name="warnings",
        description="View and manage member warnings.",
        guild_only=True,
        default_permissions=discord.Permissions(moderate_members=True),
    )

    @warnings_group.command(name="view", description="Show a member's warning history.")
    @app_commands.describe(user="Member to look up, or a user ID for someone who already left.")
    @app_commands.checks.has_permissions(moderate_members=True)
    async def warnings_view(self, interaction: discord.Interaction, user: discord.User) -> None:
        entries = list_warnings(self.bot.storage_path, interaction.guild.id, user.id)
        if not entries:
            await self.bot.embeds.info_interaction(interaction, "No Warnings", f"{user.mention} has no warnings on record.", ephemeral=True)
            return

        lines = []
        for entry in entries[:15]:
            moderator = interaction.guild.get_member(entry["moderator_id"])
            mod_label = moderator.mention if moderator else f"<@{entry['moderator_id']}>"
            # created_at is SQLite's UTC "YYYY-MM-DD HH:MM:SS"; render it as a
            # Discord timestamp so it shows in each viewer's local time.
            try:
                created = datetime.strptime(entry["created_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                when = discord.utils.format_dt(created, style="f")
            except (TypeError, ValueError):
                when = str(entry["created_at"])
            lines.append(f"**#{entry['id']}** by {mod_label} - {entry['reason']}\n{when}")

        embed = self.bot.embeds.info_embed(f"Warnings for {user} ({len(entries)} total)", "\n\n".join(lines))
        await self.bot.embeds.respond(interaction, embed=embed, ephemeral=True)

    @warnings_group.command(name="remove", description="Delete a single warning by its ID.")
    @app_commands.describe(warning_id="The warning's ID (shown as #N in /warnings view).")
    @app_commands.checks.has_permissions(moderate_members=True)
    async def warnings_remove(self, interaction: discord.Interaction, warning_id: int) -> None:
        # the same rules as /warnings clear, or removing them one ID at a time would get around it
        warning = get_warning(self.bot.storage_path, interaction.guild.id, warning_id)
        if warning is not None:
            if warning["user_id"] == interaction.user.id and interaction.guild.owner_id != interaction.user.id:
                await self.bot.embeds.error_interaction(interaction, "Not Allowed", "You can't remove your own warnings.", ephemeral=True)
                return
            member = interaction.guild.get_member(warning["user_id"])
            if member is not None and not self._invoker_outranks(interaction, member):
                await self.bot.embeds.error_interaction(
                    interaction, "Not Allowed", "You can't remove the warnings of someone at or above your highest role.", ephemeral=True
                )
                return
        removed = remove_warning(self.bot.storage_path, interaction.guild.id, warning_id) if warning is not None else None
        if removed is None:
            await self.bot.embeds.error_interaction(
                interaction, "Not Found", f"No warning with ID #{warning_id} exists in this server.", ephemeral=True
            )
            return

        await self.bot.embeds.success_interaction(
            interaction,
            "Warning Removed",
            f"Removed warning **#{warning_id}** from <@{removed['user_id']}>.\nOriginal reason: {removed['reason'] or 'No reason provided.'}",
            ephemeral=True,
        )
        target = interaction.guild.get_member(removed["user_id"]) or await self._fetch_user_quiet(removed["user_id"])
        if target is not None:
            await self._log_mod_action(
                interaction.guild, event="warn", title="🧹 Warning Removed", color=self.bot.embeds.success_color,
                target=target, moderator=interaction.user, reason=f"Removed warning #{warning_id}: {removed['reason'] or 'No reason provided.'}",
            )

    @warnings_group.command(name="clear", description="Delete all of a member's warnings.")
    @app_commands.describe(user="Member whose warnings should be cleared, or a user ID for someone who already left.")
    @app_commands.checks.has_permissions(moderate_members=True)
    async def warnings_clear(self, interaction: discord.Interaction, user: discord.User) -> None:
        if user.id == interaction.user.id and interaction.guild.owner_id != interaction.user.id:
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", "You can't clear your own warnings.", ephemeral=True)
            return
        member = self._as_member(interaction, user)
        if member is not None and not self._invoker_outranks(interaction, member):
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", "You can't clear the warnings of someone at or above your highest role.", ephemeral=True)
            return
        on_record = count_warnings(self.bot.storage_path, interaction.guild.id, user.id)
        if on_record == 0:
            await self.bot.embeds.info_interaction(interaction, "No Warnings", f"{user.mention} has no warnings on record.", ephemeral=True)
            return

        async def run() -> None:
            removed_count = clear_warnings(self.bot.storage_path, interaction.guild.id, user.id)
            await interaction.edit_original_response(
                embed=self.bot.embeds.success_embed("Warnings Cleared", f"Removed all {removed_count} warning(s) from {user.mention}."), view=None
            )
            if removed_count:
                await self._log_mod_action(
                    interaction.guild, event="warn", title="🧹 Warnings Cleared", color=self.bot.embeds.success_color,
                    target=user, moderator=interaction.user, reason=f"Cleared {removed_count} warning(s)",
                )

        async def cancelled() -> None:
            try:
                await interaction.edit_original_response(embed=self.bot.embeds.info_embed("Kept", "No warnings were removed."), view=None)
            except discord.HTTPException:
                pass

        view = ConfirmView(author_id=interaction.user.id, on_confirm=run, on_cancel=cancelled)
        await interaction.response.send_message(
            embed=self.bot.embeds.warning_embed(
                "Clear Warnings?", f"Remove all **{on_record}** warning(s) from {user.mention}? This can't be undone, and they stop counting toward automatic actions."
            ),
            view=view, ephemeral=True,
        )
        view.message = await interaction.original_response()

    async def _fetch_user_quiet(self, user_id: int) -> discord.User | None:
        try:
            return await self.bot.fetch_user(user_id)
        except (discord.NotFound, discord.HTTPException):
            return None

    @app_commands.command(name="nick", description="Change the bot's nickname in this server.")
    @app_commands.describe(nickname="New nickname (leave empty to reset).")
    @app_commands.checks.has_permissions(manage_nicknames=True)
    @app_commands.default_permissions(manage_nicknames=True)
    @app_commands.checks.bot_has_permissions(change_nickname=True)
    @app_commands.guild_only()
    async def nick(self, interaction: discord.Interaction, nickname: app_commands.Range[str, 0, 32] | None = None) -> None:
        await interaction.guild.me.edit(nick=nickname or None)
        message = f'My nickname is now "{nickname}".' if nickname else "My nickname has been reset."
        await self.bot.embeds.success_interaction(interaction, "Nickname Updated", message, ephemeral=True)

    def _poll_has_banned_word(self, interaction: discord.Interaction, texts: list[str]) -> bool:
        """The bot posts the poll, and automod skips the bot's messages: its banned-word rule is asked
        here instead, with the same exemptions as for a message (audit 5, F-257)."""
        from utils import automod as rules

        settings = get_guild_settings(self.bot.storage_path, interaction.guild.id)
        member = interaction.user
        if not enabled_in(settings, "automod") or not hasattr(member, "roles"):
            return False
        exempt_roles = {int(r) for r in settings.get("automod_exempt_roles") or [] if str(r).isdigit()}
        exempt_channels = {int(c) for c in settings.get("automod_exempt_channels") or [] if str(c).isdigit()}
        channel = interaction.channel
        if any(role.id in exempt_roles for role in member.roles) or getattr(channel, "id", None) in exempt_channels \
                or getattr(channel, "parent_id", None) in exempt_channels:
            return False
        if member.guild_permissions.manage_messages or member.id == interaction.guild.owner_id:
            settings = rules.for_staff(settings)
        if rules.rule_action(settings, "words") == "off":
            return False
        pattern = rules.word_pattern(rules.banned_words(str(settings.get("automod_banned_words", ""))))
        return pattern is not None and any(pattern.search(rules.fold(text)) for text in texts)

    @app_commands.command(name="poll", description="Create a poll: yes/no by default, or up to 5 options. Discord counts the votes.")
    @app_commands.describe(
        prompt="The poll question.",
        option1="First choice (leave all options empty for a yes/no poll).",
        option2="Second choice.",
        option3="Third choice.",
        option4="Fourth choice.",
        option5="Fifth choice.",
        duration="How long it stays open, like 12h, 3d or 1w (up to 7 days, default 1 day).",
    )
    @app_commands.guild_only()
    async def poll(
        self,
        interaction: discord.Interaction,
        prompt: app_commands.Range[str, 1, 300],
        option1: app_commands.Range[str, 1, 55] | None = None,
        option2: app_commands.Range[str, 1, 55] | None = None,
        option3: app_commands.Range[str, 1, 55] | None = None,
        option4: app_commands.Range[str, 1, 55] | None = None,
        option5: app_commands.Range[str, 1, 55] | None = None,
        duration: str | None = None,
    ) -> None:
        """A Discord poll: votes are counted and shown by Discord itself, and
        it closes on its own, with the closing time on the poll."""
        custom = [opt.strip() for opt in (option1, option2, option3, option4, option5) if opt and opt.strip()]
        if len(custom) == 1:
            await self.bot.embeds.error_interaction(
                interaction, "Not Enough Options", "Give at least two options, or none for a yes/no poll.", ephemeral=True
            )
            return
        if self._poll_has_banned_word(interaction, [prompt, *custom]):
            await self.bot.embeds.error_interaction(
                interaction, "Not Allowed", "The poll has a word this server's automod doesn't allow.", ephemeral=True
            )
            return
        hours = poll_hours(duration)
        if hours is None:
            await self.bot.embeds.error_interaction(
                interaction, "Invalid Duration", "Give a time like `12h`, `3d` or `1w`, from 1 hour up to 7 days.", ephemeral=True
            )
            return

        if custom:
            options, emojis = custom, POLL_NUMBER_EMOJIS[: len(custom)]
        else:
            options, emojis = ["Yes", "No"], ("👍", "👎")
        poll = discord.Poll(question=prompt, duration=timedelta(hours=hours))
        for option, emoji in zip(options, emojis):
            poll.add_answer(text=option, emoji=emoji)
        await interaction.response.send_message(poll=poll)

    # ---------- channel / message cleanup ----------

    @app_commands.command(name="purge", description="Bulk-delete recent messages in this channel.")
    @app_commands.describe(count="How many messages to delete (max 100).")
    @app_commands.checks.has_permissions(manage_messages=True)
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.checks.bot_has_permissions(manage_messages=True)
    @app_commands.guild_only()
    async def purge(self, interaction: discord.Interaction, count: app_commands.Range[int, 1, 100]) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        # Discord's bulk delete rejects messages older than 14 days; scope the
        # scan to that window so old channels don't turn into "Command Failed".
        cutoff = discord.utils.utcnow() - timedelta(days=13, hours=23)
        deleted = await interaction.channel.purge(limit=count, after=cutoff, oldest_first=False)
        note = "" if deleted else "\nMessages older than 14 days can't be bulk-deleted."
        await interaction.followup.send(embed=self.bot.embeds.success_embed("Purged", f"Deleted {len(deleted)} message(s).{note}"))

    @app_commands.command(name="clean", description="Delete this bot's own recent messages in this channel.")
    @app_commands.describe(count="How many of the bot's messages to look through (max 200).")
    @app_commands.checks.has_permissions(manage_messages=True)
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.checks.bot_has_permissions(manage_messages=True)
    @app_commands.guild_only()
    async def clean(self, interaction: discord.Interaction, count: app_commands.Range[int, 1, 200] = 50) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        cutoff = discord.utils.utcnow() - timedelta(days=13, hours=23)
        deleted = await interaction.channel.purge(
            limit=count, check=lambda m: m.author.id == self.bot.user.id, after=cutoff, oldest_first=False
        )
        await interaction.followup.send(embed=self.bot.embeds.success_embed("Cleaned", f"Deleted {len(deleted)} of my own message(s)."))

    @app_commands.command(name="lockchannel", description="Prevent @everyone from sending messages in a channel.")
    @app_commands.describe(channel="Channel to lock (defaults to the current channel).")
    @app_commands.checks.has_permissions(manage_channels=True)
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.checks.bot_has_permissions(manage_channels=True, manage_roles=True)
    @app_commands.guild_only()
    async def lock(self, interaction: discord.Interaction, channel: discord.TextChannel | None = None) -> None:
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await self.bot.embeds.error_interaction(
                interaction, "Not Lockable", "This only works on regular text channels - run it there or pass one explicitly.", ephemeral=True
            )
            return
        if not may_manage_channel(interaction, target):
            await self.bot.embeds.error_interaction(interaction, "Missing Permissions", f"You need Manage Channel in {target.mention} to do that.", ephemeral=True)
            return
        everyone = interaction.guild.default_role
        overwrite = target.overwrites_for(everyone)

        if overwrite.send_messages is False:
            await self.bot.embeds.info_interaction(interaction, "Already Locked", f"{target.mention} is already locked.", ephemeral=True)
            return

        overwrite.send_messages = False
        if not await self._set_everyone_overwrite(interaction, target, overwrite, f"Locked by {interaction.user}"):
            return
        await self.bot.embeds.success_interaction(interaction, "Channel Locked", f"{target.mention} is now locked.")

    @app_commands.command(name="unlockchannel", description="Allow @everyone to send messages in a channel again.")
    @app_commands.describe(channel="Channel to unlock (defaults to the current channel).")
    @app_commands.checks.has_permissions(manage_channels=True)
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.checks.bot_has_permissions(manage_channels=True, manage_roles=True)
    @app_commands.guild_only()
    async def unlock(self, interaction: discord.Interaction, channel: discord.TextChannel | None = None) -> None:
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await self.bot.embeds.error_interaction(
                interaction, "Not Unlockable", "This only works on regular text channels - run it there or pass one explicitly.", ephemeral=True
            )
            return
        if not may_manage_channel(interaction, target):
            await self.bot.embeds.error_interaction(interaction, "Missing Permissions", f"You need Manage Channel in {target.mention} to do that.", ephemeral=True)
            return
        everyone = interaction.guild.default_role
        overwrite = target.overwrites_for(everyone)

        if overwrite.send_messages is not False:
            await self.bot.embeds.info_interaction(interaction, "Already Unlocked", f"{target.mention} isn't locked.", ephemeral=True)
            return

        overwrite.send_messages = None
        if not await self._set_everyone_overwrite(interaction, target, overwrite, f"Unlocked by {interaction.user}"):
            return
        await self.bot.embeds.success_interaction(interaction, "Channel Unlocked", f"{target.mention} is now unlocked.")

    async def _set_everyone_overwrite(self, interaction: discord.Interaction, target: discord.TextChannel,
                                      overwrite: discord.PermissionOverwrite, reason: str) -> bool:
        """Change @everyone's overwrite in a channel. False (after telling the
        moderator) when Discord refused: the channel's own permissions can
        deny the bot Manage Permissions even when its roles allow it."""
        try:
            await target.set_permissions(interaction.guild.default_role, overwrite=overwrite, reason=reason)
        except discord.Forbidden:
            await self.bot.embeds.error_interaction(
                interaction, "Missing Permissions",
                f"I need the Manage Permissions permission in {target.mention} to change who can send messages there.", ephemeral=True,
            )
            return False
        return True

    # ---------- mass actions ----------

    async def _mass_apply(
        self,
        interaction: discord.Interaction,
        members: list[discord.Member],
        action,
        *,
        verb: str,
    ) -> int:
        """Run `action(member)` over a capped list of members with rate-limit-friendly
        pacing and periodic progress updates. Returns how many succeeded."""
        capped = members[:MAX_MASS_ACTION_TARGETS]
        done = 0
        for processed, member in enumerate(capped, start=1):
            try:
                await action(member)
                done += 1
            except discord.HTTPException:
                pass
            # Progress is keyed to how many we've *attempted*, not how many
            # succeeded - keying on `done` would edit the message on every
            # iteration during a stretch of failures (0 % N == 0).
            if processed % MASS_ACTION_PROGRESS_INTERVAL == 0 and processed < len(capped):
                await interaction.edit_original_response(
                    embed=self.bot.embeds.info_embed(f"{verb}...", f"{processed}/{len(capped)} processed so far.")
                )
            await asyncio.sleep(MASS_ACTION_DELAY_SECONDS)
        return done

    @app_commands.command(name="role", description="Add or remove a role for every non-bot member.")
    @app_commands.describe(action="Add the role to everyone, or remove it from everyone.", role="The role to apply.")
    @app_commands.choices(action=ROLE_ACTION_CHOICES)
    @server_permissions(manage_roles=True)
    @app_commands.default_permissions(manage_roles=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    @app_commands.guild_only()
    async def role(self, interaction: discord.Interaction, action: app_commands.Choice[str], role: discord.Role) -> None:
        problem = self._role_problem(interaction, role)
        if problem:
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", problem, ephemeral=True)
            return

        adding = action.value == "add"
        targets = [m for m in interaction.guild.members if not m.bot and (role not in m.roles if adding else role in m.roles)]

        if not targets:
            await self.bot.embeds.info_interaction(interaction, "Nothing To Do", "No members matched.", ephemeral=True)
            return
        count = min(len(targets), MAX_MASS_ACTION_TARGETS)
        capped_note = (
            f"\n⚠️ {len(targets)} members match, only the first {MAX_MASS_ACTION_TARGETS} will be processed in this run. Re-run to continue."
            if len(targets) > MAX_MASS_ACTION_TARGETS else ""
        )
        description = f"{'Adding' if adding else 'Removing'} {role.mention} for {count} member(s).{capped_note}"

        reason = f"Mass role {'add' if adding else 'remove'} by {interaction.user}"
        action_fn = (lambda m: m.add_roles(role, reason=reason)) if adding else (lambda m: m.remove_roles(role, reason=reason))

        async def run() -> None:
            await interaction.edit_original_response(embed=self.bot.embeds.info_embed("Starting...", description), view=None)
            done = await self._mass_apply(interaction, targets, action_fn, verb="Updating roles")
            await interaction.edit_original_response(
                embed=self.bot.embeds.success_embed("Done", f"{'Added' if adding else 'Removed'} {role.mention} for {done} member(s).")
            )

        async def cancelled() -> None:
            try:
                await interaction.edit_original_response(embed=self.bot.embeds.info_embed("Canceled", "No roles were changed."), view=None)
            except discord.HTTPException:
                pass

        view = ConfirmView(author_id=interaction.user.id, timeout=60.0, on_confirm=run, on_cancel=cancelled)
        await interaction.response.send_message(
            embed=self.bot.embeds.warning_embed(
                "Confirm Role Change",
                f"This will {'give' if adding else 'take'} {role.mention} {'to' if adding else 'from'} **{count}** member(s).{capped_note}"
                "\n\nPress Confirm to start.",
            ),
            view=view,
            ephemeral=True,
        )
        view.message = await interaction.original_response()

    @app_commands.command(name="autorole", description="Auto roles moved to Automations: this shows where yours went.")
    @app_commands.default_permissions(manage_roles=True)
    @app_commands.guild_only()
    async def autorole(self, interaction: discord.Interaction) -> None:
        """Kept for a while after auto roles moved to Automations (owner decision
        2026-12-02, utils/automations/migrate_autoroles.py), to say where they went."""
        from utils.automations import store as automation_store

        moved = [a for a in automation_store.list_for_guild(self.bot.storage_path, interaction.guild.id) if a["limit_exempt"]]
        where = (f"Your auto roles are now the automation{'s' if len(moved) != 1 else ''} "
                 + ", ".join(f"**{discord.utils.escape_markdown(a['name'])}**" for a in moved) + ". "
                 if moved else "")
        await self.bot.embeds.info_interaction(
            interaction, "Auto Roles Moved to Automations",
            f"{where}To give new members a role, use an automation: `/automation new` with the "
            f"\"Give new members a role\" template, or the Automations page on the website. "
            "See yours with `/automation list`. To give a role to everyone already here, use `/role`.",
            ephemeral=True,
        )

    @app_commands.command(name="prune", description="Mass-kick members matching a role criteria.")
    @app_commands.describe(
        mode="Who to remove: members with only the default roles, members with the role, or members without it.",
        role="Required for 'specific' and 'exclude'.",
    )
    @app_commands.choices(mode=PRUNE_MODE_CHOICES)
    @app_commands.checks.has_permissions(kick_members=True)
    @app_commands.default_permissions(kick_members=True)
    @app_commands.checks.bot_has_permissions(kick_members=True)
    @app_commands.guild_only()
    async def prune(self, interaction: discord.Interaction, mode: app_commands.Choice[str], role: discord.Role | None = None) -> None:
        mode_value = mode.value
        if mode_value in ("specific", "exclude") and role is None:
            await self.bot.embeds.error_interaction(interaction, "Missing Role", "That mode requires a role.", ephemeral=True)
            return

        non_bot_members = [m for m in interaction.guild.members if not m.bot]

        if mode_value == "default":
            from utils.automations.migrate_autoroles import join_roles

            default_role_ids = join_roles(self.bot.storage_path, interaction.guild.id)  # what every new member gets
            kick_list = [m for m in non_bot_members if all(r.is_default() or r.id in default_role_ids for r in m.roles)]
            reason_label = "having only default roles"
        elif mode_value == "specific":
            kick_list = [m for m in non_bot_members if role in m.roles]
            reason_label = f"having the role {role.name}"
        else:
            kick_list = [m for m in non_bot_members if role not in m.roles]
            reason_label = f"not having the role {role.name}"

        if not kick_list:
            await self.bot.embeds.info_interaction(interaction, "Nothing To Do", "No members matched that criteria.", ephemeral=True)
            return

        # the same rank rules as /kick: nobody at or above the moderator, nobody the bot can't kick
        matched = len(kick_list)
        kick_list = [
            m for m in kick_list
            if m.id != interaction.guild.owner_id and m.top_role < interaction.guild.me.top_role and self._invoker_outranks(interaction, m)
        ]
        skipped = matched - len(kick_list)
        if not kick_list:
            await self.bot.embeds.error_interaction(
                interaction, "Not Allowed", f"All {matched} matching member(s) are at or above your highest role, or mine.", ephemeral=True
            )
            return

        capped = kick_list[:MAX_MASS_ACTION_TARGETS]
        view = ConfirmView(author_id=interaction.user.id)
        await interaction.response.send_message(
            embed=self.bot.embeds.warning_embed(
                "Confirm Prune",
                f"About to kick **{len(capped)}** member(s) for {reason_label}"
                + (f" (of {len(kick_list)} matched, capped at {MAX_MASS_ACTION_TARGETS})" if len(kick_list) > MAX_MASS_ACTION_TARGETS else "")
                + "."
                + (f"\n{skipped} more matched but are at or above your highest role, or mine, and will be left alone." if skipped else "")
                + "\n\nThis cannot be undone.",
            ),
            view=view,
            ephemeral=True,
        )
        view.message = await interaction.original_response()
        await view.wait()

        if not view.value:
            await interaction.edit_original_response(embed=self.bot.embeds.info_embed("Canceled", "No members were kicked."), view=None)
            return

        reason = f"Prune ({reason_label}) by {interaction.user}"
        done = await self._mass_apply(interaction, capped, lambda m: m.kick(reason=reason), verb="Pruning")
        await interaction.edit_original_response(embed=self.bot.embeds.success_embed("Prune Complete", f"Kicked {done} member(s) for {reason_label}."), view=None)

    # ---------- listeners ----------

    @staticmethod
    def _role_is_elevated(role: discord.Role) -> bool:
        """Roles carrying any 2FA-gated moderation permission (admin, manage
        roles, kick/ban, ...). Sticky roles must not hand these back on rejoin:
        a mod demoted by kick would regain their mod role just by rejoining."""
        return (role.permissions.value & discord.Permissions.elevated().value) != 0

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User) -> None:
        """An unban by any means (Discord's own menus too) ends a temp ban's
        schedule, so a later ban isn't lifted by it (audit 5, F-200)."""
        try:
            remove_tempban(self.bot.storage_path, guild.id, user.id)
        except Exception:  # noqa: BLE001 - a database hiccup here must not break the event
            LOGGER.exception("Could not drop the temp ban of %s in %s", user.id, guild.id)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            return

        settings = get_guild_settings(self.bot.storage_path, member.guild.id)
        if not enabled_in(settings, "member_roles"):
            return
        roles_to_add: list[discord.Role] = []
        stored_role_ids: list[int] = []

        if settings.get("sticky_roles", False):
            from cogs import antiraid

            if antiraid.turned_away(self.bot, member):
                return  # anti-raid sends them away: their roles stay stored for a later join (audit 5, F-227)
            stored_role_ids = pop_sticky_roles(self.bot.storage_path, member.guild.id, member.id)
            for role_id in stored_role_ids:
                role = member.guild.get_role(role_id)
                if (
                    role is not None
                    and role < member.guild.me.top_role
                    and not self._role_is_elevated(role)  # covers rows stored before this filter existed
                    and role not in roles_to_add
                ):
                    roles_to_add.append(role)

        if not roles_to_add:
            return
        if not await hooks.gate(self.bot, member.guild, "member_roles", member=member):  # the server's own conditions (module nodes)
            save_sticky_roles(self.bot.storage_path, member.guild.id, member.id, stored_role_ids)  # all kept for next time, as stored
            return

        try:
            await member.add_roles(*roles_to_add, reason="Sticky roles on join")
        except discord.HTTPException:
            # kept for next time, so one failed request (or anti-raid turning them away) doesn't lose them (audit 5, F-227)
            save_sticky_roles(self.bot.storage_path, member.guild.id, member.id, stored_role_ids)
            return
        hooks.after(self.bot, member.guild, "member_roles", member=member)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if member.bot:
            return

        settings = get_guild_settings(self.bot.storage_path, member.guild.id)
        if not enabled_in(settings, "member_roles") or not settings.get("sticky_roles", False):
            return

        role_ids = [r.id for r in member.roles if not r.is_default() and not r.managed and not self._role_is_elevated(r)]
        if role_ids:
            save_sticky_roles(self.bot.storage_path, member.guild.id, member.id, role_ids)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Moderation(bot))
