"""Turn every saved automation into a node graph (rule version 2), once, at
startup. Each old rule is kept in automation_migrations (key "v2:<id>"), so
nothing is lost if a conversion ever needs looking at or undoing. A rule that
is already a graph is left alone, so running it again changes nothing.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from utils.automations import graph, store
from utils.db import write_transaction

LOGGER = logging.getLogger(__name__)


def migrate(storage_path: Path) -> list[int]:
    """Convert the version 1 rules. Returns the IDs of the automations changed."""
    store.ensure_tables(storage_path)
    changed: list[int] = []
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with write_transaction(storage_path) as connection:
        for row in connection.execute("SELECT id, guild_id, rule FROM automations").fetchall():
            try:
                rule = json.loads(row["rule"])
            except ValueError:
                continue
            if not isinstance(rule, dict) or graph.is_v2(rule) or rule.get("v", 1) != 1:
                continue
            try:
                converted = graph.to_v2(rule)
                guild_id = int(row["guild_id"])
                payload = json.dumps(converted)
            except Exception:  # one broken rule must not stop the bot from starting
                LOGGER.error("Could not turn automation %s into a node graph; left it as it is", row["id"], exc_info=True)
                continue
            connection.execute("INSERT OR IGNORE INTO automation_migrations (guild_id, key, created_ids, detail, at) VALUES (?, ?, ?, ?, ?)",
                               (guild_id, f"v2:{int(row['id'])}", "[]", json.dumps({"rule": rule}), now))
            connection.execute("UPDATE automations SET rule = ?, schema_version = ? WHERE id = ?",
                               (payload, graph.VERSION, int(row["id"])))
            changed.append(int(row["id"]))
    if changed:
        store._drop_index(storage_path)
        LOGGER.info("Turned %s saved automation(s) into node graphs: %s", len(changed), changed)
    return changed
