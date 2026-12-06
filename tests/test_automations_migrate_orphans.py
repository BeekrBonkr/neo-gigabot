"""Customizations of removed module spots (audit 4 F-181, decision 8)."""

from __future__ import annotations

import json
import logging

from utils.automations import builtins, migrate_orphans, store
from utils.db import connect

AFTER = builtins.socket_trigger("welcome", "after")
GATE = builtins.socket_trigger("welcome", "gate")


def after_rule(trigger=AFTER):
    return {"trigger": {"type": trigger, "options": {}}, "steps": [{"type": "send_message", "options": {"channel": "70", "content": "hi"}}]}


def test_a_removed_spots_customization_is_swept_and_a_copy_kept(storage):
    kept = store.save(storage, 1, builtins.addon_name("welcome", "after"), after_rule(), 7)
    gone = store.save(storage, 1, "Old module: after", after_rule(builtins.socket_trigger("leave", "after")), 7)
    automation = store.save(storage, 1, "Plain", {"trigger": {"type": "member_join"}, "steps": [{"type": "send_message", "options": {"channel": "70", "content": "x"}}]}, 7)
    with connect(storage) as connection:  # its module was removed since
        connection.execute("UPDATE automations SET builtin = 'builtin:oldmodule:after', rule = ? WHERE id = ?",
                           (json.dumps(after_rule("builtin:oldmodule:after")), gone["id"]))
    store.clear_cache()
    assert migrate_orphans.sweep(storage) == [gone["id"]]
    assert store.get(storage, 1, gone["id"]) is None
    assert store.get(storage, 1, kept["id"]) and store.get(storage, 1, automation["id"])
    backup = store.migration_done(storage, 1, f"orphan:{gone['id']}")
    assert backup["detail"]["row"]["builtin"] == "builtin:oldmodule:after" and "send_message" in backup["detail"]["row"]["rule"]
    assert migrate_orphans.sweep(storage) == []  # running it again changes nothing


def test_a_gate_with_blocks_is_logged_not_deleted(storage, caplog):
    saved = store.save(storage, 1, builtins.addon_name("welcome", "after"), after_rule(), 7)
    with connect(storage) as connection:  # the spot became a gate since
        connection.execute("UPDATE automations SET builtin = ? WHERE id = ?", (GATE, saved["id"]))
    store.clear_cache()
    with caplog.at_level(logging.WARNING, logger="utils.automations.migrate_orphans"):
        assert migrate_orphans.sweep(storage) == []
    assert store.get(storage, 1, saved["id"]) is not None
    assert "gate now" in caplog.text
