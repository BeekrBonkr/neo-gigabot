"""Custom commands ("tags"): canned replies a server's admins define and
anyone can call up with /tag."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from utils import tiers
from utils.db import connect

MAX_TAGS_PER_GUILD = tiers.FREE["tags"]
MAX_NAME_LENGTH = 32
MAX_CONTENT_LENGTH = 1800
NAME_PATTERN = re.compile(r"^[a-z0-9_-]{1,%d}$" % MAX_NAME_LENGTH)

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS tags (
    guild_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    content TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    uses INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (guild_id, name)
);
"""
# reply: 0 when the tag posts nothing and only its automations run (owner, 2026-12-06).
ADDED_COLUMNS = (("reply", "INTEGER NOT NULL DEFAULT 1"), ("options", "TEXT NOT NULL DEFAULT '[]'"))

# Tag options (owner, 2026-12-06, "option A"): /tag has a fixed set of typed slots, and each tag's options fill
# them in order by type. A tag can have as many options of a type as /tag has slots for it.
OPTION_TYPES = {"text": "Text", "number": "Number", "member": "Member", "channel": "Channel", "role": "Role", "yes_no": "Yes or no"}
SLOTS = {"text": ("text", "text2", "text3"), "number": ("number", "number2"), "member": ("member",), "channel": ("channel",),
         "role": ("role",), "yes_no": ("yes_no",)}
# What each option gives on the tag event node's wire (graph.py tag option ports "opt:<type>:<name>").
OPTION_WIRE = {"text": "text", "number": "number", "member": "member", "channel": "channel", "role": "role", "yes_no": "boolean"}
OPTION_NAME = re.compile(r"^[a-z0-9_]{1,32}$")  # no hyphens: {option.x} reads letters, digits and _ (audit 5, F-223)
MAX_OPTION_DESCRIPTION = 100


def clean_options(raw: Any) -> list[dict[str, Any]]:
    """A tag's options as saved: name, type, required, description. Raises TagError."""
    if raw in (None, "", []):
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise TagError("The tag's options couldn't be read.") from None
    if not isinstance(raw, list):
        raise TagError("The tag's options couldn't be read.")
    cleaned, used = [], {kind: 0 for kind in SLOTS}
    for item in raw:
        if not isinstance(item, dict):
            raise TagError("The tag's options couldn't be read.")
        name = str(item.get("name", "")).strip().lower().replace(" ", "_")
        kind = str(item.get("type", "text"))
        if not OPTION_NAME.fullmatch(name):
            raise TagError("Option names use up to 32 lowercase letters, numbers and _.")
        if kind not in OPTION_TYPES:
            raise TagError(f"{name}: pick one of the option types.")
        if any(o["name"] == name for o in cleaned):
            raise TagError(f"Two options are called {name}.")
        used[kind] += 1
        if used[kind] > len(SLOTS[kind]):
            count = len(SLOTS[kind])
            raise TagError(f"A tag can have {count} {OPTION_TYPES[kind].lower()} option{'s' if count > 1 else ''} at most.")
        cleaned.append({"name": name, "type": kind, "required": bool(item.get("required")),
                        "description": " ".join(str(item.get("description") or "").split())[:MAX_OPTION_DESCRIPTION]})
    return cleaned


