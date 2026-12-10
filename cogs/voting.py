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

from utils import bot_settings, tiers, vote_perks, votes
from utils.settings import get_guild_settings

LOGGER = logging.getLogger(__name__)
SITE_EMOJI = {"topgg": "🔺", "dbl": "🤖", "ranktop": "🏆"}


REMIND_ID = "vote:remind"


class RemindButton(discord.ui.Button):
    """Turns vote reminders on or off for whoever presses it (opt-in, phase 2e)."""

    def __init__(self) -> None:
        super().__init__(label="Remind me", emoji="🔔", style=discord.ButtonStyle.secondary, custom_id=REMIND_ID)

    async def callback(self, interaction: discord.Interaction) -> None:
        storage = interaction.client.storage_path
        on = not votes.has_reminder(storage, interaction.user.id)
        votes.set_reminder(storage, interaction.user.id, on)
        text = ("🔔 I'll DM you when you can vote again on a list (12 hours after your last vote there). Press again to stop."
                if on else "🔕 Vote reminders are off.")
        await interaction.response.send_message(text, ephemeral=True)


def link_view(guild_id: int | None, remind: bool = True) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for key, url in votes.vote_links(guild_id).items():
        view.add_item(discord.ui.Button(label=votes.SITES[key], url=url, emoji=SITE_EMOJI[key]))
    if remind:
        view.add_item(RemindButton())
    sku = purchase_sku("plus") if not _paid(guild_id) else None
    if sku:  # Discord's own Purchase button for Plus, once the owner turns buying on (not for a server that already pays)
        view.add_item(discord.ui.Button(style=discord.ButtonStyle.premium, sku_id=int(sku)))
    page = tiers.tiers_page()
    if page:  # the website's Tiers and benefits page, to compare what each tier gives (todo board, 2026-12-08)
        view.add_item(discord.ui.Button(label="Compare tiers", url=page, emoji="💜"))
    return view


def _paid(guild_id: int | None) -> bool:
    """Whether the server already has a bought tier (then Buy Plus would be a double buy)."""
    if guild_id is None:
        return False
    from utils import entitlements

    try:
        return entitlements.guild_tier(bot_storage(), int(guild_id)) != "free"
    except Exception:  # noqa: BLE001
        return False


def bot_storage():
    return tiers._storage


def purchase_sku(tier: str) -> str | None:
    """The SKU to sell in a Purchase button: only when the owner turned buying
    on (PREMIUM_PURCHASE=1) and this bot is the app that sells it (Beta reads
    the live app's purchases but can't sell them)."""
    import os

    from utils import entitlements

    if not tiers.selling() or tier not in tiers.SOLD_TIERS or os.getenv("ENTITLEMENT_APP_ID", "").strip():
        return None
    return entitlements.sku_for(tier)


def week_text(storage: Any, guild_id: int, site: str) -> str:
    plus = votes.plus_state(storage, guild_id)
    return f"{votes.SITES[site]} {min(plus['counts'][site], plus['per_site'])} of {plus['per_site']} this week"


