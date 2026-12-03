from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace

from PIL import Image, ImageDraw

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


def test_a_fingerprint_needs_a_second_owners_scam_link_catch_or_the_owner(storage):
    fingerprint = scamposts.text_fingerprint(SCAM)
    assert scamposts.learn(storage, "text", fingerprint, 1, "sample", "scam", owner_id=10, now=100.0) == "pending"
    assert scamposts.learn(storage, "text", fingerprint ^ 0b101, 1, "sample", "scam", owner_id=10, now=101.0) == "pending"   # the same server again
    assert scamposts.learn(storage, "text", fingerprint ^ 0b100, 3, "sample", "scam", owner_id=10, now=101.5) == "pending"   # the same owner's other server
    assert scamposts.load(storage).match("text", fingerprint) is None
    # a honeypot catch is not a known scam link: with two owners it is a candidate that needs a third
    assert scamposts.learn(storage, "text", fingerprint ^ 0b11, 2, "other sample", "honeypot", owner_id=20, now=102.0) == "pending"
    assert scamposts.needs_owners(scamposts.list_posts(storage, "pending")[0]) == 1
    assert scamposts.learn(storage, "text", fingerprint ^ 0b10, 2, "other sample", "scam", owner_id=20, now=102.5) == "active"
    (post,) = scamposts.list_posts(storage, "active")
    assert post["hits"] == 5 and post["guilds"] == 3 and post["owners"] == 2 and post["sample"] == "sample" and post["source"] == "scam"
    assert scamposts.load(storage).match("text", fingerprint ^ 0b110000) == post["id"]
    assert scamposts.load(storage).match("text", fingerprint ^ 0b1111111) is None and scamposts.load(storage).match("image", fingerprint) is None

    other = 0x0123456789ABCDEF
    assert scamposts.learn(storage, "text", other, 1, "another", "crosspost") == "pending"
    pending = scamposts.list_posts(storage, "pending")[0]["id"]
    assert scamposts.set_status(storage, pending, "active")["status"] == "active" and scamposts.load(storage).match("text", other) == pending
    assert scamposts.set_status(storage, 999, "active") is None


def test_honeypot_and_crosspost_catches_need_three_different_owners(storage):
    fingerprint = scamposts.text_fingerprint(SCAM)
    for guild_id, owner_id in ((1, 10), (2, 10), (3, 20), (4, 20)):
        assert scamposts.learn(storage, "text", fingerprint, guild_id, "s", "honeypot", owner_id=owner_id) == "pending"
    assert scamposts.learn(storage, "text", fingerprint, 5, "s", "crosspost", owner_id=30) == "active"


def test_rows_from_before_owners_were_kept_count_by_server(storage):
    import sqlite3

    path = storage / "scam.db"
    with sqlite3.connect(path) as old:
        old.executescript("""
            CREATE TABLE scam_posts (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, fingerprint TEXT NOT NULL,
                status TEXT NOT NULL, source TEXT NOT NULL, sample TEXT NOT NULL, hits INTEGER NOT NULL DEFAULT 1,
                first_seen REAL NOT NULL, last_seen REAL NOT NULL, UNIQUE (kind, fingerprint));
            CREATE TABLE scam_post_guilds (post_id INTEGER NOT NULL, guild_id INTEGER NOT NULL, PRIMARY KEY (post_id, guild_id));
            INSERT INTO scam_posts VALUES (1, 'text', '00000000000000ff', 'pending', 'scam', 's', 1, 1, 1);
            INSERT INTO scam_post_guilds VALUES (1, 1);
        """)
    assert scamposts.learn(storage, "text", 0xFF, 2, "s", "scam", owner_id=10) == "active"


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
        message.guild.id, message.guild.owner_id = guild_id, 900 + guild_id   # every server has its own owner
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
    asyncio.run(cog.learn_scam_post(message, "honeypot"))
    quiet, _, _ = _message(storage, SCAM)
    quiet.guild.id = 2                                                          # the rule is off there
    asyncio.run(cog.learn_scam_post(quiet, "honeypot"))
    (post,) = scamposts.list_posts(storage, "pending")
    assert post["source"] == "honeypot" and post["guilds"] == 1 and "<@" not in post["sample"]


