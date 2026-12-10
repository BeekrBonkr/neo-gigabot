"""Forms in automations (owner, 2026-12-07): the answers as outputs and {answer.qN}, the
about-to-send, decided, ticket and open/close events, four blocks and two info nodes."""

from __future__ import annotations

import asyncio

import pytest

from nodeworld import World
from utils import forms
from utils.automations import graph
from utils.forms_service import FormError, FormsService
from utils.settings import update_guild_settings

ITEMS = [{"kind": "short", "text": "Your name", "required": True}, {"kind": "member", "text": "Who sent you"},
         {"kind": "number", "text": "Age", "min": 1, "max": 120}, {"kind": "role", "text": "Pick a role"}]


def flow(a, b, port="next"):
    return {"from": a, "port": port, "to": b, "toPort": "in"}


def say(content, node_id="s"):
    return {"id": node_id, "type": "send_message", "options": {"channel": "70", "content": content}}


@pytest.fixture
def world(storage):
    world = World(storage)
    update_guild_settings(storage, world.guild.id, {"forms_enabled": True})
    world.guild.fetch_ban = None
    return world


def make_form(world, review=False, **options):
    form = forms.create_form(world.storage, world.guild.id, world.mod.id, title="Staff application", items=ITEMS,
                             options={"review": review, **options})
    return forms.update_form(world.storage, world.guild.id, form["id"], status=forms.OPEN)


def answers(world):
    return {"q1": "Sam", "q2": str(world.mod.id), "q3": "19", "q4": str(world.low.id)}


def send(world, form, member=None):
    """Someone sends the form, as the website or Discord would."""
    member = member or world.sam
    service = FormsService(world.bot)
    holder = {}

    async def go():
        holder["result"] = await service.respond(world.guild, form, member.id, member.name, answers(world))
    results = world.fire(go)
    return holder.get("result"), results


def test_answers_are_variables_and_wired_outputs(world):
    form = make_form(world)
    world.save({"v": 2, "trigger": {"type": "form_submitted", "options": {"form": str(form["id"])}},
                "nodes": [{"id": "r", "type": "add_role", "options": {}}, say("{answer.q1} ({answer.q3}) via {answer.q2.name}")],
                "links": [flow("trigger", "r"), flow("r", "s"), {"from": "trigger", "port": "ans:member:q2", "to": "r", "toPort": "@member"},
                          {"from": "trigger", "port": "ans:role:q4", "to": "r", "toPort": "role"}]})
    result, runs = send(world, form)
    assert runs and runs[0]["status"] == "ok", runs
    assert world.low in world.mod.roles  # the role picked in the answers went to the member picked in the answers
    assert world.channel.sent == ["Sam (19) via mod"]
    assert graph.answer_port("ans:number:q3") == {"port": "ans:number:q3", "type": "number"} and graph.answer_port("ans:file:q1") is None


def test_only_this_form_still_takes_an_older_automations_title(world):
    form = make_form(world)
    world.save({"v": 2, "trigger": {"type": "form_submitted", "options": {"form": "staff application"}}, "nodes": [say("got it")],
                "links": [flow("trigger", "s")]})
    send(world, form)
    assert world.channel.sent == ["got it"]


def test_about_to_send_can_refuse_the_answers(world):
    form = make_form(world)
    world.save({"v": 2, "trigger": {"type": "form_before", "options": {}},
                "nodes": [{"id": "b", "type": "block_command", "options": {"message": "Not before your 7th day, {member.name}."}}],
                "links": [flow("trigger", "b")]})
    with pytest.raises(FormError, match="Not before your 7th day, sam."):
        asyncio.run(FormsService(world.bot).respond(world.guild, form, world.sam.id, "sam", answers(world)))
    assert forms.count_responses(world.storage, form["id"]) == 0


def test_an_automation_approves_and_the_decided_event_follows(world):
    form = make_form(world, review=True)
    world.save({"v": 2, "trigger": {"type": "form_submitted", "options": {"form": str(form["id"])}},
                "nodes": [{"id": "d", "type": "decide_response", "options": {"decision": "approve", "note": "Welcome, {answer.q1}!"}}],
                "links": [flow("trigger", "d")]}, "Auto review")
    world.save({"v": 2, "bot_actions": True, "trigger": {"type": "form_decided", "options": {"outcome": "approved"}},
                "nodes": [say("{response.outcome}: {response.note}")], "links": [flow("trigger", "s")]}, "On decided")
    result, runs = send(world, form)
    response = forms.get_response(world.storage, world.guild.id, result["response_id"])
    assert response["status"] == forms.APPROVED and response["decision_note"] == "Welcome, Sam!"


