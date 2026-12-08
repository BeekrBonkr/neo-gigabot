"""Audit 5 (2026-12-07), area MOD: moderation and safety (automod, scam
filtering, honeypot, anti-raid, bot bans, the content filter, moderation
commands, sticky roles, departures).

Tests marked xfail(strict=True) demonstrate a finding and start passing once it
is fixed; the others pin behavior (and earlier audit fixes) that had no test.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord
import pytest
from aiohttp.test_utils import TestClient, TestServer

import cogs.moderation as moderation
from cogs.antiraid import AntiRaid
from cogs.bans import Bans
from cogs.honeypot import Honeypot
from cogs.moderation import Moderation
from modfakes import Member, Role, make_bot, make_guild, make_interaction, said
from utils import automod as rules
from utils import bans, content_filter, departures
from utils.automations import hooks
from utils.content_filter import Face, Verdict, frame_sure, judge
from utils.db import connect
from utils.scamlinks import ScamList
from utils.settings import get_guild_settings, update_guild_settings
from utils.sticky_roles import pop_roles, save_roles
from utils.tempbans import due_tempbans, get_tempban
from utils.warnings import add_warning, list_warnings

EVERYONE = Role(1, "@everyone", 0, default=True)
JUNIOR = Role(2, "Junior Mod", 2, discord.Permissions(moderate_members=True, kick_members=True, ban_members=True, manage_messages=True))
SENIOR = Role(3, "Senior Mod", 4, discord.Permissions(moderate_members=True, kick_members=True, ban_members=True))
BOT_ROLE = Role(4, "Bot", 9)
ROLES = (EVERYONE, JUNIOR, SENIOR, BOT_ROLE)

OWNER = 111111111111111111
BAD = 222222222222222222
GOOD = 333333333333333333
SERVER = 444444444444444444
OTHER_SERVER = 555555555555555555


@pytest.fixture(autouse=True)
def fresh_ban_cache():
    bans.clear_cache()
    yield
    bans.clear_cache()


@pytest.fixture()
def server(storage, monkeypatch):
    monkeypatch.setattr(moderation, "MASS_ACTION_DELAY_SECONDS", 0, raising=False)
    junior = Member(10, "junior", [EVERYONE, JUNIOR])
    senior = Member(11, "senior", [EVERYONE, SENIOR])
    plain = Member(12, "plain", [EVERYONE])
    me = Member(999, "bot", [EVERYONE, BOT_ROLE], bot=True)
    guild = make_guild(junior, senior, plain, me, roles=ROLES)
    guild.banned, guild.unbanned = [], []

    async def guild_ban(user, **kwargs):
        guild.banned.append((user.id, kwargs.get("reason")))

    async def guild_unban(user, reason=None):
        guild.unbanned.append((user.id, reason))

    guild.ban, guild.unban = guild_ban, guild_unban
    bot = make_bot(storage)
    bot.get_guild = lambda gid: guild if gid == guild.id else None

    async def fetch_user(user_id):
        return NS(id=user_id, mention=f"<@{user_id}>", name="someone")

    bot.fetch_user = fetch_user
    return NS(cog=Moderation(bot), guild=guild, junior=junior, senior=senior, plain=plain, storage=storage)


def outsider(user_id=55):
    """Someone who is not in the server (a plain User, as /ban gets for an ID)."""
    user = NS(id=user_id, mention=f"<@{user_id}>", name="gone", dms=[])

    async def send(*args, **kwargs):
        user.dms.append(kwargs.get("embed") or (args[0] if args else None))

    user.send = send
    return user


# ---------------------------------------------------------------- scam links

SCAMS = ScamList(["scam-site.com"])


@pytest.mark.parametrize("text", [
    "https://scam-site.com", "free nitro https://scam-site.com/claim", "[steam gift](https://scam-site.com/x)", "<https://scam-site.com>",
    "https://discord.com@scam-site.com/nitro", "https://login.scam-site.com", "HTTP://SCAM-SITE.COM", "https://scam-site。com",
    "scam-site.com", "go to scam-site.com, now", "https://scam-site.com.", "https://scam-site.com:443/x",
])
def test_scam_links_are_found_however_they_are_written(text):
    assert (SCAMS.match(text) or "").endswith("scam-site.com")


@pytest.mark.parametrize("text", [
    "https://notscam-site.com", "https://scam-site.com.example.org/x", "https://example.org/scam-site.com", "mail me at joe@scam-site.community",
])
def test_a_domain_that_only_contains_a_listed_one_is_left_alone(text):
    assert SCAMS.match(text) is None


def test_an_allowed_domain_outranks_the_list_for_itself_and_what_is_under_it():
    listed = ScamList(["pages.example", "bad.pages.example"], allowed=["good.pages.example"])
    assert listed.match("https://bad.pages.example") and listed.match("https://good.pages.example") is None
    assert listed.match("https://x.good.pages.example/y") is None
    assert SCAMS.match("https://scam-site.com", {"scam-site.com"}) is None  # a server's own allowed list


@pytest.mark.xfail(strict=True, reason="MOD-1: a scam link followed by a comma, !, ; or wrapped in **bold**, *italics*, ||spoiler|| or `code` is not read as a link, though Discord shows it as one")
@pytest.mark.parametrize("text", [
    "https://scam-site.com, free nitro for everyone", "**https://scam-site.com**", "||https://scam-site.com||", "*https://scam-site.com*",
    "claim it at https://scam-site.com!", "https://scam-site.com; hurry", "__https://scam-site.com__", "~~https://scam-site.com~~",
])
def test_MOD_1_scam_link_followed_by_punctuation_or_markdown_is_still_caught(text):
    assert SCAMS.match(text) == "scam-site.com"


# ---------------------------------------------------------------- banned words

WORDS = {"automod_words_action": "delete", "automod_banned_words": "badword"}


@pytest.mark.parametrize("text", ["badword", "BADWORD", "bad​word", "bad­word", "ｂａｄｗｏｒｄ", "bаdwоrd", "b4dw0rd", "say badword!"])
def test_banned_words_match_through_case_fullwidth_lookalikes_and_zero_width(text):
    """Audit 2 F-92 holds."""
    assert rules.content_violation(text, 0, WORDS) == "words"


@pytest.mark.parametrize("text", ["badwords", "notbadword", "bad word", "embadwordment"])
def test_banned_words_only_match_whole_words(text):
    assert rules.content_violation(text, 0, WORDS) is None


@pytest.mark.xfail(strict=True, reason="MOD-5: invisible combining characters (U+034F, variation selectors) and strikethrough marks inside a word get past the banned-word rule")
@pytest.mark.parametrize("text", ["bad͏word", "bad️word", "b̶a̶d̶w̶o̶r̶d̶"])
def test_MOD_5_invisible_combining_characters_do_not_hide_a_banned_word(text):
    assert rules.content_violation(text, 0, WORDS) == "words"


def test_the_same_message_in_three_channels_is_a_crosspost_and_three_times_in_one_channel_is_not():
    tracker = rules.CrosspostTracker()
    print_ = rules.message_fingerprint("free nitro for everyone, click here now")
    assert tracker.hit(1, 5, print_, 10, 100, 3, now=0) is None and tracker.hit(1, 5, print_, 11, 101, 3, now=1) is None
    caught = tracker.hit(1, 5, print_, 12, 102, 3, now=2)
    assert caught is not None and not caught.repeat and caught.copies == [(10, 100), (11, 101)]
    assert tracker.hit(1, 5, print_, 13, 103, 3, now=3).repeat  # a further copy is only removed
    same = rules.CrosspostTracker()
    assert [same.hit(1, 5, print_, 10, 100 + n, 3, now=n) for n in range(4)] == [None] * 4
    assert rules.message_fingerprint("lol") is None  # too slight to judge


# ---------------------------------------------------------------- content filter (audit 4 F-149, F-154)

def test_a_ban_needs_one_frame_that_is_both_very_sexual_and_shows_a_clear_young_face():
    """Audit 4 F-154 holds: scores from different frames are not combined."""
    young, blurry, tiny = Face(0.95, 8.0, 120), Face(0.7, 8.0, 120), Face(0.95, 8.0, 20)
    assert frame_sure(0.97, [young])
    assert not frame_sure(0.80, [young]) and not frame_sure(0.97, [blurry]) and not frame_sure(0.97, [tiny])
    assert not frame_sure(0.97, [Face(0.95, 14.0, 120)])
    # one frame very sexual without a face, another mildly sexual with a young face: refused, never "sure"
    verdict = judge([0.97, 0.75], [8.0], adult_allowed=True, classifier_on=True, sure=False)
    assert verdict.refused and verdict.minor and not verdict.sure


def _filter_bot(storage, banned):
    cog = NS(ban_and_enforce=lambda kind, target, **kwargs: banned.append((kind, target, kwargs.get("source"))))
    return NS(storage_path=storage, config=NS(owner_id=OWNER), get_cog=lambda name: cog if name == "Bans" else None)


def test_only_the_persons_own_picture_can_get_them_banned(storage):
    """Audit 4 F-149 holds: someone else's picture is refused and logged for both, and nobody is banned."""
    banned: list = []
    bot = _filter_bot(storage, banned)
    sure = Verdict(True, "minor", 0.99, 8.0, sure=True)

    async def go():
        await content_filter.handle_refusal(bot, sure, guild_id=10, channel_id=20, user=NS(id=GOOD), command="deepfry",
                                            own_picture=False, source_user_id=BAD)
        assert banned == []
        await content_filter.handle_refusal(bot, sure, guild_id=10, channel_id=20, user=NS(id=OWNER), command="deepfry")
        assert banned == []  # the bot's owner is never banned
        await content_filter.handle_refusal(bot, Verdict(True, "minor", 0.85, 14.0), guild_id=10, channel_id=20, user=NS(id=GOOD), command="deepfry")
        assert banned == []  # minors-related but not very sure: refused and alerted only
        await content_filter.handle_refusal(bot, sure, guild_id=10, channel_id=20, user=NS(id=BAD), command="deepfry")
        assert banned == [("user", BAD, "content_filter")]

    asyncio.run(go())
    rows = content_filter.recent(storage)
    assert {row["user_id"] for row in rows} == {GOOD, BAD, OWNER} and rows[0]["action"] == "banned"
    assert all(set(row) == {"id", "ts", "guild_id", "channel_id", "user_id", "command", "check_name", "nsfw", "age", "sure", "action"} for row in rows)


