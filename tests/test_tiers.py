"""Phase 1 of the premium plan: lowered free limits, read from one table, and
nothing a server already has is taken away."""

from __future__ import annotations

import pytest

from utils import activity_log, forms, playlists, reactionroles, rolemenus, tags, tiers

from tests.test_forms import GUILD, MAKER, answer, make


def test_every_server_is_on_free_with_the_owners_numbers():
    assert tiers.tier(123) == "free"
    assert tiers.FREE == {"tags": 25, "forms": 5, "questions": 15, "responses": 1000, "role_menus": 10, "reaction_roles": 50,
                          "activity_rows": 2000, "playlists": 10, "songs": 100}
    assert all(tiers.limit(key, 123) == value for key, value in tiers.FREE.items())


def test_the_old_module_constants_follow_the_table():
    assert (tags.MAX_TAGS_PER_GUILD, forms.MAX_FORMS_PER_GUILD, forms.MAX_QUESTIONS, forms.MAX_RESPONSES_PER_FORM) == (25, 5, 15, 1000)
    assert (rolemenus.MAX_MENUS_PER_GUILD, reactionroles.MAX_MAPPINGS_PER_GUILD, activity_log.MAX_ROWS_PER_GUILD) == (10, 50, 2000)
    assert (playlists.MAX_PLAYLISTS_PER_USER, playlists.MAX_SONGS_PER_PLAYLIST) == (10, 100)
    assert forms.MAX_DISCORD_QUESTIONS == 25  # Discord's own cap stays, for higher tiers later


def test_a_form_made_under_a_higher_limit_keeps_its_questions(storage, monkeypatch):
    monkeypatch.setitem(tiers.FREE, "questions", 30)
    big = forms.create_form(storage, GUILD, MAKER, title="Old", items=[{"kind": "short", "text": f"q{n}"} for n in range(20)])
    monkeypatch.setitem(tiers.FREE, "questions", 15)
    kept = [dict(item) for item in big["items"]]
    kept[0]["text"] = "edited"
    assert forms.questions(forms.update_form(storage, GUILD, big["id"], items=kept)["items"])[0]["text"] == "edited"  # still editable
    with pytest.raises(forms.FormError, match="up to 20 questions"):                                                 # but can't grow
        forms.update_form(storage, GUILD, big["id"], items=kept + [{"kind": "short", "text": "one more"}])
    with pytest.raises(forms.FormError, match="up to 15 questions"):                                                 # new forms get the new limit
        forms.create_form(storage, GUILD, MAKER, title="New", items=[{"kind": "short", "text": f"q{n}"} for n in range(16)])


def test_a_rotating_form_over_the_limit_drops_one_response_per_new_one(storage, monkeypatch):
    rolling = make(storage, items=[{"kind": "short", "text": "Hi"}], when_full="rotate", multiple=True)
    monkeypatch.setitem(tiers.FREE, "responses", 5)
    for user in range(200, 205):
        answer(storage, rolling, user)
    monkeypatch.setitem(tiers.FREE, "responses", 2)  # the limit drops under what the form holds
    answer(storage, rolling, 300)
    assert forms.count_responses(storage, rolling["id"]) == 5  # one in, one out: nothing else is deleted


def test_limit_messages_say_how_many_of_how_many(storage):
    for n in range(tags.MAX_TAGS_PER_GUILD):
        tags.set_tag(storage, GUILD, f"t{n}", "x", MAKER)
    with pytest.raises(tags.TagError, match="25 of 25 tags"):
        tags.set_tag(storage, GUILD, "extra", "x", MAKER)


@pytest.fixture
def no_boosts():
    tiers._boosts.clear()
    yield
    tiers._boosts.clear()


def test_the_owner_can_boost_one_server(storage, no_boosts):
    view = tiers.set_boost(storage, 77, multiplier=2, overrides={"tags": "400", "forms": ""}, note="friend")
    assert tiers.limit("tags", 77) == 400                          # its own value wins
    assert tiers.limit("forms", 77) == 10 and tiers.limit("automations", 77) == 20  # the rest are doubled
    assert tiers.limit("tags", 78) == 25 and tiers.limit("playlists", 77) == 10    # other servers, and playlists, are untouched
    assert {row["key"]: (row["base"], row["value"], row["override"]) for row in view["limits"]}["tags"] == (25, 400, 400)
    tiers.load(storage)                                             # survives a restart
    assert tiers.limit("tags", 77) == 400 and tiers.boost_view(77)["note"] == "friend"
    tiers.set_boost(storage, 77, multiplier=1, overrides={})        # back to normal removes it
    tiers.load(storage)
    assert tiers.limit("tags", 77) == 25 and 77 not in tiers._boosts


def test_a_boost_is_checked_and_capped(storage, no_boosts):
    for bad, match in (({"multiplier": 0.5}, "between"), ({"multiplier": "x"}, "number"), ({"overrides": {"nope": 1}}, "no limit"),
                       ({"overrides": {"forms": "-1"}}, "from 0"), ({"overrides": {"questions": "5000"}}, "from 0 to 100")):
        with pytest.raises(tiers.BoostError, match=match):
            tiers.set_boost(storage, 77, **bad)
    tiers.set_boost(storage, 77, multiplier=50)
    assert tiers.limit("questions", 77) == 100 and tiers.limit("forms", 77) == 250  # never past the hard cap


def test_boosted_limits_reach_the_checks(storage, no_boosts):
    tiers.set_boost(storage, GUILD, overrides={"tags": "2"})
    tags.set_tag(storage, GUILD, "a", "x", MAKER), tags.set_tag(storage, GUILD, "b", "x", MAKER)
    with pytest.raises(tags.TagError, match="2 of 2 tags"):
        tags.set_tag(storage, GUILD, "c", "x", MAKER)
    tiers.set_boost(storage, GUILD, overrides={"questions": "20"})
    forms.create_form(storage, GUILD, MAKER, title="Long", items=[{"kind": "short", "text": f"q{n}"} for n in range(20)])
