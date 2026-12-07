"""Tags as node trees (owner, 2026-12-06): "A tag is about to run" can block a tag,
"A tag is used" runs after one, and the Run a tag block posts one. A tag's reply
can be switched off, so that only its automations run."""

from __future__ import annotations

import asyncio

import pytest

from nodeworld import World, command_use
from utils import tags as tag_store
from utils.automations import model


def flow(a, b, port="next"):
    return {"from": a, "port": port, "to": b, "toPort": "in"}


def listen(world, trigger, node, options=None):
    return world.save({"v": 2, "trigger": {"type": trigger, "options": options or {}}, "nodes": [node], "links": [flow("trigger", node["id"])]})


def say(content):
    return {"id": "s", "type": "send_message", "options": {"channel": "70", "content": content}}


def tags_cog(world):
    from cogs.tags import Tags

    world.bot.get_cog = world.cogs.get  # /tag asks the automations cog
    return Tags(world.bot)


def use_tag(world, name):
    """Someone runs /tag name. Gives the interaction and the automation runs it set off."""
    cog = tags_cog(world)
    interaction, _ = command_use(world, "tag")
    deleted = []

    async def delete_original_response():
        deleted.append(True)

    interaction.delete_original_response = delete_original_response
    interaction.deleted = deleted
    results = world.fire(lambda: cog.tag.callback(cog, interaction, name))
    return interaction, results


@pytest.fixture
def world(storage):
    world = World(storage)
    tag_store.set_tag(storage, world.guild.id, "rules", "Be nice.", world.mod.id)
    tag_store.set_tag(storage, world.guild.id, "faq", "Read the FAQ.", world.mod.id)
    return world


def test_a_tag_used_runs_its_automation_with_the_tags_variables(world):
    listen(world, "tag_used", say("{member.name} used {tag.name}: {tag.text} ({tag.uses})"))
    interaction, results = use_tag(world, "rules")
    assert interaction.response.sent[0][0] == "Be nice."  # the tag still replies
    assert results and results[0]["status"] == "ok", results
    assert world.channel.sent == ["sam used rules: Be nice. (1)"]


def test_only_these_tags_leaves_other_tags_alone(world):
    listen(world, "tag_used", say("faq used"), {"tags": ["faq"]})
    use_tag(world, "rules")
    assert world.channel.sent == []
    use_tag(world, "faq")
    assert world.channel.sent == ["faq used"]


def test_a_tag_about_to_run_can_block_it(world):
    listen(world, "tag_before", {"id": "b", "type": "block_command", "options": {"message": "No {tag.name} for {member.name}"}})
    interaction, _ = use_tag(world, "rules")
    content, kwargs = interaction.response.sent[0]
    assert content is None and kwargs["embed"].description == "No rules for sam" and kwargs["ephemeral"] is True
    assert tag_store.get_tag(world.storage, world.guild.id, "rules")["uses"] == 0  # a blocked tag isn't counted


def test_a_tag_with_its_reply_off_posts_nothing_and_still_runs_its_automations(world):
    tag_store.set_tag(world.storage, world.guild.id, "rules", "", world.mod.id, reply=False)
    listen(world, "tag_used", say("{member.name} rang the bell"))
    interaction, results = use_tag(world, "rules")
    assert interaction.response.sent == [] and interaction.deleted == [True]  # answered, then taken away
    assert world.channel.sent == ["sam rang the bell"]


def test_the_run_a_tag_block_posts_the_tag_and_sets_off_automations_that_take_bot_actions(world):
    world.save({"v": 2, "bot_actions": True, "trigger": {"type": "tag_used", "options": {"tags": ["faq"]}}, "nodes": [say("ran {tag.name}")],
                "links": [flow("trigger", "s")]})  # a tag the bot ran counts as the bot's own action
    world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}}, "nodes": [{"id": "t", "type": "run_tag", "options": {"tag": "faq"}}],
                "links": [flow("trigger", "t")]}, name="Post the FAQ")
    from cogs.automations import build_event

    results = world.fire(lambda: world.cog.engine.dispatch(build_event("message_sent", world.guild, member=world.sam, channel=world.channel,
                                                                       message=world.message())))
    results += world.fire(lambda: None)  # what the run dispatched (the tag was used) reaches the cog
    assert "Read the FAQ." in world.channel.sent and "ran faq" in world.channel.sent, (world.channel.sent, results)


