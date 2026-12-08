"""Paid tiers bought through Discord (owner's premium plan, 2026-12-07).

Discord sells the tiers as server subscriptions (SKUs on the live app,
1048763611687948421). Each purchase is an entitlement: a server owns a SKU
from `starts_at` until `ends_at` (none for a test entitlement, which lasts
until it is deleted). This module keeps them in `guild_entitlements`, and
`utils/tiers` gives a server the best of its bought tier and its voted Plus.

Entitlements arrive two ways (cogs/premium.py): the gateway's
ENTITLEMENT_CREATE / UPDATE / DELETE events, which reach only the app that
sells the SKUs, and a poll of GET /applications/{app}/entitlements every few
minutes. Beta isn't the selling app, so it polls with the live app's ID and
token (`ENTITLEMENT_APP_ID`, `ENTITLEMENT_BOT_TOKEN` in its .env; owner's
choice A, 2026-12-07) and reads the same purchases.
"""

from __future__ import annotations

import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from utils.db import connect

# The SKUs the desktop session made on 2026-12-07 (Projects/neogigabot coordination note).
# PREMIUM_SKUS="plus:<id>,pro:<id>,ultimate:<id>" in .env replaces them.
DEFAULT_SKUS = {"1579623221928403056": "plus", "1579625067619553430": "pro", "1579625280916557904": "ultimate"}
ORDER = ("free", "plus", "pro", "ultimate")

SQL = ("CREATE TABLE IF NOT EXISTS guild_entitlements (id INTEGER PRIMARY KEY, guild_id INTEGER, user_id INTEGER, sku_id INTEGER NOT NULL, "
       "tier TEXT NOT NULL, kind INTEGER NOT NULL DEFAULT 0, starts_at INTEGER, ends_at INTEGER, deleted INTEGER NOT NULL DEFAULT 0, "
       "consumed INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL)")
TEST_KIND = 4  # TEST_MODE_PURCHASE; a developer test grant comes back as 8 with no start or end


def skus() -> dict[str, str]:
    """SKU id -> tier."""
    raw = os.getenv("PREMIUM_SKUS", "").strip()
    if not raw:
        return dict(DEFAULT_SKUS)
    found = {}
    for part in raw.split(","):
        tier, _, sku = part.partition(":")
        if tier.strip() in ORDER[1:] and sku.strip().isdigit():
            found[sku.strip()] = tier.strip()
    return found or dict(DEFAULT_SKUS)


def sku_for(tier: str) -> str | None:
    return next((sku for sku, level in skus().items() if level == tier), None)


def ensure(storage_path: Path) -> None:
    with connect(storage_path) as connection:
        connection.execute(SQL)


def _ts(value: Any) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, datetime):
        return int(value.timestamp())
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def from_api(data: dict[str, Any]) -> dict[str, Any]:
    """An entitlement as Discord's API sends it (JSON)."""
    return {"id": int(data["id"]), "guild_id": int(data["guild_id"]) if data.get("guild_id") else None,
            "user_id": int(data["user_id"]) if data.get("user_id") else None, "sku_id": int(data["sku_id"]),
            "kind": int(data.get("type") or 0), "starts_at": _ts(data.get("starts_at")), "ends_at": _ts(data.get("ends_at")),
            "deleted": bool(data.get("deleted")), "consumed": bool(data.get("consumed"))}


def from_object(entitlement: Any) -> dict[str, Any]:
    """An entitlement as discord.py gives it (gateway events)."""
    kind = getattr(entitlement, "type", 0)
    return {"id": int(entitlement.id), "guild_id": entitlement.guild_id, "user_id": entitlement.user_id, "sku_id": int(entitlement.sku_id),
            "kind": int(getattr(kind, "value", kind) or 0), "starts_at": _ts(entitlement.starts_at), "ends_at": _ts(entitlement.ends_at),
            "deleted": bool(entitlement.deleted), "consumed": bool(getattr(entitlement, "consumed", False))}


_recorded: dict[int, float] = {}  # entitlement id -> when this process last recorded it


