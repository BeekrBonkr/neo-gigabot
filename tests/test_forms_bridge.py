"""Forms through the bridge: staff building and reading, people answering, and what happens in Discord."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord
from aiohttp.test_utils import TestClient, TestServer

from cogs.panel_bridge import PanelBridge
from modfakes import Member, Role
from utils import forms
from utils.embeds import EmbedManager
from utils.settings import update_guild_settings

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
GUILD = 77
ADMIN, STAFF, ROBIN, SAM, OUTSIDER = 4, 5, 100, 101, 900

EVERYONE = Role(1, "@everyone", 0, default=True)
MEMBER_ROLE = Role(2, "Member", 1)
STAFF_ROLE = Role(3, "Staff", 4, discord.Permissions(kick_members=True, manage_messages=True, manage_roles=True))
ADMIN_ROLE = Role(4, "Admin", 8, discord.Permissions(administrator=True))
BOT_ROLE = Role(5, "Bot", 9)
ROLES = (EVERYONE, MEMBER_ROLE, STAFF_ROLE, ADMIN_ROLE, BOT_ROLE)


class Channel:
    def __init__(self, cid, name, writers=None):
        self.id, self.name, self.sent, self.threads, self.writers = cid, name, [], [], writers
        self.mention = f"<#{cid}>"
        self.bot_moderates = True  # whether the bot has Manage Threads here

    def permissions_for(self, member):
        can = self.writers is None or member.id in self.writers or getattr(member, "bot", False)
        return discord.Permissions(view_channel=True, send_messages=can, embed_links=True, manage_threads=getattr(member, "bot", False) and self.bot_moderates)

    async def send(self, content=None, **kwargs):
        self.sent.append((content, kwargs))
        return NS(jump_url=f"https://discord.test/{self.id}/{len(self.sent)}")

    async def edit(self, name=None, reason=None):
        self.renamed = getattr(self, "renamed", 0) + 1
        self.name = name

    async def create_thread(self, **kwargs):
        thread = Channel(9000 + len(self.threads), kwargs["name"])
        thread.added, thread.deleted, thread.parent, thread.is_thread = [], False, self, True

        async def add_user(user):
            thread.added.append(user.id)

        async def delete(reason=None):
            thread.deleted = True

        thread.add_user, thread.delete = add_user, delete
        self.threads.append(thread)
        return thread


def world(storage):
    old = datetime.now(timezone.utc) - timedelta(days=400)

    def person(uid, *roles, bot=False):
        member = Member(uid, f"user{uid}", [EVERYONE, *roles], bot=bot)
        member.joined_at, member.display_name, member.created_at = old, f"User {uid}", old
        return member

    people = {uid: person(uid, *roles) for uid, roles in ((ADMIN, [ADMIN_ROLE]), (STAFF, [STAFF_ROLE]), (ROBIN, [MEMBER_ROLE]), (SAM, []))}
    me = person(999, BOT_ROLE, bot=True)
    channels = {10: Channel(10, "responses"), 11: Channel(11, "announcements", writers={ADMIN}), 12: Channel(12, "tickets")}
    banned = {OUTSIDER}

    async def fetch_ban(target):
        if target.id not in banned:
            raise discord.NotFound(NS(status=404, reason="x"), "Unknown Ban")
        return NS()

    async def unban(target, reason=None):
        banned.discard(target.id)

    guild = NS(id=GUILD, name="Server", owner_id=1, me=me, icon=None, members=[*people.values(), me], roles=list(ROLES),
               text_channels=list(channels.values()), get_member=people.get, get_role=lambda rid: next((r for r in ROLES if r.id == rid), None),
               get_channel=channels.get, default_role=EVERYONE, fetch_ban=fetch_ban, unban=unban, member_count=5, created_at=None, unavailable=False, voice_client=None)
    for member in people.values():
        member.guild = guild
    for role in ROLES:
        role.members = [member for member in (*people.values(), me) if role in member.roles]
    outsider = NS(id=OUTSIDER, dms=[])

    async def send(*args, **kwargs):
        outsider.dms.append(kwargs.get("embed"))

    outsider.send = send
    bot = NS(storage_path=storage, guilds=[guild], voice_clients=[], get_guild=lambda gid: guild if gid == GUILD else None, user=NS(id=999, name="bot"),
             get_cog=lambda name: None, get_user=lambda uid: outsider if uid == OUTSIDER else None, config=NS(website_url="https://site.test"))
    bot.embeds = EmbedManager(bot)

    async def fetch_user(uid):
        return outsider

    bot.fetch_user = fetch_user
    cog = PanelBridge(bot)
    cog._token = TOKEN
    return NS(cog=cog, guild=guild, people=people, channels=channels, banned=banned, outsider=outsider, storage=storage)


def run(storage, scenario):
    w = world(storage)
    update_guild_settings(storage, GUILD, {"access_forms_view": "manage_messages", "access_forms_manage": "kick_members"})

    async def go():
        async with TestClient(TestServer(w.cog.build_app())) as client:
            async def get(path, **query):
                response = await client.get(f"/v1/guilds/{GUILD}/{path}", headers=AUTH, params={k: str(v) for k, v in query.items()})
                return response.status, await response.json()

            async def post(path, **body):
                response = await client.post(f"/v1/guilds/{GUILD}/{path}", headers=AUTH, json=body)
                return response.status, await response.json()

            await scenario(w, get, post)

    asyncio.run(go())


def test_staff_build_a_form_and_members_answer_it(storage):
    async def scenario(w, get, post):
        assert (await post("forms", user_id=str(ROBIN), action="create", template="event"))[0] == 403     # not staff
        status, made = await post("forms", user_id=str(STAFF), action="create", template="event", title="Game night")
        form_id = made["form"]["id"]
        assert status == 200 and made["form"]["status"] == "closed" and made["form"]["link"] == f"https://site.test/forms/{GUILD}/game-night"
        _, listed = await get("forms", user_id=STAFF)
        assert listed["staff"] and listed["can_manage"] and [f["kind"] for f in listed["forms"]] == ["appeal", "general"]
        assert {t["key"] for t in listed["templates"]} == {k for k, t in forms.TEMPLATES.items() if not t.get("hidden")} and listed["limits"]["forms"] == forms.MAX_FORMS_PER_GUILD
        assert (await get("forms", user_id=ROBIN))[1] == {"staff": False, "can_manage": False, "forms": []}   # nothing open yet
        assert (await get(f"forms/{form_id}", user_id=ROBIN))[1]["can_respond"] is False

        _, staff_view = await get(f"forms/{form_id}", user_id=STAFF, staff=1)
        items = staff_view["form"]["items"] + [{"kind": "member", "text": "Bringing anyone?"}, {"kind": "role", "text": "Team"}]
        status, saved = await post("forms", user_id=str(STAFF), action="update", form_id=form_id, items=items, status="open",
                                   options={"channel_id": "10", "editable": True})
        assert status == 200 and saved["form"]["questions"] == 6
        assert (await get(f"forms/{form_id}", user_id=ROBIN, staff=1))[0] == 403
        assert [f["title"] for f in (await get("forms", user_id=ROBIN))[1]["forms"]] == ["Game night"]

        _, page = await get("forms/game-night", user_id=ROBIN)                                               # by the name in its link
        assert page["can_respond"] and page["form"]["title"] == "Game night" and "options" not in page["form"]
        assert [role["name"] for role in page["pickers"]["roles"]] == ["Bot", "Admin", "Staff", "Member"]
        assert (await get(f"forms/{form_id}/lookup", user_id=ROBIN, q="user 10"))[1]["members"][0]["id"] == str(ROBIN)
        assert (await get(f"forms/{form_id}", user_id=OUTSIDER))[0] == 404                                   # not a member: no such form
        ids = [item["id"] for item in page["form"]["items"]]
        status, bad = await post(f"forms/{form_id}/respond", user_id=str(ROBIN), user_name="robin", answers={ids[1]: "Yes"})
        assert status == 409 and "Please answer" in bad["error"]
        answers = {ids[0]: "Robin", ids[1]: "Yes", ids[2]: ["Main event"], ids[4]: str(SAM), ids[5]: "3"}
        status, sent = await post(f"forms/{form_id}/respond", user_id=str(ROBIN), user_name="robin", answers=answers)
        assert status == 200 and sent["notified"] and sent["channel"] == "responses"
        embed = w.channels[10].sent[0][1]["embed"]
        assert "Game night" in embed.title and f"<@{ROBIN}> answered." in embed.description and "user101" in embed.description
        assert (await post(f"forms/{form_id}/respond", user_id=str(ROBIN), user_name="robin", answers=answers))[1]["error"] == "You have already answered this form."
        edit = await post(f"forms/{form_id}/respond", user_id=str(ROBIN), user_name="robin", answers={**answers, ids[0]: "Robin H"}, response_id=sent["response_id"])
        assert edit[1]["edited"] is True and len(w.channels[10].sent) == 1

        assert (await get(f"forms/{form_id}/responses", user_id=ROBIN))[0] == 403
        _, read = await get(f"forms/{form_id}/responses", user_id=STAFF, summary=1)
        assert read["total"] == 1 and read["responses"][0]["user_id"] == str(ROBIN) and read["responses"][0]["answers"][0]["answer"] == "Robin H"
        assert read["summary"][1]["counts"][0] == {"option": "Yes", "n": 1}
        _, mine = await get(f"forms/{form_id}", user_id=ROBIN)
        assert mine["mine"][0]["id"] == sent["response_id"] and mine["can_respond"] is False
        assert (await post(f"forms/{form_id}/withdraw", user_id=str(SAM), response_id=sent["response_id"]))[0] == 409   # not theirs
        assert (await post(f"forms/{form_id}/withdraw", user_id=str(ROBIN), response_id=sent["response_id"]))[0] == 200
        assert (await get(f"forms/{form_id}/responses", user_id=STAFF))[1]["total"] == 0
        assert (await post("forms", user_id=str(STAFF), action="delete", form_id=form_id))[0] == 200
        assert (await get(f"forms/{form_id}", user_id=ROBIN))[0] == 404

    run(storage, scenario)


def test_review_actions_and_anonymous_forms(storage):
    async def scenario(w, get, post):
        _, made = await post("forms", user_id=str(ADMIN), action="create", template="staff")
        form_id = made["form"]["id"]
        actions = [{"on": "submit", "do": "thread", "channel_id": "12", "text": "Thanks {user}."},
                   {"on": "approve", "do": "add_role", "role_id": str(STAFF_ROLE.id)}, {"on": "approve", "do": "post", "channel_id": "11", "text": "Welcome {mention} to the team!"},
                   {"on": "deny", "do": "dm", "text": "Sorry, not this time."}]
        # a staff member cannot have the bot hand out a role at their own rank, or post where they cannot
        assert "at or above your own highest role" in (await post("forms", user_id=str(STAFF), action="update", form_id=form_id, options={"actions": actions[1:2]}))[1]["error"]
        assert "can't post in #announcements" in (await post("forms", user_id=str(STAFF), action="update", form_id=form_id, options={"actions": actions[2:3]}))[1]["error"]
        assert "only be given when a response is approved" in (await post(
            "forms", user_id=str(ADMIN), action="update", form_id=form_id, options={"actions": [{"on": "submit", "do": "add_role", "role_id": str(STAFF_ROLE.id)}]}))[1]["error"]
        assert (await post("forms", user_id=str(ADMIN), action="update", form_id=form_id, status="open", options={"actions": actions, "retry_days": 3}))[0] == 200
        _, page = await get(f"forms/{form_id}", user_id=ROBIN)
        required = {item["id"]: {"short": "Robin", "dropdown": "Helper", "paragraph": "Because", "scale": "4"}[item["kind"]]
                    for item in page["form"]["items"] if item.get("required")}
        ids = {}
        for user in (ROBIN, SAM):
            status, sent = await post(f"forms/{form_id}/respond", user_id=str(user), user_name=f"user{user}", answers=required)
            assert status == 200 and sent["review"] is True
            ids[user] = sent["response_id"]
        assert [thread.name for thread in w.channels[12].threads] == ["🔴 Staff application - user100", "🔴 Staff application - user101"]
        assert w.channels[12].threads[0].sent[0][0].startswith("Thanks user100.")
        assert (await post(f"forms/{form_id}/decide", user_id=str(ROBIN), action="approve", response_id=ids[ROBIN]))[0] == 403
        status, done = await post(f"forms/{form_id}/decide", user_id=str(STAFF), action="approve", response_id=ids[ROBIN], note="Welcome!")
        assert status == 200 and done["detail"] == "Approved the response, and told them"
        assert STAFF_ROLE in w.people[ROBIN].roles and w.channels[11].sent[0][0] == f"Welcome <@{ROBIN}> to the team!"
        assert "was approved" in w.people[ROBIN].dms[0].description and "Welcome!" in w.people[ROBIN].dms[0].description
        assert (await post(f"forms/{form_id}/decide", user_id=str(STAFF), action="approve", response_id=ids[ROBIN]))[0] == 409   # once only
        await post(f"forms/{form_id}/decide", user_id=str(STAFF), action="deny", response_id=ids[SAM])
        assert [getattr(dm, "description", dm) for dm in w.people[SAM].dms] == ["Sorry, not this time.", "Your response to **Staff application** in **Server** was not accepted."]
        assert STAFF_ROLE not in w.people[SAM].roles
        assert "You can send another after" in (await get(f"forms/{form_id}", user_id=SAM))[1]["reason"]

        _, survey = await post("forms", user_id=str(ADMIN), action="create", template="feedback")
        sid = survey["form"]["id"]
        assert "anonymous form can't do it" in (await post("forms", user_id=str(ADMIN), action="update", form_id=sid, options={"actions": actions[:1]}))[1]["error"]
        await post("forms", user_id=str(ADMIN), action="update", form_id=sid, status="open", options={"channel_id": "10"})
        _, page = await get(f"forms/{sid}", user_id=ROBIN)
        await post(f"forms/{sid}/respond", user_id=str(ROBIN), user_name="robin", answers={page["form"]["items"][0]["id"]: "5"})
        assert "Someone answered." in w.channels[10].sent[-1][1]["embed"].description
        _, read = await get(f"forms/{sid}/responses", user_id=ADMIN, summary=1)
        assert read["responses"][0]["user_id"] is None and read["responses"][0]["user_name"] == "Anonymous" and read["summary"][0]["average"] == 5.0
        test = await post(f"forms/{sid}/respond", user_id=str(STAFF), user_name="staff", answers={page["form"]["items"][0]["id"]: "1"}, test=True)
        _, read = await get(f"forms/{sid}/responses", user_id=ADMIN)
        assert read["total"] == 2 and read["responses"][0]["test"] and read["responses"][0]["user_id"] == str(STAFF)          # a test is never anonymous
        assert (await get(f"forms/{sid}/responses", user_id=ADMIN, all=1))[1]["total"] == 1                                    # and never in the export
        assert (await post(f"forms/{sid}/decide", user_id=str(STAFF), action="remove", response_id=test[1]["response_id"]))[0] == 200

    run(storage, scenario)


def test_who_a_form_is_for(storage):
    async def scenario(w, get, post):
        _, made = await post("forms", user_id=str(ADMIN), action="create", template="suggestion")
        form_id = made["form"]["id"]
        await post("forms", user_id=str(ADMIN), action="update", form_id=form_id, status="open", options={"require_role_id": str(MEMBER_ROLE.id)})
        assert (await get(f"forms/{form_id}", user_id=ROBIN))[1]["can_respond"] is True
        assert (await get(f"forms/{form_id}", user_id=SAM))[1]["reason"] == "This form is for members with the Member role."
        await post("forms", user_id=str(ADMIN), action="update", form_id=form_id, options={"require_role_id": "", "min_member_days": 500})
        assert "at least 500 days" in (await get(f"forms/{form_id}", user_id=ROBIN))[1]["reason"]
        await post("forms", user_id=str(ADMIN), action="update", form_id=form_id, options={"min_member_days": 0, "audience": "anyone"})
        assert (await get(f"forms/{form_id}", user_id=OUTSIDER))[1]["can_respond"] is True                 # anyone signed in, with the link
        assert (await get("forms", user_id=OUTSIDER))[0] == 404                                            # but the server's list is for its members
        preview = await get(f"forms/{form_id}", user_id=ADMIN, preview=1)
        assert preview[1]["preview"] is True and (await get(f"forms/{form_id}", user_id=ROBIN, preview=1))[0] == 403

    run(storage, scenario)


def test_ban_appeals_are_the_servers_built_in_form_and_old_ones_come_along(storage):
    from utils import appeals as old_appeals
    from utils.forms_service import FormsService
    from utils.settings import get_guild_settings

    update_guild_settings(storage, GUILD, {"appeals_enabled": True, "appeals_intro": "Be honest.", "appeals_reappeal_days": 14,
                                           "appeals_form": [{"text": "Why?", "type": "paragraph", "required": True},
                                                            {"text": "Which rule?", "type": "choice", "options": ["Spam", "Other"]}]})
    settings = get_guild_settings(storage, GUILD)
    earlier = old_appeals.submit(storage, GUILD, 555, "old-user", old_appeals.questions_for(settings), ["I was rude", "Other"])
    old_appeals.decide(storage, GUILD, earlier, False, ADMIN, "not yet")

    async def scenario(w, get, post):
        service = FormsService(w.cog.bot)
        form = service.appeal_form(GUILD)
        assert form["kind"] == "appeal" and [item["text"] for item in form["items"]] == ["Why?", "Which rule?"]
        assert form["status"] == "open" and form["description"] == "Be honest." and form["options"]["retry_days"] == 14 and form["options"]["review"]
        assert service.appeal_form(GUILD)["id"] == form["id"]                                              # made once
        _, read = await get("forms/appeal/responses", user_id=ADMIN)
        assert read["total"] == 1 and read["responses"][0]["status"] == "denied" and read["responses"][0]["decision_note"] == "not yet"
        assert read["responses"][0]["answers"][0] == {"id": "", "kind": "paragraph", "question": "Why?", "answer": "I was rude", "value": "I was rude"}

        # staff give the appeal a question of a new kind, in the same builder as any form
        items = form["items"] + [{"kind": "scale", "text": "How sorry are you?", "min": 1, "max": 5}]
        assert (await post("forms", user_id=str(ADMIN), action="update", form_id=form["id"], items=items, title="Renamed", status="closed"))[0] == 200
        form = service.appeal_form(GUILD)
        assert form["title"] == "Ban appeal" and form["status"] == "open" and len(form["items"]) == 3      # its name and switch are not the builder's
        assert (await post("forms", user_id=str(ADMIN), action="delete", form_id=form["id"]))[1]["error"].startswith("This form is built in")

        status, page = await get("appeal", user_id=OUTSIDER)
        assert status == 200 and page["can_appeal"] and [q["type"] for q in page["questions"]] == ["paragraph", "choice", "scale"]
        assert (await get("appeal", user_id=ROBIN))[0] == 404                                              # not banned: no such page
        ids = [item["id"] for item in page["form"]["items"]]
        status, sent = await post("appeal", user_id=str(OUTSIDER), user_name="out", answers={ids[0]: "Sorry", ids[2]: "5"})
        assert status == 200 and sent["appeal_id"]
        assert (await post("appeal", user_id=str(OUTSIDER), user_name="out", answers=["again"]))[1]["error"] == "Your appeal is waiting for the moderators to read it."
        assert (await post(f"forms/{form['id']}/decide", user_id=str(ROBIN), action="approve", response_id=sent["appeal_id"]))[0] == 403
        status, done = await post(f"forms/{form['id']}/decide", user_id=str(ADMIN), action="approve", response_id=sent["appeal_id"])
        assert status == 200 and done["detail"] == "Approved the appeal and unbanned the user" and OUTSIDER not in w.banned
        assert "was approved. You can rejoin" in w.outsider.dms[0].description
        assert (await post(f"forms/{form['id']}/decide", user_id=str(ADMIN), action="remove", response_id=sent["appeal_id"]))[0] == 404   # a real appeal stays on record

    run(storage, scenario)


def test_actions_use_the_answers_and_only_run_when_they_match(storage):
    async def scenario(w, get, post):
        nick_log = []

        async def edit(nick=None, reason=None):
            nick_log.append(nick)

        w.people[ROBIN].edit = edit
        w.guild.default_role = EVERYONE
        made_channels = []

        async def create_text_channel(name, category=None, overwrites=None, reason=None):
            channel = Channel(5000 + len(made_channels), name)
            channel.overwrites = overwrites
            made_channels.append(channel)
            return channel

        w.guild.create_text_channel = create_text_channel
        category = discord.CategoryChannel.__new__(discord.CategoryChannel)
        category.id = 30
        w.channels[30] = category

        _, made = await post("forms", user_id=str(ADMIN), action="create", template="blank", title="Join a team", answered_in="discord")
        form_id = made["form"]["id"]
        assert made["form"]["answered_in"] == "discord"
        items = [{"kind": "short", "text": "What should we call you?", "required": True},
                 {"kind": "dropdown", "text": "Which team?", "required": True, "options": ["Red", "Blue"]},
                 {"kind": "role", "text": "Pick a colour role"}]
        _, full = await get(f"forms/{form_id}", user_id=ADMIN, staff=1)
        actions = [
            {"on": "submit", "do": "nickname", "text": "{What should we call you?} | {q2}"},
            {"on": "submit", "do": "summary", "channel_id": "10", "ping_role_id": str(STAFF_ROLE.id), "text": "New sign-up from {user} for {q2}."},
            {"on": "submit", "do": "post", "channel_id": "10", "text": "Blue team, welcome {mention}!", "if_question": "q2", "if_value": "blue"},
            {"on": "submit", "do": "picked_role", "question": "q3"},
            {"on": "submit", "do": "channel", "category_id": "30", "roles": [str(STAFF_ROLE.id)], "name": "team {q1}", "text": "Your team chat, {user}."},
        ]
        status, saved = await post("forms", user_id=str(ADMIN), action="update", form_id=form_id, items=items, status="open", options={"actions": actions})
        assert status == 200, saved
        _, full = await get(f"forms/{form_id}", user_id=ADMIN, staff=1)
        assert all(action["by"] == str(ADMIN) for action in full["form"]["options"]["actions"])     # who set each one up is kept
        assert full["pages"] == [["q1", "q2", "q3"]]

        # the website does not take answers to a Discord form
        _, page = await get(f"forms/{form_id}", user_id=ROBIN)
        assert page["can_respond"] is False and "answered in Discord" in page["reason"]
        refused = await post(f"forms/{form_id}/respond", user_id=str(ROBIN), user_name="robin", answers={"q1": "Rob", "q2": "Red"})
        assert refused[0] == 409 and "answered in Discord" in refused[1]["error"]

        from utils.forms_service import FormsService

        service = FormsService(w.cog.bot)
        form = service.get(GUILD, form_id)
        w.guild.get_role = lambda rid: next((r for r in (*ROLES, Role(77, "Purple", 2)) if r.id == rid), None)
        await service.respond(w.guild, form, ROBIN, "robin", {"q1": "Rob", "q2": "Red", "q3": "77"}, via="discord")
        assert nick_log == ["Rob | Red"]
        summary = w.channels[10].sent[-1]
        assert summary[0] == STAFF_ROLE.mention and summary[1]["embed"].description == "New sign-up from robin for Red."
        assert [field.name for field in summary[1]["embed"].fields][:3] == ["What should we call you?", "Which team?", "Pick a colour role"]
        assert not any("Blue team" in str(content) for content, _ in w.channels[10].sent)                # the condition was not met
        assert any(role.id == 77 for role in w.people[ROBIN].roles)                                          # the role they picked
        (room,) = made_channels
        assert room.name == "🔴-team-rob" and room.overwrites[EVERYONE].view_channel is False and room.overwrites[STAFF_ROLE].view_channel is True
        assert room.sent[0][0].startswith("Your team chat, robin.")

        await service.respond(w.guild, {**form, "options": {**form["options"], "multiple": True}}, SAM, "sam", {"q1": "Sam", "q2": "Blue", "q3": str(ADMIN_ROLE.id)}, via="discord")
        assert w.channels[10].sent[-1][0] == f"Blue team, welcome <@{SAM}>!"                                 # matched, ignoring case
        assert ADMIN_ROLE not in w.people[SAM].roles                                                        # never a moderation role from someone's own pick

        # someone with less rank can still edit the questions of a form an administrator gave actions
        assert (await post("forms", user_id=str(STAFF), action="update", form_id=form_id, items=items, options={"actions": full["form"]["options"]["actions"]}))[0] == 200
        status, refused = await post("forms", user_id=str(STAFF), action="update", form_id=form_id, items=items,
                                     options={"actions": full["form"]["options"]["actions"] + [{"on": "submit", "do": "add_role", "role_id": str(STAFF_ROLE.id)}]})
        assert status == 400 and refused["field"] == "action:5" and "at or above your own highest role" in refused["error"]
        status, refused = await post("forms", user_id=str(ADMIN), action="update", form_id=form_id, items=items + [{"kind": "short", "text": ""}])
        assert status == 400 and refused["field"] == "item:3"

    run(storage, scenario)


def test_a_ticket_form_is_set_up_in_one_step_and_its_channel_closes_with_a_transcript(storage):
    async def scenario(w, get, post):
        made_channels = []

        async def create_text_channel(name, category=None, overwrites=None, reason=None):
            channel = Channel(5000 + len(made_channels), name)
            channel.overwrites, channel.deleted = overwrites, False

            async def delete(reason=None):
                channel.deleted = True

            async def history(limit=None, oldest_first=False):
                for content, kwargs in channel.sent:
                    yield NS(created_at=datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc), author=NS(id=999, __str__=lambda self: "bot"),
                             content=content or "", embeds=[kwargs["embed"]] if kwargs.get("embed") else [], attachments=[])

            channel.delete, channel.history = delete, history
            made_channels.append(channel)
            return channel

        w.guild.create_text_channel, w.guild.default_role = create_text_channel, EVERYONE
        category = discord.CategoryChannel.__new__(discord.CategoryChannel)
        category.id = 30
        w.channels[30] = category
        status, missing = await post("forms", user_id=str(ADMIN), action="create", form_type="ticket", ticket={"staff_roles": [str(STAFF_ROLE.id)]})
        assert status == 400 and missing["field"] == "option:button_channel_id"
        status, made = await post("forms", user_id=str(ADMIN), action="create", form_type="ticket", title="Help desk",
                                  ticket={"button_channel_id": "11", "staff_roles": [str(STAFF_ROLE.id)], "category_id": "30", "log_channel_id": "12"})
        assert status == 200 and made["detail"] == "Created the ticket form Help desk and posted its button in #announcements"
        assert made["form"]["answered_in"] == "discord" and made["form"]["status"] == "open"
        posted = w.channels[11].sent[-1]
        assert posted[1]["embed"].title == "Need help?" and posted[1]["view"].children[0].item.label == "Open a ticket"
        _, full = await get(f"forms/{made['form']['id']}", user_id=ADMIN, staff=1)
        assert full["form"]["options"]["ticket"] is True and "number" in full["data"]

        from utils.forms_service import FormsService

        service = FormsService(w.cog.bot)
        form = service.get(GUILD, made["form"]["id"])
        for user in (ROBIN, SAM):
            await service.respond(w.guild, form, user, f"user{user}", {"q1": "A question", "q2": f"help me {user}"}, via="discord")
        assert [channel.name for channel in made_channels] == ["🔴-ticket-1", "🔴-ticket-2"]                        # numbered in order
        first = made_channels[0].sent[0]
        assert first[0] == f"<@{ROBIN}>" and first[1]["embed"].title == "Ticket #1: A question" and "help me 100" in first[1]["embed"].description
        assert first[1]["view"].children[0].item.custom_id.startswith("gform:close:")
        response = forms.responses_of(storage, form["id"], ROBIN)[0]
        assert service.may_close(w.guild, form, response, w.people[ROBIN]) and service.may_close(w.guild, form, response, w.people[STAFF])
        assert not service.may_close(w.guild, form, response, w.people[SAM])                                  # someone else's ticket
        saved = await service.close_ticket(w.guild, made_channels[0], form, response, w.people[STAFF])
        assert saved and made_channels[0].deleted
        log = w.channels[12].sent[-1][1]
        assert "Ticket closed" in log["embed"].title and log["file"].filename == "ticket-1.txt"

        # the form's maker turns on all three buttons; a ticket whose action lost its buttons can still be closed
        from cogs.forms import ticket_view

        action = dict(form["options"]["actions"][0])
        assert action["buttons"] == ["close"] and action["close_button"] is True
        assert forms.clean_action({**action, "buttons": ["reason", "bogus", "solved", "close"]})["buttons"] == ["solved", "close", "reason"]
        assert forms.clean_action({**action, "buttons": []})["log_channel_id"] == ""                         # no closing, no transcript
        old = {key: value for key, value in action.items() if key != "buttons"}                               # as saved before there was a choice
        assert forms.clean_action(old)["buttons"] == ["close"] and forms.clean_action({**old, "close_button": False})["buttons"] == []
        assert forms.ticket_buttons(form, {**old, "close_button": False}) == ["close"]                       # a Ticket form always gets one
        assert forms.ticket_buttons({"options": {"ticket": False}}, {**old, "close_button": False}) == []
        ids = [child.item.custom_id.split(":")[1] for child in ticket_view(7, ["solved", "close", "reason"]).children]
        assert ids == ["solved", "close", "reason"] and ticket_view(7, ["solved"], solved=True).children[0].item.disabled
        second = made_channels[1]
        edits = []

        async def edit(**kwargs):
            edits.append(kwargs)
            second.name = kwargs.get("name", second.name)

        second.edit = edit
        seconds = forms.responses_of(storage, form["id"], SAM)[0]
        await service.solve_ticket(second, w.people[STAFF], seconds)
        await service.desk.renamer.settle()
        assert "marked this ticket as solved" in second.sent[-1][1]["embed"].description and second.name == "✅-ticket-2"
        await service.solve_ticket(second, w.people[STAFF], seconds)
        await service.desk.renamer.settle()
        assert len(edits) == 1                                                                                # renamed once
        told = []

        async def dm(content=None, **kwargs):
            told.append(kwargs["embed"])

        w.people[SAM].send = dm
        sams = forms.responses_of(storage, form["id"], SAM)[0]
        assert await service.close_ticket(w.guild, second, form, sams, w.people[STAFF], "  Sorted   in voice chat ")
        log = w.channels[12].sent[-1][1]
        assert "marked solved" in log["embed"].description and "**Reason:** Sorted in voice chat" in log["embed"].description
        assert "Reason: Sorted in voice chat" in log["file"].fp.read().decode() and second.deleted
        assert len(told) == 1 and "Sorted in voice chat" in told[0].description                               # the person is told why

    run(storage, scenario)


def test_form_data_and_embed_messages(storage):
    from utils.forms_service import FormsService

    async def scenario(w, get, post):
        service = FormsService(w.cog.bot)
        _, made = await post("forms", user_id=str(ADMIN), action="create", template="blank", title="Sign up", answered_in="website")
        items = [{"kind": "short", "text": "Name", "required": True}]
        actions = [{"on": "submit", "do": "post", "channel_id": "10", "style": "embed", "title": "#{number} {q1}", "color": "ff8800",
                    "image": "https://cdn.example/banner.png", "footer": "{date}", "text": "{mention} ({user_id}) joined {server} as #{number} of {responses}.\n{answers}"}]
        assert (await post("forms", user_id=str(ADMIN), action="update", form_id=made["form"]["id"], items=items, status="open", options={"actions": actions}))[0] == 200
        bad = await post("forms", user_id=str(ADMIN), action="update", form_id=made["form"]["id"], options={"actions": [{**actions[0], "image": "javascript:x"}]})
        assert bad[0] == 400 and bad[1]["field"] == "action:0" and "https://" in bad[1]["error"]
        form = service.get(GUILD, made["form"]["id"])
        await service.respond(w.guild, form, ROBIN, "robin", {"q1": "Rob"})
        content, kwargs = w.channels[10].sent[-1]
        embed = kwargs["embed"]
        assert embed.title == "#1 Rob" and embed.color.value == 0xFF8800 and embed.image.url == "https://cdn.example/banner.png"
        assert embed.description.startswith(f"<@{ROBIN}> ({ROBIN}) joined Server as #1 of 1.") and "**Name**\nRob" in embed.description
        assert len(embed.footer.text) == 10                                                                    # the date
        assert set(FormsService.DATA) >= {"number", "answers", "date", "user_id", "joined", "account_created", "members", "form_link"}

    run(storage, scenario)


def test_thread_tickets_have_answering_roles_and_buttons(storage, monkeypatch):
    monkeypatch.setattr("utils.ticket_names.RENAMES_PER_WINDOW", 100)  # the window itself is tested in test_ticket_names.py
    from utils import forms_service
    from utils.forms_service import FormsService

    async def scenario(w, get, post):
        service = FormsService(w.cog.bot)
        _, made = await post("forms", user_id=str(ADMIN), action="create", template="blank", title="Support", answered_in="website")
        items = [{"kind": "short", "text": "Problem", "required": True}]
        action = {"on": "submit", "do": "thread", "channel_id": "12", "roles": [str(STAFF_ROLE.id)], "buttons": ["solved", "close"], "log_channel_id": "10",
                  "name": "help {number}", "text": "Hi {user}."}
        assert forms.clean_action({**action, "do": "post", "channel_id": "10"})["roles"] == []                # only tickets have answering roles
        w.channels[12].bot_moderates = False
        refused = await post("forms", user_id=str(ADMIN), action="update", form_id=made["form"]["id"], items=items, status="open", options={"actions": [action]})
        assert refused[0] == 400 and "Manage Threads" in refused[1]["error"]
        w.channels[12].bot_moderates = True
        bogus = await post("forms", user_id=str(ADMIN), action="update", form_id=made["form"]["id"], items=items, options={"actions": [{**action, "roles": ["31337"]}]})
        assert bogus[0] == 400 and "can answer this ticket" in bogus[1]["error"]
        assert (await post("forms", user_id=str(ADMIN), action="update", form_id=made["form"]["id"], items=items, status="open", options={"actions": [action]}))[0] == 200
        form = service.get(GUILD, made["form"]["id"])
        assert form["options"]["actions"][0]["roles"] == [str(STAFF_ROLE.id)] and form["options"]["actions"][0]["buttons"] == ["solved", "close"]
        assert service.ticket_action(form)["do"] == "thread" and service.answer_roles(form) == {STAFF_ROLE.id}
        await service.respond(w.guild, form, ROBIN, "robin", {"q1": "Broken"})
        thread = w.channels[12].threads[0]
        assert thread.added == [ROBIN]                                                                        # they are added before the first message
        await forms_service.settle()
        assert thread.added == [ROBIN, STAFF]                                                                 # then everyone in the answering roles
        content, kwargs = thread.sent[0]
        assert content.startswith("Hi robin.") and [child.item.custom_id.split(":")[1] for child in kwargs["view"].children] == ["solved", "close"]
        response = forms.responses_of(storage, form["id"], ROBIN)[0]
        assert service.may_close(w.guild, form, response, w.people[ROBIN]) and service.may_close(w.guild, form, response, w.people[STAFF])
        assert service.may_close(w.guild, form, response, w.people[ADMIN]) and not service.may_close(w.guild, form, response, w.people[SAM])
        assert service.answers_tickets(w.guild, form, w.people[STAFF]) and not service.answers_tickets(w.guild, form, w.people[ROBIN])

        # the status in the name follows who wrote last
        async def says(who, *, bot=False):
            author = w.people.get(who) or Member(who, f"user{who}", [EVERYONE], bot=bot)
            changed = await service.note_message(NS(guild=w.guild, channel=thread, author=author))
            await service.desk.renamer.settle()
            return changed

        assert thread.name == "🔴 help 1"
        assert await says(STAFF) == forms.WAITING_ON_THEM and thread.name == "🟡 help 1"
        assert await says(STAFF) is None and thread.renamed == 1                                             # no change, no rename
        assert await says(ROBIN) == forms.WAITING_ON_STAFF and thread.name == "🔴 help 1"
        assert await says(SAM) is None and await says(999, bot=True) is None                                 # not staff, not the person; bots
        assert await says(ADMIN) == forms.WAITING_ON_THEM                                                    # admins count as staff
        assert await service.note_message(NS(guild=w.guild, channel=w.channels[10], author=w.people[ROBIN])) is None   # not a ticket
        await service.solve_ticket(thread, w.people[STAFF], forms.get_response(storage, GUILD, response["id"]))
        await service.desk.renamer.settle()
        assert thread.name == "✅ help 1" and await says(ROBIN) is None and thread.name == "✅ help 1"      # solved stays solved
        response = forms.get_response(storage, GUILD, response["id"])

        # after a restart, a name left behind is put right
        thread.name = "🟡 help 1"
        w.cog.bot._ticket_desk = None
        w.guild.get_channel_or_thread = lambda cid: thread if cid == thread.id else None
        assert service.catch_up() == 1
        await service.desk.renamer.settle()
        assert thread.name == "✅ help 1"

        async def history(limit=None, oldest_first=False):
            for text, _kwargs in thread.sent:
                yield NS(created_at=datetime(2026, 12, 2, tzinfo=timezone.utc), author=NS(id=999, __str__=lambda self: "bot"), content=text or "", embeds=[], attachments=[])

        thread.history = history
        assert await service.close_ticket(w.guild, thread, form, response, w.people[STAFF])
        assert thread.deleted and w.channels[10].sent[-1][1]["file"].filename == "ticket-1.txt"
        assert "marked solved" in w.channels[10].sent[-1][1]["embed"].description
        assert forms.ticket_in(storage, thread.id) is None and thread.id not in service.desk.channels and service.catch_up() == 0

    run(storage, scenario)


def test_adding_staff_to_a_private_thread_respects_the_limits(storage, monkeypatch):
    from utils import forms_service
    from utils.forms_service import FormsService

    async def scenario(w, get, post):
        service = FormsService(w.cog.bot)
        crowd = [Member(2000 + n, f"mod{n}", [EVERYONE, STAFF_ROLE]) for n in range(5)]
        robot = Member(3000, "helper bot", [EVERYONE, STAFF_ROLE], bot=True)
        STAFF_ROLE.members = [w.people[STAFF], *crowd, robot, w.people[ROBIN]]
        thread = await w.channels[12].create_thread(name="t")
        chunked = []

        async def chunk():
            chunked.append(True)

        w.guild.chunked, w.guild.chunk = False, chunk
        action = {"roles": [str(STAFF_ROLE.id), str(ADMIN_ROLE.id), "31337"]}                               # a deleted role is skipped
        monkeypatch.setattr(forms_service, "STAFF_ADD_CAP", 4)
        assert await service.add_staff(w.guild, thread, action, ROBIN) == 4
        assert chunked == [True] and thread.added == [STAFF, 2000, 2001, 2002]                               # no bots, not the opener, capped
        assert await service.add_staff(w.guild, thread, {"roles": []}, ROBIN) == 0
        refused = await w.channels[12].create_thread(name="u")
        calls = []

        async def forbidden(user):
            calls.append(user.id)
            raise discord.Forbidden(NS(status=403, reason="x"), "Missing Permissions")

        refused.add_user = forbidden
        assert await service.add_staff(w.guild, refused, action, ROBIN) == 0 and len(calls) == 1             # stops at the first refusal

    run(storage, scenario)


def test_tickets_from_before_statuses_were_kept(storage, monkeypatch):
    monkeypatch.setattr("utils.ticket_names.RENAMES_PER_WINDOW", 100)  # the window itself is tested in test_ticket_names.py
    """A ticket opened before this has no status: its name is left alone until
    someone writes in it, and an old "solved-" name counts as solved."""
    from utils.forms_service import FormsService

    async def scenario(w, get, post):
        service = FormsService(w.cog.bot)
        _, made = await post("forms", user_id=str(ADMIN), action="create", template="blank", title="Old", answered_in="website")
        action = {"on": "submit", "do": "thread", "channel_id": "12", "roles": [str(STAFF_ROLE.id)], "buttons": ["close"]}
        await post("forms", user_id=str(ADMIN), action="update", form_id=made["form"]["id"], items=[{"kind": "short", "text": "Q"}], status="open", options={"actions": [action]})
        form = service.get(GUILD, made["form"]["id"])
        await service.respond(w.guild, form, ROBIN, "robin", {"q1": "x"})
        await service.respond(w.guild, form, SAM, "sam", {"q1": "y"})
        old_solved, old_open = w.channels[12].threads
        with __import__("utils.db", fromlist=["connect"]).connect(storage) as connection:
            connection.execute("UPDATE form_responses SET ticket_state = ''")
        old_solved.name, old_open.name = "solved-ticket-1", "ticket-2"
        w.cog.bot._ticket_desk = None
        w.guild.get_channel_or_thread = {old_solved.id: old_solved, old_open.id: old_open}.get
        assert service.catch_up() == 0                                                                       # nothing known: left alone
        await service.note_message(NS(guild=w.guild, channel=old_solved, author=w.people[ROBIN]))
        await service.note_message(NS(guild=w.guild, channel=old_open, author=w.people[STAFF]))
        await service.desk.renamer.settle()
        assert old_solved.name == "✅ ticket-1" and old_open.name == "🟡 ticket-2"

    run(storage, scenario)


def test_the_ticket_state_column_is_added_to_an_old_table(storage):
    from utils.db import connect

    with connect(storage) as connection:
        connection.execute("CREATE TABLE form_responses (id INTEGER PRIMARY KEY, form_id INTEGER, guild_id INTEGER, user_id INTEGER, user_name TEXT DEFAULT '',"
                           " answers TEXT DEFAULT '[]', status TEXT DEFAULT 'submitted', test INTEGER DEFAULT 0, decided_by INTEGER, decision_note TEXT DEFAULT '',"
                           " thread_id INTEGER, created_at TEXT, updated_at TEXT, decided_at TEXT, number INTEGER NOT NULL DEFAULT 0)")
        connection.execute("INSERT INTO form_responses (id, form_id, guild_id, user_id, thread_id) VALUES (1, 1, 77, 5, 444)")
    assert forms.ticket_in(storage, 444)["ticket_state"] == "" and [r["id"] for r in forms.open_tickets(storage)] == [1]
