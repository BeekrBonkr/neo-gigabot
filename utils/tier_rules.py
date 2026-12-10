"""Tier rules the owner can change from the owner panel (owner's tier controls, step 3, 2026-12-08).

The values in code (utils/tiers.py, utils/votes.py, utils/vote_perks.py, the automation model) are the defaults. The
owner's changes are kept in the bot's own database (`tier_rules`, one row per changed rule) and laid over the code
values at startup and after every change: `apply()` puts every rule back to its default, then sets the changed ones.
"Reset to default" removes the row. The website writes every change to the owner audit log.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Callable

from utils import tiers, vote_perks, votes
from utils.automations import model
from utils.db import connect

LOGGER = logging.getLogger(__name__)
DAY = 86400
SQL = "CREATE TABLE IF NOT EXISTS tier_rules (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER NOT NULL)"
PAID = ("plus", "pro", "ultimate")
PERK_KEYS = ("badge", "freeze", "profile", "early_access", "supporter", "gift")


class RuleError(ValueError):
    pass


class Rule:
    """One rule: its group and label on the page, its kind ("int", "bool", "choice", "tiers", "bonus"), the range or
    choices it allows, and how to read it from and write it into the code."""

    def __init__(self, key: str, group: str, label: str, kind: str, read: Callable[[], Any], write: Callable[[Any], None], *,
                 low: int = 0, high: int = 0, choices: dict[str, str] | None = None, unit: str = "", help: str = "") -> None:
        self.key, self.group, self.label, self.kind = key, group, label, kind
        self.read, self.write = read, write
        self.low, self.high, self.choices, self.unit, self.help = low, high, choices or {}, unit, help
        self.default: Any = None

    def clean(self, raw: Any) -> Any:
        """The value the owner typed, checked, in the shape the rule keeps."""
        if self.kind == "int":
            try:
                value = int(str(raw).replace(",", "").strip())
            except ValueError:
                raise RuleError(f"{self.label} must be a whole number.") from None
            if not self.low <= value <= self.high:
                raise RuleError(f"{self.label} can be from {self.low:,} to {self.high:,}.")
            return value
        if self.kind == "bool":
            return str(raw).strip().lower() in ("1", "true", "on", "yes")
        if self.kind == "choice":
            if str(raw) not in self.choices:
                raise RuleError(f"Pick one of the choices for {self.label}.")
            return str(raw)
        if self.kind == "tiers":
            picked = raw if isinstance(raw, list) else [p for p in str(raw).replace(" ", "").split(",") if p]
            bad = [p for p in picked if p not in self.choices]
            if bad:
                raise RuleError(f"{self.label}: there is no tier called {bad[0]}.")
            return [k for k in self.choices if k in picked]
        if self.kind == "bonus":
            return _bonus_table(raw)
        raise RuleError("Unknown rule.")


def _bonus_table(raw: Any) -> list[list[float]]:
    """The streak bonus table, as "7:5, 14:10, 30:15" (days: percent) or a list of pairs. Kept longest first."""
    pairs = raw if isinstance(raw, list) else [p.split(":") for p in str(raw).replace(" ", "").split(",") if p]
    table = []
    for pair in pairs:
        try:
            days, percent = int(pair[0]), float(pair[1])
        except (ValueError, IndexError, TypeError):
            raise RuleError('Write the bonus table as days:percent pairs, like "7:5, 14:10, 30:15".') from None
        if not 1 <= days <= 3650 or not 0 < percent <= 100:
            raise RuleError("Each bonus needs 1 to 3,650 days and 1 to 100 percent.")
        table.append([days, percent])
    if len({d for d, _ in table}) != len(table):
        raise RuleError("Each number of days can be in the table once.")
    if len(table) > 12:
        raise RuleError("The bonus table can have up to 12 rows.")
    return sorted(table, key=lambda r: -r[0])


def _set(module: Any, name: str) -> Callable[[Any], None]:
    return lambda value: setattr(module, name, value)


def _limit_rule(level: str, key: str) -> Rule:
    label, most = tiers.BOOSTABLE[key]
    if level == "free" and key == "automations":  # Free automations live in the automation model (its own limit)
        read: Callable[[], Any] = lambda: model.LIMITS["automations_per_guild"]
        write: Callable[[Any], None] = lambda v: model.LIMITS.__setitem__("automations_per_guild", v)
    else:
        table = tiers.TIERS[level]
        read = lambda: table[key]  # noqa: E731
        write = lambda v: table.__setitem__(key, v)  # noqa: E731
    return Rule(f"limits.{level}.{key}", "limits", label, "int", read, write, low=0, high=most)


def _member_rule(level: str, key: str) -> Rule:
    table = tiers.MEMBER_TIERS[level]
    label = "Playlists per member" if key == "playlists" else "Songs per playlist"
    return Rule(f"member.{level}.{key}", "member", label, "int", lambda: table[key], lambda v: table.__setitem__(key, v),
                low=1, high=1000 if key == "playlists" else 10000)


def _perk_rule(perk: str) -> Rule:
    label = {"badge": "Streak badge", "freeze": "Streak freezes", "profile": "The bot's own look", "early_access": "Early access",
             "supporter": "Supporter role and list", "gift": "Free month of the highest tier"}[perk]

    def read() -> int:
        return next(d for d, k, _ in votes.PERKS if k == perk)

    def write(days: int) -> None:
        votes.PERKS = tuple((days if k == perk else d, k, text) for d, k, text in votes.PERKS)
        if perk == "freeze":
            votes.FREEZE_FROM = days

    return Rule(f"perks.{perk}", "perks", label, "int", read, write, low=1, high=3650, unit="streak points")


def _rules() -> list[Rule]:
    names = tiers.TIER_NAMES
    found: list[Rule] = []
    for level in tiers.TIER_ORDER:
        for key in tiers.BOOSTABLE:
            if level == "free" or key in tiers.TIERS[level]:
                found.append(_limit_rule(level, key))
    for level in tiers.TIER_ORDER:
        found += [_member_rule(level, "playlists"), _member_rule(level, "songs")]
    found += [
        Rule("plus.votes_per_site", "plus", "Votes needed on each list", "int", lambda: votes.PLUS_VOTES_PER_SITE,
             _set(votes, "PLUS_VOTES_PER_SITE"), low=1, high=50),
        Rule("plus.window_days", "plus", "Counted over the last", "int", lambda: votes.PLUS_WINDOW // DAY,
             lambda v: setattr(votes, "PLUS_WINDOW", v * DAY), low=1, high=60, unit="days"),
        Rule("plus.grace_days", "plus", "Grace after the votes run out", "int", lambda: votes.PLUS_GRACE // DAY,
             lambda v: setattr(votes, "PLUS_GRACE", v * DAY), low=0, high=30, unit="days"),
        Rule("member.plus_vote_days", "member_perks", "Vote days in a week for Plus playlists", "int", lambda: votes.MEMBER_PLUS_VOTE_DAYS,
             _set(votes, "MEMBER_PLUS_VOTE_DAYS"), low=1, high=7, unit="days"),
        Rule("member.pro_streak", "member_perks", "A member's own streak for Pro playlists", "int", lambda: votes.MEMBER_PRO_STREAK,
             _set(votes, "MEMBER_PRO_STREAK"), low=1, high=3650, unit="days"),
        Rule("streak.bonus", "streak", "Streak bonus on limits", "bonus",
             lambda: [[d, round(b * 100, 2)] for d, b in votes.STREAK_BONUS],
             lambda v: setattr(votes, "STREAK_BONUS", tuple((int(d), float(p) / 100) for d, p in v)),
             help='Streak points: percent more on every limit, like "7:5, 14:10". Applies while the server has a paid tier or Plus.'),
        Rule("streak.freezes_per_month", "streak", "Freezes per month", "int", lambda: votes.FREEZES_PER_MONTH,
             _set(votes, "FREEZES_PER_MONTH"), low=0, high=10),
    ]
    found += [_perk_rule(perk) for perk in PERK_KEYS]
    found += [
        Rule("gift.enabled", "gift", "Give the free month", "bool", lambda: vote_perks.GIFT_ENABLED, _set(vote_perks, "GIFT_ENABLED"),
             help="Off: a streak no longer earns new gift months. One already given still starts."),
        Rule("gift.days", "gift", "Length of a gift month", "int", lambda: vote_perks.GIFT_SECONDS // DAY,
             lambda v: setattr(vote_perks, "GIFT_SECONDS", v * DAY), low=1, high=365, unit="days",
             help="Also changes the end of a gift month that is running."),
        Rule("gift.tier", "gift", "Gift tier", "choice", lambda: vote_perks.GIFT_TIER, _set(vote_perks, "GIFT_TIER"),
             choices={k: names[k] for k in PAID}),
        Rule("look.tiers", "look", "Tiers with the bot's own look without a streak", "tiers", lambda: list(votes.LOOK_TIERS),
             lambda v: setattr(votes, "LOOK_TIERS", tuple(v)), choices={k: names[k] for k in PAID}),
        Rule("selling.mode", "selling", "Buying", "choice",
             lambda: "env" if tiers.SELLING is None else ("on" if tiers.SELLING else "off"),
             lambda v: setattr(tiers, "SELLING", None if v == "env" else v == "on"),
             choices={"env": "As PREMIUM_PURCHASE in .env", "on": "On", "off": "Off"},
             help="Off hides every Purchase button in the bot and on the website."),
        Rule("selling.tiers", "selling", "Tiers with a Purchase button", "tiers", lambda: list(tiers.SOLD_TIERS),
             lambda v: setattr(tiers, "SOLD_TIERS", tuple(v)), choices={k: names[k] for k in PAID}),
    ]
    for rule in found:
        rule.default = json.loads(json.dumps(rule.read()))  # the code's value, taken before any change is laid over it
    return found


RULES: dict[str, Rule] = {rule.key: rule for rule in _rules()}
GROUPS = {
    "limits": "Limits per server", "member": "Member playlists", "plus": "Plus from votes", "member_perks": "Member perks",
    "streak": "Streaks", "perks": "Streak perks (streak points needed)", "gift": "Gift month", "look": "The bot's own look",
    "selling": "Selling",
}

_storage: Path | None = None


def _rows(storage_path: Path) -> dict[str, Any]:
    with connect(storage_path) as connection:
        connection.execute(SQL)
        rows = connection.execute("SELECT key, value FROM tier_rules").fetchall()
    found = {}
    for row in rows:
        try:
            found[row["key"]] = json.loads(row["value"])
        except ValueError:
            LOGGER.warning("Tier rule %s has a value that can't be read; using the default", row["key"])
    return found


def apply(storage_path: Path | None = None) -> None:
    """Put every rule back to its code value, then lay the owner's changes over them. A stored value that no longer
    passes its rule's checks is skipped (logged), so a bad row can't break the bot."""
    global _storage
    if storage_path is not None:
        _storage = storage_path
    for rule in RULES.values():
        rule.write(json.loads(json.dumps(rule.default)))
    if _storage is None:
        return
    for key, value in _rows(_storage).items():
        rule = RULES.get(key)
        if rule is None:
            continue
        try:
            rule.write(rule.clean(value))
        except RuleError as exc:
            LOGGER.warning("Tier rule %s was skipped: %s", key, exc)
    tiers.forget()


def set_rule(storage_path: Path, key: str, raw: Any, now: float | None = None) -> dict[str, Any]:
    """Change one rule. A value equal to the default removes the change. Returns the rule's view row and the value
    before, for the audit log."""
    rule = RULES.get(key)
    if rule is None:
        raise RuleError("There is no such rule.")
    value = rule.clean(raw)
    before = rule.read()
    with connect(storage_path) as connection:
        connection.execute(SQL)
        if value == rule.default:
            connection.execute("DELETE FROM tier_rules WHERE key = ?", (key,))
        else:
            connection.execute("INSERT INTO tier_rules (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE "
                               "SET value = excluded.value, updated_at = excluded.updated_at",
                               (key, json.dumps(value), int(now if now is not None else time.time())))
    apply(storage_path)
    return {**_row(rule, _rows(storage_path)), "before": before}


def reset(storage_path: Path, key: str) -> dict[str, Any]:
    rule = RULES.get(key)
    if rule is None:
        raise RuleError("There is no such rule.")
    before = rule.read()
    with connect(storage_path) as connection:
        connection.execute(SQL)
        connection.execute("DELETE FROM tier_rules WHERE key = ?", (key,))
    apply(storage_path)
    return {**_row(rule, _rows(storage_path)), "before": before}


def _row(rule: Rule, changed: dict[str, Any]) -> dict[str, Any]:
    level = rule.key.split(".")[1] if rule.group in ("limits", "member") else ""
    return {"key": rule.key, "group": rule.group, "label": rule.label, "kind": rule.kind, "value": rule.read(), "default": rule.default,
            "changed": rule.key in changed, "low": rule.low, "high": rule.high, "choices": rule.choices, "unit": rule.unit,
            "help": rule.help, "tier": level, "tier_name": tiers.TIER_NAMES.get(level, "")}


def view(storage_path: Path) -> dict[str, Any]:
    """Every rule with its value and default, for the Tier rules page."""
    changed = _rows(storage_path)
    return {"groups": GROUPS, "rules": [_row(rule, changed) for rule in RULES.values()], "tiers": dict(tiers.TIER_NAMES)}


def public() -> dict[str, Any]:
    """What the website's Tiers and benefits page needs to match the bot: limits per tier, member playlists, the
    streak table and perks, and what is on sale."""
    limits = {level: {key: (model.LIMITS["automations_per_guild"] if level == "free" and key == "automations" else tiers.TIERS[level].get(key))
                      for key in tiers.BOOSTABLE} for level in tiers.TIER_ORDER}
    return {"limits": limits, "member": {k: dict(v) for k, v in tiers.MEMBER_TIERS.items()},
            "bonus": [[d, b] for d, b in votes.STREAK_BONUS], "perks": [[d, k] for d, k, _ in votes.PERKS],
            "plus": {"votes_per_site": votes.PLUS_VOTES_PER_SITE, "window_days": votes.PLUS_WINDOW // DAY},
            "selling": tiers.selling(), "sold": list(tiers.SOLD_TIERS)}