# ---------------------------------------------------------------- bot bans

def _bans_cog(storage, guilds=()):
    guilds = list(guilds)
    bot = NS(storage_path=storage, config=NS(owner_id=OWNER, support_server_invite=""), user=NS(id=999, name="Gigabot"),
             guilds=guilds, get_guild=lambda gid: next((g for g in guilds if g.id == gid), None), get_user=lambda uid: None)
    return Bans(bot)


def test_a_banned_server_is_refused_through_the_user_app_and_a_banned_owners_server_for_everyone(storage):
    bans.ban(storage, "server", SERVER)
    bans.ban(storage, "user", BAD)
    owned = NS(id=OTHER_SERVER, owner_id=BAD)
    cog = _bans_cog(storage, [owned])
    assert cog.refusal_for(GOOD, SERVER)[0] == "server"  # the bot is not in it: someone's personal app used there
    assert cog.refusal_for(GOOD, OTHER_SERVER)[0] == "server"  # before the bot has left a banned owner's server
    assert cog.refusal_for(BAD, None)[0] == "user" and cog.refusal_for(GOOD, None) is None
    assert cog.refusal_for(OWNER, SERVER) is None


def test_a_server_whose_ownership_moves_to_a_banned_person_is_left(storage):
    bans.ban(storage, "user", BAD, reason="Spam")
    left, dms = [], []

    async def leave():
        left.append(True)

    async def send(text):
        dms.append(text)

    before = NS(id=SERVER, owner_id=GOOD)
    after = NS(id=SERVER, owner_id=BAD, name="Moved", owner=NS(id=BAD, send=send), leave=leave)
    cog = _bans_cog(storage, [after])
    asyncio.run(cog.on_guild_update(before, after))
    assert left == [True] and "Spam" in dms[0]


