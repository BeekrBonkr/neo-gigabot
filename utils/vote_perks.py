"""Streak perks and vote roles (owner's premium plan, phase 2d, 2026-12-07).

- Voter role: whoever votes gets the bot setting `voter_role` (a role in the
  support server) for 12 hours after their last vote, wherever it counts.
- 30 days: the server's admins can give the bot its own avatar and banner in
  that server. The images are kept here; when the streak breaks the bot goes
  back to its normal look, and the saved images come back at 30 days again.
- 60 days: early access, a switch the admins turn on; features the owner marks
  "early access" check `early_access()`.
- 100 days: the server's owner gets the bot setting `supporter_role` in the
  support server while the streak lasts. Admins can list the server on the
  public supporters list.
- 365 streak points (a day on all three lists counts twice): a free month of Ultimate (the highest tier). It starts by itself, and waits while the server already pays for Ultimate.

The cog (cogs/voting.py) applies roles and looks every 10 minutes; this module
only keeps the records.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from utils.db import connect

VOTER_ROLE_SECONDS = 12 * 3600
MAX_IMAGE_BYTES = 8 * 1024 * 1024
IMAGE_KINDS = ("avatar", "banner")
GIFT_TIER = "ultimate"
GIFT_SECONDS = 30 * 86400  # one month of the gift tier
GIFT_ENABLED = True        # tier rules can turn the streak gift off; one already given still starts

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS voter_role_grants (user_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, granted_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS supporter_grants (guild_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, support_guild_id INTEGER NOT NULL, "
    "granted_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS vote_profiles (guild_id INTEGER PRIMARY KEY, avatar INTEGER NOT NULL DEFAULT 0, banner INTEGER NOT NULL DEFAULT 0, "
    "applied INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS vote_guild_options (guild_id INTEGER PRIMARY KEY, early_access INTEGER NOT NULL DEFAULT 0, "
    "listed INTEGER NOT NULL DEFAULT 0, announced TEXT NOT NULL DEFAULT '{}')",
    "CREATE TABLE IF NOT EXISTS vote_gifts (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, run_start INTEGER NOT NULL, "
    "number INTEGER NOT NULL, tier TEXT NOT NULL, months INTEGER NOT NULL, given_at INTEGER NOT NULL, used_at INTEGER, "
    "UNIQUE (guild_id, run_start, number))",
    # The current streak run of each server, so a gift is given once per run
    # (audit 5, F-193): a run ends when the streak falls to under half of
    # what it was last seen at. last_streak is the streak at the last check.
    "CREATE TABLE IF NOT EXISTS vote_gift_runs (guild_id INTEGER PRIMARY KEY, run_start INTEGER NOT NULL, last_streak INTEGER NOT NULL)",
)


class PerkError(ValueError):
    pass


def ensure(storage_path: Path) -> None:
    with connect(storage_path) as connection:
        for sql in SCHEMA:
            connection.execute(sql)


# ---------- voter role ----------

def grant_voter(storage_path: Path, user_id: int, guild_id: int, now: float | None = None) -> None:
    ensure(storage_path)
    with connect(storage_path) as connection:
        connection.execute("INSERT INTO voter_role_grants (user_id, guild_id, granted_at) VALUES (?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET "
                           "guild_id = excluded.guild_id, granted_at = excluded.granted_at",
                           (int(user_id), int(guild_id), int(now if now is not None else time.time())))


def expired_voters(storage_path: Path, now: float | None = None) -> list[dict[str, int]]:
    """Voter roles to take back: the member's last vote is over 12 hours old.
    Their rows are removed; the caller takes the roles off."""
    current = int(now if now is not None else time.time())
    ensure(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT g.user_id, g.guild_id FROM voter_role_grants g WHERE COALESCE((SELECT MAX(voted_at) FROM votes v WHERE v.user_id = g.user_id), 0) "
            "< ? AND g.granted_at < ?", (current - VOTER_ROLE_SECONDS, current - VOTER_ROLE_SECONDS)).fetchall()
        found = [{"user_id": int(r["user_id"]), "guild_id": int(r["guild_id"])} for r in rows]
        connection.executemany("DELETE FROM voter_role_grants WHERE user_id = ?", [(f["user_id"],) for f in found])
    return found


# ---------- supporter role ----------

def supporter_grants(storage_path: Path) -> dict[int, dict[str, int]]:
    ensure(storage_path)
    with connect(storage_path) as connection:
        return {int(r["guild_id"]): {"user_id": int(r["user_id"]), "support_guild_id": int(r["support_guild_id"])}
                for r in connection.execute("SELECT * FROM supporter_grants")}


def set_supporter(storage_path: Path, guild_id: int, user_id: int | None, support_guild_id: int = 0, now: float | None = None) -> None:
    ensure(storage_path)
    with connect(storage_path) as connection:
        if user_id is None:
            connection.execute("DELETE FROM supporter_grants WHERE guild_id = ?", (int(guild_id),))
        else:
            connection.execute("INSERT INTO supporter_grants (guild_id, user_id, support_guild_id, granted_at) VALUES (?, ?, ?, ?) "
                               "ON CONFLICT(guild_id) DO UPDATE SET user_id = excluded.user_id, support_guild_id = excluded.support_guild_id",
                               (int(guild_id), int(user_id), int(support_guild_id), int(now if now is not None else time.time())))


# ---------- options: early access, supporters list, announced milestones ----------

def options(storage_path: Path, guild_id: int) -> dict[str, Any]:
    import json

    ensure(storage_path)
    with connect(storage_path) as connection:
        row = connection.execute("SELECT * FROM vote_guild_options WHERE guild_id = ?", (int(guild_id),)).fetchone()
    if row is None:
        return {"early_access": False, "listed": False, "announced": {}}
    try:
        announced = json.loads(row["announced"] or "{}")
    except ValueError:
        announced = {}
    return {"early_access": bool(row["early_access"]), "listed": bool(row["listed"]), "announced": announced}


def set_option(storage_path: Path, guild_id: int, key: str, value: Any) -> dict[str, Any]:
    import json

    if key not in ("early_access", "listed", "announced"):
        raise PerkError("Unknown option.")
    ensure(storage_path)
    stored = json.dumps(value) if key == "announced" else int(bool(value))
    with connect(storage_path) as connection:
        connection.execute("INSERT INTO vote_guild_options (guild_id) VALUES (?) ON CONFLICT(guild_id) DO NOTHING", (int(guild_id),))
        connection.execute(f"UPDATE vote_guild_options SET {key} = ? WHERE guild_id = ?", (stored, int(guild_id)))
    return options(storage_path, guild_id)


def early_access(storage_path: Path, guild_id: int | None) -> bool:
    """Whether features marked early access are on in this server: its admins
    turned it on, and it holds a 60-day streak."""
    if guild_id is None:
        return False
    from utils import votes

    try:
        return options(storage_path, guild_id)["early_access"] and votes.has_perk(storage_path, guild_id, "early_access")
    except Exception:  # noqa: BLE001 - a perk check never breaks a feature
        return False


def listed_supporters(storage_path: Path) -> list[int]:
    """Servers on the public supporters list: listed by their admins, with a 100-day streak."""
    from utils import votes

    ensure(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute("SELECT guild_id FROM vote_guild_options WHERE listed = 1").fetchall()
    return [int(r[0]) for r in rows if votes.has_perk(storage_path, int(r[0]), "supporter")]


# ---------- custom bot profile (30 days) ----------

def _image_path(storage_path: Path, guild_id: int, kind: str) -> Path:
    return storage_path / "vote_profiles" / f"{int(guild_id)}_{kind}.img"


def save_image(storage_path: Path, guild_id: int, kind: str, data: bytes | None, now: float | None = None) -> None:
    """Keep (or with None, forget) the server's custom avatar or banner."""
    if kind not in IMAGE_KINDS:
        raise PerkError("Pick an avatar or a banner.")
    path = _image_path(storage_path, guild_id, kind)
    if data is not None:
        if len(data) > MAX_IMAGE_BYTES:
            raise PerkError("That picture is over 8 MB.")
        if not (data.startswith(b"\x89PNG") or data.startswith(b"\xff\xd8") or data[:4] == b"GIF8" or data[8:12] == b"WEBP"):
            raise PerkError("Use a PNG, JPEG, GIF or WebP picture.")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    elif path.exists():
        path.unlink()
    ensure(storage_path)
    with connect(storage_path) as connection:
        connection.execute("INSERT INTO vote_profiles (guild_id, updated_at) VALUES (?, ?) ON CONFLICT(guild_id) DO NOTHING",
                           (int(guild_id), int(now if now is not None else time.time())))
        connection.execute(f"UPDATE vote_profiles SET {kind} = ?, applied = 0, updated_at = ? WHERE guild_id = ?",
                           (int(data is not None), int(now if now is not None else time.time()), int(guild_id)))


