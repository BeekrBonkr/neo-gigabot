"""Fingerprints of scam messages, shared by every server that uses them.

A fingerprint is a 64-bit number worked out from a message's words in such a
way that nearly the same text gives nearly the same number, so a scam still
matches after its link, a name or a few words were changed. Pictures get a
longer one, from their broad light and dark patterns, so the same picture
still matches after it was resized or saved again.

Fingerprints are learned from messages the bot already removed for a strong
reason (a known scam link, the same message in several channels, a post in a
honeypot channel). One server's word is not enough: a fingerprint starts
"pending" and only becomes "active", the state in which it removes messages,
once servers of two different owners caught it with a known scam link, or the
owner approved it. Honeypot and crosspost catches say less (anyone can post
in their own honeypot, and crossposting is spam, not always a scam), so a
fingerprint they found is only a candidate until servers of a third owner
catch it too. Servers count by who owns them, so one person with several
servers is one voice. The owner can also reject a fingerprint, which keeps
it from ever being learned again.

Stored next to the scam domains in storage/scam.db. No author is recorded:
only the fingerprint, a short excerpt for the owner's review, and which
servers saw it.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import sqlite3
import time
import unicodedata
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from utils.scamlinks import BARE_PATTERN, URL_PATTERN, _connect as _connect_db

LOGGER = logging.getLogger(__name__)

TEXT_MIN_WORDS = 8          # shorter texts say too little to tell apart
TEXT_DISTANCE = 6           # bits that may differ and still count as the same text
IMAGE_SIZE = 48             # pictures are compared at 48x48 pixels...
IMAGE_PATTERNS = 12         # ...by their 12x12 broadest patterns: 143 bits
IMAGE_DISTANCE = 14         # bits that may differ and still count as the same picture
IMAGE_MIN_CONTRAST = 8.0    # less spread than this (of 255) and the picture is too plain to fingerprint
IMAGE_MAX_PIXELS = 20_000_000
CONFIRM_OWNERS = 2          # server owners whose servers caught it with a known scam link
CANDIDATE_OWNERS = 3        # server owners needed when honeypots or crossposts caught it
STRONG_SOURCES = ("scam",)  # catches that can activate a fingerprint with CONFIRM_OWNERS
PENDING_KEEP_SECONDS = 30 * 86400
ACTIVE_KEEP_SECONDS = 180 * 86400
SAMPLE_LENGTH = 200
STATUSES = ("pending", "active", "rejected")

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS scam_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                -- 'text' or 'image'
    fingerprint TEXT NOT NULL,         -- hex: 16 digits for text, up to 36 for a picture
    status TEXT NOT NULL,              -- 'pending', 'active' or 'rejected'
    source TEXT NOT NULL,              -- the rule that first caught it
    sample TEXT NOT NULL,
    hits INTEGER NOT NULL DEFAULT 1,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    UNIQUE (kind, fingerprint)
);
CREATE TABLE IF NOT EXISTS scam_post_guilds (
    post_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    owner_id INTEGER,                  -- who owned the server then; NULL for rows from before owners were kept
    source TEXT,                       -- the rule that caught it there, or 'hit' when an active one removed a message
    PRIMARY KEY (post_id, guild_id)
);
"""
# Who stands behind a catch: the server's owner, or the server itself for rows without one.
_VOICE = "COALESCE(g.owner_id, -g.guild_id)"
_STRONG_SQL = "(" + ", ".join(f"'{source}'" for source in STRONG_SOURCES) + ")"

# Letters from other alphabets that look like Latin ones, as scammers use them.
_LOOKALIKES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y", "і": "i", "ј": "j", "ѕ": "s", "ԁ": "d", "һ": "h", "ո": "n",
    "к": "k", "м": "m", "т": "t", "в": "b", "н": "h", "ɡ": "g", "ɑ": "a", "ο": "o", "α": "a", "ν": "v", "ι": "i", "κ": "k", "ρ": "p", "τ": "t",
    "0": "o", "1": "l", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s",
})
_MENTION_PATTERN = re.compile(r"<(?:@[!&]?|#|a?:\w+:)\d+>|@everyone|@here")
_WORD_PATTERN = re.compile(r"[^\W_]+")


def words(content: str) -> list[str]:
    """The words of a message with everything a scammer varies taken out:
    a link becomes one word whatever it points to, as does a number;
    mentions and emoji go; case, accents and lookalike letters are folded."""
    text = _MENTION_PATTERN.sub(" ", content or "")
    text = " ".join("urllink" if URL_PATTERN.search(part) or BARE_PATTERN.search(part) else part for part in text.split())
    text = unicodedata.normalize("NFKD", text)
    text = "".join(char for char in text if not unicodedata.combining(char)).casefold()
    return ["number" if word.isdigit() else word.translate(_LOOKALIKES) for word in _WORD_PATTERN.findall(text)]