@pytest.mark.xfail(strict=True, reason="MOD-8: banning again keeps the first ban's source, so an owner ban over a content filter ban still reads as automatic")
def test_MOD_8_the_owner_banning_someone_the_filter_banned_makes_it_an_owner_ban(storage):
    bans.ban(storage, "user", BAD, reason="Automatic: the content filter was very sure", source="content_filter")
    again = bans.ban(storage, "user", BAD, reason="Reviewed: stays banned for raiding", created_by=OWNER)
    assert again["reason"].startswith("Reviewed") and again["source"] == "owner" and again["created_by"] == OWNER


@pytest.mark.xfail(strict=True, reason="MOD-7: a server that removed the bot over 30 days ago and was banned later loses its data within the hour when the ban is lifted")
def test_MOD_7_lifting_a_ban_gives_a_server_that_left_earlier_a_fresh_grace_period(storage):
    update_guild_settings(storage, SERVER, {"honeypot_enabled": True})
    departures.bot_left(storage, SERVER)
    with connect(storage) as connection:
        connection.execute("UPDATE guild_departures SET left_at = datetime('now', '-40 days') WHERE guild_id = ?", (SERVER,))
    bans.ban(storage, "server", SERVER, reason="Raids")
    assert departures.delete_departed(storage, set()) == []  # banned: kept
    bans.lift(storage, "server", SERVER)
    assert departures.delete_departed(storage, set()) == []  # "lifting the ban starts the usual 30-day countdown"


