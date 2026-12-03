"""Audit 2 (2026-12-03), reliability, data and backups: settings.db concurrency,
startup robustness, backups and restore, command log integrity, background
work and in-memory growth. Tests marked xfail(strict) demonstrate a finding
and pass once it is fixed."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from aiohttp.test_utils import TestClient, TestServer
from discord.ui.view import ViewStore

from cogs.panel_bridge import PanelBridge
from modfakes import Member
from utils import db as db_module
from utils import forms
from utils import newsletter as newsletter_store
from utils import newsletter_sender as sender_module
from utils import settings as settings_module
from utils.command_log import format_entry, parse_entry, record_command, log_path_for_date
from utils.newsletter_sender import NewsletterSender, NewsletterView
from utils.settings import clear_settings_caches, get_guild_settings, update_guild_settings
from utils.storage import ensure_storage_layout
from utils.ticket_names import Renamer

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
GUILD = 4242


# ---------- settings.db: startup robustness ----------

def _corrupt_row(storage: Path, guild_id: int) -> None:
    connection = sqlite3.connect(storage / "settings.db")
    connection.execute("INSERT OR REPLACE INTO guild_settings (guild_id, data) VALUES (?, ?)", (guild_id, "{not json"))
    connection.commit()
    connection.close()


def test_storage_layout_starts_cleanly_and_brings_old_rows_up_to_date(storage):
    ensure_storage_layout(storage)
    connection = sqlite3.connect(storage / "settings.db")
    connection.execute("INSERT INTO guild_settings (guild_id, data) VALUES (?, ?)", (7, '{"listen_to_bots": true}'))
    connection.commit()
    connection.close()
    ensure_storage_layout(storage)  # a second boot
    clear_settings_caches()
    loaded = get_guild_settings(storage, 7)
    assert loaded["listen_to_bots"] is True and "blocked_commands" in loaded
    tables = {row[0] for row in sqlite3.connect(storage / "settings.db").execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"guild_settings", "playlists", "warnings", "reaction_roles", "tempbans", "starboard_posts"} <= tables


@pytest.mark.xfail(strict=True, reason="F-33/REL: one corrupt guild_settings row stops the bot from starting (setup_hook)")
def test_one_corrupt_settings_row_does_not_stop_startup(storage):
    ensure_storage_layout(storage)
    update_guild_settings(storage, 1, {"listen_to_bots": True})
    _corrupt_row(storage, 2)
    clear_settings_caches()
    ensure_storage_layout(storage)  # what setup_hook runs first; raises JSONDecodeError today
    assert get_guild_settings(storage, 1)["listen_to_bots"] is True


# ---------- settings.db: lost updates ----------

@pytest.mark.xfail(strict=True, reason="REL-1: a panel settings save writes back a stale full blob and reverts a change made in Discord meanwhile")
def test_a_panel_save_does_not_revert_a_change_made_in_discord_meanwhile(storage):
    update_guild_settings(storage, GUILD, {})
    bot = NS(storage_path=storage, guilds=[], voice_clients=[], get_guild=lambda _id: None)
    cog = PanelBridge(bot)
    cog._token = TOKEN

    async def run():
        async with TestClient(TestServer(cog.build_app())) as client:
            # the admin opens the settings page: the form carries every value as it is now
            page = (await (await client.get(f"/v1/guilds/{GUILD}/settings", headers=AUTH)).json())["settings"]
            # meanwhile a moderator changes something from Discord (/settings, a module command, ...)
            update_guild_settings(storage, GUILD, {"warn_threshold": 3})
            # the admin saves one unrelated field; the form posts all its (now stale) values
            page["music_default_volume"] = 80
            response = await client.put(f"/v1/guilds/{GUILD}/settings", headers=AUTH, json={"settings": page})
            assert response.status == 200

    asyncio.run(run())
    saved = get_guild_settings(storage, GUILD)
    assert saved["music_default_volume"] == 80
    assert saved["warn_threshold"] == 3  # reverted to 0 today


@pytest.mark.xfail(strict=True, reason="REL-6: update_guild_settings is an unlocked read-modify-write; concurrent callers lose updates")
def test_concurrent_updates_from_two_threads_both_land(storage, monkeypatch):
    update_guild_settings(storage, GUILD, {})
    barrier = threading.Barrier(2, timeout=5)
    original = settings_module.apply_patch

    def apply_patch_after_both_have_read(current, patch):
        barrier.wait()  # both callers have read the blob before either writes it
        return original(current, patch)

    monkeypatch.setattr(settings_module, "apply_patch", apply_patch_after_both_have_read)
    errors: list[BaseException] = []

    def worker(patch):
        try:
            update_guild_settings(storage, GUILD, patch)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(p,)) for p in ({"music_default_volume": 80}, {"warn_threshold": 3})]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    clear_settings_caches()
    saved = get_guild_settings(storage, GUILD)
    assert saved["music_default_volume"] == 80 and saved["warn_threshold"] == 3


# ---------- backups and restore ----------

def _restore(snapshot: Path, storage: Path) -> None:
    """Copy a snapshot back over settings.db with SQLite's backup API (the safe way)."""
    source = sqlite3.connect(snapshot)
    dest = sqlite3.connect(storage / "settings.db")
    source.backup(dest)
    source.close()
    dest.close()


