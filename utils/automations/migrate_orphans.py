"""Module customizations whose module or spot no longer exists, swept once at
each startup (decision 8, audit 4 F-181). Nothing runs or counts such a row
and the panel hides it, so it is deleted; a copy of the whole row is kept in
automation_migrations (key "orphan:<id>"), so a spot that comes back, or one
that was renamed, can be restored by hand. A spot whose kind changed (an After
spot that became a gate) keeps its row, but the blocks a gate ignores are logged.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from utils.automations import builtins, graph, store
from utils.db import connect

LOGGER = logging.getLogger(__name__)


def sweep(storage_path: Path) -> list[int]:
    """Delete the customizations of removed spots. Returns their IDs."""
    store.ensure_tables(storage_path)
    with connect(storage_path) as connection:
        rows = [dict(row) for row in connection.execute("SELECT * FROM automations WHERE builtin != ''").fetchall()]
    removed: list[int] = []
    for row in rows:
        spot = builtins.socket_of(row["builtin"])
        if spot is None:
            try:
                store.mark_migration(storage_path, int(row["guild_id"]), f"orphan:{int(row['id'])}", [], {"row": row})
                store.delete(storage_path, int(row["guild_id"]), int(row["id"]))
            except Exception:  # noqa: BLE001 - one bad row must not stop the bot from starting
                LOGGER.error("Could not sweep the customization %s of a removed spot", row["id"], exc_info=True)
                continue
            removed.append(int(row["id"]))
        elif spot["kind"] == "gate" and _has_blocks(row["rule"]):
            LOGGER.warning("Customization %s (guild %s) is on %s, which is a gate now: its blocks are ignored, only its Only if decides",
                           row["id"], row["guild_id"], row["builtin"])
    if removed:
        LOGGER.info("Swept %s customization(s) of removed module spots (copies kept in automation_migrations): %s", len(removed), removed)
    return removed


def _has_blocks(raw: str) -> bool:
    try:
        rule = graph.ensure_v2(json.loads(raw))
    except Exception:  # noqa: BLE001 - an unreadable rule has no blocks to lose
        return False
    return any(graph.kind_of(node.get("type")) == "block" for node in rule.get("nodes", []) if isinstance(node, dict))