def image(storage_path: Path, guild_id: int, kind: str) -> bytes | None:
    path = _image_path(storage_path, guild_id, kind)
    return path.read_bytes() if path.exists() else None


def profile(storage_path: Path, guild_id: int) -> dict[str, Any]:
    ensure(storage_path)
    with connect(storage_path) as connection:
        row = connection.execute("SELECT * FROM vote_profiles WHERE guild_id = ?", (int(guild_id),)).fetchone()
    return {"avatar": bool(row and row["avatar"]), "banner": bool(row and row["banner"]), "applied": bool(row and row["applied"])}


def profiles(storage_path: Path) -> list[int]:
    ensure(storage_path)
    with connect(storage_path) as connection:
        return [int(r[0]) for r in connection.execute("SELECT guild_id FROM vote_profiles WHERE avatar = 1 OR banner = 1 OR applied = 1")]


def mark_applied(storage_path: Path, guild_id: int, applied: bool) -> None:
    ensure(storage_path)
    with connect(storage_path) as connection:
        connection.execute("UPDATE vote_profiles SET applied = ? WHERE guild_id = ?", (int(applied), int(guild_id)))


# ---------- 365-point gift ----------

def give_gifts(storage_path: Path, guild_id: int, streak: int, now: float | None = None) -> list[int]:
    """Record a gift for each 365 streak points of the current run not yet given.
    Returns the new gifts' numbers (1 for the first 365 points, 2 for 730...).

    A run is kept by id (its first sighting), not recomputed from today minus
    the streak: double days and forgiven days move that figure, which gave the
    gift again every few days (audit 5, F-193). The run ends when the streak
    drops to under half of what it was at the last check (a real break drops
    it to near 0; the 800-day lookback trims it only a point or two a day)."""
    current = int(now if now is not None else time.time())
    today = current // 86400
    streak = max(0, int(streak))
    ensure(storage_path)
    new = []
    with connect(storage_path) as connection:
        row = connection.execute("SELECT run_start, last_streak FROM vote_gift_runs WHERE guild_id = ?", (int(guild_id),)).fetchone()
        if row is None:
            run_start = today - streak
            # Gifts recorded before runs were kept: adopt their run if it is this one.
            old = connection.execute("SELECT run_start FROM vote_gifts WHERE guild_id = ? AND run_start BETWEEN ? AND ? ORDER BY id DESC LIMIT 1",
                                     (int(guild_id), run_start - 3, run_start + 3)).fetchone()
            if old is not None:
                run_start = int(old[0])
        elif streak == 0 or streak < int(row["last_streak"]) // 2:
            run_start = today - streak
            if connection.execute("SELECT 1 FROM vote_gifts WHERE guild_id = ? AND run_start = ?", (int(guild_id), run_start)).fetchone():
                run_start = int(row["run_start"]) + 1 if run_start <= int(row["run_start"]) else run_start
        else:
            run_start = int(row["run_start"])
        connection.execute("INSERT INTO vote_gift_runs (guild_id, run_start, last_streak) VALUES (?, ?, ?) "
                           "ON CONFLICT(guild_id) DO UPDATE SET run_start = excluded.run_start, last_streak = excluded.last_streak",
                           (int(guild_id), run_start, streak))
        from utils import votes
        every = next((d for d, k, _ in votes.PERKS if k == "gift"), 365)
        years = streak // every
        if years < 1 or not GIFT_ENABLED:
            return []
        given = {int(r[0]) for r in connection.execute("SELECT number FROM vote_gifts WHERE guild_id = ? AND run_start = ?",
                                                        (int(guild_id), run_start))}
        for number in range(1, years + 1):
            if number not in given:
                connection.execute("INSERT OR IGNORE INTO vote_gifts (guild_id, run_start, number, tier, months, given_at) VALUES (?, ?, ?, ?, 1, ?)",
                                   (int(guild_id), run_start, number, GIFT_TIER, current))
                new.append(number)
    return new