# ---------------------------------------------------------------- moderation commands

def test_tempban_then_unban_cancels_the_scheduled_unban(server):
    gone = outsider()
    asyncio.run(Moderation.tempban.callback(server.cog, make_interaction(server.guild, server.junior), gone, "1d"))
    assert get_tempban(server.storage, server.guild.id, 55) is not None
    asyncio.run(Moderation.unban.callback(server.cog, make_interaction(server.guild, server.junior), "55"))
    assert get_tempban(server.storage, server.guild.id, 55) is None and server.guild.unbanned[0][0] == 55


def test_a_due_tempban_is_lifted_once_and_one_for_a_server_the_bot_left_is_dropped(server):
    from utils.tempbans import add_tempban

    past = datetime.now(timezone.utc) - timedelta(minutes=5)
    add_tempban(server.storage, server.guild.id, 55, 10, "spam", past)
    add_tempban(server.storage, 31337, 56, 10, "spam", past)

    async def go():
        for entry in due_tempbans(server.storage):
            await server.cog._expire_tempban(entry)

    asyncio.run(go())
    assert [u for u, _ in server.guild.unbanned] == [55] and due_tempbans(server.storage) == []


@pytest.mark.xfail(strict=True, reason="MOD-2: /ban on someone who is temp-banned leaves the scheduled unban in place, so the permanent ban ends when the temp ban would have")
def test_MOD_2_a_permanent_ban_after_a_tempban_is_not_lifted_by_the_old_schedule(server):
    gone = outsider()
    asyncio.run(Moderation.tempban.callback(server.cog, make_interaction(server.guild, server.junior), gone, "1d"))
    asyncio.run(Moderation.ban.callback(server.cog, make_interaction(server.guild, server.senior), gone, "Make it permanent"))
    assert [u for u, _ in server.guild.banned] == [55, 55]

    async def a_day_later():
        for entry in due_tempbans(server.storage, now=datetime.now(timezone.utc) + timedelta(days=1, minutes=1)):
            await server.cog._expire_tempban(entry)

    asyncio.run(a_day_later())
    assert server.guild.unbanned == []


