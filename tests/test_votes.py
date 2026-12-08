"""Phase 2a of the premium plan: votes from the bot lists are kept once each."""

from __future__ import annotations

import time

import pytest
import discord
from types import SimpleNamespace as NS

from utils import votes

NOW = 1_796_000_000
USER = "193534159212249090"
SERVER = "928933760597123072"


def test_a_vote_is_kept_with_its_list_time_and_server_hint(storage):
    result = votes.record(storage, "topgg", USER, voted_at=NOW - 60, site_vote_id="v1", server_hint=SERVER, now=NOW)
    assert result["recorded"]
    view = votes.overview(storage, now=NOW)
    assert view["total"] == 1 and view["uncredited"] == 1 and view["voters_7d"] == 1
    assert view["recent"][0] == {"id": result["id"], "site": "topgg", "user_id": USER, "voted_at": NOW - 60,
                                 "server_hint": SERVER, "guild_id": None, "source": "webhook"}
    assert view["by_day"][-1]["topgg"] == 1 and len(view["by_day"]) == 14


def test_a_resent_vote_counts_once(storage):
    first = votes.record(storage, "topgg", USER, site_vote_id="same", now=NOW)
    again = votes.record(storage, "topgg", USER, site_vote_id="same", now=NOW + 5)
    assert again == {"recorded": False, "reason": "duplicate", "id": first["id"]}


def test_rank_top_votes_without_an_id_are_told_apart_by_time(storage):
    assert votes.record(storage, "ranktop", USER, voted_at=NOW - 50_000, now=NOW)["recorded"]
    assert not votes.record(storage, "ranktop", USER, voted_at=NOW - 50_000, now=NOW)["recorded"]
    assert votes.record(storage, "ranktop", USER, voted_at=NOW - 5, now=NOW)["recorded"]


def test_a_dbl_webhook_and_the_poll_of_the_same_vote_count_once(storage):
    assert votes.record(storage, "dbl", USER, now=NOW)["recorded"]                                    # webhook: no time, no id
    assert not votes.record(storage, "dbl", USER, voted_at=NOW - 3, source="poll", now=NOW + 600)["recorded"]
    assert votes.record(storage, "dbl", USER, voted_at=NOW + 12 * 3600, source="poll", now=NOW + 12 * 3600)["recorded"]


@pytest.mark.parametrize("site, user, when, message", [
    ("nope", USER, None, "Unknown vote site"),
    ("dbl", "", None, "no voter"),
    ("dbl", "abc", None, "not a Discord ID"),
    ("dbl", "1" * 25, None, "not a Discord ID"),
    ("dbl", USER, NOW + 3600, "future"),
    ("dbl", USER, NOW - 40 * 86400, "30 days"),
])
def test_bad_votes_are_refused(storage, site, user, when, message):
    with pytest.raises(votes.VoteError, match=message):
        votes.record(storage, site, user, voted_at=when, now=NOW)


def test_a_bad_server_hint_is_dropped_but_the_vote_kept(storage):
    votes.record(storage, "topgg", USER, server_hint="hello", now=NOW)
    assert votes.overview(storage, now=NOW)["recent"][0]["server_hint"] is None


# ---------- 2b: crediting votes to servers ----------

OTHER = "1334726326506229770"


def test_a_new_vote_points_first_at_its_link_server_then_the_vote_server(storage):
    votes.set_vote_server(storage, int(USER), int(OTHER), now=NOW)
    hinted = votes.record(storage, "topgg", USER, site_vote_id="a", server_hint=SERVER, now=NOW)["id"]
    plain = votes.record(storage, "ranktop", USER, voted_at=NOW - 5, now=NOW)["id"]
    assert votes.credit_candidates(storage, hinted) == [int(SERVER), int(OTHER)]
    assert votes.credit_candidates(storage, plain) == [int(OTHER)]


