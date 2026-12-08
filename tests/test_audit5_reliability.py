"""Audit 5 (2026-12-08), reliability and content: rate limits, ticket renames,
background loops, restore caches, usage counts, the GIF quota, /snipe's audit
log reads and what the content filter holds in memory.

A test marked xfail(strict) shows a finding (REL-n, FUN-n in the audit report);
the others confirm behavior the audit relied on.
"""

from __future__ import annotations

import asyncio
import io
import sqlite3
from types import SimpleNamespace as NS

import discord
import pytest
from discord import http
from PIL import Image

from utils import bans, content_filter, discord_patches, forms, usage_counts
from utils.db import backup_database, connect, restore_database
from utils.storage import clear_caches
from utils.ticket_names import Renamer

GUILD = 4242


# ---------- discord.py rate limit patch (utils/discord_patches.py) ----------

class _Response:
    def __init__(self, remaining: int, reset_after: float, limit: int = 5) -> None:
        self.headers = {"X-Ratelimit-Limit": str(limit), "X-Ratelimit-Remaining": str(remaining), "X-Ratelimit-Reset-After": str(reset_after)}


async def _one_request(bucket: http.Ratelimit, remaining_after: int, reset_after: float) -> None:
    """One request through the bucket the way HTTPClient.request does it: acquire, read the headers, release."""
    async with bucket:
        bucket.update(_Response(remaining_after, reset_after))


def test_the_patch_puts_the_timeout_back_after_every_request():
    async def run():
        discord_patches.apply()
        bucket = http.Ratelimit(30.0)
        await _one_request(bucket, 3, 50000)
        await _one_request(bucket, 2, 50000)  # discord.py 2.7 alone refuses this one without asking Discord
        return bucket

    bucket = asyncio.run(run())
    assert bucket._max_ratelimit_timeout == 30.0 and bucket.remaining == 2


def test_applying_the_patch_twice_wraps_acquire_once():
    discord_patches.apply()
    first = http.Ratelimit.acquire
    discord_patches.apply()
    assert http.Ratelimit.acquire is first


@pytest.mark.xfail(strict=True, reason="REL-2: once a long-window bucket is used up, discord.py forgets it, so every further "
                                       "request is a real 429 at Discord (counted toward the invalid-request limit)")
def test_REL_2_a_used_up_long_bucket_is_refused_without_asking_discord_again():
    async def run():
        discord_patches.apply()
        bucket = http.Ratelimit(30.0)
        await _one_request(bucket, 1, 40000)
        await _one_request(bucket, 0, 40000)  # Discord: none left for 11 hours
        with pytest.raises(discord.RateLimited):
            await asyncio.wait_for(bucket.acquire(), timeout=1)  # should be refused locally

    asyncio.run(run())


# ---------- ticket renames (utils/ticket_names.py) ----------

class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


def _room(name: str = "🔴-ticket-1", fail: list | None = None):
    room = NS(id=55, name=name, edits=[])

    async def edit(name, reason=None):
        if fail:
            raise fail.pop(0)
        room.edits.append(name)
        room.name = name

    room.edit = edit
    return room


def _not_found() -> discord.NotFound:
    return discord.NotFound(NS(status=404, reason="Not Found"), {"message": "Unknown Channel", "code": 10003})


def test_a_deleted_ticket_channel_leaves_nothing_behind_in_the_renamer():
    async def run():
        clock = Clock()
        renamer = Renamer(lambda channel_id: forms.SOLVED, clock=clock, sleep=clock.sleep)
        renamer.request(_room(fail=[_not_found()]))
        await renamer.settle()
        clock.now += 601
        renamer.prune()
        return renamer

    renamer = asyncio.run(run())
    assert not renamer.tasks and not renamer.channels and not renamer.renames


def test_forgetting_a_ticket_cancels_a_rename_that_is_waiting_for_a_slot():
    async def run():
        clock = Clock()
        state = [forms.WAITING_ON_THEM]
        renamer = Renamer(lambda channel_id: state[0], clock=clock, sleep=lambda seconds: asyncio.sleep(3600))
        room = _room()
        for wanted in (forms.WAITING_ON_THEM, forms.WAITING_ON_STAFF, forms.SOLVED):
            state[0] = wanted
            renamer.request(room)
            await asyncio.sleep(0.01)
        assert len(room.edits) == 2 and 55 in renamer.tasks  # the third waits for the window
        task = renamer.tasks[55]
        renamer.forget(55)
        await asyncio.gather(task, return_exceptions=True)
        return renamer, task

    renamer, task = asyncio.run(run())
    assert task.cancelled() and not renamer.tasks and not renamer.channels and not renamer.renames


