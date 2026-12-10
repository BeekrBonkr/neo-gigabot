from __future__ import annotations

import asyncio
import io
import json
import logging
import platform
import time
from datetime import timedelta

import discord
import psutil
from discord import app_commands
from discord.ext import commands

from utils import bans as bot_bans
from utils import content_filter
from utils.command_log import log_path_for_date, parse_day, parse_entry, summarize_log
from utils import scamflags
from utils import scamlinks
from utils import scamposts
from utils.db import backup_database, list_snapshots, restore_database
from utils.migration import default_legacy_path, migrate_all
from utils.settings import get_guild_settings, guild_settings_exists
from utils import loglevel
from utils import restart as restarting
from utils.storage import clear_caches

LOGGER = logging.getLogger(__name__)

LOG_LEVEL_CHOICES = [
    app_commands.Choice(name=name, value=name)
    for name in ("DEBUG", "INFO", "WARNING", "ERROR")
]
MAX_ERROR_LINES_SHOWN = 15

ACTIVITY_TYPE_CHOICES = [
    app_commands.Choice(name="Playing", value="playing"),
    app_commands.Choice(name="Watching", value="watching"),
    app_commands.Choice(name="Listening", value="listening"),
    app_commands.Choice(name="Competing", value="competing"),
]
ACTIVITY_TYPE_MAP = {
    "playing": discord.ActivityType.playing,
    "watching": discord.ActivityType.watching,
    "listening": discord.ActivityType.listening,
    "competing": discord.ActivityType.competing,
}

_PROCESS = psutil.Process()


def _format_duration(delta: timedelta) -> str:
    total_seconds = max(0, int(delta.total_seconds()))
    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if not parts or seconds:
        parts.append(f"{seconds}s")
    return " ".join(parts)


