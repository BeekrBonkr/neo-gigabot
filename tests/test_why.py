"""The permission explainer: each step of Discord's order, and agreement with discord.py."""

from __future__ import annotations

import random

import discord

from utils import why
from whyfakes import EVERYONE_DEFAULT, P, World

O = discord.PermissionOverwrite


def test_everyone_deny_with_no_role_allow_names_the_everyone_override():
    w = World()
    member_role = w.role("Member", position=2)
    sam = w.member("Sam", member_role)
    general = w.text("general", {w.everyone: O(send_messages=False)})
    trace = why.explain(general, sam)
    assert trace.traced and not trace.allows("send_messages")
    reason = trace.reason("send_messages")
    assert reason.step.kind == "everyone"
    assert "@everyone override in #general denies **Send Messages**" in reason.sentence
    fix = why.fix_for(trace, "send_messages")
    assert "allow **Send Messages** for a role Sam has (such as @Member)" in fix


def test_a_role_allow_beats_an_everyone_deny():
    w = World()
    member_role = w.role("Member", position=2)
    sam = w.member("Sam", member_role)
    general = w.text("general", {w.everyone: O(send_messages=False), member_role: O(send_messages=True)})
    trace = why.explain(general, sam)
    assert trace.allows("send_messages")
    reason = trace.reason("send_messages")
    assert reason.step.kind == "roles" and reason.who == ["@Member"]


def test_when_roles_disagree_in_a_channel_the_allow_wins():
    w = World()
    muted, helper = w.role("Muted", position=3), w.role("Helper", position=2)
    sam = w.member("Sam", muted, helper)
    general = w.text("general", {muted: O(send_messages=False), helper: O(send_messages=True)})
    trace = why.explain(general, sam)
    assert trace.allows("send_messages")
    assert trace.reason("send_messages").who == ["@Helper"]


def test_a_mute_role_deny_is_shown_as_deliberate_with_no_fix():
    w = World()
    muted = w.role("Muted", position=3)
    sam = w.member("Sam", muted)
    general = w.text("general", {muted: O(send_messages=False)})
    trace = why.explain(general, sam)
    reason = trace.reason("send_messages")
    assert not reason.allowed and reason.who == ["@Muted"]
    assert why.looks_deliberate(trace, reason)
    assert why.fix_for(trace, "send_messages") is None


def test_the_members_own_override_beats_every_role():
    w = World()
    helper = w.role("Helper", position=2)
    sam = w.member("Sam", helper)
    general = w.text("general", {helper: O(send_messages=True)})
    general._overwrites.append(why.discord.abc._Overwrites({"id": sam.id, "allow": "0", "deny": str(P(send_messages=True).value), "type": 1}))
    trace = why.explain(general, sam)
    assert not trace.allows("send_messages")
    reason = trace.reason("send_messages")
    assert reason.step.kind == "member"
    assert "own override" in why.fix_for(trace, "send_messages")


def test_administrator_skips_every_override():
    w = World()
    admin = w.role("Admin", P(administrator=True), position=5)
    ann = w.member("Ann", admin)
    locked = w.text("locked", {w.everyone: O(view_channel=False), admin: O(send_messages=False)})
    trace = why.explain(locked, ann)
    assert trace.shortcut == "admin" and trace.allows("send_messages")
    assert "Administrator" in trace.reason("send_messages").sentence


def test_the_owner_can_do_everything():
    w = World(owner_id=5)
    owner = w.member("Olive", member_id=5)
    locked = w.text("locked", {w.everyone: O(view_channel=False)})
    trace = why.explain(locked, owner)
    assert trace.shortcut == "owner" and trace.allows("send_messages")


def test_a_hidden_channel_explains_everything_through_view_channel():
    w = World()
    sam = w.member("Sam")
    staff = w.text("staff", {w.everyone: O(view_channel=False)})
    trace = why.explain(staff, sam)
    assert not trace.allows("send_messages") and not trace.allows("view_channel")
    reason = trace.reason("send_messages")
    assert reason.step.kind == "implicit"
    assert "can't see #staff at all" in reason.sentence
    assert "View Channel" in why.fix_for(trace, "send_messages")