@pytest.mark.xfail(strict=True, reason="REL-1: discord.RateLimited is not an HTTPException, so a rename Discord refuses for ten minutes "
                                       "(after a restart, or when someone else renamed the channel) kills the task and the name stays wrong")
def test_REL_1_a_rename_discord_refuses_for_ten_minutes_is_tried_again():
    async def run():
        clock = Clock()
        renamer = Renamer(lambda channel_id: forms.SOLVED, clock=clock, sleep=clock.sleep)
        room = _room(fail=[discord.RateLimited(598.0)])  # what channel.edit raises with max_ratelimit_timeout=30
        renamer.request(room)
        task = renamer.tasks[55]
        await renamer.settle()
        return room, task

    room, task = asyncio.run(run())
    assert task.exception() is None
    assert room.name == "✅-ticket-1"


# ---------- /owner restore and the caches (utils/storage.py clear_caches) ----------

@pytest.mark.xfail(strict=True, reason="REL-3: clear_caches() leaves utils/bans.py's cache (and the tier boosts) as they were before the restore")
def test_REL_3_a_restored_snapshot_brings_its_bans_back_without_a_restart(storage):
    bans.clear_cache()
    try:
        bans.ban(storage, "user", 123456789012345678, reason="abuse")
        snapshot = backup_database(storage)
        bans.lift(storage, "user", 123456789012345678)
        assert bans.user_ban(storage, 123456789012345678) is None
        restore_database(storage, snapshot.name)
        clear_caches()  # what /owner restore does next
        with connect(storage) as connection:
            assert connection.execute("SELECT COUNT(*) FROM bot_bans").fetchone()[0] == 1  # the ban is back on disk
        assert bans.user_ban(storage, 123456789012345678) is not None
    finally:
        bans.clear_cache()


# ---------- background loops ----------

@pytest.mark.xfail(strict=True, reason="REL-4: only the fetch is guarded; an error while storing the entitlements leaves poll(), and "
                                       "discord.py stops a tasks.loop for good on such an error")
def test_REL_4_the_entitlement_poll_survives_a_database_error(storage, monkeypatch):
    from cogs import premium
    from utils import entitlements

    cog = premium.Premium(NS(storage_path=storage, application_id=1, http_session=None))

    async def fetch_active():
        return []

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cog, "fetch_active", fetch_active)
    monkeypatch.setattr(entitlements, "sync", locked)
    asyncio.run(cog.poll.coro(cog))  # must not raise: a raise here ends the loop until the next restart


@pytest.mark.xfail(strict=True, reason="REL-4: the vote reminder loop guards reading who is due, not the work per person")
def test_REL_4_the_vote_reminder_loop_survives_a_database_error(storage, monkeypatch):
    from cogs import voting
    from utils import votes

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(votes, "reminders_due", lambda path: [{"user_id": 5, "sites": ["topgg"]}])
    monkeypatch.setattr(votes, "vote_server", locked)
    bot = NS(storage_path=storage, get_user=lambda user_id: NS(id=user_id), embeds=NS(info_embed=lambda *a, **k: None))
    cog = voting.Voting(bot)
    asyncio.run(cog.reminders.coro(cog))


# ---------- usage counters (utils/usage_counts.py) ----------

def _usage_rows(storage) -> list[tuple]:
    usage_counts.ensure_table(storage)
    with connect(storage) as connection:
        return [tuple(row) for row in connection.execute("SELECT guild_id, module, event, n FROM usage_counts ORDER BY module")]


def test_usage_counts_are_written_by_flush_and_kept_when_the_write_fails(storage, monkeypatch):
    usage_counts.flush()  # start from nothing pending
    monkeypatch.setattr(usage_counts, "_last_flush", usage_counts.time.monotonic())
    usage_counts.bump(storage, GUILD, "welcome", "posted")
    usage_counts.bump(storage, GUILD, "welcome", "posted")
    assert _usage_rows(storage) == []  # only in memory so far
    real_connect = usage_counts.connect

    def broken(path):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(usage_counts, "connect", broken)
    assert usage_counts.flush(storage) == 0
    monkeypatch.setattr(usage_counts, "connect", real_connect)
    assert usage_counts.flush(storage) == 1
    assert _usage_rows(storage) == [(GUILD, "welcome", "posted", 2)]


@pytest.mark.xfail(strict=True, reason="REL-6: counters are only written when a later event arrives a minute or more after the last write, "
                                       "or by close(), which a SIGTERM (systemctl restart) never runs")