def vote_channel(bot: Any, guild: discord.Guild) -> Any:
    """The Voting module's channel, if set and the bot can post there."""
    raw = str(get_guild_settings(bot.storage_path, guild.id).get("vote_channel_id") or "")
    channel = guild.get_channel(int(raw)) if raw.isdigit() else None
    if channel is None or not hasattr(channel, "send"):
        return None
    mine = channel.permissions_for(guild.me)
    return channel if mine.view_channel and mine.send_messages and mine.embed_links else None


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
    lines.append(f"🔥 Your streak: **{plural(status['streak'], 'day')}** · Your votes this week: **{status['votes_7d']:,}**")
    if plus is not None and server_name:
        lines.append("")
        lines.append(plus_line(server_name, plus))
        lines.append(" · ".join(f"{votes.SITES[k]} {min(n, plus['per_site'])}/{plus['per_site']}" for k, n in plus["counts"].items()))
        if plus.get("streak"):
            bonus = f", limits +{plus['bonus']:.0%}" if plus.get("bonus") and plus["plus"] else ""
            lines.append(f"🔥 Server streak: **{plural(plus['streak'], 'day')}**{bonus}. Vote on all three lists in a day to count it twice.")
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
        persistent = discord.ui.View(timeout=None)
        persistent.add_item(RemindButton())
        self.bot.add_view(persistent)
        self.grace_warnings.start()
        self.perk_upkeep.start()
        self.reminders.start()

    async def cog_unload(self) -> None:
        self.grace_warnings.cancel()
        self.perk_upkeep.cancel()
        self.reminders.cancel()

    @tasks.loop(minutes=10)
    async def reminders(self) -> None:
        """DM members who asked to be reminded, once a list lets them vote again."""
        try:
            due = votes.reminders_due(self.bot.storage_path)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Could not check vote reminders")
            return
        for person in due:
            try:  # one person's error must not end the loop: discord.py stops it for good (audit 5, F-204)
                await self._remind(person)
            except Exception:  # noqa: BLE001
                LOGGER.exception("Could not send the vote reminder to %s", person.get("user_id"))

    async def _remind(self, person: dict) -> None:
        user = self.bot.get_user(person["user_id"])
        if user is None:
            return
        chosen = votes.vote_server(self.bot.storage_path, user.id)
        names = ", ".join(votes.SITES[s] for s in person["sites"])
        embed = self.bot.embeds.info_embed("🔔 You can vote again", f"You can vote again on {names}. Every vote counts toward Plus for your server.")
        try:
            await user.send(embed=embed, view=link_view(chosen["guild_id"] if chosen else None))
        except discord.HTTPException:
            votes.set_reminder(self.bot.storage_path, user.id, False)  # DMs closed: stop trying

    @reminders.before_loop
    async def before_reminders(self) -> None:
        await self.bot.wait_until_ready()

    async def announce_changes(self) -> None:
        """"Got Plus" and streak milestones, in each server's vote channel (phase 2e)."""
        storage = self.bot.storage_path
        for guild_id in votes.guilds_with_votes(storage):
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            plus = votes.plus_state(storage, guild_id)
            streak = votes.server_streak(storage, guild_id)
            known = vote_perks.options(storage, guild_id)["announced"]
            news = []
            if plus["plus"] and not known.get("plus"):
                news.append(f"⭐ **{guild.name} has Plus!** Thanks to everyone who voted. Limits are higher while the server keeps "
                            f"{plus['per_site']} votes on each list every 7 days.")
            reached = max([d for d, _, _ in votes.PERKS if streak["streak"] >= d] + [0])
            if reached > int(known.get("milestone") or 0):
                label = next(label for d, _, label in votes.PERKS if d == reached)
                news.append(f"🔥 **{reached}-day voting streak!** Unlocked: {label}.")
            state = {"plus": plus["plus"], "milestone": reached}
            if state != {"plus": bool(known.get("plus")), "milestone": int(known.get("milestone") or 0)}:
                vote_perks.set_option(storage, guild_id, "announced", state)
            channel = vote_channel(self.bot, guild) if news else None
            if channel is not None:
                try:
                    await channel.send(embed=self.bot.embeds.info_embed("🗳️ Voting news", "\n\n".join(news)), view=link_view(guild_id))
                except discord.HTTPException as exc:
                    LOGGER.info("Could not post voting news in %s: %s", guild_id, exc)

    def _setting_role(self, key: str) -> discord.Role | None:
        """A role from a bot setting (a role ID), found in whichever server has it."""
        role_id = bot_settings.get(self.bot.storage_path, key)
        if not role_id:
            return None
        for guild in self.bot.guilds:
            role = guild.get_role(role_id)
            if role is not None:
                return role
        return None

    @commands.Cog.listener()
    async def on_vote_recorded(self, vote: dict[str, Any]) -> None:
        """A new vote: a thank-you in the server's vote channel (or privately,
        on the member's next command), and the Voter role for 12 hours."""
        guild = self.bot.get_guild(vote["guild_id"]) if vote.get("guild_id") else None
        channel = vote_channel(self.bot, guild) if guild else None
        if channel is not None:
            text = f"Thanks, <@{vote['user_id']}>! Your {votes.SITES[vote['site']]} vote counts for **{guild.name}** ({week_text(self.bot.storage_path, guild.id, vote['site'])})."
            try:
                await channel.send(embed=self.bot.embeds.info_embed("🗳️ Thanks for voting", text), view=link_view(guild.id),
                                   allowed_mentions=discord.AllowedMentions(users=False))
                votes.mark_thanked(self.bot.storage_path, vote["id"])
            except discord.HTTPException as exc:
                LOGGER.info("Could not thank a voter in %s: %s", guild.id, exc)
        await self._give_voter_role(vote)

    async def _give_voter_role(self, vote: dict[str, Any]) -> None:
        role = self._setting_role("voter_role")
        if role is None:
            return
        member = role.guild.get_member(int(vote["user_id"]))
        if member is None:
            return
        vote_perks.grant_voter(self.bot.storage_path, member.id, role.guild.id)
        if role not in member.roles:
            try:
                await member.add_roles(role, reason="Voted for the bot")
            except discord.HTTPException as exc:
                LOGGER.info("Could not give the voter role to %s: %s", member.id, exc)

    @tasks.loop(minutes=10)
    async def perk_upkeep(self) -> None:
        """Voter roles that ran out, supporter roles, custom bot looks and gifts."""
        try:
            await self._expire_voters()
            await self._supporters()
            await self._profiles()
            self._gifts()
        except Exception:  # noqa: BLE001 - the next round tries again
            LOGGER.exception("Vote perk upkeep failed")

    @perk_upkeep.before_loop
    async def before_perk_upkeep(self) -> None:
        await self.bot.wait_until_ready()

    async def _expire_voters(self) -> None:
        role = self._setting_role("voter_role")
        for grant in vote_perks.expired_voters(self.bot.storage_path):
            guild = self.bot.get_guild(grant["guild_id"])
            member = guild.get_member(grant["user_id"]) if guild else None
            target = role if role is not None and guild is not None and role.guild.id == guild.id else None
            if member is not None and target is not None and target in member.roles:
                try:
                    await member.remove_roles(target, reason="Voter role: 12 hours since the last vote")
                except discord.HTTPException as exc:
                    LOGGER.info("Could not take the voter role from %s: %s", member.id, exc)

    async def _supporters(self) -> None:
        storage = self.bot.storage_path
        role = self._setting_role("supporter_role")
        granted = vote_perks.supporter_grants(storage)
        wanted: dict[int, int] = {}
        for guild_id in set(votes.guilds_with_votes(storage)) | set(granted):
            guild = self.bot.get_guild(guild_id)
            if guild is not None and votes.has_perk(storage, guild_id, "supporter"):
                wanted[guild_id] = guild.owner_id
        keep = set(wanted.values())
        for guild_id, grant in granted.items():
            if wanted.get(guild_id) != grant["user_id"]:
                vote_perks.set_supporter(storage, guild_id, None)
                if role is not None and grant["user_id"] not in keep:
                    member = role.guild.get_member(grant["user_id"])
                    if member is not None and role in member.roles:
                        try:
                            await member.remove_roles(role, reason="Supporter: the server's voting streak ended")
                        except discord.HTTPException:
                            pass
        for guild_id, owner_id in wanted.items():
            vote_perks.set_supporter(storage, guild_id, owner_id, role.guild.id if role else 0)
            member = role.guild.get_member(owner_id) if role is not None else None
            if member is not None and role not in member.roles:
                try:
                    await member.add_roles(role, reason="Supporter: their server has a 100-day voting streak")
                except discord.HTTPException as exc:
                    LOGGER.info("Could not give the supporter role to %s: %s", owner_id, exc)

    async def _profiles(self) -> None:
        storage = self.bot.storage_path
        for guild_id in vote_perks.profiles(storage):
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            state = vote_perks.profile(storage, guild_id)
            earned = votes.has_perk(storage, guild_id, "profile")
            if earned and not state["applied"] and (state["avatar"] or state["banner"]):
                await self.apply_profile(guild)
            elif not earned and state["applied"]:
                try:
                    await guild.me.edit(avatar=None, banner=None, reason="Custom look: the voting streak ended and the server has no Pro or Ultimate")
                    vote_perks.mark_applied(storage, guild_id, False)
                except discord.HTTPException as exc:
                    LOGGER.info("Could not reset the bot's look in %s: %s", guild_id, exc)

    async def apply_profile(self, guild: discord.Guild) -> None:
        """Put the server's saved avatar and banner on the bot there (30-day perk)."""
        storage = self.bot.storage_path
        try:
            await guild.me.edit(avatar=vote_perks.image(storage, guild.id, "avatar"), banner=vote_perks.image(storage, guild.id, "banner"),
                                reason="Custom look: a 30-day voting streak, Pro or Ultimate")
        except discord.HTTPException as exc:
            LOGGER.info("Could not set the bot's look in %s: %s", guild.id, exc)
            raise
        vote_perks.mark_applied(storage, guild.id, True)

    def _gifts(self) -> None:
        storage = self.bot.storage_path
        for guild_id in votes.guilds_with_votes(storage):
            streak = votes.server_streak(storage, guild_id)["streak"]
            for number in vote_perks.give_gifts(storage, guild_id, streak):
                LOGGER.info("Guild %s earned 365-day gift number %s", guild_id, number)
        from utils import entitlements
        for guild_id in {g["guild_id"] for g in vote_perks.waiting_gifts(storage)}:
            started = vote_perks.start_gift(storage, guild_id, entitlements.guild_tier(storage, guild_id))
            if started:
                tiers.forget(guild_id)
                LOGGER.info("Guild %s started its free month of %s (gift %s)", guild_id, vote_perks.GIFT_TIER, started)

    @tasks.loop(minutes=10)
    async def grace_warnings(self) -> None:
        """One warning per grace period, in the channel /vote was last used in."""
        try:
            due = votes.grace_warnings_due(self.bot.storage_path)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Could not check Plus grace periods")
            return
        try:
            await self.announce_changes()
        except Exception:  # noqa: BLE001
            LOGGER.exception("Could not post voting news")
        for state in due:
            try:  # one server's error must not end the loop (audit 5, F-204)
                await self._grace_warning(state)
            except Exception:  # noqa: BLE001
                LOGGER.exception("Could not post the Plus warning in guild %s", state.get("guild_id"))

    async def _grace_warning(self, state: dict) -> None:
        tiers.forget(state["guild_id"])
        guild = self.bot.get_guild(state["guild_id"])
        channel_id = votes.vote_channel(self.bot.storage_path, state["guild_id"])
        channel = guild.get_channel(channel_id) if guild and channel_id else None
        if channel is None or not hasattr(channel, "send"):
            return
        mine = channel.permissions_for(guild.me)
        if not (mine.view_channel and mine.send_messages and mine.embed_links):
            return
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
        if plus is not None:
            streak = votes.server_streak(storage, chosen.id)
            plus.update(streak=streak["streak"], bonus=streak["bonus"])
        await interaction.response.send_message(
            embed=vote_embed(self.bot, user, status, chosen.name if chosen else None, credited, plus),
            view=link_view(chosen.id if chosen else None))

    @vote.autocomplete("server")
    async def vote_server_choices(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        typed = current.lower()
        mine = [g for g in self.bot.guilds if g.get_member(interaction.user.id) is not None and typed in g.name.lower()]
        return [app_commands.Choice(name=g.name[:100], value=str(g.id)) for g in sorted(mine, key=lambda g: g.name.lower())[:25]]


async def uncredited_notice(bot: Any, interaction: discord.Interaction, command: Any) -> None:
    """After any command: one private note thanking the member for votes
    counted without a public thank-you, and about votes waiting for a server."""
    if getattr(command, "qualified_name", "") == "vote" or interaction.user.bot or not interaction.response.is_done():
        return
    try:
        storage = bot.storage_path
        lines = []
        thanks = votes.take_thanks(storage, interaction.user.id)
        if thanks:
            last = thanks[-1]
            guild = bot.get_guild(int(last["guild_id"]))
            where = guild.name if guild else "your server"
            lines.append(f"Thanks for voting! {plural(len(thanks), 'vote')} counted for **{where}**"
                         + (f" ({week_text(storage, guild.id, last['site'])})." if guild else "."))
        waiting = votes.take_notice(storage, interaction.user.id)
        if waiting:
            lines.append(f"You have {plural(waiting, 'vote')} not counted for any server yet. Run `/vote` in a server "
                         "(or pick one with `/vote server:`) to count them there and raise its limits.")
        if not lines:
            return
        embed = bot.embeds.info_embed("🗳️ Your votes", "\n\n".join(lines))
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception:  # noqa: BLE001 - a note is never worth breaking a command over
        LOGGER.exception("Could not send the uncredited votes note")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Voting(bot))
