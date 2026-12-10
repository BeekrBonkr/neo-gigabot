"""Renamed commands in saved automations (run once at startup, safe to repeat).

/lock and /unlock became /lockchannel and /unlockchannel, the seven sticky
commands became the /sticky group, /music playlist became /playlist and
/music resetq became /music clear (utils/settings.py RENAMED_PREFIXES). A
"Run a command" step or a command trigger saved with an old name would no
longer find its command, so the names are rewritten in place. Nothing else in
the rule changes, and neither does who saved it or when. Once rewritten there
is no old name left to match, so a second run changes nothing.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from utils.automations import store
from utils.db import write_transaction
from utils.settings import current_command_name

LOGGER = logging.getLogger(__name__)

# Old commands that were one option of the new one ("/stickembed" is "/sticky add embed:True").
ADDED_ARGS: dict[str, dict[str, str]] = {"stickembed": {"embed": "true"}, "stickslow": {"slow": "true"}}
COMMAND_TRIGGERS = ("command_used", "command_before")


def _renamed(name: Any) -> str | None:
    """The new name of a stored command name, or None when it needs no change."""
    text = " ".join(str(name or "").strip().lstrip("/").lower().split())
    if not text:
        return None
    current = current_command_name(text)
    return current if current is not None and current != text else None


def _steps(steps: Any) -> bool:
    changed = False
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, dict):
            continue
        options = step.get("options")
        if step.get("type") == "run_command" and isinstance(options, dict):
            old = " ".join(str(options.get("command", "")).strip().lstrip("/").lower().split())
            new = _renamed(old)
            if new is not None:
                options["command"] = new
                args = step.setdefault("args", {}) if isinstance(step.get("args", {}), dict) else None
                if args is not None:
                    for key, value in ADDED_ARGS.get(old, {}).items():
                        args.setdefault(key, value)
                changed = True
        for branch in ("then", "otherwise"):
            changed = _steps(step.get(branch)) or changed
    return changed


def rename_in_rule(rule: Any) -> bool:
    """Rewrite old command names in the rule (in place). True when something changed."""
    if not isinstance(rule, dict):
        return False
    changed = False
    trigger = rule.get("trigger")
    if isinstance(trigger, dict) and trigger.get("type") in COMMAND_TRIGGERS and isinstance(trigger.get("options"), dict):
        new = _renamed(trigger["options"].get("command"))
        if new is not None:
            trigger["options"]["command"] = new
            changed = True
    changed = _steps(rule.get("steps")) or changed
    return _steps(rule.get("nodes")) or changed  # a node graph's blocks are one flat list


def migrate(storage_path: Path) -> list[int]:
    """Rewrite every saved automation that still uses an old command name.
    Returns the IDs of the automations changed."""
    store.ensure_tables(storage_path)
    changed: list[int] = []
    with write_transaction(storage_path) as connection:
        for row in connection.execute("SELECT id, rule FROM automations").fetchall():
            try:
                rule = json.loads(row["rule"])
            except ValueError:
                continue
            if rename_in_rule(rule):
                connection.execute("UPDATE automations SET rule = ? WHERE id = ?", (json.dumps(rule), int(row["id"])))
                changed.append(int(row["id"]))
    if changed:
        store._drop_index(storage_path)
        LOGGER.info("Renamed commands in %s saved automation(s): %s", len(changed), changed)
    return changed
