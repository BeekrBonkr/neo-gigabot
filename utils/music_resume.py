"""Music that carries on through a restart (owner request, 2026-12-07).

While the bot runs, cogs/music.py saves every voice session here every few
seconds: the voice channel, the song and how far into it, the queue, volume
and loop. When the bot starts again it rejoins and picks the song up from that
point, if the save is fresh and someone is still in the channel.

The file also takes sessions in the shape the panel bridge's GET /v1/music
reports them (a channel name instead of an id, volume 0 to 100), so the music of
a bot that can't save yet can be carried over once, from its web player data.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

FILE_NAME = "music_resume.json"
MAX_AGE_SECONDS = 15 * 60  # a save older than this is a bot that was down, not restarting
MAX_SAVED_TRACKS = 500
# When the music cog was last unloaded (a /reload): this module isn't reloaded, so the new cog can tell (audit 5, F-261).
unloaded_at: float | None = None


def path(storage_path: Path) -> Path:
    return Path(storage_path) / FILE_NAME


def track_data(track: Any) -> dict[str, Any]:
    return {
        "title": track.title,
        "url": track.webpage_url,
        "uploader": track.uploader,
        "duration": track.duration,
        "thumbnail": track.thumbnail,
        "requested_by_id": track.requested_by_id,
        "requested_by": track.requested_by_name,
        "live": bool(track.is_live),
        "adult": bool(track.adult),
        "requested_in_nsfw": track.requested_in_nsfw,
    }


def save(storage_path: Path, sessions: list[dict[str, Any]], now: float | None = None) -> None:
    """Write the sessions at once (a half-written file is never read). With
    no sessions there is nothing to keep: the file is removed, not rewritten
    every few seconds (audit 5, F-262)."""
    target = path(storage_path)
    if not sessions:
        target.unlink(missing_ok=True)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps({"saved_at": now if now is not None else time.time(), "sessions": sessions}), encoding="utf-8")
    os.replace(temp, target)


def take(storage_path: Path, now: float | None = None) -> list[dict[str, Any]]:
    """The saved sessions, read once: the file is moved aside so a bot that
    crashes while restoring doesn't restore again. Empty when the save is stale."""
    source = path(storage_path)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    try:
        os.replace(source, source.with_suffix(".used"))
    except OSError:
        pass
    current = now if now is not None else time.time()
    try:
        age = current - float(data.get("saved_at") or 0) if isinstance(data, dict) else None
    except (TypeError, ValueError):
        age = None
    # a save "from the future" (the clock was stepped back) can't be told fresh either (audit 5, F-262)
    if age is None or age > MAX_AGE_SECONDS or age < -60:
        return []
    sessions = []
    for session in data.get("sessions") or []:
        if not isinstance(session, dict):
            continue
        try:
            sessions.append(normalize(session))
        except (KeyError, TypeError, ValueError):  # one broken entry is skipped, not every session in the file (F-262)
            continue
    return sessions


def normalize(session: dict[str, Any]) -> dict[str, Any]:
    """One session in this module's shape, whether it was saved here or came
    from the bridge's /v1/music."""
    volume = session.get("volume")
    if volume is None:
        volume = 0.5
    elif "channel_id" not in session and float(volume) > 1:  # the bridge reports 0 to 100
        volume = float(volume) / 100
    current = session.get("current")
    return {
        "guild_id": int(session["guild_id"]),
        "channel_id": int(session["channel_id"]) if session.get("channel_id") else None,
        "channel_name": session.get("channel_name") or session.get("channel"),
        "text_channel_id": int(session["text_channel_id"]) if session.get("text_channel_id") else None,
        "volume": max(0.0, min(float(volume), 2.0)),
        "loop": session.get("loop") if session.get("loop") in ("off", "track", "queue") else "off",
        "autoplay": session.get("autoplay") if isinstance(session.get("autoplay"), bool) and "channel_id" in session else None,
        "position": max(0.0, float(session.get("position") or 0)),
        "current": current if isinstance(current, dict) and current.get("url") else None,
        "queue": [t for t in session.get("queue") or [] if isinstance(t, dict) and t.get("url")][:MAX_SAVED_TRACKS],
        "session": session.get("session") if isinstance(session.get("session"), dict) else None,
        "paused": session.get("paused") is True,  # comes back paused, as it was (audit 5, F-262)
    }
