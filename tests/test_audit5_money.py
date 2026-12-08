"""Audit 5, money area (paid tiers, votes, perks). Reviewer prefix MNY.

Tests marked xfail(strict=True) show a finding: they assert the correct
behavior. The plain ones confirm something that works today.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from cogs.premium import Premium
from utils import activity_log, entitlements, tiers, vote_perks, votes
from utils.db import connect

PLUS, PRO, ULTIMATE = "1579623221928403056", "1579625067619553430", "1579625280916557904"
GUILD = 1334726326506229770
BUYER = 193534159212249090
DAY = 86400


def _real(id_, sku, guild=GUILD, user=BUYER, starts=None, ends=None):
    """A real purchase as Discord sends it: type 8 with a start."""
    starts = int(starts if starts is not None else time.time() - 3 * DAY)
    return {"id": int(id_), "guild_id": guild, "user_id": user, "sku_id": int(sku), "kind": 8, "starts_at": starts,
            "ends_at": ends, "deleted": False, "consumed": False}


def _test_grant(id_, sku, guild=GUILD):
    """A developer test grant: type 8, no start, no end, no buyer."""
    return entitlements.from_api({"id": str(id_), "sku_id": sku, "guild_id": str(guild), "type": 8})


def _vote_days(storage, guild, first_day, last_day, sites=("topgg", "dbl", "ranktop"), user=BUYER):
    """One credited vote per list per UTC day, written straight to the table."""
    votes.ensure_table(storage)
    with connect(storage) as connection:
        for day in range(first_day, last_day + 1):
            for site in sites:
                when = day * DAY + 3600
                connection.execute(
                    "INSERT INTO votes (site, site_vote_id, user_id, voted_at, guild_id, credited_at, source, received_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'webhook', ?)", (site, f"{user}:{when}", user, when, guild, when, when))


class _Bot(SimpleNamespace):
    def __init__(self, storage, application_id=111):
        super().__init__(storage_path=storage, application_id=application_id, http_session=None, sent=[], fetched=[])

    def get_guild(self, guild_id):
        return SimpleNamespace(id=guild_id, name="Guild")

    def get_user(self, user_id):
        return None

    async def fetch_user(self, user_id):
        self.fetched.append(user_id)

        async def send(text):
            self.sent.append((user_id, text))
        return SimpleNamespace(send=send)


# ---------- findings ----------

def test_MNY_1_a_365_streak_gives_one_gift_not_one_every_four_days(storage):
    start = 20000
    # 183 days with votes on all three lists: each counts twice, so the streak is 366.
    _vote_days(storage, GUILD, start, start + 182)
    given = []
    for extra in range(0, 13):  # the perk upkeep runs on each of the next 12 days, the server keeps voting on all three
        day = start + 182 + extra
        if extra:
            _vote_days(storage, GUILD, day, day)
        now = day * DAY + 7200
        streak = votes.server_streak(storage, GUILD, now=now)["streak"]
        given += vote_perks.give_gifts(storage, GUILD, streak, now=now)
    assert given == [1]  # one year reached once: one free month


def test_MNY_1_frozen_days_do_not_earn_the_gift_again(storage):
    today = 21000
    assert vote_perks.give_gifts(storage, GUILD, 365, now=today * DAY) == [1]
    # 120 days later the streak used 4 freezes (one a month), so it grew by 116, not 120.
    assert vote_perks.give_gifts(storage, GUILD, 365 + 116, now=(today + 120) * DAY) == []


def test_MNY_2_an_ended_purchase_is_not_marked_removed_by_the_poll(storage):
    now = int(time.time())
    entitlements.record(storage, _real(1, PRO, starts=now - 31 * DAY, ends=now - 3600))  # canceled, ran to the end of its month
    entitlements.sync(storage, [])  # Discord's list (exclude_ended) no longer has it
    row = entitlements.all_rows(storage)[0]
    assert not row["deleted"]
    row["status"] = entitlements.status(row, now)
    assert entitlements.summary([row], now)["canceled"][7] == 1


def test_MNY_3_a_purchase_arriving_during_a_poll_is_kept(storage):
    tiers.load(storage)
    cog = Premium(_Bot(storage))
    entitlements.record(storage, _real(1, PLUS, guild=5))

    async def fetch_active():
        # Discord answered with what it had; the gateway's ENTITLEMENT_CREATE lands before the answer is used.
        answer = [_real(1, PLUS, guild=5)]
        entitlements.record(storage, _real(2, PRO))
        return answer

    cog.fetch_active = fetch_active
    asyncio.run(Premium.poll.coro(cog))
    assert entitlements.guild_tier(storage, GUILD) == "pro"


def test_MNY_4_a_downgrade_keeps_the_activity_log(storage):
    tiers.load(storage)
    now = int(time.time())
    entitlements.record(storage, _real(1, PRO, starts=now - 31 * DAY))
    tiers.forget()
    assert tiers.limit("activity_rows", GUILD) == 25000
    activity_log.ensure_table(storage)
    with connect(storage) as connection:
        connection.executemany("INSERT INTO activity_log (guild_id, title) VALUES (?, ?)", [(GUILD, f"event {n}") for n in range(3000)])
    entitlements.record(storage, _real(1, PRO, starts=now - 31 * DAY, ends=now - 60))  # the subscription ended
    tiers.forget()
    with connect(storage) as connection:
        activity_log._prune(connection, GUILD, 30)
        kept = connection.execute("SELECT COUNT(*) FROM activity_log WHERE guild_id = ?", (GUILD,)).fetchone()[0]
    assert kept == 3000  # the owner's rule: a downgrade deletes nothing


def test_MNY_5_a_failed_read_is_not_cached_as_free(storage, monkeypatch):
    tiers.load(storage)
    entitlements.record(storage, _real(1, ULTIMATE))
    real = entitlements.guild_tier
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(entitlements, "guild_tier", flaky)
    tiers.tier(GUILD)  # the read that fails
    assert tiers.tier(GUILD) == "ultimate"  # the next check, a moment later


# ---------- things that work (coverage) ----------

def test_the_numbers_on_the_premium_page_are_the_bots_limits(storage):
    """panel/premium.py LIMITS at panel 2689b1f, copied here: (key, free, plus, pro, ultimate)."""
    tiers.load(storage)
    page = [("automations", 10, 25, 50, 100), ("tags", 25, 50, 150, 500), ("forms", 5, 10, 25, 50), ("questions", 15, 25, 30, 40),
            ("responses", 1000, 5000, 15000, 50000), ("role_menus", 10, 25, 50, 100), ("reaction_roles", 50, 100, 250, 500),
            ("activity_rows", 2000, 5000, 25000, 100000)]
    for key, *numbers in page:
        assert [tiers.base_for(level, key) for level in tiers.TIER_ORDER] == numbers, key
    members = {"playlists": (10, 25, 50, 100), "songs": (100, 250, 500, 1000)}
    for key, numbers in members.items():
        assert tuple(tiers.MEMBER_TIERS[level][key] for level in tiers.TIER_ORDER) == numbers
    assert votes.STREAK_BONUS == ((100, 0.25), (60, 0.20), (30, 0.15), (14, 0.10), (7, 0.05))
    assert (votes.PLUS_VOTES_PER_SITE, votes.PLUS_WINDOW, votes.PLUS_GRACE) == (4, 7 * DAY, 2 * DAY)
    assert (vote_perks.GIFT_TIER, vote_perks.GIFT_SECONDS) == ("ultimate", 30 * DAY)


def test_only_test_entitlements_can_be_removed(storage):
    cog = Premium(_Bot(storage))
    calls = []

    async def api(method, path, body=None):
        calls.append((method, path))
        return 204, None

    cog._api = api
    entitlements.record(storage, _real(1, PRO))                                    # a real purchase, renewing
    entitlements.record(storage, _real(2, PLUS, ends=int(time.time()) + 5 * DAY))  # a real one, canceled
    entitlements.record(storage, _test_grant(3, ULTIMATE))                         # a developer test grant
    for real_id in (1, 2, 999):
        with pytest.raises(ValueError):
            asyncio.run(cog.remove_test(real_id))
    assert calls == []  # Discord was never asked to delete a real purchase
    tiers.load(storage)
    assert tiers.tier(GUILD) == "ultimate"
    asyncio.run(cog.remove_test(3))
    assert calls == [("DELETE", "/entitlements/3")]
    assert entitlements.guild_tier(storage, GUILD) == "pro" and tiers.tier(GUILD) == "pro"  # the cache was dropped too


def test_a_failed_poll_changes_nothing_and_an_empty_answer_heals_on_the_next(storage):
    cog = Premium(_Bot(storage))
    entitlements.record(storage, _real(1, PRO))

    async def broken():
        raise RuntimeError("Discord answered 503 for the entitlements list")

    cog.fetch_active = broken
    asyncio.run(Premium.poll.coro(cog))
    assert cog.poll_ok is False and entitlements.guild_tier(storage, GUILD) == "pro"

    async def cannot_ask():
        return None

    cog.fetch_active = cannot_ask
    asyncio.run(Premium.poll.coro(cog))
    assert entitlements.guild_tier(storage, GUILD) == "pro"

    async def empty():
        return []

    cog.fetch_active = empty  # a wrong, empty 200 from Discord: the tier is gone until the next poll...
    asyncio.run(Premium.poll.coro(cog))
    assert entitlements.guild_tier(storage, GUILD) == "free"

    async def back():
        return [_real(1, PRO)]

    cog.fetch_active = back   # ...which brings it back
    asyncio.run(Premium.poll.coro(cog))
    assert entitlements.guild_tier(storage, GUILD) == "pro"


def test_beta_never_messages_buyers(storage, monkeypatch):
    """Beta reads the live app's purchases (ENTITLEMENT_APP_ID): no DM on a double buy or when it leaves a server."""
    monkeypatch.setenv("ENTITLEMENT_APP_ID", "1048763611687948421")
    monkeypatch.setenv("ENTITLEMENT_BOT_TOKEN", "x")
    bot = _Bot(storage, application_id=222)
    cog = Premium(bot)
    assert not cog.selling_app_is_us()
    entitlements.record(storage, _real(1, PRO))
    entitlements.record(storage, _real(2, PRO, user=BUYER + 1))
    assert entitlements.overlap_notice(storage, _real(2, PRO, user=BUYER + 1), "Guild")  # there is something to say
    asyncio.run(cog._new_purchase(_real(2, PRO, user=BUYER + 1)))
    asyncio.run(cog.on_guild_remove(SimpleNamespace(id=GUILD, name="Guild")))
    assert bot.fetched == [] and bot.sent == []

    monkeypatch.delenv("ENTITLEMENT_APP_ID")  # the selling app does send them
    live = _Bot(storage, application_id=111)
    seller = Premium(live)
    asyncio.run(seller._new_purchase(_real(2, PRO, user=BUYER + 1)))
    assert [who for who, _ in live.sent] == [BUYER + 1]


