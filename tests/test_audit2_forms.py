"""Audit 2 (2026-12-03), area FRM: tickets, forms and website access.

Tests marked xfail(strict=True) demonstrate a finding and pass once it is fixed.
The others cover behavior that had no test before.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import discord
import pytest

from modfakes import Member, make_interaction
from test_forms_bridge import ADMIN, BOT_ROLE, EVERYONE, GUILD, MEMBER_ROLE, OUTSIDER, ROBIN, SAM, STAFF, STAFF_ROLE, Channel, run
from utils import forms
from utils.db import connect
from utils.settings import update_guild_settings


# ---------- helpers ----------

def ticket_world(w):
    """Give the fake guild create_text_channel and a category, like the existing ticket test."""
    made = []

    async def create_text_channel(name, category=None, overwrites=None, reason=None):
        channel = Channel(5000 + len(made), name)
        channel.overwrites, channel.deleted, channel.category = overwrites, False, category

        async def delete(reason=None):
            channel.deleted = True

        async def history(limit=None, oldest_first=False):
            for content, kwargs in list(channel.sent):
                await asyncio.sleep(0)  # a real history call awaits the API between pages
                yield NS(created_at=datetime(2026, 12, 3, tzinfo=timezone.utc), author=NS(id=999, __str__=lambda self: "bot"),
                         content=content or "", embeds=[], attachments=[])

        channel.delete, channel.history = delete, history
        made.append(channel)
        w.channels[channel.id] = channel  # the guild knows its own channels
        return channel

    w.guild.create_text_channel, w.guild.default_role = create_text_channel, EVERYONE
    category = discord.CategoryChannel.__new__(discord.CategoryChannel)
    category.id = 30
    w.channels[30] = category
    return made


async def make_ticket_form(w, post, staff_roles=None):
    status, made = await post("forms", user_id=str(ADMIN), action="create", form_type="ticket", title="Help desk",
                              ticket={"button_channel_id": "11", "staff_roles": staff_roles or [str(STAFF_ROLE.id)], "category_id": "30", "log_channel_id": "12"})
    assert status == 200, made
    return made["form"]["id"]


async def make_website_form(post, *, items=None, options=None):
    _, made = await post("forms", user_id=str(ADMIN), action="create", template="blank", title="Sign up", answered_in="website")
    form_id = made["form"]["id"]
    status, saved = await post("forms", user_id=str(ADMIN), action="update", form_id=form_id, status="open",
                               items=items or [{"kind": "short", "text": "Name", "required": True}], options=options or {})
    assert status == 200, saved
    return form_id


def service_for(w):
    from utils.forms_service import FormsService

    return FormsService(w.cog.bot)


def cog_for(w):
    from cogs.forms import Forms

    return Forms(w.cog.bot)


def interaction(w, user, channel):
    found = make_interaction(w.guild, user, channel)
    return found


# ---------- coverage: mentions and IDs ----------

def test_answers_cannot_ping_everyone_roles_or_other_members(storage):
    """A post action that quotes the answers pings only the person who answered (and the chosen role)."""
    async def scenario(w, get, post):
        action = {"on": "submit", "do": "post", "channel_id": "10", "text": "{mention} wrote: {q1}"}
        form_id = await make_website_form(post, options={"actions": [action]})
        status, _ = await post(f"forms/{form_id}/respond", user_id=str(ROBIN), user_name="robin", answers={"q1": f"@everyone @here <@&{STAFF_ROLE.id}> <@{SAM}>"})
        assert status == 200
        content, kwargs = w.channels[10].sent[-1]
        assert "@everyone" in content                                                       # the text is posted as typed
        allowed = kwargs["allowed_mentions"]
        assert allowed.everyone is False and allowed.roles is False
        assert [user.id for user in allowed.users] == [ROBIN]                               # never SAM

    run(storage, scenario)


def test_response_ids_are_bound_to_their_form_and_owner(storage):
    """Deciding, removing, withdrawing or editing a response from another form or another person is refused."""
    async def scenario(w, get, post):
        first = await make_website_form(post, options={"review": True, "editable": True})
        second = await make_website_form(post, options={"review": True})
        _, sent = await post(f"forms/{first}/respond", user_id=str(ROBIN), user_name="robin", answers={"q1": "Rob"})
        rid = sent["response_id"]
        assert (await post(f"forms/{second}/decide", user_id=str(ADMIN), action="approve", response_id=str(rid)))[0] == 409
        assert (await post(f"forms/{second}/decide", user_id=str(ADMIN), action="remove", response_id=str(rid)))[0] == 404
        assert (await post(f"forms/{first}/withdraw", user_id=str(SAM), response_id=str(rid)))[0] == 409       # not Sam's
        assert (await post(f"forms/{second}/withdraw", user_id=str(ROBIN), response_id=str(rid)))[0] == 409     # wrong form
        edited = await post(f"forms/{first}/respond", user_id=str(SAM), user_name="sam", answers={"q1": "hijack"}, response_id=str(rid))
        assert edited[0] == 409
        assert forms.get_response(storage, GUILD, rid)["answers"][0]["answer"] == "Rob"
        assert (await post(f"forms/{first}/decide", user_id=str(ROBIN), action="approve", response_id=str(rid)))[0] == 403   # not staff
        assert (await get(f"forms/{first}/responses", user_id=ROBIN))[0] == 403

    run(storage, scenario)


def test_ticket_buttons_refuse_other_members_and_other_guilds(storage):
    """Only the opener and the staff may press a ticket's buttons; a response ID of another guild is not found."""
    async def scenario(w, get, post):
        made = ticket_world(w)
        form_id = await make_ticket_form(w, post)
        service, cog = service_for(w), cog_for(w)
        form = service.get(GUILD, form_id)
        await service.respond(w.guild, form, ROBIN, "robin", {"q1": "A question", "q2": "help"}, via="discord")
        channel = made[0]
        rid = forms.responses_of(storage, form_id, ROBIN)[0]["id"]
        refused = interaction(w, w.people[SAM], channel)
        await cog.ask_to_close(refused, rid)
        assert "Only the person who opened this ticket" in refused.response.sent[0][1]["embed"].description
        assert refused.response.sent[0][1]["embed"].title == "Not Allowed"                # a specific title, not just "Ticket"
        await cog.close(interaction(w, w.people[SAM], channel), rid)
        assert not channel.deleted
        other_guild = NS(**{**vars(w.guild), "id": 78})
        elsewhere = make_interaction(other_guild, w.people[STAFF], channel)
        assert cog._ticket(elsewhere, rid)[2] is None                                        # guild-scoped lookup
        allowed = interaction(w, w.people[STAFF], channel)
        await cog.close(allowed, rid)
        assert channel.deleted and forms.ticket_in(storage, channel.id) is None

    run(storage, scenario)


