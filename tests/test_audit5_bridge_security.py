"""Audit 5 (2026-12-08), area SEC (website security): the bot's bridge.

Passing tests pin what holds: the token on every route, and who the bridge
believes. xfail(strict) tests show a finding and start passing once it is fixed."""

from __future__ import annotations

import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

from test_automations_bridge import ADMIN, AUTH, GUILD, HELPER, MANAGER, SAM, TOKEN, world
from utils.automations import builtins, store
from utils.settings import update_guild_settings


def gate(key):
    return {"v": 2, "trigger": {"type": builtins.socket_trigger(key, "gate"), "options": {}},
            "nodes": [{"id": "c1", "type": "is_bot", "options": {"value": False}}],
            "links": [{"from": "c1", "port": "out", "to": "trigger", "toPort": "only_if"}]}


def run(storage, scenario):
    w = world(storage)

    async def go():
        async with TestClient(TestServer(w.cog.build_app())) as client:
            async def call(method, path, user=ADMIN, headers=AUTH, **body):
                kwargs = {"headers": headers}
                if method == "GET":
                    kwargs["params"] = {"user_id": str(user)}
                else:
                    kwargs["json"] = {"user_id": str(user), **body}
                response = await client.request(method, path, **kwargs)
                try:
                    data = await response.json()
                except Exception:  # noqa: BLE001
                    data = None
                return response.status, data

            await scenario(w, call, client)

    asyncio.run(go())


# ---------- what holds ----------

def test_every_bridge_route_refuses_a_missing_or_wrong_token(storage):
    """Mechanical: each registered route, with its path filled in, answers 401
    before its handler runs when the token is missing, wrong, or nearly right."""
    async def scenario(w, call, client):
        routes = [(route.method, route.resource.canonical) for route in client.app.router.routes() if route.method in ("GET", "POST", "PUT")]
        assert len(routes) > 80
        fills = {"{guild_id}": str(GUILD), "{user_id}": str(ADMIN), "{owner_id}": str(ADMIN), "{name}": "x", "{form}": "1", "{automation_id}": "1",
                 "{key}": "automod", "{kind}": "warnings", "{channel_id}": "10", "{send_id}": "1"}
        for method, template in routes:
            path = template
            for mark, value in fills.items():
                path = path.replace(mark, value)
            assert "{" not in path, template
            for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}, {"Authorization": f"Bearer {TOKEN}x"},
                            {"Authorization": f"bearer  {TOKEN}"}):
                response = await client.request(method, path, headers=headers, json={} if method != "GET" else None)
                assert response.status == 401, (method, template, headers)
                assert await response.json() == {"error": "unauthorized"}

    run(storage, scenario)


def test_server_ids_in_other_digits_are_not_this_server(storage):
    """The panel checks ids with str.isdigit, which is also true for digits of other scripts that int()
    reads as the same number; the bridge takes plain digits only, so they never reach a server."""
    async def scenario(w, call, client):
        wide = "".join(chr(0xFF10 + int(d)) for d in str(GUILD))  # fullwidth digits: int() reads them as 77
        assert wide.isdigit() and int(wide) == GUILD
        for path in (f"/v1/guilds/{wide}/members/{ADMIN}", f"/v1/guilds/{wide}/automations", f"/v1/guilds/{wide}/plus"):
            status, _ = await call("GET", path)
            assert status in (400, 404), path
        status, _ = await call("GET", f"/v1/guilds/{GUILD}/members/{wide}")
        assert status == 400

    run(storage, scenario)


def test_automation_routes_name_the_member_who_acts_and_refuse_everyone_else(storage):
    async def scenario(w, call, client):
        for user in (HELPER, SAM, 424242):  # no Manage Server, a plain member, not a member
            for method, path, body in (("GET", f"/v1/guilds/{GUILD}/automations", {}), ("GET", f"/v1/guilds/{GUILD}/automation-variables", {}),
                                       ("GET", f"/v1/guilds/{GUILD}/module-nodes/automod", {}),
                                       ("POST", f"/v1/guilds/{GUILD}/automations", {"action": "delete", "id": "1"}),
                                       ("POST", f"/v1/guilds/{GUILD}/automation-variables", {"action": "define", "name": "points"}),
                                       ("POST", f"/v1/guilds/{GUILD}/module-nodes/automod", {"action": "publish", "spots": {}})):
                status, _ = await call(method, path, user=user, **body)
                assert status == 403, (user, method, path)
        # no user at all is not "the owner panel": these routes always need one
        response = await client.post(f"/v1/guilds/{GUILD}/automations", headers=AUTH, json={"action": "delete", "id": "1"})
        assert response.status == 400

    run(storage, scenario)


