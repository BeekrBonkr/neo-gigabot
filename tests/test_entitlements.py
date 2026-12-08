"""Paid tiers from Discord entitlements (utils/entitlements.py, utils/tiers.py)."""

from __future__ import annotations

import time

from utils import entitlements, tiers

PLUS, PRO, ULTIMATE = "1579623221928403056", "1579625067619553430", "1579625280916557904"
GUILD = 1334726326506229770


def _ent(id_, sku, guild=GUILD, **extra):
    return entitlements.from_api({"id": str(id_), "sku_id": sku, "guild_id": str(guild), "type": 4, **extra})


def test_a_bought_tier_raises_limits_and_the_best_tier_wins(storage):
    tiers.load(storage)
    assert tiers.tier(GUILD) == "free"
    assert entitlements.record(storage, _ent(1, PRO)) == GUILD
    tiers.forget(GUILD)
    assert tiers.tier(GUILD) == "pro" and tiers.limit("tags", GUILD) == 150 and tiers.limit("automations", GUILD) == 50
    entitlements.record(storage, _ent(2, ULTIMATE))
    tiers.forget(GUILD)
    assert tiers.tier(GUILD) == "ultimate" and tiers.limit("activity_rows", GUILD) == 100000
    assert entitlements.record(storage, _ent(3, "999")) is None  # not one of our SKUs


def test_ended_and_deleted_entitlements_stop_counting(storage):
    now = time.time()
    entitlements.record(storage, _ent(1, PLUS, ends_at="2020-01-01T00:00:00+00:00"))
    assert entitlements.guild_tier(storage, GUILD, now) == "free"
    entitlements.record(storage, _ent(2, PRO))
    assert entitlements.guild_tier(storage, GUILD, now) == "pro"
    entitlements.record(storage, _ent(2, PRO), deleted=True)
    assert entitlements.guild_tier(storage, GUILD, now) == "free"


def test_a_full_poll_marks_missing_ones_deleted(storage):
    entitlements.record(storage, _ent(1, PRO))
    entitlements.record(storage, _ent(2, PLUS, guild=5))
    changed = entitlements.sync(storage, [_ent(2, PLUS, guild=5), _ent(3, ULTIMATE, guild=6)])
    assert changed == {GUILD, 5, 6}
    assert entitlements.guild_tier(storage, GUILD) == "free" and entitlements.guild_tier(storage, 6) == "ultimate"
    assert [e["id"] for e in entitlements.active(storage, 6)] == [3] and entitlements.active(storage, 6)[0]["test"]


def test_purchase_buttons_only_when_buying_is_on_and_this_bot_sells(monkeypatch):
    from cogs import voting

    monkeypatch.delenv("PREMIUM_PURCHASE", raising=False)
    monkeypatch.delenv("ENTITLEMENT_APP_ID", raising=False)
    assert voting.purchase_sku("plus") is None
    monkeypatch.setenv("PREMIUM_PURCHASE", "1")
    assert voting.purchase_sku("plus") == PLUS
    monkeypatch.setenv("ENTITLEMENT_APP_ID", "1048763611687948421")  # Beta reading the live app's purchases
    assert voting.purchase_sku("plus") is None


def test_a_365_day_gift_is_a_free_month_of_ultimate_that_waits_while_paid(storage):
    from utils import vote_perks

    vote_perks.ensure(storage)
    from utils.db import connect
    with connect(storage) as c:
        c.execute("INSERT INTO vote_gifts (guild_id, run_start, number, tier, months, given_at) VALUES (?, 0, 1, 'ultimate', 1, 0)", (GUILD,))
    now = time.time()
    assert vote_perks.start_gift(storage, GUILD, "ultimate", now) is None  # already pays for Ultimate: the gift waits
    assert vote_perks.start_gift(storage, GUILD, "free", now) == 1
    assert vote_perks.gift_until(storage, GUILD, now) == int(now) + vote_perks.GIFT_SECONDS
    tiers.load(storage)
    assert tiers.tier(GUILD) == "ultimate"
    assert vote_perks.gift_until(storage, GUILD, now + vote_perks.GIFT_SECONDS + 1) is None


