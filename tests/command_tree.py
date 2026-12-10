"""The bot's real command tree, loaded once for tests that need the commands
as Discord would see them (utils/automations/commands.py)."""

from __future__ import annotations

import asyncio
import functools
import tempfile
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands


class FrozenTree:
    """The commands of a loaded tree, kept after the cogs were unloaded again."""

    def __init__(self, slash, menus):
        self.slash, self.menus = slash, menus

    def walk_commands(self):
        return list(self.slash)

    def get_commands(self, type=None):
        return [menu for menu in self.menus if type is None or menu.type == type]


@functools.lru_cache(maxsize=1)
def real_tree() -> FrozenTree:
    import main

    async def load():
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none(), help_command=None)
        bot.project_root = Path(main.__file__).resolve().parent
        bot.storage_path = Path(tempfile.mkdtemp())
        for extension in main.COGS:
            await bot.load_extension(extension)
        slash = [c for c in bot.tree.walk_commands() if isinstance(c, app_commands.Command)]
        menus = [m for kind in (discord.AppCommandType.message, discord.AppCommandType.user) for m in bot.tree.get_commands(type=kind)]
        for extension in main.COGS:  # stops the background loops the cogs started
            await bot.unload_extension(extension)
        return FrozenTree(slash, menus)

    return asyncio.run(load())


def bind_real_tree():
    from utils.automations import commands as catalog

    catalog.bind(real_tree())
    return catalog
