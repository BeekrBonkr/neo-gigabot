"""Audit 5 (2026-12-08), automations engine (reviewer prefix AUT).

Plain tests confirm a hardening rule of 2026-12-08 holds; strict xfails show a
finding (each asserts the behavior the rule promises)."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord
import pytest

from cogs.automations import build_event
from modfakes import Role
from nodeworld import Person, World
from utils.automations import access, model, store
from utils.automations.engine import Budget, StepError


class _Executor:
    """cogs.automations as it is loaded now: loading the real command tree imports the cog again,
    and the bot-wide DM list belongs to the class the running cog uses."""

    def __getattr__(self, name):
        import sys

        return getattr(sys.modules["cogs.automations"].DiscordExecutor, name)


DiscordExecutor = _Executor()


def flow(a, b, port="next"):
    return {"from": a, "port": port, "to": b, "toPort": "in"}


def rule_of(*nodes, trigger="message_sent", links=None):
    """A graph: the event, then the nodes one after another (or `links`)."""
    chain = ["trigger", *[n["id"] for n in nodes]]
    return {"v": 2, "trigger": {"type": trigger, "options": {}}, "nodes": list(nodes),
            "links": links or [flow(a, b) for a, b in zip(chain, chain[1:])]}


def said(world, content="hello there", member=None, message=None):
    member = member or world.sam
    return build_event("message_sent", world.guild, member=member, channel=world.channel,
                       message=message or world.message(content=content, author=member))


def fill(world, what, count):
    world.cog.executor._made[(world.guild.id, what)] = deque([time.monotonic()] * count)


def builder_in(world, permissions, member_id=30):
    """A second builder below the Mods role, with only these permissions (not an administrator)."""
    builder = Person(member_id, "builder", [world.guild.default_role, Role(6, "Builders", 2, permissions)])
    people = {m.id: m for m in (*world.guild.members, builder)}
    world.guild.get_member = people.get
    return builder


# ---------- 9d02521: the /autorole exemption covers giving roles only ----------

def test_the_autorole_exemption_only_lets_role_giving_past_the_action_limit(storage):
    world = World(storage)
    engine = world.cog.engine
    engine.limits.guild_steps[world.guild.id] = deque([engine.limits.clock()] * model.LIMITS["actions_per_minute_guild"])
    event = build_event("member_join", world.guild, member=world.sam)
    run = NS(actions=1, dry=False, results=[], event=event, automation={"id": 1, "guild_id": world.guild.id, "limit_exempt": True, "rule": {}})
    for kind in model.GIVES_ROLE:
        engine.acted(run, kind)  # no error: still exempt
    for kind in ("dm_member", "kick_member", "remove_role", "send_message", "run_command"):
        with pytest.raises(StepError):
            engine.acted(run, kind)
    called = NS(actions=1, dry=False, results=[], event=NS(guild_id=world.guild.id, depth=1, type="member_join"), automation=run.automation)
    with pytest.raises(StepError):
        engine.acted(called, "add_role")  # called by another automation: not exempt


# ---------- 5afc455: mass moderation caps ----------

def test_the_mass_caps_are_shared_by_every_automation_of_the_server_and_kept_small_in_memory(storage):
    world = World(storage)
    executor = world.cog.executor
    limit = model.LIMITS["kicks_per_10_minutes_guild"]
    for _ in range(limit):
        executor._mass_cap(world.guild.id, "kicked")
    with pytest.raises(Budget):
        executor._mass_cap(world.guild.id, "kicked")
    with pytest.raises(Budget):  # refused calls count nothing and store nothing
        executor._mass_cap(world.guild.id, "kicked")
    assert len(executor._made[(world.guild.id, "kicked")]) == limit
    executor._mass_cap(world.guild.id + 1, "kicked")  # another server has its own count
    # a purge bigger than what is left is refused whole, and one bigger than the cap never runs
    with pytest.raises(Budget):
        executor._mass_cap(world.guild.id, "purged", model.LIMITS["messages_purged_per_10_minutes_guild"] + 1)
    assert len(executor._made[(world.guild.id, "purged")]) == 0


def test_kick_and_mute_run_as_commands_count_toward_the_same_caps(storage):
    from command_tree import bind_real_tree

    bind_real_tree()
    world = World(storage)
    for command, what, key in (("kick", "kicked", "kicks_per_10_minutes_guild"), ("mute", "timed_out", "timeouts_per_10_minutes_guild")):
        fill(world, what, model.LIMITS[key])
        step = {"type": "run_command", "options": {"command": command, "reply": "none"}, "args": {"user": "{member}"}}
        automation = {"id": 1, "name": "T", "guild_id": world.guild.id, "updated_by": world.mod.id, "rule": {}}
        with pytest.raises(Budget):
            asyncio.run(world.cog.executor._run_command(step, said(world), automation, lambda text: text))


def test_a_wait_does_not_get_around_a_mass_cap(storage):
    world = World(storage)
    world.sam.roles.append(world.low)
    saved = world.save(rule_of({"id": "a", "type": "remove_role", "options": {"role": "1"}}))
    fill(world, "role_removed", model.LIMITS["roles_removed_per_10_minutes_guild"])
    result = asyncio.run(world.cog.engine.resume(saved, said(world), {"v": 2, "at": "a", "stack": []}))
    assert result["status"] == "paused" and world.low in world.sam.roles


@pytest.mark.xfail(strict=True, reason="AUT-1: Toggle role takes roles away without counting toward the role-removal cap")
def test_AUT_1_toggle_role_removals_count_toward_the_role_removal_cap(storage):
    world = World(storage)
    world.sam.roles.append(world.low)
    world.save(rule_of({"id": "t", "type": "toggle_role", "options": {"role": "1"}}))
    fill(world, "role_removed", model.LIMITS["roles_removed_per_10_minutes_guild"])
    world.process(said(world))
    assert world.low in world.sam.roles  # the cap is used up: nothing more is taken off


@pytest.mark.xfail(strict=True, reason="AUT-1: Toggle role takes a role from staff above whoever published it")
def test_AUT_1_toggle_role_cannot_take_a_role_from_higher_staff(storage):
    world = World(storage)
    world.sam.roles += [world.top, world.low]  # Top sits above the publisher's Mods role
    world.save(rule_of({"id": "t", "type": "toggle_role", "options": {"role": "1"}}))
    world.process(said(world))
    assert world.low in world.sam.roles


@pytest.mark.xfail(strict=True, reason="AUT-1: Toggle role takes roles away but asks for no confirmation tick")
def test_AUT_1_toggle_role_asks_for_the_confirmation_tick():
    assert model.dangers(rule_of({"id": "r", "type": "remove_role", "options": {"role": "1"}}))  # the sibling block does
    assert model.dangers(rule_of({"id": "t", "type": "toggle_role", "options": {"role": "1"}}))


@pytest.mark.xfail(strict=True, reason="AUT-7: 21 raiders get the timeout automation paused for good, so the rest go free")
def test_AUT_7_members_cannot_switch_off_a_moderation_automation_by_tripping_its_cap(storage):
    world = World(storage)
    world.save(rule_of({"id": "a", "type": "timeout_member", "options": {"seconds": 600, "notify": False}}))
    raiders = [Person(100 + n, f"raider{n}", [world.guild.default_role]) for n in range(model.LIMITS["timeouts_per_10_minutes_guild"] + 1)]
    for raider in raiders:
        world.process(said(world, member=raider))
    assert store.find(storage, world.guild.id, "Test")["active"]  # over the cap it should skip, not stay off until staff notice


# ---------- 419e962: DM caps ----------

def test_the_dm_cap_counts_per_server_and_the_bot_wide_one_skips_without_pausing(storage):
    world = World(storage)
    world.save(rule_of({"id": "a", "type": "dm_member", "options": {"content": "Hi"}}))
    DiscordExecutor._bot_dms.extend([time.monotonic()] * model.LIMITS["dms_per_minute_bot"])
    try:
        result = world.process(said(world))[0]
    finally:
        DiscordExecutor._bot_dms.clear()
    assert result["status"] == "failed" and world.sam.dms == [] and store.find(storage, world.guild.id, "Test")["active"]
    assert len(world.cog.executor._made.get((world.guild.id, "dm"), ())) == 0  # a DM the bot-wide cap stopped isn't counted for the server
    # the bot-wide list never grows past its cap
    for _ in range(model.LIMITS["dms_per_minute_bot"] * 2):
        world.cog.executor._made.clear()
        world.cog.executor._dm_budget(world.guild.id)
    assert len(DiscordExecutor._bot_dms) == model.LIMITS["dms_per_minute_bot"]
    DiscordExecutor._bot_dms.clear()


def test_a_warning_over_the_dm_cap_is_given_without_its_notice(storage):
    from utils.warnings import count_warnings

    world = World(storage)
    told = []

    async def try_dm(member, embed, guild_id=None):
        told.append(member.id)

    async def nothing(*args, **kwargs):
        return None

    world.cogs["Moderation"] = NS(_try_dm=try_dm, _log_mod_action=nothing, escalate_warning=nothing)
    world.bot.embeds = NS(warning_embed=lambda *a, **k: NS(), warning_color=0)
    world.save(rule_of({"id": "a", "type": "warn_member", "options": {"reason": "Spam"}}))
    fill(world, "dm", model.LIMITS["dms_per_minute_guild"])
    result = world.process(said(world))[0]
    assert result["status"] == "ok" and count_warnings(storage, world.guild.id, world.sam.id) == 1 and told == []


@pytest.mark.xfail(strict=True, reason="AUT-3: a command's reply sent as a DM, and /warn's own notice, don't count toward the DM caps")
def test_AUT_3_run_a_command_cannot_dm_past_the_dm_cap(storage, monkeypatch):
    from command_tree import bind_real_tree
    from test_automations_run_command import run_for, warn_rule, warn_setup

    bind_real_tree()
    bot, guild, channel, other, mod, sam, cog, dispatched = warn_setup(storage, monkeypatch)
    sam.dms = []
    entry = store.save(storage, guild.id, "Warn", warn_rule(reply="dm"), mod.id)
    cog.executor._made[(guild.id, "dm")] = deque([time.monotonic()] * model.LIMITS["dms_per_minute_guild"])
    run_for(cog, guild, channel, sam, entry)
    assert sam.dms == []  # the server's DMs for this minute are used up


# ---------- 988fa0b: the bot-wide ceiling ----------

def test_near_the_bot_wide_ceiling_busy_servers_stop_first_and_quiet_ones_go_on(storage):
    limits = World(storage).cog.engine.limits
    ceiling = model.LIMITS["actions_per_minute_bot"]
    now = limits.clock()
    limits.guild_steps["*"] = deque([now] * (ceiling * 3 // 4))
    limits.guild_steps[1] = deque([now] * (ceiling // 20))
    assert not limits.action_allowed(1) and limits.action_allowed(2)
    limits.guild_steps["*"] = deque([now] * ceiling)
    assert not limits.action_allowed(2)
    assert len(limits.guild_steps["*"]) == ceiling  # refused actions aren't stored


def test_one_server_alone_cannot_reach_the_bot_wide_ceiling(storage):
    limits = World(storage).cog.engine.limits
    done = sum(1 for _ in range(5000) if limits.action_allowed(1))
    assert done == model.LIMITS["actions_per_minute_guild"] and limits.action_allowed(2)


@pytest.mark.xfail(strict=True, reason="AUT-9: at the bot-wide ceiling a quiet server's block fails for good, with a message blaming that server")
def test_AUT_9_a_server_stopped_by_the_bot_wide_ceiling_is_not_told_it_did_too_much(storage):
    world = World(storage)
    limits = world.cog.engine.limits
    limits.guild_steps["*"] = deque([limits.clock()] * model.LIMITS["actions_per_minute_bot"])  # other servers' doing
    world.save(rule_of({"id": "a", "type": "send_message", "options": {"channel": "70", "content": "Hi"}}))
    result = world.process(said(world))[0]
    assert "this server's automations did too much" not in result["detail"]["steps"][-1]["result"].lower()


# ---------- 7832f3b: role and @everyone pings ----------

def _ping_rule(kind="send_message", content="@everyone hi <@&1>", **options):
    return rule_of({"id": "a", "type": kind, "options": {"content": content, "ping_roles": True, **options}})


def test_send_and_reply_share_the_ping_cap_and_only_typed_pings_get_through(storage):
    world = World(storage)
    executor, event = world.cog.executor, said(world, "@everyone <@&3>")
    typed = {"type": "send_message", "options": {"content": "@everyone {message.content} <@&1>", "ping_roles": True}}
    first = executor._mentions(typed, event)
    assert first.everyone is True and [r.id for r in first.roles] == [1]  # the role the member typed (3) isn't let through
    relayed = executor._mentions({"type": "reply", "options": {"content": "{message.content}", "ping_roles": True}}, event)
    assert relayed.everyone is False and relayed.roles is False  # nothing typed: no ping, and no slot used
    assert len(executor._made.get((world.guild.id, "pinged"), ())) == 1
    executor._mentions({"type": "reply", "options": {"content": "@here", "ping_roles": True}}, event)
    third = executor._mentions(typed, event)  # the third pinging message in 10 minutes
    assert third.everyone is False and third.roles is False and event.objects.pop("pings_dropped") is True
    assert len(executor._made[(world.guild.id, "pinged")]) == model.LIMITS["role_pings_per_10_minutes_guild"]


def test_a_message_over_the_ping_cap_still_goes_out_and_the_run_log_says_so(storage):
    world = World(storage)
    world.save(_ping_rule(channel="70"))
    fill(world, "pinged", model.LIMITS["role_pings_per_10_minutes_guild"])
    result = world.process(said(world))[0]
    assert result["status"] == "ok" and len(world.channel.sent) == 1 and "without its pings" in result["detail"]["steps"][0]["result"]


def test_blocks_other_than_send_and_reply_never_ping_roles_or_everyone(storage):
    """Edit message, Post in the log channel, Run a tag, the forms blocks and DMs pass no mentions at all,
    and a command's answer has roles and @everyone off, so the ping cap has no other way round."""
    import inspect

    from utils.automations import command_runner

    source = inspect.getsource(type(World(storage).cog.executor))
    assert source.count("allowed_mentions=self._mentions(step, event)") == 2
    assert source.count("AllowedMentions.none()") >= 6
    clean = command_runner.CommandRun(None, ping_users=[])._clean({"content": "@everyone <@&1>", "allowed_mentions": discord.AllowedMentions.all()},
                                                                  ("content", "allowed_mentions"))
    assert clean["allowed_mentions"].everyone is False and clean["allowed_mentions"].roles is False and clean["allowed_mentions"].users is False


