"""Phase 2a of the premium plan: votes from the bot lists are kept once each."""

from __future__ import annotations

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