def test_the_run_a_tag_block_says_when_the_tag_is_gone(world):
    world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}}, "nodes": [{"id": "t", "type": "run_tag", "options": {"tag": "gone"}}],
                "links": [flow("trigger", "t")]})
    from cogs.automations import build_event

    results = world.process(build_event("message_sent", world.guild, member=world.sam, channel=world.channel, message=world.message()))
    assert results[0]["status"] != "ok" and "no tag called gone" in str(results[0]), results


def test_a_tag_needs_text_only_while_it_replies(world):
    with pytest.raises(tag_store.TagError):
        tag_store.set_tag(world.storage, world.guild.id, "bell", "", world.mod.id)
    saved, _ = tag_store.set_tag(world.storage, world.guild.id, "bell", "", world.mod.id, reply=False)
    assert saved["reply"] == 0
    kept, _ = tag_store.set_tag(world.storage, world.guild.id, "bell", "Ding", world.mod.id)  # the switch stays off
    assert kept["reply"] == 0 and kept["content"] == "Ding"


def test_tag_fields_take_tag_names():
    rule = model.validate_rule({"v": 2, "trigger": {"type": "tag_used", "options": {"tags": ["Rules", "faq", "rules"]}}, "nodes": [say("x")], "links": [flow("trigger", "s")]})
    assert rule["trigger"]["options"]["tags"] == ["rules", "faq"]
    with pytest.raises(model.RuleError):
        model.validate_rule({"v": 2, "trigger": {"type": "tag_used", "options": {"tags": ["no spaces!"]}}, "nodes": [say("x")], "links": [flow("trigger", "s")]})


# ---------- tag options (owner, 2026-12-06, "option A": typed slots on /tag) ----------

def test_options_fill_the_typed_slots_in_order_and_become_variables(world):
    tag_store.set_tag(world.storage, world.guild.id, "welcome", "Hi!", world.mod.id, options=[
        {"name": "who", "type": "member", "required": True, "description": "Who to welcome"},
        {"name": "note", "type": "text"}, {"name": "extra", "type": "text"}, {"name": "times", "type": "number"}])
    assert [slot for slot, _ in tag_store.option_slots(tag_store.get_tag(world.storage, world.guild.id, "welcome")["options"])] == \
        ["member", "text", "text2", "number"]
    listen(world, "tag_used", say("{option.who.name}: {option.note} / {option.extra} x{option.times}"))
    cog = tags_cog(world)
    interaction, _ = command_use(world, "tag")
    world.fire(lambda: cog.tag.callback(cog, interaction, "welcome", text="hello", text2="again", number=3.0, member=world.mod))
    assert world.channel.sent == ["mod: hello / again x3"]


def test_a_required_option_left_empty_stops_the_tag(world):
    tag_store.set_tag(world.storage, world.guild.id, "welcome", "Hi!", world.mod.id, options=[{"name": "who", "type": "member", "required": True}])
    listen(world, "tag_used", say("ran"))
    interaction, _ = use_tag(world, "welcome")
    assert "needs `who` (fill in **member**)" in interaction.response.sent[0][1]["embed"].description and world.channel.sent == []


def test_tag_options_are_checked():
    for bad, why in (([{"name": "Bad Name!", "type": "text"}], "Option names"), ([{"name": "a", "type": "sound"}], "option types"),
                     ([{"name": "a", "type": "file"}, {"name": "b", "type": "file"}], "1 file option"),
                     ([{"name": "a", "type": "text"}, {"name": "a", "type": "number"}], "Two options")):
        with pytest.raises(tag_store.TagError, match=why):
            tag_store.clean_options(bad)
    assert tag_store.clean_options([{"name": "Who", "type": "member", "required": 1, "description": "  a   b "}]) == \
        [{"name": "who", "type": "member", "required": True, "description": "a b"}]