def test_website_access_needs_membership_unless_the_form_is_for_anyone(storage):
    """A members-only form is invisible to a non-member; an "anyone" form can be answered by any Discord user."""
    async def scenario(w, get, post):
        members_only = await make_website_form(post)
        assert (await get(f"forms/{members_only}", user_id=OUTSIDER))[0] == 404
        assert (await post(f"forms/{members_only}/respond", user_id=str(OUTSIDER), user_name="x", answers={"q1": "hi"}))[0] == 404
        anyone = await make_website_form(post, options={"audience": "anyone"})
        status, page = await get(f"forms/{anyone}", user_id=OUTSIDER)
        assert status == 200 and page["can_respond"] is True
        assert (await post(f"forms/{anyone}/respond", user_id=str(OUTSIDER), user_name="x", answers={"q1": "hi"}))[0] == 200
        assert (await get("forms", user_id=OUTSIDER))[0] == 404                               # no listing for non-members

    run(storage, scenario)


# ---------- findings ----------

def test_withdrawing_does_not_orphan_an_open_ticket(storage):
    """FRM-1, owner's decision: withdrawing closes the open ticket first, its transcript saved as on a normal close, then withdraws."""
    async def scenario(w, get, post):
        made = ticket_world(w)
        form_id = await make_ticket_form(w, post)
        service = service_for(w)
        await service.respond(w.guild, service.get(GUILD, form_id), ROBIN, "robin", {"q1": "A question", "q2": "help"}, via="discord")
        channel = made[0]
        rid = forms.responses_of(storage, form_id, ROBIN)[0]["id"]
        status, body = await post(f"forms/{form_id}/withdraw", user_id=str(ROBIN), response_id=str(rid))   # the website shows a Withdraw button for it
        assert status == 200 and "ticket was closed" in body["detail"]
        assert channel.deleted                                                                 # no ticket left behind with dead buttons
        transcripts = [m for m in w.channels[12].sent if m[1].get("file")]
        assert len(transcripts) == 1 and "withdrew" in transcripts[0][1]["file"].fp.read().decode()
        assert forms.get_response(storage, GUILD, rid) is None and forms.ticket_in(storage, channel.id) is None
        assert channel.id not in service.desk.channels

    run(storage, scenario)


