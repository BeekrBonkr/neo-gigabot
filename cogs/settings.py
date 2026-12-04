from __future__ import annotations

import asyncio
from typing import Any, Callable

import discord
from discord import app_commands
from discord.ext import commands

from utils import bans
from utils.modules import MODULES, enabled_in
from utils.numbers import is_digits
from utils.durations import parse_duration
from utils.website import site_link
from utils.settings import (
    MOD_LOG_EVENT_KINDS,
    blocking_entry,
    create_guild_settings,
    get_guild_settings,
    guild_settings_exists,
    parse_hex_color,
    update_guild_settings,
)

CATEGORIES: list[tuple[str, str, str, str]] = [
    # (value, label, emoji, blurb shown at the top of the category's embed)
    ("general", "General", "⚙️", "Where the bot listens, who it listens to, and how it looks."),
    ("commands", "Commands", "🧩", "Disable commands you don't want on this server."),
    ("logging", "Activity Log", "📝", "Post message, member, and server changes to a log channel."),
    ("moderation", "Moderation", "🛡️", "Sticky roles and automatic warning escalation."),
    ("modlog", "Mod Log", "📋", "Where moderation actions get posted, which ones, and member DMs."),
    ("welcome", "Welcome", "👋", "Greet new members and announce departures."),
    ("starboard", "Starboard", "🌟", "Repost popular messages that collect enough star reactions."),
    ("music", "Music", "🎵", "DJ mode, default volume, autoplay, and queue limits."),
    ("modules", "More Modules", "🧭", "Every other module: whether it is on, and where to set it up."),
]

# The modules the pages above don't cover: (module, emoji, how to set it up in
# Discord or None when only the website can, website path under /app/<guild>).
MORE_MODULES: list[tuple[str, str, str | None, str]] = [
    ("automod", "🛡️", None, "/settings/automod"),
    ("antiraid", "🚨", "`/lockdown` starts or ends a lockdown by hand; the automatic limits are on the website.", "/settings/antiraid"),
    ("verification", "✅", "`/verification role`, then `/verification post`.", "/settings/verification"),
    ("honeypot", "🍯", "`/honeypot create` or `/honeypot set`.", "/settings/honeypot"),
    ("appeals", "📨", None, "/settings/appeals"),
    ("suggestions", "💡", "`/suggestion channel`.", "/settings/suggestions"),
    ("tempvoice", "🔊", None, "/settings/tempvoice"),
    ("tags", "🏷️", "`/tags set`, `/tags list`.", "/tags"),
    ("stickies", "📌", "`/sticky add`, `/sticky list`.", "/stickies"),
    ("rolemenus", "🎭", "`/rolemenu create`.", "/rolemenus"),
    ("reactionroles", "😀", "`/reactionrole create`.", "/reactions"),
    ("schedules", "⏰", "Moved to Automations: use the **When the schedule fires** event.", "/automations"),
    ("snipe", "👀", "`/snipe`. Nothing to set up.", "/settings/snipe"),
    ("forms", "📝", "Built on the website; members fill them in with `/form`.", "/forms"),
    ("automations", "⚙️", "Built on the website; `/automation new` makes one from a template, `/automation list` shows them.", "/automations"),
]

# A join event only earns a greeting in a known guild when the bot joined this
# recently (seconds); see on_guild_join.
JOIN_GREETING_WINDOW = 300
# Pause before the second audit log read when looking for who added the bot.
INVITER_LOOKUP_RETRY = 2.0

MOD_LOG_EVENT_LABELS = {
    "warn": ("Warnings", "⚠️"),
    "mute": ("Mutes / unmutes", "🔇"),
    "kick": ("Kicks", "👢"),
    "ban": ("Bans / unbans / tempbans", "🔨"),
}

# Commands that must never be disableable from the dashboard: /settings would
# lock a server out of its own dashboard, and Owner commands are the bot
# owner's escape hatches.
UNBLOCKABLE_COMMAND_NAMES = {"settings"}
UNBLOCKABLE_BUCKETS = {"Owner", "Settings"}
MAX_SELECT_OPTIONS = 25
OTHER_BUCKET = "Other"


def _iter_leaf_commands(
    commands_iter,
) -> "list[app_commands.Command]":
    leaves: list[app_commands.Command] = []
    for command in commands_iter:
        if isinstance(command, app_commands.Group):
            leaves.extend(_iter_leaf_commands(command.commands))
        elif isinstance(command, app_commands.Command):
            leaves.append(command)
    return leaves


