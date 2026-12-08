"""Votes from the bot lists (owner's premium plan, phase 2a, 2026-12-07).

The website receives each list's vote webhook, checks it came from that list,
and hands the vote to the bot through the bridge. This module keeps them in
the `votes` table: who voted, on which list, when, and the server the vote
link pointed at (if the list passes that back). Which server a vote counts
for (`guild_id`) is filled in later (phase 2b).

The same vote can arrive twice: a list resends it when an answer is slow, and
discordbotlist.com votes also come from the website's 30-minute check of the
list's recent votes. Each list's own vote ID makes it count once. Lists that
send no vote ID get one made from the voter and the vote's time; for
discordbotlist.com, whose webhook carries no time, a second vote from the
same member within 11 hours is taken to be the same vote (members can vote
there every 12 hours).
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from utils.db import connect

SITES: dict[str, str] = {"topgg": "top.gg", "dbl": "discordbotlist.com", "ranktop": "rank.top"}
SOURCES = ("webhook", "poll")
SAME_VOTE_SECONDS = 11 * 3600   # discordbotlist.com: a vote every 12 hours
FUTURE_SLACK = 300              # clocks differ a little
OLDEST_SECONDS = 30 * 86400     # the poll sees older votes: nothing that old is new

VOTES_SQL = (
    "CREATE TABLE IF NOT EXISTS votes (id INTEGER PRIMARY KEY AUTOINCREMENT, site TEXT NOT NULL, site_vote_id TEXT NOT NULL, "
    "user_id INTEGER NOT NULL, voted_at INTEGER NOT NULL, server_hint INTEGER, guild_id INTEGER, credited_at INTEGER, "
    "source TEXT NOT NULL DEFAULT 'webhook', received_at INTEGER NOT NULL, UNIQUE (site, site_vote_id))"
)
INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS votes_user ON votes (user_id, voted_at)",
    "CREATE INDEX IF NOT EXISTS votes_guild ON votes (guild_id, voted_at)",
    "CREATE INDEX IF NOT EXISTS votes_time ON votes (voted_at)",
)


class VoteError(ValueError):
    """A vote the bot can't take: unknown list, no voter, a time that makes no sense."""


def ensure_table(storage_path: Path) -> None:
    with connect(storage_path) as connection:
        _ensure_2b(connection)


def _snowflake(value: Any, what: str, *, required: bool) -> int | None:
    text = str(value if value is not None else "").strip()
    if not text:
        if required:
            raise VoteError(f"The vote has no {what}.")
        return None
    if not text.isascii() or not text.isdigit() or len(text) > 21 or int(text) == 0:
        if required:
            raise VoteError(f"The vote's {what} is not a Discord ID.")
        return None  # a hint is only a hint: a bad one is dropped, the vote is kept
    return int(text)