def test_staff_deciding_fires_the_decided_event_with_its_outcome(world):
    form = make_form(world, review=True)
    world.save({"v": 2, "trigger": {"type": "form_decided", "options": {"outcome": "denied"}}, "nodes": [say("denied {answer.q1}")],
                "links": [flow("trigger", "s")]})
    result, _ = send(world, form)
    service = FormsService(world.bot)
    world.fire(lambda: service.decide(world.guild, form, result["response_id"], False, world.mod, "No"))
    assert world.channel.sent == ["denied Sam"]


def test_ticket_changes_fire_with_their_state(world):
    from utils.automations import hooks

    form = make_form(world)
    result, _ = send(world, form)
    response = forms.get_response(world.storage, world.guild.id, result["response_id"])
    world.save({"v": 2, "trigger": {"type": "form_ticket", "options": {"state": "solved"}}, "nodes": [say("{ticket.state} by {ticket.by}")],
                "links": [flow("trigger", "s")]})
    world.fire(lambda: hooks.form_ticket(world.bot, world.guild, form, response, "staff", channel=world.channel, by=world.sam))
    world.fire(lambda: hooks.form_ticket(world.bot, world.guild, form, response, forms.SOLVED, channel=world.channel, by=world.mod))
    assert world.channel.sent == ["solved by mod"]


def test_a_form_opening_or_closing_is_seen_within_a_minute(world):
    form = make_form(world)
    world.save({"v": 2, "trigger": {"type": "form_open_changed", "options": {"form": str(form["id"])}}, "nodes": [say("{form.title} {form.state}")],
                "links": [flow("trigger", "s")]})
    assert world.fire(world.cog.watch_forms) == []  # the first look only remembers
    forms.update_form(world.storage, world.guild.id, form["id"], status=forms.CLOSED)
    world.fire(world.cog.watch_forms)
    forms.update_form(world.storage, world.guild.id, form["id"], status=forms.OPEN)
    world.fire(world.cog.watch_forms)
    assert world.channel.sent == ["Staff application closed", "Staff application opened"]


def test_open_close_and_post_button_blocks(world):
    form = make_form(world)
    world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}},
                "nodes": [{"id": "p", "type": "post_form_button", "options": {"form": str(form["id"]), "channel": "70"}},
                          {"id": "c", "type": "set_form_open", "options": {"form": str(form["id"]), "state": "closed"}}],
                "links": [flow("trigger", "p"), flow("p", "c")]})
    runs = world.process(_message_event(world))
    assert runs[0]["status"] == "ok", runs
    assert forms.get_form(world.storage, world.guild.id, form["id"])["status"] == forms.CLOSED
    content, embed = world.channel.sent[-1]
    assert "Staff application" in (embed.title or "") + (content or "")
    runs = world.process(_message_event(world))  # closed now: no button for a closed form
    assert runs[0]["status"] != "ok"


def _message_event(world):
    from cogs.automations import build_event

    return build_event("message_sent", world.guild, member=world.sam, channel=world.channel, message=world.message())


def test_post_the_answers_in_a_channel_or_a_dm(world):
    form = make_form(world)
    world.save({"v": 2, "trigger": {"type": "form_submitted", "options": {}},
                "nodes": [{"id": "a", "type": "post_answers", "options": {"where": "channel", "channel": "90", "text": "From {answer.q1}"}},
                          {"id": "d", "type": "post_answers", "options": {"where": "dm"}}],
                "links": [flow("trigger", "a"), flow("a", "d")]})
    send(world, form)
    _, embed = world.log.sent[-1]
    assert embed.description == "From Sam" and [f.name for f in embed.fields][:2] == ["Your name", "Who sent you"]
    assert world.sam.dms and world.sam.dms[-1].fields[0].value == "Sam"


def test_form_info_and_form_history(world):
    form = make_form(world)
    send(world, form)
    world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}},
                "nodes": [{"id": "i", "type": "form_info", "options": {"form": str(form["id"])}},
                          {"id": "h", "type": "form_member", "options": {"form": str(form["id"])}},
                          {"id": "j", "type": "join", "options": {"sep": "/"}}, say("x")],
                "links": [flow("trigger", "s"), {"from": "i", "port": "responses", "to": "j", "toPort": "a"},
                          {"from": "h", "port": "count", "to": "j", "toPort": "b"}, {"from": "j", "port": "out", "to": "s", "toPort": "content"}]})
    world.process(_message_event(world))
    assert world.channel.sent[-1] == "11"  # 1 response, sent 1 time
