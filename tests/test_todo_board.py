"""Todo board work (2026-12-08): the queued items that touch the bot."""

from __future__ import annotations

from utils import playlists, tiers

SERVER = 928933760597123072


# ---------- item 4: links to the website's Tiers and benefits page ----------

def test_limit_messages_link_to_compare_the_tiers_when_there_is_a_website(storage, monkeypatch):
    monkeypatch.setenv("WEBSITE_URL", "https://bot.example/")
    monkeypatch.delenv("PREMIUM_PURCHASE", raising=False)
    tiers.load(storage)
    try:
        assert tiers.tiers_page() == "https://bot.example/premium"
        free = tiers.vote_hint("tags", SERVER)
        assert free.startswith(" Servers that vote get Plus for free, with") and free.endswith(" Compare the tiers: https://bot.example/premium")
        assert "$1.99" not in free  # buying is only mentioned once it is on sale (UX-110)
        monkeypatch.setenv("PREMIUM_PURCHASE", "1")
        monkeypatch.setattr(tiers, "tier", lambda guild_id: "plus")
        monkeypatch.setattr(tiers, "limit", lambda key, guild_id: tiers.PLUS[key])
        above = tiers.vote_hint("tags", SERVER)
        assert above == f" Pro gives {tiers.PRO['tags']:,} {tiers.NOUNS['tags']}: see https://bot.example/premium"  # the link once, not twice
        monkeypatch.setenv("PREMIUM_PURCHASE", "0")
        assert tiers.vote_hint("tags", SERVER) == " Compare the tiers: https://bot.example/premium"  # comparing is always offered
        assert tiers.vote_hint("nope", SERVER) == "" and tiers.vote_hint("tags", None) == ""
    finally:
        tiers._storage = None


def test_no_website_means_no_tiers_link(monkeypatch):
    monkeypatch.setenv("WEBSITE_URL", "not a url")
    assert tiers.tiers_page() == "" and tiers.compare_line() == ""
    assert "http" not in playlists.vote_hint("playlists", 10) and "see the Tiers page on the website" in playlists.vote_hint("playlists", 25)


def test_playlist_limits_link_to_the_tiers_page(monkeypatch):
    monkeypatch.setenv("WEBSITE_URL", "https://bot.example")
    assert playlists.vote_hint("playlists", 10).endswith("see `/vote`. Compare the tiers: https://bot.example/premium")
    assert playlists.vote_hint("playlists", 25).endswith("see https://bot.example/premium")


def test_vote_has_a_compare_tiers_link_button(storage, monkeypatch):
    from cogs import voting

    tiers.load(storage)
    try:
        monkeypatch.delenv("PREMIUM_PURCHASE", raising=False)
        monkeypatch.setenv("WEBSITE_URL", "https://bot.example")
        links = [c for c in voting.link_view(SERVER, remind=False).children if getattr(c, "url", None) == "https://bot.example/premium"]
        assert len(links) == 1 and links[0].label == "Compare tiers"
        monkeypatch.delenv("WEBSITE_URL")
        assert not [c for c in voting.link_view(SERVER, remind=False).children if "premium" in str(getattr(c, "url", "") or "")]
    finally:
        tiers._storage = None


# ---------- item 6: errors outside commands, one by one, for the owner's Errors page ----------