def gift_until(storage_path: Path, guild_id: int, now: float | None = None) -> int | None:
    """When the server's running gift month ends, or None if none is running."""
    current = int(now if now is not None else time.time())
    ensure(storage_path)
    with connect(storage_path) as connection:
        row = connection.execute("SELECT MAX(used_at) FROM vote_gifts WHERE guild_id = ? AND used_at IS NOT NULL", (int(guild_id),)).fetchone()
    started = row[0] if row else None
    return int(started) + GIFT_SECONDS if started and current < int(started) + GIFT_SECONDS else None


def start_gift(storage_path: Path, guild_id: int, bought_tier: str, now: float | None = None) -> int | None:
    """Start the next waiting gift month, unless one is running or the server
    already pays for the gift tier (then the gift waits until that ends: the
    owner wanted it to be a free month either way). Returns the gift's number."""
    current = int(now if now is not None else time.time())
    if bought_tier == GIFT_TIER or gift_until(storage_path, guild_id, current):
        return None
    with connect(storage_path) as connection:
        row = connection.execute("SELECT id, number FROM vote_gifts WHERE guild_id = ? AND used_at IS NULL ORDER BY id LIMIT 1", (int(guild_id),)).fetchone()
        if row is None:
            return None
        connection.execute("UPDATE vote_gifts SET used_at = ? WHERE id = ?", (current, int(row["id"])))
    return int(row["number"])


