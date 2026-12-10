from __future__ import annotations

import asyncio
import signal
import hashlib
import json
import logging
import sys
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from utils import health
from utils import boot_commit, busy, discord_patches, error_alerts, tier_rules, tiers, usage_counts, user_app
from cogs.voting import uncredited_notice
from utils.automations import hooks as automation_hooks
from utils.command_log import record_command
from utils.config import load_config
from utils.embeds import EmbedManager
from utils.imaging import ImageToolkit
from utils.modules import disabled_module_for
from utils.samples import SampleStore
from utils.settings import blocking_entry, get_guild_settings, migrate_blocked_command_names
from utils.storage import ensure_storage_layout
from utils.website import site_link

COGS = [
    "cogs.bans",  # first: its check runs in front of every interaction
    "cogs.help",
    "cogs.info",
    "cogs.fun",
    "cogs.images",
    "cogs.image_filters",
    "cogs.image_animate",
    "cogs.image_memes",
    "cogs.image_edit",
    "cogs.audio",
    "cogs.image_menu",
    "cogs.logging",
    "cogs.moderation",
    "cogs.cases",
    "cogs.automod",
    "cogs.antiraid",
    "cogs.verification",
    "cogs.honeypot",
    "cogs.suggestions",
    "cogs.tags",
    "cogs.forms",
    "cogs.tempvoice",
    "cogs.schedules",
    "cogs.stickies",
    "cogs.music",
    "cogs.settings",
    "cogs.welcome",
    "cogs.reactionroles",
    "cogs.rolemenus",
    "cogs.starboard",
    "cogs.automations",
    "cogs.upkeep",
    "cogs.onboarding",
    "cogs.voting",
    "cogs.premium",
    "cogs.owner",
    "cogs.why",
    "cogs.typed_commands",
    "cogs.panel_bridge",
]


# Discord's own names for permissions, where they differ from the code name.
PERMISSION_NAMES = {
    "moderate_members": "Timeout Members", "manage_guild": "Manage Server", "manage_roles": "Manage Roles",
    "manage_channels": "Manage Channels", "manage_emojis_and_stickers": "Manage Expressions", "manage_expressions": "Manage Expressions",
    "view_audit_log": "View Audit Log", "read_message_history": "Read Message History", "external_emojis": "Use External Emojis",
    "use_external_emojis": "Use External Emojis", "manage_nicknames": "Manage Nicknames", "mention_everyone": "Mention @everyone",
}


def permission_names(names: list[str]) -> str:
    """Permissions as Discord's settings show them: "**Kick Members** and **Timeout Members**"."""
    shown = [f"**{PERMISSION_NAMES.get(name, name.replace('_', ' ').title())}**" for name in names]
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]


def error_kind(error: app_commands.AppCommandError) -> str:
    """What went wrong, as "A command was used" automations see it (utils/automations/commands.py ERRORS)."""
    for kind, kinds in (("cooldown", app_commands.CommandOnCooldown), ("bot_missing_permission", app_commands.BotMissingPermissions),
                        ("missing_permission", app_commands.MissingPermissions), ("server_only", app_commands.NoPrivateMessage),
                        ("invalid_value", app_commands.TransformerError), ("not_allowed", app_commands.CheckFailure)):
        if isinstance(error, kinds):
            return kind
    return "error"


def invalid_value_message(error: app_commands.TransformerError) -> str:
    """Which value was wrong, and what was expected there."""
    kind = getattr(getattr(error, "type", None), "name", "") or ""
    expected = {"user": "a member of this server", "channel": "a channel I can see", "role": "a role", "integer": "a whole number", "number": "a number"}.get(kind)
    value = str(getattr(error, "value", "") or "")[:80]
    if expected and kind == "user":
        return "That person is not in this server, and this command needs a member."
    if expected:
        return f"`{value}` is not {expected}." if value else f"One value should have been {expected}."
    return "One of the values you entered was invalid."


discord_patches.apply()  # see utils/discord_patches.py: long-window buckets refused requests that still had room


