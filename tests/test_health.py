"""Server health: the problem store, the module scan and the recorder."""

from __future__ import annotations

import discord

from utils import health, health_checks
from utils.settings import update_guild_settings
from utils.storage import ensure_storage_layout
from whyfakes import P, World

O = discord.PermissionOverwrite


def _server(storage):
    ensure_storage_layout(storage)
    w = World()
    bot_role = w.role("Neo", P(manage_roles=True, kick_members=True, ban_members=True, manage_messages=True, moderate_members=True,
                                read_message_history=True, view_audit_log=True, embed_links=True, attach_files=True), position=5)
    me = w.member("Neo", bot_role, bot=True, member_id=999)
    return w, me, bot_role


def _keys(findings):
    return {(f["module"], f["problem"]) for f in findings}


def test_the_table_is_made_at_startup_and_swept_with_a_departed_server(storage):
    from utils import departures
    from utils.db import connect

    ensure_storage_layout(storage)
    with connect(storage) as c:
        assert c.execute("SELECT name FROM sqlite_master WHERE name = 'guild_problems'").fetchone()
    assert "guild_problems" in departures.SETTINGS_DB_TABLES


def test_record_counts_repeats_in_one_row(storage):
    ensure_storage_layout(storage)
    for _ in range(3):
        health.record(storage, 1, module="welcome", problem="cant_post", target_id=5, title="t", detail="d")
    rows = health.open_problems(storage, 1)
    assert len(rows) == 1 and rows[0]["count"] == 3 and rows[0]["level"] == "broken"


def test_a_scan_marks_what_it_no_longer_finds_as_fixed(storage):
    ensure_storage_layout(storage)
    finding = {"module": "modlog", "problem": "cant_post", "target_id": 7, "level": "warning", "title": "t", "detail": "d", "fix": "f"}
    health.replace_scan(storage, 1, [finding], modules=["modlog"])
    assert [p["problem"] for p in health.open_problems(storage, 1)] == ["cant_post"]
    health.replace_scan(storage, 1, [], modules=["modlog"])
    assert health.open_problems(storage, 1) == []
    assert [p["problem"] for p in health.recently_fixed(storage, 1)] == ["cant_post"]


def test_a_scan_keeps_rows_of_modules_it_did_not_cover_and_recorded_failures_it_cant_see(storage):
    ensure_storage_layout(storage)
    health.record(storage, 1, module="welcome", problem="cant_post", target_id=5, title="t", detail="d")
    health.record(storage, 1, module="moderation", problem="dm_closed", target_id=0, title="t", detail="d", level="tip")
    health.replace_scan(storage, 1, [], modules=["modlog", "moderation"])
    assert {p["problem"] for p in health.open_problems(storage, 1)} == {"cant_post", "dm_closed"}


def test_ignored_rows_leave_the_list_and_the_count(storage):
    ensure_storage_layout(storage)
    health.record(storage, 1, module="welcome", problem="cant_post", target_id=5, title="t", detail="d")
    assert health.broken_counts(storage, [1, 2]) == {1: 1}
    assert health.set_ignored(storage, 1, "welcome", "cant_post", 5, True)
    assert health.open_problems(storage, 1) == [] and health.broken_counts(storage, [1]) == {}
    assert len(health.ignored_problems(storage, 1)) == 1


def test_old_rows_are_pruned(storage):
    ensure_storage_layout(storage)
    health.record(storage, 1, module="welcome", problem="cant_post", target_id=5, title="t", detail="d", now=1000)
    assert health.prune(storage, now=1000 + 31 * 86400) == 1


def test_welcome_that_cant_post_names_the_override(storage):
    w, me, bot_role = _server(storage)
    welcome = w.text("welcome", {bot_role: O(send_messages=False)})
    update_guild_settings(storage, w.guild.id, {"welcome_enabled": True, "welcome_channel_ids": [str(welcome.id)]})
    findings, _ = health_checks.scan(w.guild, storage)
    found = next(f for f in findings if f["module"] == "welcome")
    assert found["problem"] == "cant_post" and found["level"] == "warning"
    assert "**Send Messages**" in found["detail"] and "@Neo" in found["detail"]
    assert "#welcome" in found["title"]


def test_a_deleted_channel_is_broken_and_an_unset_one_a_tip(storage):
    w, me, _ = _server(storage)
    update_guild_settings(storage, w.guild.id, {"mod_log_enabled": True, "mod_log_channel_id": "123456789012345678",
                                                "suggestions_enabled": True, "suggestions_channel_id": ""})
    findings, _ = health_checks.scan(w.guild, storage)
    by = {f["module"]: f for f in findings}
    assert by["modlog"]["problem"] == "channel_missing" and by["modlog"]["level"] == "broken"
    assert by["suggestions"]["problem"] == "not_set_up" and by["suggestions"]["level"] == "tip"


def test_reaction_role_above_the_bot_is_a_warning(storage):
    from utils import reactionroles

    w, me, _ = _server(storage)
    gamer = w.role("Gamer", position=9)
    reactionroles.add_mapping(storage, w.guild.id, 555, 556, "⭐", gamer.id)
    findings, _ = health_checks.scan(w.guild, storage)
    found = next(f for f in findings if f["module"] == "reactionroles")
    assert found["problem"] == "cant_give_role" and "drag my role (@Neo) above @Gamer" in found["fix"]


def test_modules_that_are_off_are_not_checked(storage):
    w, me, _ = _server(storage)
    update_guild_settings(storage, w.guild.id, {"welcome_enabled": False, "welcome_channel_ids": ["123456789012345678"]})
    update_guild_settings(storage, w.guild.id, {"welcome_enabled": False})
    findings, _ = health_checks.scan(w.guild, storage)
    assert not any(f["module"] == "welcome" for f in findings)