def test_setting_a_vote_server_counts_waiting_votes_and_they_never_move(storage):
    first = votes.record(storage, "topgg", USER, site_vote_id="a", now=NOW)["id"]
    votes.record(storage, "ranktop", USER, voted_at=NOW - 5, now=NOW)
    assert votes.uncredited(storage, int(USER)) == 2
    assert votes.set_vote_server(storage, int(USER), int(SERVER), now=NOW) == 2
    assert votes.uncredited(storage, int(USER)) == 0 and votes.credit_candidates(storage, first) == []
    assert votes.set_vote_server(storage, int(USER), int(OTHER), "manual", now=NOW) == 0  # nothing waiting, nothing moved
    assert votes.vote_row(storage, first)["guild_id"] == int(SERVER)
    assert not votes.credit(storage, first, int(OTHER))
    assert votes.vote_server(storage, int(USER))["how"] == "manual"
    assert votes.server_voters(storage, int(SERVER), now=NOW) == [{"user_id": USER, "votes": 2, "last": NOW}]


def test_the_waiting_votes_note_shows_once_per_new_vote(storage):
    votes.record(storage, "topgg", USER, site_vote_id="a", now=NOW)
    assert votes.take_notice(storage, int(USER)) == 1
    assert votes.take_notice(storage, int(USER)) == 0
    votes.record(storage, "topgg", USER, site_vote_id="b", now=NOW)
    assert votes.take_notice(storage, int(USER)) == 2  # tells the total waiting


