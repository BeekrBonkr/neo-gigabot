"""Audit 5, UX, wiki and help text (reviewer prefix UXR): what the bot tells people against what it does.

Plain tests confirm what was checked and found right. A strict xfail asserts the correct behavior and is named
after its finding in reports/ux-wiki.md. Nothing here touches the network or Discord.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from utils import departures, playlists, tiers, vote_perks, votes
from utils.automations import model

ROOT = Path(__file__).resolve().parent.parent
NOW = 1_796_000_000
DAY = 86400
SERVER = 928933760597123072
USER = "193534159212249090"


def _commands() -> set[str]:
    return set(json.loads((ROOT / "utils" / "command_examples.json").read_text(encoding="utf-8")))


def _one_vote_a_day(storage, days: int, now: int) -> None:
    for back in range(days):
        vote_id = votes.record(storage, "topgg", USER, site_vote_id=f"u{back}", voted_at=now - back * DAY, now=now - back * DAY)["id"]
        votes.credit(storage, vote_id, SERVER, now=now - back * DAY)  # credited when it came in (F-250)


# ---------- limit messages ----------

def test_a_free_servers_limit_message_names_plus_with_the_real_numbers(storage):
    tiers.load(storage)
    try:
        for key, noun in tiers.NOUNS.items():
            hint = tiers.vote_hint(key, SERVER)
            assert hint == f" Servers that vote get Plus for free, with {tiers.PLUS[key]:,} {noun}: see `/vote`.", key
        assert "vote" in _commands()
    finally:
        tiers._storage = None
        tiers.forget()


def test_the_free_limits_in_messages_are_the_ones_the_site_prints(storage):
    """The numbers /premium and the wiki print for Free (panel tests tie those pages to these)."""
    assert tiers.FREE == {"tags": 25, "forms": 5, "questions": 15, "responses": 1000, "role_menus": 10, "reaction_roles": 50,
                          "activity_rows": 2000, "playlists": 10, "songs": 100}
    assert model.LIMITS["automations_per_guild"] == 10 and tiers.base_for("free", "automations") == 10
    assert tiers.MEMBER_TIERS == {"free": {"playlists": 10, "songs": 100}, "plus": {"playlists": 25, "songs": 250},
                                  "pro": {"playlists": 50, "songs": 500}, "ultimate": {"playlists": 100, "songs": 1000}}


def test_UXR_14_a_playlist_limit_message_points_at_something_that_exists():
    known = _commands()
    for most in (tiers.MEMBER_TIERS["free"]["playlists"], tiers.MEMBER_TIERS["plus"]["playlists"], tiers.MEMBER_TIERS["pro"]["playlists"]):
        for name in re.findall(r"`/([a-z ]+?):?`", playlists.vote_hint("playlists", most)):
            assert name in known, name


# ---------- voting perks: what the pages promise ----------

def test_a_free_server_with_a_thirty_day_streak_gets_the_bots_own_look_but_no_limit_bonus(storage):
    """What the Benefits module says ("On Free and Plus it takes a 30-day voting streak"); /premium's table says "No" for Free (UXR-9)."""
    now = (NOW // DAY) * DAY + 3600
    _one_vote_a_day(storage, 31, now)
    assert not votes.plus_state(storage, SERVER, now=now)["plus"]            # one list only: never Plus
    assert votes.server_streak(storage, SERVER, now=now)["streak"] >= 30
    assert votes.has_perk(storage, SERVER, "profile", now=now) and not votes.look_by_tier(storage, SERVER, now=now)
    tiers.load(storage)
    try:
        assert tiers.tier(SERVER) == "free" and tiers.bonus(SERVER) == 0.0
    finally:
        tiers._storage = None
        tiers.forget()


def test_the_streak_table_the_site_prints():
    assert votes.STREAK_BONUS == ((100, 0.25), (60, 0.20), (30, 0.15), (14, 0.10), (7, 0.05))
    assert [(days, key) for days, key, _ in votes.PERKS] == [(7, "badge"), (14, "freeze"), (30, "profile"), (60, "early_access"), (100, "supporter"), (365, "gift")]
    assert (votes.PLUS_VOTES_PER_SITE, votes.PLUS_WINDOW, votes.PLUS_GRACE, votes.FREEZE_FROM) == (4, 7 * DAY, 2 * DAY, 14)
    assert vote_perks.GIFT_TIER == "ultimate" and vote_perks.GIFT_SECONDS == 30 * DAY


# ---------- help and the command list ----------

def test_every_public_command_sits_in_a_help_category():
    source = (ROOT / "cogs" / "help.py").read_text(encoding="utf-8")
    block = source.split("CATEGORY_DEFS", 1)[1].split("\n]\n", 1)[0]
    listed = set(re.findall(r'"([a-z0-9]+)"', block))
    roots = {name.split()[0] for name in _commands()}
    # /help is the menu itself; the retired /autorole and /schedule pointers are both left out, one treatment for both (UX-109)
    assert roots - listed == {"help", "autorole", "schedule"}
    assert {"vote", "automation", "sticky", "playlist", "lockchannel", "unlockchannel", "marry", "divorce"} <= listed
    assert not {"lock", "unlock", "stick", "getstickies", "autorole", "schedule"} & listed  # renamed or retired names are gone from help


def test_retired_commands_keep_an_example_that_takes_no_options():
    examples = json.loads((ROOT / "utils" / "command_examples.json").read_text(encoding="utf-8"))
    assert examples["autorole"] == "/autorole" and examples["schedule"] == "/schedule"
    old = {"lock", "unlock", "stick", "stickembed", "stickslow", "stickstop", "stickstart", "stickremove", "getstickies"}
    assert not any(name.startswith(("music playlist", "music resetq")) or name in old for name in examples)


def test_UXR_15_the_retired_schedule_group_is_one_pointer_not_three():
    assert sum(name.startswith("schedule ") for name in _commands()) <= 1


# ---------- house style ----------

def test_UXR_13_replies_use_american_spelling():
    british = re.compile(r'"[^"\n]*\b(Cancelled|cancelling|colour|centre|favourite|behaviour|licence)\b[^"\n]*"')
    found = []
    for path in sorted((ROOT / "cogs").glob("*.py")):
        if path.name == "garden.py":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if british.search(line) and not line.lstrip().startswith("#") and "set_state" not in line and "RESUMABLE" not in line:
                found.append(f"{path.name}:{number}")
    assert not found, found


EM, EN = chr(0x2014), chr(0x2013)


def _dashes() -> list[str]:
    found = []
    for folder in ("cogs", "utils", "utils/automations"):
        for path in sorted((ROOT / folder).glob("*.py")):
            if "garden" in path.name:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if (EM in line or EN in line) and f'or "{EM}"' not in line and f'or "{EN}"' not in line:  # an empty field's mark is not a dash in a sentence
                    found.append(f"{folder}/{path.name}:{number}")
    return found


def test_the_dashes_left_in_replies_are_the_five_from_before_the_range():
    """Nothing added since 345265a uses an em or en dash; the five older ones UXR-13 listed are gone too (audit 5, UX-108)."""
    assert _dashes() == []


def test_UXR_13_no_dash_is_used_as_a_dash_in_what_the_bot_says():
    assert not _dashes()


# ---------- privacy: what is deleted when the bot is removed ----------

def test_a_removed_servers_records_go_after_thirty_days(storage):
    """The opposite of what /privacy says (UXR-1, the panel's test file): settings, cases, tags, automations and logs are deleted."""
    assert departures.GRACE_DAYS == 30
    for table in ("guild_settings", "mod_cases", "warnings", "tags", "automations", "activity_log", "ban_appeals", "role_menus", "reaction_roles"):
        assert table in departures.SETTINGS_DB_TABLES, table


def test_UXR_16_the_departure_sweep_covers_the_tables_added_since():
    swept = set(departures.SETTINGS_DB_TABLES)
    for table in ("vote_channels", "vote_guild_options", "vote_profiles", "plus_notices", "automation_timed_roles", "guild_limit_boosts"):
        assert table in swept, table


def test_UX_110_limit_messages_name_the_next_tier_once_tiers_are_sold(storage, monkeypatch):
    """Audit 5, UX-110: with buying on, Free hears Plus can be bought too, and a server above Free hears the next tier's number."""
    monkeypatch.delenv("WEBSITE_URL", raising=False)  # no website: the Tiers page is named, not linked
    tiers.load(storage)
    try:
        monkeypatch.setenv("PREMIUM_PURCHASE", "1")
        assert "or $1.99 a month" in tiers.vote_hint("tags", SERVER)
        monkeypatch.setattr(tiers, "tier", lambda guild_id: "plus")
        monkeypatch.setattr(tiers, "limit", lambda key, guild_id: tiers.PLUS[key])
        assert tiers.vote_hint("tags", SERVER) == f" Pro gives {tiers.PRO['tags']:,} {tiers.NOUNS['tags']}: see the Tiers page on the website."
        monkeypatch.setenv("PREMIUM_PURCHASE", "0")
        assert tiers.vote_hint("tags", SERVER) == ""
    finally:
        tiers._storage = None
        tiers.forget()


def test_UX_113_plus_is_named_after_where_it_comes_from(storage, monkeypatch):
    """Owner naming (2026-12-08, audit 5 UX-113): Free Plus from votes, Paid Plus bought, Premium Plus both."""
    from utils import entitlements, votes

    tiers.load(storage)
    try:
        voted, bought = {"plus": True}, "plus"
        monkeypatch.setattr(votes, "plus_state", lambda storage, gid: dict(voted))
        monkeypatch.setattr(entitlements, "guild_tier", lambda storage, gid: bought)
        assert tiers.plus_name(SERVER) == "Premium Plus"
        bought = "free"
        assert tiers.plus_name(SERVER) == "Free Plus"
        voted["plus"], bought = False, "plus"
        assert tiers.plus_name(SERVER) == "Paid Plus"
        monkeypatch.setattr(tiers, "tier", lambda gid: "pro")
        assert tiers.tier_label(SERVER) == "Pro"
    finally:
        tiers._storage = None
        tiers.forget()
