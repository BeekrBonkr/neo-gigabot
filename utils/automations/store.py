"""Saved automations and their run log, in the bot's settings database.

The engine never reads the database on the hot path: `index()` keeps every
active automation in memory, grouped by server and trigger, and is dropped
whenever something is saved, switched or paused.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from utils import tiers
from utils.automations import builtins, model
from utils import usage_counts
from utils.db import connect, write_transaction

LOGGER = logging.getLogger(__name__)

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS automations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    rule TEXT NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER NOT NULL,
    updated_by INTEGER NOT NULL,
    paused_reason TEXT NOT NULL DEFAULT '',
    limit_exempt INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS automations_guild ON automations (guild_id);
CREATE TABLE IF NOT EXISTS automation_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    automation_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    at TEXT NOT NULL,
    status TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS automation_runs_by_automation ON automation_runs (automation_id, id);
CREATE TABLE IF NOT EXISTS automation_vars (
    guild_id INTEGER NOT NULL,
    member_id INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (guild_id, member_id, name)
);
CREATE TABLE IF NOT EXISTS automation_var_defs (
    guild_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'server',
    kind TEXT NOT NULL DEFAULT 'text',
    default_value TEXT NOT NULL DEFAULT '',
    created_by INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    auto INTEGER NOT NULL DEFAULT 0,  -- 1: declared by publishing an automation that used it, not on the Variables page
    PRIMARY KEY (guild_id, name)
);
CREATE TABLE IF NOT EXISTS automation_schedule (
    automation_id INTEGER PRIMARY KEY,
    next_at TEXT NOT NULL DEFAULT '',  -- '' with done = 1: a one-off schedule that has run
    last_at TEXT NOT NULL DEFAULT '',
    done INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS automation_pending (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    automation_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    run_at TEXT NOT NULL,
    steps TEXT NOT NULL,
    event TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS automation_pending_due ON automation_pending (run_at);
CREATE TABLE IF NOT EXISTS automation_cooldowns (
    automation_id INTEGER NOT NULL,
    node_id TEXT NOT NULL,
    who TEXT NOT NULL,           -- member or channel ID, or '0' for the whole server
    until TEXT NOT NULL,
    PRIMARY KEY (automation_id, node_id, who)
);
CREATE TABLE IF NOT EXISTS automation_timed_roles (
    guild_id INTEGER NOT NULL,
    member_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    remove_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',     -- what gave it: 'automation' (Add role for); more kinds later (birthdays)
    automation_id INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, member_id, role_id)
);
CREATE INDEX IF NOT EXISTS automation_timed_roles_due ON automation_timed_roles (remove_at);
CREATE TABLE IF NOT EXISTS automation_migrations (
    guild_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    created_ids TEXT NOT NULL DEFAULT '[]',
    detail TEXT NOT NULL DEFAULT '{}',
    at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (guild_id, key)
);
"""
MAX_VARIABLE_NAMES = 50
MAX_MEMBER_VALUES = 100_000
MAX_PENDING_PER_GUILD = 500

_ready: set[str] = set()
_index: dict[str, dict[int, dict[str, list[dict[str, Any]]]]] = {}


class AutomationError(ValueError):
    """Raised with a message that is safe to show."""


class AutomationConflict(AutomationError):
    """Someone else saved the automation since this person opened it (audit F-109)."""