def record(storage_path: Path, site: str, user_id: Any, *, voted_at: Any = None, site_vote_id: Any = None,
           server_hint: Any = None, source: str = "webhook", now: float | None = None) -> dict[str, Any]:
    """Keep one vote. Returns {"recorded": True, "id": ...} for a new vote, or
    {"recorded": False, "reason": "duplicate", "id": ...} for one already kept."""
    if site not in SITES:
        raise VoteError(f"Unknown vote site {site!r}.")
    if source not in SOURCES:
        raise VoteError(f"Unknown vote source {source!r}.")
    user = _snowflake(user_id, "voter", required=True)
    hint = _snowflake(server_hint, "server", required=False)
    current = int(now if now is not None else time.time())
    try:
        when = current if voted_at in (None, "") else int(float(voted_at))
    except (TypeError, ValueError):
        raise VoteError("The vote's time is not a number.") from None
    if when > current + FUTURE_SLACK:
        raise VoteError("The vote's time is in the future.")
    if when < current - OLDEST_SECONDS:
        raise VoteError("The vote is more than 30 days old.")
    vote_id = str(site_vote_id or "").strip()[:100] or f"{user}:{when}"
    ensure_table(storage_path)
    with connect(storage_path) as connection:
        same = connection.execute("SELECT id FROM votes WHERE site = ? AND site_vote_id = ?", (site, vote_id)).fetchone()
        # no ID of its own: discordbotlist.com always, and the older top.gg format or an untimed rank.top vote, whose resend
        # (after a slow answer) would otherwise count twice; a list takes one vote per member every 12 hours (audit 5, F-251)
        if same is None and not str(site_vote_id or "").strip() and (site == "dbl" or voted_at is None):
            same = connection.execute(
                "SELECT id FROM votes WHERE site = ? AND user_id = ? AND voted_at > ? AND voted_at < ?",
                (site, user, when - SAME_VOTE_SECONDS, when + SAME_VOTE_SECONDS)).fetchone()
        if same is not None:
            return {"recorded": False, "reason": "duplicate", "id": int(same["id"])}
        cursor = connection.execute(
            "INSERT INTO votes (site, site_vote_id, user_id, voted_at, server_hint, source, received_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (site, vote_id, user, when, hint, source, current))
        return {"recorded": True, "id": int(cursor.lastrowid)}


def _day(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def overview(storage_path: Path, *, days: int = 14, recent: int = 25, now: float | None = None) -> dict[str, Any]:
    """What the owner panel's Votes page shows: the latest votes, votes per
    list per UTC day, and totals."""
    ensure_table(storage_path)
    current = int(now if now is not None else time.time())
    start_day = datetime.fromtimestamp(current - (days - 1) * 86400, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    since = int(start_day.timestamp())
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT id, site, user_id, voted_at, server_hint, guild_id, source FROM votes ORDER BY voted_at DESC, id DESC LIMIT ?",
            (max(1, min(int(recent), 200)),)).fetchall()
        windowed = connection.execute("SELECT site, voted_at FROM votes WHERE voted_at >= ?", (since,)).fetchall()
        totals = connection.execute("SELECT site, COUNT(*) AS n FROM votes GROUP BY site").fetchall()
        uncredited = connection.execute("SELECT COUNT(*) FROM votes WHERE guild_id IS NULL").fetchone()[0]
        voters = connection.execute("SELECT COUNT(DISTINCT user_id) FROM votes WHERE voted_at >= ?", (current - 7 * 86400,)).fetchone()[0]
    by_day = {_day(since + n * 86400): {site: 0 for site in SITES} for n in range(days)}
    for row in windowed:
        day = by_day.get(_day(int(row["voted_at"])))
        if day is not None and row["site"] in day:
            day[row["site"]] += 1
    counted = {row["site"]: int(row["n"]) for row in totals}
    return {
        "sites": [{"key": key, "name": name, "total": counted.get(key, 0)} for key, name in SITES.items()],
        "recent": [{"id": int(r["id"]), "site": r["site"], "user_id": str(r["user_id"]), "voted_at": int(r["voted_at"]),
                    "server_hint": str(r["server_hint"]) if r["server_hint"] else None,
                    "guild_id": str(r["guild_id"]) if r["guild_id"] else None, "source": r["source"]} for r in rows],
        "by_day": [{"day": day, **counts} for day, counts in by_day.items()],
        "total": sum(counted.values()), "uncredited": int(uncredited), "voters_7d": int(voters),
    }


# ---------- phase 2b: which server a vote counts for (owner, 2026-12-07) ----------
#
# Each member has a vote server: set automatically to the server where they
# last ran /vote, or picked with /vote server:<name> or on the website. A
# new vote counts for the server its vote link pointed at (top.gg passes it
# back) if the member is in it, else for the member's vote server if they are
# still in it, else it waits, uncredited, for as long as it takes. Setting a
# vote server credits every waiting vote to it. A credited vote never moves.
# Votes count on the day they were cast, however late they're credited.

VOTE_SERVER_SQL = (
    "CREATE TABLE IF NOT EXISTS vote_servers (user_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, "
    "how TEXT NOT NULL DEFAULT 'auto', set_at INTEGER NOT NULL)"
)
REMINDER_SQL = "CREATE TABLE IF NOT EXISTS vote_reminders (user_id INTEGER PRIMARY KEY, last_sent INTEGER NOT NULL DEFAULT 0)"
REMIND_AFTER = 12 * 3600

VOTE_LINKS: dict[str, str] = {
    "topgg": "https://top.gg/bot/1048763611687948421/vote",
    "dbl": "https://discordbotlist.com/bots/neo-gigabot/upvote",
    "ranktop": "https://rank.top/bot/neogigabot/vote",
}


_ready: set[str] = set()


def _ensure_2b(connection: Any) -> None:
    key = str(connection.execute("PRAGMA database_list").fetchone()[2])
    if key in _ready:
        return
    connection.execute(VOTES_SQL)
    for sql in INDEX_SQL:
        connection.execute(sql)
    connection.execute(VOTE_SERVER_SQL)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(votes)")}
    if "notified" not in columns:
        connection.execute("ALTER TABLE votes ADD COLUMN notified INTEGER NOT NULL DEFAULT 0")
    if "thanked" not in columns:
        connection.execute("ALTER TABLE votes ADD COLUMN thanked INTEGER NOT NULL DEFAULT 0")
    connection.execute(REMINDER_SQL)
    _ready.add(key)


def vote_links(guild_id: int | None = None) -> dict[str, str]:
    """The three vote pages. With a server, top.gg's link carries it, so the
    vote comes back already pointed at that server."""
    links = dict(VOTE_LINKS)
    if guild_id:
        links["topgg"] += f"?server={int(guild_id)}"
    return links


def vote_server(storage_path: Path, user_id: int) -> dict[str, Any] | None:
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        row = connection.execute("SELECT guild_id, how, set_at FROM vote_servers WHERE user_id = ?", (int(user_id),)).fetchone()
    return {"guild_id": int(row["guild_id"]), "how": row["how"], "set_at": int(row["set_at"])} if row else None


def set_vote_server(storage_path: Path, user_id: int, guild_id: int, how: str = "auto", now: float | None = None) -> int:
    """Make a server the member's vote server and credit their waiting votes
    to it. The caller checks they're in it. Returns how many were credited."""
    current = int(now if now is not None else time.time())
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        connection.execute(
            "INSERT INTO vote_servers (user_id, guild_id, how, set_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET guild_id = excluded.guild_id, how = excluded.how, set_at = excluded.set_at",
            (int(user_id), int(guild_id), "manual" if how == "manual" else "auto", current))
        return connection.execute(
            "UPDATE votes SET guild_id = ?, credited_at = ?, notified = 1 WHERE user_id = ? AND guild_id IS NULL",
            (int(guild_id), current, int(user_id))).rowcount


def credit(storage_path: Path, vote_id: int, guild_id: int, now: float | None = None) -> bool:
    """Credit one vote, if it isn't credited yet."""
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        return connection.execute("UPDATE votes SET guild_id = ?, credited_at = ? WHERE id = ? AND guild_id IS NULL",
                                  (int(guild_id), int(now if now is not None else time.time()), int(vote_id))).rowcount == 1


def vote_row(storage_path: Path, vote_id: int) -> dict[str, Any] | None:
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        row = connection.execute("SELECT * FROM votes WHERE id = ?", (int(vote_id),)).fetchone()
    return dict(row) if row else None


def credit_candidates(storage_path: Path, vote_id: int) -> list[int]:
    """Where a new vote should count, best first: the vote link's server,
    then the member's vote server. The caller takes the first they're in."""
    row = vote_row(storage_path, vote_id)
    if row is None or row["guild_id"]:
        return []
    found = [int(row["server_hint"])] if row["server_hint"] else []
    chosen = vote_server(storage_path, int(row["user_id"]))
    if chosen and chosen["guild_id"] not in found:
        found.append(chosen["guild_id"])
    return found


def uncredited(storage_path: Path, user_id: int) -> int:
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        return int(connection.execute("SELECT COUNT(*) FROM votes WHERE user_id = ? AND guild_id IS NULL", (int(user_id),)).fetchone()[0])


def take_notice(storage_path: Path, user_id: int) -> int:
    """How many uncredited votes the member hasn't been told about, marking
    them told: the notice shows once per new vote, not on every command."""
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        fresh = int(connection.execute("SELECT COUNT(*) FROM votes WHERE user_id = ? AND guild_id IS NULL AND notified = 0",
                                       (int(user_id),)).fetchone()[0])
        if not fresh:
            return 0
        connection.execute("UPDATE votes SET notified = 1 WHERE user_id = ? AND guild_id IS NULL", (int(user_id),))
        return int(connection.execute("SELECT COUNT(*) FROM votes WHERE user_id = ? AND guild_id IS NULL", (int(user_id),)).fetchone()[0])


def member_streak(storage_path: Path, user_id: int, now: float | None = None) -> int:
    """Days in a row (UTC) the member voted, up to today. A streak that ended
    yesterday still stands until today is over."""
    current = int(now if now is not None else time.time())
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        rows = connection.execute("SELECT DISTINCT voted_at FROM votes WHERE user_id = ? AND voted_at >= ?",
                                  (int(user_id), current - 400 * 86400)).fetchall()
    days = {int(row[0]) // 86400 for row in rows}
    today = current // 86400
    day = today if today in days else today - 1
    streak = 0
    while day in days:
        streak += 1
        day -= 1
    return streak


def member_status(storage_path: Path, user_id: int, now: float | None = None) -> dict[str, Any]:
    """What /vote and the website show a member about their own votes."""
    current = int(now if now is not None else time.time())
    chosen = vote_server(storage_path, user_id)
    with connect(storage_path) as connection:
        last = connection.execute("SELECT site, MAX(voted_at) AS at FROM votes WHERE user_id = ? GROUP BY site", (int(user_id),)).fetchall()
        week = int(connection.execute("SELECT COUNT(*) FROM votes WHERE user_id = ? AND voted_at >= ?",
                                      (int(user_id), current - 7 * 86400)).fetchone()[0])
    return {
        "vote_server": str(chosen["guild_id"]) if chosen else None, "vote_server_how": chosen["how"] if chosen else None,
        "uncredited": uncredited(storage_path, user_id), "streak": member_streak(storage_path, user_id, now=current),
        "votes_7d": week, "last_vote": {row["site"]: int(row["at"]) for row in last},
    }


def server_voters(storage_path: Path, guild_id: int, days: int = 30, now: float | None = None) -> list[dict[str, Any]]:
    """Who credited votes to a server lately, for its admins (owner: admins see this)."""
    current = int(now if now is not None else time.time())
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        rows = connection.execute(
            "SELECT user_id, COUNT(*) AS n, MAX(voted_at) AS last FROM votes WHERE guild_id = ? AND voted_at >= ? "
            "GROUP BY user_id ORDER BY n DESC, last DESC LIMIT 100", (int(guild_id), current - days * 86400)).fetchall()
    return [{"user_id": str(r["user_id"]), "votes": int(r["n"]), "last": int(r["last"])} for r in rows]


# ---------- phase 2c: Plus from votes (owner, 2026-12-07) ----------
#
# A server has Plus while its credited votes from the last 7 days include at
# least 4 on each of the three lists, from any members. When that stops being
# true, Plus stays for a 2-day grace period, then the server is back on Free
# (keeping everything it made). This is worked out from the votes themselves,
# so nothing has to be stored: the server qualifies until its 4th newest vote
# on its weakest list turns 7 days old.

PLUS_VOTES_PER_SITE = 4
PLUS_WINDOW = 7 * 86400
PLUS_GRACE = 2 * 86400

PLUS_NOTICE_SQL = "CREATE TABLE IF NOT EXISTS plus_notices (guild_id INTEGER PRIMARY KEY, grace_for INTEGER NOT NULL)"
VOTE_CHANNEL_SQL = "CREATE TABLE IF NOT EXISTS vote_channels (guild_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, set_at INTEGER NOT NULL)"


def plus_state(storage_path: Path, guild_id: int, now: float | None = None) -> dict[str, Any]:
    """Whether a server has Plus from votes, and what it needs to keep or get it."""
    current = int(now if now is not None else time.time())
    fourth: dict[str, int | None] = {}
    counts: dict[str, int] = {}
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        for site in SITES:
            row = connection.execute(
                "SELECT voted_at FROM votes WHERE guild_id = ? AND site = ? AND voted_at <= ? ORDER BY voted_at DESC LIMIT 1 OFFSET ?",
                (int(guild_id), site, current, PLUS_VOTES_PER_SITE - 1)).fetchone()
            fourth[site] = int(row[0]) if row else None
            counts[site] = int(connection.execute(
                "SELECT COUNT(*) FROM votes WHERE guild_id = ? AND site = ? AND voted_at > ? AND voted_at <= ?",
                (int(guild_id), site, current - PLUS_WINDOW, current)).fetchone()[0])
    until = None if any(v is None for v in fourth.values()) else min(v for v in fourth.values() if v is not None) + PLUS_WINDOW
    qualifies = until is not None and current < until
    grace = until is not None and until <= current < until + PLUS_GRACE
    return {
        "plus": qualifies or grace, "qualifies": qualifies, "grace": grace,
        "qualified_until": until, "plus_until": (until + PLUS_GRACE) if until is not None and (qualifies or grace) else None,
        "counts": counts, "needed": {site: max(0, PLUS_VOTES_PER_SITE - n) for site, n in counts.items()},
        "per_site": PLUS_VOTES_PER_SITE,
    }


def set_vote_channel(storage_path: Path, guild_id: int, channel_id: int, now: float | None = None) -> None:
    """Where /vote was last used in a server: the grace warning goes there."""
    with connect(storage_path) as connection:
        connection.execute(VOTE_CHANNEL_SQL)
        connection.execute("INSERT INTO vote_channels (guild_id, channel_id, set_at) VALUES (?, ?, ?) ON CONFLICT(guild_id) DO UPDATE SET "
                           "channel_id = excluded.channel_id, set_at = excluded.set_at",
                           (int(guild_id), int(channel_id), int(now if now is not None else time.time())))


def vote_channel(storage_path: Path, guild_id: int) -> int | None:
    with connect(storage_path) as connection:
        connection.execute(VOTE_CHANNEL_SQL)
        row = connection.execute("SELECT channel_id FROM vote_channels WHERE guild_id = ?", (int(guild_id),)).fetchone()
    return int(row[0]) if row else None


def grace_warnings_due(storage_path: Path, now: float | None = None) -> list[dict[str, Any]]:
    """Servers that went into the grace period and haven't been warned for
    it yet. Marks them warned: each grace period gets one warning."""
    current = int(now if now is not None else time.time())
    due = []
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        connection.execute(PLUS_NOTICE_SQL)
        guilds = [int(r[0]) for r in connection.execute(
            "SELECT DISTINCT guild_id FROM votes WHERE guild_id IS NOT NULL AND voted_at > ?", (current - PLUS_WINDOW - PLUS_GRACE,))]
        warned = {int(r[0]): int(r[1]) for r in connection.execute("SELECT guild_id, grace_for FROM plus_notices")}
    for guild_id in guilds:
        state = plus_state(storage_path, guild_id, now=current)
        if state["grace"] and warned.get(guild_id) != state["qualified_until"]:
            due.append({"guild_id": guild_id, **state})
    if due:
        with connect(storage_path) as connection:
            connection.executemany("INSERT INTO plus_notices (guild_id, grace_for) VALUES (?, ?) ON CONFLICT(guild_id) DO UPDATE SET "
                                   "grace_for = excluded.grace_for", [(d["guild_id"], d["qualified_until"]) for d in due])
    return due


def guilds_with_votes(storage_path: Path, now: float | None = None) -> list[int]:
    current = int(now if now is not None else time.time())
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        return [int(r[0]) for r in connection.execute(
            "SELECT DISTINCT guild_id FROM votes WHERE guild_id IS NOT NULL AND voted_at > ?", (current - PLUS_WINDOW - PLUS_GRACE,))]


# ---------- phase 2d: server streaks, the streak bonus and perks (owner, 2026-12-07) ----------
#
# A server's streak is its days in a row (UTC) with at least one credited
# vote. A day with votes on all three lists counts as 2. From a 14-day streak
# on, one missed day a calendar month is forgiven (a freeze). Today doesn't
# break a streak until it's over. While the server has Plus, the streak raises
# its limits by the bonus below; milestones unlock perks.

STREAK_BONUS = ((100, 0.25), (60, 0.20), (30, 0.15), (14, 0.10), (7, 0.05))
FREEZE_FROM = 14
FREEZES_PER_MONTH = 1
STREAK_LOOKBACK_DAYS = 800
PERKS = (
    (7, "badge", "A streak badge on the server's pages"),
    (14, "freeze", "Streak freeze: one missed day a month is forgiven"),
    (30, "profile", "A custom bot avatar and banner in the server"),
    (60, "early_access", "Early access to new features"),
    (100, "supporter", "Supporter role in the support server and a spot on the supporters list"),
    (365, "gift", "A free month of the highest tier"),
)


def _month(day: int) -> str:
    return datetime.fromtimestamp(day * 86400, timezone.utc).strftime("%Y-%m")


LATE_CREDIT_DAYS = 7


def server_streak(storage_path: Path, guild_id: int, now: float | None = None) -> dict[str, Any]:
    """The server's streak, with the freezes it used and its best ever."""
    current = int(now if now is not None else time.time())
    today = current // 86400
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        # a vote credited long after it was cast (a member who picked a server later) counts only if it was
        # cast in the 7 days before, as for Plus: a banked history can't hand a server a long streak at once (audit 5, F-250)
        rows = connection.execute("SELECT voted_at, site FROM votes WHERE guild_id = ? AND voted_at >= ? AND voted_at <= ? "
                                  "AND (credited_at IS NULL OR credited_at <= voted_at + ?)",
                                  (int(guild_id), (today - STREAK_LOOKBACK_DAYS) * 86400, current, LATE_CREDIT_DAYS * 86400)).fetchall()
    sites_by_day: dict[int, set[str]] = {}
    for row in rows:
        sites_by_day.setdefault(int(row["voted_at"]) // 86400, set()).add(row["site"])
    streak = best = 0
    used: dict[str, int] = {}
    frozen: list[int] = []
    if sites_by_day:
        for day in range(min(sites_by_day), today + 1):
            found = sites_by_day.get(day)
            if found:
                streak += 2 if len(found) >= len(SITES) else 1
            elif day == today:
                pass
            elif streak >= FREEZE_FROM and used.get(_month(day), 0) < FREEZES_PER_MONTH:
                used[_month(day)] = used.get(_month(day), 0) + 1
                frozen.append(day)
            else:
                streak = 0
                frozen = []
            best = max(best, streak)
    month = _month(today)
    return {"streak": streak, "best": best, "bonus": streak_bonus(streak), "voted_today": today in sites_by_day,
            "freezes_left": max(0, FREEZES_PER_MONTH - used.get(month, 0)) if streak >= FREEZE_FROM else 0,
            "frozen_days": [datetime.fromtimestamp(d * 86400, timezone.utc).strftime("%Y-%m-%d") for d in frozen],
            "perks": [{"days": d, "key": k, "label": label, "unlocked": streak >= d} for d, k, label in PERKS],
            "next_bonus": next(((d, b) for d, b in reversed(STREAK_BONUS) if streak < d), None)}


def streak_bonus(streak: int) -> float:
    return next((bonus for days, bonus in STREAK_BONUS if streak >= days), 0.0)


def has_perk(storage_path: Path, guild_id: int, key: str, now: float | None = None) -> bool:
    days = next(d for d, k, _ in PERKS if k == key)
    if key == "profile" and look_by_tier(storage_path, guild_id, now):
        return True
    return server_streak(storage_path, guild_id, now=now)["streak"] >= days


def look_by_tier(storage_path: Path, guild_id: int, now: float | None = None) -> bool:
    """Pro and Ultimate (bought, or the gift month) give the bot's own look
    without a streak; Plus still needs the 30-day streak (owner, 2026-12-08)."""
    from utils import entitlements, vote_perks

    try:
        if entitlements.guild_tier(storage_path, guild_id, now) in ("pro", "ultimate"):
            return True
        return vote_perks.gift_until(storage_path, guild_id, now) is not None
    except Exception:  # noqa: BLE001 - a missing table means nothing bought
        return False


# ---------- member perks: playlists (owner, 2026-12-07) ----------
#
# 5 vote days in the member's last 7 give Plus playlists; a 30-day personal
# streak gives Pro playlists. Per member, wherever they vote.

def member_vote_days(storage_path: Path, user_id: int, days: int = 7, now: float | None = None) -> int:
    current = int(now if now is not None else time.time())
    today = current // 86400
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        rows = connection.execute("SELECT DISTINCT voted_at / 86400 FROM votes WHERE user_id = ? AND voted_at >= ? AND voted_at <= ?",
                                  (int(user_id), (today - days + 1) * 86400, current)).fetchall()
    return len({int(r[0]) for r in rows})


def member_tier(storage_path: Path, user_id: int, now: float | None = None) -> str:
    if member_streak(storage_path, user_id, now=now) >= 30:
        return "pro"
    if member_vote_days(storage_path, user_id, now=now) >= 5:
        return "plus"
    return "free"


# ---------- phase 2e: thank-yous and reminders (owner, 2026-12-07) ----------

def mark_thanked(storage_path: Path, vote_id: int) -> None:
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        connection.execute("UPDATE votes SET thanked = 1 WHERE id = ?", (int(vote_id),))


def take_thanks(storage_path: Path, user_id: int) -> list[dict[str, Any]]:
    """Credited votes the member hasn't been thanked for yet, marking them thanked."""
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        rows = [dict(r) for r in connection.execute(
            "SELECT id, site, guild_id, voted_at FROM votes WHERE user_id = ? AND guild_id IS NOT NULL AND thanked = 0 ORDER BY voted_at",
            (int(user_id),))]
        if rows:
            connection.executemany("UPDATE votes SET thanked = 1 WHERE id = ?", [(r["id"],) for r in rows])
    return rows


def set_reminder(storage_path: Path, user_id: int, on: bool) -> bool:
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        if on:
            connection.execute("INSERT INTO vote_reminders (user_id, last_sent) VALUES (?, ?) ON CONFLICT(user_id) DO NOTHING",
                               (int(user_id), int(time.time())))
        else:
            connection.execute("DELETE FROM vote_reminders WHERE user_id = ?", (int(user_id),))
    return on


def has_reminder(storage_path: Path, user_id: int) -> bool:
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        return connection.execute("SELECT 1 FROM vote_reminders WHERE user_id = ?", (int(user_id),)).fetchone() is not None


def reminders_due(storage_path: Path, now: float | None = None) -> list[dict[str, Any]]:
    """Members with reminders on who can vote again on a list since the last
    reminder: once a list's 12 hours since their last vote there are up. Marks
    them reminded."""
    current = int(now if now is not None else time.time())
    due = []
    with connect(storage_path) as connection:
        _ensure_2b(connection)
        people = connection.execute("SELECT user_id, last_sent FROM vote_reminders").fetchall()
        for person in people:
            last = {r["site"]: int(r["at"]) for r in connection.execute(
                "SELECT site, MAX(voted_at) AS at FROM votes WHERE user_id = ? GROUP BY site", (int(person["user_id"]),))}
            ready = {site: at + REMIND_AFTER for site, at in last.items() if at + REMIND_AFTER <= current and at + REMIND_AFTER > int(person["last_sent"])}
            if ready:
                due.append({"user_id": int(person["user_id"]), "sites": sorted(ready)})
        connection.executemany("UPDATE vote_reminders SET last_sent = ? WHERE user_id = ?", [(current, d["user_id"]) for d in due])
    return due
