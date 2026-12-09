from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands

from utils import content_filter
from utils import music_resume
from utils.numbers import is_digits
from utils import bot_settings
from utils.automations import hooks
from utils import playlists as playlist_store
from utils.playlists import PlaylistError
from utils.user_app import home_guild
from utils.website import site_link, site_url
from utils.settings import (
    get_guild_settings,
    get_music_djadmin_role_id,
    get_music_max_queue_length,
    get_music_max_track_seconds,
    is_bot_channel,
    music_allows_live,
)

LOGGER = logging.getLogger(__name__)

YTDL_OPTIONS: dict[str, Any] = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "extract_flat": False,
    "source_address": "0.0.0.0",
    "socket_timeout": 10,
    # Only the extractors of the sites in ALLOWED_URL_HOSTS (and their search
    # and playlist variants) are loaded, so a link that redirects elsewhere
    # cannot fall through to the generic extractor and fetch any URL.
    "allowed_extractors": [r"(youtube|soundcloud|bandcamp|vimeo)(:.*)?"],
}

FFMPEG_BEFORE_OPTIONS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
FFMPEG_OPTIONS = "-vn"
IDLE_DISCONNECT_SECONDS = 180
MAX_QUEUE_SIZE = 100
MAX_TRACK_LENGTH_SECONDS = 60 * 60 * 3
EXTRACTION_TIMEOUT_SECONDS = 25
VOICE_CONNECT_TIMEOUT_SECONDS = 15
MAX_CONCURRENT_EXTRACTIONS = 4
SEARCH_RESULT_COUNT = 5
MAX_QUERY_LENGTH = 300
# Autoplay: how many related candidates to look at, and how many recently
# played tracks a guild remembers so the same few songs don't go round in circles.
AUTOPLAY_CANDIDATES = 15
AUTOPLAY_MEMORY = 40
AUTOPLAY_REQUESTER = "Autoplay"
# Seconds of audio per frame discord.py reads from a source.
FRAME_SECONDS = 0.02

# YouTube (and similar) stream URLs are signed and expire after a few hours. A
# track that has sat deep in a long queue can outlive its URL, so any cached
# stream URL older than this is re-extracted before playback instead of being
# handed to FFmpeg to fail on.
STREAM_URL_TTL_SECONDS = 30 * 60

# A track whose ffmpeg process dies this quickly never really played: the usual
# cause is a signed stream URL that went 403 between extraction and playback
# (ffmpeg exits with code 8, discord.py's after-callback fires with no error,
# and the user hears silence). Such a track gets one retry with a freshly
# extracted URL before it's reported as failed.
PLAYBACK_FAST_FAIL_SECONDS = 2.0
# A livestream that stops after playing at least this long is picked up again
# (its link ran out); one that stops sooner is treated as over, so a stream that
# keeps dropping can't spin the player.
LIVE_REPLAY_MIN_SECONDS = 60
# A livestream picked up again after playing less than LIVE_STEADY_SECONDS counts as a
# drop; after MAX_LIVE_DROPS in a row it is skipped instead of re-fetched about once a
# minute forever. A stretch of steady play starts the count again.
LIVE_STEADY_SECONDS = 600
MAX_LIVE_DROPS = 5
MAX_PLAYBACK_ATTEMPTS = 2

# Direct-URL playback is restricted to these hosts (and their subdomains). Anything
# else typed as an absolute URL is rejected outright rather than silently falling
# back to a search - yt-dlp's generic extractor will happily fetch *any* URL handed
# to it, which is an SSRF-ish abuse vector if a user points the bot at an internal
# or arbitrary host. Add hosts here deliberately, not by request.
ALLOWED_URL_HOSTS: tuple[str, ...] = (
    "youtube.com",
    "youtu.be",
    "music.youtube.com",
    "soundcloud.com",
    "bandcamp.com",
    "vimeo.com",
)


def is_probably_url(value: str) -> bool:
    parsed = urlparse(value)
    return bool(parsed.scheme and parsed.netloc)


# A playlist on the bot's website: /playlists/<owner id>/<name>
PLAYLIST_LINK = re.compile(r"/playlists/(\d{15,21})/([^/?#\s]+)")


def is_playlist_link(value: str) -> bool:
    """A link to a whole playlist (not one video that happens to be in one)."""
    parsed = urlparse(value)
    host, path, query = (parsed.hostname or "").lower(), parsed.path.lower(), parse_qs(parsed.query)
    if host.endswith("youtube.com") or host.endswith("youtu.be"):
        return path.rstrip("/") == "/playlist" and "list" in query
    if host.endswith("soundcloud.com"):
        return "/sets/" in path
    if host.endswith("bandcamp.com"):
        return path.startswith("/album/")
    return False


def is_allowed_media_url(value: str) -> bool:
    """An https link on the standard port to one of ALLOWED_URL_HOSTS."""
    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError:  # a port that is not a number
        return False
    host = (parsed.hostname or "").lower()
    if not host or parsed.scheme.lower() != "https" or port not in (None, 443):
        return False
    return any(host == allowed or host.endswith(f".{allowed}") for allowed in ALLOWED_URL_HOSTS)


async def own_playlist_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Autocomplete for a playlist-name option against the invoking user's own playlists."""
    bot = interaction.client
    playlists = playlist_store.list_playlists(bot.storage_path, interaction.user.id)
    matches = [p["display_name"] for p in playlists if current.lower() in p["display_name"].lower()]
    return [app_commands.Choice(name=name, value=name) for name in matches[:25]]