def test_withdrawing_a_ticket_whose_channel_is_gone_still_works(storage):
    async def scenario(w, get, post):
        made = ticket_world(w)
        form_id = await make_ticket_form(w, post)
        service = service_for(w)
        await service.respond(w.guild, service.get(GUILD, form_id), ROBIN, "robin", {"q1": "A question", "q2": "help"}, via="discord")
        del w.channels[made[0].id]                                                              # deleted by hand

        async def fetch_channel(channel_id):
            raise discord.NotFound(NS(status=404, reason="x"), "Unknown Channel")

        w.guild.fetch_channel = fetch_channel
        rid = forms.responses_of(storage, form_id, ROBIN)[0]["id"]
        status, _ = await post(f"forms/{form_id}/withdraw", user_id=str(ROBIN), response_id=str(rid))
        assert status == 200 and forms.get_response(storage, GUILD, rid) is None and not made[0].deleted

    run(storage, scenario)


def test_withdraw_and_resubmit_does_not_replay_actions(storage):
    """FRM-2, owner's decision: a withdrawn response still counts toward one response per person."""
    async def scenario(w, get, post):
        action = {"on": "submit", "do": "post", "channel_id": "10", "text": "New sign-up: {q1}"}
        form_id = await make_website_form(post, options={"multiple": False, "actions": [action]})
        statuses = []
        for _ in range(3):
            status, sent = await post(f"forms/{form_id}/respond", user_id=str(ROBIN), user_name="robin", answers={"q1": "Rob"})
            statuses.append(status)
            if status == 200:
                assert (await post(f"forms/{form_id}/withdraw", user_id=str(ROBIN), response_id=str(sent["response_id"])))[0] == 200
        assert statuses == [200, 409, 409]
        assert len([m for m in w.channels[10].sent if m[0] and m[0].startswith("New sign-up")]) == 1
        _, page = await get(f"forms/{form_id}", user_id=ROBIN)
        assert page["can_respond"] is False and "withdrew" in page["reason"]
        many = await make_website_form(post, options={"multiple": True, "actions": [action]})   # a form that takes several still does
        for _ in range(2):
            status, sent = await post(f"forms/{many}/respond", user_id=str(ROBIN), user_name="robin", answers={"q1": "Rob"})
            assert status == 200
            await post(f"forms/{many}/withdraw", user_id=str(ROBIN), response_id=str(sent["response_id"]))

    run(storage, scenario)


def test_one_member_cannot_open_unlimited_ticket_channels(storage):
    """FRM-3: one open ticket per member per form by default."""
    async def scenario(w, get, post):
        made = ticket_world(w)
        form_id = await make_ticket_form(w, post)
        service = service_for(w)
        refusals = []
        for n in range(10):
            try:
                await service.respond(w.guild, service.get(GUILD, form_id), ROBIN, "robin", {"q1": "A question", "q2": f"spam {n}"}, via="discord")
            except forms.FormError as exc:
                refusals.append(str(exc))
        assert len(made) == 1, f"{len(made)} private channels opened by one member"
        assert len(refusals) == 9 and "already have an open ticket" in refusals[0]
        assert "already have an open ticket" in (await service.standing(w.guild, service.get(GUILD, form_id), ROBIN))["reason"]   # told before the pop-up
        await service.respond(w.guild, service.get(GUILD, form_id), SAM, "sam", {"q1": "A question", "q2": "me too"}, via="discord")
        assert len(made) == 2                                                                  # someone else still can

    run(storage, scenario)


