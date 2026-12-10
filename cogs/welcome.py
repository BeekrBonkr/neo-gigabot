from __future__ import annotations

import asyncio
import io
import logging

import discord
from discord.ext import commands

from cogs import antiraid
from utils import health
from utils.automations import hooks
from utils.modules import enabled_in
from utils.settings import WELCOME_STYLES, get_embed_color_value, get_guild_settings, get_welcome_delete_after, parse_hex_color
from utils.welcome_card import card_options, card_text, render_card

LOGGER = logging.getLogger(__name__)


def _plain(name: str) -> str:
    """A name as text and nothing more. People choose their own names, and a
    name written as a link or a mention would otherwise be posted by the bot
    as one."""
    return discord.utils.escape_mentions(discord.utils.escape_markdown(name))


def _substitute(template: str, member: discord.Member) -> str:
    """Fill in a greeting. {mention} pings them, {user} is their username,
    {name} their display name, {server} the server and {count} how many
    members it has now."""
    return (
        template.replace("{mention}", member.mention)
        .replace("{server}", member.guild.name)
        .replace("{user}", _plain(str(member)))
        .replace("{name}", _plain(member.display_name))
        .replace("{count}", f"{member.guild.member_count or 0:,}")
    )


class Welcome(commands.Cog):
    """Sends the configured join/leave greeting to the configured channel(s).

    A join greeting is any of plain text, an embed and a generated image
    card (welcome_styles), posted together as one message, and can also be
    sent to the new member as a DM. Welcome and leave are separate modules.

    Deliberately separate from cogs/logging.py's own on_member_join/remove
    listeners - that cog is a private audit trail for server admins, this one
    is a public greeting. They share a trigger event, not a purpose.
    """

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # The greeting template is admin-provided text; only allow user pings so a
    # template containing @everyone/@here or a role mention can't mass-ping on
    # every single join/leave.
    _ALLOWED_MENTIONS = discord.AllowedMentions(users=True, everyone=False, roles=False)

    async def _send_to_configured_channels(self, guild: discord.Guild, channel_ids: list, content: str | None, *,
                                           embed: discord.Embed | None = None, image: bytes | None = None,
                                           module: str = "welcome") -> list[discord.Message]:
        """Post in each channel; the messages that went out, in order."""
        sent: list[discord.Message] = []
        # 0 means keep the greeting; anything else auto-deletes it after that
        # many seconds so busy servers don't accumulate join/leave noise.
        delete_after = get_welcome_delete_after(self.bot.storage_path, guild.id) or None
        for raw_id in channel_ids:
            try:
                channel_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            channel = guild.get_channel(channel_id)
            if isinstance(channel, discord.TextChannel):
                kwargs = {}
                if embed is not None:
                    kwargs["embed"] = embed
                if image is not None:  # a File can only be sent once, so each channel gets its own
                    kwargs["file"] = discord.File(io.BytesIO(image), filename="welcome.png", description="Welcome card")
                try:
                    sent.append(await channel.send(content, allowed_mentions=self._ALLOWED_MENTIONS, delete_after=delete_after, **kwargs))
                except discord.Forbidden:
                    health.refused(self.bot, guild, module, "cant_post", channel,
                                   needs=("send_messages", "embed_links", "attach_files") if image is not None else ("send_messages", "embed_links"))
                except discord.HTTPException:
                    pass
        return sent

    def _accent(self, settings: dict, guild_id: int) -> int | None:
        return parse_hex_color(str(settings.get("welcome_embed_color") or "")) or get_embed_color_value(self.bot.storage_path, guild_id)

    def build_embed(self, member: discord.Member, settings: dict, *, with_message: bool = True, card: bool = False) -> discord.Embed:
        """The embed greeting. `with_message` is False when the join message
        is already the text above it; `card` puts the generated image inside
        the embed in place of the banner."""
        accent = self._accent(settings, member.guild.id)
        embed = discord.Embed(
            title=_substitute(str(settings.get("welcome_embed_title") or ""), member)[:256] or None,
            description=(_substitute(str(settings.get("join_message") or ""), member)[:4000] or None) if with_message else None,
            color=discord.Color(accent) if accent is not None else discord.Color.blurple(),
        )
        image_url = str(settings.get("welcome_embed_image_url") or "")
        if card:
            embed.set_image(url="attachment://welcome.png")  # the card already shows the avatar
        else:
            embed.set_thumbnail(url=member.display_avatar.url)
            if image_url.startswith("https://"):
                embed.set_image(url=image_url)
        footer = _substitute(str(settings.get("welcome_embed_footer") or ""), member)
        if footer:
            embed.set_footer(text=footer[:2048])
        return embed

    async def build_card(self, member: discord.Member, settings: dict) -> bytes | None:
        """The welcome image, or None if it couldn't be made (the text still goes out)."""
        try:
            avatar = await member.display_avatar.replace(size=256, format="png").read()
        except (discord.HTTPException, ValueError):
            avatar = None
        count = member.guild.member_count or 0
        fill = {"name": member.display_name, "user": str(member), "server": member.guild.name, "count": count}
        try:
            options = card_options(self.bot.storage_path, member.guild.id, settings)
            return await asyncio.get_running_loop().run_in_executor(
                None, lambda: render_card(
                    avatar, name=member.display_name, server=member.guild.name, member_number=count,
                    title=card_text(str(settings.get("welcome_card_title") or ""), **fill),
                    subtitle=card_text(str(settings.get("welcome_card_subtitle") or ""), **fill), **options),
            )
        except Exception:  # noqa: BLE001
            LOGGER.exception("Could not render a welcome card in guild %s", member.guild.id)
            return None

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            return
        settings = get_guild_settings(self.bot.storage_path, member.guild.id)
        if not enabled_in(settings, "welcome"):
            return
        if antiraid.turned_away(self.bot, member):
            return  # being kicked by anti-raid: no greeting
        if not await hooks.gate(self.bot, member.guild, "welcome", member=member):
            return  # the server's "Only greet if" said no

        dm_text = str(settings.get("welcome_dm_message") or "")
        if dm_text:
            try:
                await member.send(_substitute(dm_text, member)[:2000], allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass  # DMs closed; the channel greeting still goes out

        channel_ids = settings.get("welcome_channel_ids", []) or []
        chosen = settings.get("welcome_styles") or []
        styles = [style for style in WELCOME_STYLES if style in chosen]
        if not channel_ids or not styles:
            if dm_text:
                hooks.after(self.bot, member.guild, "welcome", member=member)
            return
        # Every chosen form goes out as one message: the text on top, then the
        # embed, with the image inside the embed or on its own.
        text = _substitute(str(settings.get("join_message") or ""), member)
        card = await self.build_card(member, settings) if "image" in styles else None
        embed = self.build_embed(member, settings, with_message="text" not in styles, card=card is not None) if "embed" in styles else None
        if "text" in styles or embed is None:
            content = text or (member.mention if card is not None or embed is not None else "")
        else:
            content = member.mention  # the embed carries the message; this is the ping
        if not content and embed is None and card is None:
            return
        sent = await self._send_to_configured_channels(member.guild, channel_ids, content or None, embed=embed, image=card)
        if sent or dm_text:
            first = sent[0] if sent else None
            hooks.after(self.bot, member.guild, "welcome", member=member, channel=getattr(first, "channel", None), message=first)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if member.bot:
            return
        settings = get_guild_settings(self.bot.storage_path, member.guild.id)
        if not enabled_in(settings, "leave"):
            return
        # Leave messages go to their own channels when configured, otherwise
        # they share the welcome channel(s) as before.
        channel_ids = settings.get("leave_channel_ids") or settings.get("welcome_channel_ids") or []
        message = settings.get("leave_message") or ""
        if not channel_ids or not message:
            return
        if not await hooks.gate(self.bot, member.guild, "leave", member=member):  # the server's own conditions (module nodes)
            return
        sent = await self._send_to_configured_channels(member.guild, channel_ids, _substitute(message, member), module="leave")
        if sent:
            first = sent[0]
            hooks.after(self.bot, member.guild, "leave", member=member, channel=getattr(first, "channel", None), message=first)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Welcome(bot))
