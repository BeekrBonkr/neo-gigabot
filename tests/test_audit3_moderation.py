"""Audit 3 (2026-12-03), area MOD: tickets, forms, moderation, permissions and
scam filtering, after the node editor v2 work.

Tests marked xfail(strict=True) demonstrate a finding and start passing once it
is fixed; the others pin fixes and behavior that had no test before.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord
import pytest

from modfakes import Member, Role, make_bot, make_guild, make_interaction
from utils import forms
from utils.settings import update_guild_settings

EVERYONE = Role(1, "@everyone", 0, default=True)
VERIFIED = Role(2, "Verified", 1)
HELPER = Role(3, "Helper", 3, discord.Permissions(manage_messages=True, kick_members=True))
ADMIN = Role(5, "Admin", 6, discord.Permissions(administrator=True))
BOT_ROLE = Role(4, "Bot", 9, discord.Permissions(manage_roles=True))
ROLES = (EVERYONE, VERIFIED, HELPER, ADMIN, BOT_ROLE)


def graph_rule(trigger, options, nodes):
    links = [{"from": "trigger", "port": "next", "to": nodes[0]["id"], "toPort": "in"}]
    links += [{"from": a["id"], "port": "next", "to": b["id"], "toPort": "in"} for a, b in zip(nodes, nodes[1:])]
    return {"v": 2, "trigger": {"type": trigger, "options": options}, "nodes": nodes, "links": links}


def server():
    admin = Member(12, "admin", [EVERYONE, ADMIN])
    me = Member(999, "bot", [EVERYONE, BOT_ROLE], bot=True)
    return make_guild(admin, me, roles=ROLES), admin, me


# ---------------------------------------------------------------- automations meet moderation

def test_a_join_graph_cannot_give_every_newcomer_a_moderation_role():
    """The audit 2 fix (F-94) holds for version 2 graphs, not only for old step lists."""
    from utils.automations.access import editor_problems

    guild, admin, _ = server()
    rule = graph_rule("member_join", {}, [{"id": "s1", "type": "add_role", "options": {"role": str(HELPER.id)}}])
    assert any("moderation permissions" in p for p in editor_problems(guild, admin, rule))


@pytest.mark.parametrize("trigger", ["timeout_started", "member_banned", "thread_created", "channel_created", "schedule"])
def test_new_events_count_as_events_anyone_can_cause(trigger):
    """New events are not on the staff-only list, so they can't hand out moderation roles either."""
    from utils.automations.access import editor_problems

    guild, admin, _ = server()
    rule = graph_rule(trigger, {}, [{"id": "s1", "type": "add_role", "options": {"role": str(HELPER.id)}}])
    assert any("moderation permissions" in p for p in editor_problems(guild, admin, rule))


def test_a_role_any_member_can_get_cannot_chain_into_a_moderation_role():
    from utils.automations.access import editor_problems

    guild, admin, _ = server()
    # "When a member gets Verified, give them Helper": Verified comes from the Verify button, a role menu or a reaction role
    rule = graph_rule("role_added", {"roles": [str(VERIFIED.id)]}, [{"id": "s1", "type": "add_role", "options": {"role": str(HELPER.id)}}])
    assert any("moderation permissions" in p for p in editor_problems(guild, admin, rule))


def _automations_cog(storage, monkeypatch):
    import cogs.automations as automations_cog

    seen = []
    cog = automations_cog.Automations.__new__(automations_cog.Automations)
    cog.bot = NS(storage_path=storage, user=NS(id=999))
    cog.executor = automations_cog.DiscordExecutor(cog.bot)
    cog.engine = NS(dispatch=seen.append, wanted=lambda guild_id, kind: True)
    monkeypatch.setattr(automations_cog, "module_enabled", lambda *a, **k: True)
    monkeypatch.setattr(automations_cog.store, "index", lambda storage_path: {4242})
    return cog, seen


def test_a_verify_press_reaches_role_added_automations_as_a_members_own_action(storage, monkeypatch):
    """Why MOD-1 matters: the role the Verify button gives is not marked as the bot's own action."""
    cog, seen = _automations_cog(storage, monkeypatch)
    guild, _, _ = server()
    before = NS(guild=guild, id=50, roles=[EVERYONE], premium_since=None, timed_out_until=None, nick=None, name="newbie", mention="<@50>")
    after = NS(guild=guild, id=50, roles=[EVERYONE, VERIFIED], premium_since=None, timed_out_until=None, nick=None, name="newbie", mention="<@50>")
    asyncio.run(cog.on_member_update(before, after))
    assert [(e.type, e.by_bot) for e in seen] == [("role_added", False)]


