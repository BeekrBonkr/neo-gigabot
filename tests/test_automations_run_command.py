"""The "Run a command" step: checking it against the command's real options,
the permission of whoever saves it, running it with a stand-in interaction,
where the reply goes, commands that need a person, and loop protection."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from command_tree import bind_real_tree
from modfakes import Role
from test_automations_discord import setup_server
from utils.automations import access, command_runner, graph, hooks, model, store
from utils.automations import commands as catalog
from utils.settings import update_guild_settings


@pytest.fixture(autouse=True)
def tree():
    return bind_real_tree()


def step(command, args=None, **options):
    return {"type": "run_command", "options": {"command": command, **options}, "args": args or {}}


def rule(*steps, trigger="command_used", trigger_options=None):
    return {"trigger": {"type": trigger, "options": trigger_options or {}}, "steps": list(steps)}


def where(candidate):
    with pytest.raises(model.RuleError) as caught:
        model.validate_rule(candidate)
    return caught.value.where, str(caught.value)


# ---------- saving ----------

def test_a_step_is_checked_against_the_commands_real_options():
    cleaned = model.validate_rule(rule(step("warn", {"user": "{member}", "reason": "Used /{command.name} badly"})))
    assert graph.flow_order(cleaned)[0]["args"] == {"user": "{member}", "reason": "Used /{command.name} badly"}
    assert graph.flow_order(cleaned)[0]["options"]["reply"] == "here"
    assert where(rule(step("warn", {"user": "{member}"}))) == ("s1.args.reason", "reason: /warn needs this.")
    assert where(rule(step("warn", {"user": "{member}", "reason": "x", "colour": "red"})))[0] == "s1.args.colour"
    assert where(rule(step("warn", {"user": "Sam", "reason": "x"})))[0] == "s1.args.user"
    assert "from 1 to" in where(rule(step("roll", {"size": "0"})))[1]
    assert model.validate_rule(rule(step("roll", {"size": "{option.size}"})))  # variables are checked when it runs
    assert where(rule(step("say", {"message": "hi"}, reply="channel")))[0] == "s1.reply_channel"
    assert "(any command) and it worked: run /say." in model.summary(model.validate_rule(rule(step("say", {"message": "hi"}))))


def test_only_the_safe_list_can_be_run_and_never_a_ban():
    for name in ("ban", "tempban", "softban", "unban"):
        assert "never ban" in where(rule(step(name, {"user": "{member}"})))[1], name
    assert "voice" in where(rule(step("music play", {"query": "x"})))[1]
    assert "form" in where(rule(step("settings")))[1]
    assert "confirmation" in where(rule(step("prune", {"mode": "x"})))[1]
    assert "set each other off" in where(rule(step("automation toggle", {"name": "x"})))[1]
    assert "only a moment" in where(rule(step("say", {"message": "x"}), trigger="command_before"))[1]


def test_saving_needs_the_permission_the_command_needs(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    warn = model.validate_rule(rule(step("warn", {"user": "{member}", "reason": "x"})))
    assert model.permissions_needed(warn)[1] == {"moderate_members"}
    problems = access.editor_problems(guild, mod, warn)  # Mods has Manage Server and Manage Roles only
    assert problems and "Timeout Members" in problems[0]
    mod.roles.append(Role(6, "Timeouts", 4, discord.Permissions(moderate_members=True)))
    assert access.editor_problems(guild, mod, warn) == []
    kick = model.validate_rule(rule(step("kick", {"user": "{member}"})))
    assert model.dangers(kick) == ["This removes members from the server automatically."]
    assert "Kick Members" in access.editor_problems(guild, mod, kick)[0]


def test_a_private_reply_can_never_go_to_the_channel_it_happened_in():
    # Owner decision 2026-12-02: only by DM to the member or to a channel the author chose.
    for name, args in (("warnings view", {"user": "{member}"}), ("modhistory", {"user": "{member}"}),
                       ("note add", {"user": "{member}", "text": "x"}), ("tags list", {})):
        assert catalog.get(name)["private_reply"] and catalog.get(name)["unattended"] is None, name
        assert where(rule(step(name, args))) == ("s1.reply", f"/{name}: {catalog.PRIVATE_REPLY_NOTE}"), name
        assert where(rule(step(name, args, reply="here")))[0] == "s1.reply", name
        for reply, extra in (("dm", {}), ("channel", {"reply_channel": "71"}), ("none", {})):
            assert graph.flow_order(model.validate_rule(rule(step(name, args, reply=reply, **extra))))[0]["options"]["reply"] == reply
    assert not catalog.get("say")["private_reply"]
    assert model.validate_rule(rule(step("say", {"message": "hi"})))  # public answers may still go "here"
    reply_field = next(f for f in model.STEPS["run_command"]["fields"] if f["key"] == "reply")
    assert "never goes to the channel it happened in" in reply_field["help"]


def test_moderation_results_made_private_are_explained_not_refused():
    """Audit follow-up to UX-21: warn, mute, unmute and kick answer privately
    now. The builder explains it, and saving says so, but a rule that replies
    "here" (as rules saved before did) still saves and runs."""
    args = {"warn": {"user": "{member}", "reason": "x"}, "mute": {"user": "{member}", "duration": "10m"},
            "unmute": {"user": "{member}"}, "kick": {"user": "{member}"}}
    for name, given in args.items():
        assert catalog.get(name)["private_reply"], name
        cleaned = model.validate_rule(rule(step(name, given)))
        assert graph.flow_order(cleaned)[0]["options"]["reply"] == "here"
        assert model.private_reply_notes(cleaned) == [f"/{name}: {catalog.PRIVATE_RESULT_NOTE}"]
        assert model.private_reply_notes(model.validate_rule(rule(step(name, given, reply="dm")))) == []
    assert model.private_reply_notes(model.validate_rule(rule(step("say", {"message": "hi"})))) == []


def test_saved_automations_follow_renamed_commands(storage):
    """Audit follow-up: steps and command triggers saved with an old command
    name are rewritten once at startup; the rules then still save."""
    import json

    from utils.automations import migrate_renames
    from utils.db import write_transaction

    store.ensure_tables(storage)
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    old = rule(step("lock", {"channel": "{channel}"}),
               {"type": "if", "conditions": [{"type": "is_bot", "options": {"value": False}}],
                "then": [step("unlock", {})], "otherwise": []},
               trigger_options={"command": "music playlist", "result": "worked"})
    sticky = rule(step("say", {"message": "hi"}), trigger="command_before", trigger_options={"command": "stickembed"})
    with write_transaction(storage) as connection:
        for name, candidate in (("Old lock", old), ("Old sticky", sticky)):
            connection.execute(
                "INSERT INTO automations (guild_id, name, enabled, rule, schema_version, created_by, updated_by, created_at, updated_at) "
                "VALUES (?, ?, 1, ?, 1, ?, ?, '2026-11-01T00:00:00', '2026-11-01T00:00:00')",
                (guild.id, name, json.dumps(candidate), mod.id, mod.id),
            )
    renamed = migrate_renames.migrate(storage)
    assert len(renamed) == 2 and migrate_renames.migrate(storage) == []
    saved = {a["name"]: a for a in store.list_for_guild(storage, guild.id)}
    lock_rule = saved["Old lock"]["rule"]
    assert lock_rule["steps"][0]["options"]["command"] == "lockchannel"
    assert lock_rule["steps"][1]["then"][0]["options"]["command"] == "unlockchannel"
    assert lock_rule["trigger"]["options"]["command"] == "playlist"
    assert saved["Old sticky"]["rule"]["trigger"]["options"]["command"] == "sticky add"
    assert saved["Old lock"]["updated_at"] == "2026-11-01T00:00:00"
    assert model.validate_rule(lock_rule)

    step_rule = rule(step("stickembed", {"message": "Read the rules"}))
    assert migrate_renames.rename_in_rule(step_rule)
    assert step_rule["steps"][0] == {"type": "run_command", "options": {"command": "sticky add"}, "args": {"message": "Read the rules", "embed": "true"}}
    assert not migrate_renames.rename_in_rule(rule(step("music clear")))


# ---------- running: the stand-in interaction ----------

class Probe(commands.Cog):
    """Commands that behave like the bot's do, one of each kind."""

    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="echo")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def echo(self, interaction: discord.Interaction, text: str, times: app_commands.Range[int, 1, 3] = 1) -> None:
        await interaction.response.send_message(" ".join([text] * times))

    @app_commands.command(name="refuse")
    async def refuse(self, interaction: discord.Interaction) -> None:
        await self.bot.embeds.error_interaction(interaction, "No", "Not today.", ephemeral=True)

    @app_commands.command(name="form")
    async def form(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(discord.ui.Modal(title="x"))

    @app_commands.command(name="menu")
    async def menu(self, interaction: discord.Interaction) -> None:
        view = discord.ui.View(timeout=60)
        view.add_item(discord.ui.Button(label="Pick me", custom_id="pick"))
        await interaction.response.send_message("Choose:", view=view)
        await view.wait()
        await interaction.followup.send("Nobody chose.")

    @app_commands.command(name="slow")
    async def slow(self, interaction: discord.Interaction) -> None:
        await asyncio.sleep(5)

    @app_commands.command(name="later")
    async def later(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        await interaction.edit_original_response(content="Done after thinking.")

    @app_commands.command(name="secret")
    async def secret(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message("Only you can see this.", ephemeral=True)

    @app_commands.command(name="secretlater")
    async def secretlater(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.edit_original_response(content="Private, after thinking.")
        await interaction.followup.send("A public follow-up.")

    @app_commands.command(name="crash")
    async def crash(self, interaction: discord.Interaction) -> None:
        raise ValueError("bug")


def probe(bot, name):
    return next(c for c in Probe(bot).__cog_app_commands__ if c.name == name)


def channel_with_permissions(channel):
    # a real member also sees and writes in the channel through @everyone; fake members carry only their extra permissions
    channel.permissions_for = lambda member: member.guild_permissions | discord.Permissions(view_channel=True, send_messages=True)
    return channel


def run_probe(storage, name, values=None, *, user="mod", timeout=None, private_ok=True):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    channel_with_permissions(channel)
    delivered = []

    async def deliver(payload):
        delivered.append(payload)
        return NS(id=len(delivered), edit=None)

    async def go():
        return await command_runner.run(bot, probe(bot, name), guild, {"mod": mod, "sam": sam}[user], channel, values or {}, deliver, timeout=timeout,
                                           private_ok=private_ok)

    return asyncio.run(go()), delivered


def failure(storage, name, **kwargs):
    with pytest.raises(command_runner.CommandFailed) as caught:
        run_probe(storage, name, **kwargs)
    return str(caught.value)


def test_a_command_runs_with_its_options_and_its_own_permission_check(storage, monkeypatch):
    # The command's own check sees the permissions of whoever saved the automation, in the channel it runs in.
    assert failure(storage, "echo", values={"text": "x"}, user="sam") == \
        "sam, who saved this automation, is missing Manage Messages in #general for /echo."
    monkeypatch.setattr(discord.Permissions, "manage_messages", property(lambda self: True))
    outcome, delivered = run_probe(storage, "echo", {"text": "hi", "times": 2}, user="sam")
    assert [p["content"] for p in delivered] == ["hi hi"] and outcome.replies == ["hi hi"]
    # Discord checks ranges before a command runs, so discord.py doesn't: filling in an option does it instead.
    with pytest.raises(catalog.OptionError, match="from 1 to"):
        catalog.convert(next(o for o in catalog.get("roll")["options"]), "0", None)


def test_what_each_kind_of_command_does_when_an_automation_runs_it(storage):
    assert "opens a form" in failure(storage, "form")
    assert failure(storage, "refuse") == "/refuse said no: No Not today."
    assert failure(storage, "crash") == "/crash broke (ValueError)."
    assert "didn't finish within 0 seconds" in failure(storage, "slow", timeout=0.05)
    outcome, delivered = run_probe(storage, "menu")
    assert [p.get("content") for p in delivered] == ["Choose:", "Nobody chose."]  # it didn't wait for anyone
    assert "view" not in delivered[0] and outcome.notes == ["Its buttons were left off: nobody would be there to press them."]
    # A private answer is held back when the reply would go to the channel it happened in, whatever the command.
    outcome, delivered = run_probe(storage, "secret", private_ok=False)
    assert delivered == [] and outcome.notes == [command_runner.PRIVATE_HELD]
    outcome, delivered = run_probe(storage, "secretlater", private_ok=False)
    assert [p.get("content") for p in delivered] == ["A public follow-up."] and outcome.notes == [command_runner.PRIVATE_HELD]
    outcome, delivered = run_probe(storage, "secret")  # a DM or a chosen channel gets it
    assert [p.get("content") for p in delivered] == ["Only you can see this."] and outcome.notes == []
    outcome, delivered = run_probe(storage, "later")
    assert [p.get("content") for p in delivered] == ["Done after thinking."]
    assert delivered[0]["allowed_mentions"].everyone is False and delivered[0]["allowed_mentions"].roles is False


def test_commands_run_by_automations_never_report_as_used():
    sent = []
    interaction = NS(guild=NS(id=1), extras={"automation_run": 5})
    interaction.is_guild_integration = lambda: True
    hooks.command_used(NS(dispatch=lambda *a: sent.append(a)), interaction, NS(qualified_name="say", name="say"))
    assert sent == []


# ---------- running from an automation, end to end ----------

def warn_setup(storage, monkeypatch):
    from cogs import moderation
    from cogs.automations import Automations

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    channel_with_permissions(channel)
    mod.roles.append(Role(6, "Timeouts", 4, discord.Permissions(moderate_members=True)))
    dispatched = []
    bot.dispatch = lambda name, *args, **kwargs: dispatched.append((name, args, kwargs))
    moderation_cog = moderation.Moderation(bot)
    bot.get_cog = lambda name: moderation_cog if name == "Moderation" else None
    warn = next(c for c in moderation_cog.__cog_app_commands__ if c.name == "warn")
    monkeypatch.setattr(catalog, "find", lambda name: warn if name == "warn" else None)

    async def as_is(self, interaction, value):  # the fakes aren't discord.Member
        return value

    monkeypatch.setattr(app_commands.transformers.MemberTransformer, "transform", as_is)
    sam.timeout = None
    other = NS(id=71, name="mod-log", mention="<#71>", sent=[])

    async def other_send(**payload):
        other.sent.append(payload)
        return NS(id=2)

    other.send = other_send
    other.permissions_for = lambda member: discord.Permissions.all()  # the editor can post in the reply channel (audit F-74)
    guild.get_channel = lambda cid: {70: channel, 71: other}.get(cid)
    return bot, guild, channel, other, mod, sam, Automations(bot), dispatched


def warn_rule(**options):
    return rule(step("warn", {"user": "{member}", "reason": "Used /{command.name}"}, **options), trigger_options={"command": "ping"})


def run_for(cog, guild, channel, sam, entry):
    from cogs.automations import build_event

    event = build_event("command_used", guild, member=sam, channel=channel)
    event.facts.update({"command_name": "ping", "command_result": "worked"})
    event.values["command.name"] = "ping"
    return asyncio.run(cog.engine.consider(entry, event))


@pytest.mark.parametrize("reply", ["here", "channel", "dm", "none"])
def test_the_reply_goes_where_the_author_chose(storage, monkeypatch, reply):
    from utils.warnings import count_warnings

    bot, guild, channel, other, mod, sam, cog, dispatched = warn_setup(storage, monkeypatch)
    sam.dms = []
    seen, real_run = [], command_runner.run

    async def spy(*args, **kwargs):
        seen.append(kwargs["private_ok"])
        return await real_run(*args, **kwargs)

    monkeypatch.setattr(command_runner, "run", spy)
    entry = store.save(storage, guild.id, "Warn", warn_rule(reply=reply, reply_channel="71" if reply == "channel" else None), mod.id)
    result = run_for(cog, guild, channel, sam, entry)
    assert result["status"] == "ok", result
    assert seen == [reply != "here"]  # a private answer may go anywhere but the channel it happened in
    assert count_warnings(storage, guild.id, sam.id) == 1
    told = [embed for embed in sam.dms if embed is not None and embed.title == "Member Warned"]
    posted = {"here": [e for _, e, _ in channel.sent if e is not None and e.title == "Member Warned"],
              "channel": [p["embed"] for p in other.sent if p.get("embed") is not None and p["embed"].title == "Member Warned"],
              "dm": told}
    # /warn's confirmation is private since UX-21 (the public record is the mod log),
    # so a reply bound for the channel it happened in is held back
    for place, found in posted.items():
        assert bool(found) == (place == reply != "here"), (place, found)
    assert result["detail"]["steps"][0]["result"].startswith("Ran /warn")


def test_the_command_runs_as_whoever_saved_it_within_their_role(storage, monkeypatch):
    from utils.warnings import list_warnings

    bot, guild, channel, other, mod, sam, cog, dispatched = warn_setup(storage, monkeypatch)
    entry = store.save(storage, guild.id, "Warn", warn_rule(), mod.id)
    assert run_for(cog, guild, channel, sam, entry)["status"] == "ok"
    assert list_warnings(storage, guild.id, sam.id)[0]["moderator_id"] == mod.id
    # The case it recorded counts as the bot's own, one level deeper: no loop through "A moderator acts on a member".
    cases = [kwargs for name, args, kwargs in dispatched if name == "automation_hook" and args[0] == "case_recorded"]
    assert cases and cases[0]["by_bot"] is True and cases[0]["depth"] == 1
    assert hooks.RUNNING.get() is None
    # Role hierarchy: someone at or above the saver's top role is refused by /warn itself.
    sam.roles.append(Role(9, "Senior", 7))
    result = run_for(cog, guild, channel, sam, store.get(storage, guild.id, entry["id"]))
    assert result["status"] == "failed" and "above or equal to yours" in result["detail"]["steps"][0]["result"]


def test_a_warning_from_an_automation_never_escalates_into_a_ban(storage, monkeypatch):
    bot, guild, channel, other, mod, sam, cog, dispatched = warn_setup(storage, monkeypatch)
    banned = []

    async def ban(reason=None, **kwargs):
        banned.append(reason)

    sam.ban = ban
    update_guild_settings(storage, guild.id, {"warn_threshold": 1, "warn_action": "ban"})
    entry = store.save(storage, guild.id, "Warn", warn_rule(), mod.id)
    assert run_for(cog, guild, channel, sam, entry)["status"] == "ok"
    assert banned == []


def test_it_pauses_when_the_saver_loses_the_commands_permission(storage, monkeypatch):
    bot, guild, channel, other, mod, sam, cog, dispatched = warn_setup(storage, monkeypatch)
    entry = store.save(storage, guild.id, "Warn", warn_rule(), mod.id)
    mod.roles = [r for r in mod.roles if r.name != "Timeouts"]
    result = run_for(cog, guild, channel, sam, entry)
    assert result["status"] == "paused" and "Timeout Members" in result["detail"]["error"]


def test_a_dry_run_says_what_it_would_run(storage, monkeypatch):
    from cogs.automations import sample_event

    bot, guild, channel, other, mod, sam, cog, dispatched = warn_setup(storage, monkeypatch)
    entry = store.save(storage, guild.id, "Warn", warn_rule(reply="channel", reply_channel="71"), mod.id)
    result = asyncio.run(cog.engine.run(entry, sample_event(entry, guild, mod, channel), dry=True))
    text = result["detail"]["steps"][0]["result"]
    assert text.startswith("Would run /warn user:<@10> reason:Used /ping") and text.endswith("its reply going to #mod-log")


def test_a_commands_answer_from_an_automation_pings_only_the_member_and_people_in_its_options():
    """Hardening, 2026-12-08: a /say typed with someone's mention can't ping them."""
    import discord
    from utils.automations.command_runner import CommandRun

    async def deliver(payload):
        return None

    member = discord.Object(id=5)
    limited = CommandRun(deliver, ping_users=[member])._clean({"content": "<@9> <@5> @everyone", "allowed_mentions": discord.AllowedMentions.all()}, ("content", "allowed_mentions"))
    mentions = limited["allowed_mentions"]
    assert mentions.users == [member] and mentions.everyone is False and mentions.roles is False
    assert CommandRun(deliver, ping_users=[])._clean({"content": "x"}, ("content", "allowed_mentions"))["allowed_mentions"].users is False
    assert CommandRun(deliver)._clean({"content": "x"}, ("content", "allowed_mentions"))["allowed_mentions"].users is True  # typed by a person: as before


def test_role_pings_from_automations_are_capped_and_then_sent_without_pings(storage):
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
    from nodeworld import World
    from cogs.automations import build_event
    from utils.automations import model

    world = World(storage)
    world.save({"v": 2, "trigger": {"type": "message_sent", "options": {}},
                "nodes": [{"id": "a", "type": "send_message", "options": {"channel": "70", "content": "@everyone hi", "ping_roles": True}}],
                "links": [{"from": "trigger", "port": "next", "to": "a", "toPort": "in"}]})
    results = []
    for _ in range(model.LIMITS["role_pings_per_10_minutes_guild"] + 1):
        results.append(world.process(build_event("message_sent", world.guild, member=world.sam, channel=world.channel, message=world.message()))[0])
    assert all(r["status"] == "ok" for r in results) and len(world.channel.sent) == len(results)
    assert "without its pings" in results[-1]["detail"]["steps"][-1]["result"] and "without its pings" not in results[0]["detail"]["steps"][-1]["result"]
