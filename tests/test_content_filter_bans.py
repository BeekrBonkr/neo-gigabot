"""The content filter's automatic ban falls only on a person whose own picture it
was (their upload or their own message). Someone else's picture is refused,
logged and alerted with both ids, and nobody is banned."""

from __future__ import annotations

import asyncio
import io
import logging
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from utils import bans, content_filter
from utils.content_filter import ContentRefused, Verdict

INVOKER = 222222222222222222
POSTER = 333333333333333333


@pytest.fixture(autouse=True)
def fresh_bans():
    bans.clear_cache()
    yield
    bans.clear_cache()


class FakeBot:
    def __init__(self, storage):
        self.storage_path = storage
        self.config = NS(owner_id=1)
        self.banned = []

    def get_cog(self, name):
        bot = self

        class FakeBans:
            def ban_and_enforce(self, kind, target, **kwargs):
                bot.banned.append((kind, target))
                return {}

            async def notify_suspended(self, user):
                return True

        return FakeBans() if name == "Bans" else None


def _png(color=(10, 20, 30)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(out, "PNG")
    return out.getvalue()


def _toolkit(bot):
    from utils.imaging import ImageToolkit

    toolkit = ImageToolkit.__new__(ImageToolkit)
    toolkit.bot = bot

    async def run_cpu_bound(func, **kwargs):
        return func()

    toolkit.run_cpu_bound = run_cpu_bound
    toolkit.claim_user_job = lambda interaction: None
    toolkit.sources = {}  # no picture picked with the Select Image menu
    return toolkit


def _attachment():
    attachment = NS(content_type="image/png", filename="a.png", size=100, url="https://cdn.example/a.png")

    async def read():
        return _png()

    attachment.read = read
    return attachment


def _sure(monkeypatch):
    monkeypatch.setattr(content_filter, "models_ready", lambda: True)
    monkeypatch.setattr(content_filter, "check_picture", lambda data, **kw: Verdict(True, "minor", 0.99, 8.0, sure=True))


def _interaction(poster_id):
    posted = NS(author=NS(id=poster_id), attachments=[_attachment()], embeds=[], id=9)

    async def history(limit=50):
        yield posted

    channel = NS(id=7, guild=None, guild_id=None, history=history)  # a group DM: no server checks in the way
    return NS(guild_id=None, guild=None, channel=channel, channel_id=7, user=NS(id=INVOKER), command=NS(qualified_name="deepfry"))


def test_a_sure_hit_on_someone_elses_picture_does_not_ban_the_person_who_ran_the_command(storage, monkeypatch, caplog):
    bot = FakeBot(storage)
    toolkit = _toolkit(bot)
    _sure(monkeypatch)

    async def go():
        with pytest.raises(ContentRefused):
            await toolkit.get_source_image(_interaction(POSTER))  # no attachment: takes the last picture in the channel

    asyncio.run(go())
    assert bot.banned == []
    rows = content_filter.recent(storage)
    assert {row["user_id"] for row in rows} == {INVOKER, POSTER} and all(row["action"] == "refused" for row in rows)
    alert = next(r for r in caplog.records if r.name == "content_filter.minor" and r.levelno == logging.ERROR)
    assert str(INVOKER) in alert.getMessage() and str(POSTER) in alert.getMessage() and "nobody was auto-banned" in alert.getMessage()


def test_a_sure_hit_on_the_persons_own_message_or_upload_still_bans(storage, monkeypatch):
    bot = FakeBot(storage)
    toolkit = _toolkit(bot)
    _sure(monkeypatch)
    interaction = _interaction(INVOKER)

    async def go():
        with pytest.raises(ContentRefused):
            await toolkit.get_source_image(interaction)  # the last picture is their own message
        with pytest.raises(ContentRefused):
            await toolkit.get_source_image(interaction, _attachment())  # their own upload

    asyncio.run(go())
    assert bot.banned == [("user", INVOKER), ("user", INVOKER)]


def test_a_picture_with_no_known_poster_never_bans(storage, monkeypatch):
    bot = FakeBot(storage)
    toolkit = _toolkit(bot)
    _sure(monkeypatch)

    async def go():
        with pytest.raises(ContentRefused):
            await toolkit.screen(_interaction(POSTER), _png())  # an avatar, say: no source given

    asyncio.run(go())
    assert bot.banned == [] and content_filter.recent(storage)[0]["command"] == "deepfry (not their own picture)"


# ---------- pictures that aren't the person's own upload: screened, refuse-only ----------

def _harness(storage, monkeypatch):
    from tests.test_image_commands import Harness

    harness = Harness()
    fake = FakeBot(storage)
    harness.bot.storage_path, harness.bot.config, harness.bot.get_cog = storage, fake.config, fake.get_cog
    _sure(monkeypatch)
    harness.interaction = NS(guild=None, guild_id=None, user=NS(id=INVOKER), channel=None, command=NS(qualified_name="quote"))
    return harness, fake


def test_quote_avatars_and_emoji_are_screened_but_never_ban(storage, monkeypatch):
    from tests.test_image_commands import FakeAvatar, images_cog

    harness, fake = _harness(storage, monkeypatch)
    cog = images_cog(harness)
    message = NS(content="hello", guild=None, author=NS(id=POSTER, display_name="Ana", display_avatar=FakeAvatar()))
    with pytest.raises(ContentRefused):
        asyncio.run(cog.build_quote_image(message, "portrait", harness.interaction))
    assert fake.banned == [] and content_filter.recent(storage)[0]["user_id"] == INVOKER


def test_rtx_avatars_are_screened_but_never_ban(storage, monkeypatch):
    from cogs.image_memes import ImageMemes
    from tests.test_image_commands import FakeAvatar

    harness, fake = _harness(storage, monkeypatch)
    harness.interaction.command = NS(qualified_name="memegen rtx")
    avatar = NS(id=POSTER, display_avatar=FakeAvatar(), display_name="Ana")
    assert harness.run(ImageMemes, "rtx", off_user=avatar, on_user=avatar) is None
    assert harness.errors[-1][1] == content_filter.REFUSAL and fake.banned == []