def text_fingerprint(content: str) -> int | None:
    """A simhash over the message's words and word pairs, or None when the
    message is too short to fingerprint."""
    tokens = words(content)
    if len(tokens) < TEXT_MIN_WORDS:
        return None
    totals = [0] * 64
    for feature in tokens + [f"{first} {second}" for first, second in zip(tokens, tokens[1:])]:
        digest = int.from_bytes(hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest(), "big")
        for bit in range(64):
            totals[bit] += 1 if digest >> bit & 1 else -1
    return sum(1 << bit for bit in range(64) if totals[bit] > 0)


def _dct_matrix(size: int) -> np.ndarray:
    steps = np.arange(size)
    return np.cos(np.pi * (2 * steps[None, :] + 1) * steps[:, None] / (2 * size))


_DCT = _dct_matrix(IMAGE_SIZE)


def image_fingerprint(data: bytes) -> int | None:
    """A perceptual hash of a picture: shrink it to 48x48 gray pixels, take
    the 12x12 broadest light/dark patterns in it, and note for each whether
    it is stronger than the middle one. Fine detail, and with it the damage
    done by resizing and saving again, does not count. None if the data is
    not a picture, or the picture is too plain to tell from other plain ones
    (a blank screen, a single color)."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > IMAGE_MAX_PIXELS:
                return None
            image.draft("L", (IMAGE_SIZE * 2, IMAGE_SIZE * 2))  # lets JPEGs decode small
            pixels = np.asarray(image.convert("L").resize((IMAGE_SIZE, IMAGE_SIZE), Image.Resampling.LANCZOS), dtype=np.float64)
    except Exception:  # noqa: BLE001 - whatever is wrong with the file, it has no fingerprint
        return None
    if pixels.std() < IMAGE_MIN_CONTRAST:
        return None
    strengths = (_DCT @ pixels @ _DCT.T)[:IMAGE_PATTERNS, :IMAGE_PATTERNS].flatten()[1:]  # without the overall brightness
    fingerprint = 0
    for strong in strengths > np.median(strengths):
        fingerprint = fingerprint << 1 | int(strong)
    return fingerprint


def to_hex(fingerprint: int) -> str:
    return f"{fingerprint:016x}"


def sample_of(content: str) -> str:
    """A short excerpt for the owner's review, without anyone's ID in it."""
    text = " ".join(_MENTION_PATTERN.sub("@…", content or "").split())
    return text[:SAMPLE_LENGTH]


def _nearest(fingerprint: int, known: dict[int, Any], distance: int) -> int | None:
    if fingerprint in known:
        return fingerprint
    return next((other for other in known if (other ^ fingerprint).bit_count() <= distance), None)


class ScamPosts:
    """The fingerprints as they are checked against messages."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        # kind -> fingerprint -> row id, for the ones that remove messages
        self.active: dict[str, dict[int, int]] = {}
        for row in rows or []:
            if row["status"] == "active":
                self.active.setdefault(row["kind"], {})[int(row["fingerprint"], 16)] = row["id"]

    def match(self, kind: str, fingerprint: int | None, distance: int = TEXT_DISTANCE) -> int | None:
        """The id of the active fingerprint this one is close enough to."""
        known = self.active.get(kind)
        if fingerprint is None or not known:
            return None
        nearest = _nearest(fingerprint, known, distance)
        return None if nearest is None else known[nearest]


# ==============================
# storage
# ==============================
_CACHE: dict[str, ScamPosts] = {}


def clear_cache() -> None:
    _CACHE.clear()


def _connect(storage_path: Path) -> sqlite3.Connection:
    connection = _connect_db(storage_path)
    connection.executescript(CREATE_SQL)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(scam_post_guilds)")}
    if "owner_id" not in columns:   # databases from before owners were counted
        with connection:
            connection.execute("ALTER TABLE scam_post_guilds ADD COLUMN owner_id INTEGER")
            connection.execute("ALTER TABLE scam_post_guilds ADD COLUMN source TEXT")
            connection.execute("UPDATE scam_post_guilds SET source = (SELECT p.source FROM scam_posts p WHERE p.id = post_id)")
    return connection


def _rows(connection: sqlite3.Connection, where: str = "", args: tuple = ()) -> list[dict[str, Any]]:
    query = ("SELECT p.*, (SELECT COUNT(*) FROM scam_post_guilds g WHERE g.post_id = p.id) AS guilds, "
             f"(SELECT COUNT(DISTINCT {_VOICE}) FROM scam_post_guilds g WHERE g.post_id = p.id AND g.source != 'hit') AS owners, "
             f"(SELECT COUNT(DISTINCT {_VOICE}) FROM scam_post_guilds g WHERE g.post_id = p.id AND g.source IN {_STRONG_SQL}) AS strong_owners "
             "FROM scam_posts p " + where + " ORDER BY p.last_seen DESC")
    return [dict(row) for row in connection.execute(query, args)]


def load(storage_path: Path) -> ScamPosts:
    key = str(storage_path)
    if key not in _CACHE:
        connection = _connect(storage_path)
        try:
            _CACHE[key] = ScamPosts(_rows(connection, "WHERE p.status = 'active'"))
        finally:
            connection.close()
    return _CACHE[key]