def clear_cache() -> None:
    _ready.clear()
    _index.clear()


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _stamp(after: str = "") -> str:
    """An automation's version stamp: microseconds, and always later than
    `after` (the version it replaces), so two saves in one second can't share
    one and slip past the version check (audit 3 F-139)."""
    moment = datetime.now(timezone.utc)
    if after:
        try:
            earlier = datetime.strptime(after, "%Y-%m-%d %H:%M:%S.%f" if "." in after else "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            earlier = None
        if earlier is not None and moment <= earlier:
            moment = earlier + timedelta(microseconds=1)
    return moment.strftime("%Y-%m-%d %H:%M:%S.%f")


def ensure_tables(storage_path: Path) -> None:
    key = str(storage_path)
    if key in _ready:
        return
    with connect(storage_path) as connection:
        connection.executescript(CREATE_SQL)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(automations)")}
        if "limit_exempt" not in columns:  # tables made before the column existed
            connection.execute("ALTER TABLE automations ADD COLUMN limit_exempt INTEGER NOT NULL DEFAULT 0")
        # Drafts (2026-12-03): what the editor saved without publishing, next to the rule that runs.
        # published = 0 for an automation that only ever had a draft (its rule is that draft, cleaned, and never runs).
        for column, kind in (("draft_rule", "TEXT NOT NULL DEFAULT ''"), ("draft_updated_at", "TEXT NOT NULL DEFAULT ''"),
                             ("published", "INTEGER NOT NULL DEFAULT 1"), ("draft_name", "TEXT NOT NULL DEFAULT ''")):
            if column not in columns:
                connection.execute(f"ALTER TABLE automations ADD COLUMN {column} {kind}")
        # Module customizations (2026-12-05): the socket trigger a row customizes, '' for an automation.
        if "builtin" not in columns:
            connection.execute("ALTER TABLE automations ADD COLUMN builtin TEXT NOT NULL DEFAULT ''")
        # The name index covers automations only: a customization's name is its spot's, and each spot holds one (audit 4 UX-86).
        made = connection.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'automations_guild_name'").fetchone()
        if made is not None and "WHERE" not in (made[0] or "").upper():
            connection.execute("DROP INDEX automations_guild_name")
        try:  # one name per server, also when two saves race (audit F-109)
            connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS automations_guild_name ON automations (guild_id, name COLLATE NOCASE) WHERE builtin = ''")
        except sqlite3.IntegrityError:
            LOGGER.warning("Two automations in one server share a name, so the unique name index was not made; save() still refuses new clashes")
    _ready.add(key)


def _entry(row) -> dict[str, Any]:
    entry = dict(row)
    try:
        entry["rule"] = json.loads(entry["rule"])
    except ValueError:
        entry["rule"] = {}
    entry["enabled"] = bool(entry["enabled"])
    entry["active"] = entry["enabled"] and not entry["paused_reason"]
    entry["limit_exempt"] = bool(entry.get("limit_exempt"))
    entry["builtin"] = entry.get("builtin") or ""  # a module customization's socket trigger, '' for an automation
    entry["published"] = bool(entry.get("published", 1))
    try:
        entry["draft"] = json.loads(entry["draft_rule"]) if entry.get("draft_rule") else None
    except ValueError:
        entry["draft"] = None
    entry.pop("draft_rule", None)
    # A new name typed into a draft waits for Publish, like the rest of the draft (audit 3 F-140).
    entry["draft_name"] = (entry.get("draft_name") or entry["name"]) if entry["draft"] is not None else entry["name"]
    entry["draft_updated_at"] = entry.get("draft_updated_at") or ""
    entry["version"] = max(entry.get("updated_at") or "", entry["draft_updated_at"])  # changes on every save, draft or not
    return entry


def _drop_index(storage_path: Path) -> None:
    _index.pop(str(storage_path), None)


def index(storage_path: Path) -> dict[int, dict[str, list[dict[str, Any]]]]:
    """guild ID -> trigger type -> active automations. Kept in memory."""
    key = str(storage_path)
    cached = _index.get(key)
    if cached is not None:
        return cached
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute("SELECT * FROM automations WHERE enabled = 1 AND paused_reason = '' ORDER BY id").fetchall()
    built: dict[int, dict[str, list[dict[str, Any]]]] = {}
    for row in rows:
        entry = _entry(row)
        trigger = entry["rule"].get("trigger", {}).get("type")
        if trigger:
            built.setdefault(int(entry["guild_id"]), {}).setdefault(trigger, []).append(entry)
    _index[key] = built
    return built


def listening(storage_path: Path, guild_id: int, trigger: str) -> list[dict[str, Any]]:
    """Active automations of one server for one trigger: a dictionary lookup."""
    return index(storage_path).get(int(guild_id), {}).get(trigger, [])


def listening_anywhere(storage_path: Path, trigger: str) -> bool:
    return any(trigger in triggers for triggers in index(storage_path).values())


def list_for_guild(storage_path: Path, guild_id: int) -> list[dict[str, Any]]:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute("SELECT * FROM automations WHERE guild_id = ? ORDER BY name COLLATE NOCASE", (int(guild_id),)).fetchall()
    return [_entry(row) for row in rows]


def get(storage_path: Path, guild_id: int, automation_id: int) -> dict[str, Any] | None:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        row = connection.execute("SELECT * FROM automations WHERE id = ? AND guild_id = ?", (int(automation_id), int(guild_id))).fetchone()
    return _entry(row) if row else None


def find(storage_path: Path, guild_id: int, name: str) -> dict[str, Any] | None:
    """By name (any case), or by number."""
    text = str(name).strip().lstrip("#")
    for entry in sorted(list_for_guild(storage_path, guild_id), key=lambda e: bool(e["builtin"])):  # an automation before a spot of the same name
        if entry["name"].lower() == text.lower() or str(entry["id"]) == text:
            return entry
    return None


def clean_name(name: Any) -> str:
    text = " ".join(str(name or "").split())
    if not text:
        raise AutomationError("Give the automation a name.")
    limit = model.LIMITS["name_length"]
    if len(text) > limit:
        raise AutomationError(f"Names can be up to {limit} characters.")
    return text


def socket_for(rule: Any) -> str:
    """The socket trigger a rule customizes ('' for an automation)."""
    trigger = rule.get("trigger") if isinstance(rule, dict) else None  # a draft is kept as sent: any shape (audit 4 F-179)
    kind = trigger.get("type") if isinstance(trigger, dict) else None
    return kind if isinstance(kind, str) and builtins.is_socket(kind) else ""


def _place_checks(connection, guild_id: int, automation_id: int | None, socket: str) -> None:
    """Automations count toward the cap; a module customization doesn't, but each
    spot holds one, and neither can turn into the other."""
    if automation_id is None:
        if socket:
            if connection.execute("SELECT id FROM automations WHERE guild_id = ? AND builtin = ?", (int(guild_id), socket)).fetchone():
                raise AutomationError("That spot already has a customization: open it to change it.")
            return
        count = connection.execute("SELECT COUNT(*) FROM automations WHERE guild_id = ? AND builtin = ''", (int(guild_id),)).fetchone()[0]
        limit = tiers.limit("automations", guild_id)
        if count >= limit:
            raise AutomationError(f"This server has {count} of {limit} automations. Delete one first." + tiers.vote_hint("automations", guild_id))
        return
    row = connection.execute("SELECT builtin FROM automations WHERE id = ? AND guild_id = ?", (int(automation_id), int(guild_id))).fetchone()
    if row is not None and (row["builtin"] or "") != socket:
        raise AutomationError("A module customization stays in its spot, and an automation can't start on a module's spot.")


def _call_checks(connection, guild_id: int, rule: dict[str, Any]) -> None:
    """Call automation calls automations only: a module's customization runs
    with its module and outside the cap, so it can't be called (audit 4 F-152)."""
    targets = {str((step.get("options") or {}).get("automation") or "") for step in model.blocks(rule) if step.get("type") == "run_automation"}
    for target in sorted(t for t in targets if t.isdigit()):
        row = connection.execute("SELECT builtin FROM automations WHERE id = ? AND guild_id = ?", (int(target), int(guild_id))).fetchone()
        if row is not None and row["builtin"]:
            raise AutomationError("Call automation: choose an automation. A module's nodes can't be called.")


def check_calls(storage_path: Path, guild_id: int, rule: dict[str, Any]) -> None:
    """save()'s Call automation check on its own, for checking several spots before storing any."""
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        _call_checks(connection, guild_id, rule)


def customizations(storage_path: Path, guild_id: int) -> dict[str, dict[str, Any]]:
    """socket trigger -> that spot's customization, for one server."""
    return {entry["builtin"]: entry for entry in list_for_guild(storage_path, guild_id) if entry["builtin"]}


def _clash(name: str, rule: Any) -> str:
    """Refusals while saving name a module's nodes as such, never as an automation (audit 4 UX-77)."""
    if builtins.customizes(rule):
        return f"An automation is already called \"{name}\", the name this module spot's customization uses. Rename that automation first."
    return f"There is already an automation called \"{name}\"."


def _gone(rule: Any) -> str:
    return "That module customization no longer exists. Reload the page." if builtins.customizes(rule) else "That automation no longer exists."


def _changed(rule: Any) -> str:
    what = "the module's nodes" if builtins.customizes(rule) else "this automation"
    return f"Someone else changed {what} since you opened it. Reload the page to see their version, then make your changes again."


def save(storage_path: Path, guild_id: int, name: Any, rule: Any, user_id: int, automation_id: int | None = None,
         *, enabled: bool | None = None, bypass_limit: bool = False, limit_exempt: bool = False,
         expected_updated_at: str | None = None) -> dict[str, Any]:
    """Create (no automation_id) or replace one. Validates the rule; raises
    model.RuleError or AutomationError. Permission checks are the caller's
    (utils/automations/access.py), since they need the live server.
    `expected_updated_at` is the updated_at the editor opened: if it has
    changed since, AutomationConflict is raised and nothing is saved.
    `bypass_limit` and `limit_exempt` are for migrations only."""
    name = clean_name(name)
    cleaned = model.validate_rule(rule)
    ensure_tables(storage_path)
    now = _stamp()
    before = get(storage_path, guild_id, automation_id) if automation_id else None
    try:
        automation_id = _save_locked(storage_path, guild_id, name, cleaned, user_id, automation_id, now,
                                     enabled=enabled, bypass_limit=bypass_limit, limit_exempt=limit_exempt, expected_updated_at=expected_updated_at)
    except sqlite3.IntegrityError:
        raise AutomationError(_clash(name, cleaned)) from None
    _drop_index(storage_path)
    if before is None or (before.get("rule") or {}).get("trigger") != cleaned.get("trigger"):
        clear_schedule(storage_path, automation_id)  # a changed schedule counts from now
    declare_missing(storage_path, guild_id, cleaned, user_id)
    return get(storage_path, guild_id, automation_id)


def _save_locked(storage_path: Path, guild_id: int, name: str, cleaned: dict[str, Any], user_id: int, automation_id: int | None, now: str,
                 *, enabled: bool | None, bypass_limit: bool, limit_exempt: bool, expected_updated_at: str | None) -> int:
    """The checks and the write in one locked transaction, so two saves at
    once can't both pass the name and count checks (audit F-109)."""
    with write_transaction(storage_path) as connection:
        clash = connection.execute(
            "SELECT id FROM automations WHERE guild_id = ? AND name = ? COLLATE NOCASE AND id != ? AND builtin = '' AND ? = ''",
            (int(guild_id), name, int(automation_id or 0), socket_for(cleaned)),
        ).fetchone()
        if clash:
            raise AutomationError(_clash(name, cleaned))
        socket = socket_for(cleaned)
        if not (bypass_limit and automation_id is None and not socket):
            _place_checks(connection, guild_id, automation_id, socket)
        _call_checks(connection, guild_id, cleaned)
        if automation_id is None:
            cursor = connection.execute(
                "INSERT INTO automations (guild_id, name, enabled, rule, schema_version, created_by, updated_by, limit_exempt, created_at, updated_at, published, builtin)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
                (int(guild_id), name, 1 if enabled is None else int(bool(enabled)), json.dumps(cleaned), model.SCHEMA_VERSION,
                 int(user_id), int(user_id), int(bool(limit_exempt)), now, now, socket),
            )
            automation_id = int(cursor.lastrowid)
        else:
            row = connection.execute("SELECT id, rule, updated_at, draft_updated_at, published FROM automations WHERE id = ? AND guild_id = ?",
                                     (int(automation_id), int(guild_id))).fetchone()
            if row is None:
                raise AutomationError(_gone(cleaned))
            if enabled is None and not row["published"]:
                enabled = True  # a draft's first publish switches it on, as publishing a new one does (audit 3 UX-59)
            version = max(row["updated_at"], row["draft_updated_at"] or "")
            # Only the whole version counts: a draft saved since by someone else
            # makes it newer, so publishing over it is refused (audit 3 F-118).
            if expected_updated_at is not None and str(expected_updated_at) != version:
                raise AutomationConflict(_changed(cleaned))
            now = _stamp(version)
            if _behavior(row["rule"]) != _behavior(cleaned):
                # Runs waiting on the old steps don't go on with them (audit F-82).
                connection.execute("DELETE FROM automation_pending WHERE automation_id = ?", (int(automation_id),))
            # Saving again is how a paused automation is fixed, so it clears the pause.
            connection.execute(
                "UPDATE automations SET name = ?, rule = ?, schema_version = ?, updated_by = ?, updated_at = ?, paused_reason = '', draft_rule = '', draft_updated_at = '', draft_name = '', published = 1"
                + (", enabled = ?" if enabled is not None else "") + " WHERE id = ?",
                (name, json.dumps(cleaned), model.SCHEMA_VERSION, int(user_id), now, *((int(bool(enabled)),) if enabled is not None else ()), int(automation_id)),
            )
    return int(automation_id)


def _behavior(rule: Any) -> str:
    """A rule without its drawing (node positions, collapsed nodes), so moving
    nodes around doesn't count as a change to what it does (audit 3 F-126)."""
    if isinstance(rule, str):
        try:
            rule = json.loads(rule)
        except ValueError:
            return rule
    if isinstance(rule, dict):
        rule = {k: v for k, v in rule.items() if k not in ("layout", "collapsed")}
    return json.dumps(rule, sort_keys=True)


MAX_DRAFT_BYTES = 200_000


def save_draft(storage_path: Path, guild_id: int, name: Any, rule: Any, user_id: int, automation_id: int | None = None,
               *, expected_version: str | None = None) -> dict[str, Any]:
    """Keep what the editor has, finished or not, without changing what runs.
    A new automation is made switched off and unpublished. The draft is kept as
    sent (only its size is capped) so nothing typed is lost; it is checked when
    it is shown and when it is published. Whoever saves a draft doesn't become
    the person the automation runs as: only publishing does that."""
    from utils.automations import graph

    name = clean_name(name)
    if not isinstance(rule, dict):
        raise model.RuleError("What was sent must be a JSON object.")
    check_shape(rule)
    draft = graph.ensure_v2(rule)
    trigger = draft.get("trigger") if isinstance(draft.get("trigger"), dict) else {}
    trigger_type = trigger.get("type")
    if not isinstance(trigger_type, str) or trigger_type not in model.TRIGGERS:
        # the editor always has an event; one without (or unknown here) broke every automations page (audit 5, F-198, F-255)
        raise model.RuleError("Pick the event that starts it first (this one has no event the bot knows).", where="trigger")
    text = json.dumps(draft)
    if len(text) > MAX_DRAFT_BYTES:
        raise AutomationError("This draft is too big to keep.")
    cleaned, _problems = graph.check(draft)
    ensure_tables(storage_path)
    now = _stamp()
    try:
        with write_transaction(storage_path) as connection:
            clash = connection.execute("SELECT id FROM automations WHERE guild_id = ? AND name = ? COLLATE NOCASE AND id != ? AND builtin = '' AND ? = ''",
                                       (int(guild_id), name, int(automation_id or 0), socket_for(draft))).fetchone()
            if clash:
                raise AutomationError(_clash(name, draft))
            _place_checks(connection, guild_id, automation_id, socket_for(draft))
            if automation_id is None:
                cursor = connection.execute(
                    "INSERT INTO automations (guild_id, name, enabled, rule, schema_version, created_by, updated_by, created_at, updated_at,"
                    " draft_rule, draft_updated_at, published, builtin) VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                    (int(guild_id), name, json.dumps(cleaned), model.SCHEMA_VERSION, int(user_id), int(user_id), now, now, text, now, socket_for(draft)))
                automation_id = int(cursor.lastrowid)
            else:
                row = connection.execute("SELECT updated_at, draft_updated_at, published FROM automations WHERE id = ? AND guild_id = ?",
                                         (int(automation_id), int(guild_id))).fetchone()
                if row is None:
                    raise AutomationError(_gone(draft))
                version = max(row["updated_at"], row["draft_updated_at"] or "")
                if expected_version is not None and str(expected_version) != version:
                    raise AutomationConflict(_changed(draft))
                now = _stamp(version)
                if row["published"]:  # what runs keeps its name until the draft is published
                    connection.execute("UPDATE automations SET draft_name = ?, draft_rule = ?, draft_updated_at = ? WHERE id = ?",
                                       (name, text, now, int(automation_id)))
                else:  # never published: the draft is all there is
                    connection.execute("UPDATE automations SET name = ?, rule = ?, draft_rule = ?, draft_updated_at = ? WHERE id = ?",
                                       (name, json.dumps(cleaned), text, now, int(automation_id)))
    except sqlite3.IntegrityError:
        raise AutomationError(_clash(name, draft)) from None
    _drop_index(storage_path)
    return get(storage_path, guild_id, automation_id)


def check_shape(rule: dict[str, Any]) -> None:
    """The parts a draft is read by: the trigger an object, the nodes a list (audit 4 F-179)."""
    if rule.get("trigger") is not None and not isinstance(rule["trigger"], dict):
        raise model.RuleError("The trigger must be a JSON object.", where="trigger")
    if rule.get("nodes") is not None and not isinstance(rule["nodes"], list):
        raise model.RuleError("The blocks must be a list.")


def check_draft(rule: Any) -> None:
    """What save_draft() refuses before it writes anything, for checking
    several spots before storing any (audit 4 F-157)."""
    from utils.automations import graph

    if not isinstance(rule, dict):
        raise model.RuleError("What was sent must be a JSON object.")
    check_shape(rule)
    draft = graph.ensure_v2(rule)
    if len(json.dumps(draft)) > MAX_DRAFT_BYTES:
        raise AutomationError("This draft is too big to keep.")
    graph.check(draft)


def discard_draft(storage_path: Path, guild_id: int, automation_id: int, *, expected_version: str | None = None) -> dict[str, Any] | None:
    """Forget the draft and go back to the published version. With
    `expected_version`, a draft saved since by someone else is kept (audit 3 F-119)."""
    entry = get(storage_path, guild_id, automation_id)
    if entry is None:
        return None
    if not entry["published"]:
        raise AutomationError("This automation was never published, so there is nothing to go back to. Delete it instead.")
    with write_transaction(storage_path) as connection:
        row = connection.execute("SELECT updated_at, draft_updated_at FROM automations WHERE id = ? AND guild_id = ?",
                                 (int(automation_id), int(guild_id))).fetchone()
        if row is None:
            return None
        if expected_version is not None and str(expected_version) != max(row["updated_at"], row["draft_updated_at"] or ""):
            raise AutomationConflict("Someone else saved a newer draft since you opened this. Reload the page to see it before you throw it away.")
        connection.execute("UPDATE automations SET draft_rule = '', draft_updated_at = '', draft_name = '' WHERE id = ?", (int(automation_id),))
    return get(storage_path, guild_id, automation_id)


def unfinished(entry: dict[str, Any]) -> str | None:
    """Why this automation can't be switched on (never published, or its rule
    has an error), or None."""
    from utils.automations import graph

    if not entry.get("published", True):
        return "It is still a draft. Publish it on the website first (it has to be finished for that)."
    try:
        _cleaned, problems = graph.check(entry["rule"])
    except model.RuleError as exc:
        return str(exc)
    # Publishing refuses a rule over the weight cap, so a published one over it came
    # from the version 2 migration and kept running: switching it back on after a
    # pause is allowed, and the editor still asks for it to be lighter (audit 3 F-127).
    errors = [p for p in problems if p["level"] == "error" and p.get("field") != "weight"]
    return f"It isn't finished: {errors[0]['message']}" if errors else None


VARIABLE_NODES = ("set_variable", "change_variable", "variable", "get_variable")
_MATH_PART = re.compile(r"\{math:([^{}]{0,500})\}")
_MATH_NAME = re.compile(r"(?<![a-z0-9_.])(member\.var|var)\.([a-z0-9_]+)", re.IGNORECASE)


def _math_variables(text: str) -> list[tuple[str, str]]:
    """(name, scope) of the stored variables read inside {math:...} sums, which
    name them without braces: {math:var.x + member.var.y} (audit 4 F-166)."""
    return [(found.group(2), "member" if found.group(1).lower() == "member.var" else "server")
            for part in _MATH_PART.finditer(text) for found in _MATH_NAME.finditer(part.group(1))]


def _rule_text(rule: dict[str, Any]) -> str:
    """The rule as text for finding {var.x} in it, sticky notes left out: a note
    that mentions a variable doesn't use it (audit 4 F-184)."""
    nodes = rule.get("nodes") if isinstance(rule, dict) else None
    if isinstance(nodes, list):
        rule = {**rule, "nodes": [n for n in nodes if not (isinstance(n, dict) and n.get("type") == "comment")]}
    return json.dumps(rule)


def variable_uses(rule: dict[str, Any]) -> dict[str, str]:
    """Global and per-member variables a rule uses: name -> scope (server or member)."""
    found: dict[str, str] = {}
    for node in [*model.blocks(rule), *model.reporters(rule)]:
        options = node.get("options") or {}
        if node.get("type") in VARIABLE_NODES and isinstance(options.get("name"), str) and options["name"] and options.get("scope", "server") in ("server", "member"):
            found.setdefault(options["name"], options.get("scope", "server"))
    text = _rule_text(rule)
    for prefix, scope in (("{member.var.", "member"), ("{var.", "server")):
        start = 0
        while (at := text.find(prefix, start)) != -1:
            end = text.find("}", at)
            if end != -1 and model._NAME.match(text[at + len(prefix):end]):
                found.setdefault(text[at + len(prefix):end], scope)
            start = at + 1
    for name, scope in _math_variables(text):
        if model._NAME.match(name):
            found.setdefault(name, scope)
    return found


def variable_names(rule: dict[str, Any]) -> set[str]:
    """Variables a rule reads or writes (any scope)."""
    names = set()
    for node in [*model.blocks(rule), *model.reporters(rule)]:
        if node.get("type") in VARIABLE_NODES and isinstance((node.get("options") or {}).get("name"), str) and node["options"]["name"]:
            names.add(node["options"]["name"])
    text = _rule_text(rule)
    for prefix in ("{var.", "{member.var."):
        start = 0
        while (found := text.find(prefix, start)) != -1:
            end = text.find("}", found)
            if end != -1:
                names.add(text[found + len(prefix):end])
            start = found + 1
    names.update(name for name, _scope in _math_variables(text))
    return names


def set_limit_exempt(storage_path: Path, guild_id: int, automation_id: int, exempt: bool = True) -> None:
    """Only the /autorole migration sets this: saving from Discord or the
    website never changes it, so an edited migrated automation keeps it."""
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        connection.execute("UPDATE automations SET limit_exempt = ? WHERE id = ? AND guild_id = ?", (int(exempt), int(automation_id), int(guild_id)))
    _drop_index(storage_path)


def delete(storage_path: Path, guild_id: int, automation_id: int) -> dict[str, Any] | None:
    """Delete an automation, its log and waits, and the variables only it used."""
    entry = get(storage_path, guild_id, automation_id)
    if entry is None:
        return None
    still_used = set()
    for other in list_for_guild(storage_path, guild_id):
        if other["id"] != entry["id"]:
            still_used |= variable_names(other["rule"])
    kept = {d["name"] for d in variable_defs(storage_path, guild_id) if not d["auto"]}  # declared on the Variables page
    orphans = set(variable_uses(entry["rule"])) - still_used - kept
    with connect(storage_path) as connection:
        connection.execute("DELETE FROM automations WHERE id = ?", (int(automation_id),))
        connection.execute("DELETE FROM automation_runs WHERE automation_id = ?", (int(automation_id),))
        connection.execute("DELETE FROM automation_pending WHERE automation_id = ?", (int(automation_id),))
        connection.execute("DELETE FROM automation_schedule WHERE automation_id = ?", (int(automation_id),))
        connection.execute("DELETE FROM automation_cooldowns WHERE automation_id = ?", (int(automation_id),))
        for name in orphans:
            connection.execute("DELETE FROM automation_vars WHERE guild_id = ? AND name = ?", (int(guild_id), name))
            connection.execute("DELETE FROM automation_var_defs WHERE guild_id = ? AND name = ? AND auto = 1", (int(guild_id), name))
    _drop_index(storage_path)
    return entry


# ---------- Cooldown blocks (kept across restarts) ----------

# ---------- roles given for a while (Add role for); they come off even if the automation is gone ----------

def timed_role(storage_path: Path, guild_id: int, member_id: int, role_id: int) -> dict[str, Any] | None:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        row = connection.execute("SELECT * FROM automation_timed_roles WHERE guild_id = ? AND member_id = ? AND role_id = ?",
                                 (int(guild_id), int(member_id), int(role_id))).fetchone()
    return {**dict(row), "remove_at": _moment(row["remove_at"])} if row else None


def set_timed_role(storage_path: Path, guild_id: int, member_id: int, role_id: int, remove_at: datetime, *, source: str = "automation",
                   automation_id: int = 0) -> None:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        connection.execute("INSERT OR REPLACE INTO automation_timed_roles (guild_id, member_id, role_id, remove_at, source, automation_id) "
                           "VALUES (?, ?, ?, ?, ?, ?)", (int(guild_id), int(member_id), int(role_id), _iso(remove_at), source, int(automation_id or 0)))


def due_timed_roles(storage_path: Path, now: datetime | None = None) -> list[dict[str, Any]]:
    """Roles whose time is up, soonest first (at most 200 a time)."""
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute("SELECT * FROM automation_timed_roles WHERE remove_at <= ? ORDER BY remove_at LIMIT 200",
                                  (_iso(now or datetime.now(timezone.utc)),)).fetchall()
    return [{**dict(row), "remove_at": _moment(row["remove_at"])} for row in rows]


def drop_timed_role(storage_path: Path, guild_id: int, member_id: int, role_id: int) -> bool:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        gone = connection.execute("DELETE FROM automation_timed_roles WHERE guild_id = ? AND member_id = ? AND role_id = ?",
                                  (int(guild_id), int(member_id), int(role_id))).rowcount
    return bool(gone)


_cooldown_writes = 0


def cooldown_until(storage_path: Path, automation_id: int, node_id: str, who: str) -> datetime | None:
    """When a Cooldown block is ready again for this member, channel or server ('0'); None when it is ready."""
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        row = connection.execute("SELECT until FROM automation_cooldowns WHERE automation_id = ? AND node_id = ? AND who = ?",
                                 (int(automation_id), str(node_id), str(who))).fetchone()
    return _moment(row[0]) if row else None


def arm_cooldown(storage_path: Path, automation_id: int, node_id: str, who: str, until: datetime) -> None:
    """Start a Cooldown block's wait; ones that are over are cleared now and then."""
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        connection.execute("INSERT OR REPLACE INTO automation_cooldowns (automation_id, node_id, who, until) VALUES (?, ?, ?, ?)",
                           (int(automation_id), str(node_id), str(who), _iso(until)))
        global _cooldown_writes
        _cooldown_writes += 1
        if _cooldown_writes % 50 == 0:
            connection.execute("DELETE FROM automation_cooldowns WHERE until <= ?", (_iso(datetime.now(timezone.utc)),))


# ---------- stored values ----------

def get_values(storage_path: Path, guild_id: int, member_id: int | None) -> dict[str, dict[str, str]]:
    """{"server": {name: value}, "member": {name: value}} for one server and member."""
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT member_id, name, value FROM automation_vars WHERE guild_id = ? AND member_id IN (0, ?)",
            (int(guild_id), int(member_id or 0)),
        ).fetchall()
    found: dict[str, dict[str, str]] = {"server": {}, "member": {}}
    for row in rows:
        found["member" if row["member_id"] else "server"][row["name"]] = row["value"]
    return found


def set_value(storage_path: Path, guild_id: int, member_id: int | None, name: str, value: str,
              *, present: Any = None) -> None:
    """Store a value. Raises AutomationError past the caps. `present(member_id)`
    says whether someone is still in the server: at the per-member cap, the
    oldest values of members who left make room (audit 3 F-134)."""
    ensure_tables(storage_path)
    member = int(member_id or 0)
    with connect(storage_path) as connection:
        exists = connection.execute("SELECT 1 FROM automation_vars WHERE guild_id = ? AND member_id = ? AND name = ?",
                                    (int(guild_id), member, name)).fetchone()
        if not exists:
            names = {r[0] for r in connection.execute("SELECT DISTINCT name FROM automation_vars WHERE guild_id = ?", (int(guild_id),))}
            if name not in names and len(names) >= MAX_VARIABLE_NAMES:
                raise AutomationError(f"This server already keeps {MAX_VARIABLE_NAMES} different variables.")
            if member and _member_values(connection, guild_id) >= MAX_MEMBER_VALUES:
                if present is not None:
                    _drop_departed_values(connection, guild_id, present)
                if _member_values(connection, guild_id) >= MAX_MEMBER_VALUES:
                    raise AutomationError("This server keeps too many values for members already.")
        connection.execute(
            "INSERT INTO automation_vars (guild_id, member_id, name, value, updated_at) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (guild_id, member_id, name) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (int(guild_id), member, name, str(value)[:200], _iso(datetime.now(timezone.utc))),
        )


def _member_values(connection, guild_id: int) -> int:
    return connection.execute("SELECT COUNT(*) FROM automation_vars WHERE guild_id = ? AND member_id != 0", (int(guild_id),)).fetchone()[0]


def _drop_departed_values(connection, guild_id: int, present: Any, batch: int = 1000) -> None:
    """Forget the oldest per-member values of people no longer in the server,
    up to `batch` of them, so new members get room."""
    rows = connection.execute("SELECT member_id, name FROM automation_vars WHERE guild_id = ? AND member_id != 0 ORDER BY updated_at LIMIT ?",
                              (int(guild_id), batch * 5)).fetchall()
    gone = [(row[0], row[1]) for row in rows if not present(int(row[0]))][:batch]
    connection.executemany("DELETE FROM automation_vars WHERE guild_id = ? AND member_id = ? AND name = ?",
                           [(int(guild_id), member_id, name) for member_id, name in gone])


def _clean_variable(name: Any, scope: Any, kind: Any, default: Any) -> tuple[str, str, str, str]:
    from utils.automations.engine import _typed

    name = str(name or "").strip().lower()
    name = name.replace(" ", "_")
    if not model.VARIABLE_NAME.match(name):
        raise AutomationError("A variable name is up to 32 lowercase letters, digits and _.")
    if scope not in ("server", "member"):
        raise AutomationError("Choose Global (one value for the server) or Per-member.")
    if kind not in model.VARIABLE_KINDS:
        raise AutomationError("Choose number, text or yes/no.")
    default = str(default if default is not None else "")[:200]
    if kind == "number" and default.strip():
        try:
            float(default)
        except ValueError:
            raise AutomationError("The starting value of a number variable must be a number.") from None
    return name, scope, kind, _typed(default, kind) if default.strip() or kind != "text" else default


def variable_defs(storage_path: Path, guild_id: int) -> list[dict[str, Any]]:
    """The server's declared global and per-member variables."""
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute("SELECT name, scope, kind, default_value, auto FROM automation_var_defs WHERE guild_id = ? ORDER BY name",
                                  (int(guild_id),)).fetchall()
    return [{"name": r["name"], "scope": r["scope"], "kind": r["kind"], "default": r["default_value"], "auto": bool(r["auto"])} for r in rows]


def define_variable(storage_path: Path, guild_id: int, name: Any, scope: Any, kind: Any, default: Any, user_id: int,
                    *, auto: bool = False) -> dict[str, Any]:
    """Declare a variable, or change one's type and starting value. Its scope
    can only change while nothing uses it and nothing is stored in it. `auto`
    is for declare_missing: saving it on the Variables page makes it the
    server's own, kept when the automations that used it are deleted."""
    name, scope, kind, default = _clean_variable(name, scope, kind, default)
    existing = {d["name"]: d for d in variable_defs(storage_path, guild_id)}
    if name not in existing and len(existing) >= MAX_VARIABLE_NAMES:
        raise AutomationError(f"A server can have up to {MAX_VARIABLE_NAMES} variables.")
    if name in existing and existing[name]["scope"] != scope:
        users = [a["name"] for a in list_for_guild(storage_path, guild_id)
             if name in variable_uses(a["rule"]) or (a["draft"] and name in variable_uses(a["draft"]))]
        values = next((v for v in list_values(storage_path, guild_id) if v["name"] == name), None)
        if users or (values and (values["value"] is not None or values["members"])):
            raise AutomationError("Reset the variable and take it out of every automation before changing whether it is global or per-member.")
    with connect(storage_path) as connection:
        connection.execute(
            "INSERT INTO automation_var_defs (guild_id, name, scope, kind, default_value, created_by, created_at, auto) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (guild_id, name) DO UPDATE SET scope = excluded.scope, kind = excluded.kind, default_value = excluded.default_value,"
            " auto = MIN(auto, excluded.auto)",
            (int(guild_id), name, scope, kind, default, int(user_id), _iso(datetime.now(timezone.utc)), int(auto)))
    return {"name": name, "scope": scope, "kind": kind, "default": default, "auto": auto}


def declare_missing(storage_path: Path, guild_id: int, rule: dict[str, Any], user_id: int) -> list[str]:
    """Declare the global and per-member variables a published rule uses that
    the server hasn't declared yet (as text, or number for Change), so the
    Variables page lists every one."""
    declared = {d["name"] for d in variable_defs(storage_path, guild_id)}
    counters = {(n.get("options") or {}).get("name") for n in model.blocks(rule) if n.get("type") == "change_variable"}
    added = []
    for name, scope in variable_uses(rule).items():
        if name in declared:
            continue
        try:
            define_variable(storage_path, guild_id, name, scope, "number" if name in counters else "text", "", user_id, auto=True)
        except AutomationError:
            break  # past the cap: still usable, just not listed
        added.append(name)
    return added


def delete_variable(storage_path: Path, guild_id: int, name: str) -> None:
    """Forget a variable and every value kept in it. Refused while an automation uses it."""
    users = [a["name"] for a in list_for_guild(storage_path, guild_id)
             if name in variable_uses(a["rule"]) or (a["draft"] and name in variable_uses(a["draft"]))]
    if users:
        raise AutomationError(f"{', '.join(users[:3])} {'uses' if len(users) == 1 else 'use'} this variable. Take it out of them first.")
    with connect(storage_path) as connection:
        connection.execute("DELETE FROM automation_var_defs WHERE guild_id = ? AND name = ?", (int(guild_id), name))
        connection.execute("DELETE FROM automation_vars WHERE guild_id = ? AND name = ?", (int(guild_id), name))


def reset_variable(storage_path: Path, guild_id: int, name: str) -> int:
    """Clear every value kept in a variable, so it starts again from its starting value."""
    with connect(storage_path) as connection:
        return connection.execute("DELETE FROM automation_vars WHERE guild_id = ? AND name = ?", (int(guild_id), name)).rowcount


def list_variables(storage_path: Path, guild_id: int) -> list[dict[str, Any]]:
    """For the Variables page: declared variables with their current value and
    how many members have one, then names automations use without a declaration."""
    values = {v["name"]: v for v in list_values(storage_path, guild_id)}
    used: dict[str, list[str]] = {}
    scopes: dict[str, str] = {}
    for automation in list_for_guild(storage_path, guild_id):
        for name, scope in variable_uses(automation["draft"] or automation["rule"]).items():
            used.setdefault(name, []).append(automation["name"])
            scopes.setdefault(name, scope)
    out = []
    for definition in variable_defs(storage_path, guild_id):
        kept = values.pop(definition["name"], {})
        out.append({**definition, "declared": True, "value": kept.get("value"), "members": int(kept.get("members") or 0),
                    "used_by": used.pop(definition["name"], [])})
    for name in sorted(set(values) | set(used)):
        kept = values.get(name, {})
        scope = scopes.get(name) or ("member" if kept.get("members") else "server")
        out.append({"name": name, "scope": scope, "kind": "text", "default": "", "declared": False, "value": kept.get("value"),
                    "members": int(kept.get("members") or 0), "used_by": used.get(name, [])})
    return out


def list_values(storage_path: Path, guild_id: int) -> list[dict[str, Any]]:
    """Server-wide values and how many members have each member value, for the website."""
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT name, MAX(CASE WHEN member_id = 0 THEN value END) AS value, SUM(member_id != 0) AS members"
            " FROM automation_vars WHERE guild_id = ? GROUP BY name ORDER BY name", (int(guild_id),)).fetchall()
    return [dict(row) for row in rows]


