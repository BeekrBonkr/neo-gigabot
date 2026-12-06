"""The sexual content filter (owner decisions 2026-12-03): where adult content is
allowed, the decision from the models' scores, what happens after a refusal,
and the places that call it (image commands, music, automations)."""

from __future__ import annotations

import asyncio
import io
import logging
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from utils import bans, content_filter
from utils.content_filter import ContentRefused, Verdict, adult_domain, channel_allows_adult, judge

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def fresh_bans():
    bans.clear_cache()
    yield
    bans.clear_cache()


def test_adult_sites_are_found_by_host_and_lookalikes_are_not():
    assert adult_domain("see https://www.pornhub.com/view_video.php?x=1") == "pornhub.com"
    assert adult_domain("de.xhamster.com/videos/1") == "xhamster.com"
    assert adult_domain("HTTPS://ONLYFANS.COM/someone") == "onlyfans.com"
    assert adult_domain("https://notpornhub.com/x") is None
    assert adult_domain("https://pornhub.com.example.org/x") is None
    assert adult_domain("https://youtube.com/watch?v=1 and plain words") is None
    assert adult_domain("") is None


def test_where_adult_content_is_allowed():
    guild = NS(id=1)
    assert channel_allows_adult(None)  # the website, an automation: no channel
    assert channel_allows_adult(NS(guild=None, guild_id=None))  # a DM
    assert not channel_allows_adult(NS(guild=guild, is_nsfw=lambda: False))
    assert channel_allows_adult(NS(guild=guild, is_nsfw=lambda: True))
    assert channel_allows_adult(NS(guild=guild))  # a channel Discord sent no details of


def test_the_decision():
    # harmless
    assert not judge([0.01, 0.2], [], adult_allowed=False, classifier_on=True).refused
    # sexual, no faces: refused outside NSFW, allowed inside, and allowed where the server turned the classifier off
    assert judge([0.1, 0.9], [], adult_allowed=False, classifier_on=True).check == "classifier"
    assert not judge([0.9], [], adult_allowed=True, classifier_on=True).refused
    assert not judge([0.9], [30.0], adult_allowed=False, classifier_on=False).refused
    # sexual and a young face: refused everywhere, whatever the server chose
    young = judge([0.8], [34.0, 14.5], adult_allowed=True, classifier_on=False)
    assert young.refused and young.minor and young.age == 14.5 and not young.sure
    # very sure only when both models are
    assert judge([0.97], [9.0], adult_allowed=True, classifier_on=True).sure
    assert not judge([0.90], [9.0], adult_allowed=True, classifier_on=True).sure
    assert not judge([0.97], [13.0], adult_allowed=True, classifier_on=True).sure
    # a young face in a harmless picture is nothing
    assert not judge([0.1], [8.0], adult_allowed=False, classifier_on=True).refused


def _gif(frames: int) -> bytes:
    images = [Image.new("RGB", (32, 32), ((i * 67) % 256, (i * 131) % 256, (i * 29 + 90) % 256)) for i in range(frames)]
    out = io.BytesIO()
    images[0].save(out, "GIF", save_all=True, append_images=images[1:], duration=50)
    return out.getvalue()


def test_very_sure_needs_both_models_sure_about_the_same_frame(monkeypatch):
    from utils.content_filter import Face

    monkeypatch.setattr(content_filter, "models_ready", lambda: True)
    frames = [Image.new("RGB", (64, 64), (255, 0, 0)), Image.new("RGB", (64, 64), (0, 0, 255))]
    out = io.BytesIO()
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:], duration=100)

    def red(frame):
        return frame.convert("RGB").getpixel((1, 1))[0] > 128

    monkeypatch.setattr(content_filter, "nsfw_score", lambda frame: 0.97 if red(frame) else 0.72)
    monkeypatch.setattr(content_filter, "faces", lambda frame: [Face(0.99, 35.0, 100)] if red(frame) else [Face(0.99, 10.0, 100)])
    verdict = content_filter.check_picture(out.getvalue(), adult_allowed=True)
    assert verdict.refused and verdict.minor  # a borderline frame with a young face: refused, logged, alerted
    assert not verdict.sure  # ... but no frame is both very sexual and shows a very young face: no automatic ban


