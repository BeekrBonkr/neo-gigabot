"""Audit 2 (2026-12-03), area PNL: the bot side of the panel bridge.

Passing tests cover behavior with no test before. xfail(strict) tests show a finding
and start passing once it is fixed."""

from __future__ import annotations

import asyncio
import functools
from types import SimpleNamespace as NS

import discord
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from cogs.panel_bridge import PanelBridge
from test_panel_bridge import _music_world
from utils.settings import get_guild_settings, update_guild_settings
from utils.warnings import add_warning, list_warnings

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
GUILD = 77
OWNER, ADMIN, HELPER, MEMBER = 1, 4, 6, 7


@functools.total_ordering
class Role:
    """Just enough of discord.Role for hierarchy checks."""

    def __init__(self, role_id, position, **permissions):
        self.id, self.position, self.name = role_id, position, f"role{role_id}"
        self.permissions = discord.Permissions(**permissions)
        self.managed = False

    def is_default(self):
        return self.position == 0

    def __eq__(self, other):
        return isinstance(other, Role) and self.position == other.position

    def __lt__(self, other):
        return self.position < other.position

    def __hash__(self):
        return hash(self.id)


LOW = Role(800, 1)
ADMIN_ROLE = Role(900, 5, administrator=True)
BOT_ROLE = Role(990, 9, administrator=True)


def _world(storage):
    def person(uid, top, **permissions):
        return NS(id=uid, display_name=f"m{uid}", display_avatar=None, mention=f"<@{uid}>", roles=[top], top_role=top,
                  guild_permissions=discord.Permissions(**permissions), is_timed_out=lambda: False, timed_out_until=None, joined_at=None)

    people = {
        OWNER: person(OWNER, BOT_ROLE), ADMIN: person(ADMIN, ADMIN_ROLE, administrator=True),
        HELPER: person(HELPER, LOW, manage_messages=True), MEMBER: person(MEMBER, LOW),
    }
    roles = {r.id: r for r in (LOW, ADMIN_ROLE, BOT_ROLE)}
    guild = NS(id=GUILD, name="Server", owner_id=OWNER, get_member=people.get, members=list(people.values()), icon=None, member_count=4,
               me=NS(guild_permissions=discord.Permissions.all(), joined_at=None, top_role=BOT_ROLE), channels=[], roles=list(roles.values()),
               text_channels=[], get_channel=lambda cid: None, get_role=roles.get, voice_client=None, premium_tier=0, banner=None,
               description=None, created_at=None, unavailable=False)
    bot = NS(storage_path=storage, guilds=[guild], voice_clients=[], get_guild=lambda gid: guild if gid == GUILD else None,
             user=NS(id=999), get_cog=lambda name: None, get_user=lambda uid: None)
    cog = PanelBridge(bot)
    cog._token = TOKEN
    return cog


def _run(cog, body):
    async def run():
        async with TestClient(TestServer(cog.build_app())) as client:
            return await body(client)
    return asyncio.run(run())


async def _put(client, storage, user_id=None, **changes):
    current = get_guild_settings(storage, GUILD)
    payload = {"settings": {**current, **changes}, **({"user_id": str(user_id)} if user_id else {})}
    return await client.put(f"/v1/guilds/{GUILD}/settings", headers=AUTH, json=payload)


# ---------- coverage ----------

def test_unknown_routes_and_preflights_get_401_without_the_token(storage):
    cog = _world(storage)

    async def body(client):
        return [
            (await client.get("/v1/no/such/route")).status,
            (await client.options("/v1/status", headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "PUT"})).status,
            (await client.put(f"/v1/guilds/{GUILD}/settings", json={"settings": {}})).status,
            (await client.get("/v1/status", headers={"Authorization": "Bearer " + "t" * 39})).status,
            (await client.get("/v1/status", headers={"Authorization": "Bearer é"})).status,  # non-ASCII: refused, not a 500
        ]

    assert _run(cog, body) == [401, 401, 401, 401, 401]


def test_lookalike_and_oversized_guild_ids_are_404_not_500(storage):
    cog = _world(storage)

    async def body(client):
        return [(await client.get(f"/v1/guilds/{raw}/members/{ADMIN}", headers=AUTH)).status
                for raw in ("%C2%B2", "9" * 5000, "-1")]

    assert _run(cog, body) == [404, 404, 404]