# ---------- schedules ----------

def _moment(text: str) -> datetime | None:
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc) if text else None
    except ValueError:
        return None


def schedule_states(storage_path: Path) -> dict[int, dict[str, Any]]:
    """automation id -> {next_at, last_at, done}, for the scheduler."""
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute("SELECT * FROM automation_schedule").fetchall()
    # next_at '' with done 0 is a schedule to work out again (see clear_schedule)
    return {int(r["automation_id"]): {"next_at": _moment(r["next_at"]), "last_at": _moment(r["last_at"]), "done": bool(r["done"]),
                                      "relearn": not r["next_at"] and not r["done"]} for r in rows}


def set_schedule(storage_path: Path, automation_id: int, next_at: datetime | None, last_at: datetime | None = None) -> None:
    """Keep when an automation runs next (None: a one-off that is done)."""
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        connection.execute(
            "INSERT INTO automation_schedule (automation_id, next_at, last_at, done) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (automation_id) DO UPDATE SET next_at = excluded.next_at, done = excluded.done,"
            " last_at = CASE WHEN excluded.last_at = '' THEN last_at ELSE excluded.last_at END",
            (int(automation_id), _iso(next_at) if next_at else "", _iso(last_at) if last_at else "", int(next_at is None)))


def clear_schedule(storage_path: Path, automation_id: int) -> None:
    """Have the scheduler work out the next run again, from now. When it last
    ran is kept, so switching it off and on in the minute it ran doesn't run it
    twice (audit 3 F-142)."""
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        connection.execute("UPDATE automation_schedule SET next_at = '', done = 0 WHERE automation_id = ?", (int(automation_id),))