def _record(name, message, *args, exc=None, **extra):
    import logging
    import sys
    info = None
    if exc is not None:
        try:
            raise exc
        except Exception:  # noqa: BLE001
            info = sys.exc_info()
    record = logging.LogRecord(name, logging.ERROR, __file__, 1, message, args, info)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_each_error_is_kept_with_its_source_server_type_and_trimmed_traceback():
    from utils import error_alerts
    from utils.error_alerts import ErrorAlerts

    handler = ErrorAlerts(clock=lambda: 1000.0)
    handler.emit(_record("listener.on_member_join", "Unhandled error in %s", "on_member_join", exc=KeyError("x"), guild_id=123456789012345678))
    handler.emit(_record("discord.ext.tasks", "Unhandled exception in internal background task %r.", "sweep", exc=RuntimeError("loop")))
    handler.emit(_record("utils.automations.engine", "Automation run failed in guild %s", 928933760597123072, exc=ValueError("bad")))
    handler.emit(_record("cogs.music", "Failed to disconnect after voice channel emptied."))
    handler.emit(_record("cogs.panel_bridge", "Panel bridge request failed: %s %s", "GET", "/v1/x", exc=OSError("y" * 9000)))
    handler.emit(_record("cogs.schedules", "Feed failed"))
    handler.emit(_record("cogs.anything", "Picked", source="music"))
    handler.emit(_record("cogs.x", "a command", alert=False))  # slash command failures stay on the command log only
    handler.emit(_record("utils.content_filter", "refused", urgent=True))  # urgent alerts aren't errors
    batch = handler.take_batch(None)
    entries = batch["entries"]
    assert [e["source"] for e in entries] == ["listener", "task", "automations", "music", "bridge", "other", "music"]
    assert entries[0]["guild_id"] == "123456789012345678" and entries[0]["error"] == "KeyError" and "Traceback" in entries[0]["traceback"]
    assert entries[2]["guild_id"] == "928933760597123072" and entries[3]["guild_id"] == "" and entries[3]["traceback"] == ""
    assert len(entries[4]["traceback"]) <= error_alerts.MAX_TRACEBACK and entries[4]["traceback"].rstrip().endswith("y" * 50)
    assert all(e["ts"] == 1000.0 for e in entries) and [e["seq"] for e in entries] == sorted({e["seq"] for e in entries})
    # the same two-step hand-over as the alerts: a lost batch comes again, an acknowledged one doesn't
    assert len(handler.take_batch(None)["entries"]) == 7
    last = handler.take_batch(None)
    assert handler.take_batch(last["id"])["entries"] == []


def test_waiting_entries_are_capped():
    from utils import error_alerts
    from utils.error_alerts import ErrorAlerts

    handler = ErrorAlerts(clock=lambda: 1.0)
    for n in range(error_alerts.MAX_ENTRIES + 50):
        handler.emit(_record("cogs.x", f"boom {n}"))
    entries = handler.take_batch(None)["entries"]
    assert len(entries) == error_alerts.MAX_ENTRIES and entries[-1]["message"] == f"boom {error_alerts.MAX_ENTRIES + 49}"


# ---------- item 7: what a scheduled restart waits for ----------

def test_commands_count_while_running_and_a_lost_one_stops_counting(monkeypatch):
    from utils import busy
    busy._started.clear()
    busy.command_started(1)
    busy.command_started(2)
    busy.command_finished(1)
    busy.command_finished(99)  # one we never saw start
    assert busy.commands_running() == 1
    later = busy.time.monotonic() + busy.STALE + 1
    monkeypatch.setattr(busy.time, "monotonic", lambda: later)
    assert busy.commands_running() == 0


def test_the_bridge_says_what_is_busy(storage):
    import asyncio
    from types import SimpleNamespace

    from aiohttp.test_utils import TestClient, TestServer

    from cogs.panel_bridge import PanelBridge
    from utils import busy

    playing = SimpleNamespace(guild=SimpleNamespace(id=111111111111111111, name="Loud"), is_playing=lambda: True)
    paused = SimpleNamespace(guild=SimpleNamespace(id=222222222222222222, name="Quiet"), is_playing=lambda: False)
    engine = SimpleNamespace(busy=lambda: 3)
    bot = SimpleNamespace(storage_path=storage, guilds=[], voice_clients=[playing, paused], get_guild=lambda _id: None,
                          get_cog=lambda name: SimpleNamespace(engine=engine) if name == "Automations" else None)
    cog = PanelBridge(bot)
    cog._token = "t" * 40
    busy._started.clear()
    busy.command_started(5)

    async def run():
        async with TestClient(TestServer(cog.build_app())) as client:
            response = await client.get("/v1/busy", headers={"Authorization": "Bearer " + "t" * 40})
            return response.status, await response.json()

    status, body = asyncio.run(run())
    busy._started.clear()
    assert status == 200 and body == {"music": 1, "music_guilds": [{"id": "111111111111111111", "name": "Loud"}], "commands": 1, "automations": 3}


def test_the_automation_engine_counts_events_running_and_queued(storage):
    import asyncio

    from utils.automations.engine import Engine

    engine = Engine(storage, None)
    assert engine.busy() == 0
    engine._queues[1] = asyncio.Queue()
    engine._queues[1].put_nowait("x")
    engine._active = 2
    assert engine.busy() == 3


# ---------- item 8, step 2: one server's tier from the owner panel ----------

DAY = 86400
NOW = 20_000 * DAY + 3600  # a fixed day, 01:00 UTC


