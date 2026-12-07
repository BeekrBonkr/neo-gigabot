"""/vote and the uncredited-votes notice (owner's premium plan, phase 2b, 2026-12-07).

/vote shows the three vote pages and the member's own votes, in the
channel for everyone to see. Run in a server, it makes that server the
member's vote server and counts their waiting votes there. `server:` picks
another server they're in.

A vote that arrives before the member has a vote server waits. The next
time they use any command, they get one private note about it, once per new
vote.
"""

from __future__ import annotations

import logging
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from utils import votes

LOGGER = logging.getLogger(__name__)
SITE_EMOJI = {"topgg": "🔺", "dbl": "🤖", "ranktop": "🏆"}


def link_view(guild_id: int | None) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for key, url in votes.vote_links(guild_id).items():
        view.add_item(discord.ui.Button(label=votes.SITES[key], url=url, emoji=SITE_EMOJI[key]))
    return view


def plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


def vote_embed(bot: Any, user: discord.abc.User, status: dict[str, Any], server_name: str | None, credited: int) -> discord.Embed:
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
    return bot.embeds.info_embed(f"🗳️ Vote for {name}", "\n".join(lines))


class Voting(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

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
        status = votes.member_status(storage, user.id)
        chosen = self.bot.get_guild(int(status["vote_server"])) if status["vote_server"] else None
        await interaction.response.send_message(
            embed=vote_embed(self.bot, user, status, chosen.name if chosen else None, credited),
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