def test_member_streaks_count_days_in_a_row(storage):
    day = 86400
    base = (NOW // day) * day + 3600
    for n, back in enumerate((0, 1, 2, 4)):
        votes.record(storage, "topgg", USER, site_vote_id=f"s{n}", voted_at=base - back * day, now=base)
    assert votes.member_streak(storage, int(USER), now=base) == 3
    assert votes.member_streak(storage, int(USER), now=base + day) == 3      # yesterday's streak stands today
    assert votes.member_streak(storage, int(USER), now=base + 2 * day) == 0
    status = votes.member_status(storage, int(USER), now=base)
    assert status["streak"] == 3 and status["uncredited"] == 4 and status["vote_server"] is None


def test_top_gg_vote_links_carry_the_server():
    links = votes.vote_links(int(SERVER))
    assert links["topgg"].endswith(f"/vote?server={SERVER}") and "?" not in links["dbl"] and set(links) == set(votes.SITES)


def test_the_bridge_credits_a_new_vote_only_to_a_server_the_member_is_in(storage):
    from tests.test_audit2_bridge import ADMIN, AUTH, GUILD, _run, _world

    cog = _world(storage)
    stranger = "111111111111111111"

    async def body(client):
        hinted = await (await client.post("/v1/votes", headers=AUTH, json={"site": "topgg", "user_id": str(ADMIN), "site_vote_id": "x",
                                                                         "server_hint": str(GUILD)})).json()
        outsider = await (await client.post("/v1/votes", headers=AUTH, json={"site": "topgg", "user_id": stranger, "site_vote_id": "y",
                                                                           "server_hint": str(GUILD)})).json()
        refused = (await client.post(f"/v1/users/{stranger}/votes/server", headers=AUTH, json={"guild_id": str(GUILD)})).status
        status = await (await client.get(f"/v1/users/{ADMIN}/votes", headers=AUTH)).json()
        voters = await (await client.get(f"/v1/guilds/{GUILD}/voters", headers=AUTH)).json()
        return hinted, outsider, refused, status, voters


    async def missing(_uid):
        raise discord.NotFound(NS(status=404, reason="nf"), "no member")

    cog.bot.get_guild(GUILD).fetch_member = missing
    hinted, outsider, refused, status, voters = _run(cog, body)
    assert hinted["recorded"] and hinted["guild_id"] == str(GUILD)
    assert outsider["recorded"] and "guild_id" not in outsider     # not in that server: the vote waits
    assert refused == 400
    assert status["servers"] == [{"id": str(GUILD), "name": "Server"}] and status["uncredited"] == 0 and status["streak"] == 1
    assert voters["voters"][0]["user_id"] == str(ADMIN) and voters["voters"][0]["name"] == f"m{ADMIN}"


# ---------- 2c: Plus from votes ----------

def _votes_for(storage, guild, per_site, at, prefix="p"):
    for site in votes.SITES:
        for n in range(per_site.get(site, 0) if isinstance(per_site, dict) else per_site):
            vote_id = votes.record(storage, site, USER, site_vote_id=f"{prefix}{site}{n}", voted_at=at - n * 60, now=at)["id"]
            votes.credit(storage, vote_id, guild, now=at)


def test_plus_needs_four_votes_on_each_list_in_seven_days(storage):
    _votes_for(storage, int(SERVER), {"topgg": 4, "dbl": 4, "ranktop": 3}, NOW)
    state = votes.plus_state(storage, int(SERVER), now=NOW)
    assert not state["plus"] and state["needed"] == {"topgg": 0, "dbl": 0, "ranktop": 1}
    _votes_for(storage, int(SERVER), {"ranktop": 1}, NOW, prefix="extra")
    state = votes.plus_state(storage, int(SERVER), now=NOW)
    assert state["plus"] and state["qualifies"] and not state["grace"]
    assert state["qualified_until"] == NOW - 3 * 60 + votes.PLUS_WINDOW  # the 4th newest vote turns 7 days old


def test_plus_lasts_two_days_after_the_votes_stop_then_ends(storage):
    _votes_for(storage, int(SERVER), 4, NOW)
    until = votes.plus_state(storage, int(SERVER), now=NOW)["qualified_until"]
    grace = votes.plus_state(storage, int(SERVER), now=until + 3600)
    assert grace["plus"] and grace["grace"] and grace["plus_until"] == until + votes.PLUS_GRACE and grace["needed"]["topgg"] == 4
    assert not votes.plus_state(storage, int(SERVER), now=until + votes.PLUS_GRACE)["plus"]


def test_the_grace_warning_is_due_once_per_grace_period(storage):
    _votes_for(storage, int(SERVER), 4, NOW)
    until = votes.plus_state(storage, int(SERVER), now=NOW)["qualified_until"]
    assert votes.grace_warnings_due(storage, now=NOW) == []
    due = votes.grace_warnings_due(storage, now=until + 60)
    assert [d["guild_id"] for d in due] == [int(SERVER)]
    assert votes.grace_warnings_due(storage, now=until + 120) == []


def test_a_server_with_plus_gets_plus_limits_and_boosts_multiply_them(storage, monkeypatch):
    from utils import tiers

    tiers.load(storage)
    assert tiers.tier(int(SERVER)) == "free" and tiers.limit("tags", int(SERVER)) == 25
    _votes_for(storage, int(SERVER), 4, int(time.time()))
    assert tiers.tier(int(SERVER)) == "free"           # cached for a minute
    tiers.forget(int(SERVER))
    assert tiers.tier(int(SERVER)) == "plus"
    assert tiers.limit("tags", int(SERVER)) == 50 and tiers.limit("automations", int(SERVER)) == 25 and tiers.limit("forms", int(SERVER)) == 10
    tiers.set_boost(storage, int(SERVER), 2)
    assert tiers.limit("tags", int(SERVER)) == 100
    assert tiers.boost_view(int(SERVER))["tier_name"] == "Plus"
    assert tiers.limit("tags", 42) == 25


def test_vote_channels_are_remembered(storage):
    assert votes.vote_channel(storage, int(SERVER)) is None
    votes.set_vote_channel(storage, int(SERVER), 555, now=NOW)
    votes.set_vote_channel(storage, int(SERVER), 666, now=NOW)
    assert votes.vote_channel(storage, int(SERVER)) == 666


def test_the_plus_line_says_what_is_missing():
    from cogs.voting import plus_line

    free = {"plus": False, "grace": False, "needed": {"topgg": 0, "dbl": 2, "ranktop": 1}, "per_site": 4}
    assert "2 more discordbotlist.com votes and 1 more rank.top vote" in plus_line("Giga", free)
    grace = {**free, "plus": True, "grace": True, "plus_until": 123}
    assert plus_line("Giga", grace).startswith("⏳ **Giga loses Plus <t:123:R>**")
    assert "has Plus" in plus_line("Giga", {**free, "plus": True})


# ---------- 2d: streaks, bonus, member perks ----------

DAY = 86400


def _day_votes(storage, guild, days_back, now, sites=("topgg",), user=USER):
    for back in days_back:
        for site in sites:
            vote_id = votes.record(storage, site, user, site_vote_id=f"d{site}{back}{user}", voted_at=now - back * DAY, now=now - back * DAY)["id"]
            if guild:
                votes.credit(storage, vote_id, guild, now=now - back * DAY)  # credited when it came in, as with a vote server set (F-250)


def test_a_server_streak_counts_days_in_a_row_and_all_three_lists_double(storage):
    now = (NOW // DAY) * DAY + 3600
    _day_votes(storage, int(SERVER), range(0, 5), now)
    assert votes.server_streak(storage, int(SERVER), now=now)["streak"] == 5
    _day_votes(storage, int(SERVER), [0], now, sites=("dbl", "ranktop"))
    state = votes.server_streak(storage, int(SERVER), now=now)
    assert state["streak"] == 6 and state["bonus"] == 0
    assert votes.server_streak(storage, int(SERVER), now=now + DAY)["streak"] == 6       # today isn't over yet
    assert votes.server_streak(storage, int(SERVER), now=now + 2 * DAY)["streak"] == 0


def test_from_fourteen_days_one_missed_day_a_month_is_forgiven(storage):
    now = 1_798_761_600 + 20 * DAY + 3600     # 2027-01-21, so the window sits in one month
    _day_votes(storage, int(SERVER), [b for b in range(0, 18) if b not in (2,)], now)
    state = votes.server_streak(storage, int(SERVER), now=now)
    assert state["streak"] == 17 and len(state["frozen_days"]) == 1 and state["freezes_left"] == 0 and state["bonus"] == 0.10
    votes_two_gaps = storage.parent / "two"
    votes_two_gaps.mkdir()
    _day_votes(votes_two_gaps, int(SERVER), [b for b in range(0, 18) if b not in (2, 4)], now)
    assert votes.server_streak(votes_two_gaps, int(SERVER), now=now)["streak"] == 2   # the second gap in a month breaks it
    early = storage.parent / "early"
    early.mkdir()
    _day_votes(early, int(SERVER), [b for b in range(0, 12) if b != 2], now)
    assert votes.server_streak(early, int(SERVER), now=now)["streak"] == 2            # no freeze under 14 days


def test_the_streak_bonus_raises_plus_limits_only(storage):
    from utils import tiers

    tiers.load(storage)
    now = int(time.time())
    _day_votes(storage, int(SERVER), range(0, 8), now)          # an 8-day streak on top.gg alone: no Plus
    assert tiers.bonus(int(SERVER)) == 0 and tiers.limit("tags", int(SERVER)) == 25
    _votes_for(storage, int(SERVER), {"dbl": 4, "ranktop": 4, "topgg": 0}, now)
    tiers.forget()
    assert tiers.tier(int(SERVER)) == "plus" and tiers.bonus(int(SERVER)) == 0.05
    assert tiers.limit("tags", int(SERVER)) == 53                # 50 + 5%, rounded up


def test_member_playlists_grow_with_their_own_votes(storage):
    from utils import playlists, tiers

    tiers.load(storage)
    now = int(time.time())
    assert tiers.member_limit("playlists", int(USER)) == 10
    _day_votes(storage, None, range(0, 5), now)
    assert tiers.member_limit("playlists", int(USER)) == 25 and tiers.member_limit("songs", int(USER)) == 250
    _day_votes(storage, None, range(5, 31), now)
    assert tiers.member_limit("songs", int(USER)) == 500
    assert "raise it to 25" in playlists.vote_hint("playlists", 10) and "Pro or Ultimate" in playlists.vote_hint("playlists", 25) and playlists.vote_hint("playlists", 100) == ""


def test_perks_unlock_with_the_streak(storage):
    now = (NOW // DAY) * DAY + 3600
    _day_votes(storage, int(SERVER), range(0, 30), now)
    perks = {p["key"]: p["unlocked"] for p in votes.server_streak(storage, int(SERVER), now=now)["perks"]}
    assert perks == {"badge": True, "freeze": True, "profile": True, "early_access": False, "supporter": False, "gift": False}
    assert votes.has_perk(storage, int(SERVER), "profile", now=now)


# ---------- 2e: thanks, reminders, hints, usage ----------

def test_credited_votes_are_thanked_once(storage):
    vote_id = votes.record(storage, "topgg", USER, site_vote_id="t1", now=NOW)["id"]
    assert votes.take_thanks(storage, int(USER)) == []                      # not counted anywhere yet
    votes.credit(storage, vote_id, int(SERVER), now=NOW)
    assert [t["id"] for t in votes.take_thanks(storage, int(USER))] == [vote_id]
    assert votes.take_thanks(storage, int(USER)) == []
    other = votes.record(storage, "dbl", USER, now=NOW + 60)["id"]
    votes.credit(storage, other, int(SERVER))
    votes.mark_thanked(storage, other)                                      # thanked in the vote channel
    assert votes.take_thanks(storage, int(USER)) == []


def test_reminders_are_opt_in_and_come_once_a_list_reopens(storage):
    votes.record(storage, "topgg", USER, site_vote_id="r1", voted_at=NOW, now=NOW)
    assert votes.reminders_due(storage, now=NOW + 13 * 3600) == []          # not asked for
    with __import__("unittest.mock").mock.patch.object(votes.time, "time", lambda: NOW + 60):
        votes.set_reminder(storage, int(USER), True)
    assert votes.has_reminder(storage, int(USER))
    assert votes.reminders_due(storage, now=NOW + 11 * 3600) == []
    assert votes.reminders_due(storage, now=NOW + 13 * 3600) == [{"user_id": int(USER), "sites": ["topgg"]}]
    assert votes.reminders_due(storage, now=NOW + 14 * 3600) == []          # once per reopening
    votes.set_reminder(storage, int(USER), False)
    assert not votes.has_reminder(storage, int(USER))


def test_limit_messages_say_what_voting_unlocks_on_free_only(storage, monkeypatch):
    from utils import tags, tiers

    monkeypatch.delenv("WEBSITE_URL", raising=False)  # no website: no "Compare the tiers" link on the end
    monkeypatch.delenv("PREMIUM_PURCHASE", raising=False)  # not on sale: buying isn't mentioned (a .env loaded by another test may set it)
    tiers.load(storage)
    assert tiers.vote_hint("tags", int(SERVER)) == " Servers that vote get Plus for free, with 50 tags: see `/vote`."
    assert tiers.vote_hint("activity_rows", 5) != "" and tiers.vote_hint("nope", 5) == ""
    for n in range(25):
        tags.set_tag(storage, int(SERVER), f"t{n}", "x", 1)
    with pytest.raises(tags.TagError, match="25 of 25 tags. Delete one first. Servers that vote get Plus"):
        tags.set_tag(storage, int(SERVER), "one-more", "x", 1)
    usage = {row["key"]: row for row in tiers.usage(int(SERVER))}
    assert usage["tags"]["used"] == 25 and usage["tags"]["limit"] == 25 and usage["tags"]["plus"] == 50 and usage["forms"]["used"] == 0
    _votes_for(storage, int(SERVER), 4, int(time.time()))
    tiers.forget()
    assert tiers.vote_hint("tags", int(SERVER)) == ""


def test_the_voting_module_routes(storage):
    from tests.test_audit2_bridge import ADMIN, AUTH, GUILD, _run, _world

    cog = _world(storage)
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 20

    async def body(client):
        view = await (await client.get(f"/v1/guilds/{GUILD}/voting", headers=AUTH)).json()
        option = await (await client.post(f"/v1/guilds/{GUILD}/voting/options", headers=AUTH, json={"user_id": str(ADMIN), "key": "listed", "value": True})).json()
        bad = (await client.post(f"/v1/guilds/{GUILD}/voting/options", headers=AUTH, json={"user_id": str(ADMIN), "key": "announced", "value": {}})).status
        import base64
        picture = (await client.post(f"/v1/guilds/{GUILD}/voting/profile", headers=AUTH,
                                     json={"user_id": str(ADMIN), "kind": "avatar", "data": base64.b64encode(png).decode()})).status
        supporters = await (await client.get("/v1/supporters", headers=AUTH)).json()
        return view, option, bad, picture, supporters

    view, option, bad, picture, supporters = _run(cog, body)
    assert view["tier"] == "free" and view["streak"]["streak"] == 0 and {u["key"] for u in view["usage"]} >= {"tags", "forms"}
    assert option["listed"] is True and bad == 400
    assert picture == 403                     # no 30-day streak
    assert supporters == {"supporters": []}