def option_slots(options: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """(slot on /tag, option) for each of a tag's options, in order."""
    used = {kind: 0 for kind in SLOTS}
    out = []
    for option in options:
        kind = option["type"]
        out.append((SLOTS[kind][used[kind]], option))
        used[kind] += 1
    return out


def _row(row: Any) -> dict[str, Any]:
    found = dict(row)
    try:
        found["options"] = clean_options(found.get("options") or "[]")
    except TagError:
        found["options"] = []
    return found


class TagError(ValueError):
    """Raised with a message that is safe to show to the user."""


def ensure_table(storage_path: Path) -> None:
    with connect(storage_path) as connection:
        connection.executescript(CREATE_SQL)
        have = {row[1] for row in connection.execute("PRAGMA table_info(tags)").fetchall()}
        for column, kind in ADDED_COLUMNS:
            if column not in have:
                connection.execute(f"ALTER TABLE tags ADD COLUMN {column} {kind}")


def normalize_name(name: str) -> str:
    return (name or "").strip().lower().replace(" ", "-")


def list_tags(storage_path: Path, guild_id: int) -> list[dict[str, Any]]:
    ensure_table(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute("SELECT * FROM tags WHERE guild_id = ? ORDER BY name", (int(guild_id),)).fetchall()
    return [_row(row) for row in rows]


def get_tag(storage_path: Path, guild_id: int, name: str, *, count_use: bool = False) -> dict[str, Any] | None:
    ensure_table(storage_path)
    key = normalize_name(name)
    with connect(storage_path) as connection:
        row = connection.execute("SELECT * FROM tags WHERE guild_id = ? AND name = ?", (int(guild_id), key)).fetchone()
        if row is not None and count_use:
            connection.execute("UPDATE tags SET uses = uses + 1 WHERE guild_id = ? AND name = ?", (int(guild_id), key))
    if row is None:
        return None
    found = _row(row)
    if count_use:
        found["uses"] = int(found.get("uses") or 0) + 1  # this use counts
    return found


def set_tag(storage_path: Path, guild_id: int, name: str, content: str, author_id: int, *, reply: bool | None = None,
            options: Any = None) -> tuple[dict[str, Any], bool]:
    """Create a tag or replace its text. `reply` switches its reply on or off
    (None keeps it as it is; a new tag replies). A tag that replies needs text.
    `options`: the tag's options (None keeps them).
    Returns (tag, created)."""
    key, content = normalize_name(name), (content or "").strip()
    if not NAME_PATTERN.fullmatch(key):
        raise TagError(f"Tag names use letters, numbers, hyphens and underscores, up to {MAX_NAME_LENGTH} characters.")
    if len(content) > MAX_CONTENT_LENGTH:
        raise TagError(f"Tag text can be up to {MAX_CONTENT_LENGTH} characters.")
    ensure_table(storage_path)
    with connect(storage_path) as connection:
        existing = connection.execute("SELECT reply, options FROM tags WHERE guild_id = ? AND name = ?", (int(guild_id), key)).fetchone()
        saved_options = json.dumps(clean_options(options) if options is not None else clean_options(existing[1] if existing is not None else "[]"))
        replies = bool(existing[0]) if reply is None and existing is not None else (True if reply is None else bool(reply))
        if not content and replies:
            raise TagError("A tag needs some text, unless its reply is switched off.")
        if existing is None:
            count = connection.execute("SELECT COUNT(*) FROM tags WHERE guild_id = ?", (int(guild_id),)).fetchone()[0]
            cap = tiers.limit("tags", guild_id)
            if count >= cap:
                raise TagError(f"This server has {count} of {cap} tags. Delete one first." + tiers.vote_hint("tags", guild_id))
            connection.execute("INSERT INTO tags (guild_id, name, content, created_by, reply, options) VALUES (?, ?, ?, ?, ?, ?)",
                               (int(guild_id), key, content, int(author_id), int(replies), saved_options))
        else:
            connection.execute("UPDATE tags SET content = ?, reply = ?, options = ?, updated_at = CURRENT_TIMESTAMP WHERE guild_id = ? AND name = ?",
                               (content, int(replies), saved_options, int(guild_id), key))
        row = connection.execute("SELECT * FROM tags WHERE guild_id = ? AND name = ?", (int(guild_id), key)).fetchone()
    return _row(row), existing is None


def delete_tag(storage_path: Path, guild_id: int, name: str) -> dict[str, Any] | None:
    ensure_table(storage_path)
    key = normalize_name(name)
    with connect(storage_path) as connection:
        row = connection.execute("SELECT * FROM tags WHERE guild_id = ? AND name = ?", (int(guild_id), key)).fetchone()
        if row is None:
            return None
        connection.execute("DELETE FROM tags WHERE guild_id = ? AND name = ?", (int(guild_id), key))
    return _row(row)