def test_no_purchase_button_on_beta(monkeypatch):
    from cogs import voting

    monkeypatch.setenv("PREMIUM_PURCHASE", "1")
    monkeypatch.setenv("ENTITLEMENT_APP_ID", "1048763611687948421")
    assert voting.purchase_sku("plus") is None and voting.purchase_sku("ultimate") is None


def test_a_canceled_subscription_that_discord_calls_inactive_still_counts_to_its_end(storage):
    now = int(time.time())
    row = {**_real(1, PRO, starts=now - 10 * DAY), "tier": "pro"}
    sub = entitlements.from_subscription({"id": "9", "status": 2, "canceled_at": now - DAY, "current_period_start": now - 10 * DAY,
                                          "current_period_end": now + 20 * DAY, "entitlement_ids": ["1"], "sku_ids": [PRO]})
    state = entitlements.status(row, now, sub)
    assert state["state"] == "canceled" and state["days_left"] == 20
    totals = entitlements.summary([{**row, "status": state, "canceled_at": sub["canceled_at"]}], now)
    assert totals["paying"]["pro"] == 0 and totals["ending"]["pro"] == 1 and totals["canceled"][7] == 1
    # Inactive with no end anywhere: not shown as renewing, and not counted as paying.
    bare = entitlements.from_subscription({"id": "9", "status": 2, "entitlement_ids": ["1"], "sku_ids": [PRO]})
    state = entitlements.status(row, now, bare)
    assert state["state"] == "inactive"
    assert entitlements.summary([{**row, "status": state}], now)["paying"]["pro"] == 0
    # The purchase itself still gives the tier until Discord ends or deletes it.
    entitlements.record(storage, _real(1, PRO, starts=now - 10 * DAY))
    assert entitlements.guild_tier(storage, GUILD, now) == "pro"