def test_very_sure_needs_a_clear_large_face(monkeypatch):
    from utils.content_filter import Face

    monkeypatch.setattr(content_filter, "models_ready", lambda: True)
    monkeypatch.setattr(content_filter, "nsfw_score", lambda frame: 0.99)
    for found, sure in (([Face(0.95, 9.0, 60)], True), ([Face(0.7, 9.0, 60)], False), ([Face(0.95, 9.0, 20)], False),
                        ([Face(0.7, 30.0, 60), Face(0.95, 9.0, 48)], True)):
        monkeypatch.setattr(content_filter, "faces", lambda frame, found=found: found)
        verdict = content_filter.check_picture(_png(), adult_allowed=True)
        assert verdict.minor and verdict.sure is sure, found


def _png() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (32, 32), "white").save(out, "PNG")
    return out.getvalue()


def test_frames_are_sampled_across_an_animation():
    assert len(content_filter.sample_frames(_png())) == 1
    assert len(content_filter.sample_frames(_gif(3))) == 3
    assert len(content_filter.sample_frames(_gif(40))) == 8


def test_any_frame_can_refuse_an_animation(monkeypatch):
    monkeypatch.setattr(content_filter, "models_ready", lambda: True)
    seen = []

    def score(frame):
        seen.append(frame)
        return 0.99 if len(seen) == 6 else 0.01  # one bad frame in the middle

    monkeypatch.setattr(content_filter, "nsfw_score", score)
    monkeypatch.setattr(content_filter, "faces", lambda frame: [])
    verdict = content_filter.check_picture(_gif(40), adult_allowed=False)
    assert verdict.refused and verdict.check == "classifier" and len(seen) == 8
    # without the models, pictures pass (an error is logged once)
    monkeypatch.setattr(content_filter, "models_ready", lambda: False)
    assert not content_filter.check_picture(_gif(4), adult_allowed=False).refused


@pytest.mark.real_models
@pytest.mark.skipif(not (content_filter.MODELS / "nsfw.onnx").is_file(), reason="models not downloaded (scripts/fetch_safety_models.py)")
def test_the_real_models_let_ordinary_pictures_through():
    for name in ("einstein.jpg", "drake.jpg", "bobross.png"):
        data = (ROOT / "assets" / "images" / name).read_bytes()
        verdict = content_filter.check_picture(data, adult_allowed=False)
        assert not verdict.refused and verdict.nsfw < 0.2, name


class Bot:
    def __init__(self, storage):
        self.storage_path = storage
        self.config = NS(owner_id=1)
        self.banned = []
        self.notified = []

    def get_cog(self, name):
        bot = self

        class FakeBans:
            def ban_and_enforce(self, kind, target, **kwargs):
                bot.banned.append((kind, target, kwargs))
                return {}

            async def notify_suspended(self, user):
                bot.notified.append(user.id)

        return FakeBans() if name == "Bans" else None


