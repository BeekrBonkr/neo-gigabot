"""Audit 2 (2026-12-03), area MOD: moderation, permissions and scam filtering.

Tests marked xfail(strict=True) demonstrate a finding and start passing once it
is fixed; the others cover behavior that had no test before.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord
import pytest
from discord import app_commands

import cogs.moderation as moderation
from cogs.moderation import Moderation
from utils import scamlinks, scamposts
from utils import stickies as sticky_store
from utils.settings import get_guild_settings, update_guild_settings
from utils.warnings import add_warning, list_warnings

from modfakes import Member, Role, make_bot, make_guild, make_interaction, said

EVERYONE = Role(1, "@everyone", 0, default=True)
JUNIOR = Role(2, "Junior Mod", 2, discord.Permissions(moderate_members=True, kick_members=True, ban_members=True, manage_messages=True))
SENIOR = Role(3, "Senior Mod", 4, discord.Permissions(moderate_members=True, kick_members=True, ban_members=True))
ADMIN = Role(5, "Admin", 6, discord.Permissions(administrator=True))
HEAD_ADMIN = Role(6, "Head Admin", 7, discord.Permissions(administrator=True))
BOT_ROLE = Role(4, "Bot", 9)
ROLES = (EVERYONE, JUNIOR, SENIOR, ADMIN, HEAD_ADMIN, BOT_ROLE)


@pytest.fixture()
def server(storage, monkeypatch):
    monkeypatch.setattr(moderation, "MASS_ACTION_DELAY_SECONDS", 0, raising=False)
    junior = Member(10, "junior", [EVERYONE, JUNIOR])
    senior = Member(11, "senior", [EVERYONE, SENIOR])
    admin = Member(12, "admin", [EVERYONE, ADMIN])
    me = Member(999, "bot", [EVERYONE, BOT_ROLE], bot=True)
    guild = make_guild(junior, senior, admin, me, roles=ROLES)
    return NS(cog=Moderation(make_bot(storage)), guild=guild, junior=junior, senior=senior, admin=admin, storage=storage)


# ---------------------------------------------------------------- rank checks

@pytest.mark.parametrize("command,args", [
    ("kick", ()), ("ban", ()), ("softban", ()), ("tempban", ("1d",)), ("mute", ("10m",)), ("warn", ("x",)),
])
def test_member_actions_refuse_a_target_ranked_above_the_moderator(server, command, args):
    timed_out = []

    async def timeout(delta, reason=None):
        timed_out.append(delta)

    async def ban(**kwargs):
        raise AssertionError("must not be reached")

    server.senior.timeout, server.senior.ban = timeout, ban
    interaction = make_interaction(server.guild, server.junior)
    asyncio.run(getattr(Moderation, command).callback(server.cog, interaction, server.senior, *args))
    assert "above" in said(interaction)
    assert not server.senior.kicked and not timed_out and server.senior.dms == []
    assert list_warnings(server.storage, server.guild.id, server.senior.id) == []


def test_ban_and_tempban_reach_someone_who_already_left(server):
    """UX-03: someone who left has no rank to check; they are banned by ID."""
    banned = []

    async def guild_ban(user, **kwargs):
        banned.append(user.id)

    server.guild.ban = guild_ban
    gone = NS(id=55, mention="<@55>", name="gone", __str__=lambda: "gone")

    async def send(*args, **kwargs):
        raise discord.Forbidden(NS(status=403, reason="Forbidden"), "no shared server")

    gone.send = send
    asyncio.run(Moderation.ban.callback(server.cog, make_interaction(server.guild, server.junior), gone))
    asyncio.run(Moderation.tempban.callback(server.cog, make_interaction(server.guild, server.junior), gone, "1d"))
    assert banned == [55, 55]


def test_warnings_of_someone_who_left_can_be_viewed_and_cleared(server):
    add_warning(server.storage, server.guild.id, 55, server.senior.id, "spamming")
    gone = NS(id=55, mention="<@55>", __str__=lambda: "gone")
    interaction = make_interaction(server.guild, server.junior)
    asyncio.run(Moderation.warnings_view.callback(server.cog, interaction, gone))
    assert "spamming" in said(interaction)
    interaction = make_interaction(server.guild, server.junior)
    asyncio.run(Moderation.warnings_clear.callback(server.cog, interaction, gone))
    assert len(list_warnings(server.storage, server.guild.id, 55)) == 1       # asks first (UX-19)
    view = interaction.response.sent[0][1]["view"]
    asyncio.run(view.children[0].callback(make_interaction(server.guild, server.junior)))
    assert list_warnings(server.storage, server.guild.id, 55) == [] and "Warnings Cleared" in said(interaction)


def test_unmute_refuses_a_target_ranked_above_the_moderator(server):
    lifted = []

    async def timeout(delta, reason=None):
        lifted.append(delta)

    server.senior.timeout, server.senior.is_timed_out = timeout, lambda: True
    interaction = make_interaction(server.guild, server.junior)
    asyncio.run(Moderation.unmute.callback(server.cog, interaction, server.senior))
    assert "can't unmute" in said(interaction) and lifted == []


def test_warnings_remove_refuses_the_moderators_own_and_a_seniors_warnings(server):
    own = add_warning(server.storage, server.guild.id, server.junior.id, server.senior.id, "spamming")
    seniors = add_warning(server.storage, server.guild.id, server.senior.id, server.admin.id, "rude")
    for warning in (own, seniors):
        warning_id = warning["id"] if isinstance(warning, dict) else warning
        interaction = make_interaction(server.guild, server.junior)
        asyncio.run(Moderation.warnings_remove.callback(server.cog, interaction, warning_id))
    # /warnings clear refuses both of these; removing them one id at a time must too
    assert len(list_warnings(server.storage, server.guild.id, server.junior.id)) == 1
    assert len(list_warnings(server.storage, server.guild.id, server.senior.id)) == 1


def test_warnings_remove_still_removes_a_juniors_warning(server):
    warning_id = add_warning(server.storage, server.guild.id, server.junior.id, server.admin.id, "spamming")
    interaction = make_interaction(server.guild, server.senior)
    asyncio.run(Moderation.warnings_remove.callback(server.cog, interaction, warning_id))
    assert list_warnings(server.storage, server.guild.id, server.junior.id) == [] and "Warning Removed" in said(interaction)


def test_lock_explains_when_the_bot_cannot_edit_the_channel_permissions(server, monkeypatch):
    monkeypatch.setattr(moderation, "may_manage_channel", lambda interaction, channel: True)

    class Channel(discord.TextChannel):
        __slots__ = ()

        def __init__(self):
            pass

        id, mention = 5, "<#5>"

        def overwrites_for(self, target):
            return discord.PermissionOverwrite()

        async def set_permissions(self, *args, **kwargs):
            raise discord.Forbidden(NS(status=403, reason="Missing Permissions"), "Missing Permissions")

    server.guild.default_role = EVERYONE
    interaction = make_interaction(server.guild, server.admin, channel=Channel())
    asyncio.run(Moderation.lock.callback(server.cog, interaction))
    assert "permission" in said(interaction).lower()
    for command in (Moderation.lock, Moderation.unlock):   # and the bot asks for Manage Roles before trying
        cells = [cell.cell_contents for check in command.checks for cell in (check.__closure__ or ())]
        assert any(isinstance(c, dict) and c.get("manage_roles") for c in cells), command.name


@pytest.mark.parametrize("command", ["kick", "ban", "softban", "tempban"])
def test_a_failed_removal_is_taken_back_by_dm(server, command):
    """F-16: the notice DM goes out first (afterwards the member may share no
    server with the bot); when the action then fails, a correction follows."""
    async def refuse(*args, **kwargs):
        raise discord.Forbidden(NS(status=403, reason="Missing Permissions"), "Missing Permissions")

    server.junior.kick = server.junior.ban = refuse
    interaction = make_interaction(server.guild, server.senior)
    args = ("1d",) if command == "tempban" else ()
    asyncio.run(getattr(Moderation, command).callback(server.cog, interaction, server.junior, *args))
    assert "Failed" in said(interaction)
    assert len(server.junior.dms) == 2 and "not" in server.junior.dms[1].description


def test_a_mute_says_how_long_in_words_and_until_when(server):
    """UX-42: the raw duration text is no longer echoed back."""
    async def timeout(delta, reason=None):
        pass

    server.junior.timeout = timeout
    interaction = make_interaction(server.guild, server.senior)
    asyncio.run(Moderation.mute.callback(server.cog, interaction, server.junior, "1d12h"))
    assert "1 day 12 hours" in said(interaction) and "<t:" in said(interaction)
    assert "1 day 12 hours" in server.junior.dms[0].description


def test_the_softban_notice_is_not_titled_kicked(server):
    async def ban(**kwargs):
        pass

    async def unban(user, reason=None):
        pass

    server.junior.ban, server.guild.unban = ban, unban
    asyncio.run(Moderation.softban.callback(server.cog, make_interaction(server.guild, server.senior), server.junior))
    assert server.junior.dms[0].title == "You Were Removed"


# ---------------------------------------------------------------- command permission defaults

def test_command_permission_defaults_match_their_runtime_checks():
    """Every command that checks a member permission is hidden by default from
    people without it. The /music admin subcommands moved to /settings and
    /suggestion channel checks its group's default (MOD-10, UX-53), so there
    are no exceptions left: a new one shows up here."""
    from command_tree import real_tree
    from utils.checks import required_permissions

    mismatched = set()
    for command in real_tree().walk_commands():
        needed = required_permissions(command)
        if not needed:
            continue
        node, default = command, None
        while node is not None and default is None:
            default, node = node.default_permissions, node.parent
        granted = {name for name, on in default if on} if default is not None else set()
        if "administrator" not in granted and set(needed) - granted:
            mismatched.add(command.qualified_name)
    assert mismatched == set()


# ---------------------------------------------------------------- automod and scam filtering

def _automod(storage, monkeypatch):
    from tests.test_automod import _cog

    return _cog(storage, monkeypatch)[0]


def _msg(storage, content, **kwargs):
    from tests.test_automod import _message

    return _message(storage, content, **kwargs)


@pytest.mark.parametrize("content", [
    "free nitro https://discord.com@steamcommunlty.example/gift",      # userinfo trick
    "[discord.com/gift](https://login.steamcommunlty.example/x)",       # masked link, subdomain
    "<HTTPS://STEAMCOMMUNLTY.EXAMPLE./x>",                              # case, trailing dot, no embed
    "go to steamcommunlty.example now",                                 # bare domain
])
def test_scam_link_rule_sees_through_common_link_disguises(storage, monkeypatch, content):
    cog = _automod(storage, monkeypatch)
    scamlinks.block(storage, "steamcommunlty.example")
    update_guild_settings(storage, 1, {"automod_scam_action": "delete"})
    message, deleted, _ = _msg(storage, content)
    assert asyncio.run(cog.check(message)) == "scam" and deleted == [True]


def test_a_servers_allowed_domains_override_the_scam_list(storage, monkeypatch):
    cog = _automod(storage, monkeypatch)
    scamlinks.block(storage, "steamcommunlty.example")
    update_guild_settings(storage, 1, {"automod_scam_action": "delete", "automod_scam_allowed_domains": "steamcommunlty.example"})
    message, deleted, _ = _msg(storage, "https://steamcommunlty.example/x")
    assert asyncio.run(cog.check(message)) is None and deleted == []


def test_a_forwarded_scam_link_is_caught_like_a_typed_one(storage, monkeypatch):
    cog = _automod(storage, monkeypatch)
    scamlinks.block(storage, "steamcommunlty.example")
    update_guild_settings(storage, 1, {"automod_scam_action": "delete", "automod_invites_action": "delete"})
    message, deleted, _ = _msg(storage, "")
    message.message_snapshots = [NS(content="Free nitro: https://steamcommunlty.example/gift discord.gg/raid", attachments=[])]
    assert asyncio.run(cog.check(message)) == "scam" and deleted == [True]


def test_a_forwarded_banned_word_is_caught(storage, monkeypatch):
    cog = _automod(storage, monkeypatch)
    update_guild_settings(storage, 1, {"automod_words_action": "delete", "automod_banned_words": "slur"})
    message, deleted, _ = _msg(storage, "look at this")
    message.message_snapshots = [NS(content="what a slur", attachments=[])]
    assert asyncio.run(cog.check(message)) == "words" and deleted == [True]


def test_banned_words_survive_lookalike_letters_and_invisible_characters(storage, monkeypatch):
    cog = _automod(storage, monkeypatch)
    update_guild_settings(storage, 1, {"automod_words_action": "delete", "automod_banned_words": "slur"})
    for disguised in ("ѕlur", "s​lur", "ｓｌｕｒ"):   # Cyrillic s, zero-width space, fullwidth
        message, deleted, _ = _msg(storage, disguised)
        assert asyncio.run(cog.check(message)) == "words", disguised
    message, deleted, _ = _msg(storage, "slurp your soup")       # still whole words only
    assert asyncio.run(cog.check(message)) is None and deleted == []


def test_automod_listens_for_edits_to_messages_outside_the_cache():
    from cogs.automod import Automod

    assert any(name == "on_raw_message_edit" for name, _ in Automod.__cog_listeners__)


def test_an_edit_outside_the_cache_is_checked_and_a_cached_one_is_left_to_on_message_edit(storage, monkeypatch):
    cog = _automod(storage, monkeypatch)
    update_guild_settings(storage, 1, {"automod_invites_action": "delete"})
    message, deleted, _ = _msg(storage, "discord.gg/raid")
    asyncio.run(cog.on_raw_message_edit(NS(cached_message=message, guild_id=1, data={"content": "x"}, message=message)))
    assert deleted == []
    asyncio.run(cog.on_raw_message_edit(NS(cached_message=None, guild_id=1, data={"content": "x"}, message=message)))
    assert deleted == [True]


def test_two_servers_of_one_owner_cannot_confirm_a_scam_fingerprint_alone(storage, monkeypatch):
    cog = _automod(storage, monkeypatch)
    text = "good morning everyone hope you all have a really great day today friends"
    for guild_id in (1, 2):
        update_guild_settings(storage, guild_id, {"automod_scampost_action": "delete"})
        message, _, _ = _msg(storage, text)
        message.guild.id = guild_id            # both fakes have owner_id 999
        asyncio.run(cog.learn_scam_post(message, "honeypot"))
    assert scamposts.counts(storage)["active"] == 0


def test_an_active_fingerprint_removes_and_flags_in_another_server(storage, monkeypatch):
    """What MOD-1 led to: once active, a member's matching text is removed. Since the
    fix, honeypot catches need servers of three different owners for that."""
    cog = _automod(storage, monkeypatch)
    text = "good morning everyone hope you all have a really great day today friends"
    for guild_id in (1, 2, 3):
        update_guild_settings(storage, guild_id, {"automod_scampost_action": "delete"})
        message, _, _ = _msg(storage, text)
        message.guild.id, message.guild.owner_id = guild_id, 900 + guild_id
        asyncio.run(cog.learn_scam_post(message, "honeypot"))
    update_guild_settings(storage, 4, {"automod_scampost_action": "warn"})
    message, deleted, _ = _msg(storage, "Good morning everyone, hope you all have a REALLY great day today friends!")
    message.guild.id = 4
    assert asyncio.run(cog.check(message)) == "scampost" and deleted == [True]


# ---------------------------------------------------------------- anti-raid, welcome, verification

def test_lockdown_commands_start_report_and_end_a_lockdown(storage):
    from cogs.antiraid import AntiRaid

    replies = []

    async def reply(interaction, title, text, ephemeral=False):
        replies.append(title)

    embeds = NS(success_interaction=reply, info_interaction=reply, error_interaction=reply, warning_embed=lambda *a: None)
    cog = AntiRaid(NS(storage_path=storage, embeds=embeds))
    interaction = NS(guild=NS(id=1, get_channel=lambda cid: None), user=NS(mention="<@1>"))
    asyncio.run(AntiRaid.lockdown_on.callback(cog, interaction, "2d"))   # UX-25: a text duration, up to a day
    asyncio.run(AntiRaid.lockdown_on.callback(cog, interaction, "5m"))
    assert 4 * 60 < cog.tracker.remaining(1) <= 5 * 60
    asyncio.run(AntiRaid.lockdown_status.callback(cog, interaction))
    asyncio.run(AntiRaid.lockdown_off.callback(cog, interaction))
    asyncio.run(AntiRaid.lockdown_off.callback(cog, interaction))
    assert replies == ["Invalid Duration", "Lockdown Started", "Lockdown", "Lockdown Ended", "No Lockdown"]


def test_a_member_turned_away_by_antiraid_is_not_greeted(storage, monkeypatch):
    from cogs.antiraid import AntiRaid
    from cogs.welcome import Welcome
    from tests.test_welcome import _member

    dms = []
    member, sent = _member(dms)
    member.id, member.kicked = 5, []

    async def kick(reason=None):
        member.kicked.append(reason)

    member.kick = kick
    member.created_at = datetime.now(timezone.utc) - timedelta(hours=2)
    update_guild_settings(storage, 1, {"antiraid_min_account_age_days": 7, "welcome_enabled": True, "welcome_channel_ids": ["7"],
                                       "join_message": "Welcome {name}!", "welcome_dm_message": "Hi {name}", "welcome_styles": ["text"]})
    bot = NS(storage_path=storage, user=NS(id=42), embeds=NS(warning_embed=lambda *a: None))
    for cog in (AntiRaid(bot), Welcome(bot)):  # discord.py runs every on_member_join listener
        asyncio.run(cog.on_member_join(member))
    # the one DM is anti-raid's own notice (an embed, so no text); the welcome DM text never goes out
    assert member.kicked and sent == [] and dms == [None]


def test_join_automations_skip_a_member_antiraid_turns_away(storage, monkeypatch):
    import cogs.automations as automations
    from cogs.antiraid import AntiRaid

    monkeypatch.setattr(automations, "build_event", lambda kind, guild, member=None: (kind, member.id))
    update_guild_settings(storage, 1, {"antiraid_min_account_age_days": 7})
    bot = NS(storage_path=storage)
    raid = AntiRaid(bot)
    bot.get_cog = lambda name: raid if name == "AntiRaid" else None
    cog = automations.Automations.__new__(automations.Automations)
    dispatched = []
    cog.bot, cog.engine, cog._listening = bot, NS(dispatch=dispatched.append), lambda guild, kind: True
    for member_id, age in ((5, timedelta(hours=2)), (6, timedelta(days=30))):
        asyncio.run(cog.on_member_join(NS(id=member_id, bot=False, guild=NS(id=1), created_at=datetime.now(timezone.utc) - age)))
    assert dispatched == [("member_join", 6)]


def test_the_member_who_starts_a_lockdown_is_still_greeted_whichever_listener_runs_first(storage):
    """F-23: the decision is made once per join, so a lockdown that this very
    join starts does not stop its greeting (anti-raid does not kick them)."""
    from cogs.antiraid import AntiRaid
    from cogs.welcome import Welcome
    from tests.test_welcome import _member

    dms = []
    member, sent = _member(dms)
    member.id, member.created_at = 5, datetime.now(timezone.utc) - timedelta(days=400)
    update_guild_settings(storage, 1, {"antiraid_enabled": True, "antiraid_join_limit": 1, "welcome_enabled": True, "welcome_channel_ids": ["7"],
                                       "join_message": "Welcome {name}!", "welcome_dm_message": "Hi {name}", "welcome_styles": ["text"]})
    bot = NS(storage_path=storage, user=NS(id=42), embeds=NS(warning_embed=lambda *a: None))
    raid = AntiRaid(bot)
    bot.get_cog = lambda name: raid if name == "AntiRaid" else None
    asyncio.run(raid.on_member_join(member))          # the limit is 1: this join starts a lockdown
    assert raid.tracker.remaining(1) > 0
    asyncio.run(Welcome(bot).on_member_join(member))
    assert sent and dms


def test_a_modules_manager_cannot_point_verification_at_an_admin_role(storage):
    from cogs.panel_bridge import BridgeError, PanelBridge

    helper = Member(10, "helper", [EVERYONE, JUNIOR])          # Manage Messages, no Manage Roles, no Administrator
    helper.display_name = "helper"
    me = Member(999, "bot", [EVERYONE, BOT_ROLE], bot=True)
    guild = make_guild(helper, me, roles=ROLES)
    update_guild_settings(storage, guild.id, {"access_modules_manage": "manage_messages"})   # an admin delegated the Modules area
    bridge = PanelBridge.__new__(PanelBridge)
    bridge.bot = NS(get_guild=lambda gid: guild, storage_path=storage)
    before = get_guild_settings(storage, guild.id)
    after = {**before, "verify_enabled": True, "verify_role_id": str(ADMIN.id)}
    with pytest.raises(BridgeError):
        bridge._may_change(guild.id, helper.id, before, after)


def test_verification_role_refuses_a_role_above_the_admin_setting_it(storage):
    from cogs.verification import Verification

    admin = Member(12, "admin", [EVERYONE, ADMIN])
    me = Member(999, "bot", [EVERYONE, BOT_ROLE], bot=True)
    guild = make_guild(admin, me, roles=ROLES)
    cog = Verification(make_bot(storage))
    interaction = make_interaction(guild, admin)
    asyncio.run(Verification.set_role.callback(cog, interaction, HEAD_ADMIN, 0))
    assert get_guild_settings(storage, guild.id).get("verify_role_id") != str(HEAD_ADMIN.id)


def test_a_join_automation_cannot_give_every_newcomer_a_moderation_role(storage):
    from utils.automations.access import editor_problems

    admin = Member(12, "admin", [EVERYONE, ADMIN])
    me = Member(999, "bot", [EVERYONE, BOT_ROLE], bot=True)
    guild = make_guild(admin, me, roles=ROLES)
    rule = {"trigger": {"type": "member_join", "options": {}}, "conditions": [],
            "steps": [{"type": "add_role", "options": {"role": str(SENIOR.id)}}]}
    assert editor_problems(guild, admin, rule)


# ---------------------------------------------------------------- schedules, stickies, starboard

def test_scheduled_pings_need_the_creators_mention_everyone_permission(storage):
    from cogs.schedules import Schedules

    sent = []

    class Channel:
        id, mention = 7, "<#7>"

        def permissions_for(self, member):
            return discord.Permissions(send_messages=True, mention_everyone=False)

        async def send(self, content, allowed_mentions=None):
            sent.append(allowed_mentions)

    channel = Channel()
    guild = NS(id=1, get_channel=lambda cid: channel if cid == 7 else None)
    replies = []

    async def reply(interaction, title, text, ephemeral=False):
        replies.append(title)

    cog = Schedules(NS(storage_path=storage, get_guild=lambda gid: guild, embeds=NS(success_interaction=reply, error_interaction=reply),
                       config=NS(website_url="")))
    update_guild_settings(storage, 1, {"schedules_enabled": True})
    interaction = NS(guild=guild, user=NS(id=10))
    asyncio.run(Schedules.add.callback(cog, interaction, channel, "@everyone free stuff", "1m"))
    asyncio.run(cog.run_due(datetime.now(timezone.utc) + timedelta(minutes=5)))
    assert not sent or not sent[0].everyone


def test_two_queued_sticky_reposts_leave_a_single_copy(storage):
    from cogs.stickies import Stickies

    live = set()

    class Channel:
        id = 7

        def get_partial_message(self, message_id):
            async def delete():
                live.discard(message_id)
            return NS(delete=delete)

        async def send(self, content=None, **kwargs):
            await asyncio.sleep(0)
            message_id = 1000 + len(live) + len(sent)
            sent.append(message_id)
            live.add(message_id)
            return NS(id=message_id)

    sent = []
    cog = Stickies(NS(storage_path=storage, user=NS(id=42), embeds=None))
    sticky_store.set_sticky(storage, 1, 7, "read the rules", 9)

    async def burst():
        channel = Channel()
        await cog.post(channel, sticky_store.get(storage, 7))
        # on_message reads the row before taking the lock, so both see the same last_message_id
        first, second = sticky_store.get(storage, 7), sticky_store.get(storage, 7)
        await asyncio.gather(cog.post(channel, first), cog.post(channel, second))

    asyncio.run(burst())
    assert len(live) == 1


def _starboard(storage, *, source_private=False):
    from cogs.starboard import Starboard

    posted = []

    class TextChannel(discord.TextChannel):
        __slots__ = ("_id", "_ow")

        def __init__(self, channel_id):
            self._id, self._ow = channel_id, {}

        @property
        def overwrites(self):
            return self._ow

        def overwrites_for(self, target):
            return self._ow.get(target, discord.PermissionOverwrite())

        @property
        def id(self):
            return self._id

        @property
        def mention(self):
            return f"<#{self._id}>"

        def is_nsfw(self):
            return False

        async def send(self, content=None, embed=None, **kwargs):
            await asyncio.sleep(0)
            posted.append(content)
            return NS(id=5000 + len(posted))

        async def fetch_message(self, message_id):
            await asyncio.sleep(0)
            return message

    board, source = TextChannel(20), TextChannel(21)
    everyone = Role(1, "@everyone", 0, discord.Permissions(view_channel=True), default=True)
    source._ow = {everyone: discord.PermissionOverwrite(view_channel=False)} if source_private else {}
    author = NS(id=5, display_avatar=NS(url="https://cdn.example/a.png"), __str__=lambda: "author")
    message = NS(id=77, content="staff only: ban list", author=author, attachments=[], jump_url="https://discord.com/channels/1/21/77",
                 created_at=datetime.now(timezone.utc), channel=source, reactions=[NS(emoji="⭐", count=3)])
    guild = NS(id=1, get_channel={20: board, 21: source}.get, get_thread=lambda cid: None, default_role=everyone)
    cog = Starboard(NS(storage_path=storage, get_guild=lambda gid: guild, embeds=NS(create=lambda **kw: discord.Embed(), field=lambda *a: None)))
    update_guild_settings(storage, 1, {"starboard_enabled": True, "starboard_channel_id": "20", "starboard_threshold": 3})
    payload = NS(guild_id=1, channel_id=21, message_id=77, emoji="⭐")
    return cog, payload, posted


def test_two_star_events_at_once_post_a_message_once(storage):
    cog, payload, posted = _starboard(storage)

    async def both():
        await asyncio.gather(cog._handle_star_change(payload), cog._handle_star_change(payload))

    asyncio.run(both())
    assert len(posted) == 1


def test_starboard_does_not_repost_from_a_hidden_channel(storage):
    cog, payload, posted = _starboard(storage, source_private=True)
    asyncio.run(cog._handle_star_change(payload))
    assert posted == []


def test_starboard_reposts_from_a_hidden_channel_when_the_server_asks(storage):
    cog, payload, posted = _starboard(storage, source_private=True)
    update_guild_settings(storage, 1, {"starboard_include_private": True})
    asyncio.run(cog._handle_star_change(payload))
    assert len(posted) == 1
