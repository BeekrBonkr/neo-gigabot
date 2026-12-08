from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord

from cogs.automations import Automations, build_event
from modfakes import Member, Role, make_bot, make_guild, make_interaction, said
from utils.automations import access, graph, model, store
from utils.settings import update_guild_settings

MANAGE = discord.Permissions(manage_guild=True, manage_roles=True)


class Channel:
    def __init__(self, channel_id=70, name="general"):
        self.id, self.name, self.mention, self.category_id, self.sent = channel_id, name, f"<#{channel_id}>", 300, []

    async def send(self, content=None, embed=None, allowed_mentions=None):
        self.sent.append((content, embed, allowed_mentions))
        return NS(id=1)

    def permissions_for(self, member):
        # what @everyone has in an ordinary channel, plus the member's roles
        return discord.Permissions(member.guild_permissions.value | discord.Permissions(view_channel=True, send_messages=True, read_message_history=True).value)


def setup_server(storage):
    everyone = Role(4242, "@everyone", 0, default=True)
    low, mid, high, bot_role = Role(1, "Low", 1), Role(2, "Mods", 5, MANAGE), Role(3, "Top", 9), Role(8, "Bot", 8, discord.Permissions(administrator=True))
    bot_member = Member(999, "bot", [everyone, bot_role], bot=True)
    mod = Member(10, "mod", [everyone, mid])
    sam = Member(20, "sam", [everyone])
    guild = make_guild(bot_member, mod, sam, roles=(everyone, low, mid, high, bot_role))
    channel = Channel()
    guild.get_channel = lambda cid: channel if cid == channel.id else None
    guild.get_thread = lambda cid: None
    guild.member_count = 3
    guild.channels, guild.roles = [channel], [everyone, low, mid, high, bot_role]
    bot = make_bot(storage)
    bot.get_guild = lambda gid: guild if gid == guild.id else None
    for member in (mod, sam):
        member.display_name = member.name
        member.created_at = datetime.now(timezone.utc) - timedelta(days=400)
        member.joined_at = datetime.now(timezone.utc) - timedelta(days=3)
        member.premium_since = None
    update_guild_settings(storage, guild.id, {"automations_enabled": True})
    return bot, guild, channel, mod, sam, low, high


def welcome_rule(role="1"):
    return {"trigger": {"type": "member_join"}, "steps": [
        {"type": "add_role", "options": {"role": role}},
        {"type": "send_message", "options": {"channel": "70", "content": "Welcome {mention}! @everyone {server} has {count}"}},
    ]}