def test_tests_and_removed_purchases_are_not_revenue(storage):
    now = int(time.time())
    entitlements.record(storage, _test_grant(1, ULTIMATE))
    entitlements.record(storage, entitlements.from_api({"id": "2", "sku_id": PRO, "guild_id": str(GUILD), "type": 4}))
    entitlements.record(storage, _real(3, PLUS), deleted=True)  # refunded
    rows = [{**r, "status": entitlements.status(r, now)} for r in entitlements.all_rows(storage)]
    totals = entitlements.summary(rows, now)
    assert sum(totals["paying"].values()) == 0 and sum(totals["ending"].values()) == 0 and totals["new"][30] == 0


def test_a_purchase_counts_only_for_its_own_server_and_only_while_it_runs(storage):
    now = int(time.time())
    entitlements.record(storage, _real(1, ULTIMATE, guild=5))
    entitlements.record(storage, _real(2, PRO, starts=now + DAY))             # not started yet
    entitlements.record(storage, {**_real(3, PRO), "guild_id": None})          # a user-level purchase: no server
    entitlements.record(storage, {**_real(4, 4242), "guild_id": GUILD})        # another app's SKU
    assert entitlements.guild_tier(storage, GUILD, now) == "free" and entitlements.guild_tier(storage, 5, now) == "ultimate"
    assert entitlements.guild_tier(storage, GUILD, now + 2 * DAY) == "pro"