def record(storage_path: Path, ent: dict[str, Any], *, deleted: bool | None = None) -> int | None:
    """Keep one entitlement. Returns its server's ID when it is for one of our
    tiers (so the caller can refresh that server's limits), else None."""
    tier = skus().get(str(ent["sku_id"]))
    if tier is None or not ent.get("guild_id"):
        return None  # not ours, or not for a server (server subscriptions always have one) (audit 5, F-251)
    ensure(storage_path)
    gone = ent["deleted"] if deleted is None else deleted
    now = time.time()
    _recorded[int(ent["id"])] = now  # to the fraction of a second, for sync's `since` (audit 5, F-211)
    if len(_recorded) > 1000:
        for old in [key for key, at in _recorded.items() if now - at > 3600]:
            del _recorded[old]
    with connect(storage_path) as connection:
        connection.execute(
            "INSERT INTO guild_entitlements (id, guild_id, user_id, sku_id, tier, kind, starts_at, ends_at, deleted, consumed, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET guild_id = excluded.guild_id, user_id = excluded.user_id, "
            "sku_id = excluded.sku_id, tier = excluded.tier, kind = excluded.kind, starts_at = excluded.starts_at, ends_at = excluded.ends_at, "
            "deleted = excluded.deleted, consumed = excluded.consumed, updated_at = excluded.updated_at",
            (ent["id"], ent["guild_id"], ent["user_id"], ent["sku_id"], tier, ent["kind"], ent["starts_at"], ent["ends_at"],
             int(bool(gone)), int(bool(ent["consumed"])), int(time.time())))
    return ent["guild_id"]


def sync(storage_path: Path, current: list[dict[str, Any]], since: float | None = None) -> set[int]:
    """Make the kept entitlements match a full list from the API (active ones
    only): new ones are added, kept ones missing from it are marked deleted.
    `since`: when the list was asked for; a row recorded at or after it (a
    purchase over the gateway while the poll waited) is left alone (audit 5, F-211).
    Returns the servers whose standing may have changed."""
    ensure(storage_path)
    changed: set[int] = set()
    seen = set()
    for ent in current:
        guild = record(storage_path, ent)
        if guild is not None:
            seen.add(ent["id"])
            changed.add(guild)
    with connect(storage_path) as connection:
        rows = connection.execute("SELECT id, guild_id, ends_at FROM guild_entitlements WHERE deleted = 0").fetchall()
        now = int(time.time())
        for row in rows:
            if since is not None and _recorded.get(int(row["id"]), 0.0) >= since:
                continue  # newer than the list
            if row["ends_at"] and int(row["ends_at"]) <= now:
                continue  # it ran to its end (the list leaves ended ones out): ended, not refunded (audit 5, F-210)
            if int(row["id"]) not in seen:
                connection.execute("UPDATE guild_entitlements SET deleted = 1, updated_at = ? WHERE id = ?", (int(time.time()), int(row["id"])))
                if row["guild_id"]:
                    changed.add(int(row["guild_id"]))
    return changed


def guild_tier(storage_path: Path | None, guild_id: int, now: float | None = None) -> str:
    """The best tier this server has bought and still owns, or "free"."""
    if storage_path is None:
        return "free"
    current = int(now if now is not None else time.time())
    ensure(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT tier FROM guild_entitlements WHERE guild_id = ? AND deleted = 0 AND (starts_at IS NULL OR starts_at <= ?) "
            "AND (ends_at IS NULL OR ends_at > ?)", (int(guild_id), current, current)).fetchall()
    found = [r["tier"] for r in rows if r["tier"] in ORDER]
    return max(found, key=ORDER.index) if found else "free"


def active(storage_path: Path, guild_id: int | None = None) -> list[dict[str, Any]]:
    """Owned entitlements (for the owner panel and the Voting module)."""
    ensure(storage_path)
    current = int(time.time())
    sql = ("SELECT * FROM guild_entitlements WHERE deleted = 0 AND (ends_at IS NULL OR ends_at > ?)" +
           (" AND guild_id = ?" if guild_id is not None else "") + " ORDER BY updated_at DESC")
    args = (current, int(guild_id)) if guild_id is not None else (current,)
    with connect(storage_path) as connection:
        return [{**dict(r), "test": int(r["kind"]) == TEST_KIND or (r["starts_at"] is None and r["ends_at"] is None)} for r in connection.execute(sql, args)]


def by_user(storage_path: Path, user_id: int) -> list[dict[str, Any]]:
    """The tiers a member bought and still owns, newest first (the website's
    "Your subscriptions"). A subscription with no end renews monthly; once it
    is canceled, Discord sets the end."""
    ensure(storage_path)
    current = int(time.time())
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT id, guild_id, sku_id, tier, kind, starts_at, ends_at FROM guild_entitlements WHERE user_id = ? AND deleted = 0 "
            "AND (ends_at IS NULL OR ends_at > ?) ORDER BY starts_at DESC", (int(user_id), current)).fetchall()
    return [{**dict(r), "id": str(r["id"]), "guild_id": str(r["guild_id"]) if r["guild_id"] else None, "sku_id": str(r["sku_id"]),
             "test": int(r["kind"]) == TEST_KIND or (r["starts_at"] is None and r["ends_at"] is None), **{"status": status(dict(r), current)}}
            for r in rows]


# ---------- overlaps and status: what to tell a buyer ----------