# ---------- 0d75ab2: members' invites and scam links ----------

def test_invites_are_taken_out_of_embeds_replies_dms_and_masked_links(storage):
    world = World(storage)
    executor = world.cog.executor
    step = {"type": "send_message", "options": {"content": "{message.content}", "embed_title": "{member.name}", "embed_description": "Ours: https://discord.gg/ours {message.content}"}}
    theirs = "[free](https://discord.gg/theirs) DISCORD.COM/INVITE/abc <https://discordapp.com/invite/x-y> dsc.gg/z"
    parts = executor._message_parts(step, lambda template: template.replace("{message.content}", theirs).replace("{member.name}", "discord.gg/name"))
    executor._member_links_out(step, parts)
    assert "discord" not in parts["content"].lower() and "dsc.gg" not in parts["content"]
    assert parts["embed"].title == "[invite removed]"
    assert parts["embed"].description.startswith("Ours: https://discord.gg/ours ") and "theirs" not in parts["embed"].description
    for kind in ("reply", "dm_member"):
        again = World(storage)
        again.save(rule_of({"id": "a", "type": kind, "options": {"content": "{message.content}"}}), name=kind)
        message = again.message(content="join discord.gg/theirs")
        assert again.process(said(again, message=message))[0]["status"] == "ok"
        sent = again.sam.dms[0] if kind == "dm_member" else message.calls[0][1]
        assert sent == "join [invite removed]", kind
        store.delete(storage, again.guild.id, store.find(storage, again.guild.id, kind)["id"])