def test_an_owner_grant_raises_the_tier_and_says_from_the_developer(storage):
    from utils import owner_tiers
    tiers.load(storage)
    try:
        assert tiers.tier(SERVER) == "free" and tiers.source(SERVER) == "free"
        owner_tiers.grant(storage, SERVER, "pro", note="friend")
        tiers.forget()
        assert tiers.tier(SERVER) == "pro" and tiers.source(SERVER) == "grant"
        assert tiers.tier_label(SERVER) == "Pro (from the developer)"
        assert tiers.limit("tags", SERVER) == tiers.PRO["tags"]
        owner_tiers.revoke(storage, SERVER)
        tiers.forget()
        assert tiers.tier(SERVER) == "free"
        import time
        owner_tiers.grant(storage, SERVER, "plus", until=int(time.time()) + 60)
        assert owner_tiers.granted(storage, SERVER, now=time.time() + 61) is None  # it ends by itself
    finally:
        tiers._storage = None


def test_grants_refuse_bad_tiers_and_past_dates(storage):
    import pytest
    from utils import owner_tiers
    with pytest.raises(owner_tiers.GrantError):
        owner_tiers.grant(storage, SERVER, "free")
    with pytest.raises(owner_tiers.GrantError):
        owner_tiers.grant(storage, SERVER, "pro", until=1, now=NOW)


def test_the_owner_can_set_reset_and_clear_a_streak_and_give_a_freeze(storage):
    from utils import votes
    votes.add_owner_votes(storage, SERVER, "topgg", 1, now=NOW - 2 * DAY)
    votes.add_owner_votes(storage, SERVER, "topgg", 1, now=NOW - DAY)
    assert votes.server_streak(storage, SERVER, now=NOW)["streak"] == 2
    votes.set_streak(storage, SERVER, 40, now=NOW - DAY)
    state = votes.server_streak(storage, SERVER, now=NOW)
    assert state["streak"] == 40 and state["set_by_owner"]["value"] == 40
    votes.add_owner_votes(storage, SERVER, "dbl", 1, now=NOW)
    assert votes.server_streak(storage, SERVER, now=NOW)["streak"] == 41  # votes after the day it was set count on top
    left = votes.server_streak(storage, SERVER, now=NOW)["freezes_left"]
    votes.give_freeze(storage, SERVER, now=NOW)
    assert votes.server_streak(storage, SERVER, now=NOW)["freezes_left"] == left + 1
    votes.set_streak(storage, SERVER, 0, now=NOW)
    assert votes.server_streak(storage, SERVER, now=NOW)["streak"] == 0
    votes.set_streak(storage, SERVER, None)
    assert votes.server_streak(storage, SERVER, now=NOW)["streak"] == 3


def test_owner_votes_count_for_plus_and_can_be_removed(storage):
    from utils import votes
    for site in votes.SITES:
        votes.add_owner_votes(storage, SERVER, site, votes.PLUS_VOTES_PER_SITE, now=NOW)
    assert votes.plus_state(storage, SERVER, now=NOW + 60)["plus"]
    assert votes.server_voters(storage, SERVER, now=NOW + 60) == []  # no member to show
    listed = votes.credited_votes(storage, SERVER)
    assert len(listed) == 3 * votes.PLUS_VOTES_PER_SITE and all(v["source"] == "owner" for v in listed)
    assert votes.remove_votes(storage, [listed[0]["id"]], guild_id=SERVER + 1)["removed"] == 0  # only that server's votes
    assert votes.remove_votes(storage, [listed[0]["id"]], guild_id=SERVER) == {"removed": 1, "guilds": [SERVER]}
    assert not votes.plus_state(storage, SERVER, now=NOW + 60)["qualifies"]


def test_the_owner_can_start_and_end_a_gift_month(storage):
    import pytest
    from utils import vote_perks
    ends = vote_perks.owner_start_gift(storage, SERVER, now=NOW)
    assert vote_perks.gift_until(storage, SERVER, now=NOW + 10) == ends
    with pytest.raises(vote_perks.PerkError):
        vote_perks.owner_start_gift(storage, SERVER, now=NOW + 10)
    assert vote_perks.owner_end_gift(storage, SERVER, now=NOW + 20)
    assert vote_perks.gift_until(storage, SERVER, now=NOW + 20) is None and not vote_perks.owner_end_gift(storage, SERVER, now=NOW + 30)


