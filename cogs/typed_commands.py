"""Typed slash commands for a test bot (beta builds only): see utils/typed_commands.py."""

from __future__ import annotations

import discord
from discord.ext import commands

from utils import test_bots, typed_commands


class TypedCommands(commands.Cog):
    """No commands of its own. Does nothing unless TEST_BOT_IDS is set on a beta build."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not test_bots.trusted_ids() or not message.content.startswith(typed_commands.PREFIX):
            return
        await typed_commands.run(self.bot, message)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TypedCommands(bot))
