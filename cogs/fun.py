from __future__ import annotations

import asyncio
import html
import logging
import random
import re
import time
from collections import OrderedDict
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any, Final
from urllib.parse import quote

import aiohttp
import discord
import pyfiglet
from discord import app_commands
from discord.ext import commands

from utils import action_gifs
from utils.automations import hooks
from utils.modules import enabled_in
from utils.settings import blocking_entry, get_guild_settings
from utils.test_bots import is_bot

LOGGER = logging.getLogger(__name__)

EIGHT_BALL_RESPONSES: Final[list[str]] = [
    "It is certain.",
    "It is decidedly so.",
    "Without a doubt.",
    "Yes, definitely.",
    "You may rely on it.",
    "As I see it, yes.",
    "Most likely.",
    "Outlook good.",
    "Yes.",
    "Signs point to yes.",
    "Reply hazy, try again.",
    "Ask again later.",
    "Better not tell you now.",
    "Cannot predict now.",
    "Concentrate and ask again.",
    "Don't count on it.",
    "My reply is no.",
    "My sources say no.",
    "Outlook not so good.",
    "Very doubtful.",
]

INSULTS: Final[list[str]] = [
    "is built like a wet napkin.",
    "has the energy of a dying toaster.",
    "could lose an argument with a brick.",
    "is proof that auto-correct has limits.",
    "has the tactical awareness of a potato.",
    "is somehow both loud and wrong.",
    "would trip over a cordless phone.",
    "has the charisma of unseasoned chicken.",
    "makes dial-up internet look efficient.",
    "is running on 2 brain cells and both are on break.",
]

HUG_MESSAGES: Final[list[str]] = [
    "{author} gives {target} a huge hug. 🤗",
    "{author} wraps {target} in a cozy hug. 🫂",
    "{author} tackles {target} with affection. 🤗",
]

KISS_MESSAGES: Final[list[str]] = [
    "{author} kisses {target}. 😳",
    "{author} gives {target} a dramatic kiss. 💋",
    "{author} sneaks a quick kiss to {target}. 😘",
]

KILL_MESSAGES: Final[list[str]] = [
    "{author} bonks {target} out of existence. 💥",
    "{author} defeats {target} in an extremely fair battle. ⚔️",
    "{author} sends {target} to the shadow realm. ☠️",
]

SLAP_MESSAGES: Final[list[str]] = [
    "{author} slaps {target}. 👋",
    "{author} gives {target} a slap they'll remember. 💢",
    "{author} slaps {target} back to reality. 😤",
]

PUNCH_MESSAGES: Final[list[str]] = [
    "{author} punches {target}. 👊",
    "{author} lands a clean hit on {target}. 🥊",
    "{author} throws a dramatic punch at {target}. 💥",
]

WAVE_MESSAGES: Final[list[str]] = [
    "{author} waves at {target}. 👋",
    "{author} gives {target} a big friendly wave. 😄",
    "{author} waves hello to {target}. 🙋",
]

STARE_MESSAGES: Final[list[str]] = [
    "{author} stares at {target}. 👀",
    "{author} gives {target} a long, judgmental stare. 😐",
    "{author} won't stop staring at {target}. 🫣",
]

LICK_MESSAGES: Final[list[str]] = [
    "{author} licks {target}. 👅",
    "{author} gives {target} a big lick. 😛",
    "{author} licks {target} for no reason at all. 🤪",
]

SQUISH_MESSAGES: Final[list[str]] = [
    "{author} squishes {target}'s cheeks. 🥹",
    "{author} gives {target} a good squish. 🤏",
    "{author} squishes {target} like a stress ball. 😆",
]

TRIP_MESSAGES: Final[list[str]] = [
    "{author} trips {target}. 🦶",
    "{author} sticks a foot out and {target} goes flying. 😵",
    "{author} sends {target} tumbling. 🫠",
]

MARRY_MESSAGES: Final[list[str]] = [
    "{author} proposes to {target}. 💍",
    "{author} and {target} are getting married! 💒",
    "{author} drops to one knee in front of {target}. 💐",
]

DIVORCE_MESSAGES: Final[list[str]] = [
    "{author} divorces {target}. 💔",
    "{author} hands {target} the divorce papers. 📄",
    "{author} and {target} are splitting up. Who gets the dog? 🐕",
]

MEME_SUBREDDITS: Final[list[str]] = [
    "memes",
    "dankmemes",
    "me_irl",
    "wholesomememes",
    "deepfriedmemes",
    "mildlyinfuriating",
]

REDDIT_ICON_URL: Final[str] = "https://www.redditinc.com/assets/images/site/reddit-logo.png"

WIKIPEDIA_SUMMARY_URL: Final[str] = "https://en.wikipedia.org/api/rest_v1/page/summary/{title}"
WIKIPEDIA_SEARCH_URL: Final[str] = (
    "https://en.wikipedia.org/w/api.php?action=opensearch&format=json&limit=5&search={query}"
)
WIKIPEDIA_ICON_URL: Final[str] = (
    "https://upload.wikimedia.org/wikipedia/en/thumb/8/80/Wikipedia-logo-v2.svg/1200px-Wikipedia-logo-v2.svg.png"
)

OPENWEATHERMAP_URL: Final[str] = (
    "https://api.openweathermap.org/data/2.5/weather?q={city}&units=metric&appid={key}"
)
OPENWEATHERMAP_ICON_URL: Final[str] = "https://openweathermap.org/img/wn/{icon}@2x.png"

# Giphy's search API. Results are capped to a PG-13 rating regardless of channel as a
# content-safety default - this is a general-purpose bot, not an NSFW-gated one.
GIPHY_SEARCH_URL: Final[str] = (
    "https://api.giphy.com/v1/gifs/search?api_key={key}&q={query}&limit=15&rating=pg-13&lang=en"
)
CUTE_GIF_QUERY: Final[str] = "cute animals"
BEANS_GIF_QUERY: Final[str] = "beans"

# The GIPHY key allows 100 searches an hour (and live and Beta share it), so
# the bot counts its own searches and rests at GIPHY_HOURLY_BUDGET, and keeps
# each search's results for an hour: /cute and /beans ask once an hour (owner, audit 5 F-205).
GIPHY_HOURLY_BUDGET: Final[int] = 80
GIPHY_CACHE_SECONDS: Final[int] = 3600
GIPHY_CACHE_SIZE: Final[int] = 200