def test_an_automation_of_another_server_is_not_found(storage):
    other = store.save(storage, GUILD + 1, "Theirs", {"trigger": {"type": "member_join"}, "steps": [{"type": "add_role", "options": {"role": "2"}}]}, ADMIN)

    async def scenario(w, call, client):
        status, _ = await call("GET", f"/v1/guilds/{GUILD}/automations/{other['id']}")
        assert status == 404
        for action in ("delete", "toggle", "discard_draft", "post_button"):
            status, _ = await call("POST", f"/v1/guilds/{GUILD}/automations", action=action, id=str(other["id"]))
            assert status == 404, action
        assert store.get(storage, GUILD + 1, other["id"]) is not None

    run(storage, scenario)


# ---------- findings ----------

@pytest.mark.xfail(strict=True, reason="SEC-2: delete, toggle and discard_draft on /automations accept a module customization's id, "
                                       "so Manage Server alone can clear or switch a module's spot (the rest of audit 4 F-150/F-182)")
def test_SEC_2_manage_server_alone_cannot_remove_or_switch_a_modules_customization(storage):
    async def scenario(w, call, client):
        status, reply = await call("POST", f"/v1/guilds/{GUILD}/module-nodes/automod", user=ADMIN, action="publish", spots={"gate": {"rule": gate("automod")}})
        assert status == 200, reply
        spot = store.customizations(w.storage, GUILD)[builtins.socket_trigger("automod", "gate")]
        # MANAGER has Manage Server; the server never opened Modules to anyone but administrators
        status, _ = await call("POST", f"/v1/guilds/{GUILD}/module-nodes/automod", user=MANAGER, action="publish", spots={"gate": {"rule": None, "version": spot["version"]}})
        assert status == 403  # the module's own route refuses (F-150)
        refused = {}
        for action, extra in (("toggle", {"enabled": False}), ("discard_draft", {}), ("delete", {})):
            status, _ = await call("POST", f"/v1/guilds/{GUILD}/automations", user=MANAGER, action=action, id=str(spot["id"]), **extra)
            refused[action] = status
        assert refused == {"toggle": 403, "discard_draft": 403, "delete": 403}, refused
        assert builtins.socket_trigger("automod", "gate") in store.customizations(w.storage, GUILD)

    run(storage, scenario)


@pytest.mark.xfail(strict=True, reason="SEC-3: the voting options and profile routes never look at user_id, so the bridge relies on the panel alone")
def test_SEC_3_voting_routes_check_the_member_who_acts(storage):
    async def scenario(w, call, client):
        for user in (SAM, HELPER, 424242):  # a plain member, a helper, someone not in the server
            status, _ = await call("POST", f"/v1/guilds/{GUILD}/voting/options", user=user, key="listed", value=True)
            assert status == 403, user
            status, _ = await call("POST", f"/v1/guilds/{GUILD}/voting/profile", user=user, kind="avatar", data=None)
            assert status == 403, user

    run(storage, scenario)


def test_settings_saves_from_the_site_are_checked_against_the_member(storage):
    """The access settings stay with administrators even for someone the server let manage Modules."""
    update_guild_settings(storage, GUILD, {"access_modules_manage": "manage_guild"})

    async def scenario(w, call, client):
        response = await client.put(f"/v1/guilds/{GUILD}/settings", headers=AUTH,
                                    json={"user_id": str(MANAGER), "settings": {"access_moderation_manage": "manage_guild"}, "base": {}})
        assert response.status == 403, await response.json()
        response = await client.put(f"/v1/guilds/{GUILD}/settings", headers=AUTH,
                                    json={"user_id": str(SAM), "settings": {"music_default_volume": 10}, "base": {}})
        assert response.status == 403

    run(storage, scenario)
