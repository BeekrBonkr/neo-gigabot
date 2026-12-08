"""Per-server limits by tier (owner's premium plan, 2026-12-07).

Phase 1 lowered the free limits. Phase 2c adds Plus, earned by votes (see
`utils/votes.plus_state`); paid tiers come later. Limit checks call `limit()`
with the server's ID, which works out its tier.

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
import logging
import math
import time
from pathlib import Path
from typing import Any

from utils.db import connect

LOGGER = logging.getLogger(__name__)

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

# Plus (phase 2c): earned by votes, 4 on each list in the last 7 days. About
# where Free was before phase 1 (owner's sheet).
PLUS: dict[str, int] = {
    "automations": 25,
    "tags": 50,
    "forms": 10,
    "questions": 25,
    "responses": 5000,
    "role_menus": 25,
    "reaction_roles": 100,
    "activity_rows": 5000,
    "playlists": 10,        # per member: a server's Plus doesn't change them (member perks come with streaks)
    "songs": 100,
}

# Pro and Ultimate: sold through Discord as server subscriptions (utils/entitlements.py).
# The owner's sheet; /premium shows the same numbers (panel/premium.py).
PRO: dict[str, int] = {
    "automations": 50, "tags": 150, "forms": 25, "questions": 30, "responses": 15000,
    "role_menus": 50, "reaction_roles": 250, "activity_rows": 25000,
    "playlists": 10, "songs": 100,  # per member: playlists follow the member's own votes
}
ULTIMATE: dict[str, int] = {
    "automations": 100, "tags": 500, "forms": 50, "questions": 40, "responses": 50000,
    "role_menus": 100, "reaction_roles": 500, "activity_rows": 100000,
    "playlists": 10, "songs": 100,
}

TIERS: dict[str, dict[str, int]] = {"free": FREE, "plus": PLUS, "pro": PRO, "ultimate": ULTIMATE}
TIER_NAMES = {"free": "Free", "plus": "Plus", "pro": "Pro", "ultimate": "Ultimate"}
TIER_ORDER = ("free", "plus", "pro", "ultimate")
TIER_CACHE_SECONDS = 60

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


_storage: Path | None = None
_tier_cache: dict[int, tuple[float, str, float]] = {}

# Member perks (phase 2d): playlists only, for now. A member gets the best of their own
# votes and the best tier of any server they share with the bot (owner's choice A,
# 2026-12-08), the numbers /premium shows for each tier.
MEMBER_TIERS: dict[str, dict[str, int]] = {
    "free": {"playlists": FREE["playlists"], "songs": FREE["songs"]},
    "plus": {"playlists": 25, "songs": 250},
    "pro": {"playlists": 50, "songs": 500},
    "ultimate": {"playlists": 100, "songs": 1000},
}

# Set by the bot at startup: the ids of the servers a member shares with it.
member_guilds: Any = None


def tier(guild_id: int | None = None) -> str:
    """The server's tier: the best of what it bought through Discord and Plus
    while its votes earn it (and for the 2-day grace after), else Free.
    Cached for a minute; a vote or a purchase clears it."""
    if guild_id is None or _storage is None:
        return "free"
    return _standing(int(guild_id))[0]


def bonus(guild_id: int | None = None) -> float:
    """The streak bonus on this server's limits: only while it has Plus."""
    if guild_id is None or _storage is None:
        return 0.0
    return _standing(int(guild_id))[1]


