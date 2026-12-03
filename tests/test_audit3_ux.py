"""Audit 3, UX and wording: automations after the node editor v2 work. The
catalog's Scratch-style labels and help against what the blocks do, the
missing-permission notices, drafts and publishing, the Discord-side
/automation and /schedule wording, and the move of /schedule into automations."""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord
import pytest

from cogs.automations import Automations, build_event
from modfakes import make_interaction, said
from test_automations_bridge import GUILD, MANAGER, WELCOME, run
from test_automations_discord import setup_server
from utils.automations import engine, flow, graph, migrate_schedules, model, store
from utils.automations.engine import StepError, Text
from utils.settings import get_guild_settings, update_guild_settings


def refused(message="Missing Permissions"):
    async def send(*args, **kwargs):
        raise discord.Forbidden(NS(status=403, reason="Forbidden"), message)
    return send


# ---------- new findings ----------

@pytest.mark.xfail(strict=True, reason="UXR-2: a DM to someone with DMs closed is reported as a missing bot permission, and the mod log is told so")
def test_a_closed_dm_is_not_reported_as_a_missing_permission(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    update_guild_settings(storage, guild.id, {"logging_channel_id": channel.id})
    cog = Automations(bot)
    sam.send = refused("Cannot send messages to this user")
    event = build_event("member_join", guild, member=sam)
    automation = {"id": 7, "name": "Greeter", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}
    step = {"type": "dm_member", "options": {"content": "Welcome!"}}
    with pytest.raises(StepError) as caught:
        asyncio.run(cog.executor.perform(step, event, automation, Text(event, random.Random())))
    notes = [embed for _, embed, _ in channel.sent if embed is not None and "Permission" in (embed.title or "")]
    assert notes == []
    assert "permission" not in str(caught.value).lower()


def test_moved_scheduled_actions_keep_running(storage):
    from utils import schedules as old

    old.add(storage, 1, 70, "Daily news", datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2), 1440, 5)
    assert not get_guild_settings(storage, 1).get("automations_enabled")  # a server that never used automations
    made = migrate_schedules.migrate(storage)
    assert len(made) == 1 and store.get(storage, 1, made[0])["active"]
    assert get_guild_settings(storage, 1).get("automations_enabled")


def test_scheduled_actions_that_were_switched_off_stay_off(storage):
    from utils import schedules as old

    update_guild_settings(storage, 2, {"schedules_enabled": False})
    old.add(storage, 2, 70, "Weekly", datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2), 10080, 5)
    made = migrate_schedules.migrate(storage)
    assert len(made) == 1 and not store.get(storage, 2, made[0])["active"]
    assert not get_guild_settings(storage, 2).get("automations_enabled")


@pytest.mark.xfail(strict=True, reason="UXR-7: Publish leaves a never-published draft switched off, but switches a brand-new one on")
def test_publish_gives_the_same_state_with_or_without_a_draft_first(storage):
    rule = {"trigger": {"type": "member_join"}, "steps": [{"type": "send_message", "options": {"channel": "70", "content": "hi"}}]}
    direct = store.save(storage, 1, "Direct", rule, 5)
    drafted = store.save_draft(storage, 1, "Drafted", rule, 5)
    published = store.save(storage, 1, "Drafted", drafted["draft"], 5, drafted["id"])
    assert published["published"] and direct["published"]
    assert published["active"] == direct["active"]


@pytest.mark.xfail(strict=True, reason="UXR-7: publishing a server's first automation after a draft leaves the Automations module off")
def test_publishing_the_first_automation_after_a_draft_turns_the_module_on(storage):
    async def scenario(w, get, post):
        update_guild_settings(w.storage, GUILD, {"automations_enabled": False})
        status, reply = await post(user_id=MANAGER, action="draft", name="Roles", rule=WELCOME)
        assert status == 200
        status, reply = await post(user_id=MANAGER, action="save", id=reply["id"], name="Roles", rule=WELCOME)
        assert status == 200 and reply["detail"].startswith("Published")
        assert get_guild_settings(w.storage, GUILD).get("automations_enabled")

    run(storage, scenario)


@pytest.mark.xfail(strict=True, reason="UXR-8: the run log calls Call automation 'Run another automation'")
def test_the_run_log_uses_the_blocks_editor_names(storage):
    async def go():
        engine_ = NS(storage_path=storage)
        results = []
        event = NS(guild_id=1, depth=0, type="member_join", values={}, facts={}, objects={}, summary="")
        with pytest.raises(StepError):
            await engine._flow_run(engine_, {"options": {"automation": "999"}}, {"name": "A"}, event, results, False, None, None)
        return results

    results = asyncio.run(go())
    assert results[0]["label"] == model.STEPS["run_automation"]["label"]


@pytest.mark.xfail(strict=True, reason="UXR-8: /automation button and /schedule still name events by their old wording")
def test_discord_replies_name_events_as_the_editor_does():
    from cogs.schedules import Schedules

    button_text = Automations.button.description
    moved = Schedules(NS(storage_path=None, config=NS(website_url=""))).moved(1)
    assert model.TRIGGERS["button_pressed"]["label"] in button_text
    assert model.TRIGGERS["schedule"]["label"] in moved