def parse_timestamp(value: str) -> int | None:
    """Seconds from "90", "1:30" or "1:02:03"; None if it isn't a time."""
    parts = (value or "").strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(is_digits(part) for part in parts):
        return None
    if any(int(part) > 59 for part in parts[1:]):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def track_key(url: str) -> str:
    """A stable identity for a track URL: the video ID for YouTube links (so
    youtu.be/x, watch?v=x and music.youtube.com all match), else the URL."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if host.endswith("youtu.be"):
        return "yt:" + parsed.path.strip("/")
    if host.endswith("youtube.com"):
        for pair in parsed.query.split("&"):
            if pair.startswith("v="):
                return "yt:" + pair[2:]
    return (url or "").split("?")[0].rstrip("/").lower()


def flat_entry_to_song(entry: dict[str, Any]) -> dict[str, Any] | None:
    """A playlist entry from a flat yt-dlp extraction as a stored song, or None
    if it isn't a playable link. SoundCloud's flat entries carry only the URL,
    so the title and uploader are read from it."""
    url = str(entry.get("url") or entry.get("webpage_url") or "")
    if not url.startswith("http"):
        if entry.get("ie_key") == "Youtube" and entry.get("id"):
            url = f"https://www.youtube.com/watch?v={entry['id']}"
        else:
            return None
    if not is_allowed_media_url(url):
        return None
    title, uploader = entry.get("title"), entry.get("uploader") or entry.get("channel")
    if not title:
        parts = [part for part in urlparse(url).path.split("/") if part]
        title = parts[-1].replace("-", " ").replace("_", " ").title() if parts else "Unknown title"
        uploader = uploader or (parts[0] if len(parts) > 1 else None)
    thumbnails = entry.get("thumbnails") or []
    thumbnail = entry.get("thumbnail") or (thumbnails[-1].get("url") if thumbnails and isinstance(thumbnails[-1], dict) else None)
    duration = entry.get("duration")
    return {"title": str(title), "webpage_url": url, "uploader": uploader,
            "duration": int(duration) if duration else None, "thumbnail": thumbnail}


class PositionedSource(discord.PCMVolumeTransformer):
    """The volume transformer the player has always used, counting the frames
    handed to Discord so the playback position is known. Pausing stops the
    reads, so it needs no clock of its own. `offset` is where a seek started."""

    def __init__(self, original: discord.AudioSource, volume: float = 1.0, *, offset: float = 0.0) -> None:
        super().__init__(original, volume=volume)
        self.offset = offset
        self.frames = 0

    def read(self) -> bytes:
        data = super().read()
        if data:
            self.frames += 1
        return data

    @property
    def position(self) -> float:
        return self.offset + self.frames * FRAME_SECONDS


def format_duration(seconds: int | None) -> str:
    if not seconds:
        return "Unknown"

    hours, remainder = divmod(int(seconds), 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


@dataclass(slots=True)
class Track:
    title: str
    webpage_url: str
    uploader: str | None = None
    duration: int | None = None
    thumbnail: str | None = None
    stream_url: str | None = None
    stream_url_fetched_at: float | None = None
    requested_by_id: int | None = None
    requested_by_name: str | None = None
    # How many times the player loop has handed this track to ffmpeg. Bounds the
    # fast-fail retry so a dead stream can't be retried forever.
    playback_attempts: int = 0
    # Where the next playback of this track starts, in seconds. Set by a seek
    # and consumed by the player loop.
    start_at: float = 0.0
    # A livestream: no length, can't be seeked, and plays until someone skips
    # it (the player picks it up again with a fresh link when YouTube's runs out).
    is_live: bool = False
    # Set when the player picks a livestream up again: not announced as a new song.
    picked_up: bool = False
    # Pickups in a row that followed a short play (see MAX_LIVE_DROPS); kept across pickups.
    live_drops: int = 0
    # Age-restricted where it comes from (yt-dlp's age_limit 18). Plays only where
    # both the place it was asked for in and the voice channel are NSFW
    # (utils/content_filter.py). requested_in_nsfw None means it came from no
    # channel at all (the website, an automation), which counts as allowed.
    adult: bool = False
    requested_in_nsfw: bool | None = None

    @property
    def duration_label(self) -> str:
        return "LIVE" if self.is_live else format_duration(self.duration)

    @classmethod
    def from_extracted_info(
        cls,
        info: dict[str, Any],
        *,
        requester: discord.abc.User | discord.Member | None = None,
    ) -> "Track":
        return cls(
            title=str(info.get("title") or "Unknown title"),
            webpage_url=str(info.get("webpage_url") or info.get("original_url") or info.get("url") or ""),
            uploader=info.get("uploader") or info.get("channel") or info.get("uploader_id"),
            duration=info.get("duration"),
            thumbnail=info.get("thumbnail"),
            stream_url=info.get("url"),
            stream_url_fetched_at=time.monotonic() if info.get("url") else None,
            requested_by_id=requester.id if requester else None,
            requested_by_name=str(requester) if requester else None,
            is_live=bool(info.get("is_live")),
            adult=int(info.get("age_limit") or 0) >= 18,
        )

    def to_storage_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "webpage_url": self.webpage_url,
            "uploader": self.uploader,
            "duration": self.duration,
            "thumbnail": self.thumbnail,
        }

    @classmethod
    def from_storage_dict(
        cls,
        data: dict[str, Any],
        *,
        requester: discord.abc.User | discord.Member | None = None,
    ) -> "Track":
        return cls(
            title=str(data.get("title") or "Unknown title"),
            webpage_url=str(data.get("webpage_url") or ""),
            uploader=data.get("uploader"),
            duration=data.get("duration"),
            thumbnail=data.get("thumbnail"),
            requested_by_id=requester.id if requester else None,
            requested_by_name=str(requester) if requester else None,
        )


# Why the bot left a voice channel, for the "The bot leaves voice" automation
# event: someone disconnected it (or Discord dropped it), everyone left, the
# queue stayed empty, or it was told to (/music leave, the remote, the website,
# an automation).
LEAVE_REASONS = ("disconnected", "empty", "idle", "told")
# Who may control a session an automation started (owner decision 2026-12-03):
# everyone (the usual music rules), people may only add songs, or only staff.
# Staff is Manage Server or the DJ admin role; they can always fix a session.
SESSION_CONTROL = ("everyone", "queue", "staff")


@dataclass(slots=True)
class AutomationSession:
    """A voice session an automation started, and the rules its author chose."""

    automation_id: int
    automation_name: str
    leave_when_empty: bool = True
    leave_when_idle: bool = True
    control: str = "everyone"

    @property
    def stays(self) -> bool:
        """Told not to leave on its own: counts against the bot-wide cap."""
        return not (self.leave_when_empty and self.leave_when_idle)


@dataclass(slots=True)
class GuildMusicState:
    guild_id: int
    queue: deque[Track] = field(default_factory=deque)
    current: Track | None = None
    volume: float = 0.5
    text_channel_id: int | None = None
    playback_task: asyncio.Task[None] | None = None
    idle_disconnect_task: asyncio.Task[None] | None = None
    # "off", "track" (replay the current track), or "queue" (recycle finished
    # tracks to the back of the queue).
    loop_mode: str = "off"
    # A session picked up after a restart that was paused: the player pauses the first track it starts (F-262).
    start_paused: bool = False
    # Set by /skip so track-loop mode advances past a skipped track instead of
    # replaying it forever.
    skip_requested: bool = False
    # Set by a seek: the position the current track should restart from.
    seek_to: float | None = None
    # For autoplay: the last track that played to its end, and what has played
    # lately. Both are dropped by a stop, so a stopped session stays stopped.
    last_track: Track | None = None
    recent_keys: deque[str] = field(default_factory=lambda: deque(maxlen=AUTOPLAY_MEMORY))
    # Set by an automation's "Join a voice channel" block; dropped when the bot leaves voice.
    session: AutomationSession | None = None
    # Autoplay for this session only (an automation's block); None follows the server setting.
    autoplay: bool | None = None
    # Why the bot is about to leave, set just before it disconnects itself.
    leave_reason: str | None = None
    # The last track the player skipped on its own and why: (id, text, monotonic time),
    # shown briefly on the web player, which can't see the Discord message.
    notice: tuple[int, str, float] | None = None

    def clear_queue(self) -> None:
        self.queue.clear()
        self.current = None
        self.loop_mode = "off"
        self.skip_requested = False
        self.seek_to = None
        self.last_track = None


class SearchResultsView(discord.ui.View):
    """Dropdown of search results, replacing the old bot's number-emoji reactions."""

    def __init__(self, *, cog: "Music", author_id: int, results: list[Track], timeout: float = 30.0) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.author_id = author_id
        self.results = results
        self.message: discord.Message | None = None

        select = discord.ui.Select(
            placeholder="Pick a track to queue...",
            options=[
                discord.SelectOption(
                    label=track.title[:100],
                    description=(f"{track.uploader or 'Unknown uploader'} • {track.duration_label}")[:100],
                    value=str(index),
                )
                for index, track in enumerate(results)
            ],
        )
        select.callback = self._on_select
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the person who searched can pick a result.", ephemeral=True
            )
            return False
        return True

    async def _on_select(self, interaction: discord.Interaction) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Select):
                index = int(item.values[0])
                break
        else:
            return

        track = self.results[index]
        self._disable()
        await interaction.response.edit_message(view=self)
        await self.cog.queue_track_and_report(interaction, track, followup=True)

    def _disable(self) -> None:
        for item in self.children:
            item.disabled = True

    async def on_timeout(self) -> None:
        self._disable()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class QueueView(discord.ui.View):
    """Prev/next pagination for /queue. Dedicated commands handle playback control."""

    def __init__(self, *, cog: "Music", author_id: int, guild_id: int, per_page: int = 10, timeout: float = 120.0) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.author_id = author_id
        self.guild_id = guild_id
        self.per_page = per_page
        self.page = 0
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the person who ran `/music queue` can page through it.", ephemeral=True
            )
            return False
        return True

    def max_page(self) -> int:
        state = self.cog.get_state(self.guild_id)
        return max(0, (len(state.queue) - 1) // self.per_page)

    async def _refresh(self, interaction: discord.Interaction) -> None:
        self.page = max(0, min(self.page, self.max_page()))
        embed = self.cog.build_queue_embed(self.guild_id, page=self.page, per_page=self.per_page)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = max(0, self.page - 1)
        await self._refresh(interaction)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = min(self.max_page(), self.page + 1)
        await self._refresh(interaction)

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class MusicRemoteView(discord.ui.View):
    """Playback remote opened by /music remote and /music nowplaying.

    Every press is re-gated by Music.check_remote_access: the presser must be
    sitting in the bot's current voice channel, and DJ mode (including the
    djadmin override) still applies. The embed is rebuilt after each action so
    the message doubles as a live now-playing display."""

    VOLUME_STEP = 10

    def __init__(self, *, cog: "Music", guild_id: int, timeout: float = 300.0) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.guild_id = guild_id
        self.message: discord.Message | None = None
        self._sync_buttons()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        allowed, reason = self.cog.check_remote_access(interaction)
        if not allowed:
            await interaction.response.send_message(reason or "Not allowed.", ephemeral=True)
        return allowed

    # ---------- helpers ----------

    def _voice_client(self) -> discord.VoiceProtocol | None:
        guild = self.cog.bot.get_guild(self.guild_id)
        return guild.voice_client if guild else None

    def _sync_buttons(self) -> None:
        voice_client = self._voice_client()
        paused = bool(voice_client and voice_client.is_paused())
        self.pause_resume.label = "Resume" if paused else "Pause"
        self.pause_resume.emoji = "▶️" if paused else "⏸️"

        state = self.cog.get_state(self.guild_id)
        self.loop_toggle.label = f"Loop: {state.loop_mode}"

    async def _refresh(self, interaction: discord.Interaction) -> None:
        self._sync_buttons()
        embed = self.cog.build_remote_embed(self.guild_id)
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=embed, view=self)
        else:
            await interaction.response.edit_message(embed=embed, view=self)

    def _disable_all(self) -> None:
        for item in self.children:
            item.disabled = True

    def _set_volume(self, delta_percent: int) -> int:
        state = self.cog.get_state(self.guild_id)
        percent = max(0, min(100, round(state.volume * 100) + delta_percent))
        state.volume = percent / 100
        voice_client = self._voice_client()
        source = getattr(voice_client, "source", None)
        if isinstance(source, discord.PCMVolumeTransformer):
            source.volume = state.volume
        return percent

    # ---------- row 0: playback ----------

    @discord.ui.button(label="Pause", emoji="⏸️", style=discord.ButtonStyle.primary, row=0)
    async def pause_resume(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        voice_client = self._voice_client()
        if voice_client is not None:
            if voice_client.is_paused():
                voice_client.resume()
            elif voice_client.is_playing():
                voice_client.pause()
        await self._refresh(interaction)

    @discord.ui.button(label="Skip", emoji="⏭️", style=discord.ButtonStyle.secondary, row=0)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        voice_client = self._voice_client()
        if voice_client is not None and (voice_client.is_playing() or voice_client.is_paused()):
            state = self.cog.get_state(self.guild_id)
            state.skip_requested = True
            voice_client.stop()
            # Give the player loop a moment to advance so the refreshed embed
            # shows the next track instead of the one just skipped.
            await interaction.response.defer()
            await asyncio.sleep(0.8)
        await self._refresh(interaction)

    @discord.ui.button(label="Stop", emoji="⏹️", style=discord.ButtonStyle.danger, row=0)
    async def stop_playback(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        state = self.cog.get_state(self.guild_id)
        state.clear_queue()
        self.cog.stop_playback_task(self.guild_id)
        voice_client = self._voice_client()
        if voice_client is not None:
            voice_client.stop()
        self.cog.queue_cleared(interaction.guild, interaction.user)
        await self.cog.schedule_idle_disconnect(self.guild_id)  # the 3-minute idle rule, as when a queue runs out (audit 5, F-260)
        await self._refresh(interaction)

    @discord.ui.button(label="Shuffle", emoji="🔀", style=discord.ButtonStyle.secondary, row=0)
    async def shuffle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        state = self.cog.get_state(self.guild_id)
        if state.queue:
            items = list(state.queue)
            random.shuffle(items)
            state.queue = deque(items)
        await self._refresh(interaction)

    @discord.ui.button(label="Loop: off", emoji="🔁", style=discord.ButtonStyle.secondary, row=0)
    async def loop_toggle(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        state = self.cog.get_state(self.guild_id)
        cycle = {"off": "track", "track": "queue", "queue": "off"}
        state.loop_mode = cycle.get(state.loop_mode, "off")
        await self._refresh(interaction)

    # ---------- row 1: volume / queue / leave ----------

    @discord.ui.button(label="Vol -", emoji="🔉", style=discord.ButtonStyle.secondary, row=1)
    async def volume_down(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self._set_volume(-self.VOLUME_STEP)
        await self._refresh(interaction)

    @discord.ui.button(label="Vol +", emoji="🔊", style=discord.ButtonStyle.secondary, row=1)
    async def volume_up(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self._set_volume(self.VOLUME_STEP)
        await self._refresh(interaction)

    @discord.ui.button(label="Queue", emoji="📃", style=discord.ButtonStyle.secondary, row=1)
    async def show_queue(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = self.cog.build_queue_embed(self.guild_id)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="Leave", emoji="👋", style=discord.ButtonStyle.danger, row=1)
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        state = self.cog.get_state(self.guild_id)
        state.leave_reason = "told"
        state.clear_queue()
        self.cog.stop_playback_task(self.guild_id)
        self.cog.reset_session_volume(self.guild_id)

        voice_client = self._voice_client()
        if voice_client is not None:
            try:
                await voice_client.disconnect(force=False)
            except Exception:
                LOGGER.exception("Failed to disconnect via the music remote in guild %s", self.guild_id)

        self._disable_all()
        await interaction.response.edit_message(
            embed=self.cog.bot.embeds.info_embed("Disconnected", "Left the voice channel and cleared the queue."),
            view=self,
        )
        self.stop()

    async def on_timeout(self) -> None:
        self._disable_all()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class PlaylistView(discord.ui.View):
    """Browsing view for a single playlist: paging, queueing it, liking, and owner-only shuffle."""

    def __init__(
        self,
        *,
        cog: "Music",
        owner_id: int,
        name: str,
        viewer_id: int,
        per_page: int = 10,
        timeout: float = 120.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.owner_id = owner_id
        self.name = name
        self.viewer_id = viewer_id
        self.per_page = per_page
        self.page = 0
        self.message: discord.Message | None = None

        if owner_id == viewer_id:
            shuffle_button = discord.ui.Button(label="Shuffle", style=discord.ButtonStyle.secondary)
            shuffle_button.callback = self._on_shuffle
            self.add_item(shuffle_button)
        else:
            like_button = discord.ui.Button(label="Like / Unlike", style=discord.ButtonStyle.secondary, emoji="❤️")
            like_button.callback = self._on_like
            self.add_item(like_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.viewer_id:
            await interaction.response.send_message(
                "Only the person who opened this playlist can interact with it.", ephemeral=True
            )
            return False
        return True

    def _fetch(self) -> dict[str, Any]:
        return playlist_store.get_visible_playlist(
            self.cog.bot.storage_path, self.owner_id, self.name, viewer_id=self.viewer_id
        )

    def _max_page(self, song_count: int) -> int:
        return max(0, (song_count - 1) // self.per_page)

    async def _refresh(self, interaction: discord.Interaction) -> None:
        try:
            playlist = self._fetch()
        except PlaylistError as exc:
            await interaction.response.edit_message(
                embed=self.cog.bot.embeds.error_embed("Playlist Unavailable", str(exc)), view=None
            )
            self.stop()
            return

        self.page = max(0, min(self.page, self._max_page(len(playlist["songs"]))))
        embed = self.cog.build_playlist_embed(playlist, page=self.page, per_page=self.per_page)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary, row=0)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = max(0, self.page - 1)
        await self._refresh(interaction)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary, row=0)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page += 1
        await self._refresh(interaction)

    @discord.ui.button(label="Queue This Playlist", style=discord.ButtonStyle.success, row=1)
    async def queue_playlist(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if home_guild(interaction) is None:  # looked at as a personal app, away from any server with the bot
            await interaction.response.send_message(f"Queueing only works in a server that has added {self.cog.bot.user.name}.", ephemeral=True)
            return
        try:
            playlist = self._fetch()
        except PlaylistError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        if not playlist["songs"]:
            await interaction.response.send_message("That playlist is empty.", ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        tracks = [Track.from_storage_dict(song, requester=interaction.user) for song in playlist["songs"]]
        try:
            added = await self.cog.connect_and_enqueue(interaction, tracks)
        except RuntimeError as exc:
            await interaction.followup.send(
                embed=self.cog.bot.embeds.error_embed("Could Not Queue Playlist", str(exc)), ephemeral=True
            )
            return

        await interaction.followup.send(
            embed=self.cog.bot.embeds.success_embed(
                "Playlist Queued", f"Added {added} of {len(tracks)} song(s) from `{playlist['display_name']}`."
            )
        )

    async def _on_shuffle(self, interaction: discord.Interaction) -> None:
        try:
            playlist_store.shuffle_playlist(self.cog.bot.storage_path, self.owner_id, self.name)
        except PlaylistError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await self._refresh(interaction)

    async def _on_like(self, interaction: discord.Interaction) -> None:
        try:
            playlist, now_liked = playlist_store.toggle_like(
                self.cog.bot.storage_path, self.owner_id, self.name, interaction.user.id
            )
        except PlaylistError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        self.page = max(0, min(self.page, self._max_page(len(playlist["songs"]))))
        embed = self.cog.build_playlist_embed(playlist, page=self.page, per_page=self.per_page)
        await interaction.response.edit_message(embed=embed, view=self)
        await interaction.followup.send("Liked!" if now_liked else "Unliked.", ephemeral=True)

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


@app_commands.guild_only()  # live playback needs a server; a person's playlists are /playlist, which works anywhere
class Music(commands.GroupCog, group_name="music", group_description="Music playback and the queue."):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.guild_states: dict[int, GuildMusicState] = {}
        self._connect_locks: dict[int, asyncio.Lock] = {}
        self._extraction_semaphore = asyncio.Semaphore(MAX_CONCURRENT_EXTRACTIONS)
        self.playlist_group = PlaylistGroup(self)
        super().__init__()

    async def cog_load(self) -> None:
        # A top-level command of its own, so it can be opened to the personal
        # app (Discord sets that per top-level command) while /music stays server-only.
        self.bot.tree.add_command(self.playlist_group, override=True)
        self._resume_task = asyncio.create_task(self._resume_and_keep_saving(), name="music-resume")

    async def cog_unload(self) -> None:
        task = getattr(self, "_resume_task", None)
        if task is not None and not task.done():
            task.cancel()
        self.save_sessions()
        music_resume.unloaded_at = time.time()  # a reload: the new cog takes over the voice connections still open (F-261)
        self.bot.tree.remove_command(self.playlist_group.name)
        for state in self.guild_states.values():
            if state.playback_task and not state.playback_task.done():
                state.playback_task.cancel()
            if state.idle_disconnect_task and not state.idle_disconnect_task.done():
                state.idle_disconnect_task.cancel()

    # ---------- carrying on through a restart (utils/music_resume.py) ----------

    RESUME_SAVE_SECONDS = 5

    def session_snapshots(self) -> list[dict[str, Any]]:
        """Every voice session with music, as data that survives a restart."""
        sessions = []
        for guild_id, state in list(self.guild_states.items()):
            guild = self.bot.get_guild(guild_id)
            voice_client = guild.voice_client if guild is not None else None
            channel = getattr(voice_client, "channel", None)
            if channel is None or not voice_client.is_connected() or (state.current is None and not state.queue):
                continue
            automation = state.session
            sessions.append({
                "guild_id": guild_id, "channel_id": channel.id, "channel_name": channel.name, "text_channel_id": state.text_channel_id,
                "volume": state.volume, "loop": state.loop_mode, "autoplay": state.autoplay,
                "position": self.playback_position(guild) or 0.0, "paused": bool(voice_client.is_paused()),
                "current": music_resume.track_data(state.current) if state.current is not None else None,
                "queue": [music_resume.track_data(t) for t in list(state.queue)[:music_resume.MAX_SAVED_TRACKS]],
                "session": {"automation_id": automation.automation_id, "automation_name": automation.automation_name,
                            "leave_when_empty": automation.leave_when_empty, "leave_when_idle": automation.leave_when_idle,
                            "control": automation.control} if automation is not None else None,
            })
        return sessions

    def save_sessions(self) -> None:
        try:
            music_resume.save(self.bot.storage_path, self.session_snapshots())
        except Exception:  # noqa: BLE001 - saving is a nicety, never a crash
            LOGGER.warning("Could not save the music sessions for a restart", exc_info=True)

    async def _resume_and_keep_saving(self) -> None:
        await self.bot.wait_until_ready()
        try:
            await self.resume_sessions(music_resume.take(self.bot.storage_path))
        except Exception:  # noqa: BLE001
            LOGGER.exception("Could not pick the music back up after a restart")
        while True:
            self.save_sessions()
            await asyncio.sleep(self.RESUME_SAVE_SECONDS)

    @staticmethod
    def _saved_track(data: dict[str, Any]) -> Track:
        track = Track.from_storage_dict({**data, "webpage_url": data.get("url")})
        track.requested_by_id = int(data["requested_by_id"]) if str(data.get("requested_by_id") or "").isdigit() else None
        track.requested_by_name = data.get("requested_by")
        track.is_live = bool(data.get("live"))
        track.adult = bool(data.get("adult"))
        nsfw = data.get("requested_in_nsfw")
        track.requested_in_nsfw = nsfw if isinstance(nsfw, bool) else None
        return track

    async def resume_sessions(self, sessions: list[dict[str, Any]]) -> list[int]:
        """Rejoin each saved session's voice channel and carry on from the saved
        point. Skips a server where nobody is left in that channel. Returns the
        servers it picked back up."""
        resumed = []
        # saved sessions that stay hold their slot under the cap from the start, so a "bot comes online"
        # automation can't take it while they are rejoined one by one (audit 5, F-233)
        pending = {int(s["guild_id"]) for s in sessions if self._saved_stays(s)}
        self._stay_joining().update(pending)
        try:
            for saved in sessions:
                await self._resume_one(saved, pending, resumed)
                pending.discard(int(saved["guild_id"]))
                self._stay_joining().discard(int(saved["guild_id"]))
        finally:
            self._stay_joining().difference_update(pending)
        return resumed

    @staticmethod
    def _saved_stays(saved: dict[str, Any]) -> bool:
        try:
            return bool(saved.get("session")) and AutomationSession(**saved["session"]).stays
        except TypeError:
            return False

    async def _resume_one(self, saved: dict[str, Any], pending: set[int], resumed: list[int]) -> None:
        guild = self.bot.get_guild(saved["guild_id"])
        if guild is None or (saved["current"] is None and not saved["queue"]):
            return
        voice_client = guild.voice_client
        reattach = False
        if voice_client is not None:
            # still connected: right after a reload of this cog, in the saved channel, the queue is taken back up there
            # without reconnecting (audit 5, F-261); otherwise someone else (an automation) got there first
            reloaded = music_resume.unloaded_at is not None and time.time() - music_resume.unloaded_at < 120
            here = getattr(getattr(voice_client, "channel", None), "id", None) == saved["channel_id"]
            if not (reloaded and here and guild.id not in self.guild_states):
                return
            reattach = True
        channel = guild.get_channel(saved["channel_id"]) if saved["channel_id"] else None
        # by name only for the one-time carry-over shape, which has no channel id: a deleted channel isn't swapped
        # for another one that happens to share its name (audit 5, F-262)
        if channel is None and not saved["channel_id"] and saved["channel_name"]:
            channel = discord.utils.get(list(guild.voice_channels) + list(guild.stage_channels), name=saved["channel_name"])
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)) or not any(not m.bot for m in channel.members):
            return
        if reattach:
            if voice_client.is_playing() or voice_client.is_paused():
                voice_client.stop()  # the old cog's player, with nothing behind it any more; the saved place carries on
            self.get_state(guild.id).text_channel_id = saved["text_channel_id"]
        else:
            try:
                await self.connect_to_channel(guild, channel, text_channel_id=saved["text_channel_id"])
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Could not rejoin %s in guild %s after a restart: %s", channel.id, guild.id, exc)
                return
        state = self.get_state(guild.id)
        state.volume, state.loop_mode, state.autoplay = saved["volume"], saved["loop"], saved["autoplay"]
        if saved["session"]:
            try:
                state.session = AutomationSession(**saved["session"])
            except TypeError:
                state.session = None
            if state.session is not None and state.session.stays:
                others = self.stay_sessions(besides=guild.id) - len(pending - {guild.id})  # the ones still to come hold their own slot
                if others >= self.stay_cap():
                    # over the cap (taken meanwhile, or lowered while the bot was down): it leaves on its own like any session
                    state.session.leave_when_empty = state.session.leave_when_idle = True
                    LOGGER.info("Resumed guild %s without its stay rules: the bot-wide cap is full", guild.id)
        tracks = [self._saved_track(t) for t in ([saved["current"]] if saved["current"] else []) + saved["queue"]]
        if saved["current"]:
            first = tracks[0]
            first.picked_up = True  # carries on: not announced as a new song
            if not first.is_live and saved["position"] > 1:
                first.start_at = saved["position"]
        state.queue.extend(tracks)
        state.start_paused = bool(saved.get("paused")) and bool(saved["current"])
        await self.start_playback_if_needed(guild)
        resumed.append(guild.id)
        LOGGER.info("Picked the music back up in guild %s (%s tracks) after a restart", guild.id, len(tracks))
        text_channel = self.bot.get_channel(state.text_channel_id) if state.text_channel_id else None
        if saved["current"] and isinstance(text_channel, discord.abc.Messageable):
            try:
                await text_channel.send(f"🎶 Back after a quick restart, picking up **{discord.utils.escape_markdown(tracks[0].title)}** where it left off.",
                                        allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    # ---------- settings / state ----------

    def get_music_settings(self, guild_id: int) -> dict[str, Any]:
        settings = get_guild_settings(self.bot.storage_path, guild_id)
        default_volume = int(settings.get("music_default_volume", 50))
        return {
            "dj_enabled": bool(settings.get("music_dj_enabled", False)),
            "dj_role_name": str(settings.get("music_dj_role_name", "dj")),
            "default_volume": max(0, min(default_volume, 100)),
            "autoplay": bool(settings.get("music_autoplay", False)),
        }

    def get_state(self, guild_id: int) -> GuildMusicState:
        if guild_id not in self.guild_states:
            config = self.get_music_settings(guild_id)
            self.guild_states[guild_id] = GuildMusicState(
                guild_id=guild_id,
                volume=config["default_volume"] / 100,
            )
        return self.guild_states[guild_id]

    def reset_session_volume(self, guild_id: int) -> None:
        state = self.get_state(guild_id)
        config = self.get_music_settings(guild_id)
        state.volume = config["default_volume"] / 100

    def _get_connect_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._connect_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._connect_locks[guild_id] = lock
        return lock

    # ---------- access checks ----------

    def member_is_djadmin(self, member: discord.Member) -> bool:
        """Members of the configured djadmin role may always control music
        playback, regardless of DJ mode."""
        role_id = get_music_djadmin_role_id(self.bot.storage_path, member.guild.id)
        if role_id is None:
            return False
        return any(role.id == role_id for role in member.roles)

    async def ensure_bot_channel_allowed(self, interaction: discord.Interaction) -> tuple[bool, str | None]:
        """Lighter check for commands that don't touch live playback (playlists, savenow).
        Used as a personal app outside a server with the bot, there are no bot
        channels to keep to: which commands run there is utils/user_app.py's call."""
        guild = home_guild(interaction)
        if guild is None or interaction.channel is None:
            return True, None

        if not is_bot_channel(self.bot.storage_path, guild.id, interaction.channel.id):
            settings = get_guild_settings(self.bot.storage_path, guild.id)
            bot_channels = settings.get("bot_channels", []) or []
            if bot_channels:
                mentions = ", ".join(f"<#{channel_id}>" for channel_id in bot_channels)
                return False, f"This command can only be used in {mentions}."
            return False, "This command is not allowed in this channel."

        return True, None

    async def ensure_music_allowed(
        self, interaction: discord.Interaction, *, require_voice: bool = False, adds: bool = False, moves: bool = False
    ) -> tuple[bool, str | None]:
        """Full check for commands that control or add to the live queue: bot-channel + DJ mode.

        `require_voice` is for commands that alter live playback (skip, stop,
        volume, ...): while the bot is connected, the invoker must be sitting in
        its voice channel - the same rule the remote enforces - so someone
        outside voice can't kill everyone else's music. When the bot isn't
        connected there's no live playback to protect and each command's own
        "nothing playing" path answers."""
        if home_guild(interaction) is None:  # the bot's DMs, or a server without the bot
            return False, "Music only works in a server that has the bot."
        allowed, reason = await self.ensure_bot_channel_allowed(interaction)
        if not allowed:
            return allowed, reason

        member = interaction.user
        if require_voice and isinstance(member, discord.Member):
            voice_client = interaction.guild.voice_client
            if voice_client is not None and voice_client.is_connected() and voice_client.channel is not None:
                if member.voice is None or member.voice.channel != voice_client.channel:
                    return False, f"You need to be in {voice_client.channel.mention} to control playback."
        if (require_voice or adds or moves) and isinstance(member, discord.Member):
            # adding a song from another channel would move the bot there: only "everyone" sessions allow that (audit 5, F-235)
            voice_client = interaction.guild.voice_client
            elsewhere = (voice_client is not None and voice_client.channel is not None
                         and (member.voice is None or member.voice.channel != voice_client.channel))
            refusal = self.session_refusal(member, adds=adds and not require_voice and not elsewhere)
            if refusal and adds and elsewhere and self.session_refusal(member, adds=True) is None:
                refusal = f"An automation is running the music in {voice_client.channel.mention}: join that channel to add songs."
            if refusal:
                return False, refusal

        config = self.get_music_settings(interaction.guild.id)
        if not config["dj_enabled"]:
            return True, None

        if not isinstance(member, discord.Member):
            return False, "Unable to validate your roles."

        if self.member_is_djadmin(member):
            return True, None

        if discord.utils.get(member.roles, name=config["dj_role_name"]):
            return True, None

        return False, f"DJ mode is enabled. You need the `{config['dj_role_name']}` role."

    def session_refusal(self, member: discord.Member, *, adds: bool = False) -> str | None:
        """Why this member may not change music an automation is running (its
        author chose who may), or None. Manage Server and the DJ admin role can
        always change it, so a session can never get stuck."""
        state = self.guild_states.get(member.guild.id)
        session = state.session if state is not None else None
        if session is None or session.control == "everyone":
            return None
        if member.id == member.guild.owner_id or member.guild_permissions.manage_guild or self.member_is_djadmin(member):
            return None
        if adds and session.control == "queue":
            return None
        if session.control == "queue":
            return (f"An automation ({session.automation_name}) is running the music here: you can add songs, but only people "
                    "who can manage the server or have the DJ admin role can change what's playing.")
        return (f"An automation ({session.automation_name}) is running the music here, and only people who can manage the "
                "server or have the DJ admin role can change it.")

    def remember_text_channel(self, state: GuildMusicState, channel_id: int | None) -> None:
        """Where "Now Playing" goes from now on. A session an automation started
        keeps the channel its author picked (or none), whoever queues next."""
        if state.session is None:
            state.text_channel_id = channel_id

    def forget_text_channel_if_forbidden(self, state: GuildMusicState, error: discord.HTTPException) -> None:
        """The bot lost access to the channel its music posts go to: stop posting there for
        this session instead of failing on every track. The next /play from a channel it
        can use sets a new one."""
        if isinstance(error, discord.Forbidden) and state.text_channel_id is not None:
            LOGGER.info("Stopped music posts in channel %s (guild %s): no access", state.text_channel_id, state.guild_id)
            state.text_channel_id = None

    def check_remote_access(self, interaction: discord.Interaction) -> tuple[bool, str | None]:
        """Gate for the music remote: the bot must be in voice, the user must be
        sitting in that same channel, and DJ mode (djadmin override included)
        still applies. Re-checked on every button press, not just on open."""
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            return False, "The music remote can only be used in a server."

        voice_client = guild.voice_client
        if voice_client is None or not voice_client.is_connected() or voice_client.channel is None:
            return False, "I'm not connected to a voice channel right now."

        if member.voice is None or member.voice.channel != voice_client.channel:
            return False, f"You need to be in {voice_client.channel.mention} to use the music remote."

        config = self.get_music_settings(guild.id)
        if (
            config["dj_enabled"]
            and not self.member_is_djadmin(member)
            and not discord.utils.get(member.roles, name=config["dj_role_name"])
        ):
            return False, f"DJ mode is enabled. You need the `{config['dj_role_name']}` role."

        refusal = self.session_refusal(member)
        if refusal:
            return False, refusal
        return True, None

    async def ensure_user_voice_channel(
        self,
        interaction: discord.Interaction,
    ) -> discord.VoiceChannel | discord.StageChannel | None:
        if not isinstance(interaction.user, discord.Member):
            return None
        voice_state = interaction.user.voice
        if voice_state is None or voice_state.channel is None:
            return None
        return voice_state.channel

    async def ensure_voice_client(
        self,
        interaction: discord.Interaction,
        target_channel: discord.VoiceChannel | discord.StageChannel,
    ) -> discord.VoiceClient:
        assert interaction.guild is not None
        return await self.connect_to_channel(interaction.guild, target_channel, text_channel_id=interaction.channel_id)

    @staticmethod
    def check_can_join(guild: discord.Guild, channel: discord.VoiceChannel | discord.StageChannel) -> None:
        """Raise with a plain reason when the bot can't enter a voice channel. Discord doesn't answer a join it
        refuses, so without this the bot would wait and then report a timeout."""
        me = guild.me
        if me is None:
            return
        permissions = channel.permissions_for(me)
        missing = [name for name, held in (("View Channel", permissions.view_channel), ("Connect", permissions.connect)) if not held]
        if missing:
            raise RuntimeError(
                f"I'm not allowed to join {channel.mention}. I need {' and '.join(missing)} there: "
                "check the channel's permissions for me and for @everyone."
            )
        limit = getattr(channel, "user_limit", 0) or 0
        if limit and len(channel.members) >= limit and not permissions.move_members:
            raise RuntimeError(f"{channel.mention} is full.")

    async def connect_to_channel(
        self,
        guild: discord.Guild,
        target_channel: discord.VoiceChannel | discord.StageChannel,
        *,
        text_channel_id: int | None = None,
    ) -> discord.VoiceClient:
        """Join or move to a voice channel, refusing to leave a channel where
        music is playing. `text_channel_id` is where announcements go; a caller
        with no text channel (the website) leaves the previous one in place."""
        async with self._get_connect_lock(guild.id):
            voice_client = guild.voice_client
            state = self.get_state(guild.id)

            def remember_text_channel() -> None:
                if text_channel_id is not None:
                    self.remember_text_channel(state, text_channel_id)

            if voice_client is None:
                self.check_can_join(guild, target_channel)
                self.reset_session_volume(guild.id)
                remember_text_channel()
                try:
                    voice_client = await asyncio.wait_for(
                        target_channel.connect(self_deaf=True), timeout=VOICE_CONNECT_TIMEOUT_SECONDS
                    )
                except asyncio.TimeoutError as exc:
                    # the cancelled attempt leaves a half-made voice client behind, and the next join would mistake
                    # it for a real connection
                    stale = guild.voice_client
                    if stale is not None:
                        try:
                            await stale.disconnect(force=True)
                        except Exception:
                            LOGGER.debug("Could not clear the unfinished voice connection in guild %s", guild.id, exc_info=True)
                    raise RuntimeError("Timed out connecting to that voice channel.") from exc
                except discord.ClientException as exc:
                    raise RuntimeError(str(exc)) from exc
                except discord.Forbidden as exc:
                    raise RuntimeError("I don't have permission to join that voice channel.") from exc

                if isinstance(target_channel, discord.StageChannel):
                    try:
                        await guild.me.edit(suppress=False)
                    except discord.HTTPException:
                        pass

                return voice_client

            if voice_client.channel == target_channel:
                remember_text_channel()
                return voice_client

            if voice_client.is_playing() or voice_client.is_paused():
                raise RuntimeError("I am already playing music in another voice channel.")

            self.check_can_join(guild, target_channel)
            self.reset_session_volume(guild.id)
            remember_text_channel()
            try:
                await asyncio.wait_for(voice_client.move_to(target_channel), timeout=VOICE_CONNECT_TIMEOUT_SECONDS)
            except asyncio.TimeoutError as exc:
                raise RuntimeError("Timed out moving to that voice channel.") from exc
            return voice_client

    # ---------- extraction ----------

    def effective_queue_limit(self, guild_id: int) -> int:
        """The guild's configured queue cap, bounded by the global hard cap."""
        guild_cap = get_music_max_queue_length(self.bot.storage_path, guild_id)
        return min(MAX_QUEUE_SIZE, guild_cap) if guild_cap else MAX_QUEUE_SIZE

    def effective_max_track_seconds(self, guild_id: int | None) -> int:
        """The guild's configured track length cap, bounded by the global 3h cap.
        No guild context (personal playlist edits) means the global cap only."""
        if guild_id is None:
            return MAX_TRACK_LENGTH_SECONDS
        guild_cap = get_music_max_track_seconds(self.bot.storage_path, guild_id)
        return min(MAX_TRACK_LENGTH_SECONDS, guild_cap) if guild_cap else MAX_TRACK_LENGTH_SECONDS

    def _check_live_allowed(self, track: Track, guild_id: int | None) -> None:
        if track.is_live and guild_id is not None and not music_allows_live(self.bot.storage_path, guild_id):
            raise RuntimeError("That's a livestream, and this server doesn't allow livestreams.")

    @staticmethod
    def _live_keeps_going(track: Track, played: float) -> bool:
        """Whether a livestream that stopped is worth picking up again: not when it
        has dropped after a short play MAX_LIVE_DROPS times in a row."""
        track.live_drops = 0 if played >= LIVE_STEADY_SECONDS else track.live_drops + 1
        if track.live_drops > MAX_LIVE_DROPS:
            LOGGER.warning("Livestream %s kept dropping; not picking it up again", track.webpage_url)
            return False
        return True

    def live_refusal(self, track: Track, guild_id: int) -> str | None:
        """Why a track can't play here because it is a livestream, or None. The player
        asks this too: most routes (saved playlists, autoplay, automations, the web
        player) only learn a track is live when its link is fetched."""
        if track.is_live and not music_allows_live(self.bot.storage_path, guild_id):
            return f"`{track.title}` is a livestream, and this server doesn't allow livestreams."
        return None

    def length_refusal(self, track: Track, guild_id: int) -> str | None:
        """Why a track is too long to play here, or None. The player asks this for every
        track, so songs from a saved playlist or the website keep the server's limit too (audit 5, F-263)."""
        if track.is_live or not track.duration:
            return None
        max_seconds = self.effective_max_track_seconds(guild_id)
        if track.duration <= max_seconds:
            return None
        if max_seconds == MAX_TRACK_LENGTH_SECONDS:
            return f"`{track.title}` is longer than 3 hours."
        return f"`{track.title}` is longer than this server's limit of {max_seconds // 60} minute(s)."

    @staticmethod
    def adult_refusal(track: Track, voice_channel: Any) -> str | None:
        """Why an age-restricted track can't play here, or None (utils/content_filter.py)."""
        if not track.adult:
            return None
        if track.requested_in_nsfw is not False and content_filter.channel_allows_adult(voice_channel):
            return None
        if track.requested_in_nsfw is None:  # the web player, a saved playlist or a DM: only the voice channel counts
            return f"`{track.title}` is age-restricted. It only plays in a voice channel marked age-restricted."
        return (f"`{track.title}` is age-restricted. It only plays when both the channel it was asked for in "
                "and the voice channel are marked age-restricted.")

    def _note_where_asked(self, interaction: discord.Interaction, tracks: list[Track], voice_channel: Any) -> None:
        """Remember whether each track was asked for in an NSFW place, and refuse
        a track already known to be age-restricted that can't play here."""
        allowed = content_filter.channel_allows_adult(interaction.channel)
        for track in tracks:
            track.requested_in_nsfw = allowed
        for track in tracks:
            refusal = self.adult_refusal(track, voice_channel)
            if refusal:
                raise RuntimeError(refusal)

    def _check_track_length(self, track: Track, guild_id: int | None) -> None:
        max_seconds = self.effective_max_track_seconds(guild_id)
        if track.duration and track.duration > max_seconds:
            if max_seconds == MAX_TRACK_LENGTH_SECONDS:
                raise RuntimeError("That track is longer than 3 hours.")
            raise RuntimeError(
                f"That track is longer than this server's limit of {max_seconds // 60} minute(s)."
            )

    async def extract_track(
        self,
        query: str,
        *,
        requester: discord.abc.User | discord.Member,
        guild_id: int | None = None,
    ) -> Track:
        query = (query or "").strip()
        if not query:
            raise RuntimeError("Give me a song name, video title, or link.")
        if len(query) > MAX_QUERY_LENGTH:
            raise RuntimeError("That query is too long.")

        if is_probably_url(query) and not is_allowed_media_url(query):
            raise RuntimeError(
                "I can only play direct links from YouTube, SoundCloud, Bandcamp, or Vimeo. "
                "Try searching by name instead."
            )

        loop = asyncio.get_running_loop()

        def _extract() -> dict[str, Any]:
            with yt_dlp.YoutubeDL(YTDL_OPTIONS) as ydl:
                payload = query if is_probably_url(query) else f"ytsearch1:{query}"
                data = ydl.extract_info(payload, download=False)

            if data is None:
                raise RuntimeError("No results found.")

            if "entries" in data:
                entries = [entry for entry in data["entries"] if entry]
                if not entries:
                    raise RuntimeError("No results found.")
                data = entries[0]

            return data

        info = await self._run_extraction(loop, _extract)
        track = Track.from_extracted_info(info, requester=requester)

        self._check_live_allowed(track, guild_id)
        self._check_track_length(track, guild_id)

        if not track.webpage_url:
            raise RuntimeError("I could not resolve a playable track.")

        return track

    async def search_tracks(self, query: str, *, count: int = SEARCH_RESULT_COUNT) -> list[Track]:
        query = (query or "").strip()
        if not query:
            raise RuntimeError("Give me something to search for.")
        if len(query) > MAX_QUERY_LENGTH:
            raise RuntimeError("That query is too long.")
        if is_probably_url(query):
            raise RuntimeError("Use `/music play` for direct links. `/music search` is for text queries.")

        loop = asyncio.get_running_loop()

        def _search() -> list[dict[str, Any]]:
            with yt_dlp.YoutubeDL(YTDL_OPTIONS) as ydl:
                data = ydl.extract_info(f"ytsearch{count}:{query}", download=False)
            entries = [entry for entry in (data or {}).get("entries", []) if entry]
            return entries

        entries = await self._run_extraction(loop, _search)
        if not entries:
            raise RuntimeError("No results found.")

        return [Track.from_extracted_info(entry) for entry in entries]

    async def refresh_stream_url(self, track: Track) -> str:
        # A stored track (queue, playlist, an old import) is checked again
        # before anything is fetched for it.
        if not is_allowed_media_url(track.webpage_url or ""):
            raise RuntimeError("That track's link is not from a site I can play.")
        loop = asyncio.get_running_loop()

        def _refresh() -> str:
            with yt_dlp.YoutubeDL(YTDL_OPTIONS) as ydl:
                info = ydl.extract_info(track.webpage_url, download=False)

            if info is None:
                raise RuntimeError("Could not refresh the track URL.")

            if "entries" in info:
                entries = [entry for entry in info["entries"] if entry]
                if not entries:
                    raise RuntimeError("Could not refresh the track URL.")
                info = entries[0]

            if track.is_live and not info.get("is_live"):
                # the stream is over: don't fall back on playing its recording from the start
                raise RuntimeError("The livestream has ended.")
            stream_url = info.get("url")
            if not stream_url:
                raise RuntimeError("Could not get a stream URL.")
            return str(stream_url), bool(info.get("is_live")), int(info.get("age_limit") or 0) >= 18

        stream_url, track.is_live, track.adult = await self._run_extraction(loop, _refresh)
        track.stream_url = stream_url
        track.stream_url_fetched_at = time.monotonic()
        return stream_url

    async def _run_extraction(self, loop: asyncio.AbstractEventLoop, func) -> Any:
        # The semaphore is released when the worker thread actually finishes,
        # not when we stop waiting: a timeout can only abandon the thread, and
        # releasing early would let real concurrency exceed the cap under
        # repeated timeouts. shield() keeps wait_for from cancelling the
        # executor future so the done callback fires at true completion.
        await self._extraction_semaphore.acquire()
        try:
            future = loop.run_in_executor(None, func)
        except BaseException:
            self._extraction_semaphore.release()
            raise

        def _on_done(done_future: asyncio.Future) -> None:
            self._extraction_semaphore.release()
            if not done_future.cancelled():
                done_future.exception()  # retrieve, so abandoned failures don't log "never retrieved"

        future.add_done_callback(_on_done)
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout=EXTRACTION_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as exc:
            raise RuntimeError("That took too long to look up. Try again in a moment.") from exc
        except yt_dlp.utils.DownloadError as exc:
            raise RuntimeError("I couldn't fetch that. Double check the link or try a different search.") from exc

    async def create_source(self, track: Track, volume: float, *, start_at: float = 0.0) -> discord.PCMVolumeTransformer:
        stream_url_is_fresh = (
            track.stream_url is not None
            and track.stream_url_fetched_at is not None
            and (time.monotonic() - track.stream_url_fetched_at) < STREAM_URL_TTL_SECONDS
        )
        stream_url = track.stream_url if stream_url_is_fresh else await self.refresh_stream_url(track)
        before_options = FFMPEG_BEFORE_OPTIONS + (f" -ss {start_at:.2f}" if start_at > 0 else "")
        audio = discord.FFmpegPCMAudio(
            stream_url,
            before_options=before_options,
            options=FFMPEG_OPTIONS,
        )
        return PositionedSource(audio, volume=volume, offset=max(0.0, start_at))

    # ---------- position and seeking ----------

    def playback_position(self, guild: discord.Guild) -> float | None:
        """Seconds into the current track, or None if nothing is loaded."""
        voice_client = guild.voice_client
        state = self.guild_states.get(guild.id)
        if voice_client is None or state is None or state.current is None:
            return None
        position = getattr(getattr(voice_client, "source", None), "position", None)
        if position is None:
            return None
        return min(float(position), float(state.current.duration)) if state.current.duration else float(position)

    def seek(self, guild: discord.Guild, seconds: int) -> Track:
        """Restart the current track at `seconds`. The player loop sees
        `seek_to`, replays the same track from there and skips the announcement."""
        voice_client = guild.voice_client
        state = self.get_state(guild.id)
        if voice_client is None or state.current is None or not (voice_client.is_playing() or voice_client.is_paused()):
            raise RuntimeError("Nothing is playing.")
        track = state.current
        if track.is_live:
            raise RuntimeError("This is a livestream, so it can't be seeked.")
        if not track.duration:
            raise RuntimeError("This track has no known length, so it can't be seeked.")
        if not 0 <= seconds < track.duration:
            raise RuntimeError(f"Pick a time between 0:00 and {format_duration(track.duration)}.")
        state.seek_to = float(seconds)
        voice_client.stop()
        return track

    # ---------- autoplay and playlist links ----------

    async def _flat_entries(self, url: str, limit: int) -> list[dict[str, Any]]:
        """The first `limit` entries of a playlist-like URL, without resolving
        each one (one request instead of one per track)."""
        options = {**YTDL_OPTIONS, "noplaylist": False, "extract_flat": "in_playlist", "playlistend": limit}

        def _extract() -> list[dict[str, Any]]:
            with yt_dlp.YoutubeDL(options) as ydl:
                data = ydl.extract_info(url, download=False)
            return [entry for entry in (data or {}).get("entries") or [] if entry]

        return await self._run_extraction(asyncio.get_running_loop(), _extract)

    async def extract_playlist_songs(self, url: str, limit: int) -> list[dict[str, Any]]:
        """Songs of a YouTube/SoundCloud/Bandcamp playlist link, as stored
        playlist entries. Raises RuntimeError with a message for the user."""
        url = (url or "").strip()
        if not is_probably_url(url) or len(url) > MAX_QUERY_LENGTH:
            raise RuntimeError("Paste the link to a playlist.")
        if not is_allowed_media_url(url):
            raise RuntimeError("I can only import playlists from YouTube, SoundCloud, Bandcamp, or Vimeo.")
        songs = [song for song in (flat_entry_to_song(entry) for entry in await self._flat_entries(url, limit)) if song]
        if not songs:
            raise RuntimeError("I couldn't find any songs at that link. Is it a public playlist?")
        return songs

    async def find_related_track(self, track: Track, exclude: set[str], guild_id: int | None = None) -> Track | None:
        """A track to follow `track` with: the next unplayed entry of its
        YouTube mix, or for other sites a search for more by the same uploader."""
        key = track_key(track.webpage_url)
        if key.startswith("yt:"):
            video_id = key[3:]
            source = f"https://www.youtube.com/watch?v={video_id}&list=RD{video_id}"
        else:
            source = f"ytsearch{AUTOPLAY_CANDIDATES}:{track.uploader or track.title}"
        max_seconds = self.effective_max_track_seconds(guild_id)
        for entry in await self._flat_entries(source, AUTOPLAY_CANDIDATES):
            song = flat_entry_to_song(entry)
            if song is None or track_key(song["webpage_url"]) in exclude:
                continue
            if track.title.lower() in song["title"].lower():
                continue  # the same song again, uploaded somewhere else
            if song["duration"] and song["duration"] > max_seconds:
                continue
            found = Track.from_storage_dict(song)
            found.requested_by_name = AUTOPLAY_REQUESTER
            return found
        return None

    async def _autoplay_track(self, guild: discord.Guild, state: GuildMusicState) -> Track | None:
        """What to play now that the queue has run out, if this server has
        autoplay on and someone is still listening. Never raises."""
        autoplay = state.autoplay if state.autoplay is not None else self.get_music_settings(guild.id)["autoplay"]
        if state.last_track is None or not autoplay:
            return None
        channel = getattr(guild.voice_client, "channel", None)
        if channel is None:
            return None
        # A session told to stay with nobody there keeps going for nobody: its author chose that.
        stays_alone = state.session is not None and not state.session.leave_when_empty
        if not stays_alone and not any(not member.bot for member in channel.members):
            return None
        try:
            return await self.find_related_track(state.last_track, set(state.recent_keys), guild.id)
        except Exception as exc:  # noqa: BLE001 - autoplay is a nicety; a failed lookup just ends the session
            LOGGER.warning("Autoplay lookup failed in guild %s: %s", guild.id, exc)
            return None

    # ---------- queue management ----------

    async def enqueue_tracks(self, guild_id: int, tracks: list[Track]) -> tuple[GuildMusicState, int]:
        state = self.get_state(guild_id)
        limit = self.effective_queue_limit(guild_id)
        added = 0
        for track in tracks:
            if len(state.queue) >= limit:
                break
            state.queue.append(track)
            added += 1
        return state, added

    async def connect_and_enqueue(self, interaction: discord.Interaction, tracks: list[Track]) -> int:
        """Connect to the requester's voice channel and enqueue already-known tracks
        (no extraction needed - used for playlist playback)."""
        allowed, reason = await self.ensure_music_allowed(interaction, adds=True)
        if not allowed:
            raise RuntimeError(reason or "Not allowed.")

        channel = await self.ensure_user_voice_channel(interaction)
        if channel is None:
            raise RuntimeError("You need to join a voice channel first.")

        await self.ensure_voice_client(interaction, channel)
        allowed = content_filter.channel_allows_adult(interaction.channel)
        for track in tracks:  # saved tracks aren't known to be age-restricted until they play
            track.requested_in_nsfw = allowed
        state, added = await self.enqueue_tracks(interaction.guild_id, tracks)
        self.remember_text_channel(state, interaction.channel_id)

        guild = interaction.guild
        if guild is not None:
            await self.start_playback_if_needed(guild)

        return added

    async def resolve_and_queue(
        self,
        interaction: discord.Interaction,
        query: str,
        *,
        requester: discord.abc.User | discord.Member,
    ) -> tuple[Track, bool]:
        """Full /play pipeline: gate checks, connect, extract, enqueue.

        Returns (track, started_now).
        """
        allowed, reason = await self.ensure_music_allowed(interaction, adds=True)
        if not allowed:
            raise RuntimeError(reason or "Not allowed.")

        channel = await self.ensure_user_voice_channel(interaction)
        if channel is None:
            raise RuntimeError("You need to join a voice channel first.")

        await self.ensure_voice_client(interaction, channel)
        track = await self.extract_track(query, requester=requester, guild_id=interaction.guild_id)
        self._note_where_asked(interaction, [track], channel)

        state, added = await self.enqueue_tracks(interaction.guild_id, [track])
        if added == 0:
            raise RuntimeError(f"The queue is full. Maximum size is {self.effective_queue_limit(interaction.guild_id)}.")
        self.remember_text_channel(state, interaction.channel_id)

        started_now = state.current is None and len(state.queue) == 1

        guild = interaction.guild
        if guild is not None:
            await self.start_playback_if_needed(guild)

        return track, started_now

    async def queue_track_and_report(
        self,
        interaction: discord.Interaction,
        track: Track,
        *,
        followup: bool = False,
    ) -> None:
        """Used by the search-results dropdown: queue an already-resolved track and report back."""
        try:
            allowed, reason = await self.ensure_music_allowed(interaction, adds=True)
            if not allowed:
                raise RuntimeError(reason or "Not allowed.")

            channel = await self.ensure_user_voice_channel(interaction)
            if channel is None:
                raise RuntimeError("You need to join a voice channel first.")

            await self.ensure_voice_client(interaction, channel)
            self._check_live_allowed(track, interaction.guild_id)
            self._check_track_length(track, interaction.guild_id)
            self._note_where_asked(interaction, [track], channel)
            track.requested_by_id = interaction.user.id
            track.requested_by_name = str(interaction.user)
            state, added = await self.enqueue_tracks(interaction.guild_id, [track])
            if added == 0:
                raise RuntimeError(f"The queue is full. Maximum size is {self.effective_queue_limit(interaction.guild_id)}.")
            self.remember_text_channel(state, interaction.channel_id)

            started_now = state.current is None and len(state.queue) == 1

            guild = interaction.guild
            if guild is not None:
                await self.start_playback_if_needed(guild)

            embed = self.bot.embeds.success_embed(
                "Now Playing" if started_now else "Queued",
                f"[{track.title}]({track.webpage_url})",
            )
        except RuntimeError as exc:
            embed = self.bot.embeds.error_embed("Could Not Queue Track", str(exc))

        send = interaction.followup.send if followup else interaction.response.send_message
        await send(embed=embed)

    async def start_playback_if_needed(self, guild: discord.Guild) -> None:
        state = self.get_state(guild.id)
        if state.playback_task and not state.playback_task.done():
            return
        state.playback_task = asyncio.create_task(self.player_loop(guild.id), name=f"music-player-{guild.id}")

    async def schedule_idle_disconnect(self, guild_id: int) -> None:
        state = self.get_state(guild_id)

        if state.idle_disconnect_task and not state.idle_disconnect_task.done():
            state.idle_disconnect_task.cancel()

        if state.session is not None and not state.session.leave_when_idle:
            return  # an automation told this session to stay with an empty queue

        async def _idle_disconnect() -> None:
            try:
                await asyncio.sleep(IDLE_DISCONNECT_SECONDS)
                guild = self.bot.get_guild(guild_id)
                if guild is None or guild.voice_client is None:
                    return
                if guild.voice_client.is_playing() or guild.voice_client.is_paused():
                    return
                if state.session is not None and not state.session.leave_when_idle:
                    return

                state.leave_reason = "idle"
                state.clear_queue()
                self.reset_session_volume(guild_id)
                await guild.voice_client.disconnect(force=False)

                text_channel = self.bot.get_channel(state.text_channel_id) if state.text_channel_id else None
                if isinstance(text_channel, discord.abc.Messageable):
                    try:  # best-effort, like the Now Playing post: the bot may have lost access to the channel
                        await self.bot.embeds.info(
                            text_channel,
                            "Disconnected",
                            "Left the voice channel because the queue stayed empty.",
                        )
                    except discord.HTTPException as error:
                        LOGGER.info("Could not post the idle disconnect in %s: %s", state.text_channel_id, error)
            except asyncio.CancelledError:
                pass
            finally:
                state.idle_disconnect_task = None

        state.idle_disconnect_task = asyncio.create_task(_idle_disconnect(), name=f"idle-disconnect-{guild_id}")

    @staticmethod
    def _start_playing(voice_client: discord.VoiceProtocol, source: discord.AudioSource, after) -> None:
        """voice_client.play(), recovering from an orphaned player.

        If a previous player loop died (e.g. an exception after play() had
        already started ffmpeg), the voice client is still "playing" with
        nobody tracking it. play() then raises "Already playing audio" for
        every track. Stop the orphan and try once more instead of dropping
        the whole queue one track at a time.
        """
        try:
            voice_client.play(source, after=after)
        except discord.ClientException as exc:
            if "already playing" not in str(exc).lower():
                raise
            LOGGER.warning("Voice client had an orphaned player; stopping it and retrying")
            voice_client.stop()
            voice_client.play(source, after=after)

    @staticmethod
    def _ffmpeg_returncode(source: discord.AudioSource) -> int | None:
        """Exit code of the ffmpeg process behind ``source``, or None if unknown."""
        inner = getattr(source, "original", source)
        process = getattr(inner, "_process", None)
        poll = getattr(process, "poll", None)
        if poll is None:
            return None
        try:
            code = poll()
        except Exception:  # pragma: no cover - defensive; Popen.poll shouldn't raise
            return None
        return code if isinstance(code, int) else None

    @classmethod
    def _playback_failed(cls, source: discord.AudioSource, started_at: float, after_error: list[Exception]) -> bool:
        """Decide whether a track that just "finished" actually failed to stream."""
        if after_error:
            return True
        returncode = cls._ffmpeg_returncode(source)
        if returncode is not None and returncode > 0:
            return True
        if returncode == 0:
            # ffmpeg ran to completion: a genuinely short clip, not a failure.
            return False
        return (time.monotonic() - started_at) < PLAYBACK_FAST_FAIL_SECONDS

    async def player_loop(self, guild_id: int) -> None:
        state = self.get_state(guild_id)

        try:
            while True:
                guild = self.bot.get_guild(guild_id)
                if guild is None:
                    state.clear_queue()
                    return

                voice_client = guild.voice_client
                if voice_client is None or not voice_client.is_connected():
                    state.clear_queue()
                    return

                if not state.queue:
                    state.current = None
                    related = await self._autoplay_track(guild, state)
                    if state.queue:
                        continue  # someone queued a song while autoplay was looking
                    if related is None:
                        hooks.music_queue_ended(self.bot, guild, getattr(voice_client, "channel", None))
                        hooks.after(self.bot, guild, "music", "queue_ended", channel=getattr(voice_client, "channel", None), music=True)
                        await self.schedule_idle_disconnect(guild_id)
                        return
                    if state.last_track is not None:  # asked for where the song it follows was
                        related.requested_in_nsfw = state.last_track.requested_in_nsfw
                    state.queue.append(related)
                    continue

                if state.idle_disconnect_task and not state.idle_disconnect_task.done():
                    state.idle_disconnect_task.cancel()

                track = state.queue.popleft()
                state.current = track
                # A seek replays the same track from a new position; a livestream picked up again carries on.
                start_at, track.start_at = track.start_at, 0.0
                resumed = start_at > 0 or track.picked_up
                track.picked_up = False

                text_channel = self.bot.get_channel(state.text_channel_id) if state.text_channel_id else None

                try:
                    source = await self.create_source(track, state.volume, start_at=start_at)
                except Exception as exc:
                    LOGGER.exception("Failed to create audio source for %s", track.webpage_url, exc_info=exc)
                    state.current = None
                    if isinstance(text_channel, discord.abc.Messageable):
                        try:  # best-effort, like the Now Playing post: the queue goes on either way (audit 5, F-202)
                            await self.bot.embeds.error(
                                text_channel,
                                "Playback Error",
                                f"Could not play `{track.title}`. Skipping it.",
                            )
                        except discord.HTTPException as error:
                            LOGGER.info("Could not post a playback error in %s: %s", state.text_channel_id, error)
                            self.forget_text_channel_if_forbidden(state, error)
                    continue

                refusal = (self.adult_refusal(track, getattr(voice_client, "channel", None)) or self.live_refusal(track, guild_id)
                           or self.length_refusal(track, guild_id))
                if refusal:  # learned when its link was fetched just now (a saved playlist, autoplay, an automation, the web player)
                    source.cleanup()
                    state.notice = (int(time.time() * 1000), "Skipped: " + refusal.replace("`", ""), time.monotonic())
                    state.current = None
                    if isinstance(text_channel, discord.abc.Messageable):
                        try:  # best-effort: the queue goes on either way (audit 5, F-202)
                            await self.bot.embeds.warning(text_channel, "Skipped", refusal)
                        except discord.HTTPException as error:
                            LOGGER.info("Could not post a skip notice in %s: %s", state.text_channel_id, error)
                            self.forget_text_channel_if_forbidden(state, error)
                    continue

                finished = asyncio.Event()
                after_error: list[Exception] = []

                def _after(error: Exception | None, _finished: asyncio.Event = finished) -> None:
                    if error:
                        LOGGER.error("Voice playback after-callback error: %s", error)
                        after_error.append(error)
                    self.bot.loop.call_soon_threadsafe(_finished.set)

                try:
                    self._start_playing(voice_client, source, _after)
                    if state.start_paused:  # a session saved while paused comes back paused (audit 5, F-262)
                        state.start_paused = False
                        voice_client.pause()
                except discord.ClientException as exc:
                    LOGGER.warning("Could not start playback for %s: %s", track.webpage_url, exc)
                    source.cleanup()
                    state.current = None
                    continue

                if not resumed:
                    track.playback_attempts += 1
                    key = track_key(track.webpage_url)
                    if key in state.recent_keys:
                        state.recent_keys.remove(key)
                    state.recent_keys.append(key)
                started_at = time.monotonic()

                # Announcing the track is best-effort. If the bot lost send access
                # to the text channel mid-session, audio must keep going: letting
                # this raise would kill the loop while ffmpeg keeps playing, and
                # the next /play would then fail every track with "Already
                # playing audio".
                if isinstance(text_channel, discord.abc.Messageable) and not resumed:
                    try:
                        await self.bot.embeds.send(
                            text_channel,
                            title="Now Playing",
                            description=f"[{track.title}]({track.webpage_url})",
                            fields=[
                                self.bot.embeds.field("Duration", track.duration_label, True),
                                self.bot.embeds.field("Uploader", track.uploader or "Unknown", True),
                                self.bot.embeds.field("Requested By", track.requested_by_name or "Unknown", False),
                            ]
                            + ([self.bot.embeds.field("Web Player", site_link(self.bot, "Control it from your browser", f"/app/{guild_id}"), False)]
                               if site_url(self.bot) else []),
                            thumbnail_url=track.thumbnail,
                        )
                    except discord.HTTPException as exc:
                        LOGGER.warning(
                            "Could not announce track in channel %s (guild %s): %s",
                            state.text_channel_id,
                            guild_id,
                            exc,
                        )
                        self.forget_text_channel_if_forbidden(state, exc)

                if not resumed:
                    hooks.music_track_started(self.bot, guild, getattr(voice_client, "channel", None), track)
                    hooks.after(self.bot, guild, "music", channel=getattr(voice_client, "channel", None), music=True,
                                **hooks.track_details(guild, track))

                await finished.wait()

                finished_track = state.current
                state.current = None

                if state.seek_to is not None:
                    seek_to, state.seek_to = state.seek_to, None
                    if finished_track is not None and not state.skip_requested:
                        finished_track.start_at = max(seek_to, 0.01)
                        state.queue.appendleft(finished_track)
                        continue

                if (
                    finished_track is not None
                    and not state.skip_requested
                    and self._playback_failed(source, started_at, after_error)
                ):
                    if finished_track.playback_attempts < MAX_PLAYBACK_ATTEMPTS:
                        LOGGER.warning(
                            "Playback of %s ended immediately; retrying with a fresh stream URL",
                            finished_track.webpage_url,
                        )
                        finished_track.stream_url = None
                        finished_track.stream_url_fetched_at = None
                        state.queue.appendleft(finished_track)
                    else:
                        LOGGER.warning("Playback of %s failed after %d attempts; skipping", finished_track.webpage_url, finished_track.playback_attempts)
                        if isinstance(text_channel, discord.abc.Messageable):
                            try:
                                await self.bot.embeds.error(
                                    text_channel,
                                    "Playback Error",
                                    f"The stream for `{finished_track.title}` kept failing. Skipping it.",
                                )
                            except discord.HTTPException:
                                pass
                    state.skip_requested = False
                    if guild.voice_client is None or not guild.voice_client.is_connected():
                        state.clear_queue()
                        return
                    continue

                if (
                    finished_track is not None
                    and finished_track.is_live
                    and not state.skip_requested
                    and time.monotonic() - started_at >= LIVE_REPLAY_MIN_SECONDS
                    and self._live_keeps_going(finished_track, time.monotonic() - started_at)
                ):
                    # A livestream doesn't end: ffmpeg stops when YouTube's link
                    # runs out (after a few hours). Play it again with a fresh
                    # link; if the stream really is over, that refresh says so
                    # and the track is skipped.
                    finished_track.stream_url = None
                    finished_track.stream_url_fetched_at = None
                    finished_track.playback_attempts = 0
                    finished_track.picked_up = True
                    state.queue.appendleft(finished_track)
                    state.skip_requested = False
                    if guild.voice_client is None or not guild.voice_client.is_connected():
                        state.clear_queue()
                        return
                    continue

                if finished_track is not None:
                    state.last_track = finished_track
                    if state.skip_requested:  # whoever skipped it: a button, /skip, the website or an automation (B-11)
                        hooks.music_track_skipped(self.bot, guild, getattr(voice_client, "channel", None), finished_track)
                        hooks.after(self.bot, guild, "music", "skipped", channel=getattr(voice_client, "channel", None), music=True,
                                    **hooks.track_details(guild, finished_track))
                    if state.loop_mode == "track" and not state.skip_requested:
                        state.queue.appendleft(finished_track)
                    elif state.loop_mode == "queue":
                        state.queue.append(finished_track)
                state.skip_requested = False

                # If the voice client vanished (kicked/disconnected) while a track was
                # playing, stop the loop instead of looping forever trying to play more.
                if guild.voice_client is None or not guild.voice_client.is_connected():
                    state.clear_queue()
                    return

        except asyncio.CancelledError:
            raise
        finally:
            state.playback_task = None

    def build_queue_embed(self, guild_id: int, *, page: int = 0, per_page: int = 10) -> discord.Embed:
        state = self.get_state(guild_id)

        description = "Nothing is currently playing."
        if state.current:
            description = f"Now playing: [{state.current.title}]({state.current.webpage_url})"

        queue_list = list(state.queue)
        start = page * per_page
        chunk = queue_list[start : start + per_page]

        if queue_list:
            upcoming = "\n".join(
                f"{index}. [{track.title}]({track.webpage_url}) • `{track.duration_label}`"
                for index, track in enumerate(chunk, start=start + 1)
            )
        else:
            upcoming = "The queue is empty."

        max_page = max(0, (len(queue_list) - 1) // per_page)
        loop_label = f" • Loop: {state.loop_mode}" if state.loop_mode != "off" else ""
        web_player = site_link(self.bot, "Open the web player", f"/app/{guild_id}")
        if web_player:
            description += f"\n🌐 {web_player} to see and reorder the queue from your browser."
        return self.bot.embeds.info_embed(
            "Music Queue",
            description,
            fields=[self.bot.embeds.field(f"Up Next ({len(queue_list)} total)", upcoming)],
            footer=f"Page {page + 1}/{max_page + 1} • Volume: {round(state.volume * 100)}%{loop_label}",
        )

    def build_remote_embed(self, guild_id: int) -> discord.Embed:
        state = self.get_state(guild_id)
        guild = self.bot.get_guild(guild_id)
        voice_client = guild.voice_client if guild else None

        fields = []
        thumbnail_url = None
        if state.current is not None:
            paused = bool(voice_client and voice_client.is_paused())
            description = f"{'⏸️ Paused' if paused else '▶️ Playing'}: [{state.current.title}]({state.current.webpage_url})"
            thumbnail_url = state.current.thumbnail
            fields.append(self.bot.embeds.field("Duration", state.current.duration_label, True))
            fields.append(self.bot.embeds.field("Requested By", state.current.requested_by_name or "Unknown", True))
        else:
            description = "Nothing is currently playing."

        fields.append(self.bot.embeds.field("Volume", f"{round(state.volume * 100)}%", True))

        if state.queue:
            preview = list(state.queue)[:3]
            upcoming = "\n".join(
                f"{index}. [{track.title}]({track.webpage_url}) • `{track.duration_label}`"
                for index, track in enumerate(preview, start=1)
            )
            if len(state.queue) > len(preview):
                upcoming += f"\n... and {len(state.queue) - len(preview)} more"
            fields.append(self.bot.embeds.field(f"Up Next ({len(state.queue)})", upcoming, False))

        loop_label = f" • Loop: {state.loop_mode}" if state.loop_mode != "off" else ""
        channel_name = voice_client.channel.name if voice_client and voice_client.channel else "voice"
        web_player = site_link(self.bot, "web player", f"/app/{guild_id}")
        if web_player:
            description += f"\n🌐 The same controls, plus the full queue, are on the {web_player}."
        return self.bot.embeds.info_embed(
            "🎛️ Music Remote",
            description,
            fields=fields,
            footer=f"Only listeners in #{channel_name} can use this remote{loop_label}",
            thumbnail_url=thumbnail_url,
        )

    def build_playlist_embed(self, playlist: dict[str, Any], *, page: int = 0, per_page: int = 10) -> discord.Embed:
        songs = playlist["songs"]
        start = page * per_page
        chunk = songs[start : start + per_page]
        max_page = max(0, (len(songs) - 1) // per_page) if songs else 0

        if chunk:
            body = "\n".join(
                f"{index}. [{song['title']}]({song['webpage_url']}) • {song.get('uploader') or 'Unknown'}"
                for index, song in enumerate(chunk, start=start + 1)
            )
        else:
            body = "This playlist is empty."

        on_site = site_link(self.bot, "View and edit on the website", f"/playlists/{playlist['owner_id']}/{quote(playlist['name'], safe='')}")
        return self.bot.embeds.create(
            title=f"🎵 {playlist['display_name']} ({'Private' if playlist['status'] == 'private' else 'Public'})",
            description=(playlist["description"] or "No description.") + (f"\n🌐 {on_site}" if on_site else ""),
            color=discord.Color.teal(),
            fields=[self.bot.embeds.field(f"Songs ({len(songs)})", body)],
            footer=f"❤️ {len(playlist['likes'])} like(s) • Page {page + 1}/{max_page + 1}",
        )

    async def bot_left_voice(self, guild: discord.Guild, channel: Any) -> str:
        """The bot is out of voice in this server: its automation session (if
        any) is over. Returns why it left (LEAVE_REASONS)."""
        state = self.guild_states.get(guild.id)
        if state is None:
            self._left_hooks(guild, channel, "disconnected")
            return "disconnected"
        reason = state.leave_reason or "disconnected"
        state.leave_reason = None
        state.session = None
        state.autoplay = None
        self._left_hooks(guild, channel, reason)
        return reason

    def _left_hooks(self, guild: discord.Guild, channel: Any, reason: str) -> None:
        hooks.music_left(self.bot, guild, channel, reason)
        hooks.after(self.bot, guild, "music", "left", channel=channel, music=True, values={"music.reason": reason}, facts={"music_reason": reason})

    def queue_cleared(self, guild: discord.Guild | None, member: Any = None) -> None:
        """Someone stopped the music or cleared the queue on purpose (Stop, /stop, /clear,
        the website or an automation): "The queue is cleared" and the Music module's spot (B-11)."""
        if guild is None:
            return
        channel = getattr(guild.voice_client, "channel", None)
        hooks.music_queue_cleared(self.bot, guild, channel, member)
        hooks.after(self.bot, guild, "music", "cleared", channel=channel, member=member, music=True)

    def stop_playback_task(self, guild_id: int) -> None:
        state = self.get_state(guild_id)
        if state.playback_task and not state.playback_task.done():
            state.playback_task.cancel()

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        me = getattr(self.bot, "user", None)
        if me is not None and member.id == me.id:
            if before.channel is not None and after.channel is None:
                await self.bot_left_voice(member.guild, before.channel)
            elif after.channel is not None and after.channel != before.channel:
                # Moved (dragged by a moderator, say) into a channel nobody is in, or joined one that
                # emptied during the handshake (audit 5, F-234). A move or join of the
                # bot's own (join, an automation) holds the connect lock and sets its session
                # right after: wait for it, so a session told to stay is known by then.
                lock = getattr(self, "_connect_locks", {}).get(member.guild.id)
                if lock is not None:
                    async with lock:
                        pass
                await self._leave_if_empty(member.guild)
            return
        if member.bot:
            return

        voice_client = member.guild.voice_client
        if voice_client is None or voice_client.channel is None:
            return

        if before.channel != voice_client.channel and after.channel != voice_client.channel:
            return
        await self._leave_if_empty(member.guild)

    async def _leave_if_empty(self, guild: discord.Guild) -> None:
        """Leave the bot's voice channel when no person is left in it (unless an
        automation told this session to stay)."""
        voice_client = guild.voice_client
        if voice_client is None or voice_client.channel is None:
            return
        non_bot_members = [m for m in voice_client.channel.members if not m.bot]
        if non_bot_members:
            return

        state = self.get_state(guild.id)
        if state.session is not None and not state.session.leave_when_empty:
            return  # an automation told this session to stay when everyone leaves
        state.leave_reason = "empty"
        state.clear_queue()
        self.stop_playback_task(guild.id)
        self.reset_session_volume(guild.id)

        try:
            await voice_client.disconnect(force=False)
        except Exception:
            LOGGER.exception("Failed to disconnect after voice channel emptied.")

    # ---------- automations (utils/automations: the music blocks) ----------

    def _stay_joining(self) -> set[int]:
        """Servers an automation is joining right now with a session that stays: their
        slot under the cap is held from the check until the session is in place."""
        joining = getattr(self, "_stay_joins", None)
        if joining is None:
            joining = self._stay_joins = set()
        return joining

    def stay_sessions(self, *, besides: int | None = None) -> int:
        """Sessions an automation told to stay, across every server, connected right
        now or being joined."""
        counted = set(self._stay_joining())
        for guild_id, state in self.guild_states.items():
            if state.session is None or not state.session.stays:
                continue
            guild = self.bot.get_guild(guild_id)
            voice_client = getattr(guild, "voice_client", None)
            if voice_client is not None and voice_client.is_connected():
                counted.add(guild_id)
        counted.discard(besides)
        return len(counted)

    def stay_cap(self) -> int:
        return bot_settings.get(self.bot.storage_path, "music_stay_sessions")

    async def automation_join(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel | discord.StageChannel,
        *,
        session: AutomationSession,
        when_busy: str = "idle",
        announce_channel_id: int | None = None,
    ) -> str:
        """Join (or move to) `channel` for an automation and remember its rules.
        when_busy says what to do when the bot is already in another channel:
        never move, move if nothing is playing there (as /music join does), move
        if nobody is listening there, or always move. Moving away from music
        that was playing clears its queue. Raises RuntimeError with a reason."""
        if session.leave_when_empty and not any(not m.bot for m in getattr(channel, "members", [])):
            raise RuntimeError(f"Nobody is in {channel.mention}, and this block is set to leave when everyone leaves.")
        reserved = False
        if session.stays:
            cap = self.stay_cap()
            current = self.guild_states.get(guild.id)
            staying_here = current is not None and current.session is not None and current.session.stays
            if not staying_here and self.stay_sessions(besides=guild.id) >= cap:
                raise RuntimeError(
                    f"The bot already has {cap} music session{'s' if cap != 1 else ''} that stay in voice, across all its servers, "
                    "which is all it allows at once. Turn on both \"Leave when\" switches, or try again later."
                )
            if guild.id not in self._stay_joining():
                # Held from here (no await since the check) until the session is in place, so
                # servers joining at the same moment (bot comes online) can't all pass the cap.
                self._stay_joining().add(guild.id)
                reserved = True
        try:
            return await self._automation_join(guild, channel, session=session, when_busy=when_busy, announce_channel_id=announce_channel_id)
        finally:
            if reserved:
                self._stay_joining().discard(guild.id)

    async def _automation_join(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel | discord.StageChannel,
        *,
        session: AutomationSession,
        when_busy: str,
        announce_channel_id: int | None,
    ) -> str:
        state = self.get_state(guild.id)
        voice_client = guild.voice_client
        if voice_client is None or not voice_client.is_connected() or voice_client.channel is None:
            state.session = None  # a fresh connection: an old session's channel rules don't carry over
            voice_client = await self.connect_to_channel(guild, channel)  # takes the connect lock itself
            done = f"Joined {channel.name}"
        else:
            async with self._get_connect_lock(guild.id):
                here = voice_client.channel
                if here == channel:
                    done = f"Already in {channel.name}"
                else:
                    busy = voice_client.is_playing() or voice_client.is_paused() or bool(state.queue) or state.current is not None
                    listening = any(not m.bot for m in here.members)
                    if when_busy == "never":
                        raise RuntimeError(f"The bot is already in {here.mention}.")
                    if when_busy == "idle" and busy:
                        raise RuntimeError(f"The bot is already playing music in {here.mention}.")
                    if when_busy == "empty" and listening:
                        raise RuntimeError(f"People are listening to the bot in {here.mention}.")
                    self.check_can_join(guild, channel)
                    if busy:
                        state.clear_queue()
                        self.stop_playback_task(guild.id)
                        voice_client.stop()
                    self.reset_session_volume(guild.id)
                    try:
                        await asyncio.wait_for(voice_client.move_to(channel), timeout=VOICE_CONNECT_TIMEOUT_SECONDS)
                    except asyncio.TimeoutError as exc:
                        raise RuntimeError("Timed out moving to that voice channel.") from exc
                    done = f"Moved from {here.name} to {channel.name}"
        state.session = session
        state.text_channel_id = announce_channel_id
        if not (voice_client.is_playing() or voice_client.is_paused()) and not state.queue:
            await self.schedule_idle_disconnect(guild.id)  # does nothing when told to stay
        return done

    async def automation_tracks(self, guild: discord.Guild, owner_id: int, *, query: str = "", playlist: str = "",
                                room: int = MAX_QUEUE_SIZE) -> tuple[list[Track], str]:
        """What a Play block plays: a search or link (a playlist link gives its
        songs, a livestream plays live), or a saved playlist: one of whoever
        saved the automation by name, or anyone's public one by its website link."""
        if playlist:
            owner, name = owner_id, playlist.strip()
            match = PLAYLIST_LINK.search(name)
            if match:
                owner, name = int(match.group(1)), unquote(match.group(2))
            try:
                found = playlist_store.get_visible_playlist(self.bot.storage_path, owner, name, viewer_id=owner_id)
            except PlaylistError as exc:
                raise RuntimeError(str(exc)) from exc
            max_seconds = self.effective_max_track_seconds(guild.id)
            tracks = [Track.from_storage_dict(song) for song in found["songs"] if not song.get("duration") or song["duration"] <= max_seconds]
            if not tracks:
                raise RuntimeError(f"The playlist {found['display_name']} has no songs this server lets play.")
            return tracks[:room], f"the playlist {found['display_name']}"
        query = (query or "").strip()
        if is_probably_url(query) and is_playlist_link(query):
            songs = await self.extract_playlist_songs(query, max(1, room))
            max_seconds = self.effective_max_track_seconds(guild.id)
            tracks = [Track.from_storage_dict(song) for song in songs if not song["duration"] or song["duration"] <= max_seconds]
            if not tracks:
                raise RuntimeError("None of the songs at that link are short enough for this server.")
            return tracks, "a playlist link"
        track = await self.extract_track(query, requester=None, guild_id=guild.id)
        return [track], track.title

    async def automation_play(self, guild: discord.Guild, tracks: list[Track], *, when: str = "queue", shuffle: bool = False,
                              requester: str = "An automation") -> str:
        """Queue tracks for an automation. when: queue (at the end), next (before
        the rest of the queue), now (straight away, replacing what's playing) or
        idle (only if nothing is playing or queued)."""
        voice_client = guild.voice_client
        if voice_client is None or not voice_client.is_connected():
            raise RuntimeError("The bot isn't in a voice channel. Put a \"Join a voice channel\" block before this one.")
        state = self.get_state(guild.id)
        if when == "idle" and (state.current is not None or state.queue or voice_client.is_playing() or voice_client.is_paused()):
            return "Something is already playing, so nothing was added"
        tracks = list(tracks)
        if shuffle:
            random.shuffle(tracks)
        room = self.effective_queue_limit(guild.id) - len(state.queue)
        if room <= 0:
            raise RuntimeError(f"The queue is full. Maximum size is {self.effective_queue_limit(guild.id)}.")
        tracks = tracks[:room]
        for track in tracks:
            track.requested_by_id, track.requested_by_name = None, requester
        if when in ("next", "now"):
            state.queue.extendleft(reversed(tracks))
        else:
            state.queue.extend(tracks)
        if when == "now" and (voice_client.is_playing() or voice_client.is_paused()):
            state.skip_requested = True
            voice_client.stop()  # the player loop moves on to what was just put first
        await self.start_playback_if_needed(guild)
        what = tracks[0].title if len(tracks) == 1 else f"{len(tracks)} songs"
        return {"now": f"Playing {what} now", "next": f"Playing {what} next"}.get(when, f"Queued {what}")

    async def automation_control(self, guild: discord.Guild, action: str, value: Any = None) -> str:
        """Skip, pause, resume, stop, shuffle, volume, loop, autoplay or leave, for
        an automation. Doing nothing (nothing playing) is not a failure."""
        voice_client = guild.voice_client
        connected = voice_client is not None and voice_client.is_connected()
        state = self.get_state(guild.id)
        if action == "leave":
            if not connected:
                return "The bot wasn't in a voice channel"
            name = getattr(voice_client.channel, "name", "voice")
            state.leave_reason = "told"
            state.clear_queue()
            self.stop_playback_task(guild.id)
            self.reset_session_volume(guild.id)
            await voice_client.disconnect(force=False)
            return f"Left {name}"
        if not connected:
            return "The bot isn't in a voice channel, so there was nothing to do"
        if action == "skip":
            if not (voice_client.is_playing() or voice_client.is_paused()):
                return "Nothing was playing"
            title = state.current.title if state.current else "the track"
            state.skip_requested = True
            voice_client.stop()
            return f"Skipped {title}"
        if action == "pause":
            if not voice_client.is_playing():
                return "Nothing was playing"
            voice_client.pause()
            return "Paused"
        if action == "resume":
            if not voice_client.is_paused():
                return "Nothing was paused"
            voice_client.resume()
            return "Resumed"
        if action == "stop":
            state.clear_queue()
            self.stop_playback_task(guild.id)
            voice_client.stop()
            self.queue_cleared(guild)
            await self.schedule_idle_disconnect(guild.id)
            return "Stopped the music and cleared the queue"
        if action == "shuffle":
            items = list(state.queue)
            random.shuffle(items)
            state.queue = deque(items)
            return f"Shuffled {len(items)} songs"
        if action == "volume":
            percent = max(0, min(100, int(value)))
            state.volume = percent / 100
            source = getattr(voice_client, "source", None)
            if source is not None and hasattr(source, "volume"):
                source.volume = state.volume
            return f"Volume {percent}%"
        if action == "loop":
            state.loop_mode = value if value in ("off", "track", "queue") else "off"
            return f"Loop: {state.loop_mode}"
        if action == "autoplay":
            state.autoplay = {"on": True, "off": False}.get(value)
            return {"on": "Autoplay on for this session", "off": "Autoplay off for this session"}.get(value, "Autoplay follows the server setting")
        raise RuntimeError("Unknown music action.")

    def automation_info(self, guild: Any) -> dict[str, Any]:
        """What a "music" info block reads beyond Discord's own voice state."""
        state = self.guild_states.get(getattr(guild, "id", 0))
        current = state.current if state is not None else None
        return {
            "title": current.title if current else "", "link": current.webpage_url if current else "",
            "live": bool(current and current.is_live), "queue_length": float(len(state.queue)) if state else 0.0,
            "by_automation": bool(state and state.session), "requested_by": (current.requested_by_name or "") if current else "",
        }

    # ---------- slash commands ----------

    @app_commands.command(name="join", description="Join your current voice channel.")
    @app_commands.checks.cooldown(1, 5.0)
    @app_commands.guild_only()
    async def join(self, interaction: discord.Interaction) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction, moves=True)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        channel = await self.ensure_user_voice_channel(interaction)
        if channel is None:
            await self.bot.embeds.error_interaction(interaction, "Not in Voice", "You need to join a voice channel first.", ephemeral=True)
            return

        try:
            await self.ensure_voice_client(interaction, channel)
        except RuntimeError as exc:
            await self.bot.embeds.error_interaction(interaction, "Could Not Join", str(exc), ephemeral=True)
            return

        state = self.get_state(interaction.guild_id)
        await self.bot.embeds.success_interaction(
            interaction,
            "Connected",
            f"Joined {channel.mention}. Volume reset to `{round(state.volume * 100)}%`.",
        )

    @app_commands.command(name="play", description="Play a track from a URL or search term.")
    @app_commands.describe(query="A song name, video title, or a YouTube/SoundCloud/Bandcamp/Vimeo link.")
    @app_commands.checks.cooldown(2, 5.0)
    @app_commands.guild_only()
    async def play(self, interaction: discord.Interaction, query: str) -> None:
        await interaction.response.defer(thinking=True)

        try:
            track, started_now = await self.resolve_and_queue(interaction, query, requester=interaction.user)
        except RuntimeError as exc:
            await self.bot.embeds.error_after_public_defer(interaction, "Could Not Queue Track", str(exc))
            return

        description = (
            f"Queued [{track.title}]({track.webpage_url}). Playback will begin momentarily."
            if started_now
            else f"Added [{track.title}]({track.webpage_url}) to the queue."
        )
        await interaction.followup.send(
            embed=self.bot.embeds.create(
                title="Queued",
                description=description,
                color=discord.Color.blurple(),
                fields=[
                    self.bot.embeds.field("Duration", track.duration_label, True),
                    self.bot.embeds.field("Uploader", track.uploader or "Unknown", True),
                ],
                thumbnail_url=track.thumbnail,
            )
        )

    @app_commands.command(name="search", description="Search for a track and pick one to queue.")
    @app_commands.describe(query="What to search for.")
    @app_commands.checks.cooldown(1, 15.0)
    @app_commands.guild_only()
    async def search(self, interaction: discord.Interaction, query: str) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        try:
            results = await self.search_tracks(query)
        except RuntimeError as exc:
            await self.bot.embeds.error_after_public_defer(interaction, "Search Failed", str(exc))
            return

        embed = self.bot.embeds.info_embed(
            f"Search Results for '{query}'",
            "Pick a result from the dropdown below within 30 seconds.",
        )
        view = SearchResultsView(cog=self, author_id=interaction.user.id, results=results)
        await interaction.followup.send(embed=embed, view=view)
        view.message = await interaction.original_response()

    @app_commands.command(name="queue", description="Show the current queue.")
    @app_commands.checks.cooldown(1, 10.0)
    @app_commands.guild_only()
    async def queue(self, interaction: discord.Interaction) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        view = QueueView(cog=self, author_id=interaction.user.id, guild_id=interaction.guild_id)
        embed = self.build_queue_embed(interaction.guild_id)
        if view.max_page() == 0:
            view.clear_items()
        # discord.py treats view=None as "a view" and calls .is_finished() on it;
        # MISSING is the only way to say "no view" explicitly.
        await interaction.response.send_message(embed=embed, view=view if view.children else discord.utils.MISSING)
        if view.children:
            view.message = await interaction.original_response()

    @app_commands.command(name="remove", description="Remove a track from the queue by its position.")
    @app_commands.describe(position="Position shown in /music queue, starting at 1.")
    @app_commands.checks.cooldown(1, 5.0)
    @app_commands.guild_only()
    async def remove(self, interaction: discord.Interaction, position: app_commands.Range[int, 1, MAX_QUEUE_SIZE]) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction, require_voice=True)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        state = self.get_state(interaction.guild_id)
        if position > len(state.queue):
            await self.bot.embeds.error_interaction(
                interaction, "Invalid Position", f"The queue only has {len(state.queue)} track(s).", ephemeral=True
            )
            return

        queue_list = list(state.queue)
        removed = queue_list.pop(position - 1)
        state.queue = deque(queue_list)

        await self.bot.embeds.success_interaction(interaction, "Removed", f"Removed `{removed.title}` from the queue.")

    @app_commands.command(name="move", description="Move a queued track to a different position.")
    @app_commands.describe(from_position="The track's current position (shown in /music queue).", to_position="Where it should go.")
    @app_commands.checks.cooldown(1, 5.0)
    @app_commands.guild_only()
    async def move(
        self,
        interaction: discord.Interaction,
        from_position: app_commands.Range[int, 1, MAX_QUEUE_SIZE],
        to_position: app_commands.Range[int, 1, MAX_QUEUE_SIZE],
    ) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction, require_voice=True)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        state = self.get_state(interaction.guild_id)
        queue_length = len(state.queue)
        if from_position > queue_length or to_position > queue_length:
            await self.bot.embeds.error_interaction(
                interaction, "Invalid Position", f"The queue only has {queue_length} track(s).", ephemeral=True
            )
            return
        if from_position == to_position:
            await self.bot.embeds.info_interaction(interaction, "Nothing To Do", "That track is already at that position.")
            return

        queue_list = list(state.queue)
        track = queue_list.pop(from_position - 1)
        queue_list.insert(to_position - 1, track)
        state.queue = deque(queue_list)

        await self.bot.embeds.success_interaction(
            interaction, "Moved", f"Moved `{track.title}` from position {from_position} to {to_position}."
        )

    @app_commands.command(name="loop", description="Loop the current track, the whole queue, or turn looping off.")
    @app_commands.describe(mode="What to loop.")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Off", value="off"),
            app_commands.Choice(name="Track", value="track"),
            app_commands.Choice(name="Queue", value="queue"),
        ]
    )
    @app_commands.checks.cooldown(1, 5.0)
    @app_commands.guild_only()
    async def loop(self, interaction: discord.Interaction, mode: app_commands.Choice[str]) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction, require_voice=True)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        state = self.get_state(interaction.guild_id)
        state.loop_mode = mode.value

        messages = {
            "off": "Looping is now off.",
            "track": "Now looping the current track. `/music skip` still moves to the next one.",
            "queue": "Now looping the queue - finished tracks go to the back of the line.",
        }
        await self.bot.embeds.success_interaction(interaction, "Loop Mode", messages[mode.value])

    async def _send_remote(self, interaction: discord.Interaction) -> None:
        view = MusicRemoteView(cog=self, guild_id=interaction.guild_id)
        embed = self.build_remote_embed(interaction.guild_id)
        await interaction.response.send_message(embed=embed, view=view)
        view.message = await interaction.original_response()

    @app_commands.command(name="remote", description="Open an interactive remote to control the current music session.")
    @app_commands.checks.cooldown(1, 10.0)
    @app_commands.guild_only()
    async def remote(self, interaction: discord.Interaction) -> None:
        allowed, reason = await self.ensure_bot_channel_allowed(interaction)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        allowed, reason = self.check_remote_access(interaction)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Remote Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        await self._send_remote(interaction)

    @app_commands.command(name="nowplaying", description="Show the current track and open the playback remote.")
    @app_commands.checks.cooldown(1, 10.0)
    @app_commands.guild_only()
    async def nowplaying(self, interaction: discord.Interaction) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        # Listeners in the bot's voice channel get the interactive remote;
        # everyone else gets the read-only now-playing embed.
        remote_ok, _ = self.check_remote_access(interaction)
        if remote_ok:
            await self._send_remote(interaction)
            return

        state = self.get_state(interaction.guild_id)
        if state.current is None:
            await self.bot.embeds.info_interaction(interaction, "Now Playing", "Nothing is currently playing.")
            return

        track = state.current
        await self.bot.embeds.respond(
            interaction,
            title="Now Playing",
            description=f"[{track.title}]({track.webpage_url})",
            fields=[
                self.bot.embeds.field("Duration", track.duration_label, True),
                self.bot.embeds.field("Uploader", track.uploader or "Unknown", True),
                self.bot.embeds.field("Requested By", track.requested_by_name or "Unknown", False),
            ],
            thumbnail_url=track.thumbnail,
        )

    @app_commands.command(name="skip", description="Skip the current track.")
    @app_commands.checks.cooldown(1, 5.0)
    @app_commands.guild_only()
    async def skip(self, interaction: discord.Interaction) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction, require_voice=True)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        guild = interaction.guild
        if guild is None or guild.voice_client is None or not guild.voice_client.is_playing():
            await self.bot.embeds.info_interaction(interaction, "Skip", "Nothing is currently playing.")
            return

        state = self.get_state(interaction.guild_id)
        state.skip_requested = True
        guild.voice_client.stop()
        await self.bot.embeds.success_interaction(interaction, "Skipped", "Skipped the current track.")

    @app_commands.command(name="seek", description="Jump to a time in the current track.")
    @app_commands.describe(position="Where to jump to, like 1:30 or 90 (seconds).")
    @app_commands.checks.cooldown(2, 5.0)
    @app_commands.guild_only()
    async def seek_command(self, interaction: discord.Interaction, position: str) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction, require_voice=True)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        seconds = parse_timestamp(position)
        if seconds is None:
            await self.bot.embeds.error_interaction(interaction, "Seek", "Give me a time like `1:30` or `90`.", ephemeral=True)
            return
        try:
            track = self.seek(interaction.guild, seconds)
        except RuntimeError as exc:
            await self.bot.embeds.error_interaction(interaction, "Seek", str(exc), ephemeral=True)
            return
        await self.bot.embeds.success_interaction(interaction, "Seek", f"Jumped to `{format_duration(seconds) if seconds else '0:00'}` in `{track.title}`.")

    @app_commands.command(name="pause", description="Pause playback.")
    @app_commands.checks.cooldown(1, 5.0)
    @app_commands.guild_only()
    async def pause(self, interaction: discord.Interaction) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction, require_voice=True)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        guild = interaction.guild
        if guild is None or guild.voice_client is None or not guild.voice_client.is_playing():
            await self.bot.embeds.info_interaction(interaction, "Pause", "Nothing is currently playing.")
            return

        guild.voice_client.pause()
        await self.bot.embeds.success_interaction(interaction, "Paused", "Playback paused.")

    @app_commands.command(name="resume", description="Resume playback.")
    @app_commands.checks.cooldown(1, 5.0)
    @app_commands.guild_only()
    async def resume(self, interaction: discord.Interaction) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction, require_voice=True)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        guild = interaction.guild
        if guild is None or guild.voice_client is None or not guild.voice_client.is_paused():
            await self.bot.embeds.info_interaction(interaction, "Resume", "Playback is not paused.")
            return

        guild.voice_client.resume()
        await self.bot.embeds.success_interaction(interaction, "Resumed", "Playback resumed.")

    @app_commands.command(name="stop", description="Stop playback and clear the queue.")
    @app_commands.checks.cooldown(1, 5.0)
    @app_commands.guild_only()
    async def stop(self, interaction: discord.Interaction) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction, require_voice=True)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        guild = interaction.guild
        if guild is None:
            await self.bot.embeds.error_interaction(interaction, "Stop Failed", "This command can only be used in a server.", ephemeral=True)
            return

        state = self.get_state(guild.id)
        state.clear_queue()
        self.stop_playback_task(guild.id)

        if guild.voice_client is not None:
            guild.voice_client.stop()
        self.queue_cleared(guild, interaction.user)
        await self.schedule_idle_disconnect(guild.id)  # leaves after 3 idle minutes, as when a queue runs out (audit 5, F-260)

        await self.bot.embeds.success_interaction(interaction, "Stopped", "Playback stopped and queue cleared.")

    @app_commands.command(name="clear", description="Force-clear the queue and disconnect. For when things get stuck.")
    @app_commands.checks.cooldown(1, 10.0)
    @app_commands.guild_only()
    async def clear(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            await self.bot.embeds.error_interaction(interaction, "Reset Failed", "This command can only be used in a server.", ephemeral=True)
            return
        # Whoever may stop the music (in its voice channel, DJ rules applying)
        # may unstick it; Manage Server works from anywhere.
        member_permissions = getattr(interaction.user, "guild_permissions", None)
        if not (member_permissions is not None and member_permissions.manage_guild):
            allowed, reason = await self.ensure_music_allowed(interaction, require_voice=True)
            if not allowed:
                await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
                return

        state = self.get_state(guild.id)
        state.leave_reason = "told"
        state.clear_queue()
        self.stop_playback_task(guild.id)
        self.reset_session_volume(guild.id)
        self.queue_cleared(guild, interaction.user)

        if guild.voice_client is not None:
            try:
                await guild.voice_client.disconnect(force=True)
            except Exception:
                LOGGER.exception("Failed to force-disconnect during /music clear in guild %s", guild.id)

        await self.bot.embeds.success_interaction(interaction, "Reset", "Music queue cleared and voice connection reset.")

    @app_commands.command(name="leave", description="Disconnect from voice and clear the queue.")
    @app_commands.checks.cooldown(1, 5.0)
    @app_commands.guild_only()
    async def leave(self, interaction: discord.Interaction) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction, require_voice=True)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        guild = interaction.guild
        if guild is None or guild.voice_client is None:
            await self.bot.embeds.info_interaction(interaction, "Leave", "I am not in a voice channel.")
            return

        state = self.get_state(guild.id)
        state.leave_reason = "told"
        state.clear_queue()
        self.stop_playback_task(guild.id)
        self.reset_session_volume(guild.id)

        await guild.voice_client.disconnect(force=False)
        await self.bot.embeds.success_interaction(interaction, "Disconnected", "Left the voice channel and cleared the queue.")

    @app_commands.command(name="shuffle", description="Shuffle the queue.")
    @app_commands.checks.cooldown(1, 10.0)
    @app_commands.guild_only()
    async def shuffle(self, interaction: discord.Interaction) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction, require_voice=True)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        state = self.get_state(interaction.guild_id)
        if not state.queue:
            await self.bot.embeds.info_interaction(interaction, "Shuffle", "The queue is empty.")
            return

        items = list(state.queue)
        random.shuffle(items)
        state.queue = deque(items)

        await self.bot.embeds.success_interaction(interaction, "Shuffled", "The queue has been shuffled.")

    @app_commands.command(name="volume", description="Set playback volume from 0 to 100.")
    @app_commands.describe(percent="Volume, from 0 to 100 percent.")
    @app_commands.checks.cooldown(1, 10.0)
    @app_commands.guild_only()
    async def volume(self, interaction: discord.Interaction, percent: app_commands.Range[int, 0, 100]) -> None:
        allowed, reason = await self.ensure_music_allowed(interaction, require_voice=True)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Music Unavailable", reason or "Not allowed.", ephemeral=True)
            return

        state = self.get_state(interaction.guild_id)
        state.volume = percent / 100

        guild = interaction.guild
        if guild is not None and guild.voice_client is not None and guild.voice_client.source is not None:
            source = guild.voice_client.source
            if isinstance(source, discord.PCMVolumeTransformer):
                source.volume = state.volume

        await self.bot.embeds.success_interaction(
            interaction,
            "Volume Updated",
            f"Volume set to `{percent}%` for this voice session. It will reset the next time I join.",
        )

    @app_commands.command(name="savenow", description="Save the currently playing track to one of your playlists.")
    @app_commands.describe(playlist="Which of your playlists to save it to.")
    @app_commands.autocomplete(playlist=own_playlist_autocomplete)
    @app_commands.checks.cooldown(1, 10.0)
    @app_commands.guild_only()
    async def savenow(self, interaction: discord.Interaction, playlist: str) -> None:
        allowed, reason = await self.ensure_bot_channel_allowed(interaction)
        if not allowed:
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", reason or "Not allowed.", ephemeral=True)
            return

        state = self.get_state(interaction.guild_id)
        if state.current is None:
            await self.bot.embeds.error_interaction(interaction, "Nothing Playing", "There's no song playing right now.", ephemeral=True)
            return

        try:
            updated, added = playlist_store.add_songs(
                self.bot.storage_path,
                interaction.user.id,
                playlist,
                [state.current.to_storage_dict()],
            )
        except PlaylistError as exc:
            await self.bot.embeds.error_interaction(interaction, "Could Not Save", str(exc), ephemeral=True)
            return

        if added == 0:
            await self.bot.embeds.error_interaction(interaction, "Could Not Save", "That playlist is full.", ephemeral=True)
            return

        await self.bot.embeds.success_interaction(
            interaction,
            "Saved",
            f"Saved `{state.current.title}` to `{updated['display_name']}`.",
        )

    # No local error handler on purpose: a local handler that re-raises would
    # prevent the global handler in main.py from running at all (see the note
    # in cogs/info.py), losing both the user-facing error message and the
    # command-log entry. The global handler covers cooldowns, permissions,
    # transformer errors, and unexpected failures for every command here.