class GigaBot(commands.Bot):
    def __init__(self) -> None:
        self.config = load_config()

        intents = discord.Intents.default()
        intents.members = True
        intents.guilds = True
        intents.voice_states = True
        # Needed for /snipe (reads Message.content of deleted messages). This is a
        # privileged intent - it must also be enabled in the Discord Developer Portal
        # under Bot -> Privileged Gateway Intents -> Message Content Intent.
        intents.message_content = True

        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            # A message that does not say otherwise can ping the people it names and nobody else:
            # never @everyone, @here or a role. The few places meant to (scheduled messages) say so.
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True, replied_user=True),
            help_command=None,
            case_insensitive=True,
            # A rate limit longer than this raises instead of being slept out, so one
            # automation editing a channel too often fails its block instead of holding
            # up that server's automations for ten minutes (audit 3 F-115).
            max_ratelimit_timeout=30.0,
        )

        self.project_root = Path(__file__).resolve().parent
        self.storage_path = self.project_root / "storage"
        self.logger = logging.getLogger(__name__)
        self.embeds = EmbedManager(self)
        self.image_tools = ImageToolkit(self)
        self.samples = SampleStore(self)
        self.start_time = discord.utils.utcnow()
        self.boot_commit = boot_commit.read(self.project_root)  # the code that is running, for the owner panel
        self.tree.on_error = self.on_app_command_error
        self.tree.interaction_check = self.on_tree_interaction_check
        # One shared session for all outbound HTTP (Reddit JSON, weather, Giphy,
        # image downloads, ...) instead of a new session - and TCP/TLS handshake -
        # per request. Created in setup_hook (needs a running loop), closed in close().
        self.http_session: aiohttp.ClientSession | None = None

    async def setup_hook(self) -> None:
        self.http_session = aiohttp.ClientSession(headers={"User-Agent": "neo-gigabot/1.0"})
        ensure_storage_layout(self.storage_path)
        self._usage_flusher = asyncio.get_running_loop().create_task(self._flush_usage_counts())
        tiers.load(self.storage_path)  # owner boosts of per-server limits
        tier_rules.apply(self.storage_path)  # the owner's changes to tier rules, over the code's values
        # a member's playlists follow the best tier of the servers they share with the bot (owner, 2026-12-08)
        tiers.member_guilds = lambda user_id: [g.id for g in self.guilds if g.get_member(user_id) is not None]
        for extension in COGS:
            await self.load_extension(extension)
            self.logger.info("Loaded extension: %s", extension)

        # Blocked commands used to be stored by leaf name; upgrade any stored
        # lists to qualified names now that the full command tree is loaded.
        leaf_to_qualified: dict[str, list[str]] = {}
        for command in self.tree.walk_commands():
            if isinstance(command, app_commands.Command):
                leaf_to_qualified.setdefault(command.name.lower(), []).append(command.qualified_name.lower())
        migrated = migrate_blocked_command_names(self.storage_path, leaf_to_qualified)
        if migrated:
            self.logger.info("Migrated blocked-command lists to qualified names for %s guild(s)", migrated)
        # Saved automations that run or watch a command by its old name (logs what it changed).
        from utils.automations.migrate_renames import migrate as migrate_automation_command_names

        migrate_automation_command_names(self.storage_path)
        # Saved automations become node graphs (rule version 2); old rules are kept as backups.
        from utils.automations.migrate_v2 import migrate as migrate_automations_to_graphs

        migrate_automations_to_graphs(self.storage_path)
        # Module customizations of spots that were removed: deleted, with a copy kept.
        from utils.automations.migrate_orphans import sweep as sweep_removed_spots

        sweep_removed_spots(self.storage_path)
        # Tag option and variable names lose their hyphens, with every reference (audit 5, F-223).
        from utils.automations.migrate_hyphens import migrate as migrate_hyphenated_names

        migrate_hyphenated_names(self.storage_path)

        await self.sync_commands_if_changed()

    def tree_fingerprint(self) -> str:
        """Hash of the exact registration payload Discord would receive, so a
        boot only calls tree.sync() when a command actually changed. Discord
        rate-limits command registration aggressively (~200 creates/day) - an
        unconditional sync on every boot plus a systemd crash-loop could burn
        through that and get registration blocked for the day."""
        payload = [command.to_dict(self.tree) for command in self.tree.get_commands(type=None)]
        payload.sort(key=lambda c: (c.get("type", 1), c.get("name", "")))
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

    def _fingerprint_path(self) -> Path:
        return self.storage_path / "command_tree_fingerprint.txt"

    async def sync_commands_if_changed(self, *, force: bool = False) -> int | None:
        """Sync the command tree if its fingerprint differs from the last
        synced one (or always, with force=True). Returns the number of synced
        commands, or None when the sync was skipped."""
        user_app.mark_tree(self.tree)  # here, so commands from a reloaded cog are opened again too
        fingerprint = self.tree_fingerprint()
        path = self._fingerprint_path()
        stored = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
        if not force and fingerprint == stored:
            self.logger.info("Command tree unchanged; skipping sync (use /owner sync to force)")
            return None

        synced = await self.tree.sync()
        path.write_text(fingerprint + "\n", encoding="utf-8")
        self.logger.info("Synced %s application commands", len(synced))
        return len(synced)

    async def on_tree_interaction_check(self, interaction: discord.Interaction) -> bool:
        """Tree-wide gate so the blocked-command list applies to *every* command,
        not just the cogs that remember to call ensure_command_allowed. /settings
        is exempt so a server can never lock itself out of unblocking."""
        if interaction.type is not discord.InteractionType.application_command:
            return True

        command = interaction.command
        if command is None:
            return True
        if not await user_app.gate(self, interaction, command):
            return False
        if command.qualified_name == "settings":
            return True
        # A menu's name is not a path of groups: "Edit Image" must not be
        # switched off by a block on the /edit group, so only its own name counts.
        if not await self.command_gate(interaction, command.qualified_name, exact=isinstance(command, app_commands.ContextMenu)):
            automation_hooks.command_used(self, interaction, command, "disabled")
            return False
        # "A command is about to run" automations may block it (fails open, within about 1.5 s).
        automations = self.get_cog("Automations")
        if automations is not None and await automations.before_command(interaction, command):
            return False
        return True

    async def command_gate(self, interaction: discord.Interaction, qualified_name: str, *, exact: bool = False) -> bool:
        """Whether this server lets `qualified_name` run: not on its blocked
        list and not part of a module that is turned off. Sends the refusal
        itself. With `exact`, a block on a group of the same first word does
        not count. Also used for commands started some other way than by
        typing them, such as from the Edit Image menu. A server that has not
        added the bot has no say."""
        guild = user_app.home_guild(interaction)
        if guild is None:
            return True

        settings = get_guild_settings(self.storage_path, guild.id)
        blocked = settings.get("blocked_commands")
        if exact:
            is_blocked = qualified_name.lower() in {str(name).lower() for name in (blocked or [])}
        else:
            is_blocked = blocking_entry(qualified_name, blocked) is not None
        if is_blocked:
            await self.embeds.error_interaction(
                interaction,
                "Command Disabled",
                f"`/{qualified_name}` is disabled in this server.",
                ephemeral=True,
            )
            return False

        module = disabled_module_for(qualified_name, settings)
        if module is not None:
            where = site_link(self, "the website", f"/app/{guild.id}/settings")
            await self.embeds.error_interaction(
                interaction,
                "Turned Off",
                f"**{module}** is turned off in this server. An admin can turn it back on"
                + (f" on {where}." if where else " from the bot's website."),
                ephemeral=True,
            )
            return False

        return True

    async def ensure_command_allowed(self, interaction: discord.Interaction, command_name: str) -> bool:
        """Shared per-guild gate for opt-in-restricted commands: the blocked-command
        list and the bot-channel allowlist, in one settings read. Sends the
        rejection message itself and returns False if the command shouldn't run."""
        guild = user_app.home_guild(interaction)
        if guild is None or interaction.channel is None:
            return True

        settings = get_guild_settings(self.storage_path, guild.id)

        # Blocks are stored by qualified name; the caller-supplied name is the
        # leaf ("jpegify"), so prefer the interaction's own command identity.
        blocked = settings.get("blocked_commands")
        qualified = interaction.command.qualified_name.lower() if interaction.command else command_name.lower()
        if blocking_entry(qualified, blocked) is not None or blocking_entry(command_name, blocked) is not None:
            await self.embeds.error_interaction(
                interaction,
                "Command Blocked",
                f"`/{command_name}` is blocked in this server.",
                ephemeral=True,
            )
            return False

        bot_channels = settings.get("bot_channels") or []
        if bot_channels and int(interaction.channel.id) not in {int(c) for c in bot_channels}:
            automation_hooks.refused(interaction, "wrong_channel", "used outside the bot channels")
            await self.embeds.warning_interaction(
                interaction,
                "Wrong Channel",
                "This command can only be used in a configured bot channel.",
                ephemeral=True,
            )
            return False

        return True

    async def _flush_usage_counts(self) -> None:
        """Module counts reach the database within a minute or two even when nothing else is counted (audit 5, F-247)."""
        while True:
            await asyncio.sleep(60)
            try:
                usage_counts.flush_due()
            except Exception:  # noqa: BLE001
                self.logger.warning("Could not write usage counts", exc_info=True)

    async def close(self) -> None:
        flusher = getattr(self, "_usage_flusher", None)
        if flusher is not None:
            flusher.cancel()
        usage_counts.flush(self.storage_path)  # the last minute of module counts (utils/usage_counts.py)
        if self.http_session is not None and not self.http_session.closed:
            await self.http_session.close()
        await super().close()

    async def on_ready(self) -> None:
        self.logger.info(
            "Logged in as %s (%s)",
            self.user,
            self.user.id if self.user else "unknown",
        )

    async def on_error(self, event_method: str, /, *args, **kwargs) -> None:
        """A listener raised. Logged under its own name, so the owner's panel
        alert says which one (utils/error_alerts.py), and written to the
        events log next to the command log."""
        error = sys.exc_info()[1]
        guild = next((g for g in (getattr(a, "guild", a) for a in args) if isinstance(g, discord.Guild)), None)
        logging.getLogger(f"listener.{event_method}").exception(
            "Unhandled error in %s", event_method, extra={"guild_id": guild.id if guild else None})  # for the Errors page
        error_alerts.record_event_error(self.storage_path, event_method, error)

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type == discord.InteractionType.application_command:
            busy.command_started(getattr(interaction, "id", None))  # a scheduled restart can wait for it (utils/busy.py)

    async def on_app_command_completion(
        self,
        interaction: discord.Interaction,
        command: app_commands.Command | app_commands.ContextMenu,
    ) -> None:
        busy.command_finished(getattr(interaction, "id", None))
        await record_command(self.storage_path, interaction, command, status="OK")
        automation_hooks.command_used(self, interaction, command)
        await uncredited_notice(self, interaction, command)

    async def on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        command = interaction.command
        busy.command_finished(getattr(interaction, "id", None))
        automation_hooks.command_used(self, interaction, command, error_kind(error))

        if isinstance(error, app_commands.CommandOnCooldown):
            await record_command(self.storage_path, interaction, command, status="COOLDOWN")
            await self.embeds.error_interaction(
                interaction,
                "Slow Down",
                f"Try again in `{error.retry_after:.1f}` seconds.",
                ephemeral=True,
            )
            return

        if isinstance(error, app_commands.MissingPermissions):
            missing = ", ".join(error.missing_permissions)
            await record_command(self.storage_path, interaction, command, status="MISSING_PERMISSIONS", error=missing)
            await self.embeds.error_interaction(
                interaction,
                "Missing Permissions",
                f"You need the {permission_names(error.missing_permissions)} permission to use this command.",
                ephemeral=True,
            )
            return

        if isinstance(error, app_commands.BotMissingPermissions):
            # a CheckFailure, but not the person's doing: say that it is the bot that needs something
            missing = ", ".join(error.missing_permissions)
            await record_command(self.storage_path, interaction, command, status="BOT_MISSING_PERMISSIONS", error=missing)
            await self.embeds.error_interaction(
                interaction,
                "I Need More Permissions",
                f"I am missing the {permission_names(error.missing_permissions)} permission here. "
                "Give it to my role in Server Settings > Roles (or check this channel's permissions), then try again.",
                ephemeral=True,
            )
            return

        if isinstance(error, app_commands.NoPrivateMessage):
            await record_command(self.storage_path, interaction, command, status="CHECK_FAILED", error="guild only")
            await self.embeds.error_interaction(interaction, "Server Only", "This command only works in a server.", ephemeral=True)
            return

        if isinstance(error, app_commands.TransformerError):
            await record_command(self.storage_path, interaction, command, status="INVALID_VALUE", error=str(error))
            await self.embeds.error_interaction(
                interaction,
                "Invalid Value",
                invalid_value_message(error),
                ephemeral=True,
            )
            return

        if isinstance(error, app_commands.CheckFailure):
            await record_command(self.storage_path, interaction, command, status="CHECK_FAILED", error=str(error))
            await self.embeds.error_interaction(
                interaction,
                "You Cannot Use That",
                "You do not meet the requirements to use this command.",
                ephemeral=True,
            )
            return

        # discord.py wraps the command body's real exception in CommandInvokeError; unwrap .original so the
        # command log and the logs show the actual exception type (e.g. "ValueError") instead of
        # "CommandInvokeError" for every single bug.
        original = getattr(error, "original", error)

        if isinstance(original, discord.NotFound) and original.code == 10062:
            # Unknown interaction: Discord dropped it before the bot answered (its 3 seconds ran out, a network blip
            # does it). Nobody is left to answer, and replying again would only raise the same error out of here.
            self.logger.warning("The interaction for /%s expired before the bot answered",
                                getattr(command, "qualified_name", "?"))
            await record_command(self.storage_path, interaction, command, status="EXPIRED", error="interaction expired")
            return

        if isinstance(original, discord.Forbidden) and interaction.guild is not None:
            # Discord refused the bot partway through a command: a permission or role problem in this server, not a bug.
            # Say so, and keep it on the server's health page with the cause.
            name = getattr(command, "qualified_name", "?")
            from utils.modules import module_of

            module = module_of(name) or "commands"
            health.refused(self, interaction.guild, module, "command_refused", interaction.channel, title=f"/{name} was refused by Discord")
            await record_command(self.storage_path, interaction, command, status="ERROR", error="Forbidden")
            await self.embeds.error_interaction(
                interaction,
                "Missing Permission",
                "Discord didn't let me finish that: I'm missing a permission here, or a role is above mine. "
                "An admin can run `/why bot` or `/debug` to see which.",
                ephemeral=True,
            )
            return

        # Anything else is a genuine bug, not routine control flow - this is the
        # only branch worth a full traceback.
        # extra: the command log and the panel's error spike rule cover these, not the error alerts
        self.logger.exception("Unhandled app command error", exc_info=original, extra={"alert": False})
        await record_command(self.storage_path, interaction, command, status="ERROR", error=type(original).__name__)
        await self.embeds.error_interaction(
            interaction,
            "Command Failed",
            "Something went wrong while running that command.",
            ephemeral=True,
        )


async def main() -> None:
    config = load_config()
    logging.basicConfig(
        level=getattr(logging, config.log_level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    error_alerts.install()

    bot = GigaBot()
    # systemctl restart / stop send SIGTERM: close the bot properly (counts written, voice left, cogs unloaded) (audit 5, F-247)
    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGTERM, lambda: loop.create_task(bot.close()))
    except (NotImplementedError, RuntimeError):
        pass  # not on this platform
    async with bot:
        await bot.start(config.token)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
