"""Keeps banned servers and people away from the bot (utils/bans.py).

- A banned server, or one owned by a banned person, is left at once: when the
  bot is added, when ownership moves to a banned person, at start-up, every few
  minutes as a safety net, and as soon as a ban is made. The server owner gets a
  DM with the reason first.
- Every interaction (slash commands, menus, buttons, forms, autocomplete) from a
  banned person, or in a banned server, is answered with a refusal before any
  cog sees it. That is done in one place, in front of discord.py's own handling
  of INTERACTION_CREATE, because buttons and forms never reach the command
  tree's check.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import discord
from discord.ext import commands, tasks

from utils import bans

LOGGER = logging.getLogger(__name__)
SWEEP_MINUTES = 5


def interaction_ids(data: dict[str, Any]) -> tuple[int | None, int | None]:
    """(user ID, guild ID) of a raw INTERACTION_CREATE payload."""
    user = (data.get("member") or {}).get("user") or data.get("user") or {}
    try:
        user_id = int(user["id"]) if user.get("id") else None
    except (TypeError, ValueError):
        user_id = None
    try:
        guild_id = int(data["guild_id"]) if data.get("guild_id") else None
    except (TypeError, ValueError):
        guild_id = None
    return user_id, guild_id


class Bans(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._original_parser = None
        self._leaving: set[int] = set()
        self._tasks: set[asyncio.Task] = set()  # a task with no reference can be collected mid-way

    def _start(self, coroutine: Any) -> asyncio.Task:
        """Run in the background, keeping a reference until it is done."""
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ---------- the interaction gate ----------

    async def cog_load(self) -> None:
        bans.ensure_table(self.bot.storage_path)
        parsers = getattr(self.bot._connection, "parsers", None)
        if isinstance(parsers, dict) and "INTERACTION_CREATE" in parsers:
            self._original_parser = parsers["INTERACTION_CREATE"]
            parsers["INTERACTION_CREATE"] = self._gated_interaction
        else:  # a discord.py that changed its internals: the tree check below still covers commands
            LOGGER.error("Could not put the ban check in front of interactions; only slash commands are checked")
        self.bot.add_check(self._prefix_check)
        self._sweep.start()

    async def cog_unload(self) -> None:
        parsers = getattr(self.bot._connection, "parsers", None)
        if self._original_parser is not None and isinstance(parsers, dict):
            parsers["INTERACTION_CREATE"] = self._original_parser
        self.bot.remove_check(self._prefix_check)
        self._sweep.cancel()

    def protected(self) -> set[int]:
        ids = {int(self.bot.config.owner_id)} if getattr(self.bot.config, "owner_id", None) else set()
        if self.bot.user is not None:
            ids.add(self.bot.user.id)
        return ids

    def refusal_for(self, user_id: int | None, guild_id: int | None) -> tuple[str, dict[str, Any]] | None:
        """Why this person may not use the bot here, or None. The owner always may."""
        if user_id is not None and user_id in self.protected():
            return None
        storage = self.bot.storage_path
        if user_id is not None and (found := bans.user_ban(storage, user_id)):
            return "user", found
        if guild_id is not None:
            guild = self.bot.get_guild(guild_id)
            if found := bans.server_ban(storage, guild_id, getattr(guild, "owner_id", None)):
                return "server", found
        return None

    def _gated_interaction(self, data: dict[str, Any]) -> None:
        try:
            user_id, guild_id = interaction_ids(data)
            refusal = self.refusal_for(user_id, guild_id)
        except Exception:  # noqa: BLE001 - never let the check stop the bot from answering anyone
            LOGGER.exception("Ban check failed; letting the interaction through")
            refusal = None
        if refusal is None:
            self._original_parser(data)
            return
        kind, found = refusal
        if guild_id is not None and kind == "server" and self.bot.get_guild(guild_id) is not None:
            self._start(self.leave(self.bot.get_guild(guild_id), found))
        if data.get("type") == 4:  # autocomplete: nothing to say
            return
        self._start(self._refuse(data, kind))

    async def _refuse(self, data: dict[str, Any], kind: str) -> None:
        try:
            interaction = discord.Interaction(data=data, state=self.bot._connection)
            text = "You can't use this bot." if kind == "user" else "This bot can't be used in this server."
            await interaction.response.send_message(text, ephemeral=True)
        except Exception:  # noqa: BLE001 - the token may have expired; nothing more to do
            LOGGER.debug("Could not send a ban refusal", exc_info=True)

    async def _prefix_check(self, ctx: commands.Context) -> bool:
        return self.refusal_for(ctx.author.id, ctx.guild.id if ctx.guild else None) is None

    # ---------- leaving servers ----------

    def _name(self) -> str:
        return self.bot.user.name if self.bot.user else "This bot"

    def _appeal(self, *, automatic: bool = False) -> str:
        invite = getattr(self.bot.config, "support_server_invite", "")
        text = "\nThe content filter is automatic and can be wrong." if automatic else ""
        if invite:
            return text + f"\nTo appeal, join the support server: {invite}"
        return text + ("\nIf you think this is a mistake, contact the bot's owner." if automatic else "")

    def _filter_suspension(self) -> str:
        """The content filter's ban, as told to the person: neutral, never what the filter thought it saw."""
        name = self._name()
        return f"A picture you sent to **{name}** was refused by the content filter, and your access to {name} was suspended."

    def _notice(self, guild: discord.Guild, found: dict[str, Any]) -> str:
        name = self._name()
        if found.get("source") == "content_filter":
            return f"**{name}** has left **{guild.name}**. " + self._filter_suspension() + self._appeal(automatic=True)
        if found["kind"] == "user":
            text = f"**{name}** has left **{guild.name}**. You have been banned from using {name}"
        else:
            text = f"**{name}** has left **{guild.name}**. This server has been banned from using {name}"
        text += f": {found['reason']}" if found.get("reason") else "."
        return text + self._appeal()

    async def notify_suspended(self, user: Any) -> bool:
        """DM a person the content filter banned: why (neutrally) and how to appeal."""
        try:
            await user.send(self._filter_suspension() + self._appeal(automatic=True))
            return True
        except (discord.Forbidden, discord.HTTPException, AttributeError):
            LOGGER.info("Could not DM user %s about their content filter ban", getattr(user, "id", None))
            return False

    async def leave(self, guild: discord.Guild | None, found: dict[str, Any]) -> bool:
        """DM the owner why, then leave. Safe to call twice."""
        if guild is None or guild.id in self._leaving:
            return False
        self._leaving.add(guild.id)
        try:
            owner = guild.owner or (await self._fetch_user(guild.owner_id))
            if owner is not None:
                try:
                    await owner.send(self._notice(guild, found))
                except (discord.Forbidden, discord.HTTPException):
                    pass  # DMs closed: leave anyway
            await guild.leave()
            LOGGER.info("Left banned server %s (%s): %s ban on %s", guild.name, guild.id, found["kind"], found["target_id"])
            return True
        except discord.HTTPException:
            LOGGER.exception("Could not leave banned server %s", guild.id)
            return False
        finally:
            self._leaving.discard(guild.id)

    async def _fetch_user(self, user_id: int | None) -> discord.User | None:
        if not user_id:
            return None
        try:
            return await self.bot.fetch_user(user_id)
        except discord.HTTPException:
            return None

    def banned_guilds(self) -> list[tuple[discord.Guild, dict[str, Any]]]:
        found = []
        for guild in self.bot.guilds:
            if guild.owner_id in self.protected():
                continue
            ban = bans.server_ban(self.bot.storage_path, guild.id, guild.owner_id)
            if ban:
                found.append((guild, ban))
        return found

    async def enforce(self) -> int:
        """Leave every server a ban covers; returns how many."""
        left = 0
        for guild, found in self.banned_guilds():
            left += await self.leave(guild, found)
        return left

    def ban_and_enforce(self, kind: str, target_id: Any, *, reason: str = "", created_by: int | None = None,
                        source: str = "owner") -> dict[str, Any]:
        """Make a ban and start leaving what it covers. Raises bans.BanError."""
        name = ""
        if kind == "server" and str(target_id).isdigit():
            guild = self.bot.get_guild(int(target_id))
            name = guild.name if guild else ""
        elif kind == "user" and str(target_id).isdigit():
            user = self.bot.get_user(int(target_id))
            name = str(user) if user else ""
        found = bans.ban(self.bot.storage_path, kind, target_id, reason=reason, name=name, created_by=created_by,
                         source=source, protected=self.protected())
        self._start(self.enforce())
        LOGGER.info("Banned %s %s (%s): %s", kind, found["target_id"], source, found["reason"])
        return found

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        if guild.owner_id in self.protected():
            return
        found = bans.server_ban(self.bot.storage_path, guild.id, guild.owner_id)
        if found:
            await self.leave(guild, found)

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        if before.owner_id != after.owner_id:
            await self.on_guild_join(after)

    @tasks.loop(minutes=SWEEP_MINUTES)
    async def _sweep(self) -> None:
        try:
            await self.enforce()
        except Exception:  # noqa: BLE001 - try again next time
            LOGGER.exception("Leaving banned servers failed")

    @_sweep.before_loop
    async def _before_sweep(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Bans(bot))