@app_commands.allowed_contexts(guilds=False, dms=True, private_channels=False)
class Owner(commands.GroupCog, group_name="owner", group_description="Owner-only maintenance commands"):
    """Owner-only diagnostics, maintenance, and multi-server management commands.

    Restricted to DMs (see the allowed_contexts decorator above) so /owner never
    shows up in any server's slash-command autocomplete - not just blocked from
    running there. The interaction_check below still gates *who* can run it: this
    only controls *where it's visible*, and someone who directly DMs the bot
    themselves would still see it listed (though still unable to run it).
    """

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        super().__init__()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.bot.config.owner_id:
            await self.bot.embeds.error_interaction(
                interaction,
                "Owner Only",
                "Only the configured owner can use this command.",
                ephemeral=True,
            )
            return False
        return True

    @app_commands.command(name="reload", description="Reload a cog extension.")
    @app_commands.describe(extension="Dotted extension path, e.g. cogs.music.")
    async def reload_extension(self, interaction: discord.Interaction, extension: str) -> None:
        try:
            await self.bot.reload_extension(extension)
        except commands.ExtensionError as exc:
            await self.bot.embeds.error_interaction(interaction, "Reload Failed", f"```{exc}```", ephemeral=True)
            return

        await self.bot.embeds.success_interaction(
            interaction,
            "Reloaded Extension",
            f"Reloaded `{extension}` successfully.",
            ephemeral=True,
        )

    @app_commands.command(name="system", description="Show host system and process resource usage.")
    async def system(self, interaction: discord.Interaction) -> None:
        cpu_percent = psutil.cpu_percent(interval=0.2)
        virtual_memory = psutil.virtual_memory()
        disk_usage = psutil.disk_usage("/")
        process_memory = _PROCESS.memory_info().rss / (1024 * 1024)
        process_uptime = _format_duration(timedelta(seconds=time.time() - _PROCESS.create_time()))

        embed = self.bot.embeds.create(
            title="🖥️ System Status",
            color=discord.Color.dark_teal(),
            fields=[
                self.bot.embeds.field("CPU Usage", f"{cpu_percent:.1f}%", True),
                self.bot.embeds.field("RAM Usage", f"{virtual_memory.percent:.1f}%", True),
                self.bot.embeds.field("Disk Usage", f"{disk_usage.percent:.1f}%", True),
                self.bot.embeds.field("Process Memory", f"{process_memory:.1f} MB", True),
                self.bot.embeds.field("Process Uptime", process_uptime, True),
                self.bot.embeds.field("Gateway Latency", f"{self.bot.latency * 1000:.0f} ms", True),
                self.bot.embeds.field("Python", platform.python_version(), True),
                self.bot.embeds.field("discord.py", discord.__version__, True),
                self.bot.embeds.field("Platform", platform.system(), True),
            ],
        )
        await self.bot.embeds.respond(interaction, embed=embed, ephemeral=True)

    @app_commands.command(name="avatar", description="Change the bot's global avatar.")
    @app_commands.describe(attachment="New avatar image.", image_url="Or a direct URL to an image.")
    async def avatar(
        self,
        interaction: discord.Interaction,
        attachment: discord.Attachment | None = None,
        image_url: str | None = None,
    ) -> None:
        if attachment is None and not image_url:
            await self.bot.embeds.error_interaction(
                interaction, "Missing Image", "Provide an attachment or an image URL.", ephemeral=True
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)

        try:
            if attachment is not None:
                image_bytes = await attachment.read()
            else:
                import aiohttp

                timeout = aiohttp.ClientTimeout(total=15)
                async with self.bot.http_session.get(image_url, timeout=timeout) as response:
                    if response.status != 200:
                        raise RuntimeError(f"Could not download that image (HTTP {response.status}).")
                    image_bytes = await response.read()

            await self.bot.user.edit(avatar=image_bytes)
        except discord.HTTPException as exc:
            await interaction.followup.send(
                embed=self.bot.embeds.error_embed(
                    "Avatar Update Failed",
                    f"Discord rejected that image (must be a valid PNG/JPG/GIF, 128x128 to 4096x4096, under 10MB): {exc}",
                )
            )
            return
        except Exception as exc:  # noqa: BLE001
            await interaction.followup.send(embed=self.bot.embeds.error_embed("Avatar Update Failed", str(exc)))
            return

        await interaction.followup.send(embed=self.bot.embeds.success_embed("Avatar Updated", "The bot's avatar has been changed."))

    @app_commands.command(name="status", description="Change the bot's status/activity text.")
    @app_commands.describe(text="Status text to show.", activity_type="What the bot is shown doing.")
    @app_commands.choices(activity_type=ACTIVITY_TYPE_CHOICES)
    async def status(
        self,
        interaction: discord.Interaction,
        text: app_commands.Range[str, 1, 128],
        activity_type: app_commands.Choice[str] | None = None,
    ) -> None:
        chosen_type = ACTIVITY_TYPE_MAP[activity_type.value] if activity_type else discord.ActivityType.watching
        await self.bot.change_presence(activity=discord.Activity(type=chosen_type, name=text))
        await self.bot.embeds.success_interaction(
            interaction, "Status Updated", f"Now showing: {chosen_type.name} {text}", ephemeral=True
        )

    @app_commands.command(name="migrate", description="Import legacy gigabot data (settings + playlists) into this bot's storage.")
    @app_commands.describe(
        source_path="Root of the old gigabot install (defaults to a sibling 'gigabot' directory).",
        dry_run="Preview what would be migrated without writing anything (default: true).",
    )
    async def migrate(
        self,
        interaction: discord.Interaction,
        source_path: str | None = None,
        dry_run: bool = True,
    ) -> None:
        from pathlib import Path

        legacy_configured = getattr(self.bot.config, "legacy_data_path", "") or ""
        source = Path(source_path) if source_path else (Path(legacy_configured) if legacy_configured else default_legacy_path(self.bot.project_root))

        if not source.is_dir():
            await self.bot.embeds.error_interaction(
                interaction, "Source Not Found", f"`{source}` does not exist or is not a directory.", ephemeral=True
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)
        summary = migrate_all(source, self.bot.storage_path, dry_run=dry_run)

        lines = [
            f"**Source:** `{source}`",
            f"**Mode:** {'Dry run (nothing written)' if dry_run else 'Applied'}",
            "",
            f"**Guild settings:** {summary.settings.migrated} migrated",
        ]
        if summary.settings.skipped_files:
            lines.append(f"Skipped (not a guild file): {', '.join(summary.settings.skipped_files)}")
        if summary.settings.failed:
            lines.append(f"⚠️ {len(summary.settings.failed)} failed - see logs.")
            for name, error in summary.settings.failed[:5]:
                self.bot.logger.warning("Settings migration failed for %s: %s", name, error)

        lines.append("")
        lines.append(f"**Playlists:** {summary.playlists.playlists_migrated} migrated, {summary.playlists.songs_migrated} songs")
        if summary.playlists.failed:
            lines.append(f"⚠️ {len(summary.playlists.failed)} failed - see logs.")
            for name, error in summary.playlists.failed[:5]:
                self.bot.logger.warning("Playlist migration failed for %s: %s", name, error)

        lines.append("")
        lines.append(f"**Reaction roles:** {summary.reaction_roles.mappings_migrated} mappings migrated")
        if summary.reaction_roles.empty_messages_skipped:
            lines.append(f"Skipped {summary.reaction_roles.empty_messages_skipped} message(s) with no mappings left.")
        if summary.reaction_roles.failed:
            lines.append(f"⚠️ {len(summary.reaction_roles.failed)} failed - see logs.")
            for name, error in summary.reaction_roles.failed[:5]:
                self.bot.logger.warning("Reaction role migration failed for %s: %s", name, error)

        if dry_run:
            lines.append("")
            lines.append("Re-run with `dry_run: False` to apply.")

        embed = self.bot.embeds.create(
            title="📦 Legacy Data Migration",
            description="\n".join(lines),
            color=discord.Color.green() if summary.ok else discord.Color.orange(),
        )
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="commandlog", description="Download the command-usage log for a specific day.")
    @app_commands.describe(day="A date like 2026-07-05, or 'today' / 'yesterday'.")
    async def commandlog(self, interaction: discord.Interaction, day: str = "today") -> None:
        parsed = parse_day(day)
        if parsed is None:
            await self.bot.embeds.error_interaction(
                interaction,
                "Invalid Date",
                "Use `YYYY-MM-DD`, `today`, or `yesterday`.",
                ephemeral=True,
            )
            return

        path = log_path_for_date(self.bot.storage_path, parsed)
        if not path.is_file() or path.stat().st_size == 0:
            await self.bot.embeds.info_interaction(
                interaction,
                "Nothing Logged",
                f"No commands were logged on `{parsed.isoformat()}`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            await interaction.followup.send(
                content=f"Command log for `{parsed.isoformat()}`:",
                file=discord.File(path, filename=path.name),
            )
        except discord.HTTPException as exc:
            await interaction.followup.send(
                embed=self.bot.embeds.error_embed("Upload Failed", f"Could not upload that day's log: {exc}")
            )

    @app_commands.command(name="commandstats", description="Summarize command usage for a specific day.")
    @app_commands.describe(day="A date like 2026-07-05, or 'today' / 'yesterday'.")
    async def commandstats(self, interaction: discord.Interaction, day: str = "today") -> None:
        parsed = parse_day(day)
        if parsed is None:
            await self.bot.embeds.error_interaction(
                interaction,
                "Invalid Date",
                "Use `YYYY-MM-DD`, `today`, or `yesterday`.",
                ephemeral=True,
            )
            return

        path = log_path_for_date(self.bot.storage_path, parsed)
        if not path.is_file() or path.stat().st_size == 0:
            await self.bot.embeds.info_interaction(
                interaction,
                "Nothing Logged",
                f"No commands were logged on `{parsed.isoformat()}`.",
                ephemeral=True,
            )
            return

        stats = summarize_log(path)

        def top_lines(counter, limit: int) -> str:
            lines = [f"`{name}` × {count}" for name, count in counter.most_common(limit)]
            if len(counter) > limit:
                lines.append(f"... and {len(counter) - limit} more")
            return "\n".join(lines)[:1024] or "None"

        statuses = ", ".join(f"{status}: {count}" for status, count in stats.by_status.most_common())
        description = f"**{stats.total}** command(s) across **{len(stats.by_user)}** user(s) in **{len(stats.by_guild)}** server(s)/DMs."
        if stats.unparsed:
            description += f"\n({stats.unparsed} unparsable line(s) skipped.)"

        embed = self.bot.embeds.create(
            title=f"📊 Command Usage - {parsed.isoformat()}",
            description=description,
            color=discord.Color.blurple(),
            fields=[
                self.bot.embeds.field("Statuses", statuses[:1024] or "None", False),
                self.bot.embeds.field("Top Commands", top_lines(stats.by_command, 10), False),
                self.bot.embeds.field("Top Users", top_lines(stats.by_user, 5), True),
                self.bot.embeds.field("Top Servers", top_lines(stats.by_guild, 5), True),
            ],
        )
        await self.bot.embeds.respond(interaction, embed=embed, ephemeral=True)

    @app_commands.command(name="errors", description="Show the failed commands from a specific day's log.")
    @app_commands.describe(day="A date like 2026-07-05, or 'today' / 'yesterday'.")
    async def errors(self, interaction: discord.Interaction, day: str = "today") -> None:
        parsed = parse_day(day)
        if parsed is None:
            await self.bot.embeds.error_interaction(
                interaction, "Invalid Date", "Use `YYYY-MM-DD`, `today`, or `yesterday`.", ephemeral=True
            )
            return

        path = log_path_for_date(self.bot.storage_path, parsed)
        if not path.is_file() or path.stat().st_size == 0:
            await self.bot.embeds.info_interaction(
                interaction, "Nothing Logged", f"No commands were logged on `{parsed.isoformat()}`.", ephemeral=True
            )
            return

        failures = []
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                entry = parse_entry(line)
                if entry is not None and entry.get("status") == "ERROR":
                    failures.append(entry)

        if not failures:
            await self.bot.embeds.success_interaction(
                interaction, "No Errors", f"No command errors on `{parsed.isoformat()}`. 🎉", ephemeral=True
            )
            return

        lines = []
        for entry in failures[-MAX_ERROR_LINES_SHOWN:]:
            clock = entry["timestamp"][11:16]  # "YYYY-MM-DD HH:MM:SS UTC" -> HH:MM
            where = entry.get("guild", "?")
            lines.append(
                f"`{clock}` `{entry['command']}` - **{entry.get('error', 'unknown')}** ({entry.get('user', '?')} in {where})"
            )
        shown = len(failures[-MAX_ERROR_LINES_SHOWN:])
        header = f"**{len(failures)}** error(s) on `{parsed.isoformat()}`"
        if len(failures) > shown:
            header += f" (last {shown} shown - `/owner commandlog` for the full file)"

        embed = self.bot.embeds.error_embed("Command Errors", header + "\n\n" + "\n".join(lines))
        await self.bot.embeds.respond(interaction, embed=embed, ephemeral=True)

    @app_commands.command(name="backup", description="Snapshot the settings database and send it here.")
    async def backup(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            snapshot = await asyncio.to_thread(backup_database, self.bot.storage_path)
        except Exception as exc:  # noqa: BLE001
            await interaction.followup.send(embed=self.bot.embeds.error_embed("Backup Failed", str(exc)))
            return

        size_kb = snapshot.stat().st_size / 1024
        try:
            await interaction.followup.send(
                content=f"Snapshot `{snapshot.name}` ({size_kb:.0f} KB). Rotated copies live in `storage/backups/`.",
                file=discord.File(snapshot, filename=snapshot.name),
            )
        except discord.HTTPException as exc:
            await interaction.followup.send(
                embed=self.bot.embeds.warning_embed(
                    "Backup Saved, Upload Failed",
                    f"Snapshot written to `{snapshot}` but it couldn't be uploaded: {exc}",
                )
            )

    @app_commands.command(name="restore", description="Put a snapshot from storage/backups back in place of its database.")
    @app_commands.describe(snapshot="The snapshot to restore (settings-... or scam-...).")
    async def restore(self, interaction: discord.Interaction, snapshot: str) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            safety = await asyncio.to_thread(restore_database, self.bot.storage_path, snapshot)
        except (ValueError, OSError) as exc:
            await interaction.followup.send(embed=self.bot.embeds.error_embed("Restore Failed", str(exc)))
            return
        clear_caches()  # or the next save in each server writes the old cached values back
        LOGGER.warning("Owner restored %s (the database before it is saved as %s)", snapshot, safety.name)
        await interaction.followup.send(
            embed=self.bot.embeds.success_embed(
                "Snapshot Restored",
                f"`{snapshot}` is back in place and the bot now uses it. The database as it was a moment ago "
                f"is saved as `{safety.name}`, so you can restore that to undo this.",
            )
        )

    @restore.autocomplete("snapshot")
    async def restore_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        names = [path.name for path in list_snapshots(self.bot.storage_path)]
        return [app_commands.Choice(name=name, value=name) for name in names if current.lower() in name.lower()][:25]

    @app_commands.command(name="settings", description="Dump a server's stored settings as JSON.")
    @app_commands.describe(server_id="The server's ID.")
    async def settings_dump(self, interaction: discord.Interaction, server_id: str) -> None:
        try:
            guild_id = int(server_id)
        except ValueError:
            await self.bot.embeds.error_interaction(interaction, "Invalid ID", "Server IDs are numbers.", ephemeral=True)
            return

        if not guild_settings_exists(self.bot.storage_path, guild_id):
            await self.bot.embeds.error_interaction(
                interaction, "Not Found", "No settings stored for that server ID.", ephemeral=True
            )
            return

        guild = self.bot.get_guild(guild_id)
        label = f"{guild.name} (`{guild_id}`)" if guild else f"`{guild_id}` (bot not in this server)"
        dumped = json.dumps(get_guild_settings(self.bot.storage_path, guild_id), indent=2, sort_keys=True)

        if len(dumped) <= 3900:
            embed = self.bot.embeds.info_embed(f"Settings for {label}", f"```json\n{dumped}\n```")
            await self.bot.embeds.respond(interaction, embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(
                content=f"Settings for {label}:",
                file=discord.File(io.BytesIO(dumped.encode("utf-8")), filename=f"settings-{guild_id}.json"),
                ephemeral=True,
            )

    @app_commands.command(name="sync", description="Force-sync the slash-command tree with Discord.")
    async def sync(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            count = await self.bot.sync_commands_if_changed(force=True)
        except discord.HTTPException as exc:
            await interaction.followup.send(
                embed=self.bot.embeds.error_embed("Sync Failed", f"Discord rejected the sync: {exc}")
            )
            return
        await interaction.followup.send(
            embed=self.bot.embeds.success_embed("Commands Synced", f"Registered {count} application command(s).")
        )

    @app_commands.command(name="loglevel", description="Change the log level at runtime (resets to .env level on restart).")
    @app_commands.describe(level="New level for the root logger.")
    @app_commands.choices(level=LOG_LEVEL_CHOICES)
    async def loglevel(self, interaction: discord.Interaction, level: app_commands.Choice[str]) -> None:
        previous = loglevel.set_level(level.value)
        debug = (
            f" DEBUG turns back to INFO after {loglevel.DEBUG_MINUTES} minutes, and Discord's gateway and HTTP logs stay at INFO."
            if level.value == "DEBUG" else ""
        )
        await self.bot.embeds.success_interaction(
            interaction,
            "Log Level Changed",
            f"`{previous}` → `{level.value}`. This resets to the `.env` LOG_LEVEL on restart.{debug}",
            ephemeral=True,
        )

    @app_commands.command(name="restart", description="Cleanly shut down so systemd restarts the bot.")
    async def restart(self, interaction: discord.Interaction) -> None:
        await self.bot.embeds.success_interaction(
            interaction, "Restarting", "Shutting down now - back in a few seconds.", ephemeral=True
        )
        self.bot.logger.info("Restart requested by owner via /owner restart")
        restarting.restart(self.bot)

    servers = app_commands.Group(name="servers", description="Inspect or leave servers this bot is in.")

    @servers.command(name="list", description="List every server this bot is in.")
    async def servers_list(self, interaction: discord.Interaction) -> None:
        guilds = sorted(self.bot.guilds, key=lambda g: (g.member_count or 0), reverse=True)
        lines = [f"`{guild.id}` - **{guild.name}** ({guild.member_count or '?'} members)" for guild in guilds[:40]]
        description = "\n".join(lines) if lines else "Not in any servers."
        if len(guilds) > 40:
            description += f"\n... and {len(guilds) - 40} more."

        embed = self.bot.embeds.info_embed(f"Servers ({len(guilds)})", description)
        await self.bot.embeds.respond(interaction, embed=embed, ephemeral=True)

    @servers.command(name="info", description="Show details about a specific server by ID.")
    @app_commands.describe(server_id="The server's ID.")
    async def servers_info(self, interaction: discord.Interaction, server_id: str) -> None:
        guild = self._resolve_guild(server_id)
        if guild is None:
            await self.bot.embeds.error_interaction(interaction, "Not Found", "I'm not in a server with that ID.", ephemeral=True)
            return

        embed = self.bot.embeds.create(
            title=guild.name,
            color=discord.Color.blurple(),
            thumbnail_url=guild.icon.url if guild.icon else None,
            fields=[
                self.bot.embeds.field("ID", str(guild.id), True),
                self.bot.embeds.field("Owner", str(guild.owner) if guild.owner else str(guild.owner_id), True),
                self.bot.embeds.field("Members", str(guild.member_count), True),
                self.bot.embeds.field("Channels", str(len(guild.channels)), True),
                self.bot.embeds.field("Roles", str(len(guild.roles)), True),
                self.bot.embeds.field("Created", discord.utils.format_dt(guild.created_at, style="R"), True),
            ],
        )
        await self.bot.embeds.respond(interaction, embed=embed, ephemeral=True)

    @servers.command(name="channels", description="List the text channels in a specific server by ID.")
    @app_commands.describe(server_id="The server's ID.")
    async def servers_channels(self, interaction: discord.Interaction, server_id: str) -> None:
        guild = self._resolve_guild(server_id)
        if guild is None:
            await self.bot.embeds.error_interaction(interaction, "Not Found", "I'm not in a server with that ID.", ephemeral=True)
            return

        text_channels = [c for c in guild.channels if isinstance(c, discord.TextChannel)]
        lines = [f"`{c.id}` - #{c.name}" for c in text_channels[:40]]
        description = "\n".join(lines) if lines else "No text channels."
        if len(text_channels) > 40:
            description += f"\n... and {len(text_channels) - 40} more."

        embed = self.bot.embeds.info_embed(f"Text Channels in {guild.name}", description)
        await self.bot.embeds.respond(interaction, embed=embed, ephemeral=True)

    @servers.command(name="invite", description="Generate an invite link for a specific server by ID, if possible.")
    @app_commands.describe(server_id="The server's ID.")
    async def servers_invite(self, interaction: discord.Interaction, server_id: str) -> None:
        guild = self._resolve_guild(server_id)
        if guild is None:
            await self.bot.embeds.error_interaction(interaction, "Not Found", "I'm not in a server with that ID.", ephemeral=True)
            return

        target_channel = next(
            (c for c in guild.text_channels if c.permissions_for(guild.me).create_instant_invite),
            None,
        )
        if target_channel is None:
            await self.bot.embeds.error_interaction(
                interaction, "Cannot Create Invite", "I don't have permission to create an invite in any channel there.", ephemeral=True
            )
            return

        try:
            invite = await target_channel.create_invite(max_age=3600, max_uses=1, reason="Owner requested via /owner servers invite")
        except discord.Forbidden:
            await self.bot.embeds.error_interaction(interaction, "Cannot Create Invite", "Missing permission to create an invite.", ephemeral=True)
            return

        await self.bot.embeds.success_interaction(
            interaction, "Invite Created", f"{invite.url} (expires in 1 hour, single use)", ephemeral=True
        )

    @servers.command(name="leave", description="Leave a specific server by ID.")
    @app_commands.describe(server_id="The server's ID.")
    async def servers_leave(self, interaction: discord.Interaction, server_id: str) -> None:
        guild = self._resolve_guild(server_id)
        if guild is None:
            await self.bot.embeds.error_interaction(interaction, "Not Found", "I'm not in a server with that ID.", ephemeral=True)
            return

        name = guild.name
        await guild.leave()
        await self.bot.embeds.success_interaction(interaction, "Left Server", f"Left **{name}** (`{guild.id}`).", ephemeral=True)

    # ---------- bans (utils/bans.py, cogs/bans.py) ----------

    bans_group = app_commands.Group(name="bans", description="Ban servers or people from using the bot.")

    def _bans_cog(self):
        return self.bot.get_cog("Bans")

    async def _ban(self, interaction: discord.Interaction, kind: str, target: str, reason: str) -> dict | None:
        cog = self._bans_cog()
        if cog is None:
            await self.bot.embeds.error_interaction(interaction, "Not Loaded", "The bans part of the bot isn't running.", ephemeral=True)
            return None
        try:
            return cog.ban_and_enforce(kind, target, reason=reason, created_by=interaction.user.id)
        except bot_bans.BanError as exc:
            await self.bot.embeds.error_interaction(interaction, "Not Banned", str(exc), ephemeral=True)
            return None

    @bans_group.command(name="server", description="Ban a server: the bot leaves it now and every time it is added back.")
    @app_commands.describe(server_id="The server's ID.", reason="Sent to the server owner.", also_owner="Ban its owner too, from every server and from using the bot at all.")
    async def bans_server(self, interaction: discord.Interaction, server_id: str, reason: app_commands.Range[str, 1, 500],
                          also_owner: bool = False) -> None:
        guild = self._resolve_guild(server_id)
        if also_owner and guild is None:
            await self.bot.embeds.error_interaction(interaction, "Owner Unknown", "I'm not in that server, so I can't tell who owns it. Ban the owner by their user ID with `/owner bans user`.", ephemeral=True)
            return
        found = await self._ban(interaction, "server", server_id, reason)
        if found is None:
            return
        lines = [f"Banned server `{found['target_id']}`{f' ({guild.name})' if guild else ''}." + (" Leaving it now." if guild else "")]
        if also_owner and guild is not None:
            owner_ban = await self._ban(interaction, "user", str(guild.owner_id), reason)
            if owner_ban is None:
                return
            lines.append(f"Banned its owner `{guild.owner_id}` too.")
        await self.bot.embeds.success_interaction(interaction, "Banned", "\n".join(lines), ephemeral=True)

    @bans_group.command(name="user", description="Ban a person: every server they own is left and the bot ignores them everywhere.")
    @app_commands.describe(user_id="The person's user ID.", reason="Sent to them when a server of theirs is left.")
    async def bans_user(self, interaction: discord.Interaction, user_id: str, reason: app_commands.Range[str, 1, 500]) -> None:
        found = await self._ban(interaction, "user", user_id, reason)
        if found is None:
            return
        owned = [g for g in self.bot.guilds if g.owner_id == found["target_id"]]
        named = f" ({found['name']})" if found["name"] else ""
        text = f"Banned user `{found['target_id']}`{named}."
        if owned:
            text += f" Leaving the {len(owned)} server{'s' if len(owned) != 1 else ''} they own."
        await self.bot.embeds.success_interaction(interaction, "Banned", text, ephemeral=True)

    @bans_group.command(name="lift", description="Lift a ban on a server or a person.")
    @app_commands.describe(kind="A server or a user.", target_id="The server's or the person's ID.")
    @app_commands.choices(kind=[app_commands.Choice(name="Server", value="server"), app_commands.Choice(name="User", value="user")])
    async def bans_lift(self, interaction: discord.Interaction, kind: app_commands.Choice[str], target_id: str) -> None:
        try:
            found = bot_bans.lift(self.bot.storage_path, kind.value, target_id)
        except bot_bans.BanError as exc:
            await self.bot.embeds.error_interaction(interaction, "Not Lifted", str(exc), ephemeral=True)
            return
        if found is None:
            await self.bot.embeds.error_interaction(interaction, "Not Banned", f"That {kind.value} isn't banned.", ephemeral=True)
            return
        self.bot.logger.info("Owner lifted the %s ban on %s", kind.value, target_id)
        extra = " They can add the bot back, and its settings are still there." if kind.value == "server" else ""
        await self.bot.embeds.success_interaction(interaction, "Ban Lifted", f"Lifted the ban on {kind.value} `{found['target_id']}`.{extra}", ephemeral=True)

    @bans_group.command(name="list", description="Show every ban.")
    async def bans_list(self, interaction: discord.Interaction) -> None:
        rows = bot_bans.all_bans(self.bot.storage_path)
        lines = []
        for r in rows[:30]:
            icon = "🏠" if r["kind"] == "server" else "👤"
            named = f" **{discord.utils.escape_markdown(r['name'])}**" if r["name"] else ""
            source = " (content filter)" if r["source"] == "content_filter" else ""
            reason = discord.utils.escape_markdown(r["reason"] or "no reason")[:80]
            lines.append(f"{icon} `{r['target_id']}`{named}{source} · <t:{r['created_at']}:d> · {reason}")
        text = "\n".join(lines) or "Nobody is banned."
        if len(rows) > 30:
            text += f"\n... and {len(rows) - 30} more (the owner panel lists them all)."
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed(f"Bans ({len(rows)})", text[:4000]), ephemeral=True)

    # ---------- content filter ----------

    safety_group = app_commands.Group(name="safety", description="The content filter's models.")

    @staticmethod
    def _safety_report(found: dict) -> str:
        cf = content_filter
        width, height = found["size"]
        lines = [f"**Picture:** {width}×{height}, {found['total_frames']} frame{'s' if found['total_frames'] != 1 else ''}"
                 f" ({len(found['frames'])} checked) · {found['seconds']:.2f} s",
                 f"**Thresholds:** sexual ≥ {cf.NSFW_THRESHOLD:.0%} (very sure ≥ {cf.SURE_NSFW:.0%}) · minor under {cf.MINOR_AGE:g}"
                 f" (very sure under {cf.SURE_AGE:g}) · faces at ≥ {cf.FACE_CONFIDENCE:.0%} confidence", ""]
        for number, frame in enumerate(found["frames"], 1):
            mark = " ⚠️" if frame["nsfw"] >= cf.NSFW_THRESHOLD else ""
            faces = ", ".join(f"age {age:.1f} ({confidence:.0%})" for confidence, age in frame["faces"]) or "no faces"
            label = f"Frame {number}" if len(found["frames"]) > 1 else "Picture"
            lines.append(f"`{label}` sexual **{frame['nsfw']:.2%}**{mark} · {faces}")
        lines += ["", "-# Ages only count toward the decision in frames that read as sexual.", ""]
        names = {"normal": "Normal channel", "normal_classifier_off": "Normal channel, server turned the classifier off",
                 "nsfw": "Age-restricted channel, DM or user app"}
        for key, name in names.items():
            verdict = found["verdicts"][key]
            if not verdict.refused:
                outcome = "✅ allowed"
            elif verdict.check == "minor":
                outcome = "⛔ refused: minors-related, owner alerted" + (", **user auto-banned** (both very sure)" if verdict.sure else "")
            else:
                outcome = "⛔ refused: sexual"
            lines.append(f"**{name}:** {outcome}")
        return "\n".join(lines)

    @safety_group.command(name="debug", description="Run the content filter's models on a picture and show what they see. Nothing is logged.")
    @app_commands.describe(picture="A picture or GIF.")
    async def safety_debug(self, interaction: discord.Interaction, picture: discord.Attachment) -> None:
        if not content_filter.models_ready():
            await self.bot.embeds.error_interaction(interaction, "Models Missing", "The models aren't downloaded: run `scripts/fetch_safety_models.py` on the bot's machine.", ephemeral=True)
            return
        if picture.size > 25 * 1024 * 1024:
            await self.bot.embeds.error_interaction(interaction, "Too Big", "Send a picture under 25 MB.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        data = await picture.read()
        try:
            found = await asyncio.wait_for(asyncio.to_thread(content_filter.inspect_picture, data), timeout=120)
        except asyncio.TimeoutError:
            await self.bot.embeds.error_interaction(interaction, "Too Slow", "The models took over 2 minutes.", ephemeral=True)
            return
        except Exception as exc:  # noqa: BLE001 - not a picture Pillow can read
            await self.bot.embeds.error_interaction(interaction, "Not a Picture", f"I couldn't read that as a picture ({type(exc).__name__}). Videos aren't supported here.", ephemeral=True)
            return
        finally:
            del data  # the picture is never kept
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed("Content Filter Debug", self._safety_report(found)[:4000]), ephemeral=True)

    # ---------- scam links ----------

    scam_group = app_commands.Group(name="scamlinks", description="The shared list of scam domains automod checks links against.")

    async def _scam_domain(self, interaction: discord.Interaction, text: str) -> str | None:
        domain = scamlinks.normalize_domain(text)
        if domain is None:
            await self.bot.embeds.error_interaction(interaction, "Not a Domain", "Give a domain such as `example.com`, or a link.", ephemeral=True)
        return domain

    @scam_group.command(name="status", description="Show how many scam domains are listed and when the feed was last fetched.")
    async def scamlinks_status(self, interaction: discord.Interaction) -> None:
        status = scamlinks.status(self.bot.storage_path)
        feed_url = getattr(self.bot.config, "scam_feed_url", "")
        fetched = f"<t:{int(status['last_sync'])}:R>" if status["last_sync"] else "never"
        lines = [
            f"**From the feed:** {int(status['feed']):,}",
            f"**Added by you:** {int(status['owner']):,}",
            f"**Allowed by you:** {int(status['allowed']):,}",
            f"**Feed:** {feed_url or 'off'}",
            f"**Last fetched:** {fetched}",
        ]
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed("Scam Links", "\n".join(lines)), ephemeral=True)

    @scam_group.command(name="check", description="Check whether a link or message would be caught as a scam link.")
    @app_commands.describe(text="A link, a domain or a whole message.")
    async def scamlinks_check(self, interaction: discord.Interaction, text: str) -> None:
        scam_list = scamlinks.load(self.bot.storage_path)
        domains = scamlinks.domains_in(text)
        if not domains:
            await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed("Scam Links", "No domains found in that."), ephemeral=True)
            return
        lines = [f"`{domain}`: {'**listed as a scam**' if scam_list.is_scam(domain) else 'not listed'}" for domain in domains[:20]]
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed("Scam Links", "\n".join(lines)), ephemeral=True)

    @scam_group.command(name="block", description="Add a domain to the scam list for every server.")
    @app_commands.describe(domain="The domain, such as example.com (its subdomains are covered too).")
    async def scamlinks_block(self, interaction: discord.Interaction, domain: str) -> None:
        name = await self._scam_domain(interaction, domain)
        if name is None:
            return
        scamlinks.block(self.bot.storage_path, name)
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed("Scam Links", f"`{name}` is now listed as a scam domain."), ephemeral=True)

    @scam_group.command(name="allow", description="Mark a domain as safe, even if the feed lists it.")
    @app_commands.describe(domain="The domain, such as example.com (its subdomains are covered too).")
    async def scamlinks_allow(self, interaction: discord.Interaction, domain: str) -> None:
        name = await self._scam_domain(interaction, domain)
        if name is None:
            return
        scamlinks.allow(self.bot.storage_path, name)
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed("Scam Links", f"`{name}` will never be treated as a scam domain."), ephemeral=True)

    @scam_group.command(name="sync", description="Fetch the scam link feed now.")
    async def scamlinks_sync(self, interaction: discord.Interaction) -> None:
        automod = self.bot.get_cog("Automod")
        if automod is None or not getattr(self.bot.config, "scam_feed_url", ""):
            await self.bot.embeds.error_interaction(interaction, "No Feed", "The scam link feed is switched off (SCAM_FEED_URL).", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            added, removed = await automod.sync_scam_links()
        except Exception as error:  # noqa: BLE001 - whatever went wrong, the owner should see it
            LOGGER.exception("Manual scam link sync failed")
            await interaction.followup.send(embed=self.bot.embeds.error_embed("Sync Failed", f"The list is unchanged.\n`{error}`"), ephemeral=True)
            return
        await interaction.followup.send(embed=self.bot.embeds.info_embed("Scam Links", f"Feed fetched: {added:,} added, {removed:,} removed."), ephemeral=True)

    # ---------- scam messages ----------

    scampost_group = app_commands.Group(name="scamposts", description="The shared list of scam message fingerprints.")

    @scampost_group.command(name="list", description="Show scam message fingerprints: waiting for more servers, active, or rejected.")
    @app_commands.describe(status="Which ones to show (default: pending).")
    @app_commands.choices(status=[app_commands.Choice(name=name.capitalize(), value=name) for name in scamposts.STATUSES])
    async def scamposts_list(self, interaction: discord.Interaction, status: app_commands.Choice[str] | None = None) -> None:
        wanted = status.value if status is not None else "pending"
        counts = scamposts.counts(self.bot.storage_path)
        lines = [" · ".join(f"**{counts[name]:,}** {name}" for name in scamposts.STATUSES), ""]
        for post in scamposts.list_posts(self.bot.storage_path, wanted):
            waiting = scamposts.needs_owners(post) if post["status"] == "pending" else 0
            lines.append(f"`{post['id']}` {post['kind']} from {post['source']}, {post['hits']} hit{'' if post['hits'] == 1 else 's'} in "
                         f"{post['guilds']} server{'' if post['guilds'] == 1 else 's'} of {post['owners']} owner{'' if post['owners'] == 1 else 's'}, "
                         f"last <t:{int(post['last_seen'])}:R>"
                         + (f", needs {waiting} more owner{'' if waiting == 1 else 's'}" if waiting else ""))
            lines.append("> " + discord.utils.escape_markdown(post["sample"][:150]).replace("\n", " "))
        if len(lines) == 2:
            lines.append(f"Nothing is {wanted}.")
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed(f"Scam Messages ({wanted})", "\n".join(lines)[:4000]), ephemeral=True)

    async def _decide_scam_post(self, interaction: discord.Interaction, post_id: int, status: str, outcome: str) -> None:
        post = scamposts.set_status(self.bot.storage_path, post_id, status)
        if post is None:
            await self.bot.embeds.error_interaction(interaction, "Not Found", "There is no fingerprint with that number.", ephemeral=True)
            return
        sample = discord.utils.escape_markdown(post["sample"][:150])
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed("Scam Messages", f"`{post_id}` {outcome}\n> {sample}"), ephemeral=True)

    @scampost_group.command(name="approve", description="Make a fingerprint active now: matching messages are removed in every server using the rule.")
    @app_commands.describe(number="The number shown by /owner scamposts list.")
    async def scamposts_approve(self, interaction: discord.Interaction, number: int) -> None:
        await self._decide_scam_post(interaction, number, "active", "is active: matching messages are removed.")

    @scampost_group.command(name="reject", description="Mark a fingerprint as not a scam. It stops matching and is never learned again.")
    @app_commands.describe(number="The number shown by /owner scamposts list.")
    async def scamposts_reject(self, interaction: discord.Interaction, number: int) -> None:
        await self._decide_scam_post(interaction, number, "rejected", "is rejected and will not be learned again.")

    # ---------- scam account flags ----------

    scamflag_group = app_commands.Group(name="scamflags", description="Members that servers' scam rules caught, as shared for moderator alerts.")

    @scamflag_group.command(name="show", description="Show what is stored about a user: which servers' scam rules caught them, and when.")
    @app_commands.describe(user_id="The user's ID.")
    async def scamflags_show(self, interaction: discord.Interaction, user_id: str) -> None:
        if not user_id.isdigit():
            await self.bot.embeds.error_interaction(interaction, "Not an ID", "Give the user's numeric ID.", ephemeral=True)
            return
        lines = []
        for flag in scamflags.flags_of(self.bot.storage_path, int(user_id)):
            guild = self.bot.get_guild(flag["guild_id"])
            lines.append(f"<t:{int(flag['flagged_at'])}:R> in **{guild.name if guild else flag['guild_id']}**: {scamflags.SOURCE_LABELS.get(flag['source'], flag['source'])}")
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed(f"Scam Flags for {user_id}", "\n".join(lines) or "Nothing is stored about this user."), ephemeral=True)

    @scamflag_group.command(name="forget", description="Erase everything stored about a user's scam flags.")
    @app_commands.describe(user_id="The user's ID.")
    async def scamflags_forget(self, interaction: discord.Interaction, user_id: str) -> None:
        if not user_id.isdigit():
            await self.bot.embeds.error_interaction(interaction, "Not an ID", "Give the user's numeric ID.", ephemeral=True)
            return
        removed = scamflags.forget(self.bot.storage_path, int(user_id))
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed("Scam Flags", f"Erased {removed} flag{'' if removed == 1 else 's'} for `{user_id}`."), ephemeral=True)

    def _resolve_guild(self, server_id: str) -> discord.Guild | None:
        try:
            return self.bot.get_guild(int(server_id))
        except ValueError:
            return None


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Owner(bot))