def test_a_blocked_look_is_not_unlocked_even_with_pro(storage):
    from utils import owner_tiers, votes
    owner_tiers.grant(storage, SERVER, "ultimate")
    assert votes.has_perk(storage, SERVER, "profile")  # a granted Pro or Ultimate gives the look, as a bought one does
    owner_tiers.block_look(storage, SERVER, True, "bad picture")
    assert not votes.has_perk(storage, SERVER, "profile")
    owner_tiers.block_look(storage, SERVER, False)
    assert votes.has_perk(storage, SERVER, "profile")


def test_the_bridge_owner_tier_routes(storage):
    import asyncio
    from types import SimpleNamespace

    from aiohttp.test_utils import TestClient, TestServer

    from cogs.panel_bridge import PanelBridge

    bot = SimpleNamespace(storage_path=storage, guilds=[], voice_clients=[], get_guild=lambda _id: None, get_cog=lambda name: None)
    cog = PanelBridge(bot)
    cog._token = "t" * 40
    auth = {"Authorization": "Bearer " + "t" * 40}
    tiers.load(storage)

    async def run():
        async with TestClient(TestServer(cog.build_app())) as client:
            path = f"/v1/guilds/{SERVER}/owner-tier"
            first = await (await client.get(path, headers=auth)).json()
            granted = await (await client.post(path, json={"action": "grant", "tier": "pro"}, headers=auth)).json()
            bad = await client.post(path, json={"action": "votes_add", "site": "nope", "count": 1}, headers=auth)
            blocked = await (await client.post(path, json={"action": "look_block", "reason": "x"}, headers=auth)).json()
            unknown = await client.post(path, json={"action": "explode"}, headers=auth)
            return first, granted, bad.status, blocked, unknown.status

    try:
        first, granted, bad, blocked, unknown = asyncio.run(run())
    finally:
        tiers._storage = None
    assert first["tier"] == "free" and first["grant"] is None and set(first["sites"]) == {"topgg", "dbl", "ranktop"}
    assert granted["tier_label"] == "Pro (from the developer)" and granted["source"] == "grant" and granted["done"] == "Granted Pro with no end date"
    assert bad == 400 and unknown == 400
    assert blocked["look"]["blocked"]["reason"] == "x" and not blocked["look"]["unlocked"]


# ---------- item 8, step 3: tier rules ----------

def test_tier_rules_lay_over_the_code_values_and_reset(storage):
    import pytest
    from utils import tier_rules, vote_perks, votes
    from utils.automations import model
    tiers.load(storage)
    try:
        assert tier_rules.RULES["limits.pro.tags"].default == tiers.PRO["tags"]
        tier_rules.set_rule(storage, "limits.pro.tags", "1,234")
        tier_rules.set_rule(storage, "limits.free.automations", 12)
        tier_rules.set_rule(storage, "plus.window_days", 10)
        tier_rules.set_rule(storage, "perks.freeze", 21)
        tier_rules.set_rule(storage, "streak.bonus", "7:5, 100:30")
        tier_rules.set_rule(storage, "gift.enabled", "off")
        row = tier_rules.set_rule(storage, "selling.tiers", ["ultimate", "pro"])
        assert row["value"] == ["pro", "ultimate"] and row["before"] == ["plus", "pro", "ultimate"] and row["changed"]
        assert tiers.PRO["tags"] == 1234 and model.LIMITS["automations_per_guild"] == 12 and votes.PLUS_WINDOW == 10 * 86400
        assert votes.FREEZE_FROM == 21 and votes.streak_bonus(120) == 0.30 and not vote_perks.GIFT_ENABLED
        assert vote_perks.give_gifts(storage, SERVER, 400) == []  # no new gift while it is off
        assert tiers.SOLD_TIERS == ("pro", "ultimate")
        # stored, so a restart lays them over again
        tier_rules.apply()
        assert tiers.PRO["tags"] == 1234
        view = {r["key"]: r for r in tier_rules.view(storage)["rules"]}
        assert view["limits.pro.tags"]["changed"] and not view["limits.plus.tags"]["changed"]
        tier_rules.reset(storage, "limits.pro.tags")
        assert tiers.PRO["tags"] == tier_rules.RULES["limits.pro.tags"].default
        tier_rules.set_rule(storage, "plus.window_days", 7)  # the default again: the change goes away
        assert not {r["key"]: r for r in tier_rules.view(storage)["rules"]}["plus.window_days"]["changed"]
        with pytest.raises(tier_rules.RuleError):
            tier_rules.set_rule(storage, "limits.pro.tags", 999_999)
        with pytest.raises(tier_rules.RuleError):
            tier_rules.set_rule(storage, "streak.bonus", "7:5, 7:9")
        with pytest.raises(tier_rules.RuleError):
            tier_rules.set_rule(storage, "nope", 1)
    finally:
        for key in list(tier_rules.RULES):
            try:
                tier_rules.reset(storage, key)
            except Exception:  # noqa: BLE001
                pass
        tier_rules.apply()
        tier_rules._storage = None
        tiers._storage = None
    assert tiers.PRO["tags"] == tier_rules.RULES["limits.pro.tags"].default and vote_perks.GIFT_ENABLED