def test_REL_6_a_count_reaches_the_database_without_waiting_for_another_event(storage, monkeypatch):
    usage_counts.flush()
    import time as real_time

    clock = [real_time.monotonic()]
    monkeypatch.setattr(usage_counts, "time", NS(monotonic=lambda: clock[0], time=real_time.time))  # the module's clock only
    monkeypatch.setattr(usage_counts, "_last_flush", clock[0])
    try:
        usage_counts.bump(storage, GUILD, "tickets", "opened")
        clock[0] += 3600  # a quiet hour: nothing else happens

        async def idle():
            await asyncio.sleep(0.05)

        asyncio.run(idle())
        assert _usage_rows(storage) == [(GUILD, "tickets", "opened", 1)]
    finally:
        usage_counts.flush()


# ---------- error alerts (utils/error_alerts.py) ----------

def test_a_loop_that_dies_and_a_task_nobody_awaited_both_reach_the_alert_handler():
    """discord.ext.tasks and asyncio log these at ERROR on loggers that reach the root, where the handler sits."""
    import logging

    from utils.error_alerts import ErrorAlerts

    handler = ErrorAlerts()
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        try:
            raise sqlite3.OperationalError("database is locked")
        except sqlite3.OperationalError as exc:
            logging.getLogger("discord.ext.tasks").error("Unhandled exception in internal background task %r.", "poll", exc_info=exc)
        logging.getLogger("asyncio").error("Task exception was never retrieved")
    finally:
        root.removeHandler(handler)
    kinds = {entry["kind"] for entry in handler.take()}
    assert "discord.ext.tasks: OperationalError" in kinds and any(kind.startswith("asyncio: Task exception") for kind in kinds)


def test_a_warning_never_becomes_an_alert():
    """Why REL-5 matters: the failed entitlement poll is logged at WARNING."""
    import logging

    from utils.error_alerts import ErrorAlerts

    handler = ErrorAlerts()
    logger = logging.getLogger("test_audit5.premium")
    logger.handlers, logger.propagate = [handler], False
    logger.warning("Could not read the entitlements: %s", "Discord answered 401")
    assert handler.take() == []


# ---------- content: GIPHY quota (/gif, /cute, /beans) ----------

class _GiphyAnswer:
    def __init__(self, status: int, payload) -> None:
        self.status, self._payload = status, payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self._payload


def _gif_cog(status: int, payload):
    from cogs.fun import Fun
    from utils.embeds import EmbedManager

    calls, sent = [], []

    class Session:
        def get(self, url, headers=None, timeout=None):
            calls.append(url)
            return _GiphyAnswer(status, payload)

    async def allowed(interaction, name):
        return True

    bot = NS(storage_path=None, ensure_command_allowed=allowed, http_session=Session(), config=NS(giphy_api_key="k"))
    bot.embeds = EmbedManager(None)

    class Response:
        def is_done(self):
            return True

        async def defer(self, **kwargs):
            pass

    class Followup:
        async def send(self, **kwargs):
            sent.append(kwargs)

    interaction = NS(user=NS(id=1, mention="<@1>"), guild_id=GUILD, guild=None, response=Response(), followup=Followup())
    return Fun(bot), interaction, calls, sent


GIF = {"data": [{"images": {"original": {"url": "https://media.giphy.com/media/abc123/giphy.gif"}}}]}


def test_a_gif_search_embeds_the_giphy_link_and_never_pings():
    cog, interaction, calls, sent = _gif_cog(200, GIF)
    asyncio.run(cog._send_giphy_result(interaction, "@everyone cats", title="GIF: @everyone cats"))
    assert len(calls) == 1 and "rating=pg-13" in calls[0] and "%40everyone" in calls[0]
    assert sent[0]["embed"].image.url.startswith("https://media.giphy.com/") and "content" not in sent[0]


@pytest.mark.xfail(strict=True, reason="FUN-1: every /cute and /beans spends one of the key's 100 calls an hour on the same fixed search; nothing is cached")
def test_FUN_1_the_fixed_cute_search_is_asked_of_giphy_once_not_every_time():
    from cogs.fun import CUTE_GIF_QUERY

    cog, interaction, calls, sent = _gif_cog(200, GIF)
    for _ in range(5):
        asyncio.run(cog._send_giphy_result(interaction, CUTE_GIF_QUERY, title="Something Cute"))
    assert len(sent) == 5 and len(calls) == 1


@pytest.mark.xfail(strict=True, reason="FUN-1: with the hourly quota used up (HTTP 429) people are told there are no results for their search")
def test_FUN_1_a_used_up_giphy_quota_is_not_reported_as_no_results():
    cog, interaction, calls, sent = _gif_cog(429, {"message": "API rate limit exceeded"})
    asyncio.run(cog._send_giphy_result(interaction, "cats", title="GIF: cats"))
    assert sent[0]["embed"].title != "No Results"


# ---------- content: action commands ----------

