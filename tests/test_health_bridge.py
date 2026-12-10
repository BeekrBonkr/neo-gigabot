"""The bridge routes behind the dashboard's Server health page."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
from aiohttp.test_utils import TestClient, TestServer

from cogs.panel_bridge import PanelBridge
from utils import health
from utils.settings import get_guild_settings, update_guild_settings
from utils.storage import ensure_storage_layout
from whyfakes import P, World

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _setup(storage):
    ensure_storage_layout(storage)
    w = World()
    bot_role = w.role("Neo", P(manage_roles=True, embed_links=True), position=5)
    w.member("Neo", bot_role, bot=True, member_id=999)
    admin = w.member("Ada", w.role("Admin", P(administrator=True), position=4), member_id=501)
    sam = w.member("Sam", w.role("Member", position=2), member_id=502)
    welcome = w.text("welcome", {bot_role: discord.PermissionOverwrite(view_channel=False)})
    update_guild_settings(storage, w.guild.id, {"welcome_enabled": True, "welcome_channel_ids": [str(welcome.id)]})
    bot = SimpleNamespace(storage_path=storage, guilds=[w.guild], voice_clients=[],
                          get_guild=lambda gid: w.guild if gid == w.guild.id else None)
    cog = PanelBridge(bot)
    cog._token = TOKEN
    return w, admin, sam, lambda: TestClient(TestServer(cog.build_app()))


def test_get_scans_and_lists_problems_by_module(storage):
    w, admin, sam, client = _setup(storage)

    async def run():
        async with client() as client_:
            data = await (await client_.get(f"/v1/guilds/{w.guild.id}/health", headers=AUTH)).json()
            assert [p["module"] for p in data["problems"]] == ["welcome"]
            assert data["problems"][0]["module_name"] == "Welcome"
            welcome = next(m for m in data["modules"] if m["key"] == "welcome")
            assert welcome["on"] and welcome["problems"] == 1
            assert data["alerts"] == "off"

    asyncio.run(run())


def test_only_admins_can_act(storage):
    w, admin, sam, client = _setup(storage)

    async def run():
        async with client() as client_:
            url = f"/v1/guilds/{w.guild.id}/health"
            assert (await client_.post(url, headers=AUTH, json={"action": "recheck", "user_id": str(sam.id)})).status == 403
            ok = await client_.post(url, headers=AUTH, json={"action": "recheck", "user_id": str(admin.id)})
            assert ok.status == 200

    asyncio.run(run())


def test_ignore_hides_and_unignore_brings_back(storage):
    w, admin, sam, client = _setup(storage)

    async def run():
        async with client() as client_:
            url = f"/v1/guilds/{w.guild.id}/health"
            problem = (await (await client_.get(url, headers=AUTH)).json())["problems"][0]
            body = {"action": "ignore", "user_id": str(admin.id), "module": problem["module"], "problem": problem["problem"],
                    "target_id": problem["target_id"]}
            assert (await client_.post(url, headers=AUTH, json=body)).status == 200
            data = await (await client_.get(url, headers=AUTH)).json()
            assert data["problems"] == [] and len(data["ignored"]) == 1
            assert (await client_.post(url, headers=AUTH, json={**body, "action": "unignore"})).status == 200
            assert len((await (await client_.get(url, headers=AUTH)).json())["problems"]) == 1

    asyncio.run(run())


def test_alerts_setting(storage):
    w, admin, sam, client = _setup(storage)

    async def run():
        async with client() as client_:
            url = f"/v1/guilds/{w.guild.id}/health"
            assert (await client_.post(url, headers=AUTH, json={"action": "alerts", "value": "dm", "user_id": str(admin.id)})).status == 200
            assert (await client_.post(url, headers=AUTH, json={"action": "alerts", "value": "loud", "user_id": str(admin.id)})).status == 400

    asyncio.run(run())
    assert get_guild_settings(storage, w.guild.id)["health_alerts"] == "dm"


def test_summary_counts_servers_with_broken_problems(storage):
    w, admin, sam, client = _setup(storage)
    health.record(storage, w.guild.id, module="logging", problem="cant_post", target_id=9, title="t", detail="d")

    async def run():
        async with client() as client_:
            data = await (await client_.get("/v1/health/summary?since=0", headers=AUTH)).json()
            assert data["servers_with_broken"] == 1
            assert data["modules"][0]["module"] == "logging"
            assert data["per_guild"][str(w.guild.id)]["broken"] == 1

    asyncio.run(run())
