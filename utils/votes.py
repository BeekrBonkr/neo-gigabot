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
        connection.execute(VOTES_SQL)
        for sql in INDEX_SQL:
            connection.execute(sql)


def _snowflake(value: Any, what: str, *, required: bool) -> int | None:
    text = str(value if value is not None else "").strip()
    if not text:
        if required:
            raise VoteError(f"The vote has no {what}.")
        return None
    if not text.isdigit() or not 15 <= len(text) <= 21:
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
        if same is None and site == "dbl" and not str(site_vote_id or "").strip():
            same = connection.execute(
                "SELECT id FROM votes WHERE site = 'dbl' AND user_id = ? AND voted_at > ? AND voted_at < ?",
                (user, when - SAME_VOTE_SECONDS, when + SAME_VOTE_SECONDS)).fetchone()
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
