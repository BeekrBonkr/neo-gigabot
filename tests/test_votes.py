"""Phase 2a of the premium plan: votes from the bot lists are kept once each."""

from __future__ import annotations

import pytest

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
    ("dbl", USER, NOW + 3600, "future"),
    ("dbl", USER, NOW - 40 * 86400, "30 days"),
])
def test_bad_votes_are_refused(storage, site, user, when, message):
    with pytest.raises(votes.VoteError, match=message):
        votes.record(storage, site, user, voted_at=when, now=NOW)


def test_a_bad_server_hint_is_dropped_but_the_vote_kept(storage):
    votes.record(storage, "topgg", USER, server_hint="hello", now=NOW)
    assert votes.overview(storage, now=NOW)["recent"][0]["server_hint"] is None
