from __future__ import annotations

import asyncio
from types import SimpleNamespace

from utils import scamflags, scamlinks
from utils.settings import update_guild_settings

DAY = 86400


def test_flags_count_for_a_month_and_only_from_other_servers(storage):
    now = 100 * DAY
    scamflags.flag(storage, 5, 1, "scam", now=now - 40 * DAY)
    scamflags.flag(storage, 5, 2, "crosspost", now=now - 3 * DAY)
    scamflags.flag(storage, 5, 3, "honeypot", now=now - DAY)
    scamflags.flag(storage, 5, 3, "scam", now=now)                              # one flag per server: the newest
    assert [(f["guild_id"], f["source"]) for f in scamflags.flags_elsewhere(storage, 5, 9, now=now)] == [(3, "scam"), (2, "crosspost")]
    assert [f["guild_id"] for f in scamflags.flags_elsewhere(storage, 5, 3, now=now)] == [2]
    assert scamflags.flags_elsewhere(storage, 6, 9, now=now) == [] and len(scamflags.flags_of(storage, 5)) == 3
    assert scamflags.prune(storage, now=now) == 1 and len(scamflags.flags_of(storage, 5)) == 2
    assert scamflags.forget(storage, 5) == 2 and scamflags.flags_of(storage, 5) == [] and scamflags.forget(storage, 5) == 0


def test_a_server_hears_about_a_member_once_a_day(storage):
    assert scamflags.claim_alert(storage, 5, 1, now=0.0) and not scamflags.claim_alert(storage, 5, 1, now=DAY - 1)
    assert scamflags.claim_alert(storage, 5, 2, now=10.0) and scamflags.claim_alert(storage, 5, 1, now=DAY + 1.0)


def _world(storage, monkeypatch):
    """Guild 1 catches the member; guilds 2 to 4 have them too. 2 takes part
    with a mod log, 3 takes part without one, 4 does not take part."""
    from tests.test_automod import _cog

    cog, _, _ = _cog(storage, monkeypatch)
    alerts: dict[int, list[str]] = {}

    def guild(guild_id, members=(5,)):
        async def send(embed=None, **_):
            alerts.setdefault(guild_id, []).append(embed)

        channel = SimpleNamespace(send=send)
        return SimpleNamespace(id=guild_id, name=f"G{guild_id}", owner_id=999, me=SimpleNamespace(top_role=10),
                               get_channel=lambda cid: channel if cid == 99 else None,
                               get_member=lambda uid: SimpleNamespace(id=uid, mention=f"<@{uid}>", bot=False) if uid in members else None)

    guilds = {n: guild(n) for n in (1, 2, 3, 4)}
    guilds[5] = guild(5, members=())
    cog.bot.guilds = list(guilds.values())
    cog.bot.embeds.warning_embed = lambda title, text: f"{title}: {text}"
    for guild_id in (1, 2, 3, 5):
        update_guild_settings(storage, guild_id, {"automod_scam_alerts": True, "automod_scam_action": "delete"})
    update_guild_settings(storage, 4, {"automod_scam_action": "delete"})
    for guild_id in (1, 2, 4, 5):
        update_guild_settings(storage, guild_id, {"mod_log_channel_id": "99"})
    return cog, guilds, alerts


def _post(storage, cog, guild, content):
    from tests.test_automod import _message

    message, deleted, _ = _message(storage, content)
    message.guild = guild
    return asyncio.run(cog.check(message)), deleted


def test_a_catch_alerts_the_other_taking_part_servers_the_member_is_in(storage, monkeypatch):
    cog, guilds, alerts = _world(storage, monkeypatch)
    scamlinks.block(storage, "evil.example")
    assert _post(storage, cog, guilds[1], "free stuff https://evil.example") == ("scam", [True])
    assert list(alerts) == [2]                                                  # not 1 (its own catch), 3 (no log channel), 4 (not taking part), 5 (not a member)
    assert "<@5>" in alerts[2][0] and "another server" in alerts[2][0] and "known scam link" in alerts[2][0] and "Nothing was done" in alerts[2][0]
    assert "G1" not in alerts[2][0]                                             # which server is nobody else's business
    assert _post(storage, cog, guilds[1], "again https://evil.example")[0] == "scam" and len(alerts[2]) == 1   # once a day
    assert _post(storage, cog, guilds[4], "free stuff https://evil.example")[0] == "scam"
    assert [f["guild_id"] for f in scamflags.flags_of(storage, 5)] == [1]       # a server that takes no part reports nothing


def test_a_flagged_member_joining_is_announced_and_nothing_is_done_to_them(storage, monkeypatch):
    cog, guilds, alerts = _world(storage, monkeypatch)
    scamflags.flag(storage, 7, 1, "honeypot")
    scamflags.flag(storage, 7, 2, "crosspost")

    def join(guild_id, user_id, bot=False):
        asyncio.run(cog.on_member_join(SimpleNamespace(id=user_id, mention=f"<@{user_id}>", bot=bot, guild=guilds[guild_id])))

    join(5, 7)
    assert len(alerts[5]) == 1 and "just joined" in alerts[5][0] and "2 other servers" in alerts[5][0]
    join(2, 7)
    assert "another server" in alerts[2][0]                                     # its own flag does not count
    join(5, 8), join(5, 7, bot=True), join(4, 7)                                # never flagged, a bot, a server not taking part
    assert len(alerts[5]) == 1 and 4 not in alerts
