"""GIFs for the user action commands (/hug, /slap, /wave...; owner, 2026-12-06).

A library of GIPHY GIFs in utils/action_gifs.json, by action, each with a
theme (pop culture, anime, meme, silly, pets). The commands embed the GIPHY
link; nothing is downloaded or uploaded, and no API key is needed to show one.
"""

from __future__ import annotations

import json
import random
from collections import deque
from functools import lru_cache
from pathlib import Path
from typing import Any

LIBRARY_FILE = Path(__file__).with_name("action_gifs.json")
THEMES = ("pop culture", "anime", "meme", "silly", "pets")
RECENT = 8   # don't show any of a server's last few GIFs for an action again

_recent: dict[tuple[int, str], deque[str]] = {}


@lru_cache(maxsize=1)
def library() -> dict[str, list[dict[str, Any]]]:
    raw = json.loads(LIBRARY_FILE.read_text(encoding="utf-8"))
    return {action: [g for g in gifs if isinstance(g, dict) and g.get("id")] for action, gifs in raw.items()
            if not action.startswith("_") and isinstance(gifs, list)}


def url_of(gif: dict[str, Any]) -> str:
    return f"https://media.giphy.com/media/{gif['id']}/giphy.gif"


def pick(action: str, guild_id: int | None = None) -> dict[str, Any] | None:
    """A random GIF for the action, avoiding the server's last few for it."""
    choices = library().get(action) or []
    if not choices:
        return None
    key = (int(guild_id or 0), action)
    recent = _recent.setdefault(key, deque(maxlen=min(RECENT, len(choices) - 1)))
    fresh = [g for g in choices if g["id"] not in recent] or choices
    chosen = random.choice(fresh)
    if recent.maxlen:
        recent.append(chosen["id"])
    return chosen
