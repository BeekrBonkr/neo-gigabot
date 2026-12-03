"""/schedule moved into Automations (owner decision 2026-12-03): the "On a
schedule" event does what scheduled actions did, and more. The commands stay so
people who type them are pointed there; anything still stored is turned into an
automation at start-up (utils/automations/migrate_schedules.py)."""

from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from utils.website import site_link

LOGGER = logging.getLogger(__name__)


class Schedules(commands.Cog):
    """Points /schedule at Automations, and moves anything still scheduled there."""

    schedule = app_commands.Group(
        name="schedule", description="Scheduled actions are now automations with the \"When the schedule fires\" event.", guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        from utils.automations.migrate_schedules import migrate

        try:
            made = migrate(self.bot.storage_path)
        except Exception:  # noqa: BLE001 - kept, and tried again at the next start
            LOGGER.exception("Moving scheduled actions to automations failed")
            return
        if made:
            LOGGER.info("Moved %d scheduled action(s) to automations: %s", len(made), made)

    def moved(self, guild_id: int) -> str:
        where = site_link(self.bot, "Automations on the website", f"/app/{guild_id}/automations")
        return ("Scheduled actions are now automations. Start one with the **When the schedule fires** event: every few minutes, daily, weekly, "
                "monthly or once, at a time in your time zone, and it can do anything an automation can.\n"
                + (f"Build one in {where}, or with `/automation`." if where else "Build one with `/automation`.")
                + "\nAnything that was scheduled here was moved there for you.")

    async def _tell(self, interaction: discord.Interaction) -> None:
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed("Moved to Automations", self.moved(interaction.guild.id)), ephemeral=True)

    @schedule.command(name="add", description="Scheduled actions are now automations with the \"When the schedule fires\" event.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def add(self, interaction: discord.Interaction) -> None:
        await self._tell(interaction)

    @schedule.command(name="list", description="Scheduled actions are now automations with the \"When the schedule fires\" event.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def list_schedules(self, interaction: discord.Interaction) -> None:
        await self._tell(interaction)

    @schedule.command(name="remove", description="Scheduled actions are now automations with the \"When the schedule fires\" event.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def remove(self, interaction: discord.Interaction) -> None:
        await self._tell(interaction)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Schedules(bot))
