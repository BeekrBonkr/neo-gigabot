"""Messages the bot sends to buyers of a paid tier, and the owner's controls for them (owner's tier controls, step 5,
2026-12-08): a log of every message (sent, failed or skipped), a switch to turn them all off, and editable texts.

Three messages: a double buy (the server already has the same or a higher tier), an upgrade (Discord swaps the tier,
so nothing is sent unless the owner writes a text, UX-91), and the bot being removed from a server someone still
pays for. A text left empty uses the default in code. Texts can use {tier}, {server}, {had}, {manage} and {refund}.
"""

from __future__ import annotations

import json
import string
import time
from pathlib import Path
from typing import Any

from utils.db import connect
from utils.entitlements import MANAGE, REFUND_URL

KINDS = {"double_buy": "Double buy", "upgrade": "Upgrade", "bot_removed": "Bot removed from a server"}
DEFAULTS = {
    "double_buy": ("Thanks for buying **{tier}** for **{server}**! Heads-up: that server already has **{had}**, so {tier} doesn't add "
                   "anything right now. If you didn't mean to buy it, cancel it in {manage}, and ask Discord for a refund: {refund}"),
    "upgrade": "",  # Discord swaps the tier in the same subscription, so nothing to say unless the owner writes something
    "bot_removed": ("Neo-GigaBot was removed from **{server}**, but your **{tier}** subscription for it is still active and keeps "
                    "renewing. It comes back if the bot is added again. To stop paying, cancel it in {manage}."),
}
PLACES = {"tier": "the tier bought", "server": "the server's name", "had": "the tier the server already had",
          "manage": "where to cancel on Discord", "refund": "Discord's refund form"}
MAX_TEXT = 1800
LOG_KEEP = 1000
SQL = (
    "CREATE TABLE IF NOT EXISTS buyer_dm_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS buyer_dm_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, user_id INTEGER, guild_id INTEGER, "
    "kind TEXT NOT NULL, outcome TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', text TEXT NOT NULL DEFAULT '')",
)


class DMError(ValueError):
    pass


def _ensure(connection: Any) -> None:
    for sql in SQL:
        connection.execute(sql)


def settings(storage_path: Path) -> dict[str, Any]:
    with connect(storage_path) as connection:
        _ensure(connection)
        rows = {r["key"]: json.loads(r["value"]) for r in connection.execute("SELECT key, value FROM buyer_dm_settings")}
    return {"enabled": rows.get("enabled", True), "texts": {kind: rows.get(f"text.{kind}", "") for kind in KINDS}}


def _put(storage_path: Path, key: str, value: Any) -> None:
    with connect(storage_path) as connection:
        _ensure(connection)
        if value is None:
            connection.execute("DELETE FROM buyer_dm_settings WHERE key = ?", (key,))
        else:
            connection.execute("INSERT INTO buyer_dm_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                               (key, json.dumps(value)))


def set_enabled(storage_path: Path, on: bool) -> None:
    _put(storage_path, "enabled", None if on else False)


def set_text(storage_path: Path, kind: str, text: str | None) -> None:
    """The owner's own text for one message; None or the default puts the default back."""
    if kind not in KINDS:
        raise DMError("There is no such message.")
    if text is None or text.strip() == DEFAULTS[kind] or (not text.strip() and not DEFAULTS[kind]):
        _put(storage_path, f"text.{kind}", None)
        return
    text = text.strip()
    if len(text) > MAX_TEXT:
        raise DMError(f"A message can be up to {MAX_TEXT:,} characters.")
    if not text:
        raise DMError("Write the message, or use Reset to go back to the default.")
    try:
        names = {field for _, field, _, _ in string.Formatter().parse(text) if field is not None}
    except ValueError:
        raise DMError("A { or } in the message isn't closed. Write {{ or }} for a plain brace.") from None
    unknown = names - set(PLACES)
    if unknown:
        raise DMError(f"The message uses {{{sorted(unknown)[0]}}}, which isn't one of: " + ", ".join("{" + p + "}" for p in PLACES) + ".")
    _put(storage_path, f"text.{kind}", text)


def render(storage_path: Path, kind: str, **values: Any) -> str:
    """The message for `kind` with the owner's text (or the default), filled in. "" means send nothing."""
    text = settings(storage_path)["texts"].get(kind) or DEFAULTS[kind]
    if not text:
        return ""
    fill = {"tier": "", "server": "that server", "had": "", "manage": MANAGE, "refund": REFUND_URL, **values}
    try:
        return text.format(**fill)
    except (KeyError, ValueError, IndexError):
        return DEFAULTS[kind].format(**fill) if DEFAULTS[kind] else ""


def log(storage_path: Path, *, user_id: Any, guild_id: Any, kind: str, outcome: str, detail: str = "", text: str = "",
        now: float | None = None) -> None:
    """Keep one message attempt: outcome "sent", "failed", "off" (the owner turned messages off) or "skipped"."""
    with connect(storage_path) as connection:
        _ensure(connection)
        connection.execute("INSERT INTO buyer_dm_log (ts, user_id, guild_id, kind, outcome, detail, text) VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (int(now if now is not None else time.time()), int(user_id) if user_id else None, int(guild_id) if guild_id else None,
                            kind, outcome, str(detail)[:300], str(text)[:MAX_TEXT]))
        connection.execute("DELETE FROM buyer_dm_log WHERE id <= (SELECT id FROM buyer_dm_log ORDER BY id DESC LIMIT 1 OFFSET ?)", (LOG_KEEP,))


def recent(storage_path: Path, limit: int = 100) -> list[dict[str, Any]]:
    with connect(storage_path) as connection:
        _ensure(connection)
        rows = connection.execute("SELECT * FROM buyer_dm_log ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    return [{**dict(r), "user_id": str(r["user_id"]) if r["user_id"] else None, "guild_id": str(r["guild_id"]) if r["guild_id"] else None,
             "kind_name": KINDS.get(r["kind"], r["kind"])} for r in rows]


def view(storage_path: Path) -> dict[str, Any]:
    current = settings(storage_path)
    return {**current, "defaults": DEFAULTS, "kinds": KINDS, "places": PLACES, "log": recent(storage_path)}