def _standing(gid: int) -> tuple[str, float]:
    cached = _tier_cache.get(gid)
    now = time.monotonic()
    if cached and cached[0] > now:
        return cached[1], cached[2]
    from utils import entitlements, votes  # they keep the votes and purchases; this only reads them
    failed = False  # a read that broke is logged and not cached as the answer (audit 5, F-212)
    try:
        found = "plus" if votes.plus_state(_storage, gid)["plus"] else "free"
    except Exception:  # noqa: BLE001 - a broken votes table must never stop a limit check
        LOGGER.exception("Could not read the votes of server %s for its tier", gid)
        found, failed = "free", True
    try:
        bought = entitlements.guild_tier(_storage, gid)
    except Exception:  # noqa: BLE001
        LOGGER.exception("Could not read the purchases of server %s for its tier", gid)
        bought, failed = "free", True
    if TIER_ORDER.index(bought) > TIER_ORDER.index(found):
        found = bought
    try:
        from utils import vote_perks  # a 365-point streak's free month
        if vote_perks.gift_until(_storage, gid):
            found = vote_perks.GIFT_TIER
    except Exception:  # noqa: BLE001
        LOGGER.exception("Could not read the gift month of server %s", gid)
        failed = True
    try:
        from utils import owner_tiers  # a tier the owner granted from the owner panel
        given = owner_tiers.granted(_storage, gid)
        if given and TIER_ORDER.index(given["tier"]) > TIER_ORDER.index(found):
            found = given["tier"]
    except Exception:  # noqa: BLE001
        LOGGER.exception("Could not read the owner grant of server %s", gid)
        failed = True
    try:
        extra = votes.server_streak(_storage, gid)["bonus"] if found != "free" else 0.0
    except Exception:  # noqa: BLE001
        LOGGER.exception("Could not read the streak of server %s", gid)
        extra, failed = 0.0, True
    if failed:
        if cached:  # the last good answer stands until a read works again
            return cached[1], cached[2]
        return found, extra
    _tier_cache[gid] = (now + TIER_CACHE_SECONDS, found, extra)
    return found, extra


def plus_name(guild_id: int | None, *, paid: bool | None = None) -> str:
    """Plus with where it comes from (owner naming, 2026-12-08, audit 5 UX-113): Free Plus from votes alone,
    Paid Plus bought without votes, Premium Plus when both. The same Plus limits under each name."""
    from utils import entitlements, votes

    voted = bought = False
    if guild_id is not None and _storage is not None:
        try:
            voted = bool(votes.plus_state(_storage, int(guild_id))["plus"])
            bought = entitlements.guild_tier(_storage, int(guild_id)) == "plus" if paid is None else paid
        except Exception:  # noqa: BLE001 - a name only: plain Plus when the tables can't be read
            return "Plus"
    elif paid:
        bought = True
    if voted and bought:
        return "Premium Plus"
    return "Paid Plus" if bought else "Free Plus"


def source(guild_id: int | None) -> str:
    """Where the server's tier comes from: "free", "votes", "purchase", "gift" (a gift month) or "grant" (the owner
    granted it). When two give the same tier, the one the server earned or paid for is named."""
    level = tier(guild_id)
    if level == "free" or guild_id is None or _storage is None:
        return "free"
    from utils import entitlements, owner_tiers, vote_perks, votes
    gid = int(guild_id)
    try:
        if entitlements.guild_tier(_storage, gid) == level:
            return "purchase"
        if level == "plus" and votes.plus_state(_storage, gid)["plus"]:
            return "votes"
        if level == vote_perks.GIFT_TIER and vote_perks.gift_until(_storage, gid):
            return "gift"
        if (owner_tiers.granted(_storage, gid) or {}).get("tier") == level:
            return "grant"
    except Exception:  # noqa: BLE001 - a name only
        LOGGER.exception("Could not tell where the tier of server %s comes from", gid)
    return "votes" if level == "plus" else "purchase"


SOURCE_NAMES = {"free": "Free", "votes": "Votes", "purchase": "Purchase", "gift": "Gift month", "grant": "Owner grant"}


def tier_label(guild_id: int | None) -> str:
    """The server's tier as the site and bot show it: Plus says where it comes from (UX-113), and a tier the owner
    granted says "(from the developer)" (owner, 2026-12-08)."""
    level = tier(guild_id)
    if level != "free" and source(guild_id) == "grant":
        return f"{TIER_NAMES[level]} (from the developer)"
    return plus_name(guild_id) if level == "plus" else TIER_NAMES[level]


