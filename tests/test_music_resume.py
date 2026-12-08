"""Music carries on through a restart (utils/music_resume.py, cogs/music.py)."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import discord

from cogs.music import AutomationSession, GuildMusicState, Music, Track
from utils import music_resume

GUILD_ID, VOICE_ID, TEXT_ID = 1, 20, 30


class FakeVoice(discord.VoiceChannel):
    def __init__(self, members):
        self.id, self.name, self._members = VOICE_ID, "Lounge", members

    @property
    def members(self):
        return self._members


class FakeText(discord.abc.Messageable):
    def __init__(self):
        self.sent = []

    async def _get_channel(self):  # pragma: no cover
        raise NotImplementedError

    async def send(self, content=None, **_):
        self.sent.append(content)


def _make(tmp_path, members, *, in_voice=False):
    voice = FakeVoice(members)
    text = FakeText()
    guild = SimpleNamespace(id=GUILD_ID, voice_client=None, voice_channels=[voice], stage_channels=[],
                            get_channel=lambda cid: voice if cid == VOICE_ID else None)
    bot = SimpleNamespace(storage_path=tmp_path, get_guild=lambda gid: guild if gid == GUILD_ID else None,
                          get_channel=lambda cid: text if cid == TEXT_ID else None)
    cog = Music.__new__(Music)
    cog.bot, cog.guild_states, cog.started, cog.joined = bot, {}, [], []

    async def connect(g, channel, *, text_channel_id=None):
        cog.joined.append(channel.id)
        cog.get_state(g.id).text_channel_id = text_channel_id
        g.voice_client = SimpleNamespace(channel=channel, is_connected=lambda: True, source=SimpleNamespace(position=83.4))

    async def start(g):
        cog.started.append(g.id)

    cog.connect_to_channel, cog.start_playback_if_needed = connect, start
    cog.get_music_settings = lambda gid: {"default_volume": 50}
    return cog, guild, text


def test_a_session_is_saved_and_picked_up_after_a_restart(tmp_path):
    before, guild, _ = _make(tmp_path, [SimpleNamespace(bot=False)])
    voice = guild.get_channel(VOICE_ID)
    guild.voice_client = SimpleNamespace(channel=voice, is_connected=lambda: True, is_paused=lambda: False, source=SimpleNamespace(position=83.4))
    state = GuildMusicState(guild_id=GUILD_ID, volume=0.7, text_channel_id=TEXT_ID, loop_mode="queue")
    state.current = Track(title="Song *A*", webpage_url="https://youtu.be/a", duration=200, requested_by_id=5, requested_by_name="Beek")
    state.queue.extend([Track(title="B", webpage_url="https://youtu.be/b"), Track(title="C", webpage_url="https://youtu.be/c", adult=True)])
    state.session = AutomationSession(automation_id=3, automation_name="Radio", leave_when_empty=False)
    before.guild_states[GUILD_ID] = state
    before.save_sessions()

    after, guild2, text = _make(tmp_path, [SimpleNamespace(bot=False)])
    done = asyncio.run(after.resume_sessions(music_resume.take(tmp_path)))
    assert done == [GUILD_ID] and after.joined == [VOICE_ID] and after.started == [GUILD_ID]
    restored = after.guild_states[GUILD_ID]
    assert [t.title for t in restored.queue] == ["Song *A*", "B", "C"]
    first = restored.queue[0]
    assert first.start_at == 83.4 and first.picked_up and first.requested_by_id == 5 and restored.queue[2].adult
    assert restored.volume == 0.7 and restored.loop_mode == "queue" and restored.text_channel_id == TEXT_ID
    assert restored.session.automation_name == "Radio" and restored.session.stays
    assert "Song \\*A\\*" in text.sent[0]
    assert music_resume.take(tmp_path) == []  # read once


def test_nobody_left_or_a_stale_save_means_no_rejoin(tmp_path):
    music_resume.save(tmp_path, [{"guild_id": GUILD_ID, "channel_id": VOICE_ID, "current": {"title": "A", "url": "https://youtu.be/a"}, "queue": []}])
    cog, _, _ = _make(tmp_path, [SimpleNamespace(bot=True)])  # only bots in the channel
    assert asyncio.run(cog.resume_sessions(music_resume.take(tmp_path))) == []
    music_resume.save(tmp_path, [{"guild_id": GUILD_ID, "channel_id": VOICE_ID, "current": {"title": "A", "url": "u"}}], now=time.time() - 3600)
    assert music_resume.take(tmp_path) == []


def test_the_bridge_shape_is_taken_too(tmp_path):
    """A bot without saving can be carried over once from GET /v1/music."""
    bridge = {"sessions": [{"guild_id": str(GUILD_ID), "channel": "Lounge", "volume": 40, "loop": "off", "position": 61.2, "autoplay": True,
                            "current": {"title": "Live one", "url": "https://youtu.be/l", "live": True, "requested_by": "Beek"},
                            "queue": [{"title": "Next", "url": "https://youtu.be/n"}]}]}
    music_resume.path(tmp_path).write_text(json.dumps({"saved_at": time.time(), "sessions": bridge["sessions"]}))
    cog, _, _ = _make(tmp_path, [SimpleNamespace(bot=False)])
    assert asyncio.run(cog.resume_sessions(music_resume.take(tmp_path))) == [GUILD_ID]
    state = cog.guild_states[GUILD_ID]
    assert state.volume == 0.4 and state.autoplay is None
    assert state.queue[0].is_live and state.queue[0].start_at == 0 and state.queue[0].picked_up  # a livestream just carries on


def test_F_262_smaller_resume_gaps(tmp_path):
    """Audit 5, F-262: a broken entry drops only itself, a save from the future is stale, paused is kept,
    and with no sessions there is no file to rewrite."""
    now = time.time()
    good = {"guild_id": GUILD_ID, "channel_id": VOICE_ID, "current": {"title": "A", "url": "https://youtu.be/a"}, "queue": [], "paused": True}
    music_resume.save(tmp_path, [{"channel_id": VOICE_ID}, good], now=now)
    taken = music_resume.take(tmp_path, now=now)
    assert [s["guild_id"] for s in taken] == [GUILD_ID] and taken[0]["paused"] is True
    music_resume.save(tmp_path, [good], now=now + 3600)
    assert music_resume.take(tmp_path, now=now) == []
    music_resume.save(tmp_path, [good], now=now)
    music_resume.save(tmp_path, [], now=now)
    assert not music_resume.path(tmp_path).exists()