def _blockable_command_pages(bot: commands.Bot) -> list[tuple[str, list[app_commands.Command]]]:
    """The bot's slash commands as (page label, commands) pairs for the disable
    dropdown, bucketed by cog (or by group for GroupCogs like /image) and split
    into chunks of 25 because that's Discord's per-select option cap."""
    buckets: dict[str, list[app_commands.Command]] = {}
    for top in bot.tree.get_commands():
        if isinstance(top, app_commands.Group):
            label = top.name.title()
            leaves = _iter_leaf_commands(top.commands)
        elif isinstance(top, app_commands.Command):
            label = getattr(top.binding, "qualified_name", None) or "Other"
            leaves = [top]
        else:  # context menus can't be gated by the blocked-command list
            continue
        if label in UNBLOCKABLE_BUCKETS:
            continue
        buckets.setdefault(label, []).extend(c for c in leaves if c.name not in UNBLOCKABLE_COMMAND_NAMES)

    # The pages are themselves options of one dropdown, so there can be at most 25 of them.
    # Small groups share an "Other" page, smallest first, until the pages fit.
    def page_count() -> int:
        return sum(max(1, -(-len({c.qualified_name for c in commands_}) // MAX_SELECT_OPTIONS)) for commands_ in buckets.values())

    while page_count() > MAX_SELECT_OPTIONS:
        smallest = min((label for label in buckets if label != OTHER_BUCKET), key=lambda label: (len(buckets[label]), label), default=None)
        if smallest is None:
            break
        buckets.setdefault(OTHER_BUCKET, []).extend(buckets.pop(smallest))

    pages: list[tuple[str, list[app_commands.Command]]] = []
    for label in sorted(buckets, key=lambda label: (label == OTHER_BUCKET, label)):
        seen: set[str] = set()
        unique = [c for c in sorted(buckets[label], key=lambda c: c.qualified_name) if not (c.qualified_name in seen or seen.add(c.qualified_name))]
        chunks = [unique[i : i + MAX_SELECT_OPTIONS] for i in range(0, len(unique), MAX_SELECT_OPTIONS)]
        for index, chunk in enumerate(chunks):
            page_label = label if len(chunks) == 1 else f"{label} ({index + 1}/{len(chunks)})"
            pages.append((page_label, chunk))
    return pages


def _format_channels(channel_ids: list) -> str:
    if not channel_ids:
        return "None"
    return ", ".join(f"<#{int(cid)}>" for cid in channel_ids)


def _format_roles(role_ids: list) -> str:
    if not role_ids:
        return "None"
    return ", ".join(f"<@&{int(rid)}>" for rid in role_ids)


def _format_users(user_ids: list) -> str:
    if not user_ids:
        return "None"
    return ", ".join(f"<@{int(uid)}>" for uid in user_ids)


def _format_commands(names: list) -> str:
    if not names:
        return "None"
    return ", ".join(f"`{name}`" for name in names)


GREETING_PLACEHOLDERS = "Placeholders: {mention} {user} {name} {server} {count}"  # what cogs/welcome.py _substitute fills in


class TryAgainView(discord.ui.View):
    """Sent with a settings modal's validation error: a modal closes when it is
    submitted, so this reopens it with what was typed still in it."""

    def __init__(self, reopen: Callable[[], discord.ui.Modal]) -> None:
        super().__init__(timeout=300.0)
        self.reopen = reopen

    @discord.ui.button(label="Try Again", emoji="✏️", style=discord.ButtonStyle.primary)
    async def try_again(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.send_modal(self.reopen())


async def refuse_input(interaction: discord.Interaction, error: str, reopen: Callable[[], discord.ui.Modal]) -> None:
    await interaction.response.send_message(error, view=TryAgainView(reopen), ephemeral=True)


class SingleFieldModal(discord.ui.Modal):
    """Generic "edit one text field, save it under one settings key" modal.
    Covers join / leave message / DJ role name / default volume -
    the toggle-a-list (blocked commands) and two-field (warn escalation)
    cases below need their own logic and get their own small modal classes."""

    def __init__(
        self,
        parent_view: "SettingsDashboardView",
        *,
        title: str,
        label: str,
        key: str,
        default: str,
        max_length: int = 200,
        style: discord.TextStyle = discord.TextStyle.short,
        validator: Callable[[str], str | None] | None = None,
        transform: Callable[[str], Any] | None = None,
        required: bool = True,
        description: str | None = None,
    ) -> None:
        super().__init__(title=title)
        self.parent_view = parent_view
        self.key = key
        self.validator = validator
        self.transform = transform
        self._options = dict(title=title, label=label, key=key, max_length=max_length, style=style, validator=validator,
                             transform=transform, required=required, description=description)
        if description:
            self.field = discord.ui.TextInput(default=default, max_length=max_length, style=style, required=required)
            self.add_item(discord.ui.Label(text=label, description=description, component=self.field))
        else:
            self.field = discord.ui.TextInput(label=label, default=default, max_length=max_length, style=style, required=required)
            self.add_item(self.field)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        value = self.field.value.strip()
        if self.validator:
            error = self.validator(value)
            if error:
                typed = self.field.value
                await refuse_input(interaction, error, lambda: SingleFieldModal(self.parent_view, default=typed, **self._options))
                return

        final_value = self.transform(value) if self.transform else value
        update_guild_settings(self.parent_view.bot.storage_path, self.parent_view.guild_id, {self.key: final_value})
        await self.parent_view.refresh(interaction)


class WarnEscalationModal(discord.ui.Modal, title="Warning Escalation"):
    def __init__(self, parent_view: "SettingsDashboardView", threshold: int | str, mute_duration: str, window_days: int | str) -> None:
        super().__init__()
        self.parent_view = parent_view
        self.threshold_input = discord.ui.TextInput(
            label="Warning threshold (0 disables auto-action)", default=str(threshold), max_length=3, required=True
        )
        self.duration_input = discord.ui.TextInput(
            label="Auto-mute duration (e.g. 1h, 1d12h)", default=mute_duration, max_length=20, required=True
        )
        self.window_input = discord.ui.TextInput(
            label="Count warnings from the last N days (0 = all)", default=str(window_days), max_length=4, required=True
        )
        self.add_item(self.threshold_input)
        self.add_item(self.duration_input)
        self.add_item(self.window_input)

    def _typed_again(self) -> "WarnEscalationModal":
        return WarnEscalationModal(self.parent_view, self.threshold_input.value, self.duration_input.value, self.window_input.value)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        threshold_text = self.threshold_input.value.strip()
        if not is_digits(threshold_text):
            await refuse_input(interaction, "Threshold must be a whole number (0 or more).", self._typed_again)
            return

        duration_text = self.duration_input.value.strip()
        if parse_duration(duration_text) is None:
            await refuse_input(interaction, "Use something like `10m`, `2h`, `1d`, or `1d12h`.", self._typed_again)
            return

        window_text = self.window_input.value.strip()
        if not is_digits(window_text):
            await refuse_input(interaction, "The warning window must be a whole number of days (0 or more).", self._typed_again)
            return

        update_guild_settings(
            self.parent_view.bot.storage_path,
            self.parent_view.guild_id,
            {
                "warn_threshold": int(threshold_text),
                "warn_mute_duration": duration_text,
                "warn_window_days": int(window_text),
            },
        )
        await self.parent_view.refresh(interaction)


class StarboardThresholdModal(discord.ui.Modal, title="Starboard Threshold"):
    def __init__(self, parent_view: "SettingsDashboardView", threshold: int | str) -> None:
        super().__init__()
        self.parent_view = parent_view
        self.threshold_input = discord.ui.TextInput(
            label="Stars needed to reach the starboard", default=str(threshold), max_length=3, required=True
        )
        self.add_item(self.threshold_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        text = self.threshold_input.value.strip()
        if not is_digits(text) or int(text) < 1:
            typed = self.threshold_input.value
            await refuse_input(interaction, "The threshold must be a whole number of 1 or more.", lambda: StarboardThresholdModal(self.parent_view, typed))
            return

        update_guild_settings(self.parent_view.bot.storage_path, self.parent_view.guild_id, {"starboard_threshold": int(text)})
        await self.parent_view.refresh(interaction)


class SettingsDashboardView(discord.ui.View):
    """Interactive, categorized settings editor - replaces the old flat list
    of ~10 separate /settings subcommands admins had to already know the name
    and syntax of. Everything here is ephemeral and locked to the admin who
    opened it."""

    def __init__(self, bot: commands.Bot, guild_id: int, author_id: int, category: str = "general") -> None:
        super().__init__(timeout=300.0)
        self.bot = bot
        self.guild_id = guild_id
        self.author_id = author_id
        self.category = category
        self.command_page = 0
        self.message: discord.InteractionMessage | None = None
        self._confirming_reset = False
        self._notice: str | None = None  # a one-time line at the top of the next embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This settings panel isn't yours. Run `/settings` yourself.", ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def refresh(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        self._rebuild_items(settings)
        embed = self._build_embed(settings)
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=embed, view=self)
            return
        clicked = getattr(interaction, "message", None)
        if self.message is not None and clicked is not None and clicked.id != self.message.id:
            # A "Try Again" modal: it belongs to the error message, so update the panel itself and close the error.
            try:
                await self.message.edit(embed=embed, view=self)
            except discord.HTTPException:
                pass
            await interaction.response.edit_message(content="✅ Saved.", embed=None, view=None)
            return
        await interaction.response.edit_message(embed=embed, view=self)

    # ---------- item construction ----------

    def _rebuild_items(self, settings: dict) -> None:
        self.clear_items()

        if self._confirming_reset:
            confirm = discord.ui.Button(label="Confirm Reset", style=discord.ButtonStyle.danger)
            confirm.callback = self._on_confirm_reset
            cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
            cancel.callback = self._on_cancel_reset
            self.add_item(confirm)
            self.add_item(cancel)
            return

        self.add_item(self._build_category_select())

        builders: dict[str, Callable[[dict], None]] = {
            "general": self._build_general_items,
            "commands": self._build_commands_items,
            "logging": self._build_logging_items,
            "moderation": self._build_moderation_items,
            "modlog": self._build_modlog_items,
            "welcome": self._build_welcome_items,
            "starboard": self._build_starboard_items,
            "music": self._build_music_items,
            "modules": self._build_modules_items,
        }
        builders[self.category](settings)

    def _build_category_select(self) -> discord.ui.Select:
        options = [
            discord.SelectOption(label=label, value=value, emoji=emoji, description=blurb, default=self.category == value)
            for value, label, emoji, blurb in CATEGORIES
        ]
        select = discord.ui.Select(placeholder="Choose a settings category...", options=options)

        async def _callback(interaction: discord.Interaction) -> None:
            self.category = select.values[0]
            await self.refresh(interaction)

        select.callback = _callback
        return select

    def _build_general_items(self, settings: dict) -> None:
        bot_channel_ids = [int(c) for c in (settings.get("bot_channels") or [])]
        channel_select = discord.ui.ChannelSelect(
            placeholder="Bot channels (commands limited to these; none = all channels)",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=25,
            default_values=[discord.Object(id=cid) for cid in bot_channel_ids],
        )

        async def _on_channels(interaction: discord.Interaction) -> None:
            update_guild_settings(self.bot.storage_path, self.guild_id, {"bot_channels": [c.id for c in channel_select.values]})
            await self.refresh(interaction)

        channel_select.callback = _on_channels
        self.add_item(channel_select)

        listen_enabled = bool(settings.get("listen_to_bots"))
        listen_btn = discord.ui.Button(
            label=f"Respond To Other Bots: {'On' if listen_enabled else 'Off'}",
            emoji="🤖",
            style=discord.ButtonStyle.success if listen_enabled else discord.ButtonStyle.secondary,
        )
        listen_btn.callback = self._on_toggle_listen_to_bots
        self.add_item(listen_btn)

        embed_color = str(settings.get("embed_color") or "")
        color_btn = discord.ui.Button(
            label=f"Embed Color ({embed_color.upper() if embed_color else 'Default'})",
            emoji="🎨",
            style=discord.ButtonStyle.secondary,
        )
        color_btn.callback = self._on_edit_embed_color
        self.add_item(color_btn)

        reset_btn = discord.ui.Button(label="Reset To Defaults", emoji="♻️", style=discord.ButtonStyle.danger)
        reset_btn.callback = self._on_reset_clicked
        self.add_item(reset_btn)

    def _build_commands_items(self, settings: dict) -> None:
        pages = _blockable_command_pages(self.bot)
        if not pages:
            return
        self.command_page = min(self.command_page, len(pages) - 1)

        page_select = discord.ui.Select(
            placeholder="Pick a command group...",
            options=[
                discord.SelectOption(
                    label=label,
                    value=str(index),
                    description=f"{len(chunk)} command(s)",
                    default=index == self.command_page,
                )
                for index, (label, chunk) in enumerate(pages)
            ],
        )

        async def _on_page(interaction: discord.Interaction) -> None:
            self.command_page = int(page_select.values[0])
            await self.refresh(interaction)

        page_select.callback = _on_page
        self.add_item(page_select)

        _, chunk = pages[self.command_page]
        blocked = settings.get("blocked_commands") or []
        # Blocks are stored and matched by qualified name ("playlist add"),
        # never the leaf name - leaf names collide across groups (disabling
        # "playlist add" used to also disable "reactionrole add").
        command_select = discord.ui.Select(
            placeholder="Select the commands to disable (deselect to re-enable)",
            min_values=0,
            max_values=len(chunk),
            options=[
                discord.SelectOption(
                    label=f"/{command.qualified_name}"[:100],
                    value=command.qualified_name[:100],
                    description=(command.description or "")[:100] or None,
                    default=blocking_entry(command.qualified_name, blocked) is not None,
                )
                for command in chunk
            ],
        )

        async def _on_commands(interaction: discord.Interaction) -> None:
            current = get_guild_settings(self.bot.storage_path, self.guild_id)
            # Rebuild the list from scratch for this page only, keeping blocks
            # that belong to other pages (or legacy names) untouched.
            page_names = {command.qualified_name.lower() for command in chunk}
            existing = [str(name).lower() for name in (current.get("blocked_commands") or [])]
            # A whole group disabled from the website is one entry. Spell it out
            # as its commands first, so deselecting one of them here works.
            every = [command.qualified_name.lower() for _label, page in pages for command in page]
            spelled = {name for name in every if blocking_entry(name, existing) is not None}
            spelled |= {name for name in existing if not any(known == name or known.startswith(name + " ") for known in every)}  # names this build doesn't know
            kept = [name for name in spelled if name not in page_names]
            kept.extend(value.lower() for value in command_select.values)
            update_guild_settings(self.bot.storage_path, self.guild_id, {"blocked_commands": sorted(set(kept))})
            await self.refresh(interaction)

        command_select.callback = _on_commands
        self.add_item(command_select)

    def _build_logging_items(self, settings: dict) -> None:
        current_log_channel = settings.get("logging_channel_id")
        log_channel_select = discord.ui.ChannelSelect(
            placeholder="Activity log channel (empty = off)",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
            default_values=[discord.Object(id=int(current_log_channel))] if current_log_channel else [],
        )

        async def _on_log_channel(interaction: discord.Interaction) -> None:
            values = log_channel_select.values
            if values:
                update_guild_settings(
                    self.bot.storage_path, self.guild_id, {"logging_enabled": True, "logging_channel_id": str(values[0].id)}
                )
            else:
                update_guild_settings(self.bot.storage_path, self.guild_id, {"logging_enabled": False, "logging_channel_id": ""})
            await self.refresh(interaction)

        log_channel_select.callback = _on_log_channel
        self.add_item(log_channel_select)

        ignored_channel_ids = [int(c) for c in (settings.get("ignored_log_channels") or [])]
        ignored_channels_select = discord.ui.ChannelSelect(
            placeholder="Channels ignored by the activity log",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=25,
            default_values=[discord.Object(id=cid) for cid in ignored_channel_ids],
        )

        async def _on_ignored_channels(interaction: discord.Interaction) -> None:
            update_guild_settings(
                self.bot.storage_path, self.guild_id, {"ignored_log_channels": [c.id for c in ignored_channels_select.values]}
            )
            await self.refresh(interaction)

        ignored_channels_select.callback = _on_ignored_channels
        self.add_item(ignored_channels_select)

        ignored_user_ids = [int(u) for u in (settings.get("ignored_users") or [])]
        ignored_users_select = discord.ui.UserSelect(
            placeholder="Users ignored by the activity log",
            min_values=0,
            max_values=25,
            default_values=[discord.Object(id=uid) for uid in ignored_user_ids],
        )

        async def _on_ignored_users(interaction: discord.Interaction) -> None:
            update_guild_settings(self.bot.storage_path, self.guild_id, {"ignored_users": [u.id for u in ignored_users_select.values]})
            await self.refresh(interaction)

        ignored_users_select.callback = _on_ignored_users
        self.add_item(ignored_users_select)

    def _build_moderation_items(self, settings: dict) -> None:
        warn_action = settings.get("warn_action", "none")
        action_select = discord.ui.Select(
            placeholder="Action when a member hits the warning threshold",
            options=[
                discord.SelectOption(label="No automatic action", value="none", default=warn_action == "none"),
                discord.SelectOption(label="Auto-mute", value="mute", default=warn_action == "mute"),
                discord.SelectOption(label="Auto-kick", value="kick", default=warn_action == "kick"),
                discord.SelectOption(label="Auto-ban", value="ban", default=warn_action == "ban"),
            ],
        )

        async def _on_warn_action(interaction: discord.Interaction) -> None:
            update_guild_settings(self.bot.storage_path, self.guild_id, {"warn_action": action_select.values[0]})
            await self.refresh(interaction)

        action_select.callback = _on_warn_action
        self.add_item(action_select)

        sticky_enabled = bool(settings.get("sticky_roles"))
        sticky_btn = discord.ui.Button(
            label=f"Sticky Roles: {'On' if sticky_enabled else 'Off'}",
            emoji="📌",
            style=discord.ButtonStyle.success if sticky_enabled else discord.ButtonStyle.secondary,
        )
        sticky_btn.callback = self._on_toggle_sticky_roles
        self.add_item(sticky_btn)

        threshold = int(settings.get("warn_threshold", 0) or 0)
        warn_settings_btn = discord.ui.Button(
            label=f"Warning Escalation ({f'After {threshold} Warnings' if threshold else 'Off'})",
            emoji="⚖️",
            style=discord.ButtonStyle.secondary,
        )
        warn_settings_btn.callback = self._on_edit_warn_settings
        self.add_item(warn_settings_btn)

    def _build_modlog_items(self, settings: dict) -> None:
        current_mod_log_channel = settings.get("mod_log_channel_id")
        mod_log_select = discord.ui.ChannelSelect(
            placeholder="Moderation log channel (empty = off)",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
            default_values=[discord.Object(id=int(current_mod_log_channel))] if current_mod_log_channel else [],
        )

        async def _on_mod_log(interaction: discord.Interaction) -> None:
            values = mod_log_select.values
            if values:
                update_guild_settings(
                    self.bot.storage_path, self.guild_id, {"mod_log_enabled": True, "mod_log_channel_id": str(values[0].id)}
                )
            else:
                update_guild_settings(self.bot.storage_path, self.guild_id, {"mod_log_enabled": False, "mod_log_channel_id": ""})
            await self.refresh(interaction)

        mod_log_select.callback = _on_mod_log
        self.add_item(mod_log_select)

        enabled_events = settings.get("mod_log_events")
        enabled_set = (
            {str(v).lower() for v in enabled_events} if isinstance(enabled_events, list) else set(MOD_LOG_EVENT_KINDS)
        )
        events_select = discord.ui.Select(
            placeholder="Which actions get posted to the mod log",
            min_values=0,
            max_values=len(MOD_LOG_EVENT_KINDS),
            options=[
                discord.SelectOption(
                    label=MOD_LOG_EVENT_LABELS[kind][0],
                    value=kind,
                    emoji=MOD_LOG_EVENT_LABELS[kind][1],
                    default=kind in enabled_set,
                )
                for kind in MOD_LOG_EVENT_KINDS
            ],
        )

        async def _on_events(interaction: discord.Interaction) -> None:
            update_guild_settings(self.bot.storage_path, self.guild_id, {"mod_log_events": list(events_select.values)})
            await self.refresh(interaction)

        events_select.callback = _on_events
        self.add_item(events_select)

        dm_enabled = bool(settings.get("dm_on_mod_action", True))
        dm_btn = discord.ui.Button(
            label=f"DM Members On Action: {'On' if dm_enabled else 'Off'}",
            emoji="✉️",
            style=discord.ButtonStyle.success if dm_enabled else discord.ButtonStyle.secondary,
        )
        dm_btn.callback = self._on_toggle_dm_on_mod_action
        self.add_item(dm_btn)

    def _build_welcome_items(self, settings: dict) -> None:
        welcome_ids = settings.get("welcome_channel_ids") or []
        current_welcome_channel = welcome_ids[0] if welcome_ids else None
        welcome_select = discord.ui.ChannelSelect(
            placeholder="Welcome channel (empty = off)",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
            default_values=[discord.Object(id=int(current_welcome_channel))] if current_welcome_channel else [],
        )

        async def _on_welcome_channel(interaction: discord.Interaction) -> None:
            values = welcome_select.values
            update_guild_settings(
                self.bot.storage_path, self.guild_id, {"welcome_channel_ids": [str(values[0].id)] if values else []}
            )
            await self.refresh(interaction)

        welcome_select.callback = _on_welcome_channel
        self.add_item(welcome_select)

        leave_ids = settings.get("leave_channel_ids") or []
        current_leave_channel = leave_ids[0] if leave_ids else None
        leave_channel_select = discord.ui.ChannelSelect(
            placeholder="Leave-message channel (empty = same as welcome)",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
            default_values=[discord.Object(id=int(current_leave_channel))] if current_leave_channel else [],
        )

        async def _on_leave_channel(interaction: discord.Interaction) -> None:
            values = leave_channel_select.values
            update_guild_settings(
                self.bot.storage_path, self.guild_id, {"leave_channel_ids": [str(values[0].id)] if values else []}
            )
            await self.refresh(interaction)

        leave_channel_select.callback = _on_leave_channel
        self.add_item(leave_channel_select)

        join_btn = discord.ui.Button(label="Edit Join Message", emoji="📥", style=discord.ButtonStyle.secondary)
        join_btn.callback = self._on_edit_join_message
        self.add_item(join_btn)

        leave_btn = discord.ui.Button(label="Edit Leave Message", emoji="📤", style=discord.ButtonStyle.secondary)
        leave_btn.callback = self._on_edit_leave_message
        self.add_item(leave_btn)

        delete_after = int(settings.get("welcome_delete_after", 0) or 0)
        delete_btn = discord.ui.Button(
            label=f"Auto-Delete ({f'{delete_after}s' if delete_after else 'Off'})",
            emoji="🧹",
            style=discord.ButtonStyle.secondary,
        )
        delete_btn.callback = self._on_edit_welcome_delete_after
        self.add_item(delete_btn)

    def _build_starboard_items(self, settings: dict) -> None:
        current_channel = settings.get("starboard_channel_id")
        channel_select = discord.ui.ChannelSelect(
            placeholder="Starboard channel (empty = off)",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
            default_values=[discord.Object(id=int(current_channel))] if current_channel else [],
        )

        async def _on_starboard_channel(interaction: discord.Interaction) -> None:
            values = channel_select.values
            update_guild_settings(
                self.bot.storage_path, self.guild_id, {"starboard_channel_id": str(values[0].id) if values else ""}
            )
            await self.refresh(interaction)

        channel_select.callback = _on_starboard_channel
        self.add_item(channel_select)

        threshold_btn = discord.ui.Button(
            label=f"Star Threshold ({settings.get('starboard_threshold', 3)})", emoji="⭐", style=discord.ButtonStyle.secondary
        )
        threshold_btn.callback = self._on_edit_starboard_threshold
        self.add_item(threshold_btn)

        emoji_btn = discord.ui.Button(
            label=f"Star Emoji ({settings.get('starboard_emoji') or '⭐'})", emoji="✨", style=discord.ButtonStyle.secondary
        )
        emoji_btn.callback = self._on_edit_starboard_emoji
        self.add_item(emoji_btn)

        selfstar_allowed = bool(settings.get("starboard_allow_selfstar", True))
        selfstar_btn = discord.ui.Button(
            label=f"Self-Stars: {'Count' if selfstar_allowed else 'Ignored'}",
            emoji="🙋",
            style=discord.ButtonStyle.success if selfstar_allowed else discord.ButtonStyle.secondary,
        )
        selfstar_btn.callback = self._on_toggle_selfstar
        self.add_item(selfstar_btn)

        ignore_nsfw = bool(settings.get("starboard_ignore_nsfw", False))
        nsfw_btn = discord.ui.Button(
            label=f"NSFW Channels: {'Ignored' if ignore_nsfw else 'Included'}",
            emoji="🔞",
            style=discord.ButtonStyle.success if ignore_nsfw else discord.ButtonStyle.secondary,
        )
        nsfw_btn.callback = self._on_toggle_starboard_nsfw
        self.add_item(nsfw_btn)

        include_private = bool(settings.get("starboard_include_private", False))
        private_btn = discord.ui.Button(
            label=f"Private Channels: {'Included' if include_private else 'Ignored'}",
            emoji="🔒",
            style=discord.ButtonStyle.success if include_private else discord.ButtonStyle.secondary,
        )
        private_btn.callback = self._on_toggle_starboard_private
        self.add_item(private_btn)

    def _build_music_items(self, settings: dict) -> None:
        dj_enabled = bool(settings.get("music_dj_enabled"))
        dj_btn = discord.ui.Button(
            label=f"DJ Mode: {'On' if dj_enabled else 'Off'}",
            emoji="🎧",
            style=discord.ButtonStyle.success if dj_enabled else discord.ButtonStyle.secondary,
        )
        dj_btn.callback = self._on_toggle_dj_mode
        self.add_item(dj_btn)

        dj_role_display = str(settings.get("music_dj_role_name", "dj"))
        if len(dj_role_display) > 40:
            dj_role_display = dj_role_display[:37] + "..."
        dj_role_btn = discord.ui.Button(
            label=f"DJ Role Name ({dj_role_display})", emoji="🏷️", style=discord.ButtonStyle.secondary
        )
        dj_role_btn.callback = self._on_edit_dj_role_name
        self.add_item(dj_role_btn)

        djadmin_id = settings.get("music_djadmin_role_id")
        djadmin_select = discord.ui.RoleSelect(
            placeholder="DJ Admin role (always allowed to control music)",
            min_values=0,
            max_values=1,
            default_values=[discord.Object(id=int(djadmin_id))] if djadmin_id else [],
        )

        async def _on_djadmin_role(interaction: discord.Interaction) -> None:
            values = djadmin_select.values
            update_guild_settings(
                self.bot.storage_path, self.guild_id, {"music_djadmin_role_id": str(values[0].id) if values else ""}
            )
            await self.refresh(interaction)

        djadmin_select.callback = _on_djadmin_role
        self.add_item(djadmin_select)

        volume_btn = discord.ui.Button(
            label=f"Default Volume ({settings.get('music_default_volume', 50)}%)", emoji="🔊", style=discord.ButtonStyle.secondary
        )
        volume_btn.callback = self._on_edit_default_volume
        self.add_item(volume_btn)

        max_queue = int(settings.get("music_max_queue_length", 0) or 0)
        queue_btn = discord.ui.Button(
            label=f"Max Queue ({max_queue if max_queue else 'Default'})", emoji="📃", style=discord.ButtonStyle.secondary
        )
        queue_btn.callback = self._on_edit_max_queue_length
        self.add_item(queue_btn)

        max_minutes = int(settings.get("music_max_track_minutes", 0) or 0)
        length_btn = discord.ui.Button(
            label=f"Max Track Length ({f'{max_minutes}m' if max_minutes else 'Default'})",
            emoji="⏱️",
            style=discord.ButtonStyle.secondary,
        )
        length_btn.callback = self._on_edit_max_track_minutes
        self.add_item(length_btn)

        autoplay = bool(settings.get("music_autoplay"))
        autoplay_btn = discord.ui.Button(
            label=f"Autoplay: {'On' if autoplay else 'Off'}",
            emoji="🔁",
            style=discord.ButtonStyle.success if autoplay else discord.ButtonStyle.secondary,
        )
        autoplay_btn.callback = self._on_toggle_autoplay
        self.add_item(autoplay_btn)

        live = bool(settings.get("music_allow_live", True))
        live_btn = discord.ui.Button(
            label=f"Livestreams: {'Allowed' if live else 'Off'}",
            emoji="📡",
            style=discord.ButtonStyle.success if live else discord.ButtonStyle.secondary,
        )
        live_btn.callback = self._on_toggle_live
        self.add_item(live_btn)

    def _build_modules_items(self, settings: dict) -> None:
        switches = discord.ui.Select(
            placeholder="Modules that are on (deselect to turn one off)",
            min_values=0,
            max_values=len(MORE_MODULES),
            options=[
                discord.SelectOption(label=MODULES[module][1], value=module, emoji=emoji, default=enabled_in(settings, module))
                for module, emoji, _discord, _path in MORE_MODULES
            ],
        )

        async def _on_switches(interaction: discord.Interaction) -> None:
            chosen = set(switches.values)
            update_guild_settings(
                self.bot.storage_path,
                self.guild_id,
                {MODULES[module][0]: module in chosen for module, *_ in MORE_MODULES},
            )
            await self.refresh(interaction)

        switches.callback = _on_switches
        self.add_item(switches)

    # ---------- button/modal callbacks ----------

    async def _on_toggle_listen_to_bots(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        update_guild_settings(self.bot.storage_path, self.guild_id, {"listen_to_bots": not settings.get("listen_to_bots", False)})
        await self.refresh(interaction)

    async def _on_reset_clicked(self, interaction: discord.Interaction) -> None:
        self._confirming_reset = True
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        self._rebuild_items(settings)
        embed = self.bot.embeds.warning_embed(
            "Reset To Defaults?",
            "This will erase every setting for this server (logging, welcome, moderation - everything) "
            "and restore the defaults. This cannot be undone.",
        )
        await interaction.response.edit_message(embed=embed, view=self)

    async def _on_confirm_reset(self, interaction: discord.Interaction) -> None:
        self._confirming_reset = False
        self.category = "general"
        create_guild_settings(self.bot.storage_path, self.guild_id)
        self._notice = "✅ All settings were reset to their defaults."
        await self.refresh(interaction)

    async def _on_cancel_reset(self, interaction: discord.Interaction) -> None:
        self._confirming_reset = False
        await self.refresh(interaction)

    async def _on_edit_warn_settings(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        await interaction.response.send_modal(
            WarnEscalationModal(
                self,
                int(settings.get("warn_threshold", 0) or 0),
                str(settings.get("warn_mute_duration", "1h")),
                int(settings.get("warn_window_days", 0) or 0),
            )
        )

    async def _on_edit_starboard_threshold(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        await interaction.response.send_modal(
            StarboardThresholdModal(self, int(settings.get("starboard_threshold", 3) or 3))
        )

    async def _on_toggle_sticky_roles(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        update_guild_settings(self.bot.storage_path, self.guild_id, {"sticky_roles": not settings.get("sticky_roles", False)})
        await self.refresh(interaction)

    async def _on_edit_join_message(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        await interaction.response.send_modal(
            SingleFieldModal(
                self,
                title="Edit Join Message",
                label="Join message",
                description=GREETING_PLACEHOLDERS,
                key="join_message",
                default=str(settings.get("join_message", "")),
                max_length=500,
                style=discord.TextStyle.paragraph,
            )
        )

    async def _on_edit_leave_message(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        await interaction.response.send_modal(
            SingleFieldModal(
                self,
                title="Edit Leave Message",
                label="Leave message",
                description=GREETING_PLACEHOLDERS,
                key="leave_message",
                default=str(settings.get("leave_message", "")),
                max_length=500,
                style=discord.TextStyle.paragraph,
            )
        )

    async def _on_toggle_dj_mode(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        update_guild_settings(self.bot.storage_path, self.guild_id, {"music_dj_enabled": not settings.get("music_dj_enabled", False)})
        await self.refresh(interaction)

    async def _on_toggle_live(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        update_guild_settings(self.bot.storage_path, self.guild_id, {"music_allow_live": not settings.get("music_allow_live", True)})
        await self.refresh(interaction)

    async def _on_toggle_autoplay(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        update_guild_settings(self.bot.storage_path, self.guild_id, {"music_autoplay": not settings.get("music_autoplay", False)})
        await self.refresh(interaction)

    async def _on_edit_dj_role_name(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)

        def _validate(value: str) -> str | None:
            return None if value else "Role name can't be empty."

        await interaction.response.send_modal(
            SingleFieldModal(
                self,
                title="DJ Role Name",
                label="Exact server role name",
                key="music_dj_role_name",
                default=str(settings.get("music_dj_role_name", "dj")),
                max_length=100,
                validator=_validate,
            )
        )

    async def _on_edit_default_volume(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)

        def _validate(value: str) -> str | None:
            if not is_digits(value) or not (0 <= int(value) <= 100):
                return "Volume must be a whole number between 0 and 100."
            return None

        await interaction.response.send_modal(
            SingleFieldModal(
                self,
                title="Default Volume",
                label="Percent (0-100)",
                key="music_default_volume",
                default=str(settings.get("music_default_volume", 50)),
                max_length=3,
                validator=_validate,
                transform=int,
            )
        )

    async def _on_toggle_dm_on_mod_action(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        update_guild_settings(
            self.bot.storage_path, self.guild_id, {"dm_on_mod_action": not settings.get("dm_on_mod_action", True)}
        )
        await self.refresh(interaction)

    async def _on_edit_starboard_emoji(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)

        def _validate(value: str) -> str | None:
            if not value or len(value) > 64 or any(ch.isspace() for ch in value):
                return "Give a single emoji (a standard one like ⭐, or a custom one as `<:name:id>`)."
            return None

        await interaction.response.send_modal(
            SingleFieldModal(
                self,
                title="Starboard Emoji",
                label="Emoji that counts toward the starboard",
                key="starboard_emoji",
                default=str(settings.get("starboard_emoji") or "⭐"),
                max_length=64,
                validator=_validate,
            )
        )

    async def _on_toggle_selfstar(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        update_guild_settings(
            self.bot.storage_path, self.guild_id, {"starboard_allow_selfstar": not settings.get("starboard_allow_selfstar", True)}
        )
        await self.refresh(interaction)

    async def _on_toggle_starboard_nsfw(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        update_guild_settings(
            self.bot.storage_path, self.guild_id, {"starboard_ignore_nsfw": not settings.get("starboard_ignore_nsfw", False)}
        )
        await self.refresh(interaction)

    async def _on_toggle_starboard_private(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)
        update_guild_settings(
            self.bot.storage_path, self.guild_id, {"starboard_include_private": not settings.get("starboard_include_private", False)}
        )
        await self.refresh(interaction)

    async def _on_edit_welcome_delete_after(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)

        def _validate(value: str) -> str | None:
            if not is_digits(value) or not (0 <= int(value) <= 3600):
                return "Give a whole number of seconds between 0 and 3600 (0 keeps messages forever)."
            return None

        await interaction.response.send_modal(
            SingleFieldModal(
                self,
                title="Auto-Delete Greetings",
                label="Delete after N seconds (0 = keep)",
                key="welcome_delete_after",
                default=str(settings.get("welcome_delete_after", 0) or 0),
                max_length=4,
                validator=_validate,
                transform=int,
            )
        )

    async def _on_edit_embed_color(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)

        def _validate(value: str) -> str | None:
            if value and parse_hex_color(value) is None:
                return "Use a hex color like `#5865F2`, or leave the field empty for the default."
            return None

        def _transform(value: str) -> str:
            return f"#{value.lstrip('#').upper()}" if value else ""

        await interaction.response.send_modal(
            SingleFieldModal(
                self,
                title="Embed Color",
                label="Hex color, e.g. #5865F2 (empty = default)",
                key="embed_color",
                default=str(settings.get("embed_color") or ""),
                max_length=7,
                validator=_validate,
                transform=_transform,
                required=False,
            )
        )

    async def _on_edit_max_queue_length(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)

        def _validate(value: str) -> str | None:
            if not is_digits(value) or not (0 <= int(value) <= 100):
                return "Give a whole number between 0 and 100 (0 = the default cap of 100)."
            return None

        await interaction.response.send_modal(
            SingleFieldModal(
                self,
                title="Max Queue Length",
                label="Tracks allowed in the queue (0 = default)",
                key="music_max_queue_length",
                default=str(settings.get("music_max_queue_length", 0) or 0),
                max_length=3,
                validator=_validate,
                transform=int,
            )
        )

    async def _on_edit_max_track_minutes(self, interaction: discord.Interaction) -> None:
        settings = get_guild_settings(self.bot.storage_path, self.guild_id)

        def _validate(value: str) -> str | None:
            if not is_digits(value) or not (0 <= int(value) <= 180):
                return "Give a whole number of minutes between 0 and 180 (0 = the default cap of 3 hours)."
            return None

        await interaction.response.send_modal(
            SingleFieldModal(
                self,
                title="Max Track Length",
                label="Longest allowed track in minutes (0 = default)",
                key="music_max_track_minutes",
                default=str(settings.get("music_max_track_minutes", 0) or 0),
                max_length=3,
                validator=_validate,
                transform=int,
            )
        )

    # ---------- embed ----------

    @staticmethod
    def _on_off(enabled: bool, detail: str | None = None) -> str:
        if enabled:
            return f"🟢 On — {detail}" if detail else "🟢 On"
        return "⚫ Off"

    def _module_state(self, settings: dict, module: str, configured: bool, detail: str | None = None) -> str:
        """On or off as the bot itself will treat the module: a channel being
        set is not enough when the module's switch (on the website) is off."""
        if configured and not enabled_in(settings, module):
            return "⚫ Off (switched off on the website). Pick the channel again to turn it back on."
        return self._on_off(configured, detail)

    def _build_embed(self, settings: dict) -> discord.Embed:
        if self._confirming_reset:
            return self.bot.embeds.warning_embed(
                "Reset To Defaults?",
                "This will erase every setting for this server and restore the defaults. This cannot be undone.",
            )

        label, emoji, blurb = next(
            (label, emoji, blurb) for value, label, emoji, blurb in CATEGORIES if value == self.category
        )
        embed = self.bot.embeds.create(title=f"{emoji} Server Settings — {label}", color=self.bot.embeds.default_color)
        embed.description = blurb
        if self._notice:
            embed.description = f"{self._notice}\n\n{blurb}"
            self._notice = None
        website = site_link(self.bot, "website", f"/app/{self.guild_id}/settings")
        if website and self.category != "modules":
            embed.description += f"\n🌐 Prefer a browser? Every setting here is also on the {website}, with previews and a change history."
        embed.set_footer(text="Changes save instantly • Only you can see this panel")

        if self.category == "general":
            embed.add_field(name="Respond To Other Bots", value=self._on_off(bool(settings.get("listen_to_bots"))), inline=True)
            embed_color = str(settings.get("embed_color") or "")
            embed.add_field(name="Embed Color", value=f"`{embed_color.upper()}`" if embed_color else "Default", inline=True)
            bot_channels = settings.get("bot_channels") or []
            embed.add_field(
                name="Bot Channels",
                value=_format_channels(bot_channels) if bot_channels else "All channels",
                inline=False,
            )
        elif self.category == "commands":
            blocked = sorted(settings.get("blocked_commands") or [])
            value = _format_commands(blocked)
            while len(value) > 1024 and blocked:
                blocked.pop()
                value = _format_commands(blocked) + " …"
            embed.add_field(name=f"Disabled Commands ({len(settings.get('blocked_commands') or [])})", value=value, inline=False)
            embed.add_field(
                name="Who Can Use A Command",
                value="Disabling a command here turns it off for everyone. To choose which roles, members or channels may use one, "
                      f"open **Server Settings > Integrations > {self.bot.user.name if self.bot.user else 'this bot'}** in Discord.",
                inline=False,
            )
        elif self.category == "logging":
            logging_enabled = bool(settings.get("logging_enabled")) and bool(settings.get("logging_channel_id"))
            detail = f"<#{int(settings['logging_channel_id'])}>" if logging_enabled else None
            embed.add_field(name="Activity Logging", value=self._on_off(logging_enabled, detail), inline=False)
            embed.add_field(name="Ignored Channels", value=_format_channels(settings.get("ignored_log_channels") or []), inline=True)
            embed.add_field(name="Ignored Users", value=_format_users(settings.get("ignored_users") or []), inline=True)
        elif self.category == "moderation":
            embed.add_field(name="Sticky Roles", value=self._on_off(bool(settings.get("sticky_roles"))), inline=True)
            embed.add_field(name="Auto Roles", value="Moved to Automations: `/automation list`, or `/automation new` with \"Give new members a role\".", inline=False)
            threshold = int(settings.get("warn_threshold", 0) or 0)
            if threshold > 0:
                escalation = f"After **{threshold}** warning(s): **{settings.get('warn_action', 'none')}**" + (
                    f" ({settings.get('warn_mute_duration', '1h')})" if settings.get("warn_action") == "mute" else ""
                )
                if int(settings.get("warn_window_days", 0) or 0) > 0:
                    escalation += f"\nOnly counting warnings from the last **{settings.get('warn_window_days')}** day(s)"
            else:
                escalation = "⚫ Off — no automatic action on warnings"
            embed.add_field(name="Warning Escalation", value=escalation, inline=False)
        elif self.category == "modlog":
            mod_log_enabled = bool(settings.get("mod_log_enabled")) and bool(settings.get("mod_log_channel_id"))
            detail = f"<#{int(settings['mod_log_channel_id'])}>" if mod_log_enabled else None
            embed.add_field(name="Moderation Log", value=self._on_off(mod_log_enabled, detail), inline=False)
            enabled_events = settings.get("mod_log_events")
            enabled_set = (
                {str(v).lower() for v in enabled_events} if isinstance(enabled_events, list) else set(MOD_LOG_EVENT_KINDS)
            )
            logged = [MOD_LOG_EVENT_LABELS[kind][0] for kind in MOD_LOG_EVENT_KINDS if kind in enabled_set]
            embed.add_field(name="Logged Actions", value=", ".join(logged) if logged else "None", inline=True)
            embed.add_field(name="DM Members On Action", value=self._on_off(bool(settings.get("dm_on_mod_action", True))), inline=True)
        elif self.category == "welcome":
            welcome_ids = settings.get("welcome_channel_ids") or []
            embed.add_field(
                name="Welcome Channel",
                value=self._module_state(settings, "welcome", bool(welcome_ids), _format_channels(welcome_ids) if welcome_ids else None),
                inline=True,
            )
            leave_ids = settings.get("leave_channel_ids") or []
            leave_where = leave_ids or welcome_ids
            leave_detail = (_format_channels(leave_ids) if leave_ids else "same channel as welcome") if leave_where else None
            if leave_where and settings.get("leave_enabled"):
                leave_state = self._on_off(True, leave_detail)
            elif leave_where:
                leave_state = "⚫ Off. Edit the leave message or pick a leave channel to turn them on."
            else:
                leave_state = self._on_off(False)
            embed.add_field(name="Leave Messages", value=leave_state, inline=True)
            delete_after = int(settings.get("welcome_delete_after", 0) or 0)
            embed.add_field(
                name="Auto-Delete",
                value=f"After {delete_after} second(s)" if delete_after else "⚫ Off",
                inline=True,
            )
            embed.add_field(name="Join Message", value=settings.get("join_message") or "*(not set)*", inline=False)
            embed.add_field(name="Leave Message", value=settings.get("leave_message") or "*(not set)*", inline=False)
        elif self.category == "starboard":
            channel_id = settings.get("starboard_channel_id")
            detail = f"<#{int(channel_id)}>" if channel_id else None
            star_emoji = str(settings.get("starboard_emoji") or "⭐")
            embed.add_field(name="Starboard", value=self._module_state(settings, "starboard", bool(channel_id), detail), inline=False)
            embed.add_field(
                name="Star Threshold",
                value=f"Messages need **{settings.get('starboard_threshold', 3)}** {star_emoji} reaction(s) to be posted.",
                inline=False,
            )
            embed.add_field(name="Emoji", value=star_emoji, inline=True)
            embed.add_field(
                name="Self-Stars",
                value="Count" if settings.get("starboard_allow_selfstar", True) else "Ignored",
                inline=True,
            )
            embed.add_field(
                name="NSFW Channels",
                value="Ignored" if settings.get("starboard_ignore_nsfw", False) else "Included",
                inline=True,
            )
            embed.add_field(
                name="Private Channels",
                value="Included" if settings.get("starboard_include_private", False) else "Ignored",
                inline=True,
            )
        elif self.category == "music":
            embed.add_field(name="DJ Mode", value=self._on_off(bool(settings.get("music_dj_enabled"))), inline=True)
            embed.add_field(name="DJ Role Name", value=f"`{settings.get('music_dj_role_name', 'dj')}`", inline=True)
            djadmin_id = settings.get("music_djadmin_role_id")
            embed.add_field(name="DJ Admin Role", value=f"<@&{int(djadmin_id)}>" if djadmin_id else "None", inline=True)
            embed.add_field(name="Default Volume", value=f"{settings.get('music_default_volume', 50)}%", inline=True)
            max_queue = int(settings.get("music_max_queue_length", 0) or 0)
            embed.add_field(name="Max Queue", value=f"{max_queue} track(s)" if max_queue else "Default (100)", inline=True)
            max_minutes = int(settings.get("music_max_track_minutes", 0) or 0)
            embed.add_field(
                name="Max Track Length", value=f"{max_minutes} minute(s)" if max_minutes else "Default (3h)", inline=True
            )
            embed.add_field(
                name="Autoplay",
                value="On: similar tracks keep playing when the queue runs out" if settings.get("music_autoplay") else "Off",
                inline=True,
            )
            embed.add_field(
                name="Livestreams",
                value="Allowed: they play until someone skips them" if settings.get("music_allow_live", True) else "Not allowed",
                inline=True,
            )
        elif self.category == "modules":
            embed.description += "\n" + "\n".join(self._module_line(settings, *entry) for entry in MORE_MODULES)

        return embed

    def _module_line(self, settings: dict, module: str, emoji: str, in_discord: str | None, path: str) -> str:
        state = "🟢 On" if enabled_in(settings, module) else "⚫ Off"
        website = site_link(self.bot, "website", f"/app/{self.guild_id}{path}")
        if in_discord:
            where = in_discord + (f" More on the {website}." if website else "")
        else:
            where = f"Set up on the {website}." if website else "Set up on the website."
        return f"{emoji} **{MODULES[module][1]}**: {state}. {where}"


class Settings(commands.Cog):
    """Server settings: a single interactive dashboard rather than a list of
    separate slash commands admins have to already know the names of."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        # A kicked-and-reinvited guild must keep its existing config, so only
        # seed defaults for guilds we've truly never stored. A known guild is
        # greeted again only if the bot really just joined, which rules out a
        # join event replayed after an outage.
        if bans.server_ban(self.bot.storage_path, guild.id, getattr(guild, "owner_id", None)):
            return  # banned: the Bans cog leaves at once, with no greeting first
        if guild_settings_exists(self.bot.storage_path, guild.id):
            if not self._just_joined(guild):
                return
        else:
            create_guild_settings(self.bot.storage_path, guild.id)
        await self._introduce(guild)

    @staticmethod
    def _just_joined(guild: discord.Guild) -> bool:
        joined_at = guild.me.joined_at if guild.me else None
        return joined_at is not None and (discord.utils.utcnow() - joined_at).total_seconds() < JOIN_GREETING_WINDOW

    async def _introduce(self, guild: discord.Guild) -> None:
        """Tell whoever added the bot where setup lives: a DM to them, or a
        message in the server's main channel when the DM can't be delivered.
        Best-effort: nobody to DM and nowhere to post means no message."""
        title = f"👋 Hi, I'm {self.bot.user.name}"
        inviter = await self._find_inviter(guild)
        if inviter is not None:
            try:
                await inviter.send(embed=self.bot.embeds.info_embed(title, self._intro_text(guild, dm=True)))
                return
            except discord.HTTPException:
                pass
        channel = self._main_channel(guild)
        if channel is None:
            return
        try:
            await channel.send(embed=self.bot.embeds.info_embed(title, self._intro_text(guild, dm=False)))
        except discord.HTTPException:
            pass

    def _intro_text(self, guild: discord.Guild, *, dm: bool) -> str:
        thanks = f"Thanks for adding me to **{guild.name}**!" if dm else "Thanks for adding me!"
        start = site_link(self.bot, "getting started page", f"/app/{guild.id}/start")
        if not start:
            return f"{thanks} Admins can set up the basics with `/settings`, and `/help` lists what I can do."
        website = site_link(self.bot, "website", f"/app/{guild.id}")
        return (
            f"{thanks} The server's {start} walks admins through setting me up. "
            f"`/settings` covers the basics in Discord and says where everything else is set up; "
            f"automations, forms, automod and appeals are built on the website. `/help` lists what I can do.\n"
            f"The {website} also has a web music player and playlists for everyone."
        )

    async def _find_inviter(self, guild: discord.Guild) -> discord.abc.User | None:
        """Who added the bot, read from the audit log. None when the bot can't
        see the log or its own entry isn't there."""
        me = guild.me
        if me is None or not me.guild_permissions.view_audit_log:
            return None
        # The entry can land a moment after the join event, so look twice.
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(INVITER_LOOKUP_RETRY)
            try:
                async for entry in guild.audit_logs(limit=10, action=discord.AuditLogAction.bot_add):
                    if entry.target is not None and entry.target.id == me.id:
                        return entry.user
            except discord.HTTPException:
                return None
        return None

    @staticmethod
    def _main_channel(guild: discord.Guild) -> discord.TextChannel | None:
        """The system channel, else #general, else the topmost text channel,
        skipping any the bot can't post embeds in."""
        me = guild.me
        if me is None:
            return None

        def usable(channel: discord.TextChannel | None) -> bool:
            if channel is None:
                return False
            perms = channel.permissions_for(me)
            return perms.view_channel and perms.send_messages and perms.embed_links

        if usable(guild.system_channel):
            return guild.system_channel
        channels = [c for c in sorted(guild.text_channels, key=lambda c: (c.position, c.id)) if usable(c)]
        return next((c for c in channels if c.name.lower() == "general"), channels[0] if channels else None)

    @app_commands.command(name="settings", description="Open the interactive server settings dashboard.")
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def settings_dashboard(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await self.bot.embeds.error_interaction(
                interaction, "Server Only", "This command can only be used in a server.", ephemeral=True
            )
            return

        view = SettingsDashboardView(self.bot, interaction.guild.id, interaction.user.id)
        settings = get_guild_settings(self.bot.storage_path, interaction.guild.id)
        view._rebuild_items(settings)
        embed = view._build_embed(settings)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        view.message = await interaction.original_response()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Settings(bot))