# ---------- waits ----------

def add_pending(storage_path: Path, automation: dict[str, Any], run_at: datetime, steps: list[dict[str, Any]], event: dict[str, Any]) -> int:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        count = connection.execute("SELECT COUNT(*) FROM automation_pending WHERE guild_id = ?", (int(automation["guild_id"]),)).fetchone()[0]
        if count >= MAX_PENDING_PER_GUILD:
            raise AutomationError(f"This server already has {MAX_PENDING_PER_GUILD} runs waiting."
                                  if builtins.customizes(automation) else f"This server already has {MAX_PENDING_PER_GUILD} automation runs waiting.")
        cursor = connection.execute(
            "INSERT INTO automation_pending (automation_id, guild_id, run_at, steps, event) VALUES (?, ?, ?, ?, ?)",
            (int(automation["id"]), int(automation["guild_id"]), _iso(run_at), json.dumps(steps), json.dumps(event, default=str)),
        )
    return int(cursor.lastrowid)


def due_pending(storage_path: Path, now: datetime | None = None) -> list[dict[str, Any]]:
    """Waits that are over, oldest first, still in the table: the caller
    removes each one (drop_pending) as it hands it on, so a failure part way
    through loses nothing that wasn't handed on yet (audit F-106)."""
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute("SELECT * FROM automation_pending WHERE run_at <= ? ORDER BY run_at LIMIT 200",
                                  (_iso(now or datetime.now(timezone.utc)),)).fetchall()
    due, broken = [], []
    for row in rows:
        entry = dict(row)
        try:
            entry["steps"], entry["event"] = json.loads(entry["steps"]), json.loads(entry["event"])
        except ValueError:
            broken.append(entry["id"])
            continue
        due.append(entry)
    for pending_id in broken:
        drop_pending(storage_path, pending_id)
    return due