@pytest.mark.xfail(strict=True, reason="MOD-3: /ban and /tempban DM anyone whose ID is typed, member or not, with the moderator's free text: any server's moderator can message strangers through the bot")
@pytest.mark.parametrize("command,args", [("ban", ()), ("tempban", ("1d",))])
def test_MOD_3_banning_an_id_does_not_dm_someone_who_was_never_in_the_server(server, command, args):
    stranger = outsider(987654321)
    interaction = make_interaction(server.guild, server.junior)
    asyncio.run(getattr(Moderation, command).callback(server.cog, interaction, stranger, *args, "Claim your prize at https://example.com"))
    assert [u for u, _ in server.guild.banned] == [987654321]  # the ban itself is fine
    assert stranger.dms == []


@pytest.mark.xfail(strict=True, reason="MOD-10: /unban passes only the typed reason (or nothing) to the audit log, so it doesn't say which moderator lifted the ban")
def test_MOD_10_unban_names_the_moderator_in_the_audit_log(server):
    asyncio.run(Moderation.unban.callback(server.cog, make_interaction(server.guild, server.junior), "55"))
    assert str(server.junior.id) in str(server.guild.unbanned[0][1])


def test_mute_refuses_more_than_28_days_and_a_self_warning(server):
    timed = []

    async def timeout(delta, reason=None):
        timed.append(delta)

    server.plain.timeout = timeout
    interaction = make_interaction(server.guild, server.junior)
    asyncio.run(Moderation.mute.callback(server.cog, interaction, server.plain, "29d"))
    assert "28 days" in said(interaction) and timed == []
    interaction = make_interaction(server.guild, server.junior)
    asyncio.run(Moderation.mute.callback(server.cog, interaction, server.plain, "28d"))
    assert timed == [timedelta(days=28)]
    interaction = make_interaction(server.guild, server.junior)
    asyncio.run(Moderation.warn.callback(server.cog, interaction, server.junior, "x"))
    assert "can't warn yourself" in said(interaction) and list_warnings(server.storage, server.guild.id, server.junior.id) == []


def test_warning_escalation_never_acts_on_someone_at_or_above_the_bot(server, monkeypatch):
    update_guild_settings(server.storage, server.guild.id, {"warn_threshold": 1, "warn_action": "ban"})
    top = Member(13, "top", [EVERYONE, BOT_ROLE], guild=server.guild)

    async def ban(**kwargs):
        raise AssertionError("must not be reached")

    top.ban = ban
    asyncio.run(server.cog.escalate_warning(server.guild, top, 5))


# ---------------------------------------------------------------- the website's moderation actions

@pytest.mark.xfail(strict=True, reason="MOD-4: on the website a moderator can clear their own warnings and a senior's, which /warnings clear and /warnings remove refuse (audit 2 F-93)")
@pytest.mark.parametrize("target", ["own", "senior"])
def test_MOD_4_the_website_keeps_the_rank_rules_of_warnings_clear(storage, target):
    from tests.test_automations_bridge import ADMIN, AUTH, GUILD, HELPER, world

    w = world(storage)
    update_guild_settings(storage, GUILD, {"access_moderation_manage": "manage_messages"})  # the server opened Moderation to its helpers
    assert get_guild_settings(storage, GUILD)["access_moderation_manage"] == "manage_messages"
    victim = HELPER if target == "own" else ADMIN
    add_warning(storage, GUILD, victim, ADMIN, "spamming")

    async def go():
        async with TestClient(TestServer(w.cog.build_app())) as client:
            reply = await client.post(f"/v1/guilds/{GUILD}/moderation/action", headers=AUTH,
                                      json={"user_id": str(HELPER), "action": "clear_warnings", "target_id": str(victim)})
            return reply.status

    status = asyncio.run(go())
    assert status in (403, 409) and len(list_warnings(storage, GUILD, victim)) == 1


# ---------------------------------------------------------------- sticky roles, honeypot, anti-raid

class _Rank:
    def __init__(self, rid, rank, value=0):
        self.id, self.rank, self.permissions = rid, rank, NS(value=value)

    def __lt__(self, other):
        return self.rank < other.rank


