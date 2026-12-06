"""Music in automations (owner decisions 2026-12-03): the blocks, the sessions
they start in the music cog, who may change such a session, the bot-wide cap
on sessions that stay in voice, and why the bot left voice."""

from __future__ import annotations

import asyncio
from collections import deque
from types import SimpleNamespace as NS

import discord
import pytest

from cogs.automations import Automations, build_event
from cogs.music import AutomationSession, GuildMusicState, Music, Track, is_playlist_link
from test_automations_discord import setup_server
from utils import bot_settings
from utils import playlists as playlist_store
from utils.automations import access, graph, model
from utils.automations.engine import StepError
from utils.settings import update_guild_settings


# ---------- fakes ----------

class VoiceClient:
    def __init__(self, channel) -> None:
        self.channel, self.connected = channel, True
        self.playing = self.paused = False
        self.stopped = self.disconnected = 0
        self.source = NS(volume=0.5)

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return self.playing

    def is_paused(self):
        return self.paused

    def stop(self):
        self.stopped += 1
        self.playing = self.paused = False

    def pause(self):
        self.playing, self.paused = False, True

    def resume(self):
        self.playing, self.paused = True, False

    async def move_to(self, channel):
        self.channel = channel

    async def disconnect(self, force=False):
        self.disconnected += 1
        self.connected = False


class VoiceChannel:
    bitrate = 64000

    def __init__(self, channel_id, members=(), guild=None) -> None:
        self.id, self.name, self.members, self.guild = channel_id, f"voice{channel_id}", list(members), guild
        self.mention = f"<#{channel_id}>"
        self.user_limit = 0

    def permissions_for(self, member):
        return discord.Permissions(view_channel=True, connect=True, speak=True)

    async def connect(self, self_deaf=True):
        client = VoiceClient(self)
        self.guild.voice_client = client
        return client


def human(member_id=1):
    return NS(id=member_id, bot=False)


def music_cog(storage, guilds):
    bot = NS(storage_path=storage, user=NS(id=999), get_guild=lambda gid: guilds.get(gid))
    cog = Music.__new__(Music)
    cog.bot = bot
    cog.guild_states = {}
    cog._connect_locks = {}
    cog._extraction_semaphore = asyncio.Semaphore(1)
    cog.started = []

    async def start(guild):
        cog.started.append(guild.id)

    cog.start_playback_if_needed = start  # no real player loop in these tests
    return cog


def guild_with_voice(guild_id=1, members=(human(),)):
    guild = NS(id=guild_id, voice_client=None, me=NS(id=999), owner_id=77)
    channel = VoiceChannel(100 + guild_id, members, guild)
    return guild, channel


def session(**options):
    return AutomationSession(automation_id=1, automation_name="Radio", **options)


# ---------- the catalog and saving ----------