def test_after_a_refusal_it_is_logged_alerted_and_sure_hits_ban(storage, caplog):
    bot = Bot(storage)
    user = NS(id=5)
    caplog.set_level(logging.INFO)

    async def go():
        await content_filter.handle_refusal(bot, Verdict(True, "classifier", 0.9), guild_id=10, channel_id=20, user=user, command="deepfry")
        assert not bot.banned and not [r for r in caplog.records if r.levelno >= logging.ERROR]
        await content_filter.handle_refusal(bot, Verdict(True, "classifier", 0.9), guild_id=10, channel_id=20, user=user, command="deepfry")
        await content_filter.handle_refusal(bot, Verdict(True, "classifier", 0.9), guild_id=10, channel_id=20, user=user, command="deepfry")
        assert any(r.name == "content_filter.repeated" and r.levelno == logging.ERROR for r in caplog.records)  # three in a day
        await content_filter.handle_refusal(bot, Verdict(True, "minor", 0.85, 14.0), guild_id=10, channel_id=20, user=NS(id=6), command="caption")
        assert not bot.banned and any(r.name == "content_filter.minor" for r in caplog.records)
        await content_filter.handle_refusal(bot, Verdict(True, "minor", 0.98, 8.0, sure=True), guild_id=10, channel_id=20, user=NS(id=7), command="caption")
        assert bot.banned[0][:2] == ("user", 7) and bot.banned[0][2]["source"] == "content_filter"
        await content_filter.handle_refusal(bot, Verdict(True, "minor", 0.98, 8.0, sure=True), guild_id=10, channel_id=20, user=NS(id=1), command="caption")
        assert len(bot.banned) == 1  # never the owner
        await asyncio.sleep(0)
        assert bot.notified == [7]  # only the banned person is told

    asyncio.run(go())
    rows = content_filter.recent(storage)
    assert len(rows) == 6 and rows[1]["action"] == "banned" and rows[1]["age"] == 8.0
    assert set(rows[0]) == {"id", "ts", "guild_id", "channel_id", "user_id", "command", "check_name", "nsfw", "age", "sure", "action"}  # nothing of the picture


def test_image_commands_screen_their_pictures(storage, monkeypatch):
    from utils.imaging import ImageToolkit
    from utils.settings import update_guild_settings

    bot = Bot(storage)
    toolkit = ImageToolkit.__new__(ImageToolkit)
    toolkit.bot = bot

    async def run_cpu_bound(func, **kwargs):
        return func()

    toolkit.run_cpu_bound = run_cpu_bound
    calls = []

    def check(data, *, adult_allowed, classifier_on=True):
        calls.append((adult_allowed, classifier_on))
        return judge([0.9], [], adult_allowed=adult_allowed, classifier_on=classifier_on)

    monkeypatch.setattr(content_filter, "check_picture", check)
    monkeypatch.setattr(content_filter, "models_ready", lambda: True)
    plain = NS(id=20, guild=NS(id=10), is_nsfw=lambda: False)
    adult = NS(id=21, guild=NS(id=10), is_nsfw=lambda: True)

    def interaction(channel, guild_id=10):
        return NS(guild_id=guild_id, channel=channel, channel_id=getattr(channel, "id", None), user=NS(id=5), command=NS(qualified_name="deepfry"))

    async def go():
        with pytest.raises(ContentRefused, match="^This appears to be an NSFW image. I can only process that in a channel marked NSFW.$"):
            await toolkit.screen(interaction(plain), b"x")
        await toolkit.screen(interaction(adult), b"x")
        await toolkit.screen(interaction(None, guild_id=None), b"x")  # a DM
        update_guild_settings(storage, 10, {"content_filter_images": False})
        await toolkit.screen(interaction(plain), b"x")

    asyncio.run(go())
    assert calls == [(False, True), (True, True), (True, True), (False, False)]
    assert [r["check_name"] for r in content_filter.recent(storage)] == ["classifier"]


def test_age_restricted_music_needs_both_places_nsfw():
    from cogs.music import Music, Track

    track = Track.from_extracted_info({"title": "Song", "webpage_url": "https://youtube.com/watch?v=a", "age_limit": 18})
    assert track.adult and not Track.from_extracted_info({"title": "x", "webpage_url": "https://youtube.com/watch?v=b"}).adult
    plain_voice, adult_voice = NS(guild=NS(id=1), is_nsfw=lambda: False), NS(guild=NS(id=1), is_nsfw=lambda: True)
    assert Music.adult_refusal(track, plain_voice) == "`Song` is age-restricted. It only plays in a voice channel marked age-restricted."
    assert Music.adult_refusal(track, adult_voice) is None  # asked for from the website or an automation
    track.requested_in_nsfw = False
    assert "both the channel it was asked for in and the voice channel" in Music.adult_refusal(track, adult_voice)
    track.requested_in_nsfw = True
    assert Music.adult_refusal(track, adult_voice) is None
    harmless = Track(title="ok", webpage_url="https://youtube.com/watch?v=c", requested_in_nsfw=False)
    assert Music.adult_refusal(harmless, plain_voice) is None

    cog = Music.__new__(Music)
    asked = NS(channel=NS(guild=NS(id=1), is_nsfw=lambda: False))
    fresh = Track.from_extracted_info({"title": "Song", "webpage_url": "https://youtube.com/watch?v=a", "age_limit": 18})
    with pytest.raises(RuntimeError, match="age-restricted"):
        cog._note_where_asked(asked, [fresh], adult_voice)
    assert fresh.requested_in_nsfw is False