def member_standing(user_id: int | None) -> dict[str, Any]:
    """Where a member's playlist limits come from: their own votes, or the best
    tier of a server they share with the bot, whichever is higher.
    {"tier", "source": "free" | "votes" | "grant" | "server", "guild_id"}"""
    best: dict[str, Any] = {"tier": "free", "source": "free", "guild_id": None}
    if user_id is None or _storage is None:
        return best
    from utils import owner_tiers, votes
    try:
        own = votes.member_tier(_storage, int(user_id))
    except Exception:  # noqa: BLE001
        own = "free"
    if own != "free":
        best = {"tier": own, "source": "votes", "guild_id": None}
    try:  # a playlist tier the owner granted from the owner panel (step 4)
        given = owner_tiers.member_granted(_storage, int(user_id))
    except Exception:  # noqa: BLE001
        given = None
    if given and TIER_ORDER.index(given["tier"]) > TIER_ORDER.index(best["tier"]):
        best = {"tier": given["tier"], "source": "grant", "guild_id": None}
    try:
        guild_ids = list(member_guilds(int(user_id))) if member_guilds else []
    except Exception:  # noqa: BLE001 - votes still count
        guild_ids = []
    for gid in guild_ids:
        level = tier(gid)
        if TIER_ORDER.index(level) > TIER_ORDER.index(best["tier"]):
            best = {"tier": level, "source": "server", "guild_id": int(gid)}
    return best


def member_limit(key: str, user_id: int | None) -> int:
    """A per-member limit (playlists, songs): see member_standing."""
    return MEMBER_TIERS[member_standing(user_id)["tier"]][key]


def forget(guild_id: int | None = None) -> None:
    """Drop the cached tier (one server, or all) after its votes changed."""
    if guild_id is None:
        _tier_cache.clear()
    else:
        _tier_cache.pop(int(guild_id), None)


def base(key: str, guild_id: int | None = None) -> int:
    """The tier's limit, before any boost."""
    current = tier(guild_id)
    if key == "automations" and current == "free":
        from utils.automations import model  # its own table, read live
        return int(model.LIMITS["automations_per_guild"])
    return TIERS[current][key]


def limit(key: str, guild_id: int | None = None) -> int:
    """The limit `key` for this server, boosts included."""
    value = base(key, guild_id)
    extra = bonus(guild_id)
    if extra and key in BOOSTABLE:
        value = min(BOOSTABLE[key][1], math.ceil(value * (1 + extra)))
    boost = _boosts.get(int(guild_id)) if guild_id is not None else None
    if not boost or key not in BOOSTABLE:
        return value
    if key in boost["overrides"]:
        return boost["overrides"][key]
    return min(BOOSTABLE[key][1], math.ceil(value * boost["multiplier"]))


def load(storage_path: Path) -> None:
    global _storage
    _storage = storage_path
    _tier_cache.clear()
    # Every table a tier check reads is made here, once, at startup: made later, on first use, the CREATE needs a
    # write lock, and a caller that checks a limit inside its own open write would wait on itself until the timeout.
    from utils import buyer_dms, entitlements, owner_tiers, vote_perks, votes
    owner_tiers.ensure(storage_path)
    vote_perks.ensure(storage_path)  # the gift month (vote_gift_runs came with F-193 and froze the first live start)
    entitlements.ensure(storage_path)
    with connect(storage_path) as connection:
        votes._ensure_2b(connection)
        for sql in buyer_dms.SQL:
            connection.execute(sql)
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
        "tier": tier(guild_id), "tier_name": TIER_NAMES[tier(guild_id)], "tier_label": tier_label(guild_id), "bonus": bonus(guild_id),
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


# ---------- phase 2e: what voting would unlock, and what a server uses ----------

NOUNS = {"automations": "automations", "tags": "tags", "forms": "forms", "questions": "questions per form",
         "responses": "responses per form", "role_menus": "role menus", "reaction_roles": "reaction roles",
         "activity_rows": "activity log entries"}
