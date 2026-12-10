from __future__ import annotations

import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

from utils import health
from utils import stickies as store
from utils.modules import module_enabled

LOGGER = logging.getLogger(__name__)
NO_MENTIONS = discord.AllowedMentions.none()


class Stickies(commands.Cog):
    """Sticky messages: /sticky add keeps a message at the bottom of a channel. As
    people talk, the bot deletes its last copy and posts a new one, after 15
    seconds or 5 messages (35 seconds or 13 messages for a slow sticky)."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.pacer = store.Pacer()
        self._locks: dict[int, asyncio.Lock] = {}

    async def post(self, channel: discord.abc.Messageable, sticky: dict) -> None:
        """Delete the previous copy and send a fresh one. `sticky` may be
        stale by the time the lock is free (another re-post may have run), so
        the row is read again inside it."""
        lock = self._locks.setdefault(channel.id, asyncio.Lock())
        async with lock:
            sticky = store.get(self.bot.storage_path, channel.id)
            if not sticky or not sticky["active"]:
                return  # removed or paused while this one waited
            if sticky.get("last_message_id"):
                try:
                    await channel.get_partial_message(sticky["last_message_id"]).delete()
                except discord.HTTPException:
                    pass  # already gone
            try:
                if sticky["embed"]:
                    message = await channel.send(embed=self.bot.embeds.info_embed("Stickied Message", sticky["content"]), allowed_mentions=NO_MENTIONS)
                else:
                    message = await channel.send(store.HEADER + sticky["content"], allowed_mentions=NO_MENTIONS)
            except discord.HTTPException as exc:
                LOGGER.warning("Could not post the sticky in channel %s: %s", channel.id, exc)
                if isinstance(exc, discord.Forbidden):
                    health.refused(self.bot, channel.guild, "stickies", "cant_post", channel,
                                   needs=("send_messages", "embed_links") if sticky["embed"] else ("send_messages",))
                store.set_last_message(self.bot.storage_path, channel.id, None)
                return
            store.set_last_message(self.bot.storage_path, channel.id, message.id)
            self.pacer.posted(channel.id)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.channel.id not in store.active_channels(self.bot.storage_path):
            return
        if self.bot.user is not None and message.author.id == self.bot.user.id:
            return  # the sticky itself, and the bot's own replies, don't count
        if not module_enabled(self.bot.storage_path, message.guild.id, "stickies"):
            return
        try:
            sticky = store.get(self.bot.storage_path, message.channel.id)
            if sticky and sticky["active"] and self.pacer.should_post(message.channel.id, bool(sticky["slow"])):
                await self.post(message.channel, sticky)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Sticky handling failed in channel %s", message.channel.id)

    sticky = app_commands.Group(
        name="sticky", description="Keep a message at the bottom of a channel.", guild_only=True,
        default_permissions=discord.Permissions(manage_messages=True),
    )

    async def _can_embed(self, interaction: discord.Interaction) -> bool:
        permissions = interaction.channel.permissions_for(interaction.guild.me) if interaction.guild.me else None
        if permissions is not None and not permissions.embed_links:
            await self.bot.embeds.error_interaction(interaction, "Missing Permissions", "I need Embed Links in this channel to post an embed.", ephemeral=True)
            return False
        return True

    @sticky.command(name="add", description="Stick a message to the bottom of this channel (or replace the one there).")
    @app_commands.describe(
        message="The text to keep at the bottom. Type \\n for a new line.",
        embed="Post it as an embed instead of plain text.",
        slow="Re-post it less often, for busy channels.",
    )
    @app_commands.checks.has_permissions(manage_messages=True)
    async def add(self, interaction: discord.Interaction, message: app_commands.Range[str, 1, store.MAX_CONTENT_LENGTH],
                  embed: bool = False, slow: bool = False) -> None:
        if embed and not await self._can_embed(interaction):
            return
        try:
            sticky = store.set_sticky(self.bot.storage_path, interaction.guild.id, interaction.channel.id, message, interaction.user.id, embed=embed, slow=slow)
        except store.StickyError as exc:
            await self.bot.embeds.error_interaction(interaction, "Not Stuck", str(exc), ephemeral=True)
            return
        await self.bot.embeds.success_interaction(interaction, "Sticky Added", "Use `/sticky pause` to pause it or `/sticky remove` to delete it.", ephemeral=True)
        await self.post(interaction.channel, sticky)

    @sticky.command(name="edit", description="Change this channel's sticky: its text, or how it is posted.")
    @app_commands.describe(
        message="New text (leave empty to keep it). Type \\n for a new line.",
        embed="Post it as an embed instead of plain text.",
        slow="Re-post it less often, for busy channels.",
    )
    @app_commands.checks.has_permissions(manage_messages=True)
    async def edit(self, interaction: discord.Interaction, message: app_commands.Range[str, 1, store.MAX_CONTENT_LENGTH] | None = None,
                   embed: bool | None = None, slow: bool | None = None) -> None:
        current = store.get(self.bot.storage_path, interaction.channel.id)
        if current is None:
            await self.bot.embeds.error_interaction(interaction, "No Sticky", "There is no sticky in this channel. Create one with `/sticky add`.", ephemeral=True)
            return
        if message is None and embed is None and slow is None:
            await self.bot.embeds.error_interaction(interaction, "Nothing To Change", "Give a new message, or choose embed or slow.", ephemeral=True)
            return
        as_embed = bool(current["embed"]) if embed is None else embed
        if as_embed and not await self._can_embed(interaction):
            return
        try:
            sticky = store.set_sticky(self.bot.storage_path, interaction.guild.id, interaction.channel.id, message or current["content"], interaction.user.id,
                                      embed=as_embed, slow=bool(current["slow"]) if slow is None else slow)
        except store.StickyError as exc:
            await self.bot.embeds.error_interaction(interaction, "Not Changed", str(exc), ephemeral=True)
            return
        if not current["active"]:
            store.set_active(self.bot.storage_path, interaction.channel.id, False)  # an edit doesn't resume a paused sticky
            await self.bot.embeds.success_interaction(interaction, "Sticky Changed", "It stays paused until `/sticky resume`.", ephemeral=True)
            return
        await self.bot.embeds.success_interaction(interaction, "Sticky Changed", "The new version is at the bottom of the channel.", ephemeral=True)
        await self.post(interaction.channel, sticky)

    @sticky.command(name="pause", description="Pause the sticky in this channel. /sticky resume brings it back.")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def pause(self, interaction: discord.Interaction) -> None:
        sticky = store.set_active(self.bot.storage_path, interaction.channel.id, False)
        if sticky is None:
            await self.bot.embeds.error_interaction(interaction, "No Sticky", "There is no sticky in this channel.", ephemeral=True)
            return
        await self.bot.embeds.success_interaction(interaction, "Sticky Paused", "The message is kept; `/sticky resume` restarts it.", ephemeral=True)

    @sticky.command(name="resume", description="Restart this channel's paused sticky with its previous message.")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def resume(self, interaction: discord.Interaction) -> None:
        sticky = store.set_active(self.bot.storage_path, interaction.channel.id, True)
        if sticky is None:
            await self.bot.embeds.error_interaction(interaction, "No Sticky", "There is no sticky in this channel. Create one with `/sticky add`.", ephemeral=True)
            return
        await self.bot.embeds.success_interaction(interaction, "Sticky Resumed", "It is back at the bottom of the channel.", ephemeral=True)
        await self.post(interaction.channel, sticky)

    @sticky.command(name="remove", description="Stop and delete the sticky in this channel.")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def remove(self, interaction: discord.Interaction) -> None:
        sticky = store.remove(self.bot.storage_path, interaction.channel.id)
        if sticky is None:
            await self.bot.embeds.error_interaction(interaction, "No Sticky", "There is no sticky in this channel.", ephemeral=True)
            return
        self.pacer.forget(interaction.channel.id)
        if sticky.get("last_message_id"):
            try:
                await interaction.channel.get_partial_message(sticky["last_message_id"]).delete()
            except discord.HTTPException:
                pass
        await self.bot.embeds.success_interaction(interaction, "Sticky Removed", "The sticky in this channel is gone.", ephemeral=True)

    @sticky.command(name="list", description="List the stickies in this server.")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def list_stickies(self, interaction: discord.Interaction) -> None:
        stickies = store.list_for_guild(self.bot.storage_path, interaction.guild.id)
        lines = [
            f"<#{s['channel_id']}> · {'active' if s['active'] else 'paused'}{', slow' if s['slow'] else ''}{', embed' if s['embed'] else ''}\n> {s['content'][:120]}"
            for s in stickies
        ] or ["No stickies. Create one with `/sticky add` in the channel it belongs to."]
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed(f"Stickies ({len(stickies)})", "\n".join(lines)[:4000]), ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Stickies(bot))
