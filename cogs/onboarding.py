"""Hello when the bot is added to a server (owner, 2026-12-06).

Most servers added the bot and never used it: nothing told them where to
start. Now, once per server ever:

- a short hello in the server's system channel (or the first channel everyone
  can read and the bot can post in), with buttons to set it up on the website,
  see the commands and reach the support server;
- a DM to whoever added the bot, found in the audit log, with the same links.

A server the bot is told to leave (a banned one) gets neither. Nothing is sent
again when the bot is removed and added back.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import discord
from discord.ext import commands

from utils.db import connect
from utils.website import site_url

LOGGER = logging.getLogger(__name__)
SETTLE_SECONDS = 3   # let a banned server's leave happen first
AUDIT_WINDOW = 120   # a bot_add entry this recent is the one that added us

CREATE_SQL = "CREATE TABLE IF NOT EXISTS onboarding_sent (guild_id INTEGER PRIMARY KEY, sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"


def ensure_table(storage_path: Path) -> None:
    with connect(storage_path) as connection:
        connection.execute(CREATE_SQL)


def claim(storage_path: Path, guild_id: int) -> bool:
    """True the first time for a server, False ever after."""
    ensure_table(storage_path)
    with connect(storage_path) as connection:
        return connection.execute("INSERT OR IGNORE INTO onboarding_sent (guild_id) VALUES (?)", (int(guild_id),)).rowcount == 1


def hello_channel(guild: discord.Guild) -> discord.TextChannel | None:
    """The system channel if the bot can post there, else the first text
    channel @everyone can read and the bot can post an embed in."""
    me = guild.me

    def usable(channel: Any) -> bool:
        if channel is None or me is None or not hasattr(channel, "send"):  # system_channel and text_channels are text channels
            return False
        mine = channel.permissions_for(me)
        return mine.view_channel and mine.send_messages and mine.embed_links

    system = guild.system_channel
    if usable(system):
        return system
    everyone = guild.default_role
    for channel in sorted(guild.text_channels, key=lambda c: (c.category.position if c.category else -1, c.position)):
        if usable(channel) and channel.permissions_for(everyone).view_channel:
            return channel
    return None


def links(bot: Any, guild_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    setup = site_url(bot, f"/app/{guild_id}")
    if setup:
        view.add_item(discord.ui.Button(label="Set up on the website", url=setup, emoji="⚙️"))
    commands_page = site_url(bot, "/commands")
    if commands_page:
        view.add_item(discord.ui.Button(label="Commands", url=commands_page, emoji="📜"))
    support = str(getattr(getattr(bot, "config", None), "support_server_invite", "") or "")
    if support.startswith("https://"):
        view.add_item(discord.ui.Button(label="Support server", url=support, emoji="💬"))
    return view


def hello_embed(bot: Any, guild: discord.Guild) -> discord.Embed:
    name = bot.user.name if bot.user else "Neo-GigaBot"
    where = "on the website" if site_url(bot) else "with `/settings`"
    return bot.embeds.info_embed(
        f"👋 Thanks for adding {name}!",
        f"I do music, images and quotes, fun and games, plus moderation, welcome messages, tickets, role menus and more.\n\n"
        f"**Most features start off.** Turn on what you want {where}: the Get started list walks you through it.\n"
        f"Type `/help` any time to see what I can do.",
    )


def dm_embed(bot: Any, guild: discord.Guild) -> discord.Embed:
    name = bot.user.name if bot.user else "Neo-GigaBot"
    where = "Your server's page on the website has" if site_url(bot) else "`/settings` in your server has"
    return bot.embeds.info_embed(
        f"Thanks for adding {name} to {guild.name}!",
        f"{where} a short **Get started** list: pick a few features (welcome messages, auto roles, starboard, "
        f"tickets, music and more) and switch them on.\n\nThis is the only DM I'll send about it.",
    )


class Onboarding(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._tasks: set[asyncio.Task] = set()

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        task = asyncio.create_task(self.greet(guild))  # kept: a task with no reference can be collected mid-way
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def greet(self, guild: discord.Guild) -> None:
        await asyncio.sleep(SETTLE_SECONDS)
        if self.bot.get_guild(guild.id) is None:
            return  # it left again (a banned server)
        try:
            if not claim(self.bot.storage_path, guild.id):
                return
        except Exception:  # noqa: BLE001 - a hello is not worth an error alert
            LOGGER.exception("Could not record the hello for guild %s", guild.id)
            return
        channel = hello_channel(guild)
        if channel is not None:
            try:
                await channel.send(embed=hello_embed(self.bot, guild), view=links(self.bot, guild.id))
            except discord.HTTPException as exc:
                LOGGER.info("Could not post the hello in guild %s: %s", guild.id, exc)
        adder = await self.adder(guild)
        if adder is not None:
            try:
                await adder.send(embed=dm_embed(self.bot, guild), view=links(self.bot, guild.id))
            except discord.HTTPException:
                pass  # DMs closed: the hello in the server is enough

    async def adder(self, guild: discord.Guild) -> discord.abc.User | None:
        """Whoever added the bot, from the audit log, if the bot may read it."""
        me = guild.me
        if me is None or not me.guild_permissions.view_audit_log:
            return None
        try:
            async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.bot_add):
                target = getattr(entry.target, "id", None)
                fresh = (discord.utils.utcnow() - entry.created_at).total_seconds() <= AUDIT_WINDOW
                if target == me.id and fresh and entry.user is not None and not entry.user.bot:
                    return entry.user
        except discord.HTTPException:
            return None
        return None


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Onboarding(bot))
