"""/vote, the uncredited-votes notice and the Plus warning (owner's premium plan, phases 2b and 2c, 2026-12-07).

/vote shows the three vote pages and the member's own votes, in the
channel for everyone to see. Run in a server, it makes that server the
member's vote server and counts their waiting votes there. `server:` picks
another server they're in.

A vote that arrives before the member has a vote server waits. The next
time they use any command, they get one private note about it, once per new
vote.

A server whose votes stop earning Plus keeps it for 2 days. When that grace
period starts, one warning goes to the channel where /vote was last used.
"""

from __future__ import annotations

import logging
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils import tiers, votes

LOGGER = logging.getLogger(__name__)
SITE_EMOJI = {"topgg": "🔺", "dbl": "🤖", "ranktop": "🏆"}


def link_view(guild_id: int | None) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for key, url in votes.vote_links(guild_id).items():
        view.add_item(discord.ui.Button(label=votes.SITES[key], url=url, emoji=SITE_EMOJI[key]))
    return view


def plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


def vote_embed(bot: Any, user: discord.abc.User, status: dict[str, Any], server_name: str | None, credited: int,
               plus: dict[str, Any] | None = None) -> discord.Embed:
    name = bot.user.name if bot.user else "Neo-GigaBot"
    lines = [f"Vote on all three lists: every vote counts, and you can vote again every 12 hours."]
    if server_name:
        lines.append(f"{user.mention}'s votes count for **{server_name}**.")
    else:
        lines.append("Your votes don't count for a server yet. Run `/vote` in a server, or pick one with `/vote server:`.")
    if credited:
        lines.append(f"✅ Counted {plural(credited, 'waiting vote')} for {server_name}.")
    if status["uncredited"]:
        lines.append(f"⏳ {plural(status['uncredited'], 'vote')} not counted for any server yet.")
    lines.append(f"🔥 Streak: **{plural(status['streak'], 'day')}** · Votes this week: **{status['votes_7d']:,}**")
    if plus is not None and server_name:
        lines.append("")
        lines.append(plus_line(server_name, plus))
        lines.append(" · ".join(f"{votes.SITES[k]} {min(n, plus['per_site'])}/{plus['per_site']}" for k, n in plus["counts"].items()))
    return bot.embeds.info_embed(f"🗳️ Vote for {name}", "\n".join(lines))


def needed_text(plus: dict[str, Any]) -> str:
    parts = [f"{n} more {votes.SITES[k]} vote{'s' if n != 1 else ''}" for k, n in plus["needed"].items() if n]
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1] if parts else "no more votes"


def plus_line(server_name: str, plus: dict[str, Any]) -> str:
    if plus["grace"]:
        return (f"⏳ **{server_name} loses Plus <t:{plus['plus_until']}:R>** unless it gets {needed_text(plus)} "
                f"(Plus needs {plus['per_site']} votes on each list in 7 days).")
    if plus["plus"]:
        return f"⭐ **{server_name} has Plus**, with higher limits, while it keeps {plus['per_site']} votes on each list every 7 days."
    return f"**{server_name} is on Free.** {plus['per_site']} votes on each list in 7 days unlock **Plus**: higher limits, free. It needs {needed_text(plus)}."


class Voting(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.grace_warnings.start()

    async def cog_unload(self) -> None:
        self.grace_warnings.cancel()

    @tasks.loop(minutes=10)
    async def grace_warnings(self) -> None:
        """One warning per grace period, in the channel /vote was last used in."""
        try:
            due = votes.grace_warnings_due(self.bot.storage_path)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Could not check Plus grace periods")
            return
        for state in due:
            tiers.forget(state["guild_id"])
            guild = self.bot.get_guild(state["guild_id"])
            channel_id = votes.vote_channel(self.bot.storage_path, state["guild_id"])
            channel = guild.get_channel(channel_id) if guild and channel_id else None
            if channel is None or not hasattr(channel, "send"):
                continue
            mine = channel.permissions_for(guild.me)
            if not (mine.view_channel and mine.send_messages and mine.embed_links):
                continue
            embed = self.bot.embeds.info_embed("⏳ Plus is ending soon", plus_line(guild.name, state) + "\nRun `/vote` or use the buttons below.")
            try:
                await channel.send(embed=embed, view=link_view(guild.id))
            except discord.HTTPException as exc:
                LOGGER.info("Could not post the Plus warning in guild %s: %s", guild.id, exc)

    @grace_warnings.before_loop
    async def before_grace_warnings(self) -> None:
        await self.bot.wait_until_ready()

    def _in_guild(self, guild_id: int, user_id: int) -> discord.Guild | None:
        guild = self.bot.get_guild(int(guild_id))
        return guild if guild is not None and guild.get_member(int(user_id)) is not None else None

    @app_commands.command(name="vote", description="Vote for the bot, and count your votes for a server to raise its limits.")
    @app_commands.describe(server="Count your votes for this server instead (one you're in).")
    async def vote(self, interaction: discord.Interaction, server: str | None = None) -> None:
        user = interaction.user
        storage = self.bot.storage_path
        target: discord.Guild | None = None
        how = "auto"
        if server:
            target = self._in_guild(int(server), user.id) if server.isdigit() else None
            if target is None:
                await self.bot.embeds.error_interaction(
                    interaction, "Not a server you can pick", "Pick a server you're in that has the bot.", ephemeral=True)
                return
            how = "manual"
        elif interaction.guild_id and self.bot.get_guild(interaction.guild_id) is not None:
            target = self.bot.get_guild(interaction.guild_id)
        credited = votes.set_vote_server(storage, user.id, target.id, how) if target else 0
        if target:
            tiers.forget(target.id)
        if interaction.guild_id and interaction.channel_id and self.bot.get_guild(interaction.guild_id) is not None:
            votes.set_vote_channel(storage, interaction.guild_id, interaction.channel_id)
        status = votes.member_status(storage, user.id)
        chosen = self.bot.get_guild(int(status["vote_server"])) if status["vote_server"] else None
        plus = votes.plus_state(storage, chosen.id) if chosen else None
        await interaction.response.send_message(
            embed=vote_embed(self.bot, user, status, chosen.name if chosen else None, credited, plus),
            view=link_view(chosen.id if chosen else None))

    @vote.autocomplete("server")
    async def vote_server_choices(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        typed = current.lower()
        mine = [g for g in self.bot.guilds if g.get_member(interaction.user.id) is not None and typed in g.name.lower()]
        return [app_commands.Choice(name=g.name[:100], value=str(g.id)) for g in sorted(mine, key=lambda g: g.name.lower())[:25]]


async def uncredited_notice(bot: Any, interaction: discord.Interaction, command: Any) -> None:
    """After any command: one private note about votes waiting for a server."""
    if getattr(command, "qualified_name", "") == "vote" or interaction.user.bot or not interaction.response.is_done():
        return
    try:
        waiting = votes.take_notice(bot.storage_path, interaction.user.id)
        if not waiting:
            return
        embed = bot.embeds.info_embed(
            "🗳️ You have votes to count",
            f"You have {plural(waiting, 'vote')} not counted for any server yet. Run `/vote` in a server "
            "(or pick one with `/vote server:`) to count them there and raise its limits.")
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception:  # noqa: BLE001 - a note is never worth breaking a command over
        LOGGER.exception("Could not send the uncredited votes note")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Voting(bot))