@pytest.mark.xfail(strict=True, reason="UXR-6: /automation list shows a never-published draft like an automation that is just off")
def test_automation_list_marks_drafts(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    store.save_draft(storage, guild.id, "Half done", {"v": 2, "trigger": {"type": "member_join", "options": {}}, "nodes": [], "links": []}, mod.id)
    cog = Automations(bot)
    interaction = make_interaction(guild, mod, channel)
    asyncio.run(cog.list_automations.callback(cog, interaction))
    text = said(interaction)
    assert "Half done" in text and "draft" in text.lower()


# ---------- regressions and features worth pinning ----------

def test_every_node_has_a_scratch_label_and_keeps_a_phrase_for_sentences():
    for table in (model.TRIGGERS, model.CONDITIONS, model.STEPS):
        for key, spec in table.items():
            assert spec["label"] == model.SCRATCH_LABELS[key], key
            assert spec["phrase"] and spec["phrase"] != spec["label"] or key in ("wait", "wait_until", "remove_reactions", "block_command"), key
    assert all(label.startswith("When ") for label in (model.TRIGGERS[k]["label"] for k in model.TRIGGERS))
    scope = next(f for f in model.STEPS["set_variable"]["fields"] if f["key"] == "scope")
    assert scope["choice_labels"] == {"local": "Local (this run)", "server": "Global", "member": "Per-member"}


def test_summaries_read_as_sentences_not_block_names():
    rule = {"trigger": {"type": "member_join"}, "steps": [{"type": "add_role", "options": {"role": "1"}}]}
    text = model.summary(model.validate_rule(rule), {"1": "Member"})
    assert text == "When a member joins: give the member a role @Member."
    assert "When when" not in model.summary(model.validate_rule({"trigger": {"type": "schedule", "options": {}},
                                                                  "steps": [{"type": "send_message", "options": {"channel": "5", "content": "x"}}]}))


class _Run:
    def __init__(self, wired=()):
        self.engine = NS(rng=random.Random(1), now=lambda: datetime(2026, 12, 7, 15, 30, tzinfo=timezone.utc))  # a Monday
        self._wired = set(wired)

    def wired(self, node_id, port):
        return (node_id, port) in self._wired


def test_operator_help_matches_what_they_do():
    run_ = _Run()
    op = flow._operate
    assert "1 is the first" in graph.OPERATORS["letter_of"]["help"] and op("letter_of", {"text": "abc", "index": 1}, run_) == "a"
    assert op("letter_of", {"text": "abc", "index": 9}, run_) == ""  # "Empty past the end"
    assert op("split_part", {"text": "a b c", "separator": " ", "index": 2}, run_) == "b"
    assert "1 is Monday" in graph.OPERATORS["time_part"]["help"]
    monday = datetime(2026, 12, 7, 12, tzinfo=timezone.utc).timestamp()
    assert op("time_part", {"part": "weekday", "time": monday, "timezone": "UTC"}, run_) == 1.0
    assert {op("math", {"op": "random", "a": 1, "b": 3}, run_) for _ in range(60)} == {1.0, 2.0, 3.0}  # "from A to B", both included
    assert op("compare", {"a": "Hello", "op": "eq", "b": "hello"}, run_) is True  # "as text (any case)"
    assert op("compare", {"a": "10", "op": "gt", "b": "9"}, run_) is True        # "as numbers when both are numbers"
    assert op("text_replace", {"text": "Hi hi", "find": "HI", "with": "yo"}, run_) == "yo yo"  # "(any case)"


def test_a_wired_regex_pattern_is_matched_as_plain_text():
    # Help says "matches (a regular expression)"; a wired pattern is literal on purpose (no slow patterns from members).
    run_ = _Run(wired={("n", "pattern")})
    assert flow._operate("text_test", {"text": "a+b", "op": "regex", "pattern": "a+b"}, run_, "n") is True
    assert flow._operate("text_test", {"text": "aab", "op": "regex", "pattern": "a+b"}, run_, "n") is False


def test_a_missing_bot_permission_is_named_per_block_and_per_channel(storage):
    from utils.automations import access

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    guild.me = NS(id=999, guild_permissions=discord.Permissions(view_channel=True, send_messages=True), top_role=NS(position=8))
    rule = {"v": 2, "trigger": {"type": "member_join", "options": {}},
            "nodes": [{"id": "k", "type": "kick_member", "options": {}}], "links": [{"from": "trigger", "port": "next", "to": "k", "toPort": "in"}]}
    (problem,) = access.bot_problems(guild, rule)
    assert problem["message"] == "The bot is missing Kick Members, so this block will fail until it has it."


def test_switching_on_a_draft_in_discord_says_why_not(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    store.save_draft(storage, guild.id, "Half done", {"v": 2, "trigger": {"type": "member_join", "options": {}}, "nodes": [], "links": []}, mod.id)
    cog = Automations(bot)
    interaction = make_interaction(guild, mod, channel)
    asyncio.run(cog.toggle.callback(cog, interaction, "Half done"))
    text = said(interaction)
    assert "Can't Switch On" in text and "still a draft" in text


def test_automation_new_still_warns_when_the_module_is_off(storage):
    # UX-52, after the drafts work: /automation new still publishes and still says when the module is off.
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    store.save(storage, guild.id, "Earlier", {"trigger": {"type": "member_join"}, "steps": [{"type": "add_role", "options": {"role": "1"}}]}, mod.id)
    update_guild_settings(storage, guild.id, {"automations_enabled": False})
    cog = Automations(bot)
    interaction = make_interaction(guild, mod, channel)
    asyncio.run(cog.new.callback(cog, interaction, "auto-role", name="Second", role=low))
    assert "won't run until that is on too" in said(interaction)
    assert store.find(storage, guild.id, "Second")["published"]