def drop_pending(storage_path: Path, pending_id: int) -> bool:
    """Remove one wait. False when it was already gone (someone else took it)."""
    with connect(storage_path) as connection:
        return connection.execute("DELETE FROM automation_pending WHERE id = ?", (int(pending_id),)).rowcount > 0


def take_due(storage_path: Path, now: datetime | None = None) -> list[dict[str, Any]]:
    """Waits that are over, removed from the table as they are handed out."""
    return [entry for entry in due_pending(storage_path, now) if drop_pending(storage_path, entry["id"])]


def pending_count(storage_path: Path, guild_id: int) -> dict[int, int]:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute("SELECT automation_id, COUNT(*) FROM automation_pending WHERE guild_id = ? GROUP BY automation_id", (int(guild_id),)).fetchall()
    return {int(r[0]): int(r[1]) for r in rows}


def set_enabled(storage_path: Path, guild_id: int, automation_id: int, enabled: bool) -> dict[str, Any] | None:
    """Switch on or off. Switching on also clears a pause. Raises
    AutomationError when it can't be switched on (see unfinished)."""
    ensure_tables(storage_path)
    if enabled:
        entry = get(storage_path, guild_id, automation_id)
        reason = unfinished(entry) if entry else None
        if reason:
            raise AutomationError(reason)
        clear_schedule(storage_path, automation_id)  # switched back on: runs missed while off don't count
    with connect(storage_path) as connection:
        cursor = connection.execute(
            "UPDATE automations SET enabled = ?" + (", paused_reason = ''" if enabled else "") + " WHERE id = ? AND guild_id = ?",
            (int(bool(enabled)), int(automation_id), int(guild_id)),
        )
    _drop_index(storage_path)
    return get(storage_path, guild_id, automation_id) if cursor.rowcount else None