def test_a_ticket_thread_the_bot_opens_counts_as_the_bots_own(storage, monkeypatch):
    cog, seen = _automations_cog(storage, monkeypatch)
    guild, _, me = server()
    thread = NS(guild=guild, owner=me, owner_id=me.id, id=7000, name="🔴 Help - robin", mention="<#7000>",
                parent=NS(id=11, name="tickets"), category=None)
    asyncio.run(cog.on_thread_create(thread))
    assert [(e.type, e.by_bot) for e in seen] == [("thread_created", True)]


def test_a_timeout_from_a_command_reaches_timeout_started(storage, monkeypatch):
    cog, seen = _automations_cog(storage, monkeypatch)
    guild, _, _ = server()
    later = datetime.now(timezone.utc) + timedelta(minutes=10)
    before = NS(guild=guild, id=50, roles=[EVERYONE], premium_since=None, timed_out_until=None, nick=None, name="m", mention="<@50>")
    after = NS(guild=guild, id=50, roles=[EVERYONE], premium_since=None, timed_out_until=later, nick=None, name="m", mention="<@50>")
    asyncio.run(cog.on_member_update(before, after))
    assert [(e.type, e.by_bot) for e in seen] == [("timeout_started", False)]


def test_a_failed_automation_kick_takes_back_its_dm(storage):
    import cogs.automations as automations_cog
    from cogs.moderation import Moderation

    target = Member(50, "target", [EVERYONE, VERIFIED])
    admin = Member(12, "admin", [EVERYONE, ADMIN])
    me = Member(999, "bot", [EVERYONE, BOT_ROLE], bot=True)
    guild = make_guild(target, admin, me, roles=ROLES)

    async def kick(reason=None):
        raise discord.HTTPException(NS(status=500, reason="x"), "Discord broke")

    target.kick = kick
    bot = make_bot(storage)
    moderation = Moderation(bot)

    async def log(*a, **k):
        return None

    moderation._log_mod_action = log
    bot.get_cog = lambda name: moderation if name == "Moderation" else None
    executor = automations_cog.DiscordExecutor(bot)
    event = NS(objects={"guild": guild, "member": target}, values={})
    automation = {"id": 1, "name": "Kick spammers", "updated_by": str(admin.id)}
    with pytest.raises(Exception):
        asyncio.run(executor._moderate("kick_member", {"reason": "spam", "notify": True}, event, automation, lambda s: s))
    assert len(target.dms) == 2, "the kick notice went out and nothing took it back"


def test_anonymous_form_answers_reach_automations_without_a_member():
    from utils.automations import hooks

    sent = []
    guild = NS(id=4242, get_member=lambda uid: NS(id=uid))
    original = hooks._send
    hooks._send = lambda bot, kind, guild, **kw: sent.append(kw)
    try:
        hooks.form_submitted(None, guild, {"id": 1, "title": "Report", "options": {"anonymous": True}}, 50)
        hooks.form_submitted(None, guild, {"id": 2, "title": "Signup", "options": {"anonymous": False}}, 50)
    finally:
        hooks._send = original
    assert sent[0]["member"] is None and sent[1]["member"].id == 50


# ---------------------------------------------------------------- /schedule moved to automations

def test_schedule_commands_only_point_at_automations(storage):
    from cogs.schedules import Schedules

    guild, admin, _ = server()
    told = []

    async def respond(interaction, embed=None, ephemeral=False):
        told.append((embed.title, ephemeral))

    bot = make_bot(storage)
    bot.embeds.respond = respond
    cog = Schedules(bot)
    for command in (Schedules.add, Schedules.list_schedules, Schedules.remove):
        asyncio.run(command.callback(cog, make_interaction(guild, admin)))
    assert told == [("Moved to Automations", True)] * 3


def test_the_old_website_schedules_route_changes_nothing(storage, monkeypatch):
    """Audit 3 UX-68: scheduled actions live in automations now, so the old route can't delete what was moved."""
    from aiohttp.test_utils import TestClient, TestServer
    from test_panel_reactionroles import AUTH, GUILD_ID, _world
    from utils import schedules as schedule_store

    cog, _ = _world(storage)

    async def go():
        async with TestClient(TestServer(cog.build_app())) as client:
            for action in ("add", "remove"):
                answer = await client.post(f"/v1/guilds/{GUILD_ID}/schedules", headers=AUTH, json={"user_id": "1", "action": action, "id": "1"})
                assert answer.status == 410 and "When the schedule fires" in (await answer.json())["error"]

    removed = []
    monkeypatch.setattr(schedule_store, "remove", lambda *a, **k: removed.append(a))
    asyncio.run(go())
    assert removed == []



