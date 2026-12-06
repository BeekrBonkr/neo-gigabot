"""Who may see and change a module's nodes through the bridge (audit 4):
changing them follows the website's Modules area, not Manage Server."""

from __future__ import annotations

import asyncio

from aiohttp.test_utils import TestClient, TestServer

from test_automations_bridge import ADMIN, AUTH, GUILD, MANAGER, world
from utils.automations import builtins, store
from utils.settings import update_guild_settings


def gate(key, is_bot=False):
    """A gate whose conditions say yes for every human (is_bot == False)."""
    return {"v": 2, "trigger": {"type": builtins.socket_trigger(key, "gate"), "options": {}},
            "nodes": [{"id": "c1", "type": "is_bot", "options": {"value": is_bot}}],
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

            await scenario(w, call)

    asyncio.run(go())


def test_a_member_who_cant_manage_modules_cant_make_safety_modules_stand_down(storage):
    async def scenario(w, call):
        # MANAGER has Manage Server but not Administrator; the server never opened Modules to anyone else,
        # so MANAGER can't switch automod or the activity log off on the website.
        for key in ("automod", "antiraid", "logging", "modlog"):
            status, reply = await call("POST", f"/v1/guilds/{GUILD}/module-nodes/{key}", user=MANAGER,
                                       action="publish", spots={"gate": {"rule": gate(key)}})
            assert status == 403, (key, status, reply)
            assert "automation" not in reply["error"].lower()
        assert store.customizations(w.storage, GUILD) == {}

    run(storage, scenario)


def test_opening_modules_to_manage_server_lets_them_change_a_modules_nodes(storage):
    update_guild_settings(storage, GUILD, {"access_modules_manage": "manage_guild"})

    async def scenario(w, call):
        status, reply = await call("POST", f"/v1/guilds/{GUILD}/module-nodes/automod", user=MANAGER,
                                   action="publish", spots={"gate": {"rule": gate("automod")}})
        assert status == 200, reply
        assert builtins.socket_trigger("automod", "gate") in store.customizations(w.storage, GUILD)

    run(storage, scenario)


def test_the_module_node_view_shows_settings_only_to_those_who_may_see_modules(storage):
    update_guild_settings(storage, GUILD, {"automod_banned_words": ["secretword"]})

    async def scenario(w, call):
        status, reply = await call("GET", f"/v1/guilds/{GUILD}/module-nodes/automod", user=MANAGER)
        assert status == 200 and "knobs" not in reply and "secretword" not in str(reply), reply
        assert set(reply["canvas"]["spots"]) == set(builtins.BUILTINS["automod"]["sockets"])
        assert all("version" in spot for spot in reply["canvas"]["spots"].values())
        status, reply = await call("GET", f"/v1/guilds/{GUILD}/module-nodes/automod", user=ADMIN)
        assert status == 200 and reply["knobs"]["automod_banned_words"] == ["secretword"]

    run(storage, scenario)
    update_guild_settings(storage, GUILD, {"access_modules_view": "manage_guild"})

    async def opened(w, call):
        status, reply = await call("GET", f"/v1/guilds/{GUILD}/module-nodes/automod", user=MANAGER)
        assert status == 200 and reply["knobs"]["automod_banned_words"] == ["secretword"]

    run(storage, opened)


def test_a_malformed_trigger_is_a_400_not_a_bot_error(storage):
    async def scenario(w, call):
        status, _ = await call("POST", f"/v1/guilds/{GUILD}/automations", action="draft", name="Odd",
                               rule={"v": 2, "trigger": "member_join", "nodes": [], "links": []})
        assert status == 400
        for bad in ({"trigger": "x", "nodes": [{"id": "s1"}]}, {"trigger": {"type": "x"}, "nodes": 5}, {"trigger": ["x"], "nodes": [{"id": "s1"}]}):
            for action in ("draft", "publish"):
                status, _ = await call("POST", f"/v1/guilds/{GUILD}/module-nodes/welcome", action=action, spots={"after": {"rule": bad}})
                assert status == 400, (bad, action, status)
        assert store.list_for_guild(w.storage, GUILD) == []

    run(storage, scenario)


def test_the_plain_automation_routes_refuse_a_module_spot(storage):
    spot = {"v": 2, "trigger": {"type": builtins.socket_trigger("welcome", "after"), "options": {}},
            "nodes": [{"id": "s1", "type": "send_message", "options": {"channel": "10", "content": "hi"}}],
            "links": [{"from": "trigger", "port": "next", "to": "s1", "toPort": "in"}]}

    async def scenario(w, call):
        for user in (MANAGER, ADMIN):
            for action in ("save", "draft"):
                status, reply = await call("POST", f"/v1/guilds/{GUILD}/automations", user=user, action=action, name=f"Spot {action}", rule=spot)
                assert status == 400 and "module" in reply["error"], (user, action, reply)
                assert "automation" not in reply["error"].lower()
        assert store.list_for_guild(w.storage, GUILD) == []

    run(storage, scenario)


def test_the_first_automation_switches_the_module_on_after_a_customization(storage):
    from test_automations_bridge import WELCOME
    from utils.settings import get_guild_settings

    store.save(storage, GUILD, builtins.addon_name("welcome", "after"),
               {"v": 2, "trigger": {"type": builtins.socket_trigger("welcome", "after"), "options": {}},
                "nodes": [{"id": "s1", "type": "send_message", "options": {"channel": "10", "content": "hi"}}],
                "links": [{"from": "trigger", "port": "next", "to": "s1", "toPort": "in"}]}, MANAGER)

    async def scenario(w, call):
        status, reply = await call("POST", f"/v1/guilds/{GUILD}/automations", user=MANAGER, action="save", name="Welcome", rule=WELCOME)
        assert status == 200, reply
        assert get_guild_settings(w.storage, GUILD)["automations_enabled"] is True

    run(storage, scenario)