def test_the_open_ticket_limit_is_a_form_setting_and_closed_or_deleted_tickets_free_it(storage):
    async def scenario(w, get, post):
        made = ticket_world(w)
        form_id = await make_ticket_form(w, post)
        service = service_for(w)
        assert service.get(GUILD, form_id)["options"]["ticket_limit"] == 1
        assert forms.clean_options({"ticket_limit": "99"})["ticket_limit"] == 10 and forms.clean_options({"ticket_limit": "0"})["ticket_limit"] == 1
        status, _ = await post("forms", user_id=str(ADMIN), action="update", form_id=form_id, options={"ticket_limit": "2"})
        assert status == 200 and service.get(GUILD, form_id)["options"]["ticket_limit"] == 2

        async def answer(n):
            await service.respond(w.guild, service.get(GUILD, form_id), ROBIN, "robin", {"q1": "A question", "q2": f"help {n}"}, via="discord")

        await answer(1)
        await answer(2)
        with pytest.raises(forms.FormError, match="2 open tickets"):
            await answer(3)
        first = forms.responses_of(storage, form_id, ROBIN)[-1]
        await service.close_ticket(w.guild, made[0], service.get(GUILD, form_id), first, w.people[STAFF])
        await answer(3)                                                                        # a closed one no longer counts
        del w.channels[made[1].id]                                                             # deleted by hand

        async def fetch_channel(channel_id):
            raise discord.NotFound(NS(status=404, reason="x"), "Unknown Channel")

        w.guild.fetch_channel = fetch_channel
        await answer(4)                                                                        # nor does one that is gone
        assert len(made) == 4

    run(storage, scenario)


def test_the_open_form_button_has_a_cooldown_per_person(storage, monkeypatch):
    from cogs import forms as forms_cog

    clock = {"now": 100.0}
    monkeypatch.setattr(forms_cog.time, "monotonic", lambda: clock["now"])

    async def scenario(w, get, post):
        cog = cog_for(w)
        assert cog.button_wait(ROBIN) == 0
        assert cog.button_wait(ROBIN) == pytest.approx(10.0) and cog.button_wait(SAM) == 0
        clock["now"] += 10
        assert cog.button_wait(ROBIN) == 0

    run(storage, scenario)


def test_forms_module_off_stops_website_answers(storage):
    async def scenario(w, get, post):
        action = {"on": "submit", "do": "post", "channel_id": "10", "text": "got {q1}"}
        form_id = await make_website_form(post, options={"actions": [action]})
        update_guild_settings(storage, GUILD, {"forms_enabled": False})
        before = len(w.channels[10].sent)
        status, _ = await post(f"forms/{form_id}/respond", user_id=str(ROBIN), user_name="robin", answers={"q1": "Rob"})
        assert status != 200 and len(w.channels[10].sent) == before
        assert (await get(f"forms/{form_id}", user_id=ROBIN))[0] == 404                       # nor shown to people answering
        assert (await get("forms", user_id=ROBIN))[1]["forms"] == []
        assert (await get(f"forms/{form_id}", user_id=ADMIN, staff=1))[0] == 200              # staff can still work on it
        update_guild_settings(storage, GUILD, {"forms_enabled": True})
        assert (await post(f"forms/{form_id}/respond", user_id=str(ROBIN), user_name="robin", answers={"q1": "Rob"}))[0] == 200

    run(storage, scenario)


def test_channel_picker_hides_private_channels_from_non_members(storage):
    async def scenario(w, get, post):
        class Hidden(Channel):
            def permissions_for(self, member):
                return discord.Permissions(view_channel=member.id in (ADMIN, 999))

        w.guild.text_channels.append(Hidden(13, "staff-secrets"))
        form_id = await make_website_form(post, items=[{"kind": "channel", "text": "Where?", "required": True}], options={"audience": "anyone"})
        _, as_member = await get(f"forms/{form_id}", user_id=ROBIN)
        assert "staff-secrets" not in [c["name"] for c in as_member["pickers"]["channels"]]   # members are filtered
        status, as_outsider = await get(f"forms/{form_id}", user_id=OUTSIDER)
        assert status == 200
        assert "staff-secrets" not in [c["name"] for c in as_outsider["pickers"]["channels"]]
        assert "responses" in [c["name"] for c in as_outsider["pickers"]["channels"]]           # what @everyone can see is still offered

    run(storage, scenario)