def test_a_delegated_modules_manager_saves_modules_but_not_the_access_keys(storage):
    cog = _world(storage)
    update_guild_settings(storage, GUILD, {"access_modules_manage": "manage_messages", "access_modules_view": "manage_messages"})

    async def body(client):
        return [
            (await _put(client, storage, HELPER, listen_to_bots=True)).status,
            (await _put(client, storage, HELPER, access_logs_view="manage_messages")).status,
            (await _put(client, storage, MEMBER, listen_to_bots=False)).status,
        ]

    assert _run(cog, body) == [200, 403, 403]


# ---------- findings ----------

def test_a_delegated_modules_manager_cannot_pick_a_role_above_their_own(storage):
    cog = _world(storage)
    update_guild_settings(storage, GUILD, {"access_modules_manage": "manage_messages", "access_modules_view": "manage_messages"})

    async def body(client):
        return (await _put(client, storage, HELPER, verify_role_id=str(ADMIN_ROLE.id))).status

    status = _run(cog, body)
    assert get_guild_settings(storage, GUILD)["verify_role_id"] != str(ADMIN_ROLE.id), status


def test_role_settings_follow_the_rank_rules_for_every_saver(storage):
    """F-79: an admin may not make a moderation role the verify role, nor a
    role above their own; the rank check covers the other role settings too."""
    cog = _world(storage)
    update_guild_settings(storage, GUILD, {"access_modules_manage": "manage_messages", "access_modules_view": "manage_messages"})
    MID = Role(850, 3)
    cog.bot.get_guild(GUILD).get_role = {r.id: r for r in (LOW, MID, ADMIN_ROLE, BOT_ROLE)}.get

    async def body(client):
        return [
            (await _put(client, storage, ADMIN, verify_role_id=str(ADMIN_ROLE.id))).status,     # elevated, and the admin's own rank
            (await _put(client, storage, ADMIN, verify_role_id=str(MID.id))).status,            # fine
            (await _put(client, storage, HELPER, music_djadmin_role_id=str(MID.id))).status,    # above the helper
            (await _put(client, storage, HELPER, automod_exempt_roles=[LOW.id])).status,        # the helper's own role
            (await _put(client, storage, OWNER, music_djadmin_role_id=str(ADMIN_ROLE.id))).status,
        ]

    assert _run(cog, body) == [403, 200, 403, 403, 200]
    assert get_guild_settings(storage, GUILD)["verify_role_id"] == str(MID.id)


def test_a_settings_save_keeps_changes_made_since_the_page_was_loaded(storage):
    # F-32: the website sends what it changed plus the values its page started from.
    cog = _world(storage)
    loaded = get_guild_settings(storage, GUILD)
    update_guild_settings(storage, GUILD, {"honeypot_enabled": True, "honeypot_channel_id": "123"})  # e.g. /honeypot setup meanwhile

    async def body(client):
        return (await client.put(f"/v1/guilds/{GUILD}/settings", headers=AUTH,
                                 json={"settings": {**loaded, "listen_to_bots": True}, "base": loaded, "user_id": str(ADMIN)})).status

    status = _run(cog, body)
    saved = get_guild_settings(storage, GUILD)
    assert (status, saved["honeypot_enabled"], saved["honeypot_channel_id"], saved["listen_to_bots"]) == (200, True, "123", True)


def test_a_settings_save_that_changes_a_setting_changed_meanwhile_is_refused(storage):
    # F-32: both sides changed the same setting: nothing is saved, and the panel learns which one.
    cog = _world(storage)
    loaded = get_guild_settings(storage, GUILD)
    update_guild_settings(storage, GUILD, {"honeypot_channel_id": "123"})

    async def body(client):
        response = await client.put(f"/v1/guilds/{GUILD}/settings", headers=AUTH, json={
            "settings": {"honeypot_channel_id": "456", "listen_to_bots": True},
            "base": {"honeypot_channel_id": loaded["honeypot_channel_id"], "listen_to_bots": loaded["listen_to_bots"]},
            "user_id": str(ADMIN)})
        return response.status, await response.json()

    status, answer = _run(cog, body)
    saved = get_guild_settings(storage, GUILD)
    assert status == 409 and answer["conflicts"] == ["honeypot_channel_id"]
    assert (saved["honeypot_channel_id"], saved["listen_to_bots"]) == ("123", loaded["listen_to_bots"])


