"""Phase 2d of the premium plan: streak perks and vote roles."""

from __future__ import annotations

import pytest

from utils import vote_perks, votes
from tests.test_votes import DAY, NOW, SERVER, USER, _day_votes

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


def test_voter_roles_run_out_twelve_hours_after_the_last_vote(storage):
    votes.record(storage, "topgg", USER, site_vote_id="a", voted_at=NOW, now=NOW)
    vote_perks.grant_voter(storage, int(USER), 5, now=NOW)
    assert vote_perks.expired_voters(storage, now=NOW + 11 * 3600) == []
    votes.record(storage, "dbl", USER, voted_at=NOW + 10 * 3600, now=NOW + 10 * 3600)    # voted again: the clock restarts
    vote_perks.grant_voter(storage, int(USER), 5, now=NOW + 10 * 3600)
    assert vote_perks.expired_voters(storage, now=NOW + 13 * 3600) == []
    assert vote_perks.expired_voters(storage, now=NOW + 23 * 3600) == [{"user_id": int(USER), "guild_id": 5}]
    assert vote_perks.expired_voters(storage, now=NOW + 24 * 3600) == []


def test_custom_pictures_are_kept_checked_and_forgotten(storage):
    vote_perks.save_image(storage, int(SERVER), "avatar", PNG)
    assert vote_perks.image(storage, int(SERVER), "avatar") == PNG
    assert vote_perks.profile(storage, int(SERVER)) == {"avatar": True, "banner": False, "applied": False}
    vote_perks.mark_applied(storage, int(SERVER), True)
    assert vote_perks.profiles(storage) == [int(SERVER)]
    with pytest.raises(vote_perks.PerkError, match="PNG"):
        vote_perks.save_image(storage, int(SERVER), "banner", b"not a picture")
    with pytest.raises(vote_perks.PerkError, match="8 MB"):
        vote_perks.save_image(storage, int(SERVER), "banner", PNG + b"0" * vote_perks.MAX_IMAGE_BYTES)
    vote_perks.save_image(storage, int(SERVER), "avatar", None)
    assert vote_perks.image(storage, int(SERVER), "avatar") is None
    assert vote_perks.profile(storage, int(SERVER))["applied"] is False   # changed: the bot puts the new look on next round


def test_early_access_needs_the_switch_and_a_sixty_day_streak(storage, monkeypatch):
    now = (NOW // DAY) * DAY + 3600
    monkeypatch.setattr(votes.time, "time", lambda: now)
    _day_votes(storage, int(SERVER), range(0, 60), now)
    assert not vote_perks.early_access(storage, int(SERVER))
    vote_perks.set_option(storage, int(SERVER), "early_access", True)
    assert vote_perks.early_access(storage, int(SERVER))
    assert vote_perks.listed_supporters(storage) == []
    vote_perks.set_option(storage, int(SERVER), "listed", True)
    assert vote_perks.listed_supporters(storage) == []       # listed, but no 100-day streak yet


def test_a_year_long_streak_gives_one_gift_per_year(storage):
    assert vote_perks.give_gifts(storage, int(SERVER), 364, now=NOW) == []
    assert vote_perks.give_gifts(storage, int(SERVER), 365, now=NOW) == [1]
    assert vote_perks.give_gifts(storage, int(SERVER), 366, now=NOW + DAY) == []
    assert vote_perks.give_gifts(storage, int(SERVER), 730, now=NOW + 365 * DAY) == [2]
    assert [g["tier"] for g in vote_perks.gifts(storage, int(SERVER))] == ["ultimate", "ultimate"]
