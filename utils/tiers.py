"""Per-server limits by tier (owner's premium plan, 2026-12-07).

Phase 1 (this file as it stands): every server is on Free, with the lowered
free limits. Later phases add tables for Plus, Pro and Ultimate and work out a
server's tier from votes and subscriptions, so limit checks call `limit()`
with the server's ID now even though it doesn't change the answer yet.

A server that already has more than a limit keeps what it has: checks only
refuse adding more. Playlists are per member, not per server.
"""

from __future__ import annotations

FREE: dict[str, int] = {
    "tags": 25,             # was 50
    "forms": 5,             # was 20
    "questions": 15,        # per form; was 30
    "responses": 1000,      # kept per form; was 5,000
    "role_menus": 10,       # was 25
    "reaction_roles": 50,   # was 100
    "activity_rows": 2000,  # activity log rows kept per server; was 5,000
    "playlists": 10,        # per member; raised from 5 (owner: playlists are cheap)
    "songs": 100,           # per playlist; raised from 50
}

TIERS: dict[str, dict[str, int]] = {"free": FREE}


def tier(guild_id: int | None = None) -> str:
    """The server's tier. Everyone is on Free until the voting phase."""
    return "free"


def limit(key: str, guild_id: int | None = None) -> int:
    """The limit `key` for this server (or the free limit with no server)."""
    return TIERS[tier(guild_id)][key]