@pytest.mark.xfail(strict=True, reason="AUT-4: Edit message (and Post in the log channel, Set topic, /say run as a command) relay a member's invite untouched")
def test_AUT_4_edit_message_cannot_relay_a_members_invite(storage):
    world = World(storage)
    world.save(rule_of({"id": "a", "type": "edit_message", "options": {"content": "Last to react: {member.name}"}}))
    world.sam.display_name = world.sam.name = "discord.gg/theirs"
    own = world.message(author=world.guild.me)
    world.process(build_event("message_sent", world.guild, member=world.sam, channel=world.channel, message=own))
    assert own.calls and "discord.gg/theirs" not in own.calls[0][1]


@pytest.mark.xfail(strict=True, reason="AUT-4: a scam-list link is refused in Send message but posted by Post in the log channel")
def test_AUT_4_the_log_channel_block_refuses_scam_list_links(storage):
    from utils import scamlinks

    world = World(storage)
    scamlinks.replace_feed(storage, {"steam-gift.example"})
    scamlinks.clear_cache()
    world.save(rule_of({"id": "a", "type": "send_to_log", "options": {"content": "{member.name} said {message.content}"}}))
    world.process(said(world, "claim at steam-gift.example/x"))
    assert world.log.sent == []


@pytest.mark.xfail(strict=True, reason="AUT-11: a member's invite that is the start of one typed into the block is let through")
def test_AUT_11_a_members_invite_that_is_a_prefix_of_the_admins_is_removed(storage):
    world = World(storage)
    world.save(rule_of({"id": "a", "type": "send_message", "options": {"channel": "70", "content": "Ours is discord.gg/gamersunited. They said: {message.content}"}}))
    world.process(said(world, "come to discord.gg/gamers"))
    assert world.channel.sent == ["Ours is discord.gg/gamersunited. They said: come to [invite removed]"]


