from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import aiohttp
import discord
from discord.ext import commands, tasks

from utils.numbers import is_digits
from utils import automod as rules
from utils import scamlinks
from utils.durations import parse_duration
from utils.modules import enabled_in
from utils.settings import get_guild_settings
from utils.warnings import add_warning, count_warnings

LOGGER = logging.getLogger(__name__)
MAX_TIMEOUT = timedelta(days=28)
NOTICE_SECONDS = 8


class Automod(commands.Cog):
    """Deletes messages that break a server's automod rules and, depending on
    the rule's action, warns or mutes the author. Off until a rule is turned
    on in the settings."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.spam = rules.SpamTracker()
        self.crossposts = rules.CrosspostTracker()

    async def cog_load(self) -> None:
        self._sync_scam_links.start()

    async def cog_unload(self) -> None:
        self._sync_scam_links.cancel()

    async def sync_scam_links(self) -> tuple[int, int]:
        """Fetch the scam link feed and store it. Returns how many domains
        were added and removed; raises if the feed can't be used."""
        url = self.bot.config.scam_feed_url
        # The feed asks every client to name itself in X-Identity.
        headers = {"X-Identity": self.bot.http_session.headers.get("User-Agent", "discord-bot")}
        async with self.bot.http_session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=60)) as response:
            response.raise_for_status()
            payload = await response.json(content_type=None)

        def store() -> tuple[int, int]:  # tens of thousands of rows: keep it off the event loop
            return scamlinks.replace_feed(self.bot.storage_path, scamlinks.parse_feed(payload))

        changed = await asyncio.to_thread(store)
        scamlinks.clear_cache()
        return changed

    @tasks.loop(hours=1)
    async def _sync_scam_links(self) -> None:
        """Checks hourly, fetches when the stored copy is old enough, so a
        restart doesn't fetch again and a failed fetch is retried soon."""
        try:
            if not getattr(self.bot.config, "scam_feed_url", "") or not scamlinks.sync_due(self.bot.storage_path):
                return
            added, removed = await self.sync_scam_links()
            LOGGER.info("Scam link feed synced: %s added, %s removed", added, removed)
        except Exception:  # noqa: BLE001 - try again next hour
            LOGGER.exception("Syncing the scam link feed failed")

    @_sync_scam_links.before_loop
    async def _before_sync(self) -> None:
        await self.bot.wait_until_ready()

    def _exempt(self, message: discord.Message, settings: dict) -> bool:
        """Bots, exempt roles and exempt channels are always left alone."""
        author = message.author
        if not isinstance(author, discord.Member) or author.bot:
            return True
        exempt_roles = {int(r) for r in settings.get("automod_exempt_roles") or [] if is_digits(str(r))}
        if exempt_roles and any(role.id in exempt_roles for role in author.roles):
            return True
        exempt_channels = {int(c) for c in settings.get("automod_exempt_channels") or [] if is_digits(str(c))}
        channel = message.channel
        return channel.id in exempt_channels or getattr(channel, "parent_id", None) in exempt_channels

    @staticmethod
    def _is_staff(message: discord.Message) -> bool:
        return message.author.guild_permissions.manage_messages or message.author.id == message.guild.owner_id

    async def check(self, message: discord.Message, *, edited: bool = False) -> str | None:
        """Apply the rules to one message. Returns the rule that fired."""
        if message.guild is None:
            return None
        settings = get_guild_settings(self.bot.storage_path, message.guild.id)
        if not enabled_in(settings, "automod") or not rules.any_rule_enabled(settings) or self._exempt(message, settings):
            return None
        if self._is_staff(message):
            # Moderators and the owner only answer to the rules the server applies to everyone.
            settings = rules.for_staff(settings)
            if not rules.any_rule_enabled(settings):
                return None
        mention_count = len(message.raw_mentions) + len(message.raw_role_mentions) + (1 if message.mention_everyone else 0)
        scam_list = scamlinks.load(self.bot.storage_path) if rules.rule_action(settings, "scam") != "off" else None
        rule = rules.content_violation(message.content, mention_count, settings, scam_list)
        if rule is None and not edited and rules.rule_action(settings, "crosspost") != "off":
            crosspost = self._crosspost(message, settings)
            if crosspost is not None:
                # One warning or mute for the whole burst; later copies are only removed.
                await self._enforce(message, "crosspost", "delete" if crosspost.repeat else rules.rule_action(settings, "crosspost"), settings)
                await self._delete_copies(message.guild, crosspost.copies)
                return "crosspost"
        if rule is None and not edited and rules.rule_action(settings, "spam") != "off":
            if self.spam.hit(message.guild.id, message.author.id, int(settings.get("automod_spam_limit", 6) or 6)):
                rule = "spam"
        if rule is not None:
            await self._enforce(message, rule, rules.rule_action(settings, rule), settings)
        return rule

    def _crosspost(self, message: discord.Message, settings: dict) -> rules.Crosspost | None:
        content = message.content or ""
        attachments = list(getattr(message, "attachments", None) or [])
        for snapshot in getattr(message, "message_snapshots", None) or []:  # a forwarded message
            content += "\n" + (snapshot.content or "")
            attachments += snapshot.attachments
        fingerprint = rules.message_fingerprint(content, [(a.filename, a.size) for a in attachments])
        if fingerprint is None:
            return None
        limit = int(settings.get("automod_crosspost_limit", 3) or 3)
        return self.crossposts.hit(message.guild.id, message.author.id, fingerprint, message.channel.id, message.id, limit)

    async def _delete_copies(self, guild: discord.Guild, copies: list[tuple[int, int]]) -> None:
        for channel_id, message_id in copies:
            channel = guild.get_channel_or_thread(channel_id)
            if channel is None:
                continue
            try:
                await channel.get_partial_message(message_id).delete()
            except discord.HTTPException:
                pass  # already gone, or the bot can't delete there

    async def _enforce(self, message: discord.Message, rule: str, action: str, settings: dict) -> None:
        guild, member = message.guild, message.author
        label = rules.RULE_LABELS[rule]
        try:
            await message.delete()
        except discord.HTTPException:
            pass  # already gone, or the bot can't delete here; the warn or mute still applies
        try:
            await message.channel.send(f"{member.mention}, {label} isn't allowed here.", delete_after=NOTICE_SECONDS,
                                       allowed_mentions=discord.AllowedMentions(users=[member]))
        except discord.HTTPException:
            pass

        moderation = self.bot.get_cog("Moderation")
        reason = f"Automod: {label}"
        if action == "warn":
            add_warning(self.bot.storage_path, guild.id, member.id, self.bot.user.id, reason)
            total = count_warnings(self.bot.storage_path, guild.id, member.id)
            if moderation is not None:
                await moderation._try_dm(
                    member, self.bot.embeds.warning_embed("You Were Warned", f"You were warned in **{guild.name}**.\nReason: {reason}"), guild_id=guild.id
                )
                await moderation._log_mod_action(
                    guild, event="warn", title="⚠️ Automod Warning", color=self.bot.embeds.warning_color,
                    target=member, moderator=self.bot.user, reason=reason,
                )
                await moderation.escalate_warning(guild, member, total)
        elif action == "mute":
            duration_text = str(settings.get("automod_mute_duration", "10m"))
            delta = min(parse_duration(duration_text) or timedelta(minutes=10), MAX_TIMEOUT)
            if member.top_role >= guild.me.top_role:
                return
            try:
                await member.timeout(delta, reason=reason)
            except discord.HTTPException:
                return
            if moderation is not None:
                await moderation._try_dm(
                    member, self.bot.embeds.warning_embed("You Were Muted", f"You were muted in **{guild.name}** for {duration_text}.\nReason: {reason}"), guild_id=guild.id
                )
                await moderation._log_mod_action(
                    guild, event="mute", title="🔇 Automod Mute", color=self.bot.embeds.warning_color,
                    target=member, moderator=self.bot.user, reason=reason, duration=duration_text,
                )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        try:
            await self.check(message)
        except Exception:  # noqa: BLE001 - one bad message must never stop the listener
            LOGGER.exception("Automod failed on a message in guild %s", getattr(message.guild, "id", None))

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if before.content == after.content:
            return
        try:
            await self.check(after, edited=True)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Automod failed on an edit in guild %s", getattr(after.guild, "id", None))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Automod(bot))
