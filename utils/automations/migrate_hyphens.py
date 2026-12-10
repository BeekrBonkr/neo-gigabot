"""Tag option and variable names lose their hyphens, once, at startup (owner,
2026-12-08, audit 5 F-223). A placeholder like {option.user-name} or
{var.my-count} was never filled in (placeholders take letters, digits and _),
so new names can't have hyphens any more, and the ones already saved become
user_name and my_count, together with every reference to them: the tags' own
text and options, automations' variable blocks, {var...}, {member.var...},
{option...} and math in their texts, a tag event's option wires, and the
stored variables. Each changed automation and tag is kept as it was in
automation_migrations (key "hyphens:<id>" or "hyphens:tag:<name>"). Names
without a hyphen are left alone, so running it again changes nothing.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from utils.automations import store
from utils.db import write_transaction

LOGGER = logging.getLogger(__name__)

HYPHENATED = r"[a-z0-9_]*-[a-z0-9_-]*"
# {var.x}, {member.var.x}, {option.x}, with or without ":default"
PLACEHOLDER = re.compile(r"\{((?:member\.)?var|option)\.(" + HYPHENATED + r")(?=[}:])")
# a tag event's option wire, "opt:<type>:<name>"
WIRE = re.compile(r"(\"opt:[a-z_]+:)(" + HYPHENATED + r")\"")
MATH = re.compile(r"\{math:([^{}]{0,500})\}")
MATH_NAME = re.compile(r"(?<![\w.])((?:member\.)?var\.)(" + HYPHENATED + r")")
VARIABLE_NODES = ("set_variable", "change_variable", "variable", "get_variable")


def fixed(name: str) -> str:
    return name.replace("-", "_")


def fix_text(text: str) -> str:
    """Every hyphenated variable or option name in a text, with underscores."""
    text = PLACEHOLDER.sub(lambda m: "{" + m.group(1) + "." + fixed(m.group(2)), text)
    text = MATH.sub(lambda m: "{math:" + MATH_NAME.sub(lambda n: n.group(1) + fixed(n.group(2)), m.group(1)) + "}", text)
    return text


def fix_rule(rule: Any) -> Any:
    """A rule (or draft) with its hyphenated names fixed: texts, wires and variable blocks."""
    if not isinstance(rule, dict):
        return rule
    text = WIRE.sub(lambda m: m.group(1) + fixed(m.group(2)) + '"', fix_text(json.dumps(rule)))
    out = json.loads(text)
    for node in out.get("nodes") or []:
        options = node.get("options") if isinstance(node, dict) else None
        if isinstance(options, dict) and node.get("type") in VARIABLE_NODES and isinstance(options.get("name"), str):
            options["name"] = fixed(options["name"])
    for step in out.get("steps") or []:  # a version 1 rule, if one is left
        options = step.get("options") if isinstance(step, dict) else None
        if isinstance(options, dict) and step.get("type") in VARIABLE_NODES and isinstance(options.get("name"), str):
            options["name"] = fixed(options["name"])
    return out


def migrate(storage_path: Path) -> dict[str, int]:
    """Fix the saved names. Returns how many automations, tags and variables changed."""
    from utils import tags

    store.ensure_tables(storage_path)
    tags.ensure_table(storage_path)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    counts = {"automations": 0, "tags": 0, "variables": 0}
    with write_transaction(storage_path) as connection:
        def keep(guild_id: int, key: str, detail: dict[str, Any]) -> None:
            connection.execute("INSERT OR IGNORE INTO automation_migrations (guild_id, key, created_ids, detail, at) VALUES (?, ?, '[]', ?, ?)",
                               (guild_id, key, json.dumps(detail), now))

        for row in connection.execute("SELECT id, guild_id, rule, draft_rule FROM automations").fetchall():
            try:
                rule = json.loads(row["rule"])
                draft = json.loads(row["draft_rule"]) if row["draft_rule"] else None
                new_rule, new_draft = fix_rule(rule), fix_rule(draft)
            except Exception:  # noqa: BLE001 - one broken row must not stop the bot from starting
                LOGGER.error("Could not fix the names in automation %s; left it as it is", row["id"], exc_info=True)
                continue
            if new_rule == rule and new_draft == draft:
                continue
            keep(int(row["guild_id"]), f"hyphens:{int(row['id'])}", {"rule": rule, "draft_rule": draft})
            connection.execute("UPDATE automations SET rule = ?, draft_rule = ? WHERE id = ?",
                               (json.dumps(new_rule), json.dumps(new_draft) if draft is not None else row["draft_rule"], int(row["id"])))
            counts["automations"] += 1

        for row in connection.execute("SELECT guild_id, name, content, options FROM tags").fetchall():
            try:
                options = json.loads(row["options"] or "[]")
            except ValueError:
                options = []
            new_options = [{**o, "name": fixed(str(o.get("name", "")))} if isinstance(o, dict) else o for o in options]
            new_content = fix_text(row["content"] or "")
            if new_options == options and new_content == row["content"]:
                continue
            keep(int(row["guild_id"]), f"hyphens:tag:{row['name']}", {"content": row["content"], "options": options})
            connection.execute("UPDATE tags SET content = ?, options = ? WHERE guild_id = ? AND name = ?",
                               (new_content, json.dumps(new_options), int(row["guild_id"]), row["name"]))
            counts["tags"] += 1

        for table in ("automation_vars", "automation_var_defs"):
            for row in connection.execute(f"SELECT rowid, name FROM {table} WHERE name LIKE '%-%'").fetchall():
                # a name already taken by its underscore twin keeps the twin (logged); otherwise renamed
                cursor = connection.execute(f"UPDATE OR IGNORE {table} SET name = ? WHERE rowid = ?", (fixed(row["name"]), row["rowid"]))
                if cursor.rowcount:
                    counts["variables"] += 1
                else:
                    LOGGER.warning("Variable %s clashes with %s in %s; the existing one was kept", row["name"], fixed(row["name"]), table)
                    connection.execute(f"DELETE FROM {table} WHERE rowid = ?", (row["rowid"],))
    if any(counts.values()):
        store._drop_index(storage_path)
        LOGGER.info("Took the hyphens out of tag option and variable names: %s", counts)
    return counts
