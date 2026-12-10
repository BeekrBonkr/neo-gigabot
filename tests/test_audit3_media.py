"""Audit 3 media rechecks: pins for fixes whose earlier tests did not run the real library."""
from __future__ import annotations

import yt_dlp

import cogs.music as music_mod


def _loaded_extractor_names() -> set[str]:
    with yt_dlp.YoutubeDL({**music_mod.YTDL_OPTIONS, "quiet": True}) as ydl:
        return {name.lower() for name in ydl._ies}


def test_music_loads_only_the_allowed_sites_extractors():
    names = _loaded_extractor_names()
    assert "generic" not in names
    # keys are extractor class keys: YoutubeTab -> "youtubetab", YoutubeSearch (ytsearch:) -> "youtubesearch"
    assert {"youtube", "youtubetab", "youtubesearch", "soundcloud", "bandcamp", "vimeo"} <= names
    allowed = ("youtube", "soundcloud", "bandcamp", "vimeo")
    assert all(name.startswith(allowed) for name in names), sorted(names)


def test_a_link_to_an_unlisted_site_is_not_extracted():
    with yt_dlp.YoutubeDL({**music_mod.YTDL_OPTIONS, "quiet": True}) as ydl:
        assert not any(ie.suitable("https://example.com/audio.mp3") for ie in ydl._ies.values())
        assert any(ie.suitable("https://www.youtube.com/watch?v=dQw4w9WgXcQ") for ie in ydl._ies.values())