def test_no_send_messages_also_takes_embeds_and_files():
    w = World()
    sam = w.member("Sam")
    quiet = w.text("quiet", {w.everyone: O(send_messages=False)})
    trace = why.explain(quiet, sam)
    assert not trace.allows("attach_files")
    assert "needs that" in trace.reason("attach_files").sentence
    assert "Send Messages" in why.fix_for(trace, "attach_files")


def test_a_timeout_leaves_only_view_and_read():
    w = World()
    sam = w.member("Sam", timed_out=True)
    general = w.text("general")
    trace = why.explain(general, sam)
    assert trace.allows("view_channel") and trace.allows("read_message_history")
    assert not trace.allows("send_messages")
    reason = trace.reason("send_messages")
    assert reason.step.kind == "timeout" and why.fix_for(trace, "send_messages") is None


def test_voice_without_connect_takes_speak():
    w = World()
    sam = w.member("Sam")
    stage = w.voice("lounge", {w.everyone: O(connect=False)})
    trace = why.explain(stage, sam)
    assert not trace.allows("speak")
    assert "can't join #lounge" in trace.reason("speak").sentence


def test_nothing_grants_it_at_all():
    w = World(everyone=P(view_channel=True))
    sam = w.member("Sam")
    general = w.text("general")
    trace = why.explain(general, sam)
    reason = trace.reason("send_messages")
    assert not reason.allowed and "None of Sam's roles give" in reason.sentence
    assert "Give Sam a role" in why.fix_for(trace, "send_messages")


def test_a_role_alone_uses_the_everyone_override_and_its_own():
    w = World()
    member_role = w.role("Member", position=2)
    general = w.text("general", {w.everyone: O(send_messages=False), member_role: O(send_messages=True)})
    trace = why.explain(general, member_role)
    assert trace.allows("send_messages") and trace.traced


def test_role_problems_for_the_bot():
    w = World()
    bot_role = w.role("Neo", P(manage_roles=True), position=5)
    me = w.member("Neo", bot_role, bot=True)
    low, high, managed = w.role("Gamer", position=2), w.role("Staff", position=9), w.role("Booster", position=1, managed=True)
    assert why.role_problem(low, me) is None
    assert "above (or level with) my highest role" in why.role_problem(high, me)
    assert "drag my role (@Neo) above @Staff" in why.role_fix(high, me)
    assert "managed by an integration" in why.role_problem(managed, me)
    plain = w.member("Plain", w.role("Bot2", position=8), bot=True)
    assert "Manage Roles" in why.role_problem(low, plain)


def test_every_random_setup_matches_discord_py():
    rng = random.Random(7)
    flags = [p for p, _ in P.all_channel()] + ["administrator"]
    for case in range(200):
        w = World(owner_id=0, everyone=P(rng.getrandbits(48) & EVERYONE_DEFAULT.value))
        roles = [w.role(f"R{i}", P(rng.getrandbits(48) & ~P.administrator.flag if rng.random() > 0.05 else P.administrator.flag), position=i + 1)
                 for i in range(rng.randint(0, 4))]
        member = w.member("M", *[r for r in roles if rng.random() > 0.4], timed_out=rng.random() < 0.1)

        def random_ow():
            o = O()
            for name in rng.sample(flags[:-1], 4):
                setattr(o, name, rng.choice([True, False, None]))
            return o

        targets = {t: random_ow() for t in [w.everyone, *roles] if rng.random() > 0.3}
        channel = (w.voice if case % 3 == 0 else w.text)(f"c{case}", targets)
        trace = why.explain(channel, member)
        assert trace.traced, case
        assert trace.final.value == channel.permissions_for(member).value
        for permission in ("send_messages", "view_channel", "connect", "attach_files"):
            reason = trace.reason(permission)
            assert reason.allowed == trace.allows(permission)
            assert reason.sentence
