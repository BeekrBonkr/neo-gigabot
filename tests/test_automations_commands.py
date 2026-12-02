"""Commands in automations: the command catalog, the safe list, and the
"A command was used" trigger (utils/automations/commands.py)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import discord
import pytest
from discord import app_commands

from command_tree import bind_real_tree
from test_automations_discord import setup_server
from utils.automations import hooks, model, store
from utils.automations import commands as catalog
from utils.automations.engine import Event, conditions_pass, trigger_matches

BAN_COMMANDS = ("ban", "tempban", "softban", "unban")


@pytest.fixture(autouse=True)
def tree():
    return bind_real_tree()


# ---------- the safe list ----------

def test_every_name_on_the_safe_list_is_a_real_command():
    specs = catalog.specs()
    missing = sorted(name for name in catalog.SAFE_TO_RUN if name not in specs)
    assert not missing, f"not commands any more: {missing}"
    for group in catalog.SAFE_GROUPS:
        assert any(name.startswith(group + " ") for name in specs), group


def test_no_ban_command_can_ever_be_on_the_safe_list():
    # Owner decision 2026-12-02: automations never ban.
    for name in BAN_COMMANDS:
        assert catalog.get(name) is not None, name
        assert not catalog.safe_to_run(name) and not catalog.safe_to_run(name, ["ban_members"])
        assert catalog.get(name)["unattended"] == "Automations never ban."
    assert not any("ban" in name for name in catalog.SAFE_TO_RUN)
    assert not any("ban" in group for group in catalog.SAFE_GROUPS)
    # Even a name put on the list by mistake, or a command that needs Ban Members, stays out.
    assert not catalog.safe_to_run("say", ["ban_members"]) and not catalog.safe_to_run("filter massban")
    for name, spec in catalog.specs().items():
        if spec["unattended"] is None:
            assert "ban_members" not in spec["permissions"] and "ban" not in name, name


def test_commands_that_need_a_person_say_why_and_never_run():
    reason = lambda name: catalog.get(name)["unattended"]  # noqa: E731
    assert "voice" in reason("music play") and "voice" in reason("music skip")
    assert "form" in reason("form") and "form" in reason("settings")
    assert "confirmation" in reason("prune")
    assert "many" in reason("purge") and "many" in reason("lockdown on")
    assert "wait" in reason("tictactoe") and "wait" in reason("poll")
    assert "file" in reason("animate togif")
    assert "right-click" in reason("Edit Image")
    assert "set each other off" in reason("automation test")
    assert "owner" in reason("owner restart")
    for name in ("warn", "kick", "mute", "say", "tag", "filter invert", "memegen drake", "weather"):
        assert reason(name) is None, name
    assert catalog.get("kick")["danger"] and catalog.get("warn")["danger"] is None
    assert all(not spec["name"].startswith("owner") for spec in catalog.catalog())


def test_the_never_blockable_list():
    for name in ("automation toggle", "automation list", "settings", "help", "lockdown off", "owner restart"):
        assert not catalog.blockable(name), name
    for name in ("music play", "warn", "lockdown on", "ban"):
        assert catalog.blockable(name), name
    assert catalog.get("settings")["blockable"] is False and catalog.get("ping")["blockable"] is True


def test_specs_carry_options_and_permissions():
    play = catalog.get("music play")
    assert play["options"][0] | {"description": ""} == {"name": "query", "description": "", "type": "string", "required": True, "choices": [],
                                                       "min": play["options"][0]["min"], "max": play["options"][0]["max"],
                                                       "channel_types": [], "autocomplete": play["options"][0]["autocomplete"]}
    warn = catalog.get("warn")
    assert "moderate_members" in warn["permissions"] or warn["permissions"], warn
    assert [o["type"] for o in warn["options"]] == ["user", "string"]
    assert "ban_members" in catalog.get("ban")["permissions"]
    assert "music" in catalog.groups() and "music playlist" in catalog.groups()


def test_fixed_option_values_are_checked_against_the_real_option():
    ban_days = next(o for o in catalog.get("ban")["options"] if o["name"] == "delete_message_days")
    with pytest.raises(catalog.OptionError, match="from 0 to 7"):
        catalog.check_value(ban_days, "9")
    with pytest.raises(catalog.OptionError, match="whole number"):
        catalog.check_value(ban_days, "two")
    assert catalog.check_value(ban_days, "3") == "3"
    user = catalog.get("warn")["options"][0]
    with pytest.raises(catalog.OptionError, match="ID or a mention"):
        catalog.check_value(user, "Sam")
    assert catalog.check_value(user, "<@123456789012345678>") == "<@123456789012345678>"
    loop = next(o for o in catalog.get("music loop")["options"])
    assert loop["choices"]
    with pytest.raises(catalog.OptionError, match="choose one of"):
        catalog.check_value(loop, "forever")
    with pytest.raises(catalog.OptionError, match="files"):
        catalog.check_value({"name": "attachment", "type": "attachment"}, "x")


# ---------- the trigger ----------

def namespace_interaction(guild, user, channel, pairs, command):
    interaction = NS(guild=guild, user=user, channel=channel, channel_id=channel.id, namespace=pairs, extras={}, data={}, command=command)
    interaction.is_guild_integration = lambda: True
    return interaction


def test_a_used_command_gives_its_options_as_variables_facts_and_objects(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    warn = next(c for c in catalog._tree.walk_commands() if c.qualified_name == "warn")
    interaction = namespace_interaction(guild, mod, channel, [("user", sam), ("reason", "spam @everyone")], warn)
    facts, values, objects, summary = catalog.context(interaction, warn, guild, error=None)
    assert facts["command_name"] == "warn" and facts["command_kind"] == "slash" and facts["command_result"] == "worked"
    assert facts["command_options"] == {"user": "20", "reason": "spam @everyone"}
    assert values["option.user"] == "<@20>" and values["option.user.id"] == "20" and values["option.user.name"] == "sam"
    assert values["option.reason"] == "spam @​everyone"  # what people typed can't ping
    assert values["command.options"] == "user: sam, reason: spam @everyone" and objects["options"]["user"] is sam
    facts, values, _, _ = catalog.context(interaction, warn, guild, error="wrong_channel")
    assert facts["command_result"] == "refused" and values["command.error"] == "used outside the bot channels"
    assert catalog.result_of("error") == "failed" and catalog.result_of("blocked") == "blocked" and catalog.result_of("cooldown") == "refused"


def test_the_trigger_filters_by_command_group_and_result():
    def ev(name, result="worked", error=""):
        return Event(guild_id=1, type="command_used", facts={"command_name": name, "command_result": result, "command_error": error})

    def rule(**options):
        return model.validate_rule({"trigger": {"type": "command_used", "options": options},
                                    "steps": [{"type": "send_message", "options": {"content": "{command.name}"}}]})

    assert trigger_matches(rule(command="music"), ev("music play")) and not trigger_matches(rule(command="music"), ev("musicx"))
    assert trigger_matches(rule(command="music play"), ev("music play")) and not trigger_matches(rule(command="warn"), ev("music play"))
    assert not trigger_matches(rule(), ev("warn", "refused", "cooldown"))  # the default: only when it worked
    assert trigger_matches(rule(result="refused"), ev("warn", "refused", "cooldown"))
    assert trigger_matches(rule(result="wrong_channel"), ev("tag", "refused", "wrong_channel"))
    assert not trigger_matches(rule(result="wrong_channel"), ev("tag", "refused", "cooldown"))
    assert trigger_matches(rule(result="any"), ev("x", "failed", "error"))
    with pytest.raises(model.RuleError, match="no command"):
        rule(command="definitely not a command")
    assert "(/music)" in model.summary(rule(command="music"))


def test_conditions_check_an_options_value():
    from datetime import datetime, timezone
    import random

    facts = {"command_options": {"query": "lofi beats", "user": "20", "count": "12"}, "command_option_names": {"user": "sam"}}

    def check(**options):
        cleaned = model.validate_rule({"trigger": {"type": "command_used"}, "conditions": [{"type": "command_option", "options": options}],
                                       "steps": [{"type": "send_message", "options": {"content": "x"}}]})
        return conditions_pass(cleaned, facts, datetime.now(timezone.utc), random.Random())[0]

    assert check(name="query", compare="contains", value="LOFI") and not check(name="query", compare="eq", value="lofi")
    assert check(name="user", compare="eq", value="Sam") and check(name="user", compare="eq", value="<@20>") and check(name="user", value="20")
    assert check(name="count", compare="gt", value="10") and not check(name="count", compare="lt", value="10")
    assert check(name="missing", compare="empty") and check(name="query", compare="set") and check(name="user", compare="ne", value="alex")
    with pytest.raises(model.RuleError):
        model.validate_rule({"trigger": {"type": "member_join"}, "conditions": [{"type": "command_option", "options": {"name": "x"}}],
                             "steps": [{"type": "send_message", "options": {"content": "x"}}]})


def test_the_hook_reports_each_use_once_and_never_for_automation_runs():
    sent = []
    bot = NS(dispatch=lambda *args: sent.append(args))
    tag = next(c for c in catalog._tree.walk_commands() if c.qualified_name == "tag")
    owner = next(c for c in catalog._tree.walk_commands() if c.qualified_name == "owner sync")

    def interaction(**extras):
        made = NS(guild=NS(id=1), extras=dict(extras))
        made.is_guild_integration = lambda: True
        return made

    used = interaction()
    hooks.refused(used, "wrong_channel", "used outside the bot channels")
    hooks.refused(used, "error_reply", "later")  # the first reason stays
    hooks.command_used(bot, used, tag)
    hooks.command_used(bot, used, tag)  # reported once
    hooks.command_used(bot, interaction(automation_run=True), tag)
    hooks.command_used(bot, interaction(), owner)
    elsewhere = interaction()
    elsewhere.is_guild_integration = lambda: False  # a server without the bot (personal use)
    hooks.command_used(bot, elsewhere, tag)
    hooks.command_used(bot, interaction(), tag, "cooldown")
    assert [(args[0], args[3], args[4]) for args in sent] == [
        ("automation_command", "wrong_channel", "used outside the bot channels"), ("automation_command", "cooldown", "")]


def test_error_kinds_from_the_command_tree():
    from main import error_kind

    assert error_kind(app_commands.CommandOnCooldown(app_commands.Cooldown(1, 5), 3)) == "cooldown"
    assert error_kind(app_commands.MissingPermissions(["ban_members"])) == "missing_permission"
    assert error_kind(app_commands.BotMissingPermissions(["ban_members"])) == "bot_missing_permission"
    assert error_kind(app_commands.CheckFailure()) == "not_allowed"
    assert error_kind(app_commands.AppCommandError()) == "error"


def test_an_error_reply_marks_the_command_as_refused(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    from modfakes import make_interaction

    interaction = make_interaction(guild, mod, channel)
    interaction.extras = {}
    asyncio.run(bot.embeds.error_interaction(interaction, "Not Allowed", "You can't ban yourself."))
    assert interaction.extras["automation_refused"] == "error_reply" and interaction.extras["automation_refused_text"] == "You can't ban yourself."


def test_a_used_command_runs_the_automations_listening_for_it(storage):
    from cogs.automations import Automations, sample_event

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    store.save(storage, guild.id, "Thanks", {"trigger": {"type": "command_used", "options": {"command": "suggest"}},
                                             "steps": [{"type": "send_message", "options": {"channel": "70", "content": "Thanks {member}, we got: {option.idea}"}}]},
               mod.id)
    suggest = next(c for c in catalog._tree.walk_commands() if c.qualified_name == "suggest")
    warn = next(c for c in catalog._tree.walk_commands() if c.qualified_name == "warn")
    assert cog._listening(guild, "command_used")
    event = cog.command_event("command_used", namespace_interaction(guild, sam, channel, [("idea", "More cats")], suggest), suggest)
    assert event.summary == "sam used /suggest in #general" and event.facts["member_id"] == sam.id and event.facts["channel_id"] == 70
    other = cog.command_event("command_used", namespace_interaction(guild, sam, channel, [], warn), warn, error="cooldown")
    results = asyncio.run(cog.engine.process(event)) + asyncio.run(cog.engine.process(other))
    assert [r["status"] for r in results] == ["ok"]
    assert channel.sent[0][0] == "Thanks <@20>, we got: More cats"
    # A dry run fills the options in from the command's typed example.
    entry = store.find(storage, guild.id, "Thanks")
    sample = sample_event(entry, guild, mod, channel)
    assert sample.values["option.idea"] == "Add a channel for sharing pet photos" and sample.facts["command_result"] == "worked"