def _picture(seed: int, size=(640, 480), fmt="PNG", quality=90) -> bytes:
    """A busy made-up picture: blocks and circles whose places depend on the seed."""
    image = Image.new("RGB", (640, 480), (20 + seed * 3 % 60, 30, 60))
    draw = ImageDraw.Draw(image)
    for step in range(14):
        x, y = (seed * 97 + step * 151) % 560, (seed * 61 + step * 89) % 400
        shade = (step * 53 + seed * 29) % 256
        (draw.rectangle if step % 2 else draw.ellipse)([x, y, x + 60 + step * 9, y + 40 + step * 7], fill=(shade, 255 - shade, (shade * 3) % 256))
    out = io.BytesIO()
    image.resize(size).convert("RGB").save(out, fmt, quality=quality)
    return out.getvalue()


def test_a_picture_matches_after_resizing_and_saving_again_but_not_another_picture():
    original = scamposts.image_fingerprint(_picture(1))
    assert original is not None
    for copy in (_picture(1, size=(64, 48)), _picture(1, fmt="JPEG", quality=60), _picture(1, size=(320, 240), fmt="WEBP")):
        assert (scamposts.image_fingerprint(copy) ^ original).bit_count() <= scamposts.IMAGE_DISTANCE
    for seed in range(2, 12):
        assert (scamposts.image_fingerprint(_picture(seed)) ^ original).bit_count() > 2 * scamposts.IMAGE_DISTANCE, seed
    blank = io.BytesIO()
    Image.new("RGB", (300, 200), "white").save(blank, "PNG")
    assert scamposts.image_fingerprint(blank.getvalue()) is None and scamposts.image_fingerprint(b"not a picture") is None


def test_pictures_are_learned_and_matched_through_small_copies(storage, monkeypatch):
    from tests.test_automod import _cog, _message

    cog, _, _ = _cog(storage, monkeypatch)
    for guild_id in (1, 2, 3, 4):
        update_guild_settings(storage, guild_id, {"automod_scampost_action": "delete"})
    asked = []

    class Response:
        def __init__(self, data):
            self.status, self.data = 200, data
            self.content = SimpleNamespace(iter_chunked=self.chunks)

        async def chunks(self, size):
            yield self.data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    pictures = {"https://media.example/scam.png?ex=1": _picture(1), "https://media.example/scam2.jpg": _picture(1, fmt="JPEG", quality=60),
                "https://media.example/cat.png": _picture(5)}

    def get(url, timeout=None):
        asked.append(url)
        return Response(pictures[url.rsplit("&width", 1)[0].rsplit("?width", 1)[0]])

    cog.bot.http_session = SimpleNamespace(get=get)

    def post(guild_id, url, content_type="image/png"):
        message, deleted, _ = _message(storage, "")
        message.guild.id, message.guild.owner_id = guild_id, 900 + guild_id
        message.attachments = [SimpleNamespace(filename=url.rsplit("/", 1)[-1].split("?")[0], size=1, content_type=content_type, proxy_url=url)]
        return message, deleted

    for guild_id in (1, 2, 4):                                                  # honeypots of three owners catch the same picture
        asyncio.run(cog.learn_scam_post(post(guild_id, "https://media.example/scam.png?ex=1")[0], "honeypot"))
    assert asked[0] == "https://media.example/scam.png?ex=1&width=96&height=96"
    (known,) = scamposts.list_posts(storage, "active")
    assert known["kind"] == "image" and known["sample"].startswith("[picture: scam.png]")
    message, deleted = post(3, "https://media.example/scam2.jpg")               # saved again as a JPEG
    assert asyncio.run(cog.check(message)) == "scampost" and deleted == [True] and asked[-1].endswith("scam2.jpg?width=96&height=96")
    message, deleted = post(3, "https://media.example/cat.png")
    assert asyncio.run(cog.check(message)) is None and deleted == []
    before = len(asked)
    message, deleted = post(3, "https://media.example/scam.png?ex=1", content_type="application/zip")
    assert asyncio.run(cog.check(message)) is None and len(asked) == before     # not a picture: nothing is fetched