def test_a_saved_track_learns_it_is_age_restricted_when_its_link_is_fetched(monkeypatch):
    import cogs.music as music_module

    class FakeYDL:
        def __init__(self, options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def extract_info(self, url, download=False):
            return {"url": "https://cdn/x", "age_limit": 18}

    monkeypatch.setattr(music_module.yt_dlp, "YoutubeDL", FakeYDL)

    async def go():
        cog = music_module.Music.__new__(music_module.Music)
        cog._extraction_semaphore = asyncio.Semaphore(1)
        track = music_module.Track(title="Saved", webpage_url="https://youtube.com/watch?v=s")
        await cog.refresh_stream_url(track)
        assert track.adult

    asyncio.run(go())


def test_automations_dont_post_adult_links_outside_nsfw_channels():
    from cogs.automations import DiscordExecutor
    from utils.automations.engine import StepError

    import discord

    plain, adult = NS(guild=NS(id=1), is_nsfw=lambda: False), NS(guild=NS(id=1), is_nsfw=lambda: True)
    with pytest.raises(StepError, match="adult site"):
        DiscordExecutor._no_adult_links(plain, "check https://www.xvideos.com/video1")
    with pytest.raises(StepError):
        DiscordExecutor._no_adult_links(plain, None, discord.Embed(description="onlyfans.com/x"))
    DiscordExecutor._no_adult_links(adult, "https://www.xvideos.com/video1")
    DiscordExecutor._no_adult_links(plain, "https://youtube.com/watch?v=1")
    DiscordExecutor._no_adult_links(None, "https://www.xvideos.com/video1")  # a DM


def test_the_bridge_lists_refusals_without_the_material(storage):
    from aiohttp.test_utils import TestClient, TestServer

    from tests.test_automations_bridge import AUTH, world

    content_filter.record(storage, Verdict(True, "minor", 0.9, 14.0), guild_id=77, channel_id=10, user_id=5, command="deepfry")
    w = world(storage)

    async def go():
        async with TestClient(TestServer(w.cog.build_app())) as client:
            reply = await (await client.get("/v1/content-filter", headers=AUTH)).json()
            row = reply["refusals"][0]
            assert row["check_name"] == "minor" and row["guild_name"] == "Server" and row["user_id"] == "5" and "models_ready" in reply

    asyncio.run(go())


def test_the_owner_debug_report_shows_every_frame_and_each_place():
    from cogs.owner import Owner

    found = {"size": (64, 48), "total_frames": 20, "seconds": 0.5,
             "frames": [{"nsfw": 0.02, "faces": []}, {"nsfw": 0.97, "faces": [(0.9, 11.0), (0.8, 30.2)]}],
             "verdicts": {"normal": Verdict(True, "minor", 0.97, 11.0, sure=True),
                          "normal_classifier_off": Verdict(True, "minor", 0.97, 11.0, sure=True),
                          "nsfw": Verdict(False, "", 0.97, 11.0)}}
    text = Owner._safety_report(found)
    assert "64×48, 20 frames (2 checked)" in text and "`Frame 1` sexual **2.00%**" in text
    assert "**97.00%** ⚠️ · age 11.0 (90%), age 30.2 (80%)" in text and "auto-banned" in text
    assert "**Age-restricted channel, DM or user app:** ✅ allowed" in text


@pytest.mark.real_models
@pytest.mark.skipif(not (content_filter.MODELS / "nsfw.onnx").is_file(), reason="models not downloaded (scripts/fetch_safety_models.py)")
def test_inspect_picture_runs_the_real_models_on_a_harmless_gif():
    frames = [Image.new("RGB", (40, 40), color) for color in ("red", "blue", "green")]
    out = io.BytesIO()
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:])
    found = content_filter.inspect_picture(out.getvalue())
    assert found["total_frames"] == 3 and len(found["frames"]) == 3
    assert all(f["nsfw"] < content_filter.NSFW_THRESHOLD for f in found["frames"])
    assert not any(v.refused for v in found["verdicts"].values())