def test_everyone_is_not_an_answering_role(storage):
    async def scenario(w, get, post):
        made = ticket_world(w)
        status, body = await post("forms", user_id=str(ADMIN), action="create", form_type="ticket", title="Help desk",
                                  ticket={"button_channel_id": "11", "staff_roles": [str(EVERYONE.id)], "category_id": "30"})
        if status == 200:
            service = service_for(w)
            await service.respond(w.guild, service.get(GUILD, body["form"]["id"]), ROBIN, "robin", {"q1": "A question", "q2": "private"}, via="discord")
            overwrite = made[0].overwrites[EVERYONE]
            assert not overwrite.view_channel, "the ticket channel is visible to @everyone"
            assert not service.may_close(w.guild, service.get(GUILD, body["form"]["id"]), forms.responses_of(storage, body["form"]["id"], ROBIN)[0], w.people[SAM])
        assert status == 400 and "@everyone" in body["error"]
        BOT_ROLE.managed = True
        try:
            status, body = await post("forms", user_id=str(ADMIN), action="create", form_type="ticket", title="Help desk",
                                      ticket={"button_channel_id": "11", "staff_roles": [str(BOT_ROLE.id)], "category_id": "30"})
            assert status == 400 and "app or a bot" in body["error"]
        finally:
            BOT_ROLE.managed = False


def test_a_ticket_saved_with_everyone_earlier_stays_private(storage):
    """A form saved before @everyone was refused: its channel keeps the @everyone deny, and @everyone is not staff."""
    async def scenario(w, get, post):
        made = ticket_world(w)
        form_id = await make_ticket_form(w, post)
        form = forms.get_form(storage, GUILD, form_id)
        action = {**form["options"]["actions"][0], "roles": [str(EVERYONE.id), str(STAFF_ROLE.id)]}
        with connect(storage) as connection:
            connection.execute("UPDATE forms SET options = ? WHERE id = ?", (json.dumps({**form["options"], "actions": [action]}), form_id))
        service = service_for(w)
        form = service.get(GUILD, form_id)
        await service.respond(w.guild, form, ROBIN, "robin", {"q1": "A question", "q2": "private"}, via="discord")
        assert made[0].overwrites[EVERYONE].view_channel is False and made[0].overwrites[STAFF_ROLE].view_channel is True
        assert not service.answers_tickets(w.guild, form, w.people[SAM]) and service.answers_tickets(w.guild, form, w.people[STAFF])

    run(storage, scenario)


def test_ticket_is_not_deleted_when_its_transcript_fails(storage):
    async def scenario(w, get, post):
        made = ticket_world(w)
        form_id = await make_ticket_form(w, post)
        service = service_for(w)
        form = service.get(GUILD, form_id)
        await service.respond(w.guild, form, ROBIN, "robin", {"q1": "A question", "q2": "help"}, via="discord")

        async def refuse(*args, **kwargs):
            raise discord.HTTPException(NS(status=403, reason="Forbidden"), "Missing Access")

        w.channels[12].send = refuse
        response = forms.responses_of(storage, form_id, ROBIN)[0]
        saved = await service.close_ticket(w.guild, made[0], form, response, w.people[STAFF])
        assert saved is False                                                                 # it knows it failed
        assert not made[0].deleted, "the conversation is gone with no transcript"

    run(storage, scenario)


def test_the_closer_is_told_why_and_offered_to_close_without_a_transcript(storage):
    async def scenario(w, get, post):
        made = ticket_world(w)
        form_id = await make_ticket_form(w, post)
        service, cog = service_for(w), cog_for(w)
        await service.respond(w.guild, service.get(GUILD, form_id), ROBIN, "robin", {"q1": "A question", "q2": "help"}, via="discord")
        channel = made[0]
        rid = forms.responses_of(storage, form_id, ROBIN)[0]["id"]
        asking = interaction(w, w.people[STAFF], channel)
        await cog.ask_to_close(asking, rid)
        assert "A transcript is saved" in asking.response.sent[0][1]["embed"].description
        del w.channels[12]                                                                     # the transcript channel was deleted
        asking = interaction(w, w.people[STAFF], channel)
        await cog.ask_to_close(asking, rid)
        assert "no longer exists" in asking.response.sent[0][1]["embed"].description
        status, body = await post(f"forms/{form_id}/withdraw", user_id=str(ROBIN), response_id=str(rid))
        assert status == 409 and "transcript" in body["error"] and forms.get_response(storage, GUILD, rid) is not None   # nothing is lost
        closing = interaction(w, w.people[STAFF], channel)
        await cog.close(closing, rid)
        assert not channel.deleted
        told = closing.followups[0]
        assert told["embed"].title == "Transcript Not Saved" and "no longer exists" in told["embed"].description
        offered = told["view"]
        assert offered.children[0].label == "Close without transcript"
        await offered.confirm.callback(interaction(w, w.people[SAM], channel))                 # not whoever tried
        assert not channel.deleted
        await offered.confirm.callback(interaction(w, w.people[STAFF], channel))
        assert channel.deleted and forms.ticket_in(storage, channel.id) is None

    run(storage, scenario)


