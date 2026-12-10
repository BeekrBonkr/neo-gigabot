from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

import discord
from discord.ext import commands

from utils import health
from utils import ratelimits
from utils.automations import hooks
from utils.numbers import is_digits
from utils import tempvoice as store
from utils.modules import enabled_in
from utils.settings import get_guild_settings

LOGGER = logging.getLogger(__name__)
MAX_NAME_LENGTH = 100
TOLD_GAP = 600  # seconds between "can't make a room" notes to the same person
DEFAULT_GRACE = 120
ROOM_COLOR = 0x5865F2
# What the room's owner gets on their own room (and, with Manage Permissions, can pass on only
# what they have themselves: Discord checks that).
OWNER_PERMS = dict(manage_channels=True, manage_roles=True, move_members=True, connect=True, view_channel=True)


def grace_seconds(settings: dict[str, Any]) -> int:
    try:
        return max(0, min(3600, int(settings.get("tempvoice_grace_seconds", DEFAULT_GRACE))))
    except (TypeError, ValueError):
        return DEFAULT_GRACE


def _role_targets(channel: discord.VoiceChannel) -> list[Any]:
    """@everyone and every role with its own overwrite on the room: what Lock and Hide switch."""
    roles = [target for target in channel.overwrites if isinstance(target, discord.Role)]
    if channel.guild.default_role not in roles:
        roles.append(channel.guild.default_role)
    return roles


def room_state(channel: discord.VoiceChannel) -> dict[str, bool]:
    """Locked or hidden when every role the room has (and @everyone) is closed, not only @everyone:
    a room made under a hub open to one role only isn't locked yet (audit 5, UX-103)."""
    roles = _role_targets(channel)
    return {"locked": all(channel.overwrites_for(role).connect is False for role in roles),
            "hidden": all(channel.overwrites_for(role).view_channel is False for role in roles)}


def room_embed(channel: discord.VoiceChannel, owner_id: int, grace: int) -> discord.Embed:
    state = room_state(channel)
    limit = getattr(channel, "user_limit", 0) or 0
    embed = discord.Embed(title=f"🔊 {channel.name}", color=ROOM_COLOR, description=(
        f"This room belongs to <@{owner_id}>. The buttons below are for the owner (and the server's staff).\n\n"
        "**You can also** rename the room and change who may join or see it in Discord itself: right-click the room "
        "(long-press on a phone) → **Edit Channel**.\n\n"
        f"The room is deleted {('when it has been empty for ' + _span(grace)) if grace else 'as soon as it is empty'}. "
        f"If the owner leaves and others stay, the owner has {_span(grace) if grace else 'no time'} to come back before the room passes to someone still in it."))
    embed.add_field(name="Locked", value="Yes, nobody new can join" if state["locked"] else "No", inline=True)
    embed.add_field(name="Hidden", value="Yes" if state["hidden"] else "No", inline=True)
    embed.add_field(name="Member limit", value=str(limit) if limit else "None", inline=True)
    embed.set_footer(text="Discord allows 2 renames per room every 10 minutes.")
    return embed


def _span(seconds: int) -> str:
    if seconds % 60 == 0 and seconds >= 60:
        minutes = seconds // 60
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    return f"{seconds} second{'s' if seconds != 1 else ''}"


def room_view(channel_id: int, state: dict[str, bool] | None = None) -> discord.ui.View:
    state = state or {"locked": False, "hidden": False}
    view = discord.ui.View(timeout=None)
    view.add_item(RoomButton(channel_id, "lock", "Unlock" if state["locked"] else "Lock", "🔓" if state["locked"] else "🔒"))
    view.add_item(RoomButton(channel_id, "hide", "Show" if state["hidden"] else "Hide", "👁️" if state["hidden"] else "🙈"))
    view.add_item(RoomButton(channel_id, "limit", "Member limit", "👥"))
    view.add_item(RoomButton(channel_id, "rename", "Rename", "✏️"))
    view.add_item(RoomButton(channel_id, "give", "Give to someone", "🤝"))
    return view