@pytest.mark.xfail(strict=True, reason="AUT-11: an invite the admins keep in a server variable is stripped like a member's")
def test_AUT_11_an_invite_the_admins_stored_in_a_variable_is_kept(storage):
    world = World(storage)
    store.set_value(storage, world.guild.id, None, "invite", "https://discord.gg/ours")
    world.save(rule_of({"id": "a", "type": "send_message", "options": {"channel": "70", "content": "Come back any time: {var.invite}"}}))
    assert world.process(said(world))[0]["status"] == "ok"
    assert world.channel.sent == ["Come back any time: https://discord.gg/ours"]


# ---------- 45a1d92: confirmation ticks and the log-channel notice ----------

def test_the_new_ticks_come_from_the_bot_not_the_page():
    def dangers(kind, **options):
        return model.dangers(rule_of({"id": "a", "type": kind, "options": options}))

    assert dangers("timeout_member", seconds=600) and dangers("remove_role", role="1") and dangers("lock")
    assert dangers("send_message", channel="70", content="@everyone", ping_roles=True) == [model.PING_DANGER]
    assert dangers("reply", content="hi", ping_roles=True) == [model.PING_DANGER]
    assert dangers("send_message", channel="70", content="hi") == [] and dangers("unlock") == [] and dangers("add_role", role="1") == []


