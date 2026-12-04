"""What the Sensing info nodes read from Discord objects (members, channels,
messages, the server, roles). Plain attribute reads, so they work on the real
discord.py objects and on the tests' stand-ins; the bot's executor adds what
needs storage or the live server (warning counts, finding by name)."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from utils.numbers import is_digits

_LINK = re.compile(r"https?://\S+", re.IGNORECASE)
_INVITE = re.compile(r"(discord\.gg|discord(?:app)?\.com/invite)/\S+", re.IGNORECASE)


def _days(since: Any, now: datetime) -> float:
    if not isinstance(since, datetime):
        return 0.0
    return round((now - since).total_seconds() / 86400, 2)


def _named(value: Any) -> str:
    return str(getattr(value, "name", "") or "")


def member(value: Any, now: datetime) -> dict[str, Any]:
    roles = [r for r in getattr(value, "roles", []) or [] if not _is_default(r)]
    until = getattr(value, "timed_out_until", None)
    return {
        "name": _named(value), "nickname": str(getattr(value, "display_name", "") or _named(value)), "id": str(getattr(value, "id", "")),
        "mention": str(getattr(value, "mention", "") or ""), "account_days": _days(getattr(value, "created_at", None), now),
        "server_days": _days(getattr(value, "joined_at", None), now), "is_bot": bool(getattr(value, "bot", False)),
        "is_boosting": getattr(value, "premium_since", None) is not None,
        "top_role": max(roles, key=lambda r: getattr(r, "position", 0)) if roles else None, "role_count": float(len(roles)),
        "timed_out": isinstance(until, datetime) and until > now, "warnings": 0.0,
    }


def _is_default(role: Any) -> bool:
    check = getattr(role, "is_default", None)
    return bool(check()) if callable(check) else getattr(role, "name", "") == "@everyone"


def channel(value: Any, now: datetime) -> dict[str, Any]:
    category = getattr(value, "category", None)
    voice_like = hasattr(value, "bitrate")
    return {
        "name": _named(value), "id": str(getattr(value, "id", "")),
        "mention": str(getattr(value, "mention", "") or (f"<#{value.id}>" if getattr(value, "id", None) else "")),
        "category": _named(category) if category else "",
        "voice_count": float(len(getattr(value, "members", []) or [])) if voice_like else 0.0,
        "is_thread": getattr(value, "parent", None) is not None,
    }


def message(value: Any, now: datetime) -> dict[str, Any]:
    content = str(getattr(value, "content", "") or "")
    return {
        "text": content, "length": float(len(content)), "author": getattr(value, "author", None), "channel": getattr(value, "channel", None),
        "has_attachment": bool(getattr(value, "attachments", None)), "has_link": bool(_LINK.search(content)),
        "has_invite": bool(_INVITE.search(content)), "mentions": float(len(getattr(value, "mentions", []) or [])),
        "id": str(getattr(value, "id", "") or ""),
    }


def server(value: Any, now: datetime) -> dict[str, Any]:
    return {
        "name": _named(value), "id": str(getattr(value, "id", "") or ""), "member_count": float(getattr(value, "member_count", 0) or 0),
        "boost_level": float(getattr(value, "premium_tier", 0) or 0), "boosts": float(getattr(value, "premium_subscription_count", 0) or 0),
    }


def role(value: Any, now: datetime) -> dict[str, Any]:
    color = getattr(value, "color", None)
    return {
        "name": _named(value), "id": str(getattr(value, "id", "") or ""),
        "mention": str(getattr(value, "mention", "") or (f"<@&{value.id}>" if getattr(value, "id", None) else "")),
        "member_count": float(len(getattr(value, "members", []) or [])), "color": str(color) if color is not None else "",
    }


def music(value: Any, now: datetime) -> dict[str, Any]:
    """The server's voice connection as Discord knows it; the bot adds what is
    playing and queued from the music cog (cogs/automations.py DiscordExecutor.info)."""
    voice = getattr(value, "voice_client", None)
    connected = voice is not None and bool(getattr(voice, "is_connected", lambda: False)())
    where = getattr(voice, "channel", None) if connected else None
    return {
        "in_voice": connected, "playing": connected and bool(voice.is_playing()), "paused": connected and bool(voice.is_paused()),
        "title": "", "link": "", "live": False, "requested_by": "", "queue_length": 0.0, "voice_channel": where,
        "listeners": float(sum(1 for m in getattr(where, "members", []) or [] if not getattr(m, "bot", False))), "by_automation": False,
    }


READERS = {"member": member, "channel": channel, "message": message, "server": server, "role": role, "music": music}


def info(kind: str, value: Any, now: datetime) -> dict[str, Any]:
    """Every output of an info node; empty values when there is nothing to read."""
    reader = READERS[kind]
    if value is None:
        return {key: _empty(found) for key, found in reader(_Nothing(), now).items()}
    return reader(value, now)


class _Nothing:
    """Stands in for a missing object, so an info node still gives its empty values."""


def _empty(value: Any) -> Any:
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        return 0.0
    if isinstance(value, str):
        return ""
    return None


def find(kind: str, query: str, guild: Any) -> Any:
    """A member, channel or role of the server by mention, ID or name (any case)."""
    query = (query or "").strip()
    if not query or guild is None:
        return None
    digits = query.strip("<@!#&>")
    if is_digits(digits):
        getter = {"member": "get_member", "channel": "get_channel", "role": "get_role"}[kind]
        found = getattr(guild, getter, lambda _id: None)(int(digits))
        if found is not None:
            return found
    pool = {"member": "members", "channel": "channels", "role": "roles"}[kind]
    wanted = query.lstrip("#@").casefold()
    for item in getattr(guild, pool, []) or []:
        names = [getattr(item, "name", "")] + ([getattr(item, "display_name", ""), getattr(item, "global_name", "")] if kind == "member" else [])
        if any(isinstance(n, str) and n.casefold() == wanted for n in names):
            return item
    return None
