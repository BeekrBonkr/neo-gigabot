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