MANAGE = "Discord: User Settings, Subscriptions"
REFUND_URL = "https://support.discord.com/hc/en-us/requests/new"
DAY = 86400


def all_rows(storage_path: Path, limit: int = 1000) -> list[dict[str, Any]]:
    """Every purchase kept, newest first, ended and removed ones included (the
    owner panel's Subscriptions page, owner 2026-12-08)."""
    ensure(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute("SELECT * FROM guild_entitlements ORDER BY COALESCE(starts_at, 0) DESC, id DESC LIMIT ?", (int(limit),)).fetchall()
    return [{**dict(r), "id": str(r["id"]), "guild_id": str(r["guild_id"]) if r["guild_id"] else None,
             "user_id": str(r["user_id"]) if r["user_id"] else None, "sku_id": str(r["sku_id"])} for r in rows]


def get_row(storage_path: Path, entitlement_id: int) -> dict[str, Any] | None:
    """One kept purchase by its ID, however many there are (audit 5, F-251)."""
    ensure(storage_path)
    with connect(storage_path) as connection:
        r = connection.execute("SELECT * FROM guild_entitlements WHERE id = ?", (int(entitlement_id),)).fetchone()
    return None if r is None else {**dict(r), "id": str(r["id"]), "guild_id": str(r["guild_id"]) if r["guild_id"] else None,
                                   "user_id": str(r["user_id"]) if r["user_id"] else None, "sku_id": str(r["sku_id"])}


def is_test(row: dict[str, Any]) -> bool:
    return int(row.get("kind") or 0) == TEST_KIND or (row.get("starts_at") is None and row.get("ends_at") is None)


def summary(rows: list[dict[str, Any]], now: float | None = None) -> dict[str, Any]:
    """Totals for the owner: paying subscriptions per tier (real purchases that
    still renew), and new and canceled in the last 7 and 30 days. Each row needs
    its "status" (status()) and, when known, "canceled_at"."""
    current = int(now if now is not None else time.time())
    paying = {t: 0 for t in ORDER[1:]}
    ending = {t: 0 for t in ORDER[1:]}
    new = {7: 0, 30: 0}
    canceled = {7: 0, 30: 0}
    for row in rows:
        if is_test(row) or row.get("deleted"):
            continue
        state = (row.get("status") or {}).get("state")
        live = not row.get("ends_at") or int(row["ends_at"]) > current
        if live and state == "active" and row["tier"] in paying:
            paying[row["tier"]] += 1
        elif live and state == "canceled" and row["tier"] in ending:
            ending[row["tier"]] += 1
        for days in (7, 30):
            if row.get("starts_at") and current - int(row["starts_at"]) <= days * DAY:
                new[days] += 1
            gone = row.get("canceled_at") or (row.get("ends_at") if row.get("ends_at") and int(row["ends_at"]) <= current else None)
            if gone and current - int(gone) <= days * DAY:
                canceled[days] += 1
    return {"paying": paying, "ending": ending, "new": new, "canceled": canceled}


def known_ids(storage_path: Path) -> set[int]:
    ensure(storage_path)
    with connect(storage_path) as connection:
        return {int(r[0]) for r in connection.execute("SELECT id FROM guild_entitlements")}


def owned(storage_path: Path, guild_id: int, now: float | None = None) -> list[dict[str, Any]]:
    """The server's active purchases, best tier first."""
    current = int(now if now is not None else time.time())
    ensure(storage_path)
    with connect(storage_path) as connection:
        rows = [dict(r) for r in connection.execute(
            "SELECT * FROM guild_entitlements WHERE guild_id = ? AND deleted = 0 AND (starts_at IS NULL OR starts_at <= ?) "
            "AND (ends_at IS NULL OR ends_at > ?)", (int(guild_id), current, current))]
    return sorted(rows, key=lambda r: ORDER.index(r["tier"]) if r["tier"] in ORDER else 0, reverse=True)


def overlap_notice(storage_path: Path, ent: dict[str, Any], server_name: str, now: float | None = None) -> str | None:
    """What to tell the buyer of a new purchase when the server already has a
    paid tier: a double buy (same or lower tier: it adds nothing). An upgrade
    needs no notice: Discord swaps the tier (UX-91). None when there is nothing to say."""
    tier = skus().get(str(ent["sku_id"]))
    if tier is None or not ent.get("guild_id"):
        return None
    names = {"plus": "Plus", "pro": "Pro", "ultimate": "Ultimate"}
    others = [r for r in owned(storage_path, ent["guild_id"], now) if int(r["id"]) != int(ent["id"])]
    if not others:
        return None
    best = others[0]["tier"]
    if ORDER.index(best) >= ORDER.index(tier):
        return (f"Thanks for buying **{names[tier]}** for **{server_name}**! Heads-up: that server already has **{names[best]}**, "
                f"so {names[tier]} doesn't add anything right now. If you didn't mean to buy it, cancel it in {MANAGE}, "
                f"and ask Discord for a refund: {REFUND_URL}")
    # An upgrade: Discord swaps the tier in the same subscription (the owner's own upgrade on
    # 2026-12-08 deleted the Plus entitlement 8 seconds after Ultimate started), so nothing to say (UX-91).
    return None


def overlap(storage_path: Path, ent: dict[str, Any], now: float | None = None) -> tuple[str, dict[str, str]] | None:
    """Which buyer message a new purchase calls for, with what fills it (utils/buyer_dms.py): ("double_buy", ...)
    when the server already has the same or a higher paid tier, ("upgrade", ...) when it had a lower one, else None."""
    tier = skus().get(str(ent["sku_id"]))
    if tier is None or not ent.get("guild_id"):
        return None
    names = {"plus": "Plus", "pro": "Pro", "ultimate": "Ultimate"}
    others = [r for r in owned(storage_path, ent["guild_id"], now) if int(r["id"]) != int(ent["id"])]
    if not others:
        return None
    best = others[0]["tier"]
    kind = "double_buy" if ORDER.index(best) >= ORDER.index(tier) else "upgrade"
    return kind, {"tier": names[tier], "had": names.get(best, best)}


def left_notice(server_name: str, tier: str) -> str:
    names = {"plus": "Plus", "pro": "Pro", "ultimate": "Ultimate"}
    return (f"Neo-GigaBot was removed from **{server_name}**, but your **{names.get(tier, tier)}** subscription for it is still active "
            f"and keeps renewing. It comes back if the bot is added again. To stop paying, cancel it in {MANAGE}.")


SUB_ACTIVE, SUB_ENDING, SUB_INACTIVE = 0, 1, 2  # Discord's subscription statuses


def from_subscription(sub: dict[str, Any]) -> dict[str, Any]:
    """Discord's subscription object (GET /skus/{sku}/subscriptions), as the
    fields people need: status, when it was canceled, the period it is in, and
    a tier change waiting for the renewal (owner, 2026-12-08)."""
    renewal = [str(x) for x in (sub.get("renewal_sku_ids") or [])]
    now_skus = [str(x) for x in (sub.get("sku_ids") or [])]
    by_sku = skus()  # SKU id -> tier
    renewal_tier = next((by_sku[x] for x in renewal if x in by_sku), None) if renewal and renewal != now_skus else None
    return {"subscription_id": str(sub.get("id") or ""), "sub_status": int(sub.get("status") or 0),
            "canceled_at": _ts(sub.get("canceled_at")), "period_start": _ts(sub.get("current_period_start")),
            "period_end": _ts(sub.get("current_period_end")), "renewal_tier": renewal_tier,
            "entitlement_ids": [str(x) for x in (sub.get("entitlement_ids") or [])]}


def status(row: dict[str, Any], now: float | None = None, sub: dict[str, Any] | None = None) -> dict[str, Any]:
    """A purchase's state for people: active and renewing, canceled with days
    left, or a test. With Discord's subscription (from_subscription) it also
    knows when it was canceled and the exact renewal or last day."""
    current = int(now if now is not None else time.time())
    ends = row.get("ends_at")
    test = int(row.get("kind") or 0) == TEST_KIND or (row.get("starts_at") is None and ends is None)
    if test:
        return {"state": "test", "label": "Test subscription", "days_left": None}
    if sub:
        end = ends or sub.get("period_end")
        days = max(0, -(-(int(end) - current) // DAY)) if end else None
        left = f": {days} day{'s' if days != 1 else ''} left" if days is not None else ""
        if sub["sub_status"] == SUB_INACTIVE and not (days and sub.get("canceled_at")):
            return {"state": "inactive", "label": "Canceled, not renewing", "days_left": None}
        # Discord marks a canceled subscription inactive at once while the purchase keeps
        # running to the end of the paid month (seen 2026-12-08): show the days left.
        if sub["sub_status"] == SUB_ENDING or sub.get("canceled_at") or ends:
            return {"state": "canceled", "label": "Canceled" + left, "days_left": days}
        label = "Active, renews monthly"
        if sub.get("renewal_tier"):
            label = f"Active, changes to {sub['renewal_tier'].title()} at renewal"
        return {"state": "active", "label": label, "days_left": None}
    if ends:
        days = max(0, -(-(int(ends) - current) // DAY))
        return {"state": "canceled", "label": f"Canceled: {days} day{'s' if days != 1 else ''} left", "days_left": days}
    return {"state": "active", "label": "Active, renews monthly", "days_left": None}
