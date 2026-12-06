"""Livestreams in the music player: shown as LIVE, never seeked, picked up
again when YouTube's link runs out, and refused where a server turned them off."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import cogs.music as music_module
from cogs.music import Track
from tests.test_music_player import GUILD_ID, Harness, _run, _track


def _live(name: str = "radio") -> Track:
    track = _track(name)
    track.is_live = True
    return track


def test_a_live_track_is_labelled_live_and_keeps_that_from_extraction() -> None:
    assert _live().duration_label == "LIVE"
    assert _track().duration_label == "Unknown"
    track = Track.from_extracted_info({"title": "Radio", "webpage_url": "https://youtube.com/watch?v=r", "is_live": True, "url": "https://cdn/r"})
    assert track.is_live and track.duration is None
    assert not Track.from_extracted_info({"title": "Song", "webpage_url": "https://youtube.com/watch?v=s", "duration": 100}).is_live


def test_a_livestream_that_stops_after_playing_a_while_is_picked_up_again(monkeypatch) -> None:
    monkeypatch.setattr(music_module, "LIVE_REPLAY_MIN_SECONDS", 0)

    def setup(h: Harness) -> None:
        original = h.cog.create_source

        async def create_source(track, volume, *, start_at=0.0):
            if len(h.create_source_calls) >= 2:
                h.create_source_calls.append("ended")
                raise RuntimeError("The livestream has ended.")  # the refresh found the stream over
            return await original(track, volume, start_at=start_at)

        h.cog.create_source = create_source  # type: ignore[method-assign]

    h = _run([0, 0], [_live()], setup)
    # played, its link ran out, played again with a fresh link, then the stream was over
    assert h.create_source_calls == ["https://cdn/x", None, "ended"]
    assert len(h.voice.played) == 2 and h.embeds.sent == ["Now Playing"]  # picked up again, not announced as a new song
    assert not h.state.queue


def test_a_livestream_that_stops_at_once_is_not_spun_again() -> None:
    h = _run([0, 0], [_live(), _track("next")])  # the real 60 second floor: an instant stop counts as over
    assert len(h.voice.played) == 2 and h.create_source_calls == ["https://cdn/x", "https://cdn/x"]


def test_a_skipped_livestream_moves_on() -> None:
    def setup(h: Harness) -> None:
        h.state.skip_requested = False
        original_play = h.voice.play

        def play(source, *, after) -> None:
            if not h.voice.played:
                h.state.skip_requested = True  # /skip while the stream plays
            original_play(source, after=after)

        h.voice.play = play  # type: ignore[method-assign]

    h = _run([None, 0], [_live(), _track("next")], setup)
    assert len(h.voice.played) == 2


def test_a_livestream_cant_be_seeked() -> None:
    async def go() -> None:
        h = Harness(asyncio.get_running_loop(), [])
        h.voice.is_playing, h.voice.is_paused = (lambda: True), (lambda: False)
        h.state.current = _live()
        with pytest.raises(RuntimeError, match="livestream"):
            h.cog.seek(SimpleNamespace(id=GUILD_ID, voice_client=h.voice), 5)

    asyncio.run(go())


def test_a_server_can_turn_livestreams_off(monkeypatch) -> None:
    allowed = {"value": True}
    monkeypatch.setattr(music_module, "music_allows_live", lambda storage, guild_id: allowed["value"])
    cog = music_module.Music.__new__(music_module.Music)
    cog.bot = SimpleNamespace(storage_path=None)
    cog._check_live_allowed(_live(), GUILD_ID)
    cog._check_live_allowed(_track(), GUILD_ID)
    allowed["value"] = False
    cog._check_live_allowed(_track(), GUILD_ID)  # an ordinary track is fine
    cog._check_live_allowed(_live(), None)  # no server (a personal playlist edit): nothing to check against
    with pytest.raises(RuntimeError, match="doesn't allow livestreams"):
        cog._check_live_allowed(_live(), GUILD_ID)


def test_refreshing_a_stream_that_has_ended_says_so(monkeypatch) -> None:
    infos = [{"url": "https://cdn/new", "is_live": True}, {"url": "https://cdn/vod", "is_live": False}]

    class FakeYDL:
        def __init__(self, options) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            return None

        def extract_info(self, url, download=False):
            return infos.pop(0)

    monkeypatch.setattr(music_module.yt_dlp, "YoutubeDL", FakeYDL)

    async def go() -> None:
        cog = music_module.Music.__new__(music_module.Music)
        cog._extraction_semaphore = asyncio.Semaphore(1)
        track = _live()
        assert await cog.refresh_stream_url(track) == "https://cdn/new" and track.is_live
        with pytest.raises(RuntimeError, match="livestream has ended"):
            await cog.refresh_stream_url(track)

    asyncio.run(go())


def test_the_bot_moved_into_an_empty_channel_leaves(storage) -> None:
    async def go(target_has_people: bool) -> list[str]:
        calls: list[str] = []
        me = SimpleNamespace(id=99, bot=True)
        empty = SimpleNamespace(id=5, members=[me])
        busy = SimpleNamespace(id=6, members=[me, SimpleNamespace(id=1, bot=False)])
        busy2 = SimpleNamespace(id=7, members=[me, SimpleNamespace(id=2, bot=False)])
        target = busy2 if target_has_people else empty

        async def disconnect(force=False):
            calls.append("disconnect")

        voice = SimpleNamespace(channel=target, disconnect=disconnect, is_connected=lambda: True)
        guild = SimpleNamespace(id=GUILD_ID, voice_client=voice)
        me.guild = guild
        cog = music_module.Music.__new__(music_module.Music)
        cog.bot = SimpleNamespace(user=me, storage_path=storage)
        cog.guild_states = {}
        cog.stop_playback_task = lambda guild_id: calls.append("stop")
        cog.reset_session_volume = lambda guild_id: None
        await cog.on_voice_state_update(me, SimpleNamespace(channel=busy), SimpleNamespace(channel=target))
        return calls

    assert "disconnect" in asyncio.run(go(False))  # a livestream would otherwise play there forever
    assert asyncio.run(go(True)) == []


def test_a_flaky_livestream_is_not_picked_up_forever(monkeypatch) -> None:
    monkeypatch.setattr(music_module, "LIVE_REPLAY_MIN_SECONDS", 0)
    monkeypatch.setattr(music_module, "MAX_LIVE_DROPS", 3)
    h = _run([0] * 10, [_live(), _track("next")])  # each play stops after a moment, well short of steady
    # the first play and three pickups, then it is dropped and the queue moves on
    assert len(h.voice.played) == 5 and h.create_source_calls[1:4] == [None, None, None]


def test_steady_play_starts_the_drop_count_again() -> None:
    track = _live()
    for _ in range(music_module.MAX_LIVE_DROPS):
        assert music_module.Music._live_keeps_going(track, 61)
    assert music_module.Music._live_keeps_going(track, music_module.LIVE_STEADY_SECONDS)
    assert track.live_drops == 0
    for _ in range(music_module.MAX_LIVE_DROPS):
        assert music_module.Music._live_keeps_going(track, 61)
    assert not music_module.Music._live_keeps_going(track, 61)
