"""Per-server limits by tier (owner's premium plan, 2026-12-07).

Phase 1: every server is on Free, with the lowered free limits. Later phases
add tables for Plus, Pro and Ultimate and work out a server's tier from votes
and subscriptions, so limit checks call `limit()` with the server's ID.

The owner can boost one server from the owner panel (owner, 2026-12-07): a
multiplier on every limit, and a value of its own for any single limit, which
wins over the multiplier. Boosts are kept in `guild_limit_boosts` and cached
here; `load()` runs at startup.

A server that already has more than a limit keeps what it has: checks only
refuse adding more. Playlists are per member, so a server boost doesn't
change them.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from utils.db import connect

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

# What a boost can change, with names for the owner panel and the most any one
# server may get (Discord's own caps, or what the bot can carry).
BOOSTABLE: dict[str, tuple[str, int]] = {
    "automations": ("Automations", 200),
    "tags": ("Tags", 5000),
    "forms": ("Forms", 500),
    "questions": ("Questions per form", 100),
    "responses": ("Responses kept per form", 1_000_000),
    "role_menus": ("Role menus", 1000),
    "reaction_roles": ("Reaction roles", 10_000),
    "activity_rows": ("Activity log entries", 1_000_000),
}
MULTIPLIER_RANGE = (1.0, 50.0)

BOOST_SQL = ("CREATE TABLE IF NOT EXISTS guild_limit_boosts (guild_id INTEGER PRIMARY KEY, multiplier REAL NOT NULL DEFAULT 1, "
             "overrides TEXT NOT NULL DEFAULT '{}', note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")

_boosts: dict[int, dict[str, Any]] = {}


class BoostError(ValueError):
    pass


def tier(guild_id: int | None = None) -> str:
    """The server's tier. Everyone is on Free until the voting phase."""
    return "free"


def base(key: str, guild_id: int | None = None) -> int:
    """The tier's limit, before any boost."""
    if key == "automations":
        from utils.automations import model  # its own table, read live
        return int(model.LIMITS["automations_per_guild"])
    return TIERS[tier(guild_id)][key]


def limit(key: str, guild_id: int | None = None) -> int:
    """The limit `key` for this server, boosts included."""
    value = base(key, guild_id)
    boost = _boosts.get(int(guild_id)) if guild_id is not None else None
    if not boost or key not in BOOSTABLE:
        return value
    if key in boost["overrides"]:
        return boost["overrides"][key]
    return min(BOOSTABLE[key][1], math.ceil(value * boost["multiplier"]))


def load(storage_path: Path) -> None:
    with connect(storage_path) as connection:
        connection.execute(BOOST_SQL)
        rows = connection.execute("SELECT guild_id, multiplier, overrides, note FROM guild_limit_boosts").fetchall()
    _boosts.clear()
    for row in rows:
        try:
            overrides = {k: int(v) for k, v in json.loads(row["overrides"] or "{}").items() if k in BOOSTABLE}
        except (ValueError, TypeError, AttributeError):
            overrides = {}
        _boosts[int(row["guild_id"])] = {"multiplier": float(row["multiplier"] or 1), "overrides": overrides, "note": row["note"] or ""}


def boost_view(guild_id: int) -> dict[str, Any]:
    """What the owner panel shows: the boost and every limit before and after."""
    boost = _boosts.get(int(guild_id)) or {"multiplier": 1.0, "overrides": {}, "note": ""}
    return {
        "multiplier": boost["multiplier"], "note": boost["note"], "range": list(MULTIPLIER_RANGE),
        "limits": [{"key": key, "label": label, "base": base(key, guild_id), "value": limit(key, guild_id),
                    "override": boost["overrides"].get(key), "max": most} for key, (label, most) in BOOSTABLE.items()],
    }


def set_boost(storage_path: Path, guild_id: int, multiplier: Any = 1, overrides: Any = None, note: Any = "") -> dict[str, Any]:
    """Save a server's boost. A multiplier of 1 and no overrides removes it.
    An override left empty goes back to the multiplier."""
    try:
        factor = round(float(multiplier), 2)
    except (TypeError, ValueError):
        raise BoostError("The multiplier must be a number, like 2 or 1.5.") from None
    low, high = MULTIPLIER_RANGE
    if not low <= factor <= high:
        raise BoostError(f"The multiplier must be between {low:g} and {high:g}.")
    cleaned: dict[str, int] = {}
    for key, raw in (overrides or {}).items():
        if key not in BOOSTABLE:
            raise BoostError(f"There is no limit called {key}.")
        if raw is None or str(raw).strip() == "":
            continue
        try:
            value = int(str(raw).replace(",", "").strip())
        except ValueError:
            raise BoostError(f"{BOOSTABLE[key][0]} must be a whole number.") from None
        if not 0 <= value <= BOOSTABLE[key][1]:
            raise BoostError(f"{BOOSTABLE[key][0]} can be from 0 to {BOOSTABLE[key][1]:,}.")
        cleaned[key] = value
    text = str(note or "").strip()[:200]
    with connect(storage_path) as connection:
        connection.execute(BOOST_SQL)
        if factor == 1 and not cleaned:
            connection.execute("DELETE FROM guild_limit_boosts WHERE guild_id = ?", (int(guild_id),))
            _boosts.pop(int(guild_id), None)
        else:
            connection.execute(
                "INSERT INTO guild_limit_boosts (guild_id, multiplier, overrides, note) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(guild_id) DO UPDATE SET multiplier = excluded.multiplier, overrides = excluded.overrides, "
                "note = excluded.note, updated_at = CURRENT_TIMESTAMP",
                (int(guild_id), factor, json.dumps(cleaned), text))
            _boosts[int(guild_id)] = {"multiplier": factor, "overrides": cleaned, "note": text}
    return boost_view(guild_id)