def test_the_action_that_opened_a_ticket_decides_its_transcript_and_buttons(storage):
    """FRM-12 (F-90): with two ticket actions, a ticket uses the one that opened it, not the form's first."""
    async def scenario(w, get, post):
        service, cog = service_for(w), cog_for(w)
        first = {"on": "submit", "do": "thread", "channel_id": "12", "roles": [str(STAFF_ROLE.id)], "buttons": ["close"], "log_channel_id": "10",
                 "if_question": "q1", "if_value": "a", "name": "a {number}"}
        second = {**first, "buttons": ["solved", "close", "reason"], "log_channel_id": "11", "if_value": "b", "name": "b {number}"}
        form_id = await make_website_form(post, options={"actions": [first, second], "multiple": True})
        form = service.get(GUILD, form_id)
        await service.respond(w.guild, form, ROBIN, "robin", {"q1": "b"})
        thread = w.channels[12].threads[0]
        response = forms.responses_of(storage, form_id, ROBIN)[0]
        assert response["ticket_action"] == 1 and service.ticket_action_for(form, response)["log_channel_id"] == "11"
        drawn = []
        solving = interaction(w, w.people[STAFF], thread)

        async def edit_message(**kwargs):
            drawn.append(kwargs["view"])

        solving.response.edit_message = edit_message
        await cog.solve(solving, response["id"])
        assert [child.item.custom_id.split(":")[1] for child in drawn[0].children] == ["solved", "close", "reason"]

        async def history(limit=None, oldest_first=False):
            for text, _kwargs in thread.sent:
                yield NS(created_at=datetime(2026, 12, 3, tzinfo=timezone.utc), author=NS(id=999, __str__=lambda self: "bot"), content=text or "", embeds=[], attachments=[])

        thread.history = history
        before = len(w.channels[10].sent)
        assert await service.close_ticket(w.guild, thread, form, forms.get_response(storage, GUILD, response["id"]), w.people[STAFF])
        assert w.channels[11].sent[-1][1]["file"].filename == "ticket-1.txt" and len(w.channels[10].sent) == before

    run(storage, scenario)


def test_a_failed_ticket_action_is_reported(storage):
    async def scenario(w, get, post):
        made = ticket_world(w)
        form_id = await make_ticket_form(w, post)
        del w.channels[30]                                                                    # the ticket category was deleted
        service = service_for(w)
        result = await service.respond(w.guild, service.get(GUILD, form_id), ROBIN, "robin", {"q1": "A question", "q2": "help"}, via="discord")
        assert made == []                                                                     # no ticket channel
        assert result.get("failed") and result["ticket_failed"], result
        update_guild_settings(storage, GUILD, {"mod_log_channel_id": "10"})
        before = len(w.channels[10].sent)
        cog = cog_for(w)
        sending = interaction(w, w.people[SAM], w.channels[11])
        await cog.take(sending, service.get(GUILD, form_id), {"q1": "A question", "q2": "help"})
        told = sending.response.sent[-1][1]["embed"]
        assert told.title == "Ticket Not Opened" and "We couldn't open your ticket. Staff have been told" in told.description
        reported = w.channels[10].sent[before:]
        assert len(reported) == 1 and reported[0][1]["embed"].title == "🎫 Ticket Not Opened" and "category is gone" in reported[0][1]["embed"].description
        assert reported[0][1]["allowed_mentions"].users is False

    run(storage, scenario)


