from __future__ import annotations

import asyncio
from types import SimpleNamespace

from utils import scamlinks, scamposts
from utils.settings import update_guild_settings

SCAM = "@everyone 🎁 FREE NITRO giveaway!! Steam is giving away 3 months of Discord Nitro for free, claim it before it ends: https://steamcommunlty.example/gift/abc123"
DAY = 86400


def _distance(first: str, second: str) -> int:
    return (scamposts.text_fingerprint(first) ^ scamposts.text_fingerprint(second)).bit_count()


def test_words_drop_what_scammers_vary():
    assert scamposts.words("<@123> Frее N1TRO for 3 months!! https://a.example/x?y=1 or b.example/z <:gift:55>") == [
        "free", "nltro", "for", "number", "months", "urllink", "or", "urllink"]


def test_reworded_copies_stay_close_and_other_messages_stay_far():
    for copy in (
        "@here Free Nitro giveaway! steam is giving away 1 months of discord nitro for free, claim it before it ends: other.example/zz9",
        "Frее Nitrо giveaway!! Steam is giving away 3 months of Discord Nitro for free, claim it before it ends: https://a.example",
        "🎁 FREE NITRO giveaway!! Steam is giving away 3 months of Discord Nitro for free guys, claim it quickly before it ends: https://a.example",
    ):
        assert _distance(SCAM, copy) <= scamposts.TEXT_DISTANCE, copy
    for other in (
        "Hey guys, anyone want to play some Valorant tonight? I'm free after 8 and need two more for a full stack",
        "Discord is giving away nitro for free to boosters apparently, did anyone claim it before the event ends?",
    ):
        assert _distance(SCAM, other) > 2 * scamposts.TEXT_DISTANCE, other
    assert scamposts.text_fingerprint("too short to say anything") is None and scamposts.text_fingerprint("") is None


def test_a_fingerprint_needs_a_second_server_or_the_owner(storage):
    fingerprint = scamposts.text_fingerprint(SCAM)
    assert scamposts.learn(storage, "text", fingerprint, 1, "sample", "scam", now=100.0) == "pending"
    assert scamposts.learn(storage, "text", fingerprint ^ 0b101, 1, "sample", "scam", now=101.0) == "pending"   # the same server again
    assert scamposts.load(storage).match("text", fingerprint) is None
    assert scamposts.learn(storage, "text", fingerprint ^ 0b11, 2, "other sample", "honeypot", now=102.0) == "active"
    (post,) = scamposts.list_posts(storage, "active")
    assert post["hits"] == 3 and post["guilds"] == 2 and post["sample"] == "sample" and post["source"] == "scam"
    assert scamposts.load(storage).match("text", fingerprint ^ 0b110000) == post["id"]
    assert scamposts.load(storage).match("text", fingerprint ^ 0b1111111) is None and scamposts.load(storage).match("image", fingerprint) is None

    other = 0x0123456789ABCDEF
    assert scamposts.learn(storage, "text", other, 1, "another", "crosspost") == "pending"
    pending = scamposts.list_posts(storage, "pending")[0]["id"]
    assert scamposts.set_status(storage, pending, "active")["status"] == "active" and scamposts.load(storage).match("text", other) == pending
    assert scamposts.set_status(storage, 999, "active") is None


def test_a_rejected_fingerprint_is_never_learned_again(storage):
    fingerprint = scamposts.text_fingerprint(SCAM)
    scamposts.learn(storage, "text", fingerprint, 1, "sample", "crosspost")
    scamposts.set_status(storage, scamposts.list_posts(storage, "pending")[0]["id"], "rejected")
    for guild_id in (2, 3, 4):
        assert scamposts.learn(storage, "text", fingerprint ^ 1, guild_id, "sample", "crosspost") == "rejected"
    assert scamposts.counts(storage) == {"pending": 0, "active": 0, "rejected": 1} and scamposts.load(storage).match("text", fingerprint) is None


def test_old_fingerprints_are_forgotten_but_hits_keep_them_alive(storage):
    now = 1000 * DAY
    prints = (0, 0xFFFF, 0xFFFF0000, 0xFFFF00000000, 0xFFFF000000000000, 0xFF00FF00FF00FF)  # far apart, so none is taken for another
    for number, (status, age) in enumerate([("pending", 31), ("pending", 29), ("active", 181), ("active", 100), ("rejected", 400), ("active", 181)]):
        scamposts.learn(storage, "text", prints[number], 1, status, "scam", now=now - age * DAY)
        scamposts.set_status(storage, number + 1, status)
    scamposts.record_hit(storage, 6, 9, now=now)                              # still removing messages
    assert scamposts.prune(storage, now=now) == 2
    assert scamposts.counts(storage) == {"pending": 1, "active": 2, "rejected": 1}
    assert scamposts.sample_of("hey <@123456> and <@&77>,\n look   here") == "hey @… and @…, look here"


def test_automod_learns_from_what_it_catches_and_removes_it_elsewhere(storage, monkeypatch):
    from tests.test_automod import _cog, _message

    cog, _, _ = _cog(storage, monkeypatch)
    scamlinks.block(storage, "steamcommunlty.example")
    for guild_id in (1, 2, 3):
        update_guild_settings(storage, guild_id, {"automod_scam_action": "delete", "automod_scampost_action": "delete"})
    update_guild_settings(storage, 4, {"automod_scam_action": "delete"})       # catches scam links but takes no part in the shared list

    def post(guild_id, content):
        message, deleted, _ = _message(storage, content)
        message.guild.id = guild_id
        return asyncio.run(cog.check(message)), deleted

    reworded = SCAM.replace("steamcommunlty.example", "brand-new-domain.example").replace("@everyone", "@here")
    assert post(4, SCAM) == ("scam", [True]) and scamposts.counts(storage)["pending"] == 0
    assert post(1, SCAM) == ("scam", [True]) and scamposts.counts(storage)["pending"] == 1
    assert post(3, reworded) == (None, [])                                     # one server's word is not enough
    assert post(2, SCAM) == ("scam", [True]) and scamposts.counts(storage)["active"] == 1
    assert post(3, reworded) == ("scampost", [True])                           # a domain nobody has listed yet
    assert post(4, reworded) == (None, []) and post(3, "what a nice day to talk about something else entirely, right?") == (None, [])
    assert scamposts.list_posts(storage, "active")[0]["guilds"] == 3


def test_honeypot_posts_are_learned(storage, monkeypatch):
    from tests.test_automod import _cog, _message

    cog, _, _ = _cog(storage, monkeypatch)
    update_guild_settings(storage, 1, {"automod_scampost_action": "delete"})
    message, _, _ = _message(storage, SCAM)
    cog.learn_scam_post(message, "honeypot")
    quiet, _, _ = _message(storage, SCAM)
    quiet.guild.id = 2                                                          # the rule is off there
    cog.learn_scam_post(quiet, "honeypot")
    (post,) = scamposts.list_posts(storage, "pending")
    assert post["source"] == "honeypot" and post["guilds"] == 1 and "<@" not in post["sample"]