USAGE_SQL = {
    "automations": "SELECT COUNT(*) FROM automations WHERE guild_id = ? AND builtin = ''",
    "tags": "SELECT COUNT(*) FROM tags WHERE guild_id = ?",
    "forms": "SELECT COUNT(*) FROM forms WHERE guild_id = ? AND kind = 'general'",
    "role_menus": "SELECT COUNT(*) FROM role_menus WHERE guild_id = ?",
    "reaction_roles": "SELECT COUNT(*) FROM reaction_roles WHERE guild_id = ?",
    "activity_rows": "SELECT COUNT(*) FROM activity_log WHERE guild_id = ?",
}


# Set by tier rules (owner panel): None follows PREMIUM_PURCHASE in .env, True or False wins over it.
SELLING: bool | None = None
SOLD_TIERS: tuple[str, ...] = ("plus", "pro", "ultimate")  # tiers that get a Purchase button


def selling() -> bool:
    """Whether buying is on: the owner's switch on the Tier rules page, else PREMIUM_PURCHASE=1."""
    import os

    if SELLING is not None:
        return SELLING
    return os.getenv("PREMIUM_PURCHASE", "").strip() == "1"


def _on_sale(level: str) -> bool:
    """Whether the owner turned buying on and the tier is sold and has a SKU."""
    from utils import entitlements

    return selling() and level in SOLD_TIERS and entitlements.sku_for(level) is not None


def tiers_page() -> str:
    """The website's Tiers and benefits page (/premium), or "" when no website is set (WEBSITE_URL), so a copy
    without the site never links to one. Comparing tiers can always be offered; buying is only mentioned when
    PREMIUM_PURCHASE=1 (UX-110)."""
    import os

    from utils.config import _http_url

    base = _http_url(os.getenv("WEBSITE_URL", ""))
    return f"{base}/premium" if base else ""


def compare_line(text: str = "") -> str:
    """The words that end a limit message with a link to compare the tiers, unless the message already has it."""
    page = tiers_page()
    return f" Compare the tiers: {page}" if page and page not in text else ""


def vote_hint(key: str, guild_id: int | None) -> str:
    """Added to a limit message: on Free, what Plus gives and that votes get it (or buying it);
    above Free, the next tier that raises this limit, if it can be bought (audit 5, UX-110). Then a link to
    compare the tiers on the website (todo board, 2026-12-08)."""
    if guild_id is None or key not in NOUNS:
        return ""
    from utils import entitlements

    level, current = tier(guild_id), limit(key, guild_id)
    hint = ""
    if level == "free":
        plus = PLUS[key]
        if plus > current:
            bought = " or $1.99 a month" if _on_sale("plus") else ""
            hint = f" Servers that vote get Plus for free{bought}, with {plus:,} {NOUNS[key]}: see `/vote`."
    else:
        for higher in entitlements.ORDER[entitlements.ORDER.index(level) + 1:]:
            if base_for(higher, key) > current and _on_sale(higher):
                page = tiers_page()
                hint = f" {TIER_NAMES[higher]} gives {base_for(higher, key):,} {NOUNS[key]}: " + (f"see {page}" if page else "see the Tiers page on the website.")
                break
    return hint + compare_line(hint)


def usage(guild_id: int) -> list[dict[str, Any]]:
    """Each server-wide limit with how much of it the server uses, for its
    Premium card. A count the bot can't read shows as None."""
    rows = []
    for key, sql in USAGE_SQL.items():
        used = None
        if _storage is not None:
            try:
                with connect(_storage) as connection:
                    used = int(connection.execute(sql, (int(guild_id),)).fetchone()[0])
            except Exception:  # noqa: BLE001 - a table that doesn't exist yet: nothing used
                used = 0
        rows.append({"key": key, "label": BOOSTABLE[key][0], "used": used, "limit": limit(key, guild_id),
                     "plus": PLUS[key], "free": base_for("free", key)})
    return rows


def base_for(level: str, key: str) -> int:
    if key == "automations" and level == "free":
        from utils.automations import model
        return int(model.LIMITS["automations_per_guild"])
    return TIERS[level][key]