def test_a_members_own_subscriptions(storage):
    entitlements.record(storage, entitlements.from_api({"id": "7", "sku_id": PLUS, "guild_id": str(GUILD), "user_id": "42", "type": 1,
                                                       "starts_at": "2026-12-07T23:00:24+00:00"}))
    entitlements.record(storage, entitlements.from_api({"id": "8", "sku_id": PRO, "guild_id": "5", "user_id": "42", "type": 1,
                                                       "starts_at": "2026-01-01T00:00:00+00:00", "ends_at": "2020-01-01T00:00:00+00:00"}))
    subs = entitlements.by_user(storage, 42)
    assert [(s["guild_id"], s["tier"], s["test"]) for s in subs] == [(str(GUILD), "plus", False)]
    assert entitlements.by_user(storage, 43) == []


def test_one_member_two_servers_and_two_buyers_one_server(storage):
    def buy(id_, sku, guild, user):
        entitlements.record(storage, entitlements.from_api({"id": str(id_), "sku_id": sku, "guild_id": str(guild), "user_id": str(user),
                                                           "type": 1, "starts_at": "2026-12-07T00:00:00+00:00"}))
    buy(1, PLUS, 100, 42)
    buy(2, PLUS, 200, 42)          # the same member buys Plus for a second server
    buy(3, PRO, 100, 43)           # someone else buys Pro for the first server
    assert entitlements.guild_tier(storage, 100) == "pro" and entitlements.guild_tier(storage, 200) == "plus"
    assert sorted(s["guild_id"] for s in entitlements.by_user(storage, 42)) == ["100", "200"]
    entitlements.record(storage, {**entitlements.from_api({"id": "3", "sku_id": PRO, "guild_id": "100", "user_id": "43", "type": 1}),
                                  "ends_at": int(time.time()) - 1})  # Pro is canceled and its month ran out
    assert entitlements.guild_tier(storage, 100) == "plus"  # the first buyer's Plus still counts


def test_overlap_notices_and_status(storage):
    def ent(id_, sku, user, guild=100):
        return entitlements.from_api({"id": str(id_), "sku_id": sku, "guild_id": str(guild), "user_id": str(user), "type": 1,
                                      "starts_at": "2026-12-01T00:00:00+00:00"})
    first = ent(1, PRO, 42)
    entitlements.record(storage, first)
    assert entitlements.overlap_notice(storage, first, "Guild") is None  # nothing else there
    double = ent(2, PLUS, 43)
    entitlements.record(storage, double)
    text = entitlements.overlap_notice(storage, double, "Guild")
    assert "already has **Pro**" in text and "refund" in text
    up = ent(3, ULTIMATE, 42)
    entitlements.record(storage, up)
    text = entitlements.overlap_notice(storage, up, "Guild")
    assert "still paying for **Pro**" in text and "Plus" not in text  # the other member's Plus isn't theirs to cancel
    now = 1796684424
    assert entitlements.status({"kind": 1, "starts_at": now, "ends_at": None}, now)["label"] == "Active, renews monthly"
    left = entitlements.status({"kind": 1, "starts_at": now, "ends_at": now + 9 * 86400 + 5}, now)
    assert left == {"state": "canceled", "label": "Canceled: 10 days left", "days_left": 10}
    assert entitlements.status({"kind": 1, "starts_at": now, "ends_at": now + 3600}, now)["label"] == "Canceled: 1 day left"
    assert entitlements.status({"kind": 8, "starts_at": None, "ends_at": None}, now)["state"] == "test"
    assert "still active" in entitlements.left_notice("Guild", "plus")


def test_no_buy_plus_button_on_a_server_that_already_pays(storage, monkeypatch):
    from cogs import voting

    tiers.load(storage)
    monkeypatch.setenv("PREMIUM_PURCHASE", "1")
    monkeypatch.delenv("ENTITLEMENT_APP_ID", raising=False)
    def premium_buttons(view):
        return [c for c in view.children if getattr(c, "style", None) == voting.discord.ButtonStyle.premium]
    assert premium_buttons(voting.link_view(GUILD, remind=False))
    entitlements.record(storage, _ent(1, PRO))
    assert not premium_buttons(voting.link_view(GUILD, remind=False))