def test_closing_twice_at_once_saves_one_transcript(storage):
    async def scenario(w, get, post):
        made = ticket_world(w)
        form_id = await make_ticket_form(w, post)
        service = service_for(w)
        form = service.get(GUILD, form_id)
        await service.respond(w.guild, form, ROBIN, "robin", {"q1": "A question", "q2": "help"}, via="discord")
        response = forms.responses_of(storage, form_id, ROBIN)[0]
        before = len(w.channels[12].sent)
        await asyncio.gather(service.close_ticket(w.guild, made[0], form, response, w.people[STAFF], "done"),
                             service.close_ticket(w.guild, made[0], form, response, w.people[ADMIN], "done"), return_exceptions=True)
        transcripts = [m for m in w.channels[12].sent[before:] if m[1].get("file")]
        assert len(transcripts) == 1, f"{len(transcripts)} transcripts"
        assert made[0].deleted and service.desk.closing == set()
        late = interaction(w, w.people[ADMIN], made[0])
        await cog_for(w).close(late, response["id"])                                          # a close that comes after is told so
        assert late.followups[-1]["embed"].title == "Already Closing" and "already closed" in late.followups[-1]["embed"].description

    run(storage, scenario)


def test_renamer_forgets_closed_tickets(storage, monkeypatch):
    monkeypatch.setattr("utils.ticket_names.RENAMES_PER_WINDOW", 100)

    async def scenario(w, get, post):
        made = ticket_world(w)
        form_id = await make_ticket_form(w, post)
        service = service_for(w)
        form = service.get(GUILD, form_id)
        await service.respond(w.guild, form, ROBIN, "robin", {"q1": "A question", "q2": "help"}, via="discord")
        response = forms.responses_of(storage, form_id, ROBIN)[0]
        await service.solve_ticket(made[0], w.people[STAFF], response)
        await service.desk.renamer.settle()
        assert made[0].name.startswith("✅")
        await service.close_ticket(w.guild, made[0], form, forms.get_response(storage, GUILD, response["id"]), w.people[STAFF])
        renamer = service.desk.renamer
        assert made[0].id not in renamer.channels and made[0].id not in renamer.renames

    run(storage, scenario)


def test_saving_a_thread_ticket_warns_when_those_answering_cannot_see_the_channel(storage):
    """FRM-11 (UX-50): a private thread is invisible to anyone who can't view its channel, even once added to it."""
    async def scenario(w, get, post):
        class StaffOnly(Channel):
            def permissions_for(self, who):
                seen = who.id in (ADMIN, STAFF, 999, STAFF_ROLE.id)
                return discord.Permissions(view_channel=seen, send_messages=seen, embed_links=True, manage_threads=getattr(who, "bot", False))

        w.channels[13] = StaffOnly(13, "staff-tickets")
        form_id = await make_website_form(post)
        action = {"on": "submit", "do": "thread", "channel_id": "13", "roles": [str(STAFF_ROLE.id), str(MEMBER_ROLE.id)], "buttons": ["close"]}
        status, body = await post("forms", user_id=str(ADMIN), action="update", form_id=form_id, options={"actions": [action]})
        assert status == 200                                                                   # saved: it is a warning, not a refusal
        assert len(body["warnings"]) == 2 and "can't see #staff-tickets" in body["warnings"][0] and body["warnings"][1].startswith("@Member can't see")
        assert "Warning: People answering this form can't see #staff-tickets" in body["detail"] and not body["detail"].endswith(".")
        visible = {**action, "channel_id": "12", "roles": [str(STAFF_ROLE.id)]}
        status, body = await post("forms", user_id=str(ADMIN), action="update", form_id=form_id, options={"actions": [visible]})
        assert status == 200 and body["warnings"] == [] and body["detail"] == "Saved the form Sign up"

    run(storage, scenario)


def test_a_rate_limited_ticket_says_when_it_will_work_without_a_traceback(storage, caplog):
    async def scenario(w, get, post):
        ticket_world(w)
        form_id = await make_ticket_form(w, post)

        async def limited(*args, **kwargs):
            raise discord.RateLimited(7200.0)

        w.guild.create_text_channel = limited
        service = service_for(w)
        with caplog.at_level("WARNING"):
            result = await service.respond(w.guild, service.get(GUILD, form_id), ROBIN, "robin", {"q1": "A question", "q2": "help"}, via="discord")
        assert result["ticket_failed"] and any("limiting how many channels" in f and "about 2 hours" in f for f in result["failed"]), result
        assert not any(r.levelname == "ERROR" for r in caplog.records)

    run(storage, scenario)