def test_the_risky_notice_names_no_one_twice_pings_no_one_and_never_fails_the_save(storage):
    from utils.bridge_automations import AutomationRoutes

    world = World(storage)
    risky = rule_of({"id": "a", "type": "kick_member", "options": {"reason": "Bye"}})
    saved = {"name": "Kick *them*", "id": 1}
    tell = AutomationRoutes._tell_risky_save
    asyncio.run(tell(world.guild, world.mod, saved, risky, None))
    content, embed = world.log.sent[0]
    assert content is None and "Kick \\*them\\*" in embed.description and "removes members" in embed.description
    # the same person publishing the same risks again: no second notice; another person: one more
    asyncio.run(tell(world.guild, world.mod, saved, risky, {"rule": risky, "updated_by": world.mod.id}))
    assert len(world.log.sent) == 1
    asyncio.run(tell(world.guild, world.sam, saved, risky, {"rule": risky, "updated_by": world.mod.id}))
    assert len(world.log.sent) == 2
    asyncio.run(tell(world.guild, world.mod, saved, rule_of({"id": "a", "type": "add_role", "options": {"role": "1"}}), None))
    assert len(world.log.sent) == 2  # nothing risky: nothing said

    async def refuse(*args, **kwargs):
        raise discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing Access")

    world.log.send = refuse
    asyncio.run(tell(world.guild, world.mod, saved, risky, None))  # the log channel is closed to the bot: no error
    world.channels.pop(world.log.id)
    asyncio.run(tell(world.guild, world.mod, saved, risky, None))  # the log channel is gone: no error


