"""Housekeeping that runs on its own: forgetting servers the bot was removed
from, daily snapshots of settings.db and scam.db, and command log rotation."""

from __future__ import annotations

import asyncio
import logging

import discord
from discord.ext import commands, tasks

from utils import bans
from utils import departures
from utils import health, health_checks
from utils.settings import get_guild_settings, get_mod_log_channel_id
from utils.website import site_url
from utils.command_log import rotate_command_logs
from utils.db import BACKED_UP, DEFAULT_BACKUPS_KEPT, backup_database, newest_snapshot_age

LOGGER = logging.getLogger(__name__)

SNAPSHOT_EVERY = 24 * 3600
SNAPSHOT_SLACK = 15 * 60  # the hourly check may come a little early


class Upkeep(commands.Cog):
    """Background housekeeping. No commands."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self._departed.start()
        self._snapshots.start()
        self._rotate_logs.start()
        self._health.start()

    async def cog_unload(self) -> None:
        self._departed.cancel()
        self._snapshots.cancel()
        self._rotate_logs.cancel()
        self._health.cancel()

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        if bans.server_ban(self.bot.storage_path, guild.id, getattr(guild, "owner_id", None)):
            # left because of a ban: its data is kept, so lifting the ban gives it back (owner decision 2026-12-03);
            # the 30 days start when the ban is lifted (departures.ban_lifted)
            departures.left_for_a_ban(self.bot.storage_path, guild.id, getattr(guild, "owner_id", None))
            return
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

    async def take_due_snapshots(self) -> list[str]:
        """A snapshot of each database whose newest one is a day old (or missing).
        Checked hourly rather than run every 24 hours, so restarts do not keep
        putting it off. storage/backups keeps the newest 14 of each."""
        taken = []
        for name, filename in BACKED_UP.items():
            if not (self.bot.storage_path / filename).is_file():
                continue
            age = newest_snapshot_age(self.bot.storage_path, name)
            if age is None or age >= SNAPSHOT_EVERY - SNAPSHOT_SLACK:
                path = await asyncio.to_thread(backup_database, self.bot.storage_path, keep=DEFAULT_BACKUPS_KEPT, name=name)
                taken.append(path.name)
        return taken

    @tasks.loop(hours=1)
    async def _snapshots(self) -> None:
        try:
            taken = await self.take_due_snapshots()
            if taken:
                LOGGER.info("Daily snapshot taken: %s", ", ".join(taken))
        except Exception:  # noqa: BLE001 - try again next hour
            LOGGER.exception("Taking the daily database snapshots failed")

    @_snapshots.before_loop
    async def _before_snapshots(self) -> None:
        await self.bot.wait_until_ready()


    @tasks.loop(hours=24)
    async def _rotate_logs(self) -> None:
        """Command and events logs older than 30 days go, while the bot stays up
        (startup does it too, in utils/storage.py)."""
        try:
            removed = await asyncio.to_thread(rotate_command_logs, self.bot.storage_path)
            if removed:
                LOGGER.info("Removed %s old command log file(s)", removed)
        except Exception:  # noqa: BLE001 - try again tomorrow
            LOGGER.exception("Rotating the command logs failed")

    @_rotate_logs.before_loop
    async def _before_rotate_logs(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(hours=24)
    async def _health(self) -> None:
        """Server health, once a day: check every server, forget old problems,
        and send the alerts servers asked for (new Broken problems only)."""
        storage = self.bot.storage_path
        try:
            pruned = await asyncio.to_thread(health.prune, storage)
            if pruned:
                LOGGER.info("Forgot %s old server health problem(s)", pruned)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Pruning server health problems failed")
        for guild in list(self.bot.guilds):
            try:
                findings, covered = health_checks.scan(guild, storage)
                health.replace_scan(storage, guild.id, findings, modules=covered)
            except Exception:  # noqa: BLE001 - one server must not stop the rest
                LOGGER.exception("Daily health scan failed in guild %s", guild.id)
            await asyncio.sleep(0)
        for guild_id in health.guilds_with_new_broken(storage):
            guild = self.bot.get_guild(guild_id)
            if guild is not None:
                await self.send_health_alert(guild)

    @_health.before_loop
    async def _before_health(self) -> None:
        await self.bot.wait_until_ready()
        await asyncio.sleep(10 * 60)  # let the caches fill and startup settle first

    async def send_health_alert(self, guild: discord.Guild) -> bool:
        """One message about new Broken problems, to the owner or the mod log, if the server asked for it."""
        storage = self.bot.storage_path
        where = get_guild_settings(storage, guild.id).get("health_alerts", "off")
        if where not in ("dm", "modlog"):
            return False
        problems = health.new_broken_since_alert(storage, guild.id)
        if not problems:
            return False
        lines = [f"- **{p['title']}**" for p in problems[:8]]
        if len(problems) > 8:
            lines.append(f"- and {len(problems) - 8} more")
        url = site_url(self.bot, f"/app/{guild.id}/health")
        embed = self.bot.embeds.create(
            title=f"Server health: {len(problems)} new problem{'s' if len(problems) != 1 else ''} in {guild.name}"[:256],
            description="\n".join(lines) + (f"\n\n[Open Server health]({url}) to see why and how to fix each one." if url else "\n\nUse `/debug` to see why and how to fix each one."),
            color=self.bot.embeds.error_color,
        )
        embed.set_footer(text="Turn these off on the dashboard's Server health page.")
        try:
            if where == "dm":
                owner = guild.owner or await self.bot.fetch_user(guild.owner_id)
                await owner.send(embed=embed)
            else:
                channel = guild.get_channel(get_mod_log_channel_id(storage, guild.id) or 0)
                if channel is None:
                    return False
                await channel.send(embed=embed)
        except discord.HTTPException as exc:
            LOGGER.info("Health alert for guild %s not sent: %s", guild.id, exc)
            return False
        health.mark_alerted(storage, guild.id, problems)
        return True


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Upkeep(bot))