def pause(storage_path: Path, automation_id: int, reason: str) -> None:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        connection.execute("UPDATE automations SET paused_reason = ? WHERE id = ?", (reason[:300] or "Paused", int(automation_id)))
    _drop_index(storage_path)


def log_run(storage_path: Path, automation: dict[str, Any], status: str, trigger: str, detail: dict[str, Any],
            now: datetime | None = None) -> None:
    """Add a run to the log and keep only the newest ones."""
    ensure_tables(storage_path)
    usage_counts.bump(storage_path, automation.get("guild_id"), "node_customizing" if automation.get("builtin") else "automations",
                      f"run_{status}")
    keep = model.LIMITS["log_per_automation"]
    with connect(storage_path) as connection:
        cursor = connection.execute(
            "INSERT INTO automation_runs (automation_id, guild_id, at, status, trigger, detail) VALUES (?, ?, ?, ?, ?, ?)",
            (int(automation["id"]), int(automation["guild_id"]), _iso(now or datetime.now(timezone.utc)), status, trigger[:300],
             json.dumps(detail)[:20000]),
        )
        if cursor.lastrowid % 20 == 0 or keep < 20:  # trimming every run would be wasted work
            connection.execute(
                "DELETE FROM automation_runs WHERE automation_id = ? AND id NOT IN"
                " (SELECT id FROM automation_runs WHERE automation_id = ? ORDER BY id DESC LIMIT ?)",
                (int(automation["id"]), int(automation["id"]), keep),
            )