class RoomButton(discord.ui.DynamicItem[discord.ui.Button], template=r"tvroom:(?P<action>lock|hide|limit|rename|give):(?P<channel_id>\d+)"):
    """A button on a room's info message. It carries the room's ID, so it keeps working after a restart."""

    def __init__(self, channel_id: int, action: str, label: str = "", emoji: str | None = None) -> None:
        super().__init__(discord.ui.Button(label=label or action.capitalize(), emoji=emoji, style=discord.ButtonStyle.secondary,
                                           custom_id=f"tvroom:{action}:{channel_id}"))
        self.channel_id, self.action = channel_id, action

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]) -> "RoomButton":
        return cls(int(match["channel_id"]), match["action"], item.label or "", None)

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("TempVoice")
        if cog is not None:
            await cog.button(interaction, self.channel_id, self.action)


class LimitModal(discord.ui.Modal, title="Member limit"):
    limit = discord.ui.TextInput(label="How many people may be in the room (0 for no limit)", max_length=2, placeholder="0")

    def __init__(self, cog: "TempVoice", channel_id: int, current: int) -> None:
        super().__init__()
        self.cog, self.channel_id = cog, channel_id
        self.limit.default = str(current)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = str(self.limit.value).strip()
        if not raw.isdigit() or int(raw) > 99:
            await interaction.response.send_message("Enter a whole number from 0 to 99.", ephemeral=True)
            return
        await self.cog.apply(interaction, self.channel_id, "limit", int(raw))


class RenameModal(discord.ui.Modal, title="Rename the room"):
    name = discord.ui.TextInput(label="New name", max_length=MAX_NAME_LENGTH)

    def __init__(self, cog: "TempVoice", channel_id: int, current: str) -> None:
        super().__init__()
        self.cog, self.channel_id = cog, channel_id
        self.name.default = current

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.apply(interaction, self.channel_id, "rename", str(self.name.value).strip())


class GiveView(discord.ui.View):
    def __init__(self, cog: "TempVoice", channel: discord.VoiceChannel, owner_id: int) -> None:
        super().__init__(timeout=120)
        self.cog, self.channel_id = cog, channel.id
        people = [m for m in channel.members if not m.bot and m.id != owner_id][:25]
        if people:
            pick = discord.ui.Select(placeholder="Who gets the room?", options=[discord.SelectOption(label=m.display_name[:100], value=str(m.id)) for m in people])
            pick.callback = self.picked
            self.pick = pick
            self.add_item(pick)

    async def picked(self, interaction: discord.Interaction) -> None:
        await self.cog.apply(interaction, self.channel_id, "give", int(self.pick.values[0]))


def channel_name(template: str, member: discord.Member) -> str:
    name = (template or "{name}'s channel").replace("{name}", member.display_name).replace("{user}", member.name).strip()
    return (name or f"{member.display_name}'s channel")[:MAX_NAME_LENGTH]


