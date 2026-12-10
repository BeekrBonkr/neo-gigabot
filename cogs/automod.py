from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import aiohttp
import discord
from discord.ext import commands, tasks

from utils import health
from utils.automations import hooks
from utils.numbers import is_digits
from utils import automod as rules
from utils import scamflags
from utils import scamlinks
from utils import scamposts
from utils.durations import parse_duration
from utils.modules import enabled_in
from utils.settings import get_guild_settings, get_logging_channel_id, get_mod_log_channel_id
from utils.warnings import add_warning, count_warnings
from utils.test_bots import is_bot

LOGGER = logging.getLogger(__name__)
MAX_TIMEOUT = timedelta(days=28)
NOTICE_SECONDS = 8
IMAGES_CHECKED = 4                  # per message
THUMBNAIL_MAX_BYTES = 2 * 1024 * 1024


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
            if getattr(self.bot.config, "scam_feed_url", "") and scamlinks.sync_due(self.bot.storage_path):
                added, removed = await self.sync_scam_links()
                LOGGER.info("Scam link feed synced: %s added, %s removed", added, removed)
        except Exception:  # noqa: BLE001 - try again next hour
            LOGGER.exception("Syncing the scam link feed failed")
        try:
            scamflags.prune(self.bot.storage_path)
            forgotten = scamposts.prune(self.bot.storage_path)
            if forgotten:
                LOGGER.info("Forgot %s scam message fingerprints nobody has seen for a long time", forgotten)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Pruning the scam lists failed")

    @_sync_scam_links.before_loop
    async def _before_sync(self) -> None:
        await self.bot.wait_until_ready()

    def _exempt(self, message: discord.Message, settings: dict) -> bool:
        """Bots, exempt roles and exempt channels are always left alone."""
        author = message.author
        if not isinstance(author, discord.Member) or is_bot(author):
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
        # the whole message: a forwarded message's text counts like typed text
        rule = rules.content_violation(self._whole(message)[0], mention_count, settings, scam_list)
        scam_post_id = None
        if rule is None and rules.rule_action(settings, "scampost") != "off":
            scam_post_id = await self._known_scam_post(message)
            if scam_post_id is not None:
                rule = "scampost"
        if rule in ("scam", "scampost"):
            # The server's "Let it through if" is asked first: a message it lets
            # through is not learned, flagged to other servers or removed.
            if not await self._let_through_asked(message, rule, rules.rule_action(settings, rule)):
                return None
            if scam_post_id is not None:  # counted only once the server's "Let it through if" said no (audit 5, F-258)
                scamposts.record_hit(self.bot.storage_path, scam_post_id, message.guild.id)
            if rule == "scam":
                await self.learn_scam_post(message, "scam", settings)
            await self.flag_scam_account(message, rule)
            await self._enforce(message, rule, rules.rule_action(settings, rule), settings)
            return rule
        if rule is None and not edited and rules.rule_action(settings, "crosspost") != "off":
            crosspost = self._crosspost(message, settings)
            if crosspost is not None:
                # One warning or mute for the whole burst; later copies are only removed.
                action = "delete" if crosspost.repeat else rules.rule_action(settings, "crosspost")
                if not await self._let_through_asked(message, "crosspost", action):
                    return None  # nor are its earlier copies deleted
                await self.learn_scam_post(message, "crosspost", settings)
                if not crosspost.repeat:
                    await self.flag_scam_account(message, "crosspost")
                await self._enforce(message, "crosspost", action, settings)
                await self._delete_copies(message.guild, crosspost.copies)
                return "crosspost"
        if rule is None and not edited and rules.rule_action(settings, "spam") != "off":
            if self.spam.hit(message.guild.id, message.author.id, int(settings.get("automod_spam_limit", 6) or 6)):
                rule = "spam"
        if rule is not None:
            if not await self._let_through_asked(message, rule, rules.rule_action(settings, rule)):
                return None
            await self._enforce(message, rule, rules.rule_action(settings, rule), settings)
        return rule

    @staticmethod
    def _whole(message: discord.Message) -> tuple[str, list]:
        """A message's text and attachments, including those of a message it forwards."""
        content = message.content or ""
        attachments = list(getattr(message, "attachments", None) or [])
        for snapshot in getattr(message, "message_snapshots", None) or []:
            content += "\n" + (snapshot.content or "")
            attachments += snapshot.attachments
        return content, attachments

    def _crosspost(self, message: discord.Message, settings: dict) -> rules.Crosspost | None:
        content, attachments = self._whole(message)
        fingerprint = rules.message_fingerprint(content, [(a.filename, a.size) for a in attachments])
        if fingerprint is None:
            return None
        limit = int(settings.get("automod_crosspost_limit", 3) or 3)
        return self.crossposts.hit(message.guild.id, message.author.id, fingerprint, message.channel.id, message.id, limit)

    async def _image_fingerprint(self, attachment: discord.Attachment) -> int | None:
        """Fingerprint one picture from a small copy made by Discord's media
        proxy, so a large upload costs a few kilobytes to check."""
        url = attachment.proxy_url
        url += ("&" if "?" in url else "?") + "width=96&height=96"
        try:
            data = bytearray()
            async with self.bot.http_session.get(url, timeout=aiohttp.ClientTimeout(total=4)) as response:
                if response.status != 200:
                    return None
                async for chunk in response.content.iter_chunked(64 * 1024):
                    data.extend(chunk)
                    if len(data) > THUMBNAIL_MAX_BYTES:
                        return None
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None
        return await asyncio.to_thread(scamposts.image_fingerprint, bytes(data))

    async def _image_fingerprints(self, attachments: list) -> list[tuple[str, int]]:
        """(file name, fingerprint) for the pictures in a message."""
        images = [a for a in attachments if str(getattr(a, "content_type", "") or "").startswith("image/")][:IMAGES_CHECKED]
        if not images:
            return []
        found = await asyncio.gather(*(self._image_fingerprint(image) for image in images))
        return [(image.filename, fingerprint) for image, fingerprint in zip(images, found) if fingerprint is not None]

    async def _known_scam_post(self, message: discord.Message) -> int | None:
        """The shared list's scam this message's text or one of its pictures matches, or None.
        The caller records the hit once the server's own conditions let it count (F-258)."""
        content, attachments = self._whole(message)
        known = scamposts.load(self.bot.storage_path)
        post_id = known.match("text", scamposts.text_fingerprint(content))
        if post_id is None and known.active.get("image"):
            for _, fingerprint in await self._image_fingerprints(attachments):
                post_id = known.match("image", fingerprint, scamposts.IMAGE_DISTANCE)
                if post_id is not None:
                    break
        return post_id

    async def learn_scam_post(self, message: discord.Message, source: str, settings: dict | None = None) -> None:
        """Add a message another rule just caught to the shared list, if this
        server takes part in it (its scam message rule is on). Call it before
        deleting the message, while its pictures can still be fetched."""
        if settings is None:
            settings = get_guild_settings(self.bot.storage_path, message.guild.id)
        if not enabled_in(settings, "automod") or rules.rule_action(settings, "scampost") == "off":
            return
        try:
            content, attachments = self._whole(message)
            sample = scamposts.sample_of(content)
            owner_id = getattr(message.guild, "owner_id", None)  # one owner's servers are one voice
            learned = []
            fingerprint = scamposts.text_fingerprint(content)
            if fingerprint is not None:
                learned.append(scamposts.learn(self.bot.storage_path, "text", fingerprint, message.guild.id, sample, source, owner_id=owner_id))
            for filename, fingerprint in await self._image_fingerprints(attachments):
                learned.append(scamposts.learn(self.bot.storage_path, "image", fingerprint, message.guild.id, f"[picture: {filename}] {sample}"[:scamposts.SAMPLE_LENGTH],
                                               source, owner_id=owner_id, distance=scamposts.IMAGE_DISTANCE))
            if learned:
                LOGGER.info("Scam message from guild %s (%s) on the shared list: %s", message.guild.id, source, ", ".join(learned))
        except Exception:  # noqa: BLE001 - learning must never get in the way of removing the message
            LOGGER.exception("Could not add a scam message to the shared list")

    # ---------- scam account alerts ----------

    def _shares_scam_flags(self, guild_id: int, settings: dict | None = None) -> bool:
        if settings is None:
            settings = get_guild_settings(self.bot.storage_path, guild_id)
        return enabled_in(settings, "automod") and bool(settings.get("automod_scam_alerts"))

    async def flag_scam_account(self, message: discord.Message, source: str) -> None:
        """A strong rule caught this member here. If this server takes part,
        note it and tell the other taking-part servers the member is in."""
        try:
            guild, member = message.guild, message.author
            if not self._shares_scam_flags(guild.id):
                return
            scamflags.flag(self.bot.storage_path, member.id, guild.id, source)
            for other in self.bot.guilds:
                if other.id != guild.id and self._shares_scam_flags(other.id):
                    there = other.get_member(member.id)
                    if there is not None:
                        await self._alert_scam_account(other, there)
        except Exception:  # noqa: BLE001 - an alert must never get in the way of removing the message
            LOGGER.exception("Could not flag a scam account")

    async def _alert_scam_account(self, guild: discord.Guild, member: discord.Member, *, joined: bool = False) -> None:
        """Tell a server's moderators that other servers caught this member.
        Information only: nothing is done to the member."""
        flags = scamflags.flags_elsewhere(self.bot.storage_path, member.id, guild.id)
        if not flags:
            return
        channel_id = get_mod_log_channel_id(self.bot.storage_path, guild.id) or get_logging_channel_id(self.bot.storage_path, guild.id)
        channel = guild.get_channel(channel_id) if channel_id else None
        if channel is None or not scamflags.claim_alert(self.bot.storage_path, member.id, guild.id):
            return
        newest = flags[0]
        servers = "another server" if len(flags) == 1 else f"{len(flags)} other servers"
        text = (
            f"{member.mention} (`{member.id}`) {'just joined. They were' if joined else 'was'} caught by the scam filters of {servers} "
            f"in the last {scamflags.KEEP_SECONDS // 86400} days, most recently <t:{int(newest['flagged_at'])}:R> for "
            f"{scamflags.SOURCE_LABELS.get(newest['source'], 'a scam rule')}.\n\n"
            "Accounts that do this are usually hacked, and their owners often get them back. **Nothing was done to this member**; "
            "this is so you can keep an eye on them."
        )
        try:
            await channel.send(embed=self.bot.embeds.warning_embed("Possible Scam Account", text))
        except discord.HTTPException:
            pass

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        try:
            if not member.bot and self._shares_scam_flags(member.guild.id):
                await self._alert_scam_account(member.guild, member, joined=True)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Scam account check failed for a join in guild %s", member.guild.id)

    async def _delete_copies(self, guild: discord.Guild, copies: list[tuple[int, int]]) -> None:
        for channel_id, message_id in copies:
            channel = guild.get_channel_or_thread(channel_id)
            if channel is None:
                continue
            try:
                await channel.get_partial_message(message_id).delete()
            except discord.HTTPException:
                pass  # already gone, or the bot can't delete there

    async def _let_through_asked(self, message: discord.Message, rule: str, action: str) -> bool:
        """Ask the server's "Let it through if" (module nodes) about a rule that
        fired, before anything is done: True to act, False to let it through."""
        values = {"automod.rule": rules.RULE_LABELS[rule], "automod.action": action}
        return await hooks.gate(self.bot, message.guild, "automod", member=message.author, channel=message.channel, message=message, values=values)

    async def _enforce(self, message: discord.Message, rule: str, action: str, settings: dict) -> None:
        """Act on a rule that fired (the gate was already asked, see _let_through_asked)."""
        guild, member = message.guild, message.author
        label = rules.RULE_LABELS[rule]
        done = await self._act(message, rule, action, settings, label)
        if done is None:
            return  # nothing happened: no After spot
        values = {"automod.rule": label, "automod.action": done}
        hooks.after(self.bot, guild, "automod", member=member, channel=message.channel, values=values)

    async def _act(self, message: discord.Message, rule: str, action: str, settings: dict, label: str) -> str | None:
        """Delete the message and warn or mute. Returns what was really done ("warn",
        "mute", "delete"), or None when nothing was."""
        guild, member = message.guild, message.author
        deleted = False
        try:
            await message.delete()
            deleted = True
        except discord.Forbidden:  # the warn or mute still applies
            health.refused(self.bot, guild, "automod", "cant_delete", message.channel, needs=("view_channel", "manage_messages"))
        except discord.HTTPException:
            pass  # already gone; the warn or mute still applies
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
            return "warn"
        if action == "mute":
            duration_text = str(settings.get("automod_mute_duration", "10m"))
            delta = min(parse_duration(duration_text) or timedelta(minutes=10), MAX_TIMEOUT)
            if member.top_role >= guild.me.top_role:
                return "delete" if deleted else None
            try:
                await member.timeout(delta, reason=reason)
            except discord.Forbidden:
                health.refused(self.bot, guild, "automod", "cant_timeout", needs=("moderate_members",), title="Automod couldn't time someone out")
                return "delete" if deleted else None
            except discord.HTTPException:
                return "delete" if deleted else None
            if moderation is not None:
                await moderation._try_dm(
                    member, self.bot.embeds.warning_embed("You Were Muted", f"You were muted in **{guild.name}** for {duration_text}.\nReason: {reason}"), guild_id=guild.id
                )
                await moderation._log_mod_action(
                    guild, event="mute", title="🔇 Automod Mute", color=self.bot.embeds.warning_color,
                    target=member, moderator=self.bot.user, reason=reason, duration=duration_text,
                )
            return "mute"
        return "delete" if deleted else None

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

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        """Edits to messages outside the message cache (older ones, or from
        before a restart) only arrive here; cached ones go to on_message_edit."""
        if payload.cached_message is not None or payload.guild_id is None or "content" not in payload.data:
            return
        message = payload.message
        if getattr(message, "guild", None) is None or not isinstance(message.author, discord.Member):
            return  # without a member to check, there is nothing to apply the rules to
        try:
            await self.check(message, edited=True)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Automod failed on an uncached edit in guild %s", payload.guild_id)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Automod(bot))