def test_the_music_blocks_need_manage_server_to_save(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    rule = model.validate_rule({"trigger": {"type": "voice_join"}, "steps": [{"type": "music_join", "options": {}}, {"type": "music_play", "options": {"query": "lofi"}}]})
    assert access.editor_problems(guild, mod, rule) == []  # the moderator has Manage Server
    mod.roles[-1].permissions = discord.Permissions(manage_roles=True)
    assert "Manage Server" in access.editor_problems(guild, mod, rule)[0]
    assert set(model.MUSIC_STEPS) <= set(model.STEPS) and all(model.STEPS[k]["editor"] == ["manage_guild"] for k in model.MUSIC_STEPS)
    assert graph.weight_of("music_join") == 10 and graph.weight_of("music_play") == 10 and graph.weight_of("music_volume") == 6


def _problems(trigger, steps):
    nodes = [{"id": f"s{i}", "type": s["type"], "options": s.get("options", {})} for i, s in enumerate(steps)]
    links = [{"from": "trigger", "port": "next", "to": "s0", "toPort": "in"}]
    links += [{"from": f"s{i}", "port": "next", "to": f"s{i + 1}", "toPort": "in"} for i in range(len(steps) - 1)]
    _, problems = graph.check({"v": 2, "trigger": {"type": trigger, "options": {}}, "nodes": nodes, "links": links})
    return [p["message"] for p in problems if p["level"] == "error"]


def test_saving_checks_what_a_music_block_needs():
    # a member to follow is enough for Join; an event with neither channel nor member isn't
    assert _problems("member_join", [{"type": "music_join"}]) == []
    assert any("voice channel" in p for p in _problems("schedule", [{"type": "music_join"}]))
    assert _problems("schedule", [{"type": "music_join", "options": {"channel": "101"}}]) == []
    assert any("Now playing" in p for p in _problems("voice_join", [{"type": "music_join", "options": {"announce": "channel"}}]))
    assert any("search for" in p for p in _problems("voice_join", [{"type": "music_play", "options": {}}]))
    assert any("playlist" in p for p in _problems("voice_join", [{"type": "music_play", "options": {"source": "playlist"}}]))
    assert _problems("voice_join", [{"type": "music_play", "options": {"source": "playlist", "playlist": "Chill"}}]) == []


# ---------- joining ----------

def test_joining_remembers_the_session_and_where_now_playing_goes(storage):
    guild, channel = guild_with_voice()
    cog = music_cog(storage, {guild.id: guild})
    done = asyncio.run(cog.automation_join(guild, channel, session=session(), announce_channel_id=None))
    state = cog.guild_states[guild.id]
    assert done == f"Joined {channel.name}" and guild.voice_client.channel is channel
    assert state.session.automation_name == "Radio" and state.text_channel_id is None
    # someone queueing from a text channel doesn't move the announcements of an automation's session
    cog.remember_text_channel(state, 555)
    assert state.text_channel_id is None
    state.session = None
    cog.remember_text_channel(state, 555)
    assert state.text_channel_id == 555


def test_joining_an_empty_channel_that_should_leave_when_empty_fails(storage):
    guild, channel = guild_with_voice(members=())
    cog = music_cog(storage, {guild.id: guild})
    with pytest.raises(RuntimeError, match="Nobody is in"):
        asyncio.run(cog.automation_join(guild, channel, session=session()))
    asyncio.run(cog.automation_join(guild, channel, session=session(leave_when_empty=False)))  # told to stay: fine


@pytest.mark.parametrize("when_busy, playing, listening, moves", [
    ("never", False, False, False), ("idle", True, False, False), ("idle", False, True, True),
    ("empty", True, True, False), ("empty", True, False, True), ("always", True, True, True),
])
def test_what_join_does_when_the_bot_is_in_another_channel(storage, when_busy, playing, listening, moves):
    guild, target = guild_with_voice()
    other = VoiceChannel(500, [human(2)] if listening else [], guild)
    guild.voice_client = VoiceClient(other)
    guild.voice_client.playing = playing
    cog = music_cog(storage, {guild.id: guild})
    cog.guild_states[guild.id] = GuildMusicState(guild_id=guild.id, queue=deque([Track(title="q", webpage_url="https://youtu.be/q")]) if playing else deque())
    if moves:
        asyncio.run(cog.automation_join(guild, target, session=session(), when_busy=when_busy))
        assert guild.voice_client.channel is target
        assert not cog.guild_states[guild.id].queue  # what played there is cleared, not carried over
    else:
        with pytest.raises(RuntimeError):
            asyncio.run(cog.automation_join(guild, target, session=session(), when_busy=when_busy))
        assert guild.voice_client.channel is other


def test_sessions_that_stay_are_capped_across_the_whole_bot(storage):
    guilds = {}
    for gid in (1, 2, 3):
        guilds[gid] = guild_with_voice(gid)
    cog = music_cog(storage, {gid: g for gid, (g, _) in guilds.items()})
    bot_settings.set_value(storage, "music_stay_sessions", 2)
    for gid in (1, 2):
        asyncio.run(cog.automation_join(guilds[gid][0], guilds[gid][1], session=session(leave_when_idle=False)))
    with pytest.raises(RuntimeError, match="2 music sessions that stay"):
        asyncio.run(cog.automation_join(guilds[3][0], guilds[3][1], session=session(leave_when_empty=False)))
    # a session that leaves on its own isn't capped, and a server already staying can join again
    asyncio.run(cog.automation_join(guilds[3][0], guilds[3][1], session=session()))
    asyncio.run(cog.automation_join(guilds[1][0], guilds[1][1], session=session(leave_when_idle=False)))
    with pytest.raises(ValueError):
        bot_settings.set_value(storage, "music_stay_sessions", 9999)
    assert bot_settings.get(storage, "music_stay_sessions") == 2


# ---------- staying, leaving and why ----------

class SlowVoice(VoiceChannel):
    async def connect(self, self_deaf=True):
        await asyncio.sleep(0.01)  # a real voice connection takes a moment
        return await super().connect(self_deaf=self_deaf)


def test_the_stay_cap_holds_when_servers_join_at_the_same_moment(storage):
    guilds = {}
    for gid in (1, 2, 3):
        guild, _ = guild_with_voice(gid)
        guilds[gid] = (guild, SlowVoice(100 + gid, [NS(id=1, bot=False)], guild))
    cog = music_cog(storage, {gid: guild for gid, (guild, _) in guilds.items()})
    bot_settings.set_value(storage, "music_stay_sessions", 1)

    async def all_at_once():
        return await asyncio.gather(*(cog.automation_join(guild, voice, session=session(leave_when_empty=False, leave_when_idle=False))
                                      for guild, voice in guilds.values()), return_exceptions=True)

    results = asyncio.run(all_at_once())
    assert sum(1 for r in results if not isinstance(r, Exception)) == 1
    assert cog._stay_joining() == set()  # every slot held while joining is given back


def test_a_failed_join_gives_its_stay_slot_back(storage):
    class Broken(VoiceChannel):
        async def connect(self, self_deaf=True):
            raise RuntimeError("no voice")

    guild, _ = guild_with_voice(1)
    other, voice = guild_with_voice(2)
    cog = music_cog(storage, {1: guild, 2: other})
    bot_settings.set_value(storage, "music_stay_sessions", 1)
    stays = session(leave_when_empty=False, leave_when_idle=False)
    with pytest.raises(Exception):
        asyncio.run(cog.automation_join(guild, Broken(101, [NS(id=1, bot=False)], guild), session=stays))
    asyncio.run(cog.automation_join(other, voice, session=stays))  # the failed one doesn't hold the only slot


def test_a_session_told_to_stay_skips_the_idle_and_empty_channel_leaves(storage):
    guild, channel = guild_with_voice()
    guild.voice_client = VoiceClient(channel)
    cog = music_cog(storage, {guild.id: guild})
    state = cog.guild_states.setdefault(guild.id, GuildMusicState(guild_id=guild.id))
    state.session = session(leave_when_idle=False, leave_when_empty=False)

    async def go():
        await cog.schedule_idle_disconnect(guild.id)
        assert state.idle_disconnect_task is None  # never even waits
        channel.members = []
        member = NS(id=5, bot=False, guild=guild)
        await cog.on_voice_state_update(member, NS(channel=channel), NS(channel=None))
        assert guild.voice_client.connected  # everyone left, it stayed

    asyncio.run(go())


def test_why_the_bot_left_and_the_session_ends_with_it(storage):
    guild, channel = guild_with_voice()
    cog = music_cog(storage, {guild.id: guild})
    state = cog.guild_states.setdefault(guild.id, GuildMusicState(guild_id=guild.id))
    state.session, state.autoplay = session(), True
    assert asyncio.run(cog.bot_left_voice(guild, channel)) == "disconnected"  # nobody told it: someone disconnected it
    assert state.session is None and state.autoplay is None
    state.leave_reason = "idle"
    assert asyncio.run(cog.bot_left_voice(guild, channel)) == "idle" and state.leave_reason is None


def test_who_may_change_a_session_an_automation_runs(storage):
    guild, channel = guild_with_voice()
    cog = music_cog(storage, {guild.id: guild})
    state = cog.guild_states.setdefault(guild.id, GuildMusicState(guild_id=guild.id))
    member = NS(id=5, guild=guild, guild_permissions=discord.Permissions.none(), roles=[])
    staff = NS(id=6, guild=guild, guild_permissions=discord.Permissions(manage_guild=True), roles=[])
    cog.member_is_djadmin = lambda m: False
    assert cog.session_refusal(member) is None  # no session: the usual rules
    state.session = session(control="everyone")
    assert cog.session_refusal(member) is None
    state.session = session(control="queue")
    assert cog.session_refusal(member, adds=True) is None and "add songs" in cog.session_refusal(member)
    state.session = session(control="staff")
    assert "Radio" in cog.session_refusal(member, adds=True) and cog.session_refusal(staff) is None
    cog.member_is_djadmin = lambda m: m.id == 5
    assert cog.session_refusal(member) is None  # the DJ admin role can always fix it


# ---------- playing and controlling ----------

def test_play_needs_the_bot_in_voice_and_puts_songs_where_asked(storage):
    guild, channel = guild_with_voice()
    cog = music_cog(storage, {guild.id: guild})
    song = lambda n: Track(title=n, webpage_url=f"https://youtu.be/{n}")  # noqa: E731
    with pytest.raises(RuntimeError, match="Join a voice channel"):
        asyncio.run(cog.automation_play(guild, [song("a")]))
    guild.voice_client = VoiceClient(channel)
    assert asyncio.run(cog.automation_play(guild, [song("a")], requester="Automation: Radio")) == "Queued a"
    state = cog.guild_states[guild.id]
    assert state.queue[0].requested_by_name == "Automation: Radio" and cog.started == [guild.id]
    assert asyncio.run(cog.automation_play(guild, [song("b"), song("c")], when="next")) == "Playing 2 songs next"
    assert [t.title for t in state.queue] == ["b", "c", "a"]
    assert asyncio.run(cog.automation_play(guild, [song("d")], when="idle")).startswith("Something is already playing")
    guild.voice_client.playing = True
    asyncio.run(cog.automation_play(guild, [song("e")], when="now"))
    assert state.queue[0].title == "e" and state.skip_requested and guild.voice_client.stopped == 1


def test_control_blocks_do_what_they_say_and_nothing_to_do_is_not_a_failure(storage):
    guild, channel = guild_with_voice()
    cog = music_cog(storage, {guild.id: guild})
    cog.reset_session_volume = lambda gid: None
    assert "isn't in a voice channel" in asyncio.run(cog.automation_control(guild, "skip"))
    assert asyncio.run(cog.automation_control(guild, "leave")) == "The bot wasn't in a voice channel"
    guild.voice_client = client = VoiceClient(channel)
    assert asyncio.run(cog.automation_control(guild, "skip")) == "Nothing was playing"
    client.playing = True
    assert asyncio.run(cog.automation_control(guild, "pause")) == "Paused" and client.paused
    assert asyncio.run(cog.automation_control(guild, "resume")) == "Resumed"
    assert asyncio.run(cog.automation_control(guild, "volume", 150)) == "Volume 100%" and client.source.volume == 1.0
    assert asyncio.run(cog.automation_control(guild, "loop", "queue")) == "Loop: queue"
    assert asyncio.run(cog.automation_control(guild, "autoplay", "on")).startswith("Autoplay on")
    assert cog.guild_states[guild.id].autoplay is True
    assert asyncio.run(cog.automation_control(guild, "autoplay", "server")).endswith("server setting")
    assert asyncio.run(cog.automation_control(guild, "leave")) == f"Left {channel.name}"
    assert client.disconnected == 1 and cog.guild_states[guild.id].leave_reason == "told"


def test_playlist_links_and_saved_playlists(storage):
    assert is_playlist_link("https://www.youtube.com/playlist?list=PL123")
    assert not is_playlist_link("https://www.youtube.com/watch?v=abc&list=PL123")  # one video in a playlist: just the video
    assert is_playlist_link("https://soundcloud.com/someone/sets/chill") and is_playlist_link("https://x.bandcamp.com/album/y")
    assert not is_playlist_link("https://soundcloud.com/someone/song")

    guild, channel = guild_with_voice()
    cog = music_cog(storage, {guild.id: guild})
    owner, other = 123456789012345678, 223456789012345678
    playlist_store.create_playlist(storage, owner, "Chill")
    playlist_store.add_songs(storage, owner, "Chill", [{"title": "One", "webpage_url": "https://youtu.be/one", "duration": 100}])
    playlist_store.create_playlist(storage, other, "Theirs")
    playlist_store.add_songs(storage, other, "Theirs", [{"title": "Two", "webpage_url": "https://youtu.be/two", "duration": 100}])
    playlist_store.set_status(storage, other, "Theirs", "private")
    tracks, label = asyncio.run(cog.automation_tracks(guild, owner, playlist="chill"))
    assert [t.title for t in tracks] == ["One"] and "Chill" in label
    with pytest.raises(RuntimeError, match="private"):
        asyncio.run(cog.automation_tracks(guild, owner, playlist=f"https://bot.example/playlists/{other}/Theirs"))
    playlist_store.set_status(storage, other, "Theirs", "public")
    tracks, _ = asyncio.run(cog.automation_tracks(guild, owner, playlist=f"https://bot.example/playlists/{other}/Theirs"))
    assert [t.title for t in tracks] == ["Two"]


# ---------- the executor ----------

def test_the_join_block_follows_the_member_into_voice(storage, monkeypatch):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    voice = VoiceChannel(300, [sam], guild)
    guild.get_channel = lambda cid: {channel.id: channel, voice.id: voice}.get(cid)
    calls = []

    class FakeMusic:
        async def automation_join(self, guild, channel, *, session, when_busy, announce_channel_id):
            calls.append((channel, session, when_busy, announce_channel_id))
            return f"Joined {channel.name}"

    bot.get_cog = lambda name: FakeMusic() if name == "Music" else None
    cog = Automations(bot)
    automation = {"id": 7, "name": "Follow", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}

    def run(options, *, member=sam, event_channel=channel):
        event = build_event("member_join", guild, member=member, channel=event_channel)
        return asyncio.run(cog.executor.perform({"type": "music_join", "options": options}, event, automation, lambda t: t))

    with pytest.raises(StepError, match="isn't in one"):
        run({})
    sam.voice = NS(channel=voice)
    assert run({"leave_when_idle": False, "control": "staff"}) == "Joined voice300"
    joined, kept, busy, announce = calls[-1]
    assert joined is voice and kept.stays and kept.control == "staff" and kept.automation_id == 7 and busy == "idle" and announce == voice.id
    run({"announce": "none"})
    assert calls[-1][3] is None
    with pytest.raises(StepError, match="isn't a voice channel"):
        run({"channel": str(channel.id)})
    update_guild_settings(storage, guild.id, {"music_enabled": False})
    with pytest.raises(StepError, match="turned off"):
        run({})


class PrivateVoice(VoiceChannel):
    """A staff voice channel: the moderator who saved the automation can't see or join it."""

    def __init__(self, channel_id, members, guild, hidden_from) -> None:
        super().__init__(channel_id, members, guild)
        self.hidden_from = hidden_from

    def permissions_for(self, member):
        if member.id == self.hidden_from:
            return discord.Permissions.none()
        return discord.Permissions(view_channel=True, connect=True, speak=True)


def test_join_does_not_follow_a_member_into_a_voice_channel_the_saver_cannot_see(storage):
    from utils.automations import store

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    staff_voice = PrivateVoice(300, [sam], guild, hidden_from=mod.id)
    guild.get_channel = lambda cid: {channel.id: channel, staff_voice.id: staff_voice}.get(cid)
    sam.voice = NS(channel=staff_voice)
    joined = []

    class FakeMusic:
        async def automation_join(self, guild, channel, *, session, when_busy, announce_channel_id):
            joined.append(channel)
            return f"Joined {channel.name}"

    bot.get_cog = lambda name: FakeMusic() if name == "Music" else None
    cog = Automations(bot)
    saved = store.save(storage, guild.id, "Radio", {"trigger": {"type": "message_sent", "options": {"text": "!radio"}},
                                                     "steps": [{"type": "music_join", "options": {"leave_when_empty": False}}]}, mod.id)
    asyncio.run(cog.engine.process(build_event("message_sent", guild, member=sam, channel=channel, message=NS(id=555, content="!radio", attachments=[], channel=channel))))
    assert store.runs(storage, guild.id, saved["id"])  # it ran (the text channel is public)
    assert joined == []


def test_a_dry_run_describes_the_music_blocks(storage):
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    cog = Automations(bot)
    event = build_event("member_join", guild, member=sam, channel=channel)
    automation = {"id": 1, "name": "x", "guild_id": guild.id, "updated_by": mod.id, "rule": {}}
    describe = lambda step: cog.executor.describe(step, event, automation, lambda t: t)  # noqa: E731
    assert describe({"type": "music_join", "options": {"leave_when_empty": False}}) == "Would join the member's voice channel, staying when everyone leaves"
    assert describe({"type": "music_play", "options": {"query": "lofi", "when": "next"}}) == "Would play lofi (next)"
    assert describe({"type": "music_control", "options": {"action": "stop"}}) == "Would stop the music and clear the queue"
    assert describe({"type": "music_leave", "options": {}}) == "Would leave the voice channel"


# ---------- events ----------

def test_music_events_are_never_the_bots_own_and_a_members_song_is_theirs():
    sent = []
    bot = NS(dispatch=lambda *args, **kwargs: sent.append((args, kwargs)))
    guild = NS(id=1, get_member=lambda mid: NS(id=mid, roles=[]) if mid == 5 else None)
    from utils.automations import hooks

    hooks.music_track_started(bot, guild, "vc", Track(title="Song *x*", webpage_url="https://youtu.be/s", requested_by_id=5, requested_by_name="Sam"))
    hooks.music_queue_ended(bot, guild, "vc")
    hooks.music_left(bot, guild, "vc", "idle")
    kinds = [args[1] for args, _ in sent]
    assert kinds == ["music_track_started", "music_queue_ended", "music_left"]
    assert all(kwargs["by_bot"] is False for _, kwargs in sent)
    # a song a member asked for gets their throttle; the rest count one level deep (audit 4 F-165)
    assert [kwargs["depth"] for _, kwargs in sent] == [0, 1, 1]
    started = sent[0][1]
    assert started["member"].id == 5 and started["values"]["track.title"] == "Song \\*x\\*" and started["values"]["track.live"] == "no"
    assert sent[2][1]["facts"] == {"music_reason": "idle"}
    sent.clear()
    hooks.music_track_started(bot, guild, "vc", Track(title="Queued by an automation", webpage_url="https://youtu.be/a"))
    assert sent[0][1]["depth"] == 1 and sent[0][1]["member"] is None


def test_the_leave_reason_and_startup_filters():
    from utils.automations.engine import Event, trigger_matches

    def event(kind, **facts):
        return Event(guild_id=1, type=kind, facts=facts, values={}, objects={}, by_bot=False, summary="")

    left = {"trigger": {"type": "music_left", "options": {"reason": "disconnected"}}}
    assert trigger_matches(left, event("music_left", music_reason="disconnected"))
    assert not trigger_matches(left, event("music_left", music_reason="idle"))
    assert trigger_matches({"trigger": {"type": "music_left", "options": {"reason": "any"}}}, event("music_left", music_reason="idle"))
    joins = {"trigger": {"type": "voice_join", "options": {}}}
    assert trigger_matches(joins, event("voice_join")) and not trigger_matches(joins, event("voice_join", startup=True))
    assert trigger_matches({"trigger": {"type": "voice_join", "options": {"startup": True}}}, event("voice_join", startup=True))


def test_coming_online_tells_the_servers_that_listen(storage, monkeypatch):
    from utils.automations import store

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    voice = VoiceChannel(300, [sam, NS(id=998, bot=True)], guild)
    guild.voice_channels, guild.stage_channels = [voice], []
    bot.guilds = [guild]
    sam.voice = NS(channel=voice)
    cog = Automations(bot)
    sent = []
    monkeypatch.setattr(cog.engine, "dispatch", lambda event: sent.append(event))
    store.save(storage, guild.id, "Radio", {"trigger": {"type": "bot_online"}, "steps": [{"type": "music_join", "options": {"channel": "300"}}]}, mod.id)
    assert asyncio.run(cog.came_online(delay=0)) == 1 and [e.type for e in sent] == ["bot_online"]  # no voice-join automation asked
    store.save(storage, guild.id, "Follow", {"trigger": {"type": "voice_join", "options": {"startup": True}}, "steps": [{"type": "music_join"}]}, mod.id)
    assert asyncio.run(cog.came_online(delay=0)) == 0  # not twice within five minutes
    cog._online_at = -1e9
    sent.clear()
    assert asyncio.run(cog.came_online(delay=0)) == 2
    assert [e.type for e in sent] == ["bot_online", "voice_join"] and sent[1].facts["startup"] and sent[1].objects["member"] is sam


def test_the_music_info_block_reads_the_voice_connection_and_the_queue(storage):
    from utils.automations import sensing

    guild, channel = guild_with_voice(members=(human(1), human(2), NS(id=999, bot=True)))
    assert sensing.music(guild, None)["in_voice"] is False
    guild.voice_client = VoiceClient(channel)
    guild.voice_client.playing = True
    seen = sensing.music(guild, None)
    assert seen["in_voice"] and seen["playing"] and seen["voice_channel"] is channel and seen["listeners"] == 2.0
    cog = music_cog(storage, {guild.id: guild})
    state = cog.guild_states.setdefault(guild.id, GuildMusicState(guild_id=guild.id))
    state.current = Track(title="Radio", webpage_url="https://youtu.be/r", is_live=True, requested_by_name="Automation: Radio")
    state.queue.append(Track(title="next", webpage_url="https://youtu.be/n"))
    state.session = session()
    assert cog.automation_info(guild) == {"title": "Radio", "link": "https://youtu.be/r", "live": True, "queue_length": 1.0,
                                          "by_automation": True, "requested_by": "Automation: Radio"}
    assert "music_info" in graph.INFO and graph.category_of("music_info") == "Sensing"


def test_the_player_says_when_a_song_starts_and_when_the_queue_runs_out(monkeypatch):
    from tests.test_music_player import _run, _track
    import cogs.music as music_module

    events = []
    monkeypatch.setattr(music_module.hooks, "music_track_started", lambda bot, guild, channel, track: events.append(("start", track.title)))
    monkeypatch.setattr(music_module.hooks, "music_queue_ended", lambda bot, guild, channel: events.append(("end",)))
    _run([0, 0], [_track("a"), _track("b")])
    assert events == [("start", "a"), ("start", "b"), ("end",)]


def test_the_music_templates_and_a_join_block_naming_a_text_channel(storage):
    from utils.automations import templates

    music = {t["key"] for t in templates.TEMPLATES if t["category"] == "Music"}
    assert music == {"follow-into-voice", "radio-24-7", "rejoin-voice"}
    radio = model.validate_rule(templates.fill("radio-24-7", {"channel": "300", "text": "https://www.youtube.com/@LofiGirl/live"}))
    join = next(step for step in model.blocks(radio) if step["type"] == "music_join")
    assert join["options"]["leave_when_empty"] is False and join["options"]["control"] == "staff"
    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    voice = VoiceChannel(300, [], guild)
    guild.get_channel = lambda cid: {channel.id: channel, voice.id: voice}.get(cid)
    assert access.voice_problems(guild, radio) == []
    text_join = model.validate_rule({"trigger": {"type": "bot_online"}, "steps": [{"type": "music_join", "options": {"channel": str(channel.id)}}]})
    assert "isn't a voice channel" in access.voice_problems(guild, text_join)[0]


def test_the_bridge_reports_and_sets_the_cap(storage):
    from cogs.panel_bridge import PanelBridge

    guild, channel = guild_with_voice()
    guild.name = "Guild"
    guild.voice_client = VoiceClient(channel)
    cog = music_cog(storage, {guild.id: guild})
    cog.guild_states[guild.id] = GuildMusicState(guild_id=guild.id, session=session(leave_when_idle=False))
    bridge = PanelBridge.__new__(PanelBridge)
    bridge.bot = NS(storage_path=storage, get_cog=lambda name: cog if name == "Music" else None, get_guild=lambda gid: guild if gid == guild.id else None)
    found = bridge._bot_settings()
    assert found["settings"][0]["key"] == "music_stay_sessions" and found["settings"][0]["value"] == 10
    assert found["stay_sessions"] == [{"guild_id": str(guild.id), "guild_name": "Guild", "channel": channel.name, "automation": "Radio"}]


def test_the_startup_help_says_it_also_runs_after_a_reconnect():
    """It runs on every new gateway session, not only after a restart (audit 4 F-183)."""
    from utils.automations import templates

    startup = next(f for f in model.TRIGGERS["voice_join"]["fields"] if f["key"] == "startup")
    assert "starts or reconnects" in startup["help"] and "restarts" not in startup["help"]
    assert "starts or reconnects" in model.TRIGGERS["bot_online"]["help"]
    follow = next(t for t in templates.TEMPLATES if t["key"] == "follow-into-voice")
    assert "restarts" not in follow["description"]


def test_members_skipping_through_a_queue_dont_pause_the_music_after_spot(storage):
    """Audit 4 F-165: song starts a member asked for are throttled per member, never counted as a loop."""
    from utils.automations import builtins, store
    from utils.automations.engine import Engine, Event

    after = builtins.socket_trigger("music", "after")
    entry = store.save(storage, 1, builtins.addon_name("music", "after"), {"trigger": {"type": after}, "steps": [
        {"type": "send_message", "options": {"channel": "70", "content": "Now: {track.title}"}}]}, 7)
    done = []
    executor = NS(perform=lambda *a: _done(done), describe=lambda *a: "", editor_problem=lambda *a: None, paused=_paused)
    engine = Engine(storage, executor)
    for n in range(40):
        member = 5 + n % 3  # three members skipping
        asyncio.run(engine.process(Event(guild_id=1, type=after, facts={"member_id": member, "member_role_ids": []}, values={}, depth=0, summary="")))
    assert store.get(storage, 1, entry["id"])["active"]
    assert len(done) == 15  # five a minute for each of the three


async def _done(done):
    done.append(1)
    return "sent"


async def _paused(automation, reason):
    raise AssertionError(f"paused: {reason}")