def test_a_settings_save_to_the_value_already_set_meanwhile_is_not_a_conflict(storage):
    cog = _world(storage)
    loaded = get_guild_settings(storage, GUILD)
    update_guild_settings(storage, GUILD, {"honeypot_channel_id": "123"})

    async def body(client):
        return (await client.put(f"/v1/guilds/{GUILD}/settings", headers=AUTH, json={
            "settings": {"honeypot_channel_id": "123"}, "base": {"honeypot_channel_id": loaded["honeypot_channel_id"]}})).status

    assert _run(cog, body) == 200


def test_settings_refuse_a_channel_that_is_not_in_the_server(storage):
    cog = _world(storage)

    async def body(client):
        return (await _put(client, storage, ADMIN, mod_log_channel_id="700000000000000001")).status

    assert _run(cog, body) == 400


def test_settings_accept_the_servers_own_ids_and_keep_stale_ones(storage):
    # F-67: a role of the server is fine; an ID stored before (a deleted channel) never blocks a save.
    cog = _world(storage)
    update_guild_settings(storage, GUILD, {"mod_log_channel_id": "700000000000000001"})

    async def body(client):
        return [(await _put(client, storage, ADMIN, music_djadmin_role_id=str(LOW.id))).status,
                (await _put(client, storage, ADMIN, listen_to_bots=True)).status,
                (await _put(client, storage, ADMIN, automod_exempt_roles=["123456789012345678"])).status]

    assert _run(cog, body) == [200, 200, 400]


def test_data_delete_checks_the_acting_user_when_named(storage):
    # F-48: the website names who is deleting as actor_id (user_id is a record's key for some kinds).
    cog = _world(storage)
    warning_id = add_warning(storage, GUILD, MEMBER, ADMIN, "spam")

    async def body(client):
        async def delete(actor):
            return (await client.post("/v1/data/warnings/delete", headers=AUTH,
                                      json={"guild_id": str(GUILD), "id": str(warning_id), "actor_id": str(actor)})).status
        return await delete(MEMBER), await delete(HELPER), await delete(ADMIN)

    refused_member, refused_helper, allowed = _run(cog, body)
    assert (refused_member, refused_helper, allowed) == (403, 403, 200)
    assert not list_warnings(storage, GUILD, MEMBER)


def test_music_view_hides_a_channel_the_member_cannot_see(storage):
    make_client, _state, voice = _music_world(storage)
    voice.channel.permissions_for = lambda member: NS(view_channel=member.id != 2, connect=member.id != 2)

    async def run():
        async with make_client() as client:
            return await (await client.get("/v1/guilds/77/music?user_id=2", headers=AUTH)).json()

    view = asyncio.run(run())
    assert view["session"] is None or "Lounge" not in str(view["session"])
    assert "Lounge" not in str(view)  # nor in the reason (F-53)


def test_an_unexpected_error_answers_a_generic_500_and_keeps_the_detail_in_the_log(storage, caplog):
    # F-102: the panel may show the bridge's error text to a member; the exception belongs in the log.
    cog = _world(storage)

    def broken(request):
        raise RuntimeError("database is locked at /home/x/storage/settings.db")

    cog.h_settings_get = broken

    async def body(client):
        response = await client.get(f"/v1/guilds/{GUILD}/settings", headers=AUTH)
        return response.status, await response.json()

    status, answer = _run(cog, body)
    assert status == 500 and "RuntimeError" not in answer["error"] and "/home/" not in answer["error"]
    assert "database is locked" in caplog.text



class _LiveLikeServer(TestServer):
    """The bridge's own runner keeps aiohttp's default: a handler is not cancelled when its client goes away."""

    async def _make_runner(self, handler_cancellation=False, **kwargs):
        return web.AppRunner(self.app, handler_cancellation=False, **kwargs)