@pytest.mark.xfail(strict=True, reason="AUT-2: /mute and /lockchannel run as commands need no tick, though the Timeout and Lock blocks do")
def test_AUT_2_mute_and_lockchannel_run_as_commands_ask_for_the_tick():
    from command_tree import bind_real_tree

    bind_real_tree()
    kick = rule_of({"id": "a", "type": "run_command", "options": {"command": "kick", "reply": "none"}, "args": {"user": "{member}"}})
    assert model.dangers(kick)  # /kick does ask
    for command in ("mute", "lockchannel"):
        rule = rule_of({"id": "a", "type": "run_command", "options": {"command": command, "reply": "none"}, "args": {}})
        assert model.dangers(rule), command


@pytest.mark.xfail(strict=True, reason="AUT-8: /automation new publishes a template with risky blocks without telling the log channel")
def test_AUT_8_a_risky_template_made_with_the_slash_command_tells_the_log_channel(storage):
    from modfakes import make_interaction
    from utils.automations import templates

    world = World(storage)
    risky = next(t for t in templates.TEMPLATES if t["key"] == "invite-strikes")
    assert model.dangers(model.validate_rule(templates.fill(risky["key"], {})))  # it times members out
    replies = []

    async def answered(*args, **kwargs):
        replies.append((args, kwargs))

    world.bot.embeds = NS(success_interaction=answered, error_interaction=answered)
    interaction = make_interaction(world.guild, world.mod, world.channel)
    asyncio.run(world.cog.new.callback(world.cog, interaction, risky["key"]))
    assert store.find(storage, world.guild.id, risky["name"]) is not None, replies
    assert world.log.sent  # as the website's publish does


# ---------- e1d0d31: the publisher's rights in the event's own channel, and Remove role ----------

@pytest.mark.parametrize("kind,options,needs", [
    ("lock", {}, "manage_channels"), ("unlock", {}, "manage_channels"), ("slowmode", {"seconds": 30}, "manage_channels"),
    ("rename_channel", {"name": "news"}, "manage_channels"), ("set_topic", {"topic": "x"}, "manage_channels"),
    ("purge", {"count": 5}, "manage_messages"),
])
def test_channel_blocks_check_the_publishers_rights_in_the_channel_it_happened_in(storage, kind, options, needs):
    world = World(storage)
    builder = builder_in(world, discord.Permissions(manage_guild=True, manage_channels=True, manage_messages=True, manage_roles=True))
    store.save(storage, world.guild.id, "Test", rule_of({"id": "a", "type": kind, "options": options}), builder.id)
    world.channel.denied = {builder.id: (needs,)}
    result = world.process(said(world))[0]
    assert result["status"] == "failed" and "is missing" in result["detail"]["steps"][-1]["result"], result
    assert world.channel.calls == [] and world.channel.name == "general" and world.channel.topic == ""


