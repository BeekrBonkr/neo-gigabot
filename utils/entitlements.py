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


def record(storage_path: Path, ent: dict[str, Any], *, deleted: bool | None = None) -> int | None:
    """Keep one entitlement. Returns its server's ID when it is for one of our
    tiers (so the caller can refresh that server's limits), else None."""
    tier = skus().get(str(ent["sku_id"]))
    if tier is None:
        return None
    ensure(storage_path)
    gone = ent["deleted"] if deleted is None else deleted
    with connect(storage_path) as connection:
        connection.execute(
            "INSERT INTO guild_entitlements (id, guild_id, user_id, sku_id, tier, kind, starts_at, ends_at, deleted, consumed, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET guild_id = excluded.guild_id, user_id = excluded.user_id, "
            "sku_id = excluded.sku_id, tier = excluded.tier, kind = excluded.kind, starts_at = excluded.starts_at, ends_at = excluded.ends_at, "
            "deleted = excluded.deleted, consumed = excluded.consumed, updated_at = excluded.updated_at",
            (ent["id"], ent["guild_id"], ent["user_id"], ent["sku_id"], tier, ent["kind"], ent["starts_at"], ent["ends_at"],
             int(bool(gone)), int(bool(ent["consumed"])), int(time.time())))
    return ent["guild_id"]


def sync(storage_path: Path, current: list[dict[str, Any]]) -> set[int]:
    """Make the kept entitlements match a full list from the API (active ones
    only): new ones are added, kept ones missing from it are marked deleted.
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
        rows = connection.execute("SELECT id, guild_id FROM guild_entitlements WHERE deleted = 0").fetchall()
        for row in rows:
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
             "test": int(r["kind"]) == TEST_KIND or (r["starts_at"] is None and r["ends_at"] is None)} for r in rows]
