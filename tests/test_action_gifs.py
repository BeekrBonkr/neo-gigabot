"""The action commands' GIF library (owner, 2026-12-06): GIPHY links, embedded, never uploaded."""

from __future__ import annotations

import re

from utils import action_gifs

ACTIONS = {"hug", "kiss", "kill", "slap", "punch", "wave", "stare", "lick", "squish", "trip", "marry", "divorce"}


def test_the_library_covers_every_action_with_valid_entries():
    lib = action_gifs.library()
    assert ACTIONS <= set(lib)
    seen = set()
    for action, gifs in lib.items():
        for gif in gifs:
            assert re.fullmatch(r"[A-Za-z0-9]{5,40}", gif["id"]), (action, gif)
            assert gif["theme"] in action_gifs.THEMES, (action, gif)
            assert (action, gif["id"]) not in seen
            seen.add((action, gif["id"]))


def test_a_pick_avoids_recent_repeats_and_links_to_giphy():
    gifs = action_gifs.library()["stare"]
    picks = [action_gifs.pick("stare", 1)["id"] for _ in range(len(gifs))]
    window = min(action_gifs.RECENT, len(gifs) - 1)
    assert all(picks[i] not in picks[max(0, i - window):i] for i in range(len(picks)))
    assert action_gifs.url_of(gifs[0]).startswith("https://media.giphy.com/media/")
    assert action_gifs.pick("no-such-action", 1) is None