def test_a_stored_schedule_becomes_a_switched_on_automation_and_its_row_goes(storage):
    from utils import schedules as old
    from utils.automations import migrate_schedules, store

    old.ensure_table(storage)
    with store.connect(storage) as connection:
        connection.execute(
            "INSERT INTO scheduled_messages (guild_id, channel_id, content, next_run_at, interval_minutes, created_by, action, options) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (4242, 10, "Game night!", "2027-01-01T18:00:00+00:00", 1440, 12, "message", "{}"),
        )
    made = migrate_schedules.migrate(storage)
    assert len(made) == 1 and old.list_for_guild(storage, 4242) == []
    saved = store.get(storage, 4242, made[0])
    trigger = saved["rule"]["trigger"]
    assert saved["enabled"] and trigger["type"] == "schedule"
    assert (trigger["options"]["every"], trigger["options"]["at"], trigger["options"]["timezone"]) == ("daily", "18:00", "UTC")
    sends = [n for n in saved["rule"]["nodes"] if n["type"] == "send_message"]
    assert sends and sends[0]["options"]["ping_roles"] is False     # pings were never on for it
    assert migrate_schedules.migrate(storage) == []                  # runs once


# ---------------------------------------------------------------- starboard (F-95 follow-up)

def _starboard(storage, *, everyone_base, source_overwrites, board_overwrites):
    from cogs.starboard import Starboard

    posted = []

    class TextChannel(discord.TextChannel):
        __slots__ = ("_id", "_ow")

        def __init__(self, channel_id, overwrites):
            self._id, self._ow = channel_id, overwrites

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
            posted.append(content)
            return NS(id=5000 + len(posted))

        async def fetch_message(self, message_id):
            return message

    everyone = Role(1, "@everyone", 0, discord.Permissions(view_channel=everyone_base), default=True)
    members = Role(2, "Verified", 1, discord.Permissions(view_channel=True))
    board = TextChannel(20, board_overwrites(everyone, members))
    source = TextChannel(21, source_overwrites(everyone, members))
    author = NS(id=5, display_avatar=NS(url="https://cdn.example/a.png"), __str__=lambda: "author")
    message = NS(id=77, content="great clip", author=author, attachments=[], jump_url="https://discord.com/channels/1/21/77",
                 created_at=datetime.now(timezone.utc), channel=source, reactions=[NS(emoji="⭐", count=3)])
    guild = NS(id=1, get_channel={20: board, 21: source}.get, get_thread=lambda cid: None, default_role=everyone)
    cog = Starboard(NS(storage_path=storage, get_guild=lambda gid: guild, embeds=NS(create=lambda **kw: discord.Embed(), field=lambda *a: None)))
    update_guild_settings(storage, 1, {"starboard_enabled": True, "starboard_channel_id": "20", "starboard_threshold": 3})
    return cog, NS(guild_id=1, channel_id=21, message_id=77, emoji="⭐"), posted


def test_starboard_still_skips_a_staff_channel(storage):
    cog, payload, posted = _starboard(storage, everyone_base=True,
                                      source_overwrites=lambda e, m: {e: discord.PermissionOverwrite(view_channel=False)},
                                      board_overwrites=lambda e, m: {})
    asyncio.run(cog._handle_star_change(payload))
    assert posted == []


def test_starboard_works_in_a_server_closed_to_unverified_accounts(storage):
    # the setup /verification recommends: @everyone sees nothing, Verified sees the community channels and the starboard
    cog, payload, posted = _starboard(storage, everyone_base=False,
                                      source_overwrites=lambda e, m: {m: discord.PermissionOverwrite(view_channel=True)},
                                      board_overwrites=lambda e, m: {m: discord.PermissionOverwrite(view_channel=True)})
    asyncio.run(cog._handle_star_change(payload))
    assert len(posted) == 1


def test_starboard_in_a_closed_server_still_skips_a_channel_members_cannot_see(storage):
    # @everyone sees nothing, Verified sees the starboard but not the source (a staff channel)
    cog, payload, posted = _starboard(storage, everyone_base=False,
                                      source_overwrites=lambda e, m: {m: discord.PermissionOverwrite(view_channel=False)},
                                      board_overwrites=lambda e, m: {m: discord.PermissionOverwrite(view_channel=True)})
    asyncio.run(cog._handle_star_change(payload))
    assert posted == []