def test_a_minors_related_refusal_says_nothing_more():
    assert str(ContentRefused(verdict=Verdict(True, "minor", 0.9, 10.0))) == "I can't process that."
    assert str(ContentRefused(verdict=Verdict(True, "minor", 0.9, 10.0, sure=True))) == "I can't process that."
    assert str(ContentRefused()) == "I can't process that."
    assert "channel marked NSFW" in str(ContentRefused(verdict=Verdict(True, "classifier", 0.9)))


def test_automations_dont_dm_members_adult_links():
    """A DM an automation sends a member (on join, say) is the server's message,
    not the person's own DM: never treated as age-restricted (owner decision)."""
    from cogs.automations import DiscordExecutor
    from utils.automations.engine import StepError

    member = NS(id=5, bot=False, guild=NS(id=10), display_name="New member")  # where reply="dm" sends
    with pytest.raises(StepError):
        DiscordExecutor._no_adult_links(member, "welcome! https://pornhub.com/x")
    DiscordExecutor._no_adult_links(member, "welcome! https://youtube.com/watch?v=1")


def test_the_dm_member_block_refuses_adult_links():
    from cogs.automations import DiscordExecutor
    from utils.automations.engine import StepError

    sent = []

    async def send(**parts):
        sent.append(parts)

    member = NS(id=5, bot=False, guild=NS(id=10), display_name="New member", send=send)
    executor = DiscordExecutor.__new__(DiscordExecutor)
    event = NS(objects={"guild": NS(id=10), "member": member})
    step = {"type": "dm_member", "options": {"content": "hi https://www.xvideos.com/video1"}}
    with pytest.raises(StepError, match="adult site"):
        asyncio.run(executor.perform(step, event, {"name": "Welcome"}, lambda value: value))
    assert sent == []


def test_profile_pictures_get_only_the_minors_check(storage, monkeypatch):
    from utils.imaging import ImageToolkit

    toolkit = ImageToolkit.__new__(ImageToolkit)
    toolkit.bot = Bot(storage)

    async def run_cpu_bound(func, **kwargs):
        return func()

    toolkit.run_cpu_bound = run_cpu_bound
    ages = []
    monkeypatch.setattr(content_filter, "check_picture", lambda data, *, adult_allowed, classifier_on=True: judge(
        [0.9], ages, adult_allowed=adult_allowed, classifier_on=classifier_on))
    monkeypatch.setattr(content_filter, "models_ready", lambda: True)
    plain = NS(id=20, guild=NS(id=10), is_nsfw=lambda: False)
    inter = NS(guild_id=10, channel=plain, channel_id=20, user=NS(id=5), command=NS(qualified_name="image text quote"))

    async def go():
        await toolkit.screen(inter, b"x", avatar=True)  # an adult-looking avatar outside NSFW passes
        with pytest.raises(ContentRefused):
            await toolkit.screen(inter, b"x")  # the same picture as an upload does not
        ages.append(12.0)
        with pytest.raises(ContentRefused):
            await toolkit.screen(inter, b"x", avatar=True)  # minors-related is refused for avatars too

    asyncio.run(go())
