"""Audit 5 (2026-12-08), area MUS: music, voice, music resume, temporary voice.

Passing tests cover behavior with no test before. xfail(strict) tests show a
finding (named after its ID) and start passing once it is fixed."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace as NS

import discord
import pytest

import cogs.music as music_module
from cogs.music import AutomationSession, GuildMusicState, Music, Track
from cogs.tempvoice import TempVoice, room_state
from test_automations_music import VoiceChannel, guild_with_voice, human, music_cog, session
from test_panel_bridge import AUTH, _music_world
from test_tempvoice import _Response, _world
from tests.test_music_player import GUILD_ID, Harness, _forbidden, _run, _track
from utils import bot_settings, music_resume
from utils import tempvoice as room_store
from utils.settings import update_guild_settings


# ---------- the player loop ----------

def test_MUS_1_a_skip_notice_that_cant_be_posted_does_not_stop_the_queue() -> None:
    def setup(h: Harness) -> None:
        h.cog.adult_refusal = lambda track, channel: "`a` is age-restricted." if track.title == "a" else None  # type: ignore[method-assign]

        async def warning(target, title, description, **_):
            raise _forbidden()

        h.embeds.warning = warning  # type: ignore[method-assign]

    h = _run([0, 0], [_track("a"), _track("b")], setup)
    assert len(h.voice.played) == 1 and h.state.current is None


def test_MUS_1_a_playback_error_that_cant_be_posted_does_not_stop_the_queue() -> None:
    def setup(h: Harness) -> None:
        original = h.cog.create_source

        async def create_source(track, volume, *, start_at=0.0):
            if track.title == "a":
                raise RuntimeError("The livestream has ended.")
            return await original(track, volume, start_at=start_at)

        async def error(target, title, description, **_):
            raise _forbidden()

        h.cog.create_source = create_source  # type: ignore[method-assign]
        h.embeds.error = error  # type: ignore[method-assign]

    h = _run([0], [_track("a"), _track("b")], setup)
    assert len(h.voice.played) == 1


def test_a_refused_track_is_skipped_and_the_queue_goes_on_when_the_notice_can_be_posted() -> None:
    def setup(h: Harness) -> None:
        h.cog.adult_refusal = lambda track, channel: "`a` is age-restricted." if track.title == "a" else None  # type: ignore[method-assign]

    h = _run([0, 0], [_track("a"), _track("b")], setup)
    assert len(h.voice.played) == 1 and h.state.current is None and "age-restricted" in h.state.notice[1]


# ---------- resume after a restart ----------

def test_a_damaged_or_half_written_resume_file_is_ignored(tmp_path) -> None:
    music_resume.path(tmp_path).write_text('{"saved_at": 1, "sessions": [{"guild_id"', encoding="utf-8")
    assert music_resume.take(tmp_path) == []
    music_resume.path(tmp_path).write_text("[]", encoding="utf-8")
    assert music_resume.take(tmp_path) == []
    # the save itself goes through a temp file and a rename, and leaves no temp file behind
    music_resume.save(tmp_path, [{"guild_id": 1, "channel_id": 2, "current": None, "queue": []}])
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("music_resume")) == ["music_resume.json", "music_resume.used"]


def test_a_save_is_fresh_for_15_minutes_and_read_only_once(tmp_path) -> None:
    one = {"guild_id": 1, "channel_id": 2, "current": {"title": "A", "url": "https://youtu.be/a"}, "queue": []}
    music_resume.save(tmp_path, [one], now=time.time() - 14 * 60)
    assert len(music_resume.take(tmp_path)) == 1 and music_resume.take(tmp_path) == []
    music_resume.save(tmp_path, [one], now=time.time() - 16 * 60)
    assert music_resume.take(tmp_path) == []


def _resume_world(storage, guild_ids):
    """Guilds with one voice channel each (id 100 + guild id) and a person in it."""
    class Voice(discord.VoiceChannel):
        def __init__(self, channel_id, members):
            self.id, self.name, self._members = channel_id, f"voice{channel_id}", members

        @property
        def members(self):
            return self._members

    guilds = {}
    for gid in guild_ids:
        voice = Voice(100 + gid, [NS(bot=False)])
        guilds[gid] = NS(id=gid, voice_client=None, voice_channels=[voice], stage_channels=[], get_channel=lambda cid, v=voice: v if cid == v.id else None)
    cog = Music.__new__(Music)
    cog.bot = NS(storage_path=storage, get_guild=guilds.get, get_channel=lambda cid: None)
    cog.guild_states, cog.joined = {}, []

    async def connect(guild, channel, *, text_channel_id=None):
        cog.joined.append(guild.id)
        guild.voice_client = NS(channel=channel, is_connected=lambda: True, source=None)

    async def start(guild):
        return None

    cog.connect_to_channel, cog.start_playback_if_needed = connect, start
    return cog, guilds


def _saved(guild_id, **extra):
    return music_resume.normalize({"guild_id": guild_id, "channel_id": 100 + guild_id, "queue": [],
                                   "current": {"title": "Radio", "url": "https://youtu.be/r", "live": True}, **extra})


STAYS = {"automation_id": 1, "automation_name": "Radio", "leave_when_empty": False, "leave_when_idle": False, "control": "staff"}


def test_MUS_2_resuming_sessions_that_stay_does_not_pass_the_cap(storage) -> None:
    bot_settings.set_value(storage, "music_stay_sessions", 1)
    cog, guilds = _resume_world(storage, [1, 2])
    # guild 2 took the only slot while the saved sessions were still being picked up (its "bot comes online" automation)
    guilds[2].voice_client = NS(channel=guilds[2].voice_channels[0], is_connected=lambda: True, source=None)
    cog.get_state(2).session = AutomationSession(**STAYS)
    asyncio.run(cog.resume_sessions([_saved(1, session=STAYS)]))
    assert cog.stay_sessions() <= cog.stay_cap()


def test_resume_keeps_the_sessions_rules_and_skips_a_server_already_in_voice(storage, monkeypatch) -> None:
    from utils import music_resume

    monkeypatch.setattr(music_resume, "unloaded_at", None)  # a restart, not a reload: other tests may have unloaded the music cog (F-261)
    cog, guilds = _resume_world(storage, [1, 2])
    guilds[2].voice_client = NS(channel=guilds[2].voice_channels[0], is_connected=lambda: True, source=None)  # an automation got there first
    done = asyncio.run(cog.resume_sessions([_saved(1, session=STAYS), _saved(2, session=STAYS), _saved(3)]))
    assert done == [1] and cog.joined == [1]
    restored = cog.guild_states[1]
    assert restored.session.control == "staff" and restored.session.stays and restored.queue[0].is_live and restored.queue[0].start_at == 0
    assert 2 not in cog.guild_states  # nothing queued twice next to what the automation started


def test_a_resumed_track_keeps_what_the_content_rules_need(storage) -> None:
    cog, guilds = _resume_world(storage, [1])
    saved = _saved(1, current={"title": "A", "url": "https://youtu.be/a", "adult": True, "requested_in_nsfw": False}, position=42.0)
    asyncio.run(cog.resume_sessions([saved]))
    first = cog.guild_states[1].queue[0]
    assert first.adult and first.requested_in_nsfw is False and first.start_at == 42.0
    # the player asks again before playing it: still refused outside an age-restricted pair of channels
    assert Music.adult_refusal(first, NS(guild=object(), is_nsfw=lambda: True)) is not None


def test_a_saved_link_from_another_site_is_never_fetched() -> None:
    track = Music._saved_track({"title": "x", "url": "http://169.254.169.254/latest"})

    async def go():
        cog = Music.__new__(Music)
        with pytest.raises(RuntimeError, match="not from a site"):
            await cog.refresh_stream_url(track)

    asyncio.run(go())


# ---------- voice-state races ----------

def test_MUS_3_a_join_that_lands_in_a_channel_that_emptied_meanwhile_leaves(storage) -> None:
    async def go() -> list[str]:
        calls: list[str] = []
        me = NS(id=99, bot=True)
        emptied = NS(id=5, members=[me])  # the member who asked left while the bot was connecting

        async def disconnect(force=False):
            calls.append("disconnect")

        guild = NS(id=GUILD_ID, voice_client=NS(channel=emptied, disconnect=disconnect, is_connected=lambda: True))
        me.guild = guild
        cog = Music.__new__(Music)
        cog.bot = NS(user=me, storage_path=storage)
        cog.guild_states, cog._connect_locks = {}, {}
        cog.stop_playback_task = lambda guild_id: calls.append("stop")
        cog.reset_session_volume = lambda guild_id: None
        await cog.on_voice_state_update(me, NS(channel=None), NS(channel=emptied))
        return calls

    assert "disconnect" in asyncio.run(go())


class Member(discord.Member):
    """A real discord.Member for the isinstance checks, with only what the music checks read."""

    def __init__(self, member_id, guild, voice_channel, permissions=None):
        self._mid, self._guild, self._voice = member_id, guild, NS(channel=voice_channel) if voice_channel else None
        self._perms = permissions or discord.Permissions.none()

    id = property(lambda self: self._mid)
    guild = property(lambda self: self._guild)
    voice = property(lambda self: self._voice)
    roles = property(lambda self: [])
    guild_permissions = property(lambda self: self._perms)
    bot = False

    def __str__(self):
        return f"member{self._mid}"

    def __eq__(self, other):
        return other is self

    def __hash__(self):
        return hash(self._mid)


def _interaction(guild, member):
    return NS(guild=guild, guild_id=guild.id, user=member, channel=None, channel_id=55, is_guild_integration=lambda: True)


def _session_world(storage, control):
    guild, radio = guild_with_voice()
    cog = music_cog(storage, {guild.id: guild})
    elsewhere = VoiceChannel(200, [human(5)], guild)
    asyncio.run(cog.automation_join(guild, radio, session=session(control=control, leave_when_empty=False, leave_when_idle=False)))

    async def extract(query, *, requester=None, guild_id=None):
        return Track(title=query, webpage_url=f"https://youtu.be/{query}")

    cog.extract_track = extract
    return cog, guild, radio, elsewhere


def test_MUS_4_adding_a_song_from_another_channel_does_not_move_a_queue_only_session(storage) -> None:
    cog, guild, radio, elsewhere = _session_world(storage, "queue")
    member = Member(5, guild, elsewhere)

    async def go():
        allowed, reason = await cog.ensure_music_allowed(_interaction(guild, member), moves=True)
        assert not allowed and "add songs" in reason  # /music join says no
        try:
            await cog.resolve_and_queue(_interaction(guild, member), "song", requester=member)
        except RuntimeError:
            pass

    asyncio.run(go())
    assert guild.voice_client.channel is radio


def test_a_staff_only_session_refuses_members_everywhere_and_staff_can_always_change_it(storage) -> None:
    cog, guild, radio, elsewhere = _session_world(storage, "staff")
    member, staff = Member(5, guild, radio), Member(6, guild, radio, discord.Permissions(manage_guild=True))

    async def go():
        for options in ({"require_voice": True}, {"adds": True}, {"moves": True}):
            allowed, reason = await cog.ensure_music_allowed(_interaction(guild, member), **options)
            assert not allowed and "Radio" in reason
            assert (await cog.ensure_music_allowed(_interaction(guild, staff), **options))[0]
        with pytest.raises(RuntimeError, match="Radio"):
            await cog.resolve_and_queue(_interaction(guild, Member(7, guild, elsewhere)), "song", requester=member)
        assert cog.check_remote_access(_interaction(guild, member))[0] is False
        assert cog.check_remote_access(_interaction(guild, staff))[0] is True

    asyncio.run(go())
    assert guild.voice_client.channel is radio


def test_the_stay_cap_frees_its_slot_on_every_way_out(storage) -> None:
    bot_settings.set_value(storage, "music_stay_sessions", 1)
    one, voice_one = guild_with_voice(1)
    two, voice_two = guild_with_voice(2)
    cog = music_cog(storage, {1: one, 2: two})
    stays = lambda: session(leave_when_empty=False)  # noqa: E731

    async def go():
        await cog.automation_join(one, voice_one, session=stays())
        with pytest.raises(RuntimeError, match="stay in voice"):
            await cog.automation_join(two, voice_two, session=stays())
        # told to leave: the voice-state event ends the session
        await cog.automation_control(one, "leave")
        await cog.bot_left_voice(one, voice_one)
        assert cog.stay_sessions() == 0
        await cog.automation_join(two, voice_two, session=stays())
        # kicked from voice (no leave reason set), then the server is gone altogether
        two.voice_client.connected = False
        assert await cog.bot_left_voice(two, voice_two) == "disconnected" and cog.stay_sessions() == 0
        await cog.automation_join(one, voice_one, session=stays())
        cog.bot.get_guild = lambda gid: None  # the bot was removed from the server: no voice event arrives
        assert cog.stay_sessions() == 0

    asyncio.run(go())


def test_lowering_the_cap_keeps_running_sessions_and_refuses_new_ones(storage) -> None:
    one, voice_one = guild_with_voice(1)
    two, voice_two = guild_with_voice(2)
    cog = music_cog(storage, {1: one, 2: two})

    async def go():
        await cog.automation_join(one, voice_one, session=session(leave_when_idle=False))
        bot_settings.set_value(storage, "music_stay_sessions", 0)
        assert one.voice_client.connected and cog.stay_sessions() == 1
        await cog.automation_join(one, voice_one, session=session(leave_when_idle=False))  # the one that has a slot may join again
        with pytest.raises(RuntimeError, match="stay in voice"):
            await cog.automation_join(two, voice_two, session=session(leave_when_idle=False))
        await cog.automation_join(two, voice_two, session=session())  # one that leaves on its own never counts

    asyncio.run(go())
    with pytest.raises(ValueError):
        bot_settings.set_value(storage, "music_stay_sessions", 501)
    with pytest.raises(ValueError):
        bot_settings.set_value(storage, "music_stay_sessions", True)


# ---------- the web player (bridge) ----------

def test_MUS_5_the_queue_of_a_hidden_voice_channel_cant_be_saved_from_the_website(storage) -> None:
    make_client, state, voice = _music_world(storage)
    voice.channel.permissions_for = lambda member: NS(view_channel=member.id != 2, connect=member.id != 2)
    for track in [state.current, *state.queue]:
        track.to_storage_dict = lambda t=track: {"title": t.title, "webpage_url": t.webpage_url, "uploader": t.uploader, "duration": t.duration, "thumbnail": None}

    async def run():
        async with make_client() as client:
            hidden = await client.get("/v1/guilds/77/music?user_id=2", headers=AUTH)
            assert (await hidden.json())["session"] is None  # the player itself hides it (F-53)
            response = await client.post("/v1/users/2/playlists/action", headers=AUTH, json={"action": "save_queue", "guild_id": "77", "name": "peek"})
            return response.status

    assert asyncio.run(run()) in (403, 404)


def test_web_actions_need_the_member_in_the_bots_channel_of_that_server(storage) -> None:
    make_client, state, _voice = _music_world(storage)

    async def run():
        async with make_client() as client:
            async def act(user_id, action, guild_id=77, **extra):
                return (await client.post(f"/v1/guilds/{guild_id}/music/action", headers=AUTH, json={"user_id": str(user_id), "action": action, **extra})).status

            outside = [await act(2, action) for action in ("skip", "stop", "shuffle", "toggle")] + [await act(2, "volume", percent="5"), await act(2, "play", query="x")]
            stranger = await act(999, "stop")
            admin_not_in_voice = await act(4, "stop")
            other_server = await act(1, "stop", guild_id=78)
            return outside, stranger, admin_not_in_voice, other_server

    outside, stranger, admin_not_in_voice, other_server = asyncio.run(run())
    assert set(outside) == {403} and stranger == 403 and admin_not_in_voice == 403 and other_server == 404
    assert len(state.queue) == 3 and state.current is not None


# ---------- temporary voice ----------

def _room(storage, grace=0):
    cog, hub, member, state, channels, created, deleted = _world(storage)
    update_guild_settings(storage, 1, {"tempvoice_grace_seconds": grace})
    robin = member(5)
    asyncio.run(cog.on_voice_state_update(robin, state(None), state(hub)))
    return cog, hub, member, state, robin, robin.channel, deleted


def test_MUS_6_a_room_with_only_a_bot_in_it_is_removed_at_startup(storage) -> None:
    cog, hub, member, state, robin, room, deleted = _room(storage, grace=60)
    room.members[:] = [member(50, "Jukebox", bot=True)]  # the grace timer was running when the bot restarted
    restarted = TempVoice(cog.bot)
    asyncio.run(restarted.on_ready())
    assert deleted == [room.id]


def test_MUS_6_a_room_whose_owner_left_before_a_restart_is_passed_on(storage) -> None:
    cog, hub, member, state, robin, room, deleted = _room(storage, grace=0)
    sam = member(6, "Sam")
    room.members[:] = [sam]  # Robin left during the grace period, then the bot restarted
    restarted = TempVoice(cog.bot)
    asyncio.run(restarted.on_ready())
    assert room_store.get(storage, room.id)["owner_id"] == 6


def test_MUS_7_a_server_that_is_unavailable_at_startup_keeps_its_room_records(storage) -> None:
    cog, hub, member, state, robin, room, deleted = _room(storage)
    restarted = TempVoice(NS(storage_path=storage, get_guild=lambda gid: None))  # Discord hasn't sent the server yet
    asyncio.run(restarted.on_ready())
    assert room_store.get(storage, room.id) is not None


class _StrictResponse(_Response):
    """Like Discord: an interaction can be answered once."""

    def __init__(self):
        super().__init__()
        self.done = False

    async def send_message(self, text=None, **kwargs):
        if self.done:
            raise discord.InteractionResponded(NS(type=discord.InteractionType.component))
        self.done = True
        await super().send_message(text, **kwargs)

    async def defer(self, **kwargs):
        if self.done:
            raise discord.InteractionResponded(NS(type=discord.InteractionType.component))
        self.done = True

    def is_done(self):
        return self.done


def test_MUS_8_a_refused_hand_over_tells_the_owner_instead_of_raising(storage) -> None:
    cog, hub, member, state, robin, room, deleted = _room(storage)
    sam = member(6, "Sam")
    room.members.append(sam)

    async def edit(**kwargs):
        raise discord.Forbidden(NS(status=403, reason="Forbidden"), {"message": "Missing Permissions", "code": 50013})

    room.edit = edit
    followups = []

    async def send(text=None, **kwargs):
        followups.append(text)

    interaction = NS(guild=robin.guild, user=robin, response=_StrictResponse(), followup=NS(send=send))
    asyncio.run(cog.apply(interaction, room.id, "give", 6))
    assert any("permission" in (text or "") for text in followups + interaction.response.sent)
    assert room_store.get(storage, room.id)["owner_id"] == 5


def test_MUS_9_lock_closes_a_room_made_under_a_restricted_hub(storage) -> None:
    cog, hub, member, state, channels, created, deleted = _world(storage)
    guild = cog.bot.get_guild(1)
    class _Role(discord.Role):  # a real discord.Role for the isinstance check, with only an id
        def __init__(self, role_id):
            self.id = role_id

    verified = _Role(77)
    hub.overwrites = {guild.default_role: discord.PermissionOverwrite(connect=False), verified: discord.PermissionOverwrite(connect=True)}
    robin = member(5)
    asyncio.run(cog.on_voice_state_update(robin, state(None), state(hub)))
    room = robin.channel
    assert room.overwrites[verified].connect is True  # verified members can join the new room
    interaction = NS(guild=guild, user=robin, response=_Response())
    asyncio.run(cog.button(interaction, room.id, "lock"))
    assert room.overwrites[verified].connect is False  # after Lock nobody new can


def test_room_buttons_and_their_modals_check_the_presser_again(storage) -> None:
    cog, hub, member, state, robin, room, deleted = _room(storage)
    sam = member(6, "Sam")
    sam.guild_permissions = discord.Permissions.none()
    room.members.append(sam)
    staff = member(7, "Mod")
    staff.guild_permissions = discord.Permissions(manage_channels=True)

    def apply(user, action, value):
        interaction = NS(guild=robin.guild, user=user, response=_Response(), followup=NS(send=lambda *a, **k: asyncio.sleep(0)))
        asyncio.run(cog.apply(interaction, room.id, action, value))
        return interaction.response.sent

    # a non-owner who forges the modal or the select is refused for every action
    for action, value in (("rename", "mine now"), ("limit", 1), ("lock", None), ("hide", None), ("give", 6)):
        assert apply(sam, action, value) == ["You can't change this room."]
    assert room.edits == [] and room_store.get(storage, room.id)["owner_id"] == 5
    assert apply(staff, "limit", 3) == ["Member limit set to 3."] and room.user_limit == 3
    assert apply(robin, "rename", "x" * 300)[0].startswith("Renamed") and len(room.name) == 100
    assert apply(robin, "give", 999) == ["They're not in the room any more."]  # only someone in the room can get it
    apply(robin, "give", 6)
    assert room_store.get(storage, room.id)["owner_id"] == 6 and apply(robin, "lock", None) == ["You can't change this room."]


def test_one_room_per_member_and_a_room_in_use_is_never_deleted(storage) -> None:
    cog, hub, member, state, robin, room, deleted = _room(storage, grace=1)
    sam = member(6, "Sam")

    async def scenario():
        # the owner hops back into the hub: sent to the room they have, no second room
        await cog.on_voice_state_update(robin, state(room), state(hub))
        assert room_store.for_owner(storage, 1, 5) == [room.id] and robin.channel is room
        # the room empties, and someone else joins during the grace period
        room.members.clear()
        await cog.on_voice_state_update(robin, state(room), state(None))
        await asyncio.sleep(0.2)
        room.members.append(sam)
        await cog.on_voice_state_update(sam, state(None), state(room))
        await asyncio.sleep(1.1)
        assert deleted == [] and room_store.get(storage, room.id) is not None

    asyncio.run(scenario())
    assert room_state(room) == {"locked": False, "hidden": False}


def test_F_261_after_a_reload_the_open_connection_takes_the_saved_queue_back(storage, monkeypatch) -> None:
    """Audit 5, F-261: a /reload leaves the bot in voice with no state behind it; the new cog picks the saved
    queue back up in that channel without reconnecting, and stops the old cog's orphaned player first."""
    import time as clock

    from utils import music_resume

    cog, guilds = _resume_world(storage, [1])
    stopped = []
    guilds[1].voice_client = NS(channel=guilds[1].voice_channels[0], is_connected=lambda: True, source=None,
                                is_playing=lambda: True, is_paused=lambda: False, stop=lambda: stopped.append(1))
    monkeypatch.setattr(music_resume, "unloaded_at", clock.time())
    done = asyncio.run(cog.resume_sessions([_saved(1, session=STAYS)]))
    assert done == [1] and cog.joined == [] and stopped == [1] and cog.guild_states[1].queue


def test_F_263_the_player_keeps_the_servers_track_length_limit(storage, monkeypatch) -> None:
    """Audit 5, F-263: songs from a saved playlist or the website skip the length check at queue time;
    the player refuses one over the server's limit."""
    cog = Music.__new__(Music)
    monkeypatch.setattr(cog, "effective_max_track_seconds", lambda guild_id: 600, raising=False)
    assert "10 minute" in cog.length_refusal(Track(title="Long", webpage_url="https://youtu.be/l", duration=601), 1)
    assert cog.length_refusal(Track(title="Ok", webpage_url="https://youtu.be/o", duration=600), 1) is None
    assert cog.length_refusal(Track(title="Live", webpage_url="https://youtu.be/v", is_live=True), 1) is None