class TempVoice(commands.Cog):
    """Join-to-create voice channels: joining the server's "create a channel"
    room gives the member their own voice channel, which is deleted once it is
    empty. The owner can rename it, set its limit and move people in Discord."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._swept = False
        self._told: dict[tuple[int, int], float] = {}
        self._deleting: dict[int, asyncio.Task] = {}   # room id -> deletes it once the grace period is over
        self._handing: dict[int, asyncio.Task] = {}    # room id -> passes it on if its owner hasn't come back

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(RoomButton)

    async def cog_unload(self) -> None:
        for task in [*self._deleting.values(), *self._handing.values()]:
            task.cancel()

    def _hub_id(self, guild_id: int) -> int | None:
        settings = get_guild_settings(self.bot.storage_path, guild_id)
        raw = str(settings.get("tempvoice_hub_channel_id") or "") if enabled_in(settings, "tempvoice") else ""
        return int(raw) if is_digits(raw) else None

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Channels that emptied while the bot was down would otherwise stay forever."""
        if self._swept:
            return
        self._swept = True
        for entry in store.all_channels(self.bot.storage_path):
            guild = self.bot.get_guild(entry["guild_id"])
            if guild is None:
                continue  # not delivered yet (an outage), or gone: on_guild_remove forgets a server's rooms (audit 5, F-238)
            channel = guild.get_channel(entry["channel_id"])
            if channel is None:
                store.remove(self.bot.storage_path, entry["channel_id"])
            elif not [m for m in channel.members if not m.bot]:  # people only, as while running (audit 5, F-237)
                await self._delete(channel)
            elif not any(m.id == int(entry["owner_id"]) for m in channel.members):
                # the owner left before the restart: the hand-on timer was only in memory, so start it again
                grace = grace_seconds(get_guild_settings(self.bot.storage_path, guild.id))
                if grace:
                    self._schedule(self._handing, channel.id, self._hand_on_later(channel, int(entry["owner_id"]), grace))
                else:
                    await self._hand_on_later(channel, int(entry["owner_id"]), 0)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        store.remove_guild(self.bot.storage_path, guild.id)

    async def _delete(self, channel: discord.abc.GuildChannel, *, announce: bool = True) -> None:
        """Delete an empty room. `announce`: run the "After a room is removed" spot
        (not for a room whose "made" spot never ran)."""
        hooks.bot_channel(getattr(getattr(channel, "guild", None), "id", 0), channel_id=channel.id)
        try:
            await channel.delete(reason="Temporary voice channel is empty")
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            LOGGER.warning("Could not delete temporary voice channel %s: %s", channel.id, exc)
            return  # keep the record so it is tried again
        store.remove(self.bot.storage_path, channel.id)
        if announce:
            hooks.after(self.bot, getattr(channel, "guild", None), "tempvoice", "removed", channel=channel)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        if before.channel == after.channel:
            return
        try:
            joined = after.channel
            if joined is not None and store.get(self.bot.storage_path, joined.id) is not None:
                self._cancel(self._deleting, joined.id)  # someone came back in time
                entry = store.get(self.bot.storage_path, joined.id)
                if entry and int(entry["owner_id"]) == member.id:
                    self._cancel(self._handing, joined.id)
            left = before.channel
            entry = store.get(self.bot.storage_path, left.id) if left is not None else None
            if entry is not None:
                grace = grace_seconds(get_guild_settings(self.bot.storage_path, member.guild.id))
                if not [m for m in left.members if not m.bot]:
                    self._cancel(self._handing, left.id)
                    if grace:
                        self._schedule(self._deleting, left.id, self._delete_later(left, grace))
                    else:
                        await self._delete(left)
                elif int(entry["owner_id"]) == member.id:
                    self._schedule(self._handing, left.id, self._hand_on_later(left, member.id, grace))
            if joined is not None and not member.bot and joined.id == self._hub_id(member.guild.id):
                await self.create_for(member, joined)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Temporary voice handling failed in guild %s", member.guild.id)

    # ---------- grace periods ----------

    @staticmethod
    def _cancel(tasks: dict[int, asyncio.Task], channel_id: int) -> None:
        task = tasks.pop(channel_id, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _schedule(self, tasks: dict[int, asyncio.Task], channel_id: int, work) -> None:
        self._cancel(tasks, channel_id)
        tasks[channel_id] = asyncio.get_running_loop().create_task(work)

    async def _delete_later(self, channel: discord.VoiceChannel, grace: int) -> None:
        try:
            await asyncio.sleep(grace)
            self._deleting.pop(channel.id, None)
            if not [m for m in channel.members if not m.bot] and store.get(self.bot.storage_path, channel.id) is not None:
                await self._delete(channel)
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            LOGGER.exception("Could not remove an empty temporary voice channel in guild %s", channel.guild.id)

    async def _hand_on_later(self, channel: discord.VoiceChannel, owner_id: int, grace: int) -> None:
        try:
            if grace:
                await asyncio.sleep(grace)
            self._handing.pop(channel.id, None)
            entry = store.get(self.bot.storage_path, channel.id)
            if entry is None or int(entry["owner_id"]) != owner_id or any(m.id == owner_id for m in channel.members):
                return  # deleted, already handed on, or the owner is back
            heir = next((m for m in channel.members if not m.bot), None)
            if heir is not None:
                await self.transfer(channel, owner_id, heir, reason="the owner left")
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            LOGGER.exception("Could not hand on a temporary voice channel in guild %s", channel.guild.id)

    async def transfer(self, channel: discord.VoiceChannel, old_id: int, new: discord.Member, *, reason: str) -> None:
        """Make `new` the room's owner: the owner's permissions move with it."""
        old = channel.guild.get_member(old_id)
        overwrites = dict(channel.overwrites)
        if old is not None:
            overwrites.pop(old, None)
        overwrites[new] = discord.PermissionOverwrite(**OWNER_PERMS)
        why = f"Temporary voice channel handed to {new} ({new.id}): {reason}"
        try:
            await channel.edit(overwrites=overwrites, reason=why)
        except discord.Forbidden:
            # as when the room was made: without the right to pass on Manage Permissions, hand it on without that one (audit 5, F-239)
            overwrites[new].update(manage_roles=None)
            await channel.edit(overwrites=overwrites, reason=why)
        store.set_owner(self.bot.storage_path, channel.id, new.id)
        try:
            await channel.send(f"{new.mention} this room is yours now ({reason}). The buttons on the room's message work for you.",
                               allowed_mentions=discord.AllowedMentions(users=[new], roles=False, everyone=False))
        except (discord.HTTPException, AttributeError):
            pass
        await self.refresh_info(channel)

    # ---------- the info message and its buttons ----------

    async def post_info(self, channel: discord.VoiceChannel, member: discord.Member) -> None:
        grace = grace_seconds(get_guild_settings(self.bot.storage_path, member.guild.id))
        try:
            message = await channel.send(member.mention, embed=room_embed(channel, member.id, grace), view=room_view(channel.id, room_state(channel)),
                                         allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False))
        except (discord.HTTPException, AttributeError) as exc:
            LOGGER.info("Could not post a temporary voice channel's info in guild %s: %s", member.guild.id, exc)
            return
        store.set_info_message(self.bot.storage_path, channel.id, message.id)

    async def refresh_info(self, channel: discord.VoiceChannel) -> None:
        entry = store.get(self.bot.storage_path, channel.id)
        if not entry or not entry.get("info_message_id"):
            return
        grace = grace_seconds(get_guild_settings(self.bot.storage_path, channel.guild.id))
        try:
            await channel.get_partial_message(int(entry["info_message_id"])).edit(
                embed=room_embed(channel, int(entry["owner_id"]), grace), view=room_view(channel.id, room_state(channel)))
        except (discord.HTTPException, AttributeError) as exc:
            LOGGER.info("Could not update a temporary voice channel's info in guild %s: %s", channel.guild.id, exc)

    def _may_manage(self, member: Any, entry: dict[str, Any]) -> bool:
        if int(entry["owner_id"]) == member.id:
            return True
        perms = getattr(member, "guild_permissions", None)
        return bool(perms and (perms.manage_channels or perms.administrator))

    async def button(self, interaction: discord.Interaction, channel_id: int, action: str) -> None:
        guild = interaction.guild
        channel = guild.get_channel(channel_id) if guild else None
        entry = store.get(self.bot.storage_path, channel_id) if channel else None
        if channel is None or entry is None:
            await interaction.response.send_message("This room is gone.", ephemeral=True)
            return
        if not self._may_manage(interaction.user, entry):
            await interaction.response.send_message(f"Only <@{entry['owner_id']}>, who owns this room, can use these buttons.", ephemeral=True,
                                                    allowed_mentions=discord.AllowedMentions.none())
            return
        if action == "limit":
            await interaction.response.send_modal(LimitModal(self, channel_id, getattr(channel, "user_limit", 0) or 0))
        elif action == "rename":
            await interaction.response.send_modal(RenameModal(self, channel_id, channel.name))
        elif action == "give":
            view = GiveView(self, channel, int(entry["owner_id"]))
            if not view.children:
                await interaction.response.send_message("Nobody else is in the room to give it to.", ephemeral=True)
            else:
                await interaction.response.send_message("Pick who gets the room:", view=view, ephemeral=True)
        else:
            await self.apply(interaction, channel_id, action, None)

    async def apply(self, interaction: discord.Interaction, channel_id: int, action: str, value: Any) -> None:
        """Carry out a room button (or its modal). Answers the interaction."""
        guild = interaction.guild
        channel = guild.get_channel(channel_id) if guild else None
        entry = store.get(self.bot.storage_path, channel_id) if channel else None
        if channel is None or entry is None or not self._may_manage(interaction.user, entry):
            await interaction.response.send_message("You can't change this room.", ephemeral=True)
            return
        who = f"{interaction.user} ({interaction.user.id})"
        if action in ("lock", "hide", "limit") or (action == "rename" and value):
            await interaction.response.defer(ephemeral=True)  # an edit can wait out a short rate limit past the 3-second window
        try:
            if action in ("lock", "hide"):
                key = "connect" if action == "lock" else "view_channel"
                closing = not room_state(channel)["locked" if action == "lock" else "hidden"]  # as the info message reads it (UX-103)
                hub = guild.get_channel(self._hub_id(guild.id) or 0)
                overwrites = dict(channel.overwrites)
                for role in _role_targets(channel):
                    current = overwrites.get(role, discord.PermissionOverwrite())
                    if closing:
                        setattr(current, key, False)
                    else:  # back to what the hub allows
                        setattr(current, key, getattr(hub.overwrites_for(role), key) if hub is not None else None)
                    overwrites[role] = current
                await channel.edit(overwrites=overwrites, reason=f"Temporary voice: {'locked' if action == 'lock' else 'hidden'}"
                                   f"{'' if closing else ' undone'} by {who}")
                done = {("lock", True): "Locked: nobody new can join (people already in stay).", ("lock", False): "Unlocked.",
                        ("hide", True): "Hidden from everyone who isn't in it.", ("hide", False): "Visible again."}[(action, closing)]
            elif action == "limit":
                await channel.edit(user_limit=int(value), reason=f"Temporary voice: limit set by {who}")
                done = f"Member limit set to {value}." if value else "No member limit now."
            elif action == "rename":
                if not value:
                    await interaction.response.send_message("The name can't be empty.", ephemeral=True)
                    return
                await channel.edit(name=str(value)[:MAX_NAME_LENGTH], reason=f"Temporary voice: renamed by {who}")
                done = f"Renamed to **{discord.utils.escape_markdown(str(value)[:MAX_NAME_LENGTH])}**."
            elif action == "give":
                heir = guild.get_member(int(value))
                if heir is None or heir not in channel.members:
                    await interaction.response.send_message("They're not in the room any more.", ephemeral=True)
                    return
                await interaction.response.defer(ephemeral=True)
                await self.transfer(channel, int(entry["owner_id"]), heir, reason=f"given by {interaction.user.display_name}")
                await interaction.followup.send(f"{heir.display_name} owns the room now.", ephemeral=True)
                return
            else:
                return
        except discord.RateLimited as exc:
            await self._answer(interaction, f"Discord is limiting changes to this room (renames: 2 per 10 minutes). Try again {ratelimits.when_text(ratelimits.retry_after(exc))}.")
            return
        except discord.Forbidden:
            await self._answer(interaction, "I'm missing a permission to change this room (Manage Channels or Manage Permissions).")
            return
        except discord.HTTPException as exc:
            await self._answer(interaction, f"Discord refused: {exc.text or exc}"[:300])
            return
        await self._answer(interaction, done)
        await self.refresh_info(channel)

    @staticmethod
    async def _answer(interaction: discord.Interaction, text: str) -> None:
        """Answer once: through the follow-up when the response was already used (a defer) (audit 5, F-239)."""
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    async def create_for(self, member: discord.Member, hub: discord.VoiceChannel) -> None:
        guild = member.guild
        # Someone who already has a channel is sent back to it instead of getting a second one.
        for channel_id in store.for_owner(self.bot.storage_path, guild.id, member.id):
            existing = guild.get_channel(channel_id)
            if existing is not None:
                await self._move(member, existing)
                return
            store.remove(self.bot.storage_path, channel_id)
        if not await hooks.gate(self.bot, guild, "tempvoice", member=member, channel=hub):
            return  # the server's "Only make a room if" said no; they stay in the hub
        settings = get_guild_settings(self.bot.storage_path, guild.id)
        # Start from the hub's own permissions. A channel created with overwrites of its own does
        # not take its category's, so without this a channel made under a staff-only or
        # verified-only hub would be open to everyone.
        overwrites = dict(getattr(hub, "overwrites", None) or {})
        overwrites[member] = discord.PermissionOverwrite(**OWNER_PERMS)
        overwrites[guild.me] = discord.PermissionOverwrite(manage_channels=True, manage_roles=True, move_members=True, connect=True, view_channel=True,
                                                          send_messages=True, embed_links=True)
        name = channel_name(str(settings.get("tempvoice_name") or ""), member)
        hooks.bot_channel(guild.id, name=name)  # automations count it as the bot's own (audit 3 F-147)
        try:
            try:
                channel = await guild.create_voice_channel(
                    name, category=hub.category, overwrites=overwrites,
                    user_limit=int(settings.get("tempvoice_user_limit", 0) or 0), reason=f"Temporary voice channel for {member} ({member.id})",
                )
            except discord.Forbidden:
                # Granting Manage Permissions in an overwrite needs more than Manage Channels (Administrator, or Manage
                # Roles the bot is allowed to pass on). Without it the room is still made, just without that one permission.
                for target in (member, guild.me):
                    overwrites[target].update(manage_roles=None)
                channel = await guild.create_voice_channel(
                    name, category=hub.category, overwrites=overwrites,
                    user_limit=int(settings.get("tempvoice_user_limit", 0) or 0), reason=f"Temporary voice channel for {member} ({member.id})",
                )
        except discord.RateLimited as exc:
            # Discord's channel-create limit for this server. discord.py raises this from its own bucket without asking
            # Discord again, and the bucket can outlast the real limit (a restart cleared it, 2026-12-06), so the time
            # said is an upper bound. Tell the person in the hub instead of leaving them sitting there (owner).
            LOGGER.warning("Temporary voice: Discord rate-limited channel creation in guild %s for %.0fs", guild.id, ratelimits.retry_after(exc))
            await self._tell_blocked(member, hub, ratelimits.retry_after(exc))
            return
        except discord.HTTPException as exc:
            LOGGER.warning("Could not create a temporary voice channel in guild %s: %s", guild.id, exc)
            if isinstance(exc, discord.Forbidden):
                health.refused(self.bot, guild, "tempvoice", "cant_create_room", hub.category or hub, needs=("view_channel", "manage_channels", "move_members"),
                               title="Temporary voice couldn't make a room")
            return
        store.add(self.bot.storage_path, channel.id, guild.id, member.id)
        if not await self._move(member, channel):
            await self._delete(channel, announce=False)  # they left before they could be moved: it was never really made
            return
        await self.post_info(channel, member)
        hooks.after(self.bot, guild, "tempvoice", member=member, channel=channel, values={"room.owner": discord.utils.escape_mentions(member.display_name)})

    async def _tell_blocked(self, member: discord.Member, hub: discord.VoiceChannel, seconds: float) -> None:
        """Tell someone in the hub that rooms can't be made right now, at most once every 10 minutes each:
        in the hub's own text chat, else by DM."""
        key = (member.guild.id, member.id)
        now = time.monotonic()
        if now - self._told.get(key, -TOLD_GAP) < TOLD_GAP:
            return
        self._told[key] = now
        text = (f"{member.mention} I can't make you a room right now: Discord is limiting how many channels I can create in this server. "
                f"Rooms should work again {ratelimits.when_text(seconds, upper=True)}.")
        mentions = discord.AllowedMentions(users=[member], roles=False, everyone=False)
        try:
            await hub.send(text, allowed_mentions=mentions, delete_after=120)
            return
        except (discord.HTTPException, AttributeError):
            pass
        try:
            await member.send(text.replace(member.mention + " ", "", 1) + f" (in **{discord.utils.escape_markdown(member.guild.name)}**)")
        except discord.HTTPException:
            pass

    async def _move(self, member: discord.Member, channel: discord.abc.GuildChannel) -> bool:
        try:
            await member.move_to(channel, reason="Temporary voice channel")
            return True
        except discord.HTTPException:
            return False


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TempVoice(bot))