# ---------------------------------------------------------------- reaction roles and role menus

def _reaction_roles(storage):
    from cogs.reactionroles import ReactionRoles

    helper_role = Role(3, "Helper", 3, discord.Permissions(manage_messages=True, kick_members=True))
    mod = Member(12, "mod", [EVERYONE, Role(6, "Mods", 6, discord.Permissions(manage_roles=True))])
    me = Member(999, "bot", [EVERYONE, BOT_ROLE], bot=True)
    guild = make_guild(mod, me, roles=(*ROLES, helper_role))
    reactions = []

    async def add_reaction(emoji):
        reactions.append(emoji)

    message = NS(id=300, channel=NS(id=30), add_reaction=add_reaction)
    return ReactionRoles(make_bot(storage)), guild, mod, message, helper_role


def test_role_menus_refuse_a_moderation_role(storage):
    from cogs.rolemenus import RoleMenus
    from utils.rolemenus import RoleMenuError

    _, guild, mod, _, helper_role = _reaction_roles(storage)
    with pytest.raises(RoleMenuError, match="moderation"):
        RoleMenus(make_bot(storage))._check_roles(guild, mod, [helper_role.id])


def test_reaction_roles_refuse_a_moderation_role(storage):
    cog, guild, mod, message, helper_role = _reaction_roles(storage)
    result = asyncio.run(cog._add_one(message, guild, "👍", helper_role, mod))
    assert result.startswith("❌")


def test_the_panel_refuses_a_moderation_role_as_a_reaction_role(storage):
    from cogs.panel_bridge import PanelBridge

    _, guild, mod, _, helper_role = _reaction_roles(storage)
    assert "moderation" in PanelBridge._rr_role_problem(guild, helper_role, mod)


def test_a_reaction_role_that_later_gained_moderation_permissions_is_not_given(storage):
    from utils.reactionroles import add_mapping

    cog, guild, mod, message, helper_role = _reaction_roles(storage)
    add_mapping(storage, guild.id, message.id, message.channel.id, "👍", helper_role.id)  # mapped before the role changed
    cog.bot.get_guild = lambda gid: guild
    member = Member(40, "sam", [EVERYONE])
    asyncio.run(cog.on_raw_reaction_add(NS(guild_id=guild.id, member=member, message_id=message.id, emoji="👍")))
    assert helper_role not in member.roles


# ---------------------------------------------------------------- tickets (F-76 follow-up)

def test_ticket_answers_sent_at_once_still_open_one_ticket(storage):
    from test_audit2_forms import make_ticket_form, service_for, ticket_world
    from test_forms_bridge import GUILD, ROBIN, run

    async def scenario(w, get, post):
        made = ticket_world(w)
        create = w.guild.create_text_channel

        async def slow_create(*args, **kwargs):
            await asyncio.sleep(0)       # creating a channel is an API call: other work runs meanwhile
            return await create(*args, **kwargs)

        w.guild.create_text_channel = slow_create
        form_id = await make_ticket_form(w, post)
        service = service_for(w)

        async def answer(n):
            try:
                await service.respond(w.guild, service.get(GUILD, form_id), ROBIN, "robin", {"q1": "A question", "q2": f"help {n}"}, via="discord")
            except forms.FormError:
                pass

        await asyncio.gather(*(answer(n) for n in range(5)))   # five pop-ups opened earlier, sent together
        assert len(made) == 1, f"{len(made)} ticket channels for one member with a limit of 1"

    run(storage, scenario)


def test_a_ticket_withdrawn_on_the_website_is_closed_with_its_transcript_first(storage):
    """F-75 as the owner decided it: withdrawing closes the ticket, then removes the response."""
    from test_audit2_forms import make_ticket_form, service_for, ticket_world
    from test_forms_bridge import GUILD, ROBIN, run

    async def scenario(w, get, post):
        made = ticket_world(w)
        form_id = await make_ticket_form(w, post)
        service = service_for(w)
        answered = await service.respond(w.guild, service.get(GUILD, form_id), ROBIN, "robin", {"q1": "A question", "q2": "help"}, via="discord")
        gone = await service.withdraw(w.guild, service.get(GUILD, form_id), answered["response_id"], ROBIN)
        assert gone["ticket_closed"] and made[0].deleted
        assert forms.get_response(storage, GUILD, answered["response_id"]) is None

    run(storage, scenario)