def owner_start_gift(storage_path: Path, guild_id: int, now: float | None = None) -> int:
    """The owner starts a gift month for the server now, from the owner panel. Kept with the streak gifts as
    number 0, so the server's pages show it the same way. Returns when it ends."""
    current = int(now if now is not None else time.time())
    if gift_until(storage_path, guild_id, current):
        raise PerkError("A gift month is already running there.")
    with connect(storage_path) as connection:
        connection.execute("INSERT INTO vote_gifts (guild_id, run_start, number, tier, months, given_at, used_at) VALUES (?, ?, 0, ?, 1, ?, ?)",
                           (int(guild_id), -current, GIFT_TIER, current, current))
    return current + GIFT_SECONDS


def owner_end_gift(storage_path: Path, guild_id: int, now: float | None = None) -> bool:
    """The owner ends the server's running gift month now. False when none is running."""
    current = int(now if now is not None else time.time())
    if not gift_until(storage_path, guild_id, current):
        return False
    with connect(storage_path) as connection:
        connection.execute("UPDATE vote_gifts SET used_at = ? WHERE guild_id = ? AND used_at IS NOT NULL AND used_at > ?",
                           (current - GIFT_SECONDS, int(guild_id), current - GIFT_SECONDS))
    return True


def waiting_gifts(storage_path: Path) -> list[dict[str, Any]]:
    ensure(storage_path)
    with connect(storage_path) as connection:
        return [dict(r) for r in connection.execute("SELECT guild_id, number FROM vote_gifts WHERE used_at IS NULL")]


def gifts(storage_path: Path, guild_id: int) -> list[dict[str, Any]]:
    ensure(storage_path)
    with connect(storage_path) as connection:
        return [dict(r) for r in connection.execute("SELECT number, tier, months, given_at, used_at FROM vote_gifts WHERE guild_id = ? ORDER BY id",
                                                    (int(guild_id),))]
