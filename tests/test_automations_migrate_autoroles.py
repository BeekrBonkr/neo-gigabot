"""Moving /autorole roles into automations: the mapping, the edge cases, and running it twice."""

from __future__ import annotations

import pytest

from utils.automations import migrate_autoroles as mig
from utils.automations import graph, model, store
from utils.settings import get_guild_settings, update_guild_settings

GUILD, OWNER = 4242, 77


def server(**overrides):
    roles = {
        1: {"name": "Member", "position": 2, "managed": False, "default": False, "elevated": False},
        2: {"name": "News", "position": 3, "managed": False, "default": False, "elevated": False},
        3: {"name": "Mod", "position": 4, "managed": False, "default": False, "elevated": True},
        4: {"name": "Some Bot", "position": 5, "managed": True, "default": False, "elevated": False},
        5: {"name": "Top", "position": 9, "managed": False, "default": False, "elevated": False},
        GUILD: {"name": "@everyone", "position": 0, "managed": False, "default": True, "elevated": False},
    }
    for n in range(100, 130):
        roles[n] = {"name": f"Extra {n}", "position": 6, "managed": False, "default": False, "elevated": False}
    return {"id": GUILD, "owner_id": OWNER, "bot_top": 8, "roles": roles} | overrides


def configure(storage, roles, module_on=True):
    update_guild_settings(storage, GUILD, {"autoroles": roles, "member_roles_enabled": module_on})


def test_roles_become_one_join_automation_that_skips_bots_and_runs_as_the_owner(storage):
    configure(storage, [1, 2, 1])
    result = mig.migrate_guild(storage, server())
    assert result["outcome"] == "create" and result["kept"] == [1, 2] and len(result["created_ids"]) == 1
    automation = store.get(storage, GUILD, result["created_ids"][0])
    assert automation["name"] == "Auto roles (from /autorole)" and automation["active"] and automation["limit_exempt"]
    assert automation["created_by"] == OWNER and automation["updated_by"] == OWNER
    assert automation["rule"]["trigger"]["type"] == "member_join"
    assert [(n["type"], n["options"]) for n in graph.upstream(automation["rule"], "trigger", "only_if")] == [("is_bot", {"value": False})]
    assert [s["options"]["role"] for s in graph.flow_order(automation["rule"])] == ["1", "2"]
    settings = get_guild_settings(storage, GUILD)
    assert settings["automations_enabled"] is True and settings["autoroles"] == [1, 2, 1]  # the old setting stays


def test_roles_that_are_never_given_today_are_left_out_with_the_reason(storage):
    configure(storage, [1, 3, 4, 5, 999, GUILD])
    result = mig.migrate_guild(storage, server())
    assert result["kept"] == [1]
    assert result["skipped"] == {"3": "has moderation permissions", "4": "managed by Discord or an integration",
                                 "5": "at or above the bot's highest role", "999": "deleted", str(GUILD): "managed by Discord or an integration"}


def test_a_server_with_only_unusable_roles_gets_a_marker_and_no_automation(storage):
    configure(storage, [5, 999])
    result = mig.migrate_guild(storage, server())
    assert result["outcome"] == "all-skipped" and result["created_ids"] == [] and store.list_for_guild(storage, GUILD) == []
    assert store.migration_done(storage, GUILD, mig.KEY)["detail"]["outcome"] == "all-skipped"


def test_member_roles_switched_off_makes_it_switched_off_too(storage):
    configure(storage, [1], module_on=False)
    result = mig.migrate_guild(storage, server())
    automation = store.get(storage, GUILD, result["created_ids"][0])
    assert not automation["enabled"] and automation["limit_exempt"]
    assert get_guild_settings(storage, GUILD)["automations_enabled"] is False  # nothing runs, so the module stays as it was


def test_more_roles_than_steps_are_split_and_names_never_clash(storage):
    store.save(storage, GUILD, "Auto roles (from /autorole)", {"trigger": {"type": "message_sent"}, "steps": [{"type": "react", "options": {"emoji": "⭐"}}]}, OWNER)
    configure(storage, [1, 2, *range(100, 130)])
    result = mig.migrate_guild(storage, server())
    names = [store.get(storage, GUILD, i)["name"] for i in result["created_ids"]]
    sizes = [len(graph.flow_order(store.get(storage, GUILD, i)["rule"])) for i in result["created_ids"]]
    assert names == ["Auto roles (from /autorole) 2", "Auto roles (from /autorole) 3"] and sizes == [16, 16]


