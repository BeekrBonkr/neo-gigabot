"""Bans on servers and people (owner decisions 2026-12-03): the store, the gate
in front of every interaction, leaving servers, keeping their data, and the bridge."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import discord
import pytest
from aiohttp.test_utils import TestClient, TestServer

from cogs.bans import Bans, interaction_ids
from utils import bans, departures
from tests.test_automations_bridge import AUTH, world

OWNER = 111111111111111111
BAD = 222222222222222222
GOOD = 333333333333333333
SERVER = 444444444444444444
OTHER_SERVER = 555555555555555555


@pytest.fixture(autouse=True)
def fresh_cache():
    bans.clear_cache()
    yield
    bans.clear_cache()


def test_the_store_bans_lifts_and_protects(storage):
    assert bans.all_bans(storage) == []
    found = bans.ban(storage, "user", str(BAD), reason="Spam", created_by=OWNER)
    assert found["kind"] == "user" and found["target_id"] == BAD and found["reason"] == "Spam"
    assert bans.user_ban(storage, BAD) and not bans.user_ban(storage, GOOD)
    bans.ban(storage, "server", SERVER, reason="Raids")
    assert bans.server_ban(storage, SERVER)["reason"] == "Raids"
    assert bans.server_ban(storage, OTHER_SERVER, owner_id=BAD)["kind"] == "user"  # a banned owner's server
    assert bans.server_ban(storage, OTHER_SERVER, owner_id=GOOD) is None
    bans.ban(storage, "user", BAD, reason="Spam again")  # banning again updates the reason
    assert [b["reason"] for b in bans.all_bans(storage) if b["kind"] == "user"] == ["Spam again"]
    bans.clear_cache()  # survives a restart
    assert bans.user_ban(storage, BAD)["reason"] == "Spam again" and bans.banned_user_ids(storage) == [str(BAD)]
    with pytest.raises(bans.BanError, match="can't be banned"):
        bans.ban(storage, "user", OWNER, protected={OWNER})
    with pytest.raises(bans.BanError, match="long number"):
        bans.ban(storage, "user", "abc")
    with pytest.raises(bans.BanError):
        bans.ban(storage, "planet", BAD)
    assert bans.lift(storage, "user", BAD)["reason"] == "Spam again"
    assert bans.lift(storage, "user", BAD) is None and not bans.user_ban(storage, BAD)


class Guild:
    def __init__(self, gid, owner_id, name="Server"):
        self.id, self.owner_id, self.name, self.left = gid, owner_id, name, False
        self.owner = NS(id=owner_id, dms=[])

        async def send(text):
            self.owner.dms.append(text)

        self.owner.send = send

    async def leave(self):
        self.left = True


def make_cog(storage, guilds=()):
    guilds = list(guilds)
    bot = NS(storage_path=storage, config=NS(owner_id=OWNER, support_server_invite="https://discord.gg/help"), user=NS(id=999, name="Gigabot"),
             guilds=guilds, get_guild=lambda gid: next((g for g in guilds if g.id == gid), None), get_user=lambda uid: None)
    return Bans(bot)


def payload(user_id, guild_id=None, kind=2):
    data = {"type": kind, "id": "1", "token": "x", "data": {}}
    if guild_id:
        data["guild_id"] = str(guild_id)
        data["member"] = {"user": {"id": str(user_id)}}
    else:
        data["user"] = {"id": str(user_id)}
    return data


def test_the_gate_answers_banned_people_and_servers_before_anything_else(storage):
    bans.ban(storage, "user", BAD)
    bans.ban(storage, "server", SERVER)
    assert interaction_ids(payload(BAD, SERVER)) == (BAD, SERVER) and interaction_ids(payload(GOOD)) == (GOOD, None)

    async def go():
        cog = make_cog(storage)
        passed, refused = [], []
        cog._original_parser = passed.append

        async def refuse(data, kind):
            refused.append(kind)

        cog._refuse = refuse
        cog._gated_interaction(payload(GOOD, OTHER_SERVER))
        cog._gated_interaction(payload(BAD, OTHER_SERVER))  # a banned person in someone else's server
        cog._gated_interaction(payload(BAD))  # in DMs or the user-installed app
        cog._gated_interaction(payload(GOOD, SERVER, kind=3))  # a button in a banned server
        cog._gated_interaction(payload(BAD, kind=4))  # autocomplete: dropped without a word
        cog._gated_interaction(payload(OWNER, SERVER))  # the owner is never refused
        await asyncio.sleep(0)
        assert len(passed) == 2 and refused == ["user", "user", "server"]

    asyncio.run(go())


def test_a_banned_server_is_left_with_a_dm_and_keeps_its_data(storage):
    async def go():
        banned_owner, plain = Guild(SERVER, BAD, "Raiders"), Guild(OTHER_SERVER, GOOD, "Friends")
        cog = make_cog(storage, [banned_owner, plain])
        bans.ban(storage, "user", BAD, reason="Ran a scam")
        assert await cog.enforce() == 1
        assert banned_owner.left and not plain.left
        notice = banned_owner.owner.dms[0]
        assert "has left **Raiders**" in notice and "You have been banned" in notice and "Ran a scam" in notice and "discord.gg/help" in notice
        # added back: left again at once
        banned_owner.left = False
        await cog.on_guild_join(banned_owner)
        assert banned_owner.left
        # ownership moves to a banned person
        moved = Guild(OTHER_SERVER, BAD, "Friends")
        await cog.on_guild_update(plain, moved)
        assert moved.left

    asyncio.run(go())
    # leaving because of a ban doesn't start the 30 days before its data is deleted
    from cogs.upkeep import Upkeep

    upkeep = Upkeep.__new__(Upkeep)
    upkeep.bot = NS(storage_path=storage)
    asyncio.run(upkeep.on_guild_remove(NS(id=SERVER, owner_id=BAD)))
    asyncio.run(upkeep.on_guild_remove(NS(id=OTHER_SERVER, owner_id=GOOD)))
    assert set(departures.departed(storage)) == {OTHER_SERVER}
    # a server banned after it left isn't deleted either
    bans.ban(storage, "server", OTHER_SERVER)
    departures.bot_left(storage, OTHER_SERVER)
    assert departures.delete_departed(storage, set(), days=0) == []


def test_banning_starts_leaving_and_the_owner_cant_be_banned(storage):
    async def go():
        target = Guild(SERVER, GOOD)
        cog = make_cog(storage, [target])
        found = cog.ban_and_enforce("server", str(SERVER), reason="Abuse", created_by=OWNER)
        await asyncio.sleep(0.01)
        assert found["created_by"] == OWNER and target.left and "This server has been banned" in target.owner.dms[0]
        with pytest.raises(bans.BanError):
            cog.ban_and_enforce("user", str(OWNER))
        owners_server = Guild(OTHER_SERVER, OWNER)
        cog.bot.guilds.append(owners_server)
        bans.ban(storage, "server", OTHER_SERVER)
        await cog.enforce()
        assert not owners_server.left  # never leave the owner's own server

    asyncio.run(go())


def test_the_greeting_is_skipped_for_a_banned_server(storage, monkeypatch):
    from cogs.settings import Settings

    greeted = []
    cog = Settings.__new__(Settings)
    cog.bot = NS(storage_path=storage)

    async def introduce(guild):
        greeted.append(guild.id)

    monkeypatch.setattr(cog, "_introduce", introduce)
    bans.ban(storage, "server", SERVER)
    asyncio.run(cog.on_guild_join(NS(id=SERVER, owner_id=GOOD, me=None)))
    assert greeted == []


def test_the_bridge_refuses_banned_people_and_manages_bans(storage):
    w = world(storage)
    w.cog.bot.config.owner_id = OWNER
    banned_cog = make_cog(storage)
    w.cog.bot.get_cog = lambda name: banned_cog if name == "Bans" else None
    bans.ban(storage, "user", BAD, reason="Spam")

    async def go():
        async with TestClient(TestServer(w.cog.build_app())) as client:
            reply = await client.get(f"/v1/users/{BAD}/playlists", headers=AUTH)
            assert reply.status == 403 and (await reply.json())["banned"] is True
            reply = await client.post("/v1/guilds/77/automations", headers=AUTH, json={"user_id": str(BAD), "action": "save"})
            assert reply.status == 403
            reply = await client.get("/v1/guilds/77/music", headers=AUTH, params={"user_id": str(BAD)})
            assert reply.status == 403
            reply = await client.get(f"/v1/users/{GOOD}/playlists", headers=AUTH)
            assert reply.status != 403
            listed = await (await client.get("/v1/bans", headers=AUTH)).json()
            assert listed["banned_user_ids"] == [str(BAD)] and listed["bans"][0]["reason"] == "Spam" and listed["bans"][0]["owns"] == []
            made = await client.post("/v1/bans", headers=AUTH, json={"action": "ban", "kind": "server", "target_id": str(SERVER), "reason": "Raids", "created_by": str(OWNER)})
            assert made.status == 200 and "Banned server" in (await made.json())["detail"]
            bad = await client.post("/v1/bans", headers=AUTH, json={"action": "ban", "kind": "user", "target_id": str(OWNER)})
            assert bad.status == 400
            lifted = await client.post("/v1/bans", headers=AUTH, json={"action": "lift", "kind": "user", "target_id": str(BAD)})
            assert lifted.status == 200
            again = await client.post("/v1/bans", headers=AUTH, json={"action": "lift", "kind": "user", "target_id": str(BAD)})
            assert again.status == 404
            assert (await client.get(f"/v1/users/{BAD}/playlists", headers=AUTH)).status != 403

    asyncio.run(go())


def test_a_content_filter_ban_is_told_neutrally_with_the_appeal(storage):
    async def go():
        owned = Guild(SERVER, BAD, "Raiders")
        cog = make_cog(storage, [owned])
        cog.ban_and_enforce("user", BAD, source="content_filter", reason="Automatic: very sure it was sexual and showed a minor")
        await asyncio.sleep(0.05)
        notice = owned.owner.dms[0]
        assert owned.left and "refused by the content filter, and your access to" in notice and "was suspended" in notice
        assert "minor" not in notice and "sexual" not in notice and "can be wrong" in notice and "discord.gg/help" in notice

        sent = []

        class Person:
            id = BAD

            async def send(self, text):
                sent.append(text)

        assert await cog.notify_suspended(Person())
        assert sent[0].startswith("A picture you sent to **") and "minor" not in sent[0] and "discord.gg/help" in sent[0]
        cog.bot.config.support_server_invite = ""
        await cog.notify_suspended(Person())
        assert "contact the bot's owner" in sent[1]

        class Closed:
            id = BAD

            async def send(self, text):
                raise discord.Forbidden(NS(status=403, reason="Forbidden"), "Cannot send messages to this user")

        assert await cog.notify_suspended(Closed()) is False

    asyncio.run(go())


def _backdate(storage, table):
    import sqlite3

    with sqlite3.connect(storage / "settings.db") as connection:
        connection.execute(f"UPDATE {table} SET left_at = datetime('now', '-40 days')")


def test_a_banned_servers_forms_are_kept(storage):
    from cogs.forms import Forms
    from utils import forms

    form = forms.create_form(storage, SERVER, BAD, title="Applications")
    bans.ban(storage, "server", SERVER, reason="Raids")
    cog = Forms.__new__(Forms)
    cog.bot = NS(storage_path=storage)
    asyncio.run(cog.on_guild_remove(NS(id=SERVER, owner_id=GOOD)))
    forms.bot_left(storage, SERVER)  # noted before the ban, say
    _backdate(storage, "form_departures")
    assert forms.delete_departed(storage, present=set()) == []
    assert forms.get_form(storage, SERVER, form["id"]) is not None
    bans.lift(storage, "server", SERVER)  # lifted while the bot is still out: the usual 30 days start from the lift (audit 5, F-228)
    assert forms.delete_departed(storage, present=set()) == []
    _backdate(storage, "form_departures")
    assert forms.delete_departed(storage, present=set()) == [SERVER]


def test_lifting_a_ban_starts_the_grace_period(storage):
    from cogs.upkeep import Upkeep
    from utils import forms
    from utils.settings import create_guild_settings

    create_guild_settings(storage, SERVER)
    bans.ban(storage, "server", SERVER, reason="Raids")
    cog = Upkeep.__new__(Upkeep)
    cog.bot = NS(storage_path=storage)
    asyncio.run(cog.on_guild_remove(NS(id=SERVER, owner_id=GOOD)))  # left because of the ban: no note, data kept
    assert SERVER not in departures.departed(storage)
    bans.lift(storage, "server", SERVER)
    assert SERVER in departures.departed(storage)
    with departures.connect(storage) as connection:  # the forms count down too
        assert connection.execute("SELECT 1 FROM form_departures WHERE guild_id = ?", (SERVER,)).fetchone()
    forms.bot_returned(storage, SERVER)


def test_lifting_a_banned_owners_ban_starts_the_grace_period_of_their_servers(storage):
    from cogs.upkeep import Upkeep

    bans.ban(storage, "user", BAD, reason="Spam")
    bans.ban(storage, "server", OTHER_SERVER, reason="Raids")
    cog = Upkeep.__new__(Upkeep)
    cog.bot = NS(storage_path=storage)
    asyncio.run(cog.on_guild_remove(NS(id=SERVER, owner_id=BAD)))
    asyncio.run(cog.on_guild_remove(NS(id=OTHER_SERVER, owner_id=BAD)))  # banned twice over
    assert departures.departed(storage) == {}
    bans.lift(storage, "user", BAD)
    assert set(departures.departed(storage)) == {SERVER}  # the other is still banned on its own
    bans.lift(storage, "server", OTHER_SERVER)
    assert set(departures.departed(storage)) == {SERVER, OTHER_SERVER}


def test_background_work_is_kept_until_it_is_done(storage):
    async def go():
        target = Guild(SERVER, GOOD)
        cog = make_cog(storage, [target])
        cog.ban_and_enforce("server", str(SERVER), reason="Abuse")
        assert len(cog._tasks) == 1  # held while it runs, so it can't be collected mid-way
        await asyncio.sleep(0.01)
        assert target.left and cog._tasks == set()

    asyncio.run(go())


def test_the_bridge_still_looks_up_a_banned_member(storage):
    """The log's name lookup and the account switch ask about a member by id: a
    banned person's id there is someone looked at, not someone acting."""
    w = world(storage)
    w.cog.bot.config.owner_id = OWNER
    bans.ban(storage, "user", BAD, reason="Spam")

    async def go():
        async with TestClient(TestServer(w.cog.build_app())) as client:
            reply = await client.get(f"/v1/guilds/77/members/{BAD}", headers=AUTH)
            assert reply.status != 403
            reply = await client.get(f"/v1/guilds/77/members/{GOOD}", headers=AUTH, params={"actor_id": str(BAD)})
            assert reply.status == 403  # a banned person acting is still refused

    asyncio.run(go())