def test_the_channel_check_lets_the_server_owner_and_administrators_through(storage):
    world = World(storage)
    world.guild.owner_id = world.mod.id
    world.save(rule_of({"id": "a", "type": "lock", "options": {}}))
    world.channel.denied = {world.mod.id: ("manage_channels",)}
    assert world.process(said(world))[0]["status"] == "ok" and world.channel.calls == [("permissions", 4242, False)]


def test_remove_role_spares_the_owner_and_higher_staff_but_not_the_publisher_or_members_below(storage):
    world = World(storage)
    world.save(rule_of({"id": "a", "type": "remove_role", "options": {"role": "1"}}))
    owner = Person(77, "owner", [world.guild.default_role, world.low])
    assert world.process(said(world, member=owner))[0]["status"] == "failed" and world.low in owner.roles
    world.mod.roles.append(world.low)
    assert world.process(said(world, member=world.mod))[0]["status"] == "ok" and world.low not in world.mod.roles  # on themselves
    world.sam.roles.append(world.low)
    assert world.process(said(world))[0]["status"] == "ok" and world.low not in world.sam.roles


def test_a_run_pauses_instead_of_acting_when_the_publisher_left_also_after_a_wait(storage):
    world = World(storage)
    builder = builder_in(world, discord.Permissions(manage_guild=True, manage_channels=True))
    saved = store.save(storage, world.guild.id, "Test", rule_of({"id": "a", "type": "lock", "options": {}}), builder.id)
    world.guild.get_member = {m.id: m for m in world.guild.members}.get  # the builder left
    result = asyncio.run(world.cog.engine.resume(saved, said(world), {"v": 2, "at": "a", "stack": []}))
    assert result["status"] == "paused" and world.channel.calls == []
    assert not store.find(storage, world.guild.id, "Test")["active"]


@pytest.mark.xfail(strict=True, reason="AUT-5: Send message 'in the channel it happened in' posts where the publisher can read but not write")
def test_AUT_5_send_message_checks_the_publishers_send_messages_in_the_events_channel(storage):
    world = World(storage)
    builder = builder_in(world, discord.Permissions(manage_guild=True))
    store.save(storage, world.guild.id, "Test", rule_of({"id": "a", "type": "send_message", "options": {"content": "Read my news instead"}}), builder.id)
    world.channel.denied = {builder.id: ("send_messages",)}  # an announcements channel: the builder can read it, not post
    world.process(said(world))
    assert world.channel.sent == []


def test_the_same_block_with_the_channel_typed_in_is_refused_on_saving(storage):
    """The saving-time counterpart of AUT-5, which holds."""
    world = World(storage)
    builder = builder_in(world, discord.Permissions(manage_guild=True))
    world.channel.denied = {builder.id: ("send_messages",)}
    rule = model.validate_rule(rule_of({"id": "a", "type": "send_message", "options": {"channel": "70", "content": "x"}}))
    assert any("Send Messages in #general" in p for p in access.editor_problems(world.guild, builder, rule))