# A select menu holds at most 25 options, so a longer list of playlists is paged.
PICKER_PAGE_SIZE = 25


class PlaylistPickerView(discord.ui.View):
    """Select menu used by /playlist profile and /playlist liked to open one
    playlist, 25 to a page with Previous and Next once there are more."""

    def __init__(
        self,
        *,
        cog: "Music",
        viewer_id: int,
        entries: list[tuple[int, dict[str, Any]]],
        lines: list[str] | None = None,
        title: str = "Playlists",
        timeout: float = 60.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.viewer_id = viewer_id
        self.entries = entries
        self.lines = lines if lines is not None else [f"**{playlist['display_name']}**" for _, playlist in entries]
        self.title = title
        self.page = 0
        self.message: discord.Message | None = None

        self.select = discord.ui.Select(placeholder="Open a playlist...")
        self.select.callback = self._on_select
        self.add_item(self.select)
        self.previous_button: discord.ui.Button | None = None
        self.next_button: discord.ui.Button | None = None
        if len(entries) > PICKER_PAGE_SIZE:
            self.previous_button = discord.ui.Button(label="Previous", style=discord.ButtonStyle.secondary)
            self.next_button = discord.ui.Button(label="Next", style=discord.ButtonStyle.secondary)
            self.previous_button.callback = self._previous
            self.next_button.callback = self._next
            self.add_item(self.previous_button)
            self.add_item(self.next_button)
        self._fill()

    @property
    def max_page(self) -> int:
        return max(0, (len(self.entries) - 1) // PICKER_PAGE_SIZE)

    def _page_range(self) -> range:
        start = self.page * PICKER_PAGE_SIZE
        return range(start, min(start + PICKER_PAGE_SIZE, len(self.entries)))

    def _fill(self) -> None:
        self.select.options = [
            discord.SelectOption(
                label=self.entries[index][1]["display_name"][:100],
                description=f"{len(self.entries[index][1]['songs'])} song(s)"[:100],
                value=str(index),
            )
            for index in self._page_range()
        ]
        if self.previous_button is not None and self.next_button is not None:
            self.previous_button.disabled = self.page <= 0
            self.next_button.disabled = self.page >= self.max_page

    def build_embed(self) -> discord.Embed:
        """The current page's lines, cut to fit an embed."""
        shown = [self.lines[index][:150] for index in self._page_range()]
        embed = self.cog.bot.embeds.info_embed(self.title[:256], "\n".join(shown)[:4096])
        if self.max_page:
            embed.set_footer(text=f"Page {self.page + 1} of {self.max_page + 1} ({len(self.entries)} playlists)")
        return embed

    async def _turn(self, interaction: discord.Interaction, step: int) -> None:
        self.page = max(0, min(self.max_page, self.page + step))
        self._fill()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def _previous(self, interaction: discord.Interaction) -> None:
        await self._turn(interaction, -1)

    async def _next(self, interaction: discord.Interaction) -> None:
        await self._turn(interaction, 1)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.viewer_id:
            await interaction.response.send_message("Only the person who ran this command can pick one.", ephemeral=True)
            return False
        return True

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if not self.select.values:
            return
        index = int(self.select.values[0])
        if not 0 <= index < len(self.entries):
            return

        owner_id, playlist = self.entries[index]
        try:
            fresh = playlist_store.get_visible_playlist(
                self.cog.bot.storage_path, owner_id, playlist["name"], viewer_id=self.viewer_id
            )
        except PlaylistError as exc:
            await interaction.response.edit_message(
                embed=self.cog.bot.embeds.error_embed("Playlist Unavailable", str(exc)), view=None
            )
            return

        view = PlaylistView(cog=self.cog, owner_id=owner_id, name=fresh["name"], viewer_id=self.viewer_id)
        embed = self.cog.build_playlist_embed(fresh, page=0, per_page=view.per_page)
        await interaction.response.edit_message(embed=embed, view=view)
        view.message = await interaction.original_response()
        self.stop()

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class PlaylistDeleteConfirmView(discord.ui.View):
    """Delete or Cancel, for /playlist delete."""

    def __init__(self, *, cog: "Music", owner_id: int, name: str, timeout: float = 60.0) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.owner_id = owner_id
        self.name = name
        self.message: discord.InteractionMessage | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    def _close(self) -> None:
        for item in self.children:
            item.disabled = True
        self.stop()

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self._close()
        try:
            playlist = playlist_store.delete_playlist(self.cog.bot.storage_path, self.owner_id, self.name)
        except PlaylistError as exc:
            embed = self.cog.bot.embeds.error_embed("Could Not Delete Playlist", str(exc))
        else:
            embed = self.cog.bot.embeds.success_embed("Playlist Deleted", f"Deleted `{playlist['display_name']}`.")
        await interaction.response.edit_message(embed=embed, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self._close()
        await interaction.response.edit_message(
            embed=self.cog.bot.embeds.info_embed("Kept", "Nothing was deleted."), view=None
        )

    async def on_timeout(self) -> None:
        self._close()
        if self.message is not None:
            try:
                await self.message.edit(
                    embed=self.cog.bot.embeds.info_embed("Kept", "No answer, so nothing was deleted."), view=None
                )
            except discord.HTTPException:
                pass


class PlaylistGroup(app_commands.Group):
    """`/playlist ...` - personal song playlists, backed by utils/playlists.py (SQLite)."""

    def __init__(self, cog: Music) -> None:
        super().__init__(name="playlist", description="Your personal song playlists. They work anywhere, also in DMs.")
        self.cog = cog

    async def _ensure_allowed(self, interaction: discord.Interaction) -> bool:
        allowed, reason = await self.cog.ensure_bot_channel_allowed(interaction)
        if not allowed:
            await self.cog.bot.embeds.error_interaction(interaction, "Not Allowed", reason or "Not allowed.", ephemeral=True)
        return allowed

    @app_commands.command(name="create", description="Create a new playlist.")
    @app_commands.describe(name="Letters, numbers, underscores and hyphens only (up to 20 characters).")
    @app_commands.checks.cooldown(2, 20.0)
    async def create(self, interaction: discord.Interaction, name: str) -> None:
        if not await self._ensure_allowed(interaction):
            return
        try:
            playlist = playlist_store.create_playlist(self.cog.bot.storage_path, interaction.user.id, name)
        except PlaylistError as exc:
            await self.cog.bot.embeds.error_interaction(interaction, "Could Not Create Playlist", str(exc), ephemeral=True)
            return
        await self.cog.bot.embeds.success_interaction(
            interaction, "Playlist Created", f"Created `{playlist['display_name']}`.", ephemeral=True
        )

    @app_commands.command(name="delete", description="Delete one of your playlists.")
    @app_commands.describe(name="Playlist to delete.")
    @app_commands.autocomplete(name=own_playlist_autocomplete)
    @app_commands.checks.cooldown(2, 20.0)
    async def delete(self, interaction: discord.Interaction, name: str) -> None:
        if not await self._ensure_allowed(interaction):
            return
        try:
            playlist = playlist_store.get_playlist(self.cog.bot.storage_path, interaction.user.id, name)
        except PlaylistError as exc:
            playlist, problem = None, str(exc)
        else:
            problem = f"You don't have a playlist named `{name}`."
        if playlist is None:
            await self.cog.bot.embeds.error_interaction(interaction, "Could Not Delete Playlist", problem, ephemeral=True)
            return
        # Deleting cannot be undone, so it is asked first.
        view = PlaylistDeleteConfirmView(cog=self.cog, owner_id=interaction.user.id, name=playlist["name"])
        songs = len(playlist["songs"])
        embed = self.cog.bot.embeds.warning_embed(
            "Delete This Playlist?",
            f"`{playlist['display_name']}` and its {songs} song(s) will be gone for good, likes included. This can't be undone.",
        )
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        view.message = await interaction.original_response()

    @app_commands.command(name="rename", description="Rename one of your playlists.")
    @app_commands.describe(name="Current playlist name.", new_name="New name (letters, numbers, _ and - only).")
    @app_commands.autocomplete(name=own_playlist_autocomplete)
    @app_commands.checks.cooldown(2, 20.0)
    async def rename(self, interaction: discord.Interaction, name: str, new_name: str) -> None:
        if not await self._ensure_allowed(interaction):
            return
        try:
            playlist = playlist_store.rename_playlist(self.cog.bot.storage_path, interaction.user.id, name, new_name)
        except PlaylistError as exc:
            await self.cog.bot.embeds.error_interaction(interaction, "Could Not Rename Playlist", str(exc), ephemeral=True)
            return
        await self.cog.bot.embeds.success_interaction(
            interaction, "Playlist Renamed", f"Renamed to `{playlist['display_name']}`.", ephemeral=True
        )

    @app_commands.command(name="add", description="Add up to 10 songs to a playlist (comma-separated searches or links).")
    @app_commands.describe(name="Playlist to add to.", songs="Comma-separated song names or links, e.g. 'song a, song b'.")
    @app_commands.autocomplete(name=own_playlist_autocomplete)
    @app_commands.checks.cooldown(1, 30.0)
    async def add(self, interaction: discord.Interaction, name: str, songs: str) -> None:
        if not await self._ensure_allowed(interaction):
            return

        queries = [q.strip() for q in songs.split(",") if q.strip()]
        if not queries:
            await self.cog.bot.embeds.error_interaction(interaction, "Nothing To Add", "Give me at least one song.", ephemeral=True)
            return
        if len(queries) > playlist_store.MAX_SONGS_ADDED_PER_CALL:
            await self.cog.bot.embeds.error_interaction(
                interaction,
                "Too Many Songs",
                f"You can only add {playlist_store.MAX_SONGS_ADDED_PER_CALL} songs at a time.",
                ephemeral=True,
            )
            return

        # Fail fast before doing any network lookups if the playlist doesn't exist / is full.
        existing = playlist_store.get_playlist(self.cog.bot.storage_path, interaction.user.id, name)
        if existing is None:
            await self.cog.bot.embeds.error_interaction(interaction, "No Such Playlist", f"You don't have a playlist named `{name}`.", ephemeral=True)
            return

        await interaction.response.defer(thinking=True, ephemeral=True)

        tracks: list[Track] = []
        failures: list[str] = []
        for query in queries:
            try:
                track = await self.cog.extract_track(query, requester=interaction.user)
                tracks.append(track)
            except RuntimeError as exc:
                failures.append(f"`{query}`: {exc}")

        added_count = 0
        if tracks:
            try:
                updated, added_count = playlist_store.add_songs(
                    self.cog.bot.storage_path,
                    interaction.user.id,
                    name,
                    [track.to_storage_dict() for track in tracks],
                )
            except PlaylistError as exc:
                await interaction.followup.send(embed=self.cog.bot.embeds.error_embed("Could Not Add Songs", str(exc)))
                return
            display_name = updated["display_name"]
        else:
            display_name = existing["display_name"]

        summary_lines = [f"Added {added_count} of {len(queries)} requested song(s) to `{display_name}`."]
        if failures:
            summary_lines.append("Failures:\n" + "\n".join(failures[:10]))

        await interaction.followup.send(embed=self.cog.bot.embeds.info_embed("Add Songs Result", "\n\n".join(summary_lines)))

    @app_commands.command(name="removesong", description="Remove a song from a playlist by its position.")
    @app_commands.describe(name="Playlist name.", position="Position shown in /playlist view, starting at 1.")
    @app_commands.autocomplete(name=own_playlist_autocomplete)
    @app_commands.checks.cooldown(2, 10.0)
    async def removesong(
        self,
        interaction: discord.Interaction,
        name: str,
        position: app_commands.Range[int, 1, playlist_store.MAX_SONGS_EVER],
    ) -> None:
        if not await self._ensure_allowed(interaction):
            return
        try:
            updated, removed = playlist_store.remove_song(self.cog.bot.storage_path, interaction.user.id, name, position)
        except PlaylistError as exc:
            await self.cog.bot.embeds.error_interaction(interaction, "Could Not Remove Song", str(exc), ephemeral=True)
            return
        await self.cog.bot.embeds.success_interaction(
            interaction, "Song Removed", f"Removed `{removed['title']}` from `{updated['display_name']}`.", ephemeral=True
        )

    @app_commands.command(name="shuffle", description="Shuffle the song order in one of your playlists.")
    @app_commands.describe(name="Playlist name.")
    @app_commands.autocomplete(name=own_playlist_autocomplete)
    @app_commands.checks.cooldown(2, 10.0)
    async def shuffle(self, interaction: discord.Interaction, name: str) -> None:
        if not await self._ensure_allowed(interaction):
            return
        try:
            updated = playlist_store.shuffle_playlist(self.cog.bot.storage_path, interaction.user.id, name)
        except PlaylistError as exc:
            await self.cog.bot.embeds.error_interaction(interaction, "Could Not Shuffle", str(exc), ephemeral=True)
            return
        await self.cog.bot.embeds.success_interaction(
            interaction, "Shuffled", f"Shuffled `{updated['display_name']}`.", ephemeral=True
        )

    @app_commands.command(name="description", description="Set a playlist's description.")
    @app_commands.describe(name="Playlist name.", description="New description (max 200 characters).")
    @app_commands.autocomplete(name=own_playlist_autocomplete)
    @app_commands.checks.cooldown(2, 10.0)
    async def set_description(self, interaction: discord.Interaction, name: str, description: str) -> None:
        if not await self._ensure_allowed(interaction):
            return
        try:
            updated = playlist_store.set_description(self.cog.bot.storage_path, interaction.user.id, name, description)
        except PlaylistError as exc:
            await self.cog.bot.embeds.error_interaction(interaction, "Could Not Update Description", str(exc), ephemeral=True)
            return
        await self.cog.bot.embeds.success_interaction(
            interaction, "Description Updated", f"Updated the description for `{updated['display_name']}`.", ephemeral=True
        )

    @app_commands.command(name="status", description="Make a playlist public or private.")
    @app_commands.describe(name="Playlist name.", status="Public (anyone can see it) or private.")
    @app_commands.choices(status=[
        app_commands.Choice(name="Public", value="public"),
        app_commands.Choice(name="Private", value="private"),
    ])
    @app_commands.autocomplete(name=own_playlist_autocomplete)
    @app_commands.checks.cooldown(2, 10.0)
    async def status(self, interaction: discord.Interaction, name: str, status: app_commands.Choice[str]) -> None:
        if not await self._ensure_allowed(interaction):
            return
        try:
            updated = playlist_store.set_status(self.cog.bot.storage_path, interaction.user.id, name, status.value)
        except PlaylistError as exc:
            await self.cog.bot.embeds.error_interaction(interaction, "Could Not Update Status", str(exc), ephemeral=True)
            return
        await self.cog.bot.embeds.success_interaction(
            interaction, "Status Updated", f"`{updated['display_name']}` is now {updated['status']}.", ephemeral=True
        )

    @app_commands.command(name="view", description="View a playlist (yours, or someone else's public one).")
    @app_commands.describe(name="Playlist name.", user="Whose playlist to view (defaults to you).")
    @app_commands.autocomplete(name=own_playlist_autocomplete)
    @app_commands.checks.cooldown(1, 10.0)
    async def view(self, interaction: discord.Interaction, name: str, user: discord.User | None = None) -> None:
        if not await self._ensure_allowed(interaction):
            return

        owner = user or interaction.user
        try:
            playlist = playlist_store.get_visible_playlist(
                self.cog.bot.storage_path, owner.id, name, viewer_id=interaction.user.id
            )
        except PlaylistError as exc:
            await self.cog.bot.embeds.error_interaction(interaction, "Could Not View Playlist", str(exc), ephemeral=True)
            return

        view = PlaylistView(cog=self.cog, owner_id=owner.id, name=playlist["name"], viewer_id=interaction.user.id)
        embed = self.cog.build_playlist_embed(playlist, page=0, per_page=view.per_page)
        await interaction.response.send_message(embed=embed, view=view)
        view.message = await interaction.original_response()

    @app_commands.command(name="play", description="Queue a playlist (yours, or someone else's public one).")
    @app_commands.describe(name="Playlist name.", user="Whose playlist to queue (defaults to you).")
    @app_commands.autocomplete(name=own_playlist_autocomplete)
    @app_commands.checks.cooldown(1, 10.0)
    @app_commands.guild_only()
    async def play(self, interaction: discord.Interaction, name: str, user: discord.User | None = None) -> None:
        owner = user or interaction.user
        try:
            playlist = playlist_store.get_visible_playlist(
                self.cog.bot.storage_path, owner.id, name, viewer_id=interaction.user.id
            )
        except PlaylistError as exc:
            await self.cog.bot.embeds.error_interaction(interaction, "Could Not Queue Playlist", str(exc), ephemeral=True)
            return

        if not playlist["songs"]:
            await self.cog.bot.embeds.error_interaction(
                interaction, "Empty Playlist", f"`{playlist['display_name']}` has no songs.", ephemeral=True
            )
            return

        await interaction.response.defer(thinking=True)
        tracks = [Track.from_storage_dict(song, requester=interaction.user) for song in playlist["songs"]]
        try:
            added = await self.cog.connect_and_enqueue(interaction, tracks)
        except RuntimeError as exc:
            await self.cog.bot.embeds.error_after_public_defer(interaction, "Could Not Queue Playlist", str(exc))
            return

        await interaction.followup.send(
            embed=self.cog.bot.embeds.success_embed(
                "Playlist Queued", f"Added {added} of {len(tracks)} song(s) from `{playlist['display_name']}`."
            )
        )

    @app_commands.command(name="profile", description="List a user's public playlists.")
    @app_commands.describe(user="Whose playlists to list (defaults to you).")
    @app_commands.checks.cooldown(1, 10.0)
    async def profile(self, interaction: discord.Interaction, user: discord.User | None = None) -> None:
        if not await self._ensure_allowed(interaction):
            return

        target = user or interaction.user
        all_playlists = playlist_store.list_playlists(self.cog.bot.storage_path, target.id)
        visible = [p for p in all_playlists if p["status"] == "public" or target.id == interaction.user.id]

        if not visible:
            await self.cog.bot.embeds.info_interaction(interaction, "No Playlists", f"{target.mention} has no visible playlists.")
            return

        lines = []
        for playlist in visible:
            marker = "🔒" if playlist["status"] == "private" else "🌐"
            lines.append(f"{marker} **{playlist['display_name']}**: {len(playlist['songs'])} song(s), ❤️ {len(playlist['likes'])}")

        entries = [(target.id, playlist) for playlist in visible]
        view = PlaylistPickerView(
            cog=self.cog, viewer_id=interaction.user.id, entries=entries, lines=lines, title=f"{target.display_name}'s Playlists"
        )
        await interaction.response.send_message(embed=view.build_embed(), view=view)
        view.message = await interaction.original_response()

    @app_commands.command(name="like", description="Like a public playlist.")
    @app_commands.describe(user="Playlist owner.", name="Playlist name.")
    @app_commands.checks.cooldown(1, 5.0)
    async def like(self, interaction: discord.Interaction, user: discord.User, name: str) -> None:
        if not await self._ensure_allowed(interaction):
            return
        try:
            updated, now_liked = playlist_store.toggle_like(self.cog.bot.storage_path, user.id, name, interaction.user.id)
        except PlaylistError as exc:
            await self.cog.bot.embeds.error_interaction(interaction, "Could Not Like Playlist", str(exc), ephemeral=True)
            return

        verb = "Liked" if now_liked else "Unliked"
        await self.cog.bot.embeds.success_interaction(
            interaction, verb, f"{verb} {user.mention}'s playlist `{updated['display_name']}`.", ephemeral=True
        )

    @app_commands.command(name="unlike", description="Remove your like from a playlist.")
    @app_commands.describe(user="Playlist owner.", name="Playlist name.")
    @app_commands.checks.cooldown(1, 5.0)
    async def unlike(self, interaction: discord.Interaction, user: discord.User, name: str) -> None:
        if not await self._ensure_allowed(interaction):
            return
        try:
            # desired=False so unliking something you never liked is a no-op
            # rather than a toggle that *adds* a like.
            updated, _ = playlist_store.toggle_like(
                self.cog.bot.storage_path, user.id, name, interaction.user.id, desired=False
            )
        except PlaylistError as exc:
            await self.cog.bot.embeds.error_interaction(interaction, "Could Not Unlike Playlist", str(exc), ephemeral=True)
            return

        await self.cog.bot.embeds.success_interaction(
            interaction, "Unliked", f"You no longer like {user.mention}'s playlist `{updated['display_name']}`.", ephemeral=True
        )

    @app_commands.command(name="liked", description="List playlists you've liked.")
    @app_commands.checks.cooldown(1, 10.0)
    async def liked(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_allowed(interaction):
            return

        liked_playlists = await asyncio.to_thread(playlist_store.list_liked_playlists, self.cog.bot.storage_path, interaction.user.id)
        if not liked_playlists:
            await self.cog.bot.embeds.info_interaction(interaction, "No Liked Playlists", "You haven't liked any playlists yet.")
            return

        lines = [f"**{p['display_name']}** (owner <@{p['owner_id']}>): {len(p['songs'])} song(s)" for p in liked_playlists]
        entries = [(p["owner_id"], p) for p in liked_playlists]
        view = PlaylistPickerView(
            cog=self.cog, viewer_id=interaction.user.id, entries=entries, lines=lines, title="Playlists You've Liked"
        )
        await interaction.response.send_message(embed=view.build_embed(), view=view)
        view.message = await interaction.original_response()

    # No on_error override here on purpose: discord.py runs the tree-level
    # handler *in addition to* a non-raising local one (verified against
    # CommandTree._call), so a local handler that sends its own message would
    # double-respond on every error. The global handler in main.py covers
    # cooldowns, transformer errors, and unexpected failures, and records the
    # command log entry.


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Music(bot))