def test_saving_needs_the_editors_own_permissions_and_roles_below_theirs(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cleaned = model.validate_rule(welcome_rule("1"))
    assert access.may_build(storage, guild, mod) and not access.may_build(storage, guild, sam)
    assert access.editor_problems(guild, mod, cleaned) == []
    assert access.editor_problems(guild, mod, model.validate_rule(welcome_rule("3"))) == ["Top is at or above the bot's highest role."]
    purge = model.validate_rule({"trigger": {"type": "message_sent"}, "steps": [{"type": "purge", "options": {"count": 5}}]})
    assert "Manage Messages" in access.editor_problems(guild, mod, purge)[0]
    # The website's Modules area can stand in for Manage Server.
    update_guild_settings(storage, guild.id, {"access_modules_manage": "manage_roles"})
    sam.roles.append(Role(5, "Helpers", 2, discord.Permissions(manage_roles=True)))
    assert access.may_build(storage, guild, sam)


def test_a_join_gives_the_role_and_greets_with_only_the_member_pinged(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    store.save(storage, guild.id, "Welcome", welcome_rule(), mod.id)
    results = asyncio.run(cog.engine.process(build_event("member_join", guild, member=sam)))
    assert results[0]["status"] == "ok", results
    assert low in sam.roles
    content, _, mentions = channel.sent[0]
    assert content == "Welcome <@20>! @everyone Server has 3"
    assert mentions.everyone is False and mentions.roles is False and mentions.users == [sam]
    # The role the bot just gave doesn't count as someone else's change.
    assert cog.executor.was_own(guild.id, sam.id, low.id, "role_added")


def test_it_pauses_when_the_editor_leaves_or_loses_permissions(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    saved = store.save(storage, guild.id, "Welcome", welcome_rule(), mod.id)
    mod.roles = [role for role in mod.roles if role.name != "Mods"]
    result = asyncio.run(cog.engine.process(build_event("member_join", guild, member=sam)))[0]
    assert result["status"] == "paused" and "can no longer build" in result["detail"]["error"] and low not in sam.roles
    assert store.get(storage, guild.id, saved["id"])["paused_reason"] and not cog.engine.wanted(guild.id, "member_join")
    guild.get_member = lambda member_id: None  # mod left
    assert "no longer in the server" in access.runtime_problem(storage, guild, saved)


def test_steps_refuse_roles_out_of_the_bots_reach(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    entry = {"id": 0, "guild_id": guild.id, "name": "x", "updated_by": mod.id, "rule": model.validate_rule(welcome_rule("3"))}
    result = asyncio.run(cog.engine.run(entry, build_event("member_join", guild, member=sam), skip_conditions=True))
    assert result["status"] in ("paused", "failed")


def test_the_module_switch_and_listeners(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    store.save(storage, guild.id, "Welcome", welcome_rule(), mod.id)
    assert cog._listening(guild, "member_join") and not cog._listening(guild, "message_sent")
    update_guild_settings(storage, guild.id, {"automations_enabled": False})
    assert not cog._listening(guild, "member_join")


def test_events_carry_facts_and_variables(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    message = NS(id=555, content="see https://discord.gg/abc", attachments=[1])
    event = build_event("message_sent", guild, member=sam, channel=channel, message=message)
    assert event.facts["has_invite"] and event.facts["has_link"] and event.facts["has_attachment"] and event.facts["category_id"] == 300
    assert event.values["message.link"] == f"https://discord.com/channels/{guild.id}/70/555" and event.values["member.joined_ago"] == "3 days"
    assert event.summary == "A message is sent: sam in #general"


def test_slash_commands_list_toggle_and_dry_run(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    store.save(storage, guild.id, "Welcome", welcome_rule(), mod.id)
    interaction = make_interaction(guild, mod, channel)
    asyncio.run(cog.list_automations.callback(cog, interaction))
    assert "Welcome" in said(interaction) and "When a member joins" in said(interaction)
    interaction = make_interaction(guild, mod, channel)
    asyncio.run(cog.toggle.callback(cog, interaction, "welcome"))
    assert "now off" in said(interaction) and not cog.engine.wanted(guild.id, "member_join")
    interaction = make_interaction(guild, mod, channel)
    asyncio.run(cog.test.callback(cog, interaction, "Welcome", False))
    text = said(interaction)
    assert "Would give Low to mod" in text and channel.sent == [] and low not in mod.roles


def test_new_from_a_template_in_discord(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    update_guild_settings(storage, guild.id, {"automations_enabled": False})
    cog = Automations(bot)
    interaction = make_interaction(guild, mod, channel)
    asyncio.run(cog.new.callback(cog, interaction, "auto-role"))
    assert "needs a role" in said(interaction) and store.list_for_guild(storage, guild.id) == []
    interaction = make_interaction(guild, mod, channel)
    asyncio.run(cog.new.callback(cog, interaction, "auto-role", role=high))
    assert "bot's highest role" in said(interaction)
    interaction = make_interaction(guild, mod, channel)
    asyncio.run(cog.new.callback(cog, interaction, "auto-role", name="Starter role", role=low))
    assert "Starter role" in said(interaction) and "give the member a role @Low" in said(interaction)
    assert graph.flow_order(store.find(storage, guild.id, "starter role")["rule"])[0]["options"]["role"] == "1"
    from utils.settings import get_guild_settings
    assert get_guild_settings(storage, guild.id)["automations_enabled"] is True
    choices = asyncio.run(cog._templates.callback(cog, interaction, "welcome role")) if hasattr(cog._templates, "callback") else asyncio.run(cog._templates(interaction, "welcome role"))
    assert any(choice.value == "auto-role" for choice in choices)


def test_a_wait_is_picked_up_again_with_the_member_looked_up_fresh(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    store.save(storage, guild.id, "Later", {"trigger": {"type": "member_join"}, "steps": [
        {"type": "wait", "options": {"seconds": 3600}}, {"type": "add_role", "options": {"role": "1"}},
        {"type": "send_message", "options": {"channel": "70", "content": "An hour ago {mention} joined"}}]}, mod.id)
    first = asyncio.run(cog.engine.process(build_event("member_join", guild, member=sam)))[0]
    assert first["status"] == "waiting" and low not in sam.roles
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    assert asyncio.run(cog.resume_due(later)) == 1
    assert low in sam.roles and channel.sent[0][0] == "An hour ago <@20> joined"
    runs = store.runs(storage, guild.id, store.find(storage, guild.id, "Later")["id"])
    assert [r["status"] for r in runs] == ["ok", "waiting"] and runs[0]["detail"]["resumed"] is True


def test_a_button_runs_the_automation_for_whoever_presses_it(storage):
    from cogs.automations import AutomationButton, post_button

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    bot.get_cog = lambda name: None
    cog = Automations(bot)
    saved = store.save(storage, guild.id, "Get role", {"trigger": {"type": "button_pressed", "options": {
        "label": "Get the role", "button_emoji": "🎉", "reply": "You got {role_name} now, {member.name}!", "message": "Press for **{server}**"}},
        "cooldown": {"scope": "member", "seconds": 60}, "steps": [{"type": "add_role", "options": {"role": "1"}}]}, mod.id)
    posted = []

    async def send(content=None, view=None, allowed_mentions=None):
        posted.append((content, view))

    channel.send = send
    channel.permissions_for = lambda member: discord.Permissions(view_channel=True, send_messages=True)
    asyncio.run(post_button(saved, guild, channel))
    content, view = posted[0]
    button = view.children[0].item
    assert content == "Press for **Server**" and button.label == "Get the role" and button.custom_id == f"gauto:{saved['id']}"

    replies = []

    def pressing():
        interaction = make_interaction(guild, sam, channel)

        async def followup(content=None, **kwargs):
            replies.append(content)

        interaction.followup = NS(send=followup)
        asyncio.run(cog.pressed(interaction, saved["id"]))

    pressing()
    pressing()  # again, inside the cooldown
    assert low in sam.roles and replies == ["You got {role_name} now, sam!", "Slow down: try again in a little while."]
    store.set_enabled(storage, guild.id, saved["id"], False)
    interaction = make_interaction(guild, sam, channel)
    asyncio.run(cog.pressed(interaction, saved["id"]))
    assert "switched off" in interaction.response.sent[0][0]
    interaction = make_interaction(guild, sam, channel)
    asyncio.run(cog.pressed(interaction, 9999))
    assert "doesn't do anything" in interaction.response.sent[0][0]
    assert isinstance(AutomationButton(saved["id"]).item, discord.ui.Button)


def test_voice_triggers_and_moderation_steps_record_cases(storage):
    from utils.cases import list_cases
    from utils.warnings import count_warnings

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    mod.roles[1].permissions = discord.Permissions(manage_guild=True, manage_roles=True, moderate_members=True, kick_members=True, manage_channels=True)
    logged = []

    class Moderation:
        async def _try_dm(self, user, embed, guild_id=None):
            await user.send(embed=embed)

        async def _log_mod_action(self, guild, **kwargs):
            from utils.cases import add_case

            add_case(storage, guild.id, kwargs["target"].id, kwargs["moderator"].id, kwargs["event"], kwargs["reason"])
            logged.append(kwargs)

        async def escalate_warning(self, guild, member, total):
            logged.append({"escalate": total})

    bot.get_cog = lambda name: Moderation() if name == "Moderation" else None
    cog = Automations(bot)
    voice = Channel(71, "Lounge")
    store.save(storage, guild.id, "Voice warn", {"trigger": {"type": "voice_join", "options": {"channel": "71"}}, "steps": [
        {"type": "warn_member", "options": {"reason": "Joined {channel.name}"}}, {"type": "kick_member", "options": {"notify": False}}]}, mod.id)
    asyncio.run(cog.engine.process(build_event("voice_join", guild, member=sam, channel=channel)))  # another channel: nothing
    assert count_warnings(storage, guild.id, sam.id) == 0
    result = asyncio.run(cog.engine.process(build_event("voice_join", guild, member=sam, channel=voice)))[0]
    assert result["status"] == "ok", result
    assert count_warnings(storage, guild.id, sam.id) == 1 and sam.kicked and len(sam.dms) == 1
    cases = list_cases(storage, guild.id, sam.id)
    assert {c["action"] for c in cases} == {"warn", "kick"} and all(c["moderator_id"] == mod.id for c in cases)
    assert logged[0]["reason"] == "Joined Lounge (automation: Voice warn)" and {"escalate": 1} in logged
    # Someone at or above the editor's top role is never touched.
    boss = Member(30, "boss", [guild.default_role, high])
    boss.display_name, boss.guild = "boss", guild
    result = asyncio.run(cog.engine.process(build_event("voice_join", guild, member=boss, channel=voice)))[0]
    assert result["status"] == "failed" and "at or above" in result["detail"]["steps"][0]["result"] and not boss.kicked


def test_renaming_a_channel_stays_inside_discords_limit(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    mod.roles[1].permissions = discord.Permissions(manage_guild=True, manage_roles=True, manage_channels=True)
    renames = []

    async def edit(name=None, reason=None):
        renames.append(name)
        channel.name = name

    channel.edit = edit
    cog = Automations(bot)
    store.save(storage, guild.id, "Counter", {"trigger": {"type": "member_join"}, "steps": [
        {"type": "rename_channel", "options": {"channel": "70", "name": "members-{count}"}}]}, mod.id)
    results = []
    for count in range(6):
        guild.member_count = 10 + count
        results += asyncio.run(cog.engine.process(build_event("member_join", guild, member=sam)))
    assert renames == ["members-10", "members-11"] and any("Skipped" in r["detail"]["steps"][0]["result"] for r in results)


def test_other_features_start_automations_through_hooks(storage):
    from utils.automations import hooks

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    update_guild_settings(storage, guild.id, {"access_forms_view": "manage_guild"})  # form events read responses (F-197)
    cog = Automations(bot)
    sent = []
    bot.dispatch = lambda name, *args, **kwargs: sent.append((name, args, kwargs))
    store.save(storage, guild.id, "Bans only", {"trigger": {"type": "case_recorded", "options": {"action": "ban"}},
                                                "steps": [{"type": "send_message", "options": {"channel": "70", "content": "ban: {case.reason}"}}]}, mod.id)
    store.save(storage, guild.id, "Any case", {"trigger": {"type": "case_recorded"},
                                               "steps": [{"type": "send_message", "options": {"channel": "70", "content": "{case.action} by {case.moderator}, {member.name} has {case.count}"}}]}, mod.id)
    store.save(storage, guild.id, "Apps", {"trigger": {"type": "form_submitted", "options": {"form": "staff application"}},
                                           "steps": [{"type": "send_message", "options": {"channel": "70", "content": "{form.title} from {member.name}"}}]}, mod.id)

    async def run_all():
        for name, args, kwargs in list(sent):
            await cog.on_automation_hook(*args, **kwargs)
        sent.clear()
        await asyncio.sleep(0.05)
        cog.engine.stop()

    hooks.case_recorded(bot, guild, sam, mod, "warn", "spam @everyone", 2)
    hooks.case_recorded(bot, guild, sam, bot.user, "warn", "automod", 3)  # the bot's own: skipped
    hooks.form_submitted(bot, guild, {"id": 4, "title": "Staff Application", "options": {"anonymous": False}}, sam.id)
    hooks.form_submitted(bot, guild, {"id": 5, "title": "Other", "options": {}}, sam.id)
    asyncio.run(run_all())
    texts = [content for content, _, _ in channel.sent]
    assert texts == ["warn by mod, sam has 2", "Staff Application from sam"], texts