def test_automod_needs_manage_messages_and_words(storage):
    ensure_storage_layout(storage)
    w = World()
    me = w.member("Neo", w.role("Neo", P(), position=5), bot=True)
    update_guild_settings(storage, w.guild.id, {"automod_enabled": True, "automod_words_action": "mute", "automod_banned_words": ""})
    findings, _ = health_checks.scan(w.guild, storage)
    keys = _keys(findings)
    assert ("automod", "missing_manage_messages") in keys and ("automod", "missing_moderate_members") in keys
    assert ("automod", "empty_words") in keys


def test_risky_server_setups_are_tips(storage):
    ensure_storage_layout(storage)
    w = World(everyone=P(view_channel=True, send_messages=True, mention_everyone=True))
    w.member("Neo", w.role("Neo", P(administrator=True), position=5), bot=True)
    findings, _ = health_checks.scan(w.guild, storage)
    keys = _keys(findings)
    assert ("server", "everyone_mentions") in keys and ("server", "bot_admin") in keys


def test_the_recorder_writes_the_cause_and_never_raises(storage):
    from types import SimpleNamespace as NS

    w, me, bot_role = _server(storage)
    logs = w.text("logs", {bot_role: O(view_channel=False)})
    bot = NS(storage_path=storage)
    health.refused(bot, w.guild, "logging", "cant_post", logs, needs=("send_messages", "embed_links"))
    rows = health.open_problems(storage, w.guild.id)
    assert rows and rows[0]["module"] == "logging" and "View Channel" in rows[0]["detail"]
    health.refused(NS(storage_path=storage / "nope" / "x"), w.guild, "logging", "cant_post", logs)  # unwritable: swallowed
    health.refused(bot, None, "logging", "cant_post", logs)


def test_the_recorder_explains_a_role_it_could_not_give(storage):
    from types import SimpleNamespace as NS

    w, me, _ = _server(storage)
    staff = w.role("Staff", position=9)
    health.refused(NS(storage_path=storage), w.guild, "reactionroles", "cant_give_role", staff)
    row = health.open_problems(storage, w.guild.id)[0]
    assert "@Staff" in row["title"] and "above (or level with) my highest role" in row["detail"]


def test_a_later_scan_fixes_a_recorded_failure_once_the_cause_is_gone(storage):
    from types import SimpleNamespace as NS

    w, me, bot_role = _server(storage)
    logs = w.text("logs", {bot_role: O(send_messages=False)})
    update_guild_settings(storage, w.guild.id, {"logging_enabled": True, "logging_channel_id": str(logs.id)})
    health.refused(NS(storage_path=storage), w.guild, "logging", "cant_post", logs)
    findings, covered = health_checks.scan(w.guild, storage)
    health.replace_scan(storage, w.guild.id, findings, modules=covered)
    row = next(p for p in health.open_problems(storage, w.guild.id) if p["module"] == "logging")
    assert row["level"] == "broken" and row["count"] == 1  # the recorded failure keeps its level and count
    logs._overwrites = []
    findings, covered = health_checks.scan(w.guild, storage)
    health.replace_scan(storage, w.guild.id, findings, modules=covered)
    assert not any(p["module"] == "logging" for p in health.open_problems(storage, w.guild.id))


def test_a_recorded_refusal_somewhere_the_scan_does_not_look_stays_until_its_cause_is_gone(storage):
    from types import SimpleNamespace as NS

    w, me, bot_role = _server(storage)
    general = w.text("general", {bot_role: O(manage_messages=False)})
    bot_role._permissions = discord.Permissions(view_channel=True, send_messages=True).value
    update_guild_settings(storage, w.guild.id, {"automod_enabled": True, "automod_invites_action": "delete"})
    health.refused(NS(storage_path=storage), w.guild, "automod", "cant_delete", general, needs=("view_channel", "manage_messages"))
    findings, covered = health_checks.scan(w.guild, storage)
    health.replace_scan(storage, w.guild.id, findings, modules=covered)
    assert any(p["problem"] == "cant_delete" for p in health.open_problems(storage, w.guild.id))
    general._overwrites = []
    bot_role._permissions = discord.Permissions(view_channel=True, send_messages=True, manage_messages=True).value
    findings, covered = health_checks.scan(w.guild, storage)
    health.replace_scan(storage, w.guild.id, findings, modules=covered)
    assert not any(p["problem"] == "cant_delete" for p in health.open_problems(storage, w.guild.id))


def test_the_daily_alert_goes_once_and_only_when_asked(storage):
    import asyncio
    from types import SimpleNamespace as NS

    from cogs.upkeep import Upkeep
    from modfakes import make_bot

    w, me, _ = _server(storage)
    sent = []

    async def send(**kwargs):
        sent.append(kwargs["embed"])

    w.guild.owner = NS(send=send)
    w.guild.name = "Server"
    bot = make_bot(storage)
    cog = Upkeep(bot)
    health.record(storage, w.guild.id, module="logging", problem="cant_post", target_id=9, title="Logging can't post in #logs", detail="d")
    assert asyncio.run(cog.send_health_alert(w.guild)) is False  # alerts are off at first
    update_guild_settings(storage, w.guild.id, {"health_alerts": "dm"})
    assert asyncio.run(cog.send_health_alert(w.guild)) is True
    assert "Logging can't post in #logs" in sent[0].description
    assert asyncio.run(cog.send_health_alert(w.guild)) is False  # already sent