def test_roles_an_existing_join_automation_already_gives_are_not_doubled(storage):
    store.save(storage, GUILD, "Welcome role", {"trigger": {"type": "member_join"}, "steps": [{"type": "add_role", "options": {"role": "1"}}]}, OWNER)
    # One with a condition doesn't count: only some members get its role.
    store.save(storage, GUILD, "Old accounts", {"trigger": {"type": "member_join"}, "steps": [{"type": "add_role", "options": {"role": "2"}}],
                                                "conditions": [{"type": "account_age", "options": {"compare": "older", "days": 30}}]}, OWNER)
    configure(storage, [1, 2])
    result = mig.migrate_guild(storage, server())
    assert result["already_covered"] == [1]
    assert [s["options"]["role"] for s in graph.flow_order(store.get(storage, GUILD, result["created_ids"][0])["rule"])] == ["2"]
    store.clear_cache()
    configure(storage, [1])
    assert mig.plan(get_guild_settings(storage, GUILD), server(), store.list_for_guild(storage, GUILD))["outcome"] == "covered"


def test_the_limit_of_automations_per_server_is_no_reason_to_lose_auto_roles(storage):
    for n in range(model.LIMITS["automations_per_guild"]):
        store.save(storage, GUILD, f"Rule {n}", {"trigger": {"type": "message_sent"}, "steps": [{"type": "react", "options": {"emoji": "⭐"}}]}, OWNER)
    with pytest.raises(store.AutomationError):
        store.save(storage, GUILD, "One more", {"trigger": {"type": "message_sent"}, "steps": [{"type": "react", "options": {"emoji": "⭐"}}]}, OWNER)
    configure(storage, [1])
    result = mig.migrate_guild(storage, server())
    assert len(result["created_ids"]) == 1 and len(store.list_for_guild(storage, GUILD)) == model.LIMITS["automations_per_guild"] + 1


def test_running_it_again_changes_nothing(storage):
    configure(storage, [1, 2])
    first = mig.migrate_guild(storage, server())
    assert mig.migrate_guild(storage, server()) is None
    assert [a["id"] for a in store.list_for_guild(storage, GUILD)] == first["created_ids"]


def test_a_run_that_stopped_before_its_marker_is_finished_without_doubling(storage):
    configure(storage, [1, 2], module_on=False)
    first = mig.plan(get_guild_settings(storage, GUILD), server(), [])
    for item in first["creates"]:  # automations made, then a crash before the marker
        store.save(storage, GUILD, item["name"], item["rule"], OWNER, enabled=False, limit_exempt=True)
    again = mig.migrate_guild(storage, server())
    assert again["outcome"] == "covered" and again["created_ids"] == [] and len(store.list_for_guild(storage, GUILD)) == 1


def test_nothing_stored_or_an_unknown_owner_leaves_no_marker(storage):
    assert mig.migrate_guild(storage, server()) is None and store.migration_done(storage, GUILD, mig.KEY) is None
    configure(storage, [1])
    assert mig.migrate_guild(storage, server(owner_id=None)) is None and store.migration_done(storage, GUILD, mig.KEY) is None


def test_a_dry_run_writes_nothing(storage):
    configure(storage, [1])
    result = mig.migrate_guild(storage, server(), dry_run=True)
    assert result["outcome"] == "create" and result["created_ids"] == []
    assert store.list_for_guild(storage, GUILD) == [] and store.migration_done(storage, GUILD, mig.KEY) is None


def test_a_snapshot_reads_a_discord_server():
    import discord
    from modfakes import Member, Role

    everyone, member, mod = Role(GUILD, "@everyone", 0, default=True), Role(1, "Member", 2), Role(3, "Mod", 4, discord.Permissions(kick_members=True))
    bot = Member(999, "bot", [everyone, Role(8, "Bot", 8)], bot=True)

    class Guild:
        id, owner_id, roles = GUILD, OWNER, [everyone, member, mod]

    snap = mig.snapshot(Guild(), bot)
    assert snap["bot_top"] == 8 and snap["roles"][3]["elevated"] and not snap["roles"][1]["elevated"] and snap["roles"][GUILD]["default"]
