"""Known scam and phishing domains, shared by every server.

The list has two parts: a public feed that is fetched again every few hours,
and the owner's own entries (`/owner scamlinks block|allow`), which a feed
update never touches. A domain the owner allowed is never treated as a scam,
whatever the feed says.

Lookups happen on every message, so the list is held in memory; SQLite
(storage/scam.db) is only read at startup and written when the list changes.
"""

from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

DB_FILENAME = "scam.db"
DEFAULT_FEED_URL = "https://phish.sinking.yachts/v2/all"
SYNC_INTERVAL_SECONDS = 6 * 3600

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS scam_domains (
    domain TEXT PRIMARY KEY,
    source TEXT NOT NULL,              -- 'feed' or 'owner'
    added_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS scam_allowed (
    domain TEXT PRIMARY KEY,
    added_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS scam_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Everything after the scheme up to the path. A backslash ends it too, because
# browsers read "\" as "/".
URL_PATTERN = re.compile(r"https?://([^\s/?#\\<>()\[\]\"']+)", re.IGNORECASE)
# A domain written without a scheme. Not after "@" (an email address) or "/"
# (the path of a link), and URL_PATTERN already covers what follows "//".
BARE_PATTERN = re.compile(r"(?<![\w@/.-])((?:[a-z0-9-]+\.)+[a-z][a-z0-9-]+)(?![\w-])", re.IGNORECASE)
DOMAIN_PATTERN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")


class FeedError(ValueError):
    """The feed's answer can't be used; the list stays as it was."""


def normalize_domain(text: str) -> str | None:
    """The bare host of a domain or link, lowercased, or None if it isn't one.
    "https://user@WWW.Example.com:443/x" becomes "example.com"."""
    host = (text or "").strip().lower()
    host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", host)
    host = re.split(r"[/?#\\]", host, maxsplit=1)[0]
    host = host.rsplit("@", 1)[-1]
    # The host ends at the first character a host name can't have, so a link
    # followed by a comma, "!", or wrapped in **bold** or ||spoilers|| still
    # counts: Discord shows those as links (audit 5, F-199).
    host = re.match(r"(?:[^\W_]|[.:\u3002\uff0e\uff61-])*", host).group(0)
    host = host.split(":", 1)[0].strip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return None
    return host if len(host) <= 253 and DOMAIN_PATTERN.fullmatch(host) else None


def domains_in(content: str) -> list[str]:
    """Every domain a message links to or names, in the order written."""
    found: list[str] = []
    for pattern in (URL_PATTERN, BARE_PATTERN):
        for match in pattern.finditer(content or ""):
            domain = normalize_domain(match.group(1))
            if domain is not None and domain not in found:
                found.append(domain)
    return found


def parse_domain_list(raw: str) -> set[str]:
    """Domains typed into a setting, separated by commas, spaces or new lines."""
    return {domain for domain in (normalize_domain(part) for part in re.split(r"[,\s]+", raw or "")) if domain}


def _with_parents(domain: str) -> list[str]:
    """The domain and the domains it sits under: a.b.example.com, b.example.com, example.com."""
    labels = domain.split(".")
    return [".".join(labels[start:]) for start in range(len(labels) - 1)]


class ScamList:
    """The list as it is checked against messages."""

    def __init__(self, blocked: Iterable[str] = (), allowed: Iterable[str] = ()) -> None:
        self.blocked = set(blocked)
        self.allowed = set(allowed)

    def is_scam(self, domain: str, also_allowed: Iterable[str] = ()) -> bool:
        """A subdomain of a listed domain counts; an allowed domain, or
        anything under one, never does."""
        names = _with_parents(domain)
        if any(name in self.allowed for name in names) or any(name in also_allowed for name in names):
            return False
        return any(name in self.blocked for name in names)

    def match(self, content: str, also_allowed: Iterable[str] = ()) -> str | None:
        """The first scam domain in a message, if any."""
        also_allowed = set(also_allowed)
        return next((domain for domain in domains_in(content) if self.is_scam(domain, also_allowed)), None)


# ==============================
# storage
# ==============================
_CACHE: dict[str, ScamList] = {}


def clear_cache() -> None:
    _CACHE.clear()


def _connect(storage_path: Path) -> sqlite3.Connection:
    path = storage_path / DB_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.executescript(CREATE_SQL)
    return connection


def load(storage_path: Path) -> ScamList:
    """The current list. Read from disk once, then kept in memory."""
    key = str(storage_path)
    if key not in _CACHE:
        connection = _connect(storage_path)
        try:
            blocked = [row["domain"] for row in connection.execute("SELECT domain FROM scam_domains")]
            allowed = [row["domain"] for row in connection.execute("SELECT domain FROM scam_allowed")]
        finally:
            connection.close()
        _CACHE[key] = ScamList(blocked, allowed)
    return _CACHE[key]


def parse_feed(payload: Any) -> set[str]:
    """The domains in a feed's JSON: a list of them, or {"domains": [...]}."""
    if isinstance(payload, dict):
        payload = payload.get("domains")
    if not isinstance(payload, list):
        raise FeedError("the feed is not a list of domains")
    domains = {domain for domain in (normalize_domain(item) for item in payload if isinstance(item, str)) if domain}
    if not domains:
        raise FeedError("the feed has no domains in it")
    return domains


def replace_feed(storage_path: Path, domains: set[str], *, now: float | None = None) -> tuple[int, int]:
    """Make the feed part of the list equal to `domains`. Returns how many
    were added and removed. Refuses a feed that lost more than half its
    domains at once, which is a broken feed far more often than a real change.
    Opens its own connection, so it can run in a worker thread; call
    clear_cache() afterwards."""
    now = time.time() if now is None else now
    connection = _connect(storage_path)
    try:
        current = {row["domain"]: row["source"] for row in connection.execute("SELECT domain, source FROM scam_domains")}
        feed_now = {domain for domain, source in current.items() if source == "feed"}
        if len(domains) * 2 < len(feed_now):
            raise FeedError(f"the feed shrank from {len(feed_now)} to {len(domains)} domains")
        added = domains - set(current)
        removed = feed_now - domains
        with connection:
            connection.executemany("INSERT INTO scam_domains (domain, source, added_at) VALUES (?, 'feed', ?)", [(domain, now) for domain in added])
            connection.executemany("DELETE FROM scam_domains WHERE domain = ? AND source = 'feed'", [(domain,) for domain in removed])
            connection.execute("INSERT OR REPLACE INTO scam_meta (key, value) VALUES ('last_sync', ?)", (str(now),))
    finally:
        connection.close()
    return len(added), len(removed)


def last_sync(storage_path: Path) -> float:
    """When the feed was last fetched successfully (0 if never)."""
    connection = _connect(storage_path)
    try:
        row = connection.execute("SELECT value FROM scam_meta WHERE key = 'last_sync'").fetchone()
    finally:
        connection.close()
    return float(row["value"]) if row else 0.0


def sync_due(storage_path: Path, *, now: float | None = None) -> bool:
    return (time.time() if now is None else now) - last_sync(storage_path) >= SYNC_INTERVAL_SECONDS


def block(storage_path: Path, domain: str) -> None:
    """The owner lists a domain. It stays listed even if the feed drops it."""
    connection = _connect(storage_path)
    try:
        with connection:
            connection.execute("INSERT OR REPLACE INTO scam_domains (domain, source, added_at) VALUES (?, 'owner', ?)", (domain, time.time()))
            connection.execute("DELETE FROM scam_allowed WHERE domain = ?", (domain,))
    finally:
        connection.close()
    clear_cache()


def allow(storage_path: Path, domain: str) -> None:
    """The owner says a domain is not a scam. That outranks the feed."""
    connection = _connect(storage_path)
    try:
        with connection:
            connection.execute("DELETE FROM scam_domains WHERE domain = ? AND source = 'owner'", (domain,))
            connection.execute("INSERT OR REPLACE INTO scam_allowed (domain, added_at) VALUES (?, ?)", (domain, time.time()))
    finally:
        connection.close()
    clear_cache()


def status(storage_path: Path) -> dict[str, float]:
    connection = _connect(storage_path)
    try:
        counts = {row["source"]: row["n"] for row in connection.execute("SELECT source, COUNT(*) AS n FROM scam_domains GROUP BY source")}
        allowed = connection.execute("SELECT COUNT(*) FROM scam_allowed").fetchone()[0]
    finally:
        connection.close()
    return {"feed": counts.get("feed", 0), "owner": counts.get("owner", 0), "allowed": allowed, "last_sync": last_sync(storage_path)}