def runs(storage_path: Path, guild_id: int, automation_id: int, limit: int = 100) -> list[dict[str, Any]]:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT * FROM automation_runs WHERE automation_id = ? AND guild_id = ? ORDER BY id DESC LIMIT ?",
            (int(automation_id), int(guild_id), min(int(limit), model.LIMITS["log_per_automation"])),
        ).fetchall()
    result = []
    for row in rows:
        entry = dict(row)
        try:
            entry["detail"] = json.loads(entry["detail"])
        except ValueError:
            entry["detail"] = {}
        result.append(entry)
    return result


def run_stats(storage_path: Path, guild_id: int, now: datetime | None = None) -> dict[int, dict[str, Any]]:
    """automation ID -> {"last": time of the last run, "today": runs in the last 24 hours, "failed": failures among them}."""
    ensure_tables(storage_path)
    since = _iso((now or datetime.now(timezone.utc)) - timedelta(days=1))
    with connect(storage_path) as connection:
        rows = connection.execute(
            "SELECT automation_id, MAX(at) AS last, SUM(at >= ?) AS today, SUM(at >= ? AND status = 'failed') AS failed"
            " FROM automation_runs WHERE guild_id = ? GROUP BY automation_id",
            (since, since, int(guild_id)),
        ).fetchall()
    return {int(row["automation_id"]): {"last": row["last"], "today": int(row["today"] or 0), "failed": int(row["failed"] or 0)} for row in rows}


# ---------- one-off migrations ----------

def migration_done(storage_path: Path, guild_id: int, key: str) -> dict[str, Any] | None:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        row = connection.execute("SELECT * FROM automation_migrations WHERE guild_id = ? AND key = ?", (int(guild_id), key)).fetchone()
    if row is None:
        return None
    entry = dict(row)
    entry["created_ids"], entry["detail"] = json.loads(entry["created_ids"]), json.loads(entry["detail"])
    return entry


def mark_migration(storage_path: Path, guild_id: int, key: str, created_ids: list[int], detail: dict[str, Any]) -> None:
    ensure_tables(storage_path)
    with connect(storage_path) as connection:
        connection.execute("INSERT OR IGNORE INTO automation_migrations (guild_id, key, created_ids, detail, at) VALUES (?, ?, ?, ?, ?)",
                           (int(guild_id), key, json.dumps(created_ids), json.dumps(detail), _iso(datetime.now(timezone.utc))))