def test_the_buying_switch_wins_over_the_env(storage, monkeypatch):
    from utils import tier_rules
    monkeypatch.setenv("PREMIUM_PURCHASE", "1")
    try:
        assert tiers.selling()
        tier_rules.set_rule(storage, "selling.mode", "off")
        assert not tiers.selling() and not tiers._on_sale("pro")
        monkeypatch.setenv("PREMIUM_PURCHASE", "0")
        tier_rules.set_rule(storage, "selling.mode", "on")
        assert tiers.selling() and tier_rules.public()["selling"]
    finally:
        tier_rules.reset(storage, "selling.mode")
        tier_rules._storage = None
    assert tiers.SELLING is None


# ---------- item 8, step 4: one member from the owner panel ----------

MEMBER = 555555555555555555


def test_a_member_playlist_grant_and_a_vote_block(storage):
    from utils import owner_tiers, votes
    tiers.load(storage)
    try:
        assert tiers.member_standing(MEMBER)["tier"] == "free"
        owner_tiers.grant_member(storage, MEMBER, "ultimate")
        assert tiers.member_standing(MEMBER) == {"tier": "ultimate", "source": "grant", "guild_id": None}
        assert tiers.member_limit("playlists", MEMBER) == tiers.MEMBER_TIERS["ultimate"]["playlists"]
        owner_tiers.revoke_member(storage, MEMBER)
        assert tiers.member_standing(MEMBER)["tier"] == "free"
    finally:
        tiers._storage = None
    assert votes.record(storage, "topgg", MEMBER, site_vote_id="a")["recorded"]
    owner_tiers.block_votes(storage, MEMBER, True, "bot farm")
    assert votes.record(storage, "topgg", MEMBER, site_vote_id="b") == {"recorded": False, "reason": "blocked"}
    owner_tiers.block_votes(storage, MEMBER, False)
    assert votes.record(storage, "topgg", MEMBER, site_vote_id="c")["recorded"]
    mine = votes.member_votes(storage, MEMBER)
    assert len(mine) == 2
    assert votes.remove_votes(storage, [mine[0]["id"]], user_id=MEMBER + 1)["removed"] == 0  # only that member's
    assert votes.remove_votes(storage, [mine[0]["id"]], user_id=MEMBER)["removed"] == 1


def test_the_bridge_member_lookup(storage):
    import asyncio
    from types import SimpleNamespace

    from aiohttp.test_utils import TestClient, TestServer

    from cogs.panel_bridge import PanelBridge
    from utils import votes

    bot = SimpleNamespace(storage_path=storage, guilds=[], voice_clients=[], get_guild=lambda _id: None, get_cog=lambda name: None,
                          get_user=lambda _id: SimpleNamespace(name="voter", display_name="Voter"), user=None)
    cog = PanelBridge(bot)
    cog._token = "t" * 40
    auth = {"Authorization": "Bearer " + "t" * 40}
    vote_id = votes.record(storage, "dbl", MEMBER, site_vote_id="x")["id"]
    tiers.load(storage)

    async def run():
        async with TestClient(TestServer(cog.build_app())) as client:
            path = f"/v1/owner/members/{MEMBER}"
            first = await (await client.get(path, headers=auth)).json()
            granted = await (await client.post(path, json={"action": "grant", "tier": "pro"}, headers=auth)).json()
            removed = await (await client.post(path, json={"action": "votes_remove", "ids": [vote_id]}, headers=auth)).json()
            blocked = await (await client.post(path, json={"action": "block", "reason": "farm"}, headers=auth)).json()
            bad = await client.get("/v1/owner/members/abc", headers=auth)
            return first, granted, removed, blocked, bad.status

    try:
        first, granted, removed, blocked, bad = asyncio.run(run())
    finally:
        tiers._storage = None
    assert first["name"] == "voter" and len(first["votes"]) == 1 and first["standing"]["tier"] == "free" and first["blocked"] is None
    assert granted["standing"]["source"] == "grant" and granted["done"] == "Granted Pro playlists with no end date"
    assert removed["votes"] == [] and removed["done"] == "Removed 1 vote"
    assert blocked["blocked"]["reason"] == "farm" and bad == 400


