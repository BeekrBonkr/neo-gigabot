from __future__ import annotations

import logging
import time

import discord
from discord.ext import commands

from utils import ratelimits
from utils.automations import hooks
from utils.numbers import is_digits
from utils import tempvoice as store
from utils.modules import enabled_in
from utils.settings import get_guild_settings

LOGGER = logging.getLogger(__name__)
MAX_NAME_LENGTH = 100
TOLD_GAP = 600  # seconds between "can't make a room" notes to the same person


def channel_name(template: str, member: discord.Member) -> str:
    name = (template or "{name}'s channel").replace("{name}", member.display_name).replace("{user}", member.name).strip()
    return (name or f"{member.display_name}'s channel")[:MAX_NAME_LENGTH]


class TempVoice(commands.Cog):
    """Join-to-create voice channels: joining the server's "create a channel"
    room gives the member their own voice channel, which is deleted once it is
    empty. The owner can rename it, set its limit and move people in Discord."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._swept = False
        self._told: dict[tuple[int, int], float] = {}

    def _hub_id(self, guild_id: int) -> int | None:
        settings = get_guild_settings(self.bot.storage_path, guild_id)
        raw = str(settings.get("tempvoice_hub_channel_id") or "") if enabled_in(settings, "tempvoice") else ""
        return int(raw) if is_digits(raw) else None

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Channels that emptied while the bot was down would otherwise stay forever."""
        if self._swept:
            return
        self._swept = True
        for entry in store.all_channels(self.bot.storage_path):
            guild = self.bot.get_guild(entry["guild_id"])
            channel = guild.get_channel(entry["channel_id"]) if guild else None
            if channel is None:
                store.remove(self.bot.storage_path, entry["channel_id"])
            elif not channel.members:
                await self._delete(channel)

    async def _delete(self, channel: discord.abc.GuildChannel, *, announce: bool = True) -> None:
        """Delete an empty room. `announce`: run the "After a room is removed" spot
        (not for a room whose "made" spot never ran)."""
        hooks.bot_channel(getattr(getattr(channel, "guild", None), "id", 0), channel_id=channel.id)
        try:
            await channel.delete(reason="Temporary voice channel is empty")
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            LOGGER.warning("Could not delete temporary voice channel %s: %s", channel.id, exc)
            return  # keep the record so it is tried again
        store.remove(self.bot.storage_path, channel.id)
        if announce:
            hooks.after(self.bot, getattr(channel, "guild", None), "tempvoice", "removed", channel=channel)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        if before.channel == after.channel:
            return
        try:
            left = before.channel
            if left is not None and not left.members and store.get(self.bot.storage_path, left.id) is not None:
                await self._delete(left)
            if after.channel is not None and not member.bot and after.channel.id == self._hub_id(member.guild.id):
                await self.create_for(member, after.channel)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Temporary voice handling failed in guild %s", member.guild.id)

    async def create_for(self, member: discord.Member, hub: discord.VoiceChannel) -> None:
        guild = member.guild
        # Someone who already has a channel is sent back to it instead of getting a second one.
        for channel_id in store.for_owner(self.bot.storage_path, guild.id, member.id):
            existing = guild.get_channel(channel_id)
            if existing is not None:
                await self._move(member, existing)
                return
            store.remove(self.bot.storage_path, channel_id)
        if not await hooks.gate(self.bot, guild, "tempvoice", member=member, channel=hub):
            return  # the server's "Only make a room if" said no; they stay in the hub
        settings = get_guild_settings(self.bot.storage_path, guild.id)
        # Start from the hub's own permissions. A channel created with overwrites of its own does
        # not take its category's, so without this a channel made under a staff-only or
        # verified-only hub would be open to everyone.
        overwrites = dict(getattr(hub, "overwrites", None) or {})
        overwrites[member] = discord.PermissionOverwrite(manage_channels=True, move_members=True, connect=True, view_channel=True)
        overwrites[guild.me] = discord.PermissionOverwrite(manage_channels=True, move_members=True, connect=True, view_channel=True)
        name = channel_name(str(settings.get("tempvoice_name") or ""), member)
        hooks.bot_channel(guild.id, name=name)  # automations count it as the bot's own (audit 3 F-147)
        try:
            channel = await guild.create_voice_channel(
                name, category=hub.category, overwrites=overwrites,
                user_limit=int(settings.get("tempvoice_user_limit", 0) or 0), reason=f"Temporary voice channel for {member} ({member.id})",
            )
        except discord.RateLimited as exc:
            # Discord's channel-create limit for this server. discord.py raises this from its own bucket without asking
            # Discord again, and the bucket can outlast the real limit (a restart cleared it, 2026-12-06), so the time
            # said is an upper bound. Tell the person in the hub instead of leaving them sitting there (owner).
            LOGGER.warning("Temporary voice: Discord rate-limited channel creation in guild %s for %.0fs", guild.id, ratelimits.retry_after(exc))
            await self._tell_blocked(member, hub, ratelimits.retry_after(exc))
            return
        except discord.HTTPException as exc:
            LOGGER.warning("Could not create a temporary voice channel in guild %s: %s", guild.id, exc)
            return
        store.add(self.bot.storage_path, channel.id, guild.id, member.id)
        if not await self._move(member, channel):
            await self._delete(channel, announce=False)  # they left before they could be moved: it was never really made
            return
        hooks.after(self.bot, guild, "tempvoice", member=member, channel=channel, values={"room.owner": discord.utils.escape_mentions(member.display_name)})

    async def _tell_blocked(self, member: discord.Member, hub: discord.VoiceChannel, seconds: float) -> None:
        """Tell someone in the hub that rooms can't be made right now, at most once every 10 minutes each:
        in the hub's own text chat, else by DM."""
        key = (member.guild.id, member.id)
        now = time.monotonic()
        if now - self._told.get(key, -TOLD_GAP) < TOLD_GAP:
            return
        self._told[key] = now
        text = (f"{member.mention} I can't make you a room right now: Discord is limiting how many channels I can create in this server. "
                f"Rooms should work again {ratelimits.when_text(seconds, upper=True)}.")
        mentions = discord.AllowedMentions(users=[member], roles=False, everyone=False)
        try:
            await hub.send(text, allowed_mentions=mentions, delete_after=120)
            return
        except (discord.HTTPException, AttributeError):
            pass
        try:
            await member.send(text.replace(member.mention + " ", "", 1) + f" (in **{discord.utils.escape_markdown(member.guild.name)}**)")
        except discord.HTTPException:
            pass

    async def _move(self, member: discord.Member, channel: discord.abc.GuildChannel) -> bool:
        try:
            await member.move_to(channel, reason="Temporary voice channel")
            return True
        except discord.HTTPException:
            return False


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TempVoice(bot))