def needs_owners(post: dict[str, Any]) -> int:
    """How many more server owners must catch a pending fingerprint before it
    becomes active on its own."""
    return max(0, min(CONFIRM_OWNERS - post["strong_owners"], CANDIDATE_OWNERS - post["owners"]))


def learn(storage_path: Path, kind: str, fingerprint: int, guild_id: int, sample: str, source: str,
          *, owner_id: int | None = None, distance: int = TEXT_DISTANCE, now: float | None = None) -> str:
    """Record that a server (owned by `owner_id`) caught this as a scam.
    Returns the fingerprint's status afterwards: "pending", "active" (now
    removing messages everywhere) or "rejected" (the owner said it is not a
    scam; nothing was recorded)."""
    now = time.time() if now is None else now
    connection = _connect(storage_path)
    try:
        known = {int(row["fingerprint"], 16): row for row in connection.execute("SELECT id, fingerprint, status FROM scam_posts WHERE kind = ?", (kind,))}
        nearest = _nearest(fingerprint, known, distance)
        with connection:
            if nearest is None:
                post_id = connection.execute(
                    "INSERT INTO scam_posts (kind, fingerprint, status, source, sample, first_seen, last_seen) VALUES (?, ?, 'pending', ?, ?, ?, ?)",
                    (kind, to_hex(fingerprint), source, sample, now, now),
                ).lastrowid
                status = "pending"
            else:
                post_id, status = known[nearest]["id"], known[nearest]["status"]
                if status == "rejected":
                    return status
                connection.execute("UPDATE scam_posts SET hits = hits + 1, last_seen = ? WHERE id = ?", (now, post_id))
            connection.execute(
                "INSERT INTO scam_post_guilds (post_id, guild_id, owner_id, source) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (post_id, guild_id) DO UPDATE SET owner_id = COALESCE(excluded.owner_id, owner_id), "
                f"source = CASE WHEN excluded.source IN {_STRONG_SQL} OR source = 'hit' THEN excluded.source ELSE source END",
                (post_id, guild_id, owner_id, source),
            )
            (post,) = _rows(connection, "WHERE p.id = ?", (post_id,))
            if status == "pending" and needs_owners(post) == 0:
                connection.execute("UPDATE scam_posts SET status = 'active' WHERE id = ?", (post_id,))
                status = "active"
                # it now acts in every server using the rule: the owner hears of each one that switched on by itself (audit 5, F-259)
                LOGGER.error("A scam message fingerprint became active on its own (%s, #%s, caught by %s server owners): %s",
                             kind, post_id, post["owners"], str(post.get("sample") or "")[:120])
    finally:
        connection.close()
    clear_cache()
    return status


def record_hit(storage_path: Path, post_id: int, guild_id: int, *, now: float | None = None) -> None:
    """An active fingerprint removed a message. Keeps it from expiring."""
    connection = _connect(storage_path)
    try:
        with connection:
            connection.execute("UPDATE scam_posts SET hits = hits + 1, last_seen = ? WHERE id = ?", (time.time() if now is None else now, post_id))
            connection.execute("INSERT OR IGNORE INTO scam_post_guilds (post_id, guild_id, source) VALUES (?, ?, 'hit')", (post_id, guild_id))
    finally:
        connection.close()


def list_posts(storage_path: Path, status: str, limit: int = 15) -> list[dict[str, Any]]:
    connection = _connect(storage_path)
    try:
        return _rows(connection, "WHERE p.status = ?", (status,))[:limit]
    finally:
        connection.close()


def set_status(storage_path: Path, post_id: int, status: str) -> dict[str, Any] | None:
    """The owner's decision on one fingerprint. Returns it, or None if there is no such id."""
    connection = _connect(storage_path)
    try:
        with connection:
            connection.execute("UPDATE scam_posts SET status = ? WHERE id = ?", (status, post_id))
        rows = _rows(connection, "WHERE p.id = ?", (post_id,))
    finally:
        connection.close()
    clear_cache()
    return rows[0] if rows else None


def counts(storage_path: Path) -> dict[str, int]:
    connection = _connect(storage_path)
    try:
        found = {row["status"]: row["n"] for row in connection.execute("SELECT status, COUNT(*) AS n FROM scam_posts GROUP BY status")}
    finally:
        connection.close()
    return {status: found.get(status, 0) for status in STATUSES}


def prune(storage_path: Path, *, now: float | None = None) -> int:
    """Forget fingerprints nobody has run into for a long time. The owner's
    rejections are kept, or the same thing would be learned again."""
    now = time.time() if now is None else now
    connection = _connect(storage_path)
    try:
        with connection:
            removed = connection.execute(
                "DELETE FROM scam_posts WHERE (status = 'pending' AND last_seen < ?) OR (status = 'active' AND last_seen < ?)",
                (now - PENDING_KEEP_SECONDS, now - ACTIVE_KEEP_SECONDS),
            ).rowcount
            connection.execute("DELETE FROM scam_post_guilds WHERE post_id NOT IN (SELECT id FROM scam_posts)")
    finally:
        connection.close()
    if removed:
        clear_cache()
    return removed