def test_backup_then_restore_into_a_fresh_install_round_trips(storage, tmp_path):
    update_guild_settings(storage, GUILD, {"warn_threshold": 3, "bot_channels": [111]})
    snapshot = db_module.backup_database(storage)
    assert snapshot.parent == storage / "backups" and oct(snapshot.stat().st_mode & 0o777) == "0o600"
    update_guild_settings(storage, GUILD, {"warn_threshold": 9})

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    ensure_storage_layout(fresh)
    _restore(snapshot, fresh)
    clear_settings_caches()
    restored = get_guild_settings(fresh, GUILD)
    assert restored["warn_threshold"] == 3 and restored["bot_channels"] == [111]


@pytest.mark.xfail(strict=True, reason="REL-3: a restore while the bot runs is invisible to it and is undone by its cache on the next save")
def test_a_restore_while_running_is_what_the_bot_then_uses(storage):
    update_guild_settings(storage, GUILD, {"warn_threshold": 3})
    snapshot = db_module.backup_database(storage)
    update_guild_settings(storage, GUILD, {"warn_threshold": 9, "bot_channels": [222]})
    _restore(snapshot, storage)  # no restore command exists: done by hand while the bot is up
    update_guild_settings(storage, GUILD, {"music_default_volume": 70})  # any later save in that server
    clear_settings_caches()
    after = get_guild_settings(storage, GUILD)
    assert after["warn_threshold"] == 3 and after["bot_channels"] == []


# ---------- command log ----------

def _interaction(**options):
    user = Member(10, "robin", [])
    return NS(guild=None, context=NS(private_channel=False), user=user, channel=None, channel_id=None, namespace=NS(**options))


def test_record_command_appends_one_parsable_line_per_command(storage):
    async def run():
        await record_command(storage, _interaction(text="hello"), NS(qualified_name="say"), status="OK")
        await record_command(storage, _interaction(), NS(qualified_name="ping"), status="ERROR", error="ValueError")

    asyncio.run(run())
    from discord.utils import utcnow
    lines = log_path_for_date(storage, utcnow().date()).read_text(encoding="utf-8").splitlines()
    entries = [parse_entry(line) for line in lines]
    assert [e["command"] for e in entries] == ["/say", "/ping"]
    assert entries[0]["options"] == "[text=hello]" and entries[1]["status"] == "ERROR" and entries[1]["guild"] == "DM"


@pytest.mark.xfail(strict=True, reason="F-35/REL: a typed option with a newline writes a forged command log entry")
def test_a_typed_newline_cannot_forge_a_second_log_entry():
    forged = "hi\n2026-12-03 00:00:00 UTC | guild=Big Server (1) channel=#mods (2) | user=owner (1) | command=/ban | status=ERROR | error=Forged"
    line = format_entry(_interaction(text=forged), NS(qualified_name="say"))
    parsed = [entry for entry in (parse_entry(part) for part in line.splitlines()) if entry is not None]
    assert len(parsed) == 1 and parsed[0]["command"] == "/say"