def test_a_closed_stream_frees_its_slot_at_once(storage, monkeypatch):
    # F-46: the loop notices a browser that went away without waiting for the next write.
    import cogs.panel_bridge as bridge_module

    monkeypatch.setattr(bridge_module, "STREAM_TICK_SECONDS", 0.01)
    make_client, _state, _voice = _music_world(storage)

    async def run():
        async with make_client() as first:
            cog = next(r.handler.__self__ for r in first.server.app.router.routes() if hasattr(r.handler, "__self__"))
        async with TestClient(_LiveLikeServer(cog.build_app())) as client:
            response = await client.get("/v1/guilds/77/music/events?user_id=1", headers=AUTH)
            await asyncio.wait_for(response.content.readline(), timeout=2)
            assert cog._streams.get(1)
            response.close()
            for _ in range(100):  # the heartbeat is 15 s away; the slot must be free well before that
                if not cog._streams.get(1):
                    return True
                await asyncio.sleep(0.01)
            return False

    assert asyncio.run(run())


def test_status_names_the_storage_path_and_the_build(storage):
    # F-52: a panel compares these with its own BOT_DIR and PANEL_BETA.
    cog = _world(storage)
    cog.bot.latency, cog.bot.start_time, cog.bot.users, cog.bot.extensions, cog.bot.activity = 0.05, None, [], {}, None
    cog.bot.is_ready = lambda: True
    cog.bot.config = NS(owner_id=OWNER, beta=True, weather_enabled=False, giphy_enabled=False, support_server_invite="")
    cog.bot.application_id = None
    cog.bot.user = NS(id=999, display_avatar=None, __str__=None)
    cog.bot.boot_commit = {"sha": "a" * 40, "subject": "Music: a fix", "url": "https://github.com/o/r/commit/" + "a" * 40}

    async def body(client):
        return await (await client.get("/v1/status", headers=AUTH)).json()

    status = _run(cog, body)
    assert status["storage_path"] == str(storage.resolve()) and status["beta"] is True
    assert status["commit"]["sha"] == "a" * 40  # the commit the bot started from, for Operations


def test_the_server_list_hides_music_in_a_channel_the_member_cannot_see(storage):
    make_client, _state, voice = _music_world(storage)
    voice.channel.permissions_for = lambda member: NS(view_channel=member.id != 2, connect=member.id != 2)

    async def run():
        async with make_client() as client:
            hidden = await (await client.get("/v1/users/2/guilds", headers=AUTH)).json()
            shown = await (await client.get("/v1/users/1/guilds", headers=AUTH)).json()
            return hidden["guilds"][0], shown["guilds"][0]

    hidden, shown = asyncio.run(run())
    assert hidden["voice_active"] is False and hidden["voice_channel"] is None and hidden["now_playing"] is None
    assert shown["voice_channel"] == "Lounge"


def test_streams_of_one_guild_share_the_session_built_each_tick(storage, monkeypatch):
    # F-54: one build per guild per tick, however many players are open.
    import cogs.panel_bridge as bridge_module

    make_client, state, _voice = _music_world(storage)

    async def run():
        async with make_client() as client:
            cog = next(r.handler.__self__ for r in client.server.app.router.routes() if hasattr(r.handler, "__self__"))
            guild = cog.bot.get_guild(77)
            built = []
            original = cog._music_session
            cog._music_session = lambda g: built.append(g.id) or original(g)
            first, key = cog._shared_session(guild)
            again, same_key = cog._shared_session(guild)
            assert len(built) == 1 and again is first and same_key == key
            monkeypatch.setattr(bridge_module, "STREAM_TICK_SECONDS", 0)  # the next tick
            state.queue.popleft()
            changed, new_key = cog._shared_session(guild)
            assert len(built) == 2 and new_key != key and changed["queue_length"] == 2

    asyncio.run(run())


def test_the_ban_lookup_for_appeal_forms_is_remembered_for_a_minute():
    # F-55: each view of an appeal form asks Discord at most once a minute per person.
    from utils import forms_service

    asked = []

    async def fetch_ban(target):
        asked.append(target.id)
        raise discord.NotFound(NS(status=404, reason="Not Found"), "Unknown Ban")

    guild = NS(id=4242, fetch_ban=fetch_ban)

    async def run():
        return [await forms_service._is_banned(guild, 5) for _ in range(5)]

    forms_service._ban_lookups.pop((4242, 5), None)
    assert asyncio.run(run()) == [False] * 5 and asked == [5]