def test_a_vote_is_credited_once_and_never_moves(storage):
    now = int(time.time())
    first = votes.record(storage, "topgg", BUYER, voted_at=now - 60, site_vote_id="v1", now=now)
    again = votes.record(storage, "topgg", BUYER, voted_at=now - 60, site_vote_id="v1", now=now)  # a replayed webhook
    assert first["recorded"] and not again["recorded"]
    assert votes.set_vote_server(storage, BUYER, GUILD) == 1
    assert votes.set_vote_server(storage, BUYER, 5) == 0            # switching servers moves nothing
    assert votes.credit(storage, first["id"], 5) is False
    assert votes.plus_state(storage, GUILD)["counts"]["topgg"] == 1 and votes.plus_state(storage, 5)["counts"]["topgg"] == 0


def test_plus_window_and_grace_edges(storage):
    now = 20500 * DAY + 5000
    votes.ensure_table(storage)
    with connect(storage) as connection:
        for site in votes.SITES:
            for n in range(4):
                when = now - n * 3600
                connection.execute("INSERT INTO votes (site, site_vote_id, user_id, voted_at, guild_id, received_at) VALUES (?, ?, ?, ?, ?, ?)",
                                   (site, f"{site}{n}", BUYER + n, when, GUILD, when))
    fourth = now - 3 * 3600
    assert votes.plus_state(storage, GUILD, now=fourth + 7 * DAY - 1)["qualifies"]
    edge = votes.plus_state(storage, GUILD, now=fourth + 7 * DAY)
    assert edge["grace"] and edge["plus"] and not edge["qualifies"]
    assert votes.plus_state(storage, GUILD, now=fourth + 9 * DAY - 1)["plus"]
    assert not votes.plus_state(storage, GUILD, now=fourth + 9 * DAY)["plus"]


