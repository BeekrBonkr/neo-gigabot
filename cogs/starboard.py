from __future__ import annotations

import asyncio
import logging
import weakref

import discord
from discord.ext import commands

from utils import health
from utils.automations import hooks
from utils.modules import module_enabled
from utils.settings import (
    get_starboard_channel_id,
    get_starboard_emoji,
    get_starboard_threshold,
    starboard_ignores_nsfw,
    starboard_includes_private,
    starboard_selfstar_allowed,
)
from utils.starboard import delete_starboard_post, get_starboard_post, save_starboard_post

LOGGER = logging.getLogger(__name__)

MAX_QUOTED_CONTENT = 1000


class Starboard(commands.Cog):
    """Reposts community-starred messages into a configured starboard channel
    once they collect enough ⭐ reactions. Configure the channel and threshold
    from /settings → Starboard; no channel configured means the feature is off."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # one lock per starred message, so two reactions at once can't both post it;
        # a lock is forgotten once nobody holds or waits for it
        self._locks: weakref.WeakValueDictionary[tuple[int, int], asyncio.Lock] = weakref.WeakValueDictionary()

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        await self._handle_star_change(payload)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        await self._handle_star_change(payload)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        # Keep the table from accumulating rows for messages that no longer exist.
        # The starboard post itself is left up - the moment was still starred.
        if payload.guild_id is not None:
            delete_starboard_post(self.bot.storage_path, payload.guild_id, payload.message_id)

    async def _handle_star_change(self, payload: discord.RawReactionActionEvent) -> None:
        if payload.guild_id is None or not module_enabled(self.bot.storage_path, payload.guild_id, "starboard"):
            return
        star_emoji = get_starboard_emoji(self.bot.storage_path, payload.guild_id)
        if str(payload.emoji) != star_emoji:
            return

        starboard_channel_id = get_starboard_channel_id(self.bot.storage_path, payload.guild_id)
        if starboard_channel_id is None or payload.channel_id == starboard_channel_id:
            # Off, or someone starring a starboard post itself - don't recurse.
            return

        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        starboard_channel = guild.get_channel(starboard_channel_id)
        if not isinstance(starboard_channel, discord.TextChannel):
            return
        source_channel = guild.get_channel(payload.channel_id) or guild.get_thread(payload.channel_id)
        if source_channel is None or not hasattr(source_channel, "fetch_message"):
            return
        if starboard_ignores_nsfw(self.bot.storage_path, guild.id):
            is_nsfw = getattr(source_channel, "is_nsfw", None)
            if callable(is_nsfw) and is_nsfw():
                return

        if not starboard_includes_private(self.bot.storage_path, guild.id) and not self._everyone_sees(guild, source_channel, starboard_channel):
            return  # a staff-only channel's messages don't belong on a public board

        key = (guild.id, payload.message_id)
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        async with lock:
            await self._sync_post(guild, starboard_channel, source_channel, payload.message_id, star_emoji)

    async def _sync_post(self, guild: discord.Guild, starboard_channel: discord.TextChannel, source_channel,
                         message_id: int, star_emoji: str) -> None:
        """Post a starred message, or update its post, from its current star count."""
        try:
            message = await source_channel.fetch_message(message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return

        reaction = next((r for r in message.reactions if str(r.emoji) == star_emoji), None)
        star_count = reaction.count if reaction is not None else 0
        if (
            reaction is not None
            and star_count > 0
            and not starboard_selfstar_allowed(self.bot.storage_path, guild.id)
            and await self._author_reacted(reaction, message.author.id)
        ):
            star_count -= 1
        existing = get_starboard_post(self.bot.storage_path, guild.id, message.id)

        if existing is not None:
            await self._update_existing_post(guild, starboard_channel, message, existing, star_count, star_emoji)
            return

        if star_count < get_starboard_threshold(self.bot.storage_path, guild.id):
            return
        if not await hooks.gate(self.bot, guild, "starboard", member=message.author, channel=source_channel, message=message):
            return  # the server's "Only post if" said no (asked again on the next star)

        try:
            starboard_message = await starboard_channel.send(
                content=f"{star_emoji} **{star_count}** {source_channel.mention}",
                embed=self._build_star_embed(message),
            )
        except discord.HTTPException as exc:
            LOGGER.warning("Could not post to starboard channel %s in guild %s: %s", starboard_channel.id, guild.id, exc)
            if isinstance(exc, discord.Forbidden):
                health.refused(self.bot, guild, "starboard", "cant_post", starboard_channel, needs=("send_messages", "embed_links"))
            return

        save_starboard_post(self.bot.storage_path, guild.id, message.id, starboard_message.id, star_count)
        hooks.after(self.bot, guild, "starboard", member=message.author, channel=source_channel, message=message,
                    values={"starboard.stars": str(star_count), "starboard.link": getattr(starboard_message, "jump_url", ""),
                            "starboard.message_link": getattr(message, "jump_url", "")})

    @staticmethod
    def _everyone_sees(guild: discord.Guild, channel, board=None) -> bool:
        """Whether this channel is as public as the starboard: @everyone can
        see it, or every role (and @everyone) that can see the starboard can
        see it too, as in a server closed to unverified accounts. A thread
        counts as its channel; private threads never do."""
        if isinstance(channel, discord.Thread):
            if channel.type == discord.ChannelType.private_thread:
                return False
            channel = channel.parent
            if channel is None:
                return False
        everyone = guild.default_role
        if Starboard._role_sees(everyone, everyone, channel):
            return True
        if board is None:
            return False
        roles = [everyone, *getattr(guild, "roles", ())]
        for source in (board, channel):
            roles += [target for target in getattr(source, "overwrites", {}) if hasattr(target, "permissions")]  # roles, not members
        board_viewers = [role for role in roles if Starboard._role_sees(everyone, role, board)]
        if not board_viewers:
            return False  # a starboard only staff see: keep to the old rule
        return all(Starboard._role_sees(everyone, role, channel) for role in board_viewers)

    @staticmethod
    def _role_sees(everyone, role, channel) -> bool:
        """Whether a member holding only `role` (and @everyone) can see the
        channel, by Discord's order: base permissions, Administrator, then the
        @everyone overwrite, then the role's own. Administrators are left out
        (they see everything, so they never make a channel count as public)."""
        if role.permissions.administrator and role is not everyone:
            return False
        if everyone.permissions.administrator:
            return True
        view = bool(everyone.permissions.view_channel or role.permissions.view_channel)
        base = channel.overwrites_for(everyone).view_channel
        if base is not None:
            view = base
        if role is not everyone:
            own = channel.overwrites_for(role).view_channel
            if own is not None:
                view = own
        return view

    async def _author_reacted(self, reaction: discord.Reaction, author_id: int) -> bool:
        """Whether the message author is among a reaction's reactors. Costs a
        users() fetch, so only called when self-stars are disallowed."""
        try:
            async for user in reaction.users():
                if user.id == author_id:
                    return True
        except discord.HTTPException:
            pass
        return False

    async def _update_existing_post(
        self,
        guild: discord.Guild,
        starboard_channel: discord.TextChannel,
        message: discord.Message,
        existing: dict,
        star_count: int,
        star_emoji: str,
    ) -> None:
        if star_count == existing["star_count"]:
            return

        try:
            starboard_message = await starboard_channel.fetch_message(existing["starboard_message_id"])
            await starboard_message.edit(content=f"{star_emoji} **{star_count}** {message.channel.mention}")
        except discord.NotFound:
            # The starboard post was deleted (probably by a mod) - treat that
            # as "don't showcase this one", not as a request to repost it.
            delete_starboard_post(self.bot.storage_path, guild.id, message.id)
            return
        except (discord.Forbidden, discord.HTTPException):
            return

        save_starboard_post(self.bot.storage_path, guild.id, message.id, starboard_message.id, star_count)

    def _build_star_embed(self, message: discord.Message) -> discord.Embed:
        content = message.content or ""
        if len(content) > MAX_QUOTED_CONTENT:
            content = content[: MAX_QUOTED_CONTENT - 1] + "…"

        embed = self.bot.embeds.create(
            description=content or "*(no text content)*",
            color=discord.Color.gold(),
            author_name=str(message.author),
            author_icon_url=message.author.display_avatar.url,
            fields=[self.bot.embeds.field("Source", f"[Jump to message]({message.jump_url})", False)],
            timestamp=False,
        )
        embed.timestamp = message.created_at

        image_attachment = next(
            (a for a in message.attachments if (a.content_type or "").startswith("image/")),
            None,
        )
        if image_attachment is not None:
            embed.set_image(url=image_attachment.url)
        elif message.attachments:
            embed.add_field(name="Attachments", value=str(len(message.attachments)), inline=True)

        return embed


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Starboard(bot))