def test_an_action_command_names_its_target_inside_the_embed_only():
    """Mentions in an embed's description ping nobody, and the option only takes a user."""
    from cogs.fun import Fun, HUG_MESSAGES
    from utils.embeds import EmbedManager

    sent = []

    class Response:
        def is_done(self):
            return False

        async def send_message(self, *args, **kwargs):
            sent.append((args, kwargs))

    async def allowed(interaction, name):
        return True

    bot = NS(storage_path=None, ensure_command_allowed=allowed)
    bot.embeds = EmbedManager(None)
    interaction = NS(user=NS(id=1, mention="<@1>"), guild_id=GUILD, guild=None, response=Response())
    asyncio.run(Fun(bot)._send_action_response(interaction, "hug", NS(id=2, mention="<@2>"), HUG_MESSAGES, "Hug"))
    args, kwargs = sent[0]
    assert not args and not kwargs.get("content") and "<@2>" in kwargs["embed"].description
    for name in ("hug", "kiss", "slap", "wave", "marry"):
        command = getattr(Fun, name)
        assert [param.type for param in command.parameters] == [discord.AppCommandOptionType.user]


def test_the_action_library_holds_only_giphy_ids_with_nothing_shared_between_actions():
    import json
    import re

    from utils import action_gifs

    raw = json.loads(action_gifs.LIBRARY_FILE.read_text(encoding="utf-8"))
    seen: dict[str, str] = {}
    for action, gifs in raw.items():
        if action.startswith("_"):
            continue
        assert len(gifs) >= action_gifs.RECENT + 1, action
        for gif in gifs:
            assert set(gif) == {"id", "theme", "title", "from"} and gif["from"] in ("owner", "search"), (action, gif)
            assert re.fullmatch(r"[A-Za-z0-9]{6,40}", gif["id"]), (action, gif)  # an id, never a link: the host is always media.giphy.com
            assert gif["id"] not in seen, (action, seen.get(gif["id"]), gif)
            seen[gif["id"]] = action
            assert action_gifs.url_of(gif) == f"https://media.giphy.com/media/{gif['id']}/giphy.gif"


# ---------- content: /snipe reads the audit log ----------

@pytest.mark.xfail(strict=True, reason="FUN-3: every deleted message costs its own audit log request (after a one second wait), so a "
                                       "burst of deletions becomes as many requests")
def test_FUN_3_a_burst_of_deletions_reads_the_audit_log_a_few_times_not_once_each(storage, monkeypatch):
    from cogs import fun as fun_mod

    monkeypatch.setattr(fun_mod, "SNIPE_AUDIT_LOG_WAIT_SECONDS", 0)
    reads = []

    def audit_logs(limit, action):
        reads.append(1)

        async def gen():
            return
            yield

        return gen()

    guild = NS(id=GUILD, me=NS(guild_permissions=NS(view_audit_log=True)), audit_logs=audit_logs)
    cog = fun_mod.Fun(NS(storage_path=storage, http=None))

    def message(message_id):
        author = NS(id=11, bot=False, display_avatar=NS(url="https://cdn.discordapp.com/a.png"))
        return NS(id=message_id, author=author, guild=guild, channel=NS(id=7), content="x", attachments=[])

    async def burst():
        await asyncio.gather(*(cog.on_message_delete(message(i)) for i in range(30)))

    asyncio.run(burst())
    assert len(reads) <= 5


# ---------- content: what the content filter holds while it looks at a picture ----------

def _gif(size: tuple[int, int], frames: int) -> bytes:
    out = io.BytesIO()
    pictures = [Image.new("RGB", size, (index * 5, 255 - index * 5, 90)) for index in range(frames)]  # each frame its own color
    pictures[0].save(out, "GIF", save_all=True, append_images=pictures[1:], duration=50, loop=0)
    return out.getvalue()


def test_the_content_filter_samples_at_most_eight_frames_spread_over_an_animation():
    frames = content_filter.sample_frames(_gif((40, 30), 50))
    assert len(frames) == content_filter.MAX_FRAMES == 8 and all(frame.mode == "RGB" for frame in frames)


@pytest.mark.xfail(strict=True, reason="FUN-2: the frames the models look at (224 and 300 pixels square) are kept at full size, so a 40 megapixel "
                                       "GIF of a few hundred kilobytes holds about 1 GB while it is checked, outside MAX_TOTAL_PIXELS")
def test_FUN_2_the_content_filter_does_not_hold_full_size_frames():
    from utils import imaging

    data = _gif((1600, 1200), 10)
    assert len(data) < 200_000  # tiny on disk
    frames = content_filter.sample_frames(data)
    assert len(frames) == content_filter.MAX_FRAMES
    held = sum(frame.width * frame.height for frame in frames)
    # scaled to the largest picture the bot opens, the same frames must still fit the budget every other path keeps to
    worst = held * imaging.MAX_INPUT_PIXELS / (1600 * 1200)
    assert worst <= imaging.MAX_TOTAL_PIXELS
