"""Housekeeping that runs on its own: forgetting servers the bot was removed from."""

from __future__ import annotations

import logging

import discord
from discord.ext import commands, tasks

from utils import departures

LOGGER = logging.getLogger(__name__)


class Upkeep(commands.Cog):
    """Background housekeeping. No commands."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self._departed.start()

    async def cog_unload(self) -> None:
        self._departed.cancel()

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        departures.bot_left(self.bot.storage_path, guild.id)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        departures.bot_returned(self.bot.storage_path, guild.id)

    @tasks.loop(hours=1)
    async def _departed(self) -> None:
        """Delete what was stored for servers that removed the bot over 30 days ago."""
        try:
            gone = departures.delete_departed(self.bot.storage_path, {guild.id for guild in self.bot.guilds})
            if gone:
                LOGGER.info("Deleted the stored data of %s departed server(s)", len(gone))
        except Exception:  # noqa: BLE001 - try again next hour
            LOGGER.exception("Deleting departed servers' data failed")

    @_departed.before_loop
    async def _before_departed(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Upkeep(bot))