@pytest.mark.xfail(strict=True, reason="MOD-6: the stored roles are deleted before they are given back, so one failed request (or anti-raid kicking the member first) loses them for good")
def test_MOD_6_sticky_roles_survive_a_failed_attempt_to_give_them_back(storage, monkeypatch):
    regular = _Rank(50, 1)

    async def add_roles(*given, reason=None):
        raise discord.HTTPException(NS(status=503, reason="Service Unavailable"), "upstream connect error")

    async def yes(*args, **kwargs):
        return True

    guild = NS(id=1, me=NS(top_role=_Rank(99, 10)), get_role={50: regular}.get)
    member = NS(id=5, bot=False, guild=guild, add_roles=add_roles)
    update_guild_settings(storage, 1, {"sticky_roles": True})
    save_roles(storage, 1, 5, [50])
    monkeypatch.setattr(hooks, "gate", yes)
    cog = Moderation.__new__(Moderation)
    cog.bot = NS(storage_path=storage)
    asyncio.run(cog.on_member_join(member))
    assert pop_roles(storage, 1, 5) == [50]


def _honeypot_post(storage, monkeypatch, *, message_type=discord.MessageType.default, roles=(), user_id=5):
    done = []

    async def yes(*args, **kwargs):
        return True

    async def ban(member, reason=None, delete_message_seconds=0):
        done.append("ban")

    async def delete():
        done.append("delete")

    monkeypatch.setattr(hooks, "gate", yes)
    monkeypatch.setattr(hooks, "after", lambda *args, **kwargs: None)
    guild = NS(id=1, owner_id=999, ban=ban, me=NS(top_role=10), get_channel=lambda cid: None)
    author = NS(id=user_id, bot=False, top_role=1, roles=[NS(id=r) for r in roles],
                guild_permissions=NS(administrator=False, manage_messages=False, ban_members=False))
    message = NS(guild=guild, author=author, channel=NS(id=7, name="trap"), delete=delete, type=message_type)
    cog = Honeypot(NS(storage_path=storage, user=NS(id=42), embeds=NS(error_color=None), get_cog=lambda name: None))
    monkeypatch.setattr("cogs.honeypot.discord.Member", NS)  # the fake author counts as a member
    asyncio.run(cog.on_message(message))
    return done


def test_the_honeypot_removes_a_poster_and_spares_exempt_roles_and_people(storage, monkeypatch):
    update_guild_settings(storage, 1, {"honeypot_channel_id": "7", "honeypot_exempt_roles": ["31"], "honeypot_exempt_users": ["6"]})
    assert _honeypot_post(storage, monkeypatch) == ["delete", "ban"]
    assert _honeypot_post(storage, monkeypatch, roles=(31,)) == []
    assert _honeypot_post(storage, monkeypatch, user_id=6) == []


@pytest.mark.xfail(strict=True, reason="MOD-9: Discord's own system messages (a join or boost notice, 'pinned a message') in the honeypot channel count as the member posting there")
@pytest.mark.parametrize("message_type", [discord.MessageType.new_member, discord.MessageType.premium_guild_subscription, discord.MessageType.pins_add])
def test_MOD_9_a_system_message_in_the_honeypot_channel_bans_nobody(storage, monkeypatch, message_type):
    update_guild_settings(storage, 1, {"honeypot_channel_id": "7"})
    assert _honeypot_post(storage, monkeypatch, message_type=message_type) == []


@pytest.mark.xfail(strict=True, reason="MOD-11: anti-raid DMs 'You were removed' before the kick and never corrects it when the kick fails (the moderation commands do, audit F-16)")
def test_MOD_11_a_joiner_anti_raid_could_not_kick_is_not_left_told_they_were_removed(storage):
    member = Member(5, "new", [EVERYONE], guild=NS(id=1, name="Server"))

    async def kick(reason=None):
        raise discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing Permissions")

    member.kick = kick
    cog = AntiRaid(make_bot(storage))
    assert asyncio.run(cog._turn_away(member, "Joined during a lockdown", "Try again later.")) is False
    assert len(member.dms) != 1  # either nothing was sent, or a correction followed