def test_pro_and_ultimate_unlock_the_bots_look_without_a_streak(storage):
    from utils import votes

    votes.ensure_table(storage)
    assert not votes.has_perk(storage, GUILD, "profile")  # no streak, Free
    entitlements.record(storage, _ent(1, PLUS))
    assert not votes.has_perk(storage, GUILD, "profile")  # paid Plus still needs the 30-day streak
    entitlements.record(storage, _ent(2, PRO))
    assert votes.look_by_tier(storage, GUILD) and votes.has_perk(storage, GUILD, "profile")
    assert not votes.has_perk(storage, GUILD, "early_access")  # only the look comes with the tier
    entitlements.record(storage, _ent(2, PRO), deleted=True)
    entitlements.record(storage, _ent(3, ULTIMATE))
    assert votes.has_perk(storage, GUILD, "profile")


def test_discords_subscription_says_when_it_was_canceled_and_when_it_renews():
    now = 1796700000
    row = {"kind": 1, "starts_at": now - 86400, "ends_at": None}
    sub = entitlements.from_subscription({"id": "55", "sku_ids": [PLUS], "renewal_sku_ids": None, "entitlement_ids": ["7"], "status": 0,
                                          "canceled_at": None, "current_period_start": "2026-12-07T23:12:30+00:00",
                                          "current_period_end": "2027-01-07T23:12:30+00:00"})
    assert sub["subscription_id"] == "55" and sub["entitlement_ids"] == ["7"] and sub["period_end"] > sub["period_start"]
    assert entitlements.status(row, now, sub)["label"] == "Active, renews monthly"
    assert entitlements.status(row, now, {**sub, "renewal_tier": "pro"})["label"] == "Active, changes to Pro at renewal"
    ending = entitlements.status(row, now, {**sub, "sub_status": 1, "canceled_at": now - 60})
    assert ending["state"] == "canceled" and ending["days_left"] > 0
    running = entitlements.status(row, now, {**sub, "sub_status": 2, "canceled_at": now - 60})  # canceled, paid month not over
    assert running["state"] == "canceled" and running["days_left"] > 0
    assert entitlements.status(row, now, {**sub, "sub_status": 2, "canceled_at": None, "period_end": None})["state"] == "inactive"
    switch = entitlements.from_subscription({"id": "56", "sku_ids": [PLUS], "renewal_sku_ids": [PRO], "status": 0})
    assert switch["renewal_tier"] == "pro"
    assert entitlements.status({"kind": 4}, now, sub)["state"] == "test"


def test_a_members_playlists_follow_the_best_server_they_are_in(storage):
    tiers.load(storage)
    tiers.member_guilds = lambda user_id: [GUILD, 5]
    assert tiers.member_standing(42)["source"] == "free" and tiers.member_limit("playlists", 42) == 10
    entitlements.record(storage, _ent(1, PRO, guild=5))
    tiers.forget()
    found = tiers.member_standing(42)
    assert found == {"tier": "pro", "source": "server", "guild_id": 5}
    assert tiers.member_limit("playlists", 42) == 50 and tiers.member_limit("songs", 42) == 500
    entitlements.record(storage, _ent(2, ULTIMATE))
    tiers.forget()
    assert tiers.member_limit("playlists", 42) == 100 and tiers.member_limit("songs", 42) == 1000
    tiers.member_guilds = lambda user_id: []  # left those servers: back to their own votes
    assert tiers.member_limit("playlists", 42) == 10


def test_the_owner_totals_count_paying_ending_new_and_canceled(storage):
    now = int(time.time())
    for id_, sku, kind, start, end in ((1, PLUS, 1, now - 3 * 86400, None), (2, PRO, 1, now - 40 * 86400, None),
                                       (3, ULTIMATE, 1, now - 86400, now + 20 * 86400), (4, PRO, 4, now, None),
                                       (5, PLUS, 1, now - 60 * 86400, now - 86400)):
        entitlements.record(storage, entitlements.from_api({"id": str(id_), "sku_id": sku, "guild_id": "5", "user_id": "42", "type": kind,
                                                            "starts_at": start, "ends_at": end}))
    rows = entitlements.all_rows(storage)
    assert [r["id"] for r in rows][0] in {"4", "1", "3"} and len(rows) == 5
    for r in rows:
        r["status"] = entitlements.status(r, now)
    t = entitlements.summary(rows, now)
    assert t["paying"] == {"plus": 1, "pro": 1, "ultimate": 0} and t["ending"]["ultimate"] == 1
    assert t["new"] == {7: 2, 30: 2} and t["canceled"] == {7: 1, 30: 1}
    assert entitlements.is_test(next(r for r in rows if r["id"] == "4"))