# ---------- background work ----------

@pytest.mark.xfail(strict=True, reason="REL-4: one failing resumed wait drops every other wait taken in the same batch")
def test_one_failing_wait_does_not_lose_the_others(storage):
    from cogs.automations import Automations, build_event
    from test_automations_discord import setup_server
    from utils.automations import store

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    for name in ("First", "Second"):
        store.save(storage, guild.id, name, {"trigger": {"type": "member_join"}, "steps": [
            {"type": "wait", "options": {"seconds": 3600}},
            {"type": "send_message", "options": {"channel": "70", "content": name}}]}, mod.id)
    asyncio.run(cog.engine.process(build_event("member_join", guild, member=sam)))
    real_resume, calls = cog.engine.resume, []

    async def resume(automation, event, steps):
        calls.append(automation["name"])
        if len(calls) == 1:
            raise RuntimeError("a bug in one automation's step")
        return await real_resume(automation, event, steps)

    cog.engine.resume = resume
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    try:
        asyncio.run(cog.resume_due(later))  # the _waits loop logs this and moves on
    except RuntimeError:
        pass
    assert len(calls) == 2 or store.take_due(storage, later)  # the other wait ran, or is still there to run


def test_a_restart_marks_a_running_newsletter_interrupted_so_it_can_resume(storage):
    send_id = newsletter_store.create_send(storage, "T", "B", "owners", [1, 2])
    newsletter_store.set_state(storage, send_id, "running")
    assert newsletter_store.mark_running_as_interrupted(storage)
    assert newsletter_store.get_send(storage, send_id)["state"] == "interrupted"


# ---------- in-memory growth ----------

@pytest.mark.xfail(strict=True, reason="REL-5: every newsletter DM leaves its persistent view in discord.py's view store for the life of the process")
def test_newsletter_dms_do_not_pile_up_in_the_view_store(storage, monkeypatch):
    monkeypatch.setattr(sender_module, "SECONDS_BETWEEN_DMS", 0)
    view_store = ViewStore(NS())
    ids = iter(range(1, 10_000))

    class Bot:
        storage_path, user = storage, NS(name="TestBot")

        def get_user(self, user_id):
            async def send(embed=None, view=None):
                # what Messageable.send does (discord/abc.py): keep a live view for the message it went on
                if view is not None and not view.is_finished() and view.is_dispatchable():
                    view_store.add_view(view, next(ids))
            return NS(id=user_id, bot=False, send=send)

    send_id = newsletter_store.create_send(storage, "T", "B", "owners", list(range(1, 41)))

    async def run():
        sender = NewsletterSender(Bot())
        sender.start(send_id)
        await sender._task

    asyncio.run(run())
    assert newsletter_store.get_send(storage, send_id)["counts"]["sent"] == 40
    assert len(view_store._synced_message_views) == 0  # 40 today: one per DM, never released


def test_the_ticket_renamer_forgets_a_channel_once_it_is_done(storage):
    """REL-5: a channel is let go once its task is done; its rename times once the window has passed (they keep the rate limit until then)."""
    from utils.ticket_names import WINDOW_SECONDS

    state = {"value": forms.WAITING_ON_THEM}
    clock = {"now": 0.0}
    renamer = Renamer(lambda cid: state["value"], clock=lambda: clock["now"])

    async def run():
        for number in range(25):
            room = NS(id=1000 + number, name=f"🔴-ticket-{number}")

            async def edit(name, reason=None, room=room):
                room.name = name

            room.edit = edit
            renamer.request(room)
        await renamer.settle()

    asyncio.run(run())
    assert renamer.tasks == {}
    assert len(renamer.channels) == 0                                                  # 25 before the fix
    assert len(renamer.renames) == 25                                                  # still inside the window: they keep the limit
    clock["now"] = WINDOW_SECONDS
    renamer.prune()
    assert len(renamer.renames) == 0                                                   # 25 forever before the fix