# ---------- item 8, step 5: messages to buyers ----------

def test_buyer_messages_use_the_owners_text_and_can_be_turned_off(storage):
    import pytest
    from utils import buyer_dms
    assert "already has **Pro**" in buyer_dms.render(storage, "double_buy", tier="Pro", had="Pro", server="Guild")
    assert buyer_dms.render(storage, "upgrade", tier="Ultimate", had="Plus") == ""  # nothing by default (UX-91)
    buyer_dms.set_text(storage, "upgrade", "Thanks for moving {server} up to {tier}!")
    assert buyer_dms.render(storage, "upgrade", tier="Ultimate", had="Plus", server="Guild") == "Thanks for moving Guild up to Ultimate!"
    with pytest.raises(buyer_dms.DMError):
        buyer_dms.set_text(storage, "upgrade", "Hi {name}")
    with pytest.raises(buyer_dms.DMError):
        buyer_dms.set_text(storage, "upgrade", "Hi {server")
    buyer_dms.set_text(storage, "upgrade", None)
    assert buyer_dms.settings(storage)["texts"]["upgrade"] == ""
    buyer_dms.set_enabled(storage, False)
    assert not buyer_dms.settings(storage)["enabled"]
    buyer_dms.set_enabled(storage, True)
    assert buyer_dms.settings(storage)["enabled"]


def test_each_buyer_message_is_logged_with_what_happened(storage, monkeypatch):
    import asyncio

    from test_audit5_money import BUYER, PRO, _Bot, _real
    from cogs.premium import Premium
    from utils import buyer_dms, entitlements

    monkeypatch.delenv("ENTITLEMENT_APP_ID", raising=False)
    live = _Bot(storage, application_id=111)
    seller = Premium(live)
    entitlements.record(storage, _real(1, PRO))
    entitlements.record(storage, _real(2, PRO, user=BUYER + 1))
    asyncio.run(seller._new_purchase(_real(2, PRO, user=BUYER + 1)))
    buyer_dms.set_enabled(storage, False)
    asyncio.run(seller._new_purchase(_real(2, PRO, user=BUYER + 1)))
    assert [who for who, _ in live.sent] == [BUYER + 1]  # the second was not sent
    logged = buyer_dms.recent(storage)
    assert [(r["kind"], r["outcome"]) for r in logged] == [("double_buy", "off"), ("double_buy", "sent")]
    assert logged[1]["user_id"] == str(BUYER + 1) and "already has" in logged[1]["text"]

    monkeypatch.setenv("ENTITLEMENT_APP_ID", "1048763611687948421")  # Beta: logged as skipped, never sent
    monkeypatch.setenv("ENTITLEMENT_BOT_TOKEN", "x")
    buyer_dms.set_enabled(storage, True)
    beta = _Bot(storage, application_id=222)
    asyncio.run(Premium(beta)._new_purchase(_real(2, PRO, user=BUYER + 1)))
    assert beta.sent == [] and buyer_dms.recent(storage)[0]["outcome"] == "skipped"


def test_startup_makes_every_table_a_tier_check_reads(storage):
    """A tier check must never need a write: a caller inside its own write would wait on itself (seen on Beta)."""
    from utils.db import connect
    tiers.load(storage)
    try:
        with connect(storage) as connection:
            names = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"owner_tier_grants", "owner_member_grants", "look_blocks", "vote_blocks", "streak_sets", "streak_freeze_gifts",
                "buyer_dm_settings", "buyer_dm_log", "votes"} <= names
    finally:
        tiers._storage = None


def test_tier_load_makes_every_table_a_tier_check_reads(storage):
    """A table made on first use inside a tier check waits on any open write (the first live start after F-193 froze
    for minutes on vote_gift_runs), so tiers.load makes them all at startup."""
    import sqlite3

    from utils import tiers
    from utils.db import db_path

    tiers.load(storage)
    with sqlite3.connect(db_path(storage)) as connection:
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for table in ("vote_gift_runs", "vote_gifts", "owner_tier_grants", "streak_sets"):
        assert table in names, table