def test_the_gift_month_is_thirty_days_of_ultimate_and_waits_for_a_paid_ultimate(storage):
    tiers.load(storage)
    now = int(time.time())
    assert vote_perks.give_gifts(storage, GUILD, 365, now=now) == [1]
    assert vote_perks.give_gifts(storage, GUILD, 365, now=now + 600) == []       # the next upkeep round: not again
    assert vote_perks.start_gift(storage, GUILD, "ultimate", now=now) is None    # waits while Ultimate is paid for
    assert vote_perks.start_gift(storage, GUILD, "pro", now=now) == 1            # Pro doesn't hold it back
    assert vote_perks.gift_until(storage, GUILD, now + 30 * DAY - 1) == now + 30 * DAY
    assert vote_perks.gift_until(storage, GUILD, now + 30 * DAY) is None
    tiers.forget()
    assert tiers.tier(GUILD) == "ultimate" and votes.look_by_tier(storage, GUILD)


def test_owner_boosts_refuse_nonsense(storage):
    tiers.load(storage)
    for bad in ("nan", "inf", "-1", 0, 51, "abc"):
        with pytest.raises(tiers.BoostError):
            tiers.set_boost(storage, GUILD, bad)
    with pytest.raises(tiers.BoostError):
        tiers.set_boost(storage, GUILD, 1, {"playlists": 500})   # per member: not boostable
    with pytest.raises(tiers.BoostError):
        tiers.set_boost(storage, GUILD, 1, {"tags": 5001})
    tiers.set_boost(storage, GUILD, 50)
    assert tiers.limit("automations", GUILD) == 200               # capped at the most any server may get
    assert tiers.member_limit("playlists", BUYER) == 10           # a server boost never changes member limits


def test_a_30_day_streak_gives_the_bots_look_on_free_too(storage):
    """MNY-7 (wording only): the Benefits module says "On Free and Plus it takes a 30-day voting streak" and the
    code agrees; the /premium table says "No" for Free."""
    today = int(time.time()) // DAY
    _vote_days(storage, GUILD, today - 30, today, sites=("topgg",))  # one list only: never Plus
    assert not votes.plus_state(storage, GUILD)["plus"]
    assert votes.has_perk(storage, GUILD, "profile") and not votes.look_by_tier(storage, GUILD)


def test_F_250_votes_banked_before_a_server_was_picked_dont_make_an_instant_streak(storage):
    """Audit 5, F-250: a vote credited more than 7 days after it was cast doesn't count toward the streak."""
    now = (int(time.time()) // DAY) * DAY + 3600
    for day in range(40):  # 40 days of votes with no vote server
        votes.record(storage, "topgg", 9, voted_at=now - day * DAY, site_vote_id=f"v{day}", now=now - day * DAY)
    votes.set_vote_server(storage, 9, GUILD, now=now)
    assert votes.server_streak(storage, GUILD, now=now)["streak"] <= 8


def test_F_251_a_purchase_is_found_by_id_and_one_with_no_server_is_not_kept(storage):
    """Audit 5, F-251: remove_test looks the row up by ID (not among the newest 1,000), and a purchase with no server isn't recorded."""
    entitlements.record(storage, _test_grant(7, PRO))
    assert entitlements.get_row(storage, 7)["id"] == "7" and entitlements.get_row(storage, 8) is None
    assert entitlements.record(storage, _real(9, PRO, guild=None)) is None
    assert entitlements.get_row(storage, 9) is None


def test_F_251_a_resent_vote_with_no_id_or_time_counts_once(storage):
    """Audit 5, F-251: the older top.gg format has no vote ID or time; the list's resend minutes later is the same vote."""
    now = int(time.time())
    assert votes.record(storage, "topgg", 9, now=now)["recorded"]
    assert not votes.record(storage, "topgg", 9, now=now + 120)["recorded"]
    assert votes.record(storage, "topgg", 9, now=now + 13 * 3600)["recorded"]  # the next real vote, 12 hours on