@pytest.mark.xfail(strict=True, reason="AUT-10: after a Wait the rest runs for an event in a channel the (new) publisher can't see")
def test_AUT_10_a_resumed_wait_skips_an_event_in_a_channel_the_publisher_cannot_see(storage):
    world = World(storage)
    builder = builder_in(world, discord.Permissions(manage_guild=True))
    saved = store.save(storage, world.guild.id, "Test",
                       rule_of({"id": "a", "type": "send_message", "options": {"channel": "90", "content": "They said: {message.content}"}}), builder.id)
    world.channel.denied = {builder.id: ("view_channel",)}  # the event's channel is private to the builder
    event = said(world, "the secret plan")
    assert world.process(event)[0]["status"] == "skipped" and world.log.sent == []  # a fresh run is skipped
    asyncio.run(world.cog.engine.resume(saved, event, {"v": 2, "at": "a", "stack": []}))  # the same event coming back from a Wait
    assert world.log.sent == []


# ---------- timed roles ----------

def test_a_timed_role_comes_off_after_a_restart_and_only_once(storage):
    world = World(storage)
    world.save(rule_of({"id": "t", "type": "temp_role", "options": {"role": "1", "seconds": 600}}))
    assert world.process(said(world))[0]["status"] == "ok" and world.low in world.sam.roles
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    restarted = World(storage)
    restarted.sam.roles.append(restarted.low)
    assert asyncio.run(restarted.cog.take_back_roles(later)) == 1 and restarted.low not in restarted.sam.roles
    assert asyncio.run(restarted.cog.take_back_roles(later)) == 0


@pytest.mark.xfail(strict=True, reason="AUT-6: the timer outlives the role, so a role given by hand later is taken back by the old timer")
def test_AUT_6_a_role_given_by_hand_after_the_timed_one_was_removed_is_kept(storage):
    world = World(storage)
    world.save(rule_of({"id": "t", "type": "temp_role", "options": {"role": "1", "seconds": 3600}}))
    world.process(said(world))
    assert world.low in world.sam.roles
    world.sam.roles.remove(world.low)   # staff take it off early...
    world.sam.roles.append(world.low)   # ...and later give it for good, by hand
    asyncio.run(world.cog.take_back_roles(datetime.now(timezone.utc) + timedelta(hours=2)))
    assert world.low in world.sam.roles


# ---------- forms in automations: ban appeals ----------

@pytest.mark.xfail(strict=True, reason="AUT-12: 'Approve the response' on the ban appeals form unbans people automatically, with Manage Server only")
def test_AUT_12_an_automation_cannot_unban_by_approving_ban_appeals(storage):
    from utils import forms
    from utils.automations import hooks
    from utils.forms_service import FormsService
    from utils.settings import update_guild_settings

    world = World(storage)
    update_guild_settings(storage, world.guild.id, {"forms_enabled": True, "appeals_enabled": True})
    builder = builder_in(world, discord.Permissions(manage_guild=True))  # no Ban Members
    assert not builder.guild_permissions.ban_members
    unbanned = []

    async def unban(user, reason=None):
        unbanned.append(user.id)

    world.guild.unban = unban
    world.bot.embeds = NS(info_embed=lambda *a, **k: NS())
    world.bot.get_user = lambda user_id: None

    async def fetch_user(user_id):
        raise discord.NotFound(NS(status=404, reason="gone"), "Unknown User")

    world.bot.fetch_user = fetch_user
    service = FormsService(world.bot)
    appeal = service.appeal_form(world.guild.id)
    rule = model.validate_rule(rule_of({"id": "d", "type": "decide_response", "options": {"decision": "approve"}}, trigger="form_submitted"))
    assert access.editor_problems(world.guild, builder, rule) == []  # Manage Server is all it asks for
    store.save(storage, world.guild.id, "Auto approve", rule, builder.id)
    banned_id = 555
    answers = {question["id"]: "I am sorry" for question in forms.questions(appeal["items"])}
    new_id = forms.submit(storage, appeal, banned_id, "banned person", forms.clean_answers(appeal["items"], answers, {}))
    response = forms.get_response(storage, world.guild.id, new_id)
    results = world.fire(lambda: hooks.form_submitted(world.bot, world.guild, appeal, banned_id, response))
    assert results, "the automation did not run"
    assert unbanned == []  # automations never ban or unban (commands.is_ban_command)