class GiphyBudget:
    """Bot-wide: the searches made in the last hour, when GIPHY said it was
    used up, and each search's results for an hour."""

    def __init__(self) -> None:
        self.calls: list[float] = []
        self.resting_until = 0.0
        self.cache: OrderedDict[str, tuple[float, list]] = OrderedDict()

    def cached(self, query: str, now: float) -> list | None:
        found = self.cache.get(query.lower())
        if found and now - found[0] < GIPHY_CACHE_SECONDS:
            return found[1]
        return None

    def keep(self, query: str, results: list, now: float) -> None:
        self.cache[query.lower()] = (now, results)
        self.cache.move_to_end(query.lower())
        while len(self.cache) > GIPHY_CACHE_SIZE:
            self.cache.popitem(last=False)

    def rest_until(self, now: float) -> float | None:
        """When searching may start again, or None if it may now."""
        self.calls = [t for t in self.calls if now - t < 3600]
        if now < self.resting_until:
            return self.resting_until
        if len(self.calls) >= GIPHY_HOURLY_BUDGET:
            return self.calls[0] + 3600
        return None

    def spend(self, now: float) -> None:
        self.calls.append(now)

    def used_up(self, now: float) -> float:
        """GIPHY answered 429: rest until the top of the next hour."""
        self.resting_until = (now // 3600 + 1) * 3600
        return self.resting_until


# Reddit's own rule for subreddit names. Anything else is refused before a URL
# is built from it, so a name can't walk out of /r/ (like "a/../../api").
SUBREDDIT_NAME = re.compile(r"^[A-Za-z0-9_]{2,21}$")
SUBREDDIT_NAME_HINT = "That isn't a subreddit name. Names are 2 to 21 letters, numbers or underscores, like `aww`."
SNIPE_MAX_AGE_SECONDS: Final[int] = 5 * 60  # don't resurrect deleted messages after they go stale
SNIPE_MAX_CONTENT_LENGTH: Final[int] = 1000
# /snipe keeps only what people deleted themselves. Messages the bot deleted
# (automod, honeypot, automations, purges) are remembered by id as they go...
SNIPE_OWN_DELETES_KEPT: Final[int] = 4096
# ...and where the bot can read the audit log, a deletion it records (someone
# removed another person's message) is skipped. Discord writes the entry just
# after the delete event, and folds repeat deletes into one entry with a count.
SNIPE_AUDIT_LOG_WAIT_SECONDS: Final[float] = 1.0
SNIPE_AUDIT_LOG_FRESH_SECONDS: Final[float] = 20.0

HOLDING_TIMES: Final[list[int]] = [15, 14, 13, 12, 11, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1, 0]
HOTPOTATO_LOBBY_SECONDS: Final[int] = 30
HOTPOTATO_MIN_PLAYERS: Final[int] = 2


class TriviaView(discord.ui.View):
    def __init__(
        self,
        *,
        cog: "Fun",
        author_id: int,
        correct_answer: str,
        options: list[str],
        timeout: float = 30.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.author_id = author_id
        self.correct_answer = correct_answer
        self.options = list(options)
        # answers are told apart by position: a button label is cut to Discord's 80 characters
        self.correct_index = self.options.index(correct_answer) if correct_answer in self.options else -1
        self.answered = False
        self.message: discord.Message | None = None

        for index, option in enumerate(self.options):
            self.add_item(TriviaButton(index=index, label=option))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await self.cog.bot.embeds.warning_interaction(
                interaction,
                "Not Your Trivia",
                "Only the person who started this trivia question can answer it.",
                ephemeral=True,
            )
            return False
        return True

    async def finish(self, interaction: discord.Interaction, selected_index: int | None) -> None:
        if self.answered:
            return

        self.answered = True
        selected_answer = self.options[selected_index] if selected_index is not None else None
        for item in self.children:
            if isinstance(item, TriviaButton):
                item.disabled = True
                if item.index == self.correct_index:
                    item.style = discord.ButtonStyle.success
                elif selected_index is not None and item.index == selected_index:
                    item.style = discord.ButtonStyle.danger

        if interaction.message is not None:
            embed = interaction.message.embeds[0] if interaction.message.embeds else None
            if embed is not None:
                if selected_answer is None:
                    embed.add_field(
                        name="Result",
                        value=f"⏰ Time's up. The correct answer was **{self.correct_answer}**.",
                        inline=False,
                    )
                elif selected_index == self.correct_index:
                    embed.add_field(
                        name="Result",
                        value=f"✅ Correct. The answer was **{self.correct_answer}**.",
                        inline=False,
                    )
                else:
                    embed.add_field(
                        name="Result",
                        value=(
                            f"❌ Nope. You picked **{selected_answer}**. "
                            f"The correct answer was **{self.correct_answer}**."
                        ),
                        inline=False,
                    )
            await interaction.response.edit_message(embed=embed, view=self)

    async def on_timeout(self) -> None:
        if self.answered:
            return

        self.answered = True
        for item in self.children:
            if isinstance(item, TriviaButton):
                item.disabled = True
                if item.index == self.correct_index:
                    item.style = discord.ButtonStyle.success

        if self.message is not None:
            embed = self.message.embeds[0] if self.message.embeds else None
            if embed is not None:
                embed.add_field(
                    name="Result",
                    value=f"⏰ Time's up. The correct answer was **{self.correct_answer}**."[:1024],
                    inline=False,
                )
            try:
                await self.message.edit(embed=embed, view=self)
            except discord.HTTPException:
                pass  # the question was deleted meanwhile


class TriviaButton(discord.ui.Button[TriviaView]):
    def __init__(self, *, index: int, label: str) -> None:
        super().__init__(label=label[:80], style=discord.ButtonStyle.secondary, row=index // 2)
        self.index = index

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.finish(interaction, self.index)


class TicTacToeBoardButton(discord.ui.Button["TicTacToeView"]):
    def __init__(self, position: int) -> None:
        super().__init__(style=discord.ButtonStyle.secondary, label="​", row=position // 3)
        self.position = position

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.handle_move(interaction, self.position)


class TicTacToeView(discord.ui.View):
    """Single-player tic-tac-toe against a bot that just picks a random open square."""

    PLAYER_EMOJI = "⭕"
    BOT_EMOJI = "❌"
    WIN_LINES = ((0, 1, 2), (3, 4, 5), (6, 7, 8), (0, 3, 6), (1, 4, 7), (2, 5, 8), (0, 4, 8), (2, 4, 6))
    BOT_THINK_SECONDS = 1.0

    def __init__(self, *, author_id: int, timeout: float = 60.0) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.board: list[str | None] = [None] * 9
        self.message: discord.Message | None = None
        self.finished = False
        # One move at a time: a press during the bot's turn waits for it, then
        # is checked again against the board as the bot left it.
        self._turn_lock = asyncio.Lock()
        for i in range(9):
            self.add_item(TicTacToeBoardButton(i))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This isn't your game.", ephemeral=True)
            return False
        return True

    def _button_for(self, position: int) -> TicTacToeBoardButton:
        return self.children[position]  # type: ignore[return-value]

    def _winner(self) -> str | None:
        for a, b, c in self.WIN_LINES:
            if self.board[a] is not None and self.board[a] == self.board[b] == self.board[c]:
                return self.board[a]
        return None

    def _resolve(self) -> str | None:
        winner = self._winner()
        if winner == self.PLAYER_EMOJI:
            return "player"
        if winner == self.BOT_EMOJI:
            return "bot"
        if all(cell is not None for cell in self.board):
            return "draw"
        return None

    @staticmethod
    def _result_message(result: str) -> str:
        return {
            "player": "🎉 You win!",
            "bot": "🤖 I win! Better luck next time.",
            "draw": "It's a draw!",
        }[result]

    def _end(self) -> None:
        self.finished = True
        for item in self.children:
            item.disabled = True
        self.stop()

    def _lock_board(self, locked: bool) -> None:
        """Grey out the open squares while the bot takes its turn."""
        for position, cell in enumerate(self.board):
            if cell is None:
                self._button_for(position).disabled = locked

    async def handle_move(self, interaction: discord.Interaction, position: int) -> None:
        async with self._turn_lock:
            await self._handle_move(interaction, position)

    async def _handle_move(self, interaction: discord.Interaction, position: int) -> None:
        if self.finished or self.board[position] is not None:
            await interaction.response.defer()
            return

        self.board[position] = self.PLAYER_EMOJI
        button = self._button_for(position)
        button.label = self.PLAYER_EMOJI
        button.style = discord.ButtonStyle.success
        button.disabled = True

        result = self._resolve()
        if result is not None:
            self._end()
            await interaction.response.edit_message(content=self._result_message(result), view=self)
            return

        self._lock_board(True)
        await interaction.response.edit_message(view=self)
        await asyncio.sleep(self.BOT_THINK_SECONDS)
        if self.finished:  # timed out meanwhile
            return

        self._lock_board(False)
        bot_position = random.choice([i for i, cell in enumerate(self.board) if cell is None])
        self.board[bot_position] = self.BOT_EMOJI
        bot_button = self._button_for(bot_position)
        bot_button.label = self.BOT_EMOJI
        bot_button.style = discord.ButtonStyle.danger
        bot_button.disabled = True

        result = self._resolve()
        content = self._result_message(result) if result is not None else None
        if result is not None:
            self._end()

        if self.message is not None:
            try:
                await self.message.edit(content=content, view=self)
            except discord.HTTPException:
                pass

    async def on_timeout(self) -> None:
        if self.finished:
            return
        self._end()
        if self.message is not None:
            try:
                await self.message.edit(content="Tic-tac-toe timed out.", view=self)
            except discord.HTTPException:
                pass


class SimonView(discord.ui.View):
    """Simon Says memory game. The command coroutine drives rounds via play_round()."""

    COLORS: Final[list[str]] = ["🟥", "🟦", "🟨", "🟩"]
    COLOR_NAMES: Final[list[str]] = ["Red", "Blue", "Yellow", "Green"]
    STYLES: Final[list[discord.ButtonStyle]] = [
        discord.ButtonStyle.danger,
        discord.ButtonStyle.primary,
        discord.ButtonStyle.secondary,
        discord.ButtonStyle.success,
    ]
    ROUND_TIMEOUT_SECONDS: Final[float] = 45.0

    def __init__(self, *, author_id: int) -> None:
        # timeout=None: the view itself never auto-expires. Inactivity is handled by
        # play_round()'s own asyncio.wait_for, so there's only one timeout code path.
        super().__init__(timeout=None)
        self.author_id = author_id
        self.message: discord.Message | None = None
        self.pattern: list[int] = []
        self.player_progress: list[int] = []
        self.level = 0
        self.finished = False
        self._round_event = asyncio.Event()
        self._round_result: str | None = None

        for index, (emoji, style) in enumerate(zip(self.COLORS, self.STYLES)):
            button: discord.ui.Button[SimonView] = discord.ui.Button(
                label=self.COLOR_NAMES[index], emoji=emoji, style=style, row=index // 2  # a name too, for screen readers
            )
            button.callback = self._make_callback(index)
            self.add_item(button)

        self.set_buttons_enabled(False)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This isn't your game.", ephemeral=True)
            return False
        return True

    def set_buttons_enabled(self, enabled: bool) -> None:
        for item in self.children:
            item.disabled = not enabled

    def _make_callback(self, index: int):
        async def callback(interaction: discord.Interaction) -> None:
            await interaction.response.defer()
            if self.finished or self._round_event.is_set():
                return

            step = len(self.player_progress)
            self.player_progress.append(index)

            if index != self.pattern[step]:
                self._round_result = "wrong"
                self._round_event.set()
                return

            if len(self.player_progress) == len(self.pattern):
                self._round_result = "correct"
                self._round_event.set()

        return callback

    async def render(self, *, grid: list[str] | None = None, footer: str) -> None:
        if self.message is None:
            return
        grid = grid or ["⬛"] * 4
        description = f"{grid[0]} | {grid[1]}\n{grid[2]} | {grid[3]}"
        embed = discord.Embed(
            title=f"Simon Says - Level {self.level}",
            description=description,
            color=discord.Color.green(),
        )
        embed.set_footer(text=footer)
        try:
            await self.message.edit(embed=embed, view=self)
        except discord.HTTPException:
            pass

    async def _flash(self, position: int) -> None:
        grid = ["⬛"] * 4
        grid[position] = self.COLORS[position]
        await self.render(grid=grid, footer="Watch the pattern!")
        await asyncio.sleep(0.6)
        await self.render(grid=["⬛"] * 4, footer="Watch the pattern!")
        await asyncio.sleep(0.2)

    async def play_round(self) -> str:
        """Show one longer pattern, then wait for input. Returns 'correct', 'wrong', or 'timeout'."""
        self.level += 1
        self.pattern.append(random.randint(0, 3))
        self.player_progress = []
        self._round_result = None
        self._round_event.clear()

        self.set_buttons_enabled(False)
        await self.render(footer="Watch the pattern!")
        for position in self.pattern:
            await self._flash(position)

        self.set_buttons_enabled(True)
        await self.render(footer="Your turn! Repeat the pattern.")

        try:
            await asyncio.wait_for(self._round_event.wait(), timeout=self.ROUND_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            self.finished = True
            return "timeout"

        if self._round_result == "wrong":
            self.finished = True
        return self._round_result or "wrong"


@dataclass(slots=True)
class HotPotatoGame:
    channel_id: int
    participants: set[int] = field(default_factory=set)
    holder_id: int | None = None
    round_index: int = 0
    started: bool = False
    pass_event: asyncio.Event = field(default_factory=asyncio.Event)


class HotPotatoJoinView(discord.ui.View):
    def __init__(self, *, game: HotPotatoGame, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.game = game
        self.message: discord.Message | None = None

    @discord.ui.button(label="Join 🥔", style=discord.ButtonStyle.success)
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id in self.game.participants:
            await interaction.response.send_message("You're already in!", ephemeral=True)
            return
        self.game.participants.add(interaction.user.id)
        await interaction.response.send_message("You joined the hot potato game! 🥔", ephemeral=True)

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class Fun(commands.Cog):
    """Slash-command based fun commands ported from the legacy bot."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.giphy = GiphyBudget()  # one per bot: the cog is loaded once
        self._snipes: dict[int, dict[str, Any]] = {}
        self._hotpotato_games: dict[int, HotPotatoGame] = {}
        self._reddit_token: tuple[str, float] | None = None  # (access token, time it stops being usable)
        self._own_deletes: OrderedDict[int, None] = OrderedDict()  # ids of messages the bot deleted
        self._audit_counts: dict[int, int] = {}  # audit log entry id -> its count when last seen
        self._original_delete_message = None

    async def cog_load(self) -> None:
        # Every single-message delete the bot makes, from any cog, goes through
        # this one HTTP call: note the id first (the delete event can arrive
        # before the call returns), so /snipe never shows it.
        http = getattr(self.bot, "http", None)
        original = getattr(http, "delete_message", None)
        if original is None:
            return
        self._original_delete_message = original

        async def delete_message(channel_id, message_id, *, reason=None):
            self.remember_own_delete(int(message_id))
            return await original(channel_id, message_id, reason=reason)

        http.delete_message = delete_message

    async def cog_unload(self) -> None:
        self._hotpotato_games.clear()
        if self._original_delete_message is not None:
            self.bot.http.delete_message = self._original_delete_message
            self._original_delete_message = None

    def remember_own_delete(self, message_id: int) -> None:
        self._own_deletes[message_id] = None
        while len(self._own_deletes) > SNIPE_OWN_DELETES_KEPT:
            self._own_deletes.popitem(last=False)

    async def _deleted_by_someone_else(self, message: discord.Message) -> bool:
        """Whether the audit log says someone other than the author deleted
        `message`. False when it can't tell (no View Audit Log permission, or
        the log could not be read): a deletion with no entry is the author's own.
        Deletions that arrive together share one read of the log per server
        (audit 5, F-248), instead of one request each."""
        guild = message.guild
        me = getattr(guild, "me", None)
        if me is None or not me.guild_permissions.view_audit_log:
            return False
        reads = self.__dict__.setdefault("_audit_reads", {})
        pending = reads.get(guild.id)
        if pending is None:
            pending = reads[guild.id] = asyncio.ensure_future(self._read_deletions(guild))
        entries = await asyncio.shield(pending)
        if entries is None:
            return False
        return any(target == message.author.id and channel == message.channel.id and ((seen is None and fresh) or (seen is not None and count > seen))
                   for target, channel, fresh, seen, count in entries)

    async def _read_deletions(self, guild: discord.Guild) -> list[tuple[Any, Any, bool, int | None, int]] | None:
        """One read of the server's recent message deletions, after the short wait for Discord to write them:
        (target id, channel id, fresh, count when last seen, count now) for each, or None if it couldn't be read."""
        try:
            await asyncio.sleep(SNIPE_AUDIT_LOG_WAIT_SECONDS)
        finally:
            # deletions from here on wait for the next read: this one may be too early for them
            self.__dict__.get("_audit_reads", {}).pop(guild.id, None)
        now = discord.utils.utcnow()
        found = []
        try:
            async for entry in guild.audit_logs(limit=10, action=discord.AuditLogAction.message_delete):
                count = int(getattr(entry.extra, "count", 1) or 1)
                seen = self._audit_counts.get(entry.id)
                self._audit_counts[entry.id] = count
                fresh = (now - entry.created_at).total_seconds() <= SNIPE_AUDIT_LOG_FRESH_SECONDS
                found.append((getattr(getattr(entry, "target", None), "id", None), getattr(getattr(entry.extra, "channel", None), "id", None),
                              fresh, seen, count))
        except discord.HTTPException:
            return None
        if len(self._audit_counts) > 1024:
            self._audit_counts = dict(list(self._audit_counts.items())[-256:])
        return found

    async def _ensure_fun_command_allowed(
        self,
        interaction: discord.Interaction,
        command_name: str,
    ) -> bool:
        return await self.bot.ensure_command_allowed(interaction, command_name)

    async def _fetch_json(self, url: str) -> dict | list | None:
        """None on any failure - non-200, bad payload, network error, timeout -
        so every caller funnels into its own "couldn't fetch right now" message
        instead of leaking an aiohttp traceback to the global handler."""
        status, payload = await self._fetch_json_with_status(url)
        return payload if status == 200 else None

    async def _fetch_json_with_status(self, url: str, *, headers: dict[str, str] | None = None) -> tuple[int, dict | list | None]:
        """Like _fetch_json, but also returns the HTTP status so callers can
        distinguish e.g. "not found" from "service misconfigured"."""
        try:
            async with self.bot.http_session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as response:
                try:
                    payload = await response.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    payload = None
                return response.status, payload
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return 0, None

    def _reddit_user_agent(self) -> str:
        return self.bot.config.reddit_user_agent.strip() or "discord:neo-gigabot:v1 (read-only listings)"

    async def _reddit_access_token(self, *, fresh: bool = False) -> str | None:
        """An app-only Reddit API token from REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET,
        reused until shortly before it expires. None when it can't be had."""
        config = self.bot.config
        if not config.reddit_api_enabled:
            return None
        if not fresh and self._reddit_token and self._reddit_token[1] > time.time():
            return self._reddit_token[0]
        try:
            async with self.bot.http_session.post(
                "https://www.reddit.com/api/v1/access_token",
                data={"grant_type": "client_credentials"},
                auth=aiohttp.BasicAuth(config.reddit_client_id.strip(), config.reddit_client_secret.strip()),
                headers={"User-Agent": self._reddit_user_agent()},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                payload = await response.json(content_type=None) if response.status == 200 else None
                if not isinstance(payload, dict) or not payload.get("access_token"):
                    LOGGER.warning("Reddit refused the API credentials (HTTP %s). Check REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET.", response.status)
                    return None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            LOGGER.warning("Could not get a Reddit API token: %s", exc)
            return None
        self._reddit_token = (str(payload["access_token"]), time.time() + max(60, int(payload.get("expires_in") or 3600) - 120))
        return self._reddit_token[0]

    async def _fetch_reddit_listing(self, subreddit_name: str) -> tuple[int, dict | list | None]:
        """The subreddit's hot posts: through the Reddit API when credentials are
        set, otherwise (or if that fails) through the public JSON endpoint, which
        Reddit refuses from many server addresses."""
        if not SUBREDDIT_NAME.fullmatch(subreddit_name or ""):
            raise RuntimeError(SUBREDDIT_NAME_HINT)
        name = subreddit_name
        for attempt in range(2):
            token = await self._reddit_access_token(fresh=attempt == 1)
            if token is None:
                break
            status, data = await self._fetch_json_with_status(
                f"https://oauth.reddit.com/r/{name}/hot?limit=100&raw_json=1",
                headers={"Authorization": f"Bearer {token}", "User-Agent": self._reddit_user_agent()},
            )
            if status != 401:  # 401 means the token expired early: get a new one and try once more
                return status, data
        return await self._fetch_json_with_status(
            f"https://www.reddit.com/r/{name}/hot.json?limit=100&raw_json=1", headers={"User-Agent": self._reddit_user_agent()}
        )

    async def _fetch_reddit_submission(self, subreddit_name: str) -> dict[str, Any] | None:
        """Fetch a random non-stickied hot post. Returns the post's `data` dict,
        or None when the subreddit has no usable posts."""
        try:
            status, data = await self._fetch_reddit_listing(subreddit_name)
        except Exception as exc:
            LOGGER.warning("Reddit fetch failed for r/%s: %s", subreddit_name, exc)
            raise

        if status == 403 and not self.bot.config.reddit_api_enabled:
            # Without API credentials a 403 is usually Reddit blocking this server, not a private subreddit.
            LOGGER.warning("Reddit refused the public endpoint for r/%s. Set REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET.", subreddit_name)
            raise RuntimeError("Reddit isn't letting the bot in right now. Try again later.")
        if status in (403, 404):
            raise RuntimeError("That subreddit doesn't exist or is private.")
        if status != 200 or not isinstance(data, dict):
            raise RuntimeError("Reddit didn't respond properly. Try again in a moment.")

        children = ((data.get("data") or {}).get("children")) or []
        posts = [
            child.get("data")
            for child in children
            if isinstance(child, dict) and child.get("kind") == "t3" and isinstance(child.get("data"), dict)
        ]
        posts = [post for post in posts if not post.get("stickied")]
        if not posts:
            return None

        return random.choice(posts)

    async def _send_reddit_submission(
        self,
        interaction: discord.Interaction,
        *,
        subreddit_name: str,
        submission: dict[str, Any],
    ) -> None:
        author_name = submission.get("author") or "[deleted]"
        is_self = bool(submission.get("is_self"))
        post_url = str(submission.get("url") or "")

        description = str(submission.get("selftext") or "") if is_self else ""
        if len(description) > 2000:
            description = description[:1997].rstrip() + "..."

        embed = self.bot.embeds.create(
            title=str(submission.get("title") or "Untitled")[:256],
            description=description or None,
            color=discord.Color(0xFF5700),
            author_name=f"/r/{subreddit_name} | u/{author_name}",
            author_icon_url=REDDIT_ICON_URL,
            timestamp=False,
        )
        embed.url = f"https://www.reddit.com{submission.get('permalink', '')}"

        media = submission.get("media") or {}
        if is_self:
            pass
        elif post_url.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".webp")):
            embed.set_image(url=post_url)
        elif "reddit_video" in media:
            embed.description = f"[Click here to watch the video]({media['reddit_video'].get('fallback_url', post_url)})"
        elif post_url:
            embed.description = (embed.description + "\n\n" if embed.description else "") + f"[Open post content]({post_url})"

        embed.add_field(name="Score", value=str(submission.get("score", "?")))
        embed.add_field(name="Comments", value=str(submission.get("num_comments", "?")))
        if submission.get("over_18"):
            embed.add_field(name="Rating", value="NSFW")

        await self.bot.embeds.respond(interaction, embed=embed)

    async def _send_action_response(
        self,
        interaction: discord.Interaction,
        command_name: str,
        user: discord.Member | discord.User,
        templates: list[str],
        title: str,
    ) -> None:
        if not await self._ensure_fun_command_allowed(interaction, command_name):
            return

        if interaction.user.id == user.id:
            await self.bot.embeds.warning_interaction(
                interaction,
                "Nice Try",
                f"You can't use `/{command_name}` on yourself.",
                ephemeral=True,
            )
            return

        description = random.choice(templates).format(
            author=interaction.user.mention,
            target=user.mention,
        )
        # a GIPHY GIF from the library (owner, 2026-12-06), embedded by link
        gif = action_gifs.pick(command_name, interaction.guild_id)
        if gif is None:
            await self.bot.embeds.info_interaction(interaction, title, description)
            return
        embed = self.bot.embeds.info_embed(title, description, image_url=action_gifs.url_of(gif), footer="Via GIPHY")
        await self.bot.embeds.respond(interaction, embed=embed)

    @app_commands.command(name="ping", description="Check the bot's gateway latency.")
    @app_commands.checks.cooldown(1, 5.0)
    async def ping(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "ping"):
            return

        latency_ms = round(self.bot.latency * 1000)
        await self.bot.embeds.info_interaction(
            interaction,
            "Pong",
            f"Gateway latency: `{latency_ms}ms`",
        )

    @app_commands.command(name="coinflip", description="Flip a coin.")
    @app_commands.checks.cooldown(1, 5.0)
    async def coinflip(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "coinflip"):
            return

        result = random.choice(["Heads", "Tails"])
        await self.bot.embeds.info_interaction(
            interaction,
            "Coin Flip",
            f"It landed on **{result}**. 🪙",
        )

    @app_commands.command(name="roll", description="Roll a die with a custom number of sides.")
    @app_commands.describe(size="How many sides the die should have.")
    @app_commands.checks.cooldown(1, 5.0)
    async def roll(self, interaction: discord.Interaction, size: app_commands.Range[int, 1, 1000] = 6) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "roll"):
            return

        number = random.randint(1, size)
        await self.bot.embeds.info_interaction(
            interaction,
            "Dice Roll",
            f"You rolled a **{number}** on a **{size}**-sided die. 🎲",
        )

    @app_commands.command(name="ascii", description="Turn short text into ASCII art.")
    @app_commands.describe(text="Text to convert. Keep it short for readable output.")
    @app_commands.checks.cooldown(1, 5.0)
    async def ascii_text(
        self,
        interaction: discord.Interaction,
        text: app_commands.Range[str, 1, 15],
    ) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "ascii"):
            return

        ascii_art = pyfiglet.figlet_format(text)
        if len(ascii_art) > 1900:
            await self.bot.embeds.warning_interaction(
                interaction,
                "Too Large",
                "That text expands into too much ASCII art. Try something shorter.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(f"```text\n{ascii_art}\n```")

    @app_commands.command(name="8ball", description="Ask the magic 8-ball a yes or no question.")
    @app_commands.describe(question="Your yes or no question.")
    @app_commands.checks.cooldown(1, 3.0)
    async def eight_ball(
        self,
        interaction: discord.Interaction,
        question: app_commands.Range[str, 1, 250],
    ) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "8ball"):
            return

        response = random.choice(EIGHT_BALL_RESPONSES)
        fields = [
            self.bot.embeds.field("Question", question, inline=False),
            self.bot.embeds.field("Answer", f"🎱 {response}", inline=False),
        ]
        await self.bot.embeds.respond(
            interaction,
            title="Magic 8-Ball",
            fields=fields,
        )

    @app_commands.command(name="catfact", description="Get a random cat fact.")
    @app_commands.checks.cooldown(1, 5.0)
    async def catfact(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "catfact"):
            return

        await interaction.response.defer(thinking=True)  # the API may take longer than Discord's 3 seconds
        data = await self._fetch_json("https://catfact.ninja/fact")
        fact = data.get("fact") if isinstance(data, dict) else None
        if not fact:
            await self.bot.embeds.error_after_public_defer(interaction, "Cat Fact Failed", "I couldn't fetch a cat fact right now.")
            return

        await self.bot.embeds.info_interaction(
            interaction,
            "Cat Fact",
            f"🐱 {fact}",
        )

    @app_commands.command(name="fact", description="Get a random useless fact.")
    @app_commands.checks.cooldown(1, 5.0)
    async def fact(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "fact"):
            return

        await interaction.response.defer(thinking=True)  # the API may take longer than Discord's 3 seconds
        data = await self._fetch_json("https://uselessfacts.jsph.pl/api/v2/facts/random?language=en")
        fact = data.get("text") if isinstance(data, dict) else None
        if not fact:
            await self.bot.embeds.error_after_public_defer(interaction, "Fact Failed", "I couldn't fetch a fact right now.")
            return

        await self.bot.embeds.info_interaction(
            interaction,
            "Random Fact",
            fact,
        )

    @app_commands.command(name="joke", description="Get a random joke.")
    @app_commands.checks.cooldown(1, 5.0)
    async def joke(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "joke"):
            return

        await interaction.response.defer(thinking=True)  # the API may take longer than Discord's 3 seconds
        data = await self._fetch_json("https://official-joke-api.appspot.com/random_joke")
        if not isinstance(data, dict):
            await self.bot.embeds.error_after_public_defer(interaction, "Joke Failed", "I couldn't fetch a joke right now.")
            return

        setup = data.get("setup")
        punchline = data.get("punchline")
        if not setup or not punchline:
            await self.bot.embeds.error_after_public_defer(interaction, "Joke Failed", "I couldn't fetch a joke right now.")
            return

        await self.bot.embeds.respond(
            interaction,
            title="Joke",
            fields=[
                self.bot.embeds.field("Setup", setup, inline=False),
                self.bot.embeds.field("Punchline", punchline, inline=False),
            ],
        )

    @app_commands.command(name="server", description="Show information about the current server.")
    @app_commands.checks.cooldown(1, 5.0)
    async def server_info(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "server"):
            return

        guild = interaction.guild
        if guild is None:
            await self.bot.embeds.warning_interaction(
                interaction,
                "Unavailable",
                "This command can only be used in a server.",
                ephemeral=True,
            )
            return

        channels = guild.channels
        text_channels = sum(isinstance(channel, discord.TextChannel) for channel in channels)
        voice_channels = sum(isinstance(channel, discord.VoiceChannel) for channel in channels)
        categories = sum(isinstance(channel, discord.CategoryChannel) for channel in channels)

        embed = self.bot.embeds.create(
            title=f"Server Information - {guild.name}",
            color=discord.Color(0x8D30E3),
            thumbnail_url=guild.icon.url if guild.icon else None,
            fields=[
                self.bot.embeds.field("Server ID", str(guild.id), inline=True),
                self.bot.embeds.field("Owner", str(guild.owner) if guild.owner else "Unknown", inline=True),
                self.bot.embeds.field("Created On", guild.created_at.strftime("%b %d, %Y"), inline=True),
                self.bot.embeds.field("Members", str(guild.member_count), inline=True),
                self.bot.embeds.field("Roles", str(len(guild.roles)), inline=True),
                self.bot.embeds.field("Channels", str(len(channels)), inline=True),
                self.bot.embeds.field("Text Channels", str(text_channels), inline=True),
                self.bot.embeds.field("Voice Channels", str(voice_channels), inline=True),
                self.bot.embeds.field("Categories", str(categories), inline=True),
                self.bot.embeds.field("Emojis", str(len(guild.emojis)), inline=True),
                self.bot.embeds.field("Boost Level", str(guild.premium_tier), inline=True),
                self.bot.embeds.field("Boosts", str(guild.premium_subscription_count or 0), inline=True),
            ],
        )
        await self.bot.embeds.respond(interaction, embed=embed)

    async def _reddit_flow(self, interaction: discord.Interaction, subreddit_name: str) -> None:
        """Fetch a hot post and send it. Callers gate on their *own* command name
        first - this deliberately does no blocked-command check itself, so
        blocking `/reddit` doesn't also (confusingly) block `/meme` and `/cursed`."""
        await interaction.response.defer(thinking=True)
        try:
            submission = await self._fetch_reddit_submission(subreddit_name)
        except RuntimeError as exc:
            # RuntimeErrors from _fetch_reddit_submission carry a user-facing
            # message ("That subreddit doesn't exist or is private.", ...).
            await self.bot.embeds.edit_interaction_response(
                interaction,
                embed=self.bot.embeds.error_embed("Reddit Failed", str(exc)),
            )
            return
        except Exception:
            LOGGER.exception("Unexpected error fetching r/%s", subreddit_name)
            await self.bot.embeds.edit_interaction_response(
                interaction,
                embed=self.bot.embeds.error_embed(
                    "Reddit Failed",
                    f"I couldn't fetch posts from `r/{subreddit_name}` right now.",
                ),
            )
            return

        if submission is None:
            await self.bot.embeds.edit_interaction_response(
                interaction,
                embed=self.bot.embeds.error_embed(
                    "Reddit Failed",
                    f"I couldn't fetch a post from `r/{subreddit_name}` right now.",
                ),
            )
            return

        channel = interaction.channel
        if submission.get("over_18") and not getattr(channel, "is_nsfw", lambda: False)():
            await self.bot.embeds.edit_interaction_response(
                interaction,
                embed=self.bot.embeds.warning_embed(
                    "NSFW Post Blocked",
                    "The post I found is marked as NSFW, but this channel is not NSFW.",
                ),
            )
            return

        await interaction.delete_original_response()
        await self._send_reddit_submission(
            interaction,
            subreddit_name=subreddit_name,
            submission=submission,
        )

    @app_commands.command(name="reddit", description="Get a random hot post from a subreddit.")
    @app_commands.describe(subreddit="The subreddit name, with or without r/.")
    @app_commands.checks.cooldown(1, 5.0)
    async def reddit_command(
        self,
        interaction: discord.Interaction,
        subreddit: app_commands.Range[str, 1, 100],
    ) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "reddit"):
            return

        subreddit_name = subreddit.strip().replace(" ", "_")
        if subreddit_name.lower().startswith("/r/"):
            subreddit_name = subreddit_name[3:]
        elif subreddit_name.lower().startswith("r/"):
            subreddit_name = subreddit_name[2:]
        if not SUBREDDIT_NAME.fullmatch(subreddit_name):
            await self.bot.embeds.error_interaction(interaction, "Not A Subreddit", SUBREDDIT_NAME_HINT, ephemeral=True)
            return

        await self._reddit_flow(interaction, subreddit_name)

    @app_commands.command(name="meme", description="Get a meme from Reddit.")
    @app_commands.checks.cooldown(1, 5.0)
    async def meme(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "meme"):
            return
        await self._reddit_flow(interaction, random.choice(MEME_SUBREDDITS))

    @app_commands.command(name="cursed", description="Get a cursed image from Reddit.")
    @app_commands.checks.cooldown(1, 5.0)
    async def cursed(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "cursed"):
            return
        await self._reddit_flow(interaction, "cursedimages")

    @app_commands.command(name="insult", description="Lightly roast someone.")
    @app_commands.describe(user="The user to roast. Leave empty to roast yourself.")
    @app_commands.checks.cooldown(1, 5.0)
    async def insult(
        self,
        interaction: discord.Interaction,
        user: discord.Member | discord.User | None = None,
    ) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "insult"):
            return

        target = user or interaction.user
        description = f"{target.mention} {random.choice(INSULTS)}"
        await self.bot.embeds.warning_interaction(
            interaction,
            "Roast Delivered",
            description,
        )

    @app_commands.command(name="hug", description="Give someone a hug.")
    @app_commands.describe(user="Who should get the hug?")
    @app_commands.checks.cooldown(1, 5.0)
    async def hug(
        self,
        interaction: discord.Interaction,
        user: discord.Member | discord.User,
    ) -> None:
        await self._send_action_response(interaction, "hug", user, HUG_MESSAGES, "Hug")

    @app_commands.command(name="kiss", description="Kiss someone.")
    @app_commands.describe(user="Who should get the kiss?")
    @app_commands.checks.cooldown(1, 5.0)
    async def kiss(
        self,
        interaction: discord.Interaction,
        user: discord.Member | discord.User,
    ) -> None:
        await self._send_action_response(interaction, "kiss", user, KISS_MESSAGES, "Kiss")

    @app_commands.command(name="kill", description="Fictionally defeat someone.")
    @app_commands.describe(user="Who should be dramatically defeated?")
    @app_commands.checks.cooldown(1, 5.0)
    async def kill(
        self,
        interaction: discord.Interaction,
        user: discord.Member | discord.User,
    ) -> None:
        await self._send_action_response(interaction, "kill", user, KILL_MESSAGES, "Totally Fictional Violence")

    @app_commands.command(name="slap", description="Slap someone.")
    @app_commands.describe(user="Who should get slapped?")
    @app_commands.checks.cooldown(1, 5.0)
    async def slap(self, interaction: discord.Interaction, user: discord.Member | discord.User) -> None:
        await self._send_action_response(interaction, "slap", user, SLAP_MESSAGES, "Slap")

    @app_commands.command(name="punch", description="Punch someone (fictionally).")
    @app_commands.describe(user="Who should get punched?")
    @app_commands.checks.cooldown(1, 5.0)
    async def punch(self, interaction: discord.Interaction, user: discord.Member | discord.User) -> None:
        await self._send_action_response(interaction, "punch", user, PUNCH_MESSAGES, "Punch")

    @app_commands.command(name="wave", description="Wave at someone.")
    @app_commands.describe(user="Who are you waving at?")
    @app_commands.checks.cooldown(1, 5.0)
    async def wave(self, interaction: discord.Interaction, user: discord.Member | discord.User) -> None:
        await self._send_action_response(interaction, "wave", user, WAVE_MESSAGES, "Wave")

    @app_commands.command(name="stare", description="Stare at someone.")
    @app_commands.describe(user="Who are you staring at?")
    @app_commands.checks.cooldown(1, 5.0)
    async def stare(self, interaction: discord.Interaction, user: discord.Member | discord.User) -> None:
        await self._send_action_response(interaction, "stare", user, STARE_MESSAGES, "Stare")

    @app_commands.command(name="lick", description="Lick someone.")
    @app_commands.describe(user="Who should get licked?")
    @app_commands.checks.cooldown(1, 5.0)
    async def lick(self, interaction: discord.Interaction, user: discord.Member | discord.User) -> None:
        await self._send_action_response(interaction, "lick", user, LICK_MESSAGES, "Lick")

    @app_commands.command(name="squish", description="Squish someone's cheeks.")
    @app_commands.describe(user="Who should get squished?")
    @app_commands.checks.cooldown(1, 5.0)
    async def squish(self, interaction: discord.Interaction, user: discord.Member | discord.User) -> None:
        await self._send_action_response(interaction, "squish", user, SQUISH_MESSAGES, "Squish")

    @app_commands.command(name="trip", description="Trip someone up.")
    @app_commands.describe(user="Who should trip?")
    @app_commands.checks.cooldown(1, 5.0)
    async def trip(self, interaction: discord.Interaction, user: discord.Member | discord.User) -> None:
        await self._send_action_response(interaction, "trip", user, TRIP_MESSAGES, "Trip")

    @app_commands.command(name="marry", description="Propose to someone.")
    @app_commands.describe(user="Who are you proposing to?")
    @app_commands.checks.cooldown(1, 5.0)
    async def marry(self, interaction: discord.Interaction, user: discord.Member | discord.User) -> None:
        await self._send_action_response(interaction, "marry", user, MARRY_MESSAGES, "Marry")

    @app_commands.command(name="divorce", description="Divorce someone.")
    @app_commands.describe(user="Who are you divorcing?")
    @app_commands.checks.cooldown(1, 5.0)
    async def divorce(self, interaction: discord.Interaction, user: discord.Member | discord.User) -> None:
        await self._send_action_response(interaction, "divorce", user, DIVORCE_MESSAGES, "Divorce")

    @app_commands.command(name="trivia", description="Get a multiple-choice trivia question.")
    @app_commands.checks.cooldown(1, 10.0)
    async def trivia(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "trivia"):
            return

        await interaction.response.defer(thinking=True)  # the API may take longer than Discord's 3 seconds
        data = await self._fetch_json("https://opentdb.com/api.php?amount=1&type=multiple")
        if not isinstance(data, dict) or not data.get("results"):
            await self.bot.embeds.error_after_public_defer(interaction, "Trivia Failed", "I couldn't fetch a trivia question right now.")
            return

        result = data["results"][0]
        question = html.unescape(result["question"])
        correct_answer = html.unescape(result["correct_answer"])
        incorrect_answers = [html.unescape(choice) for choice in result["incorrect_answers"]]
        choices = incorrect_answers + [correct_answer]
        random.shuffle(choices)

        view = TriviaView(
            cog=self,
            author_id=interaction.user.id,
            correct_answer=correct_answer,
            options=choices,
        )
        embed = self.bot.embeds.create(
            title="Trivia Time",
            fields=[
                self.bot.embeds.field("Category", html.unescape(result.get("category", "Unknown")), inline=True),
                self.bot.embeds.field("Difficulty", html.unescape(result.get("difficulty", "unknown")).title(), inline=True),
                self.bot.embeds.field("Question", question, inline=False),
            ],
            footer="Pick an answer below. You have 30 seconds.",
        )
        view.message = await interaction.followup.send(embed=embed, view=view, wait=True)

    @app_commands.command(name="wiki", description="Get a Wikipedia summary for a topic.")
    @app_commands.describe(query="What to look up.")
    @app_commands.checks.cooldown(1, 5.0)
    async def wiki(self, interaction: discord.Interaction, query: app_commands.Range[str, 1, 200]) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "wiki"):
            return

        await interaction.response.defer(thinking=True)
        title = query.strip().replace(" ", "_")
        data = await self._fetch_json(WIKIPEDIA_SUMMARY_URL.format(title=quote(title)))

        if isinstance(data, dict) and data.get("type") not in {"disambiguation", None} and data.get("extract"):
            extract = data["extract"]
            if len(extract) > 800:
                extract = extract[:797].rstrip() + "..."

            page_url = data.get("content_urls", {}).get("desktop", {}).get("page")
            embed = self.bot.embeds.create(
                title=data.get("title", query),
                description=extract,
                color=discord.Color(0x1A75FF),
                thumbnail_url=(data.get("thumbnail") or {}).get("source"),
                footer="Wikipedia",
            )
            if page_url:
                embed.url = page_url
            await interaction.followup.send(embed=embed)
            return

        # Exact title didn't resolve to a usable summary (missing, or a disambiguation
        # page) - offer close matches instead of just failing.
        search_results = await self._fetch_json(WIKIPEDIA_SEARCH_URL.format(query=quote(query)))
        suggestions = search_results[1] if isinstance(search_results, list) and len(search_results) > 1 else []

        if suggestions:
            options = "\n".join(f"- {title}" for title in suggestions[:5])
            await interaction.followup.send(
                embed=self.bot.embeds.warning_embed(
                    "Did You Mean?",
                    f"I couldn't find an exact match for `{query}`. Close matches:\n{options}",
                )
            )
        else:
            await interaction.followup.send(
                embed=self.bot.embeds.error_embed("Not Found", f"I couldn't find anything on Wikipedia for `{query}`.")
            )

    @app_commands.command(name="weather", description="Get the current weather for a city.")
    @app_commands.describe(city="City name, optionally 'city,country-code'.")
    @app_commands.checks.cooldown(1, 5.0)
    async def weather(self, interaction: discord.Interaction, city: app_commands.Range[str, 1, 100]) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "weather"):
            return

        api_key = getattr(self.bot.config, "openweathermap_api_key", "")
        if not api_key:
            await self.bot.embeds.error_interaction(
                interaction,
                "Weather Unavailable",
                "Weather isn't configured yet. Add `OPENWEATHERMAP_API_KEY` to `.env` first.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        url = OPENWEATHERMAP_URL.format(city=quote(city), key=api_key)
        status, data = await self._fetch_json_with_status(url)

        if status == 404:
            await interaction.followup.send(
                embed=self.bot.embeds.error_embed("City Not Found", f"I couldn't find a city called `{city}`.")
            )
            return
        if status == 401:
            self.bot.logger.warning("OpenWeatherMap rejected the configured API key (401).")
            await interaction.followup.send(
                embed=self.bot.embeds.error_embed("Weather Unavailable", "The weather service is misconfigured. Ask the bot owner to check the API key.")
            )
            return
        if status != 200 or not isinstance(data, dict):
            await interaction.followup.send(
                embed=self.bot.embeds.error_embed("Weather Failed", "I couldn't fetch the weather right now.")
            )
            return

        weather_info = (data.get("weather") or [{}])[0]
        main = data.get("main", {})
        wind = data.get("wind", {})
        celsius = main.get("temp")
        fahrenheit = celsius * 9 / 5 + 32 if isinstance(celsius, (int, float)) else None
        feels_like_c = main.get("feels_like")

        resolved_name = data.get("name") or city
        country = (data.get("sys") or {}).get("country")
        location = f"{resolved_name}, {country}" if country else resolved_name

        embed = self.bot.embeds.create(
            title=f"Weather in {location}",
            description=str(weather_info.get("description", "Unknown")).title(),
            color=discord.Color(0x1E90FF),
            thumbnail_url=OPENWEATHERMAP_ICON_URL.format(icon=weather_info["icon"]) if weather_info.get("icon") else None,
            fields=[
                self.bot.embeds.field(
                    "Temperature",
                    f"{celsius:.1f}°C / {fahrenheit:.1f}°F" if fahrenheit is not None else "Unknown",
                    inline=True,
                ),
                self.bot.embeds.field(
                    "Feels Like", f"{feels_like_c:.1f}°C" if isinstance(feels_like_c, (int, float)) else "Unknown", inline=True
                ),
                self.bot.embeds.field("Humidity", f"{main.get('humidity', '?')}%", inline=True),
                self.bot.embeds.field("Wind Speed", f"{wind.get('speed', '?')} m/s", inline=True),
            ],
            footer="Weather data from OpenWeatherMap",
        )
        await interaction.followup.send(embed=embed)

    async def _send_giphy_result(self, interaction: discord.Interaction, query: str, *, title: str) -> None:
        api_key = getattr(self.bot.config, "giphy_api_key", "")
        if not api_key:
            await self.bot.embeds.error_interaction(
                interaction,
                "GIFs Unavailable",
                "GIF search isn't configured yet. Add `GIPHY_API_KEY` to `.env` first.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        now = time.time()
        results = self.giphy.cached(query, now)
        if results is None:
            resting = self.giphy.rest_until(now)
            if resting is None:
                self.giphy.spend(now)
                url = GIPHY_SEARCH_URL.format(key=api_key, query=quote(query))
                status, data = await self._fetch_json_with_status(url)
                if status == 429:
                    resting = self.giphy.used_up(time.time())
                    LOGGER.warning("GIPHY says the hourly search quota is used up; GIF search rests until %s", int(resting))
                results = data.get("data") if status == 200 and isinstance(data, dict) else None
                if isinstance(results, list) and results:
                    self.giphy.keep(query, results, now)
            if resting is not None:
                await interaction.followup.send(embed=self.bot.embeds.warning_embed(
                    "GIF Search Is Resting",
                    f"GIF search is resting, try again at {discord.utils.format_dt(datetime.fromtimestamp(resting, timezone.utc), 't')}."))
                return

        if not results:
            await interaction.followup.send(
                embed=self.bot.embeds.error_embed("No Results", f"I couldn't find a GIF for `{query}`.")
            )
            return

        choice = random.choice(results)
        image_url = (((choice.get("images") or {}).get("original") or {}).get("url"))
        if not image_url:
            await interaction.followup.send(embed=self.bot.embeds.error_embed("No Results", "That GIF couldn't be loaded."))
            return

        embed = self.bot.embeds.create(title=title, color=discord.Color(0x00FF99), image_url=image_url, footer="Powered by GIPHY")
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="gif", description="Search for a GIF.")
    @app_commands.describe(query="What kind of GIF to search for.")
    @app_commands.checks.cooldown(1, 5.0)
    async def gif(self, interaction: discord.Interaction, query: app_commands.Range[str, 1, 100]) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "gif"):
            return
        await self._send_giphy_result(interaction, query, title=f"GIF: {query}")

    @app_commands.command(name="cute", description="Get a random cute animal GIF.")
    @app_commands.checks.cooldown(1, 5.0)
    async def cute(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "cute"):
            return
        await self._send_giphy_result(interaction, CUTE_GIF_QUERY, title="Something Cute")

    @app_commands.command(name="beans", description="Get a random beans GIF.")
    @app_commands.checks.cooldown(1, 5.0)
    async def beans(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "beans"):
            return
        await self._send_giphy_result(interaction, BEANS_GIF_QUERY, title="Beans")

    @app_commands.command(name="snipe", description="Show the most recently deleted message in this channel.")
    @app_commands.checks.cooldown(1, 5.0)
    @app_commands.guild_only()
    async def snipe(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "snipe"):
            return

        snipe = self._snipes.get(interaction.channel_id)
        if snipe is None or (time.time() - snipe["timestamp"]) > SNIPE_MAX_AGE_SECONDS:
            await self.bot.embeds.info_interaction(interaction, "Nothing To Snipe", "No recently deleted message found in this channel.")
            return

        content = snipe["content"] or "*(no text content - the message may have only had an attachment)*"
        embed = self.bot.embeds.create(
            description=content,
            color=discord.Color(0xFF5733),
            author_name=snipe["author_name"],
            author_icon_url=snipe["author_avatar_url"],
            footer=f"Sniped by {interaction.user}",
            timestamp=False,
        )
        if snipe["attachment_count"]:
            embed.add_field(name="Attachments", value=str(snipe["attachment_count"]), inline=True)
        await interaction.response.send_message(embed=embed)

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        if is_bot(message.author) or message.guild is None:
            return
        # A server that turned sniping off (the module, or the command) gets
        # nothing kept, and whatever was held for the channel is dropped.
        settings = get_guild_settings(self.bot.storage_path, message.guild.id)
        if not enabled_in(settings, "snipe") or blocking_entry("snipe", settings.get("blocked_commands")) is not None:
            self._snipes.pop(message.channel.id, None)
            return
        # Only what people delete themselves: not what the bot removed, nor a
        # message a moderator (or another bot) took down.
        if message.id in self._own_deletes:
            return
        if await self._deleted_by_someone_else(message):
            return
        if not await hooks.gate(self.bot, message.guild, "snipe", member=message.author, channel=message.channel, message=message):
            return  # the server's "don't keep it when" said so (module nodes)

        content = (message.content or "")[:SNIPE_MAX_CONTENT_LENGTH]
        # One entry per channel that ever saw a deletion, and expired snipes are
        # only replaced (never removed), so sweep stale ones as the dict grows.
        if len(self._snipes) > 512:
            now = time.time()
            self._snipes = {
                channel_id: entry
                for channel_id, entry in self._snipes.items()
                if now - entry["timestamp"] <= SNIPE_MAX_AGE_SECONDS
            }
        self._snipes[message.channel.id] = {
            "content": content,
            "author_name": str(message.author),
            "author_avatar_url": message.author.display_avatar.url,
            "attachment_count": len(message.attachments),
            "timestamp": time.time(),
        }

    @app_commands.command(name="tictactoe", description="Play tic-tac-toe against the bot.")
    @app_commands.checks.cooldown(1, 10.0)
    async def tictactoe(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "tictactoe"):
            return

        view = TicTacToeView(author_id=interaction.user.id)
        embed = discord.Embed(title="Tic-Tac-Toe", description="Your move! You're ⭕, I'm ❌.", color=discord.Color.blue())
        await interaction.response.send_message(embed=embed, view=view)
        view.message = await interaction.original_response()

    @app_commands.command(name="simon", description="Play a Simon Says memory game.")
    @app_commands.checks.cooldown(1, 10.0)
    async def simon(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "simon"):
            return

        view = SimonView(author_id=interaction.user.id)
        embed = discord.Embed(
            title="Simon Says - Get Ready",
            description="⬛ | ⬛\n⬛ | ⬛",
            color=discord.Color.green(),
        )
        embed.set_footer(text="Watch closely...")
        await interaction.response.send_message(embed=embed, view=view)
        view.message = await interaction.original_response()
        await asyncio.sleep(1.5)

        result = "wrong"
        while True:
            result = await view.play_round()
            if result != "correct":
                break
            await view.render(footer=f"✅ Correct! Moving to level {view.level + 1}...")
            await asyncio.sleep(1.5)

        view.set_buttons_enabled(False)
        view.stop()
        if result == "timeout":
            final = f"⏰ {interaction.user.mention}, you took too long! You reached level {view.level}."
        else:
            final = f"❌ Wrong pattern, {interaction.user.mention}! You reached level {view.level}."
        if view.message is not None:
            try:
                await view.message.edit(content=final, view=view)
            except discord.HTTPException:
                pass

    @app_commands.command(name="hotpotato", description="Start a hot potato game - pass it before time runs out!")
    @app_commands.checks.cooldown(1, 10.0)
    @app_commands.guild_only()
    async def hotpotato(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_fun_command_allowed(interaction, "hotpotato"):
            return

        channel_id = interaction.channel_id
        if channel_id in self._hotpotato_games:
            await self.bot.embeds.warning_interaction(
                interaction, "Game In Progress", "A hot potato game is already running in this channel.", ephemeral=True
            )
            return

        game = HotPotatoGame(channel_id=channel_id)
        self._hotpotato_games[channel_id] = game

        try:
            deadline = int(time.time()) + HOTPOTATO_LOBBY_SECONDS
            view = HotPotatoJoinView(game=game, timeout=HOTPOTATO_LOBBY_SECONDS + 5)
            embed = self.bot.embeds.info_embed(
                "🥔 Hot Potato",
                f"Click **Join** to play! Starting <t:{deadline}:R>. Need at least {HOTPOTATO_MIN_PLAYERS} players.",
            )
            await interaction.response.send_message(embed=embed, view=view)
            view.message = await interaction.original_response()

            await asyncio.sleep(HOTPOTATO_LOBBY_SECONDS)
            view.stop()
            for item in view.children:
                item.disabled = True
            try:
                await view.message.edit(view=view)
            except discord.HTTPException:
                pass

            channel = interaction.channel
            if len(game.participants) < HOTPOTATO_MIN_PLAYERS:
                await interaction.followup.send(
                    embed=self.bot.embeds.warning_embed(
                        "Not Enough Players", f"At least {HOTPOTATO_MIN_PLAYERS} players are needed. Maybe next time!"
                    )
                )
                return

            game.started = True
            game.holder_id = random.choice(list(game.participants))
            await channel.send(
                embed=self.bot.embeds.info_embed(
                    "🥔 The Game Begins!",
                    f"<@{game.holder_id}> has the potato! Mention another player in this channel to pass it "
                    f"before **{HOLDING_TIMES[0]}** seconds run out!",
                )
            )

            while game.round_index < len(HOLDING_TIMES):
                holding_time = HOLDING_TIMES[game.round_index]
                game.pass_event.clear()
                try:
                    await asyncio.wait_for(game.pass_event.wait(), timeout=max(holding_time, 0.05))
                except asyncio.TimeoutError:
                    await channel.send(
                        embed=self.bot.embeds.error_embed(
                            "💥 Boom!", f"<@{game.holder_id}> was holding the potato too long and got burned!"
                        )
                    )
                    return

            await channel.send(
                embed=self.bot.embeds.error_embed(
                    "💥 Boom!",
                    f"<@{game.holder_id}> made it through every round and still got caught holding the potato!",
                )
            )
        finally:
            self._hotpotato_games.pop(channel_id, None)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if is_bot(message.author) or message.guild is None:
            return

        game = self._hotpotato_games.get(message.channel.id)
        if game is None or not game.started or message.author.id != game.holder_id or not message.mentions:
            return

        for mentioned in message.mentions:
            if mentioned.bot or mentioned.id == game.holder_id or mentioned.id not in game.participants:
                continue

            game.holder_id = mentioned.id
            game.round_index += 1
            game.pass_event.set()

            if game.round_index < len(HOLDING_TIMES):
                remaining = HOLDING_TIMES[game.round_index]
                await message.channel.send(
                    f"🥔 {mentioned.mention}, you have the potato! You have **{remaining}** second(s) to pass it on!"
                )
            return

    # No local error handler on purpose: a local handler that re-raises would
    # prevent the global handler in main.py from running at all (see the note
    # in cogs/info.py), losing both the user-facing error message and the
    # command-log entry. The global handler covers cooldowns, permissions,
    # transformer errors, and unexpected failures for every command here.


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Fun(bot))
