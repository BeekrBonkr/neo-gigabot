"""Automations through the bridge: the catalog, building, dry runs, switching and the log."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord
import pytest
from aiohttp.test_utils import TestClient, TestServer

from cogs.panel_bridge import PanelBridge
from modfakes import Member, Role
from utils.automations import graph, model, store, templates
from utils.embeds import EmbedManager
from utils.settings import get_guild_settings, update_guild_settings

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
GUILD = 77
ADMIN, MANAGER, HELPER, SAM = 4, 5, 6, 101

EVERYONE = Role(1, "@everyone", 0, default=True)
MEMBER_ROLE = Role(2, "Member", 1)
HELPER_ROLE = Role(3, "Helper", 3, discord.Permissions(manage_messages=True))
MANAGER_ROLE = Role(6, "Manager", 5, discord.Permissions(manage_guild=True, manage_roles=True))
ADMIN_ROLE = Role(4, "Admin", 8, discord.Permissions(administrator=True))
BOT_ROLE = Role(5, "Bot", 9, discord.Permissions(manage_roles=True, send_messages=True))
ROLES = (EVERYONE, MEMBER_ROLE, HELPER_ROLE, MANAGER_ROLE, ADMIN_ROLE, BOT_ROLE)


class Channel:
    def __init__(self, cid, name):
        self.id, self.name, self.mention, self.category_id, self.last_message_id = cid, name, f"<#{cid}>", None, 5555

    def permissions_for(self, member):
        return discord.Permissions(view_channel=True, send_messages=True)

    async def send(self, content=None, view=None, allowed_mentions=None, **kwargs):
        self.sent = getattr(self, "sent", []) + [(content, view)]


def world(storage):
    old = datetime.now(timezone.utc) - timedelta(days=400)

    def person(uid, *roles, bot=False):
        member = Member(uid, f"user{uid}", [EVERYONE, *roles], bot=bot)
        member.joined_at, member.display_name, member.created_at, member.premium_since = old, f"User {uid}", old, None
        return member

    people = {uid: person(uid, *roles) for uid, roles in ((ADMIN, [ADMIN_ROLE]), (MANAGER, [MANAGER_ROLE]), (HELPER, [HELPER_ROLE]), (SAM, []))}
    me = person(999, BOT_ROLE, bot=True)
    channels = {10: Channel(10, "general"), 11: Channel(11, "mod-log")}
    guild = NS(id=GUILD, name="Server", owner_id=1, me=me, icon=None, members=[*people.values(), me], roles=list(ROLES),
               channels=list(channels.values()), text_channels=list(channels.values()), get_member=people.get,
               get_role=lambda rid: next((r for r in ROLES if r.id == rid), None), get_channel=channels.get, get_thread=lambda cid: None,
               member_count=5, created_at=None, unavailable=False, voice_client=None)
    for member in people.values():
        member.guild = guild
    bot = NS(storage_path=storage, guilds=[guild], voice_clients=[], get_guild=lambda gid: guild if gid == GUILD else None, user=NS(id=999, name="bot"),
             get_cog=lambda name: None, config=NS(website_url="https://site.test"))
    bot.embeds = EmbedManager(bot)
    cog = PanelBridge(bot)
    cog._token = TOKEN
    return NS(cog=cog, guild=guild, people=people, storage=storage)


def run(storage, scenario):
    w = world(storage)

    async def go():
        async with TestClient(TestServer(w.cog.build_app())) as client:
            async def get(path, **query):
                response = await client.get(path, headers=AUTH, params={k: str(v) for k, v in query.items()})
                return response.status, await response.json()

            async def post(**body):
                response = await client.post(f"/v1/guilds/{GUILD}/automations", headers=AUTH, json=body)
                return response.status, await response.json()

            await scenario(w, get, post)

    asyncio.run(go())


WELCOME = {"trigger": {"type": "member_join"}, "steps": [
    {"type": "add_role", "options": {"role": "2"}}, {"type": "send_message", "options": {"channel": "10", "content": "Welcome {mention}"}}]}


def test_every_template_fills_into_a_valid_rule():
    from command_tree import bind_real_tree

    bind_real_tree()  # templates that use commands are checked against the real ones
    values ={"channel": "10", "role": "2", "text": "hello", "message": "Hi there"}
    assert len(templates.TEMPLATES) >= 12 and len({t["key"] for t in templates.TEMPLATES}) == len(templates.TEMPLATES)
    for template in templates.TEMPLATES:
        assert template["category"] in templates.CATEGORIES and {a["slot"] for a in template["ask"]} <= set(templates.SLOTS)
        cleaned = model.validate_rule(templates.fill(template["key"], values))
        assert graph.flow_order(cleaned), template["key"]
    with pytest.raises(templates.TemplateError, match="needs a role"):
        templates.fill("auto-role", {})
    # An optional blank keeps the template's own text.
    assert templates.fill("goodbye", {"channel": "10"})["steps"][0]["options"]["content"].startswith("{member.name} has left")


def test_building_saving_and_switching(storage):
    async def scenario(w, get, post):
        status, catalog = await get("/v1/automations/catalog")
        assert status == 200 and "message_sent" in catalog["triggers"] and catalog["templates"]
        assert any(v["name"] == "message.content" for v in catalog["variables_for"]["message_sent"])
        assert not any(v["name"] == "message.content" for v in catalog["variables_for"]["member_join"])

        status, reply = await post(user_id=SAM, action="save", name="Nope", rule=WELCOME)
        assert status == 403 and "Manage Server" in reply["error"]
        status, reply = await post(user_id=MANAGER, action="save", name="Welcome", rule={"trigger": {"type": "member_join"}, "steps": []})
        assert status == 400 and reply["field"] == "trigger.next"
        # A role at the manager's own rank is refused; Member (below) is fine.
        bad = {"trigger": {"type": "member_join"}, "steps": [{"type": "add_role", "options": {"role": "6"}}]}
        status, reply = await post(user_id=MANAGER, action="save", name="Welcome", rule=bad)
        assert status == 403 and "your own highest role" in reply["error"]
        assert get_guild_settings(w.storage, GUILD)["automations_enabled"] is False
        status, reply = await post(user_id=MANAGER, action="save", name="Welcome", rule=WELCOME)
        assert status == 200 and reply["detail"] == "Created the automation Welcome"
        automation_id = reply["id"]
        assert get_guild_settings(w.storage, GUILD)["automations_enabled"] is True  # the first one turns the module on

        status, listing = await get(f"/v1/guilds/{GUILD}/automations", user_id=MANAGER)
        assert status == 200 and listing["automations"][0]["summary"].startswith("When a member joins: give the member a role @Member")
        assert listing["automations"][0]["updated_by_name"] == "User 5" and listing["automations"][0]["migrated"] is False

        purge = {"trigger": {"type": "message_sent"}, "steps": [{"type": "purge", "options": {"count": 10}}]}
        status, reply = await post(user_id=ADMIN, action="save", name="Purge", rule=purge)
        assert status == 409 and reply["field"] == "confirm"
        from utils.automations import access

        posted = []

        class LogChannel:
            async def send(self, **kwargs):
                posted.append(kwargs["embed"])

        access.LOG_CHANNEL_OF = lambda guild: LogChannel()
        try:
            status, reply = await post(user_id=ADMIN, action="save", name="Purge", rule=purge, confirmed=True)
            assert status == 200
            # staff hear about a risky automation once, not on every save that changes nothing risky (hardening, 2026-12-08)
            assert len(posted) == 1 and "Purge" in posted[0].description and model.STEPS["purge"]["danger"] in posted[0].description
            status, reply = await post(user_id=ADMIN, action="save", name="Purge", rule=purge, confirmed=True, id=reply["id"])
            assert status == 200 and len(posted) == 1
        finally:
            access.LOG_CHANNEL_OF = None

        status, reply = await post(user_id=MANAGER, action="toggle", id=automation_id, enabled=False)
        assert status == 200 and not store.get(w.storage, GUILD, automation_id)["active"]
        status, reply = await post(user_id=MANAGER, action="toggle", id=automation_id, enabled=True)
        assert status == 200 and store.get(w.storage, GUILD, automation_id)["active"]

        store.log_run(w.storage, store.get(w.storage, GUILD, automation_id), "ok", "A member joins: Sam", {"steps": []})
        status, detail = await get(f"/v1/guilds/{GUILD}/automations/{automation_id}", user_id=MANAGER)
        assert status == 200 and detail["automation"]["runs"][0]["trigger"] == "A member joins: Sam"

        status, reply = await post(user_id=MANAGER, action="delete", id=automation_id)
        assert status == 200 and store.get(w.storage, GUILD, automation_id) is None

    run(storage, scenario)


def test_the_modules_area_can_stand_in_for_manage_server(storage):
    async def scenario(w, get, post):
        status, _ = await get(f"/v1/guilds/{GUILD}/automations", user_id=HELPER)
        assert status == 403
        update_guild_settings(w.storage, GUILD, {"access_modules_manage": "manage_messages"})
        status, _ = await get(f"/v1/guilds/{GUILD}/automations", user_id=HELPER)
        assert status == 200
        # ...but only for steps they could do themselves: Helper can't give roles.
        status, reply = await post(user_id=HELPER, action="save", name="Roles", rule=WELCOME)
        assert status == 403 and "Manage Roles" in reply["error"]

    run(storage, scenario)


def test_a_dry_run_shows_what_would_happen_without_doing_it(storage):
    async def scenario(w, get, post):
        rule = {"trigger": {"type": "message_sent", "options": {"text": "rules"}},
                "conditions": [{"type": "has_role", "options": {"roles": ["2"]}}],
                "steps": [{"type": "reply", "options": {"content": "Hi {member.name}, you said {message.content}"}}]}
        status, reply = await post(user_id=MANAGER, action="dryrun", rule=rule, sample_text="where are the rules")
        assert status == 200 and reply["result"]["status"] == "skipped"  # the manager doesn't have Member
        assert reply["result"]["detail"]["conditions"][0]["passed"] is False
        status, reply = await post(user_id=MANAGER, action="dryrun", rule=rule, sample_text="where are the rules", skip_conditions=True)
        assert reply["result"]["detail"]["steps"][0]["result"] == "Would reply: Hi User 5, you said where are the rules"
        assert store.list_for_guild(w.storage, GUILD) == []

    run(storage, scenario)


def test_posting_a_buttons_message_from_the_website(storage):
    async def scenario(w, get, post):
        button = {"trigger": {"type": "button_pressed", "options": {"label": "Open", "message": "Need help? {server}"}},
                  "steps": [{"type": "send_message", "options": {"channel": "11", "content": "{mention} needs help"}}]}
        status, reply = await post(user_id=MANAGER, action="save", name="Help", rule=button)
        assert status == 200
        status, reply = await post(user_id=MANAGER, action="post_button", id=reply["id"], channel_id="10")
        assert status == 200 and reply["detail"] == "Posted the button for Help in #general"
        content, view = w.guild.get_channel(10).sent[0]
        assert content == "Need help? Server" and view.children[0].item.label == "Open"
        status, reply = await post(user_id=MANAGER, action="post_button", id=store.find(w.storage, GUILD, "Help")["id"], channel_id="99")
        assert status == 400

    run(storage, scenario)


def test_commands_through_the_bridge(storage):
    from command_tree import bind_real_tree

    bind_real_tree()
    warn = {"trigger": {"type": "command_used", "options": {"command": "suggest"}},
            "steps": [{"type": "run_command", "options": {"command": "warn", "reply": "channel", "reply_channel": "11"},
                       "args": {"user": "{member}", "reason": "Suggested: {option.idea}"}}]}

    async def scenario(w, get, post):
        status, catalog = await get("/v1/automations/catalog")
        by_name = {c["name"]: c for c in catalog["commands"]}
        assert status == 200 and "command_used" in catalog["triggers"] and "command_before" in catalog["triggers"]
        assert by_name["warn"]["unattended"] is None and by_name["warn"]["needs"] == ["Timeout Members"]
        assert by_name["ban"]["unattended"] == "Automations never ban." and by_name["settings"]["blockable"] is False
        assert not any(name.startswith("owner") for name in by_name) and "music" in catalog["command_groups"]
        assert "block_command" in catalog["before_steps"] and "send_message" not in catalog["before_steps"]
        assert any(v["name"] == "option.NAME" for v in catalog["variables_for"]["command_used"])
        # The manager can build automations but can't time people out, so can't save a /warn step.
        status, reply = await post(user_id=MANAGER, action="save", name="Warn", rule=warn)
        assert status == 403 and "Timeout Members" in reply["error"]
        status, reply = await post(user_id=ADMIN, action="save", name="Warn", rule={**warn, "steps": [{**warn["steps"][0], "args": {"user": "{member}"}}]})
        assert status == 400 and reply["field"] == "s1.args.reason"
        status, reply = await post(user_id=ADMIN, action="dryrun", rule=warn, channel_id="10")
        assert status == 200
        said = reply["result"]["detail"]["steps"][0]["result"]
        assert said.startswith("Would run /warn user:<@4> reason:Suggested: Add a channel for sharing pet photos"), said
        status, reply = await post(user_id=ADMIN, action="save", name="Warn", rule=warn)
        assert status == 200

    run(storage, scenario)


def test_a_save_from_an_older_page_gets_409(storage):
    async def scenario(w, get, post):
        status, reply = await post(user_id=MANAGER, action="save", name="Welcome", rule=WELCOME)
        automation_id = reply["id"]
        status, found = await get(f"/v1/guilds/{GUILD}/automations/{automation_id}", user_id=MANAGER)
        opened = found["automation"]["updated_at"]
        status, reply = await post(user_id=MANAGER, action="save", id=automation_id, name="Welcome", rule=WELCOME, updated_at=opened)
        assert status == 200
        with store.connect(w.storage) as connection:  # someone else saved it a moment later
            connection.execute("UPDATE automations SET updated_at = '2099-01-01 00:00:00' WHERE id = ?", (automation_id,))
        status, reply = await post(user_id=MANAGER, action="save", id=automation_id, name="Mine", rule=WELCOME, updated_at=opened)
        assert status == 409 and "Someone else changed this automation" in reply["error"]
        assert store.get(w.storage, GUILD, automation_id)["name"] == "Welcome"

    run(storage, scenario)
