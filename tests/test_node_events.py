"""Every event and every module spot, set off from where it really starts (owner, 2026-12-06).

- events: the automations cog's own listener (or the hook the feature calls) gets what
  Discord would send, and an automation on that event runs with the right variables;
- module spots: each module's gate can stop it and each After spot runs after it acts,
  through the engine (test_module_spot_effect) and from the module's own code
  (test_module_reaches_its_spots).

node_coverage.py points every event and module here."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from nodeworld import Channel, World, command_use
from utils.automations import builtins, hooks, model, store
from utils.settings import update_guild_settings

ROOT = Path(__file__).resolve().parents[1]


def flow(a, b, port="next"):
    return {"from": a, "port": port, "to": b, "toPort": "in"}


def listen(world, trigger, content, options=None, *, block=None):
    """An automation on `trigger` that posts `content` (variables filled in) in #general."""
    node = block or {"id": "s", "type": "send_message", "options": {"channel": "70", "content": content}}
    return world.save({"v": 2, "trigger": {"type": trigger, "options": options or {}}, "nodes": [node], "links": [flow("trigger", node["id"])]})


def before(world, **changes):
    """How Sam looked before a change (on_member_update gets both)."""
    sam = world.sam
    old = NS(roles=list(sam.roles), premium_since=sam.premium_since, timed_out_until=sam.timed_out_until, nick=sam.nick, name=sam.name)
    for key, value in changes.items():
        setattr(old, key, value)
    return old


def payload(world, emoji="⭐"):
    return NS(guild_id=world.guild.id, member=world.sam, user_id=world.sam.id, channel_id=70, message_id=500, emoji=emoji)


def voice(channel):
    return NS(channel=channel)


def track(world):
    return NS(title="Song", webpage_url="https://youtu.be/x", requested_by_id=world.sam.id, requested_by_name="sam", is_live=False)


# event -> (automation's text, what the cog gets from Discord, what the automation must post)
def _thread(world):
    return NS(id=71, name="help", mention="<#71>", guild=world.guild, owner=world.sam, owner_id=world.sam.id, parent=world.channel, category_id=300)


EVENT_CASES = {
    "message_sent": ("{member.name}: {message.content}", lambda w, c: c.on_message(w.message("hi all")), "sam: hi all"),
    "message_edited": ("{message.before} -> {message.content}",
                       lambda w, c: c.on_message_edit(w.message("old"), w.message("new")), "old -> new"),
    "message_deleted": ("{member.name} deleted {message.content}", lambda w, c: c.on_message_delete(w.message("oops")), "sam deleted oops"),
    "reaction_added": ("{member.name} {emoji}", lambda w, c: c.on_raw_reaction_add(payload(w)), "sam ⭐"),
    "reaction_removed": ("{member.name} took {emoji}", lambda w, c: c.on_raw_reaction_remove(payload(w)), "sam took ⭐"),
    "member_join": ("Welcome {member.name}", lambda w, c: c.on_member_join(w.sam), "Welcome sam"),
    "member_leave": ("Bye {member.name}", lambda w, c: c.on_member_remove(w.sam), "Bye sam"),
    "role_added": ("{member.name} got {role.name}",
                   lambda w, c: (w.sam.roles.append(w.low), c.on_member_update(before(w, roles=[r for r in w.sam.roles if r is not w.low]), w.sam))[1],
                   "sam got Low"),
    "role_removed": ("{member.name} lost {role.name}", lambda w, c: c.on_member_update(before(w, roles=[*w.sam.roles, w.low]), w.sam),
                     "sam lost Low"),
    "boost_start": ("{member.name} boosts", lambda w, c: (setattr(w.sam, "premium_since", datetime.now(timezone.utc)),
                                                         c.on_member_update(before(w, premium_since=None), w.sam))[1], "sam boosts"),
    "boost_stop": ("{member.name} stopped", lambda w, c: c.on_member_update(before(w, premium_since=datetime.now(timezone.utc)), w.sam), "sam stopped"),
    "nickname_changed": ("{nickname.before} is {nickname.after}", lambda w, c: (setattr(w.sam, "nick", "Sammy"),
                                                                              c.on_member_update(before(w, nick=None), w.sam))[1], "sam is Sammy"),
    "timeout_started": ("{member.name} muted", lambda w, c: (setattr(w.sam, "timed_out_until", datetime.now(timezone.utc) + timedelta(hours=1)),
                                                            c.on_member_update(before(w, timed_out_until=None), w.sam))[1], "sam muted"),
    "timeout_ended": ("{member.name} free", lambda w, c: c.on_member_update(
        before(w, timed_out_until=datetime.now(timezone.utc) + timedelta(hours=1)), w.sam), "sam free"),
    "voice_join": ("{member.name} in {channel.name}", lambda w, c: c.on_voice_state_update(w.sam, voice(None), voice(w.voice)), "sam in lounge"),
    "voice_leave": ("{member.name} left {channel.name}", lambda w, c: c.on_voice_state_update(w.sam, voice(w.voice), voice(None)), "sam left lounge"),
    "voice_move": ("{voice.before} to {channel.name}", lambda w, c: c.on_voice_state_update(
        w.sam, voice(Channel(81, "stage", w.guild, voice=True)), voice(w.voice)), "stage to lounge"),
    "member_banned": ("{member.name} banned", lambda w, c: c.on_member_ban(w.guild, w.sam), "sam banned"),
    "member_unbanned": ("{member.name} unbanned", lambda w, c: c.on_member_unban(w.guild, w.sam), "sam unbanned"),
    "thread_created": ("{member.name} opened {channel.name}", lambda w, c: c.on_thread_create(_thread(w)), "sam opened help"),
    "channel_created": ("new {channel.name}", lambda w, c: c.on_guild_channel_create(Channel(75, "news", w.guild)), "new news"),
    "channel_deleted": ("gone {channel.name}", lambda w, c: c.on_guild_channel_delete(Channel(75, "news", w.guild)), "gone news"),
    "bot_online": ("back in {server.name}", lambda w, c: c.came_online(delay=0), "back in Server"),
    "command_used": ("{member.name} used /{command.name}", lambda w, c: hooks.command_used(w.bot, *command_use(w, "say")), "sam used /say"),
    "case_recorded": ("{case.action} {member.name}: {case.reason} ({case.count})",
                      lambda w, c: hooks.case_recorded(w.bot, w.guild, w.sam, w.mod, "warn", "Spam", 2), "warn sam: Spam (2)"),
    "form_submitted": ("{member.name} sent {form.title}", lambda w, c: hooks.form_submitted(w.bot, w.guild, {"id": 3, "title": "Apply"}, w.sam.id),
                       "sam sent Apply"),
    "suggestion_posted": ("#{suggestion.number}: {suggestion.text}", lambda w, c: hooks.suggestion_posted(
        w.bot, w.guild, w.sam, w.channel, {"text": "More cats", "number": 4}, "https://x"), "#4: More cats"),
    "music_track_started": ("Now {track.title} for {track.requester}", lambda w, c: hooks.music_track_started(w.bot, w.guild, w.voice, track(w)),
                            "Now Song for sam"),
    "music_track_skipped": ("Skipped {track.title}", lambda w, c: hooks.music_track_skipped(w.bot, w.guild, w.voice, track(w)), "Skipped Song"),
    "music_queue_ended": ("Queue done in {channel.name}", lambda w, c: hooks.music_queue_ended(w.bot, w.guild, w.voice), "Queue done in lounge"),
    "music_queue_cleared": ("{member.name} cleared it", lambda w, c: hooks.music_queue_cleared(w.bot, w.guild, w.voice, w.sam), "sam cleared it"),
    "music_left": ("Left: {music.reason}", lambda w, c: hooks.music_left(w.bot, w.guild, w.voice, "idle"), "Left: idle"),
}

# hook-fed events: the feature that really sets each one off still calls its hook
HOOK_CALLERS = {"case_recorded": "cogs/moderation.py", "form_submitted": "utils/forms_service.py", "suggestion_posted": "cogs/suggestions.py",
                "music_track_started": "cogs/music.py", "music_track_skipped": "cogs/music.py", "music_queue_ended": "cogs/music.py",
                "music_queue_cleared": "cogs/music.py", "music_left": "cogs/music.py", "command_used": "main.py"}


@pytest.mark.parametrize("kind", list(EVENT_CASES))
def test_event_runs_an_automation_with_its_variables(storage, kind):
    world = World(storage)
    content, source, wanted = EVENT_CASES[kind]
    listen(world, kind, content)
    results = world.fire(lambda: source(world, world.cog))
    assert results and results[0]["status"] == "ok", results
    assert world.channel.sent == [wanted]
    if kind in HOOK_CALLERS:
        assert f"hooks.{kind}(" in (ROOT / HOOK_CALLERS[kind]).read_text(), f"{HOOK_CALLERS[kind]} no longer sets off {kind}"


def test_event_button_pressed(storage):
    world = World(storage)
    saved = listen(world, "button_pressed", "{member.name} pressed it", {"label": "Press", "reply": "Thanks {member.name}"})
    interaction, _ = command_use(world)
    asyncio.run(world.cog.pressed(interaction, saved["id"]))
    assert world.channel.sent == ["sam pressed it"] and len(interaction.followups) == 1  # and the presser is answered


def test_event_command_before(storage):
    world = World(storage)
    listen(world, "command_before", "", block={"id": "b", "type": "block_command", "options": {"message": "No /{command.name} for {member.name}"}})
    interaction, command = command_use(world, "say")
    assert asyncio.run(world.cog.before_command(interaction, command)) is True
    assert interaction.response.sent[0][1]["embed"].description == "No /say for sam"


def test_event_schedule(storage):
    world = World(storage)
    listen(world, "schedule", "Daily in {server.name}", {"every": "minutes", "minutes": 10})
    start = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    asyncio.run(world.cog.run_schedules(start))  # learns when it is next due
    assert world.channel.sent == []
    asyncio.run(world.cog.run_schedules(start + timedelta(minutes=11)))
    assert world.channel.sent == ["Daily in Server"]


# ---------- module spots through the engine: every spot of every module ----------

SPOTS = [(key, socket_id) for key, spec in builtins.BUILTINS.items() for socket_id in spec["sockets"]]


def customize(world, key, socket_id, rule):
    return store.save(world.storage, world.guild.id, builtins.addon_name(key, socket_id), rule, world.mod.id)


def spot_values(trigger):
    """A sample of the spot's own variables, as a module would pass them."""
    from utils.automations.variables import available

    own = ("var.", "member.", "channel.", "server.", "local.", "message.")
    return {name: f"<{name}>" for name, *_ in available(model.TRIGGERS[trigger].get("provides", [])) if "." in name and not name.startswith(own)}


@pytest.mark.parametrize("key, socket_id", SPOTS, ids=[f"{k}:{s}" for k, s in SPOTS])
def test_module_spot_effect(storage, key, socket_id):
    """A gate decides whether the module acts (Only if: yes acts; Skip when: yes stops it);
    an After spot runs what the server put in it, with the module's variables."""
    world = World(storage)
    trigger = builtins.socket_trigger(key, socket_id)
    spec = model.TRIGGERS[trigger]
    member = world.sam if "member" in spec.get("provides", []) else None
    if builtins.is_gate(trigger):
        assert asyncio.run(hooks.gate(world.bot, world.guild, key, member=member, channel=world.channel)) is True  # nothing in the spot: it acts
        skip = spec.get("mode") == "skip_when"
        saved = None
        for says_yes in (True, False):
            if saved:
                store.delete(world.storage, world.guild.id, saved["id"])
            saved = customize(world, key, socket_id, {"v": 2, "trigger": {"type": trigger, "options": {}},
                                              "nodes": [{"id": "c", "type": "chance", "options": {"percent": 99 if says_yes else 1}}],
                                              "links": [{"from": "c", "port": "out", "to": "trigger", "toPort": "only_if"}]})
            world.cog.engine.rng = NS(randint=lambda a, b: 50, random=lambda: 0.5)
            acts = asyncio.run(hooks.gate(world.bot, world.guild, key, member=member, channel=world.channel))
            assert acts is (says_yes != skip), (trigger, says_yes)
        return
    values = spot_values(trigger)
    shown = " ".join("{" + name + "}" for name in values)  # every variable the module passes shows up
    customize(world, key, socket_id, {"v": 2, "trigger": {"type": trigger, "options": {}},
                                      "nodes": [{"id": "s", "type": "send_message", "options": {"channel": "70", "content": f"after {key} {shown}".strip()}}],
                                      "links": [flow("trigger", "s")]})
    results = world.fire(lambda: hooks.after(world.bot, world.guild, key, socket_id, member=member, channel=world.channel,
                                             values=values, music=key == "music"))
    assert results and results[0]["status"] == "ok", results
    assert world.channel.sent == [f"after {key} {' '.join(values.values())}".strip()]


# ---------- module spots from the module's own code ----------
# Each driver runs one module the way Discord would set it off, with fakes that write
# "acted" in the log when the module does its thing. hooks.gate and hooks.after are
# swapped for recorders, so the test sees whether the module asked its gate, stopped
# when the gate said no, and ran its After spot after acting.

def welcome_member(log):
    """A joining member and a welcome channel (7) whose posts count as the module acting."""
    from test_welcome import FakeText

    async def send(content=None, **kwargs):
        log.append("acted")
        return NS(channel=channel)

    channel = FakeText(send)
    guild = NS(id=1, name="Den", member_count=3, get_channel=lambda cid: channel if cid == 7 else None)
    avatar = NS(url="https://cdn.discordapp.com/a.png")
    return NS(id=5, bot=False, guild=guild, mention="<@5>", display_name="Robin", name="robin", display_avatar=avatar, send=send)


def drive_welcome(storage, log, socket, monkeypatch):
    from cogs.welcome import Welcome

    update_guild_settings(storage, 1, {"welcome_channel_ids": [7], "welcome_styles": ["text"]})
    asyncio.run(Welcome(NS(storage_path=storage)).on_member_join(welcome_member(log)))


def drive_leave(storage, log, socket, monkeypatch):
    from cogs.welcome import Welcome

    update_guild_settings(storage, 1, {"welcome_enabled": False, "leave_enabled": True, "leave_channel_ids": [7]})
    asyncio.run(Welcome(NS(storage_path=storage)).on_member_remove(welcome_member(log)))


def drive_member_roles(storage, log, socket, monkeypatch):
    from cogs.moderation import Moderation
    from test_sticky_roles_gate import Role
    from utils.sticky_roles import save_roles

    regular, bot_top = Role(50, 1), Role(99, 10)

    async def add_roles(*given, reason=None):
        log.append("acted")

    guild = NS(id=1, me=NS(top_role=bot_top), get_role={50: regular}.get)
    member = NS(id=5, bot=False, guild=guild, add_roles=add_roles)
    update_guild_settings(storage, 1, {"sticky_roles": True})
    save_roles(storage, 1, 5, [50])
    cog = Moderation.__new__(Moderation)
    cog.bot = NS(storage_path=storage)
    asyncio.run(cog.on_member_join(member))


def drive_verification(storage, log, socket, monkeypatch):
    import discord

    from cogs.verification import Verification
    from test_verification import Role

    monkeypatch.setattr(discord, "Member", NS)
    verified, top = Role(50, 5), Role(90, 9)

    async def add_roles(role, reason=None):
        log.append("acted")

    async def send_message(text, ephemeral=False):
        pass

    update_guild_settings(storage, 1, {"verify_role_id": "50"})
    guild = NS(id=1, name="G", get_role={50: verified}.get, me=NS(top_role=top, guild_permissions=NS(manage_roles=True)))
    member = NS(id=5, roles=[], add_roles=add_roles, created_at=datetime.now(timezone.utc) - timedelta(days=100))
    asyncio.run(Verification(NS(storage_path=storage)).handle_verify(NS(guild=guild, user=member, response=NS(send_message=send_message))))


def drive_honeypot(storage, log, socket, monkeypatch):
    import discord

    from cogs.honeypot import Honeypot

    monkeypatch.setattr(discord, "Member", NS)

    async def ban(member, reason=None, delete_message_seconds=0):
        log.append("acted")

    async def nothing(*args, **kwargs):
        pass

    update_guild_settings(storage, 1, {"honeypot_channel_id": "7"})
    guild = NS(id=1, owner_id=999, ban=ban, me=NS(top_role=10))
    author = NS(id=5, bot=False, top_role=1, guild_permissions=NS(administrator=False, manage_messages=False, ban_members=False))
    message = NS(guild=guild, author=author, channel=NS(id=7, name="trap"), delete=nothing)
    cog = Honeypot(NS(storage_path=storage, user=NS(id=42), embeds=NS(error_color=None), get_cog=lambda name: None))
    cog.refresh_notice = nothing
    asyncio.run(cog.on_message(message))


def drive_suggestions(storage, log, socket, monkeypatch):
    from cogs.suggestions import Suggestions
    from modfakes import make_bot

    class Board:
        id, mention = 7, "<#7>"

        async def send(self, embed=None, view=None):
            log.append("acted")
            return NS(id=900, jump_url="https://discord.com/channels/1/7/900")

    board = Board()
    update_guild_settings(storage, 1, {"suggestions_channel_id": "7"})
    bot = make_bot(storage)
    bot.get_user = lambda uid: None
    cog = Suggestions(bot)
    cog._channel = lambda guild: board
    interaction = NS(guild=NS(id=1, get_channel=lambda cid: board), user=NS(id=5, display_name="sam", display_avatar=NS(url="https://x/a.png"), mention="<@5>"),
                     channel=board, response=NS(is_done=lambda: False))

    async def answer(*args, **kwargs):
        pass
    bot.embeds.success_interaction = bot.embeds.error_interaction = answer
    asyncio.run(Suggestions.suggest.callback(cog, interaction, "More cats please"))


def drive_automod(storage, log, socket, monkeypatch):
    from test_automod import _cog, _message

    cog, _, _ = _cog(storage, monkeypatch)
    update_guild_settings(storage, 1, {"automod_invites_action": "delete"})
    message, _, _ = _message(storage, "discord.gg/free-nitro")

    async def delete():
        log.append("acted")
    message.delete = delete
    asyncio.run(cog.check(message))


def drive_antiraid(storage, log, socket, monkeypatch):
    from test_antiraid import _world

    cog, member, _ = _world(storage)
    if socket == "locked":  # a raid: the third join inside the window starts a lockdown
        update_guild_settings(storage, 1, {"antiraid_enabled": True, "antiraid_join_limit": 3, "antiraid_window_seconds": 30})
        lock = cog.tracker.lock
        cog.tracker.lock = lambda *args: (log.append("acted"), lock(*args))[1]
        for uid in (1, 2, 3):
            asyncio.run(cog.on_member_join(member(uid)))
        return
    update_guild_settings(storage, 1, {"antiraid_min_account_age_days": 7})
    young = member(5, age_days=1)

    async def kick(reason=None):
        log.append("acted")
    young.kick = kick
    asyncio.run(cog.on_member_join(young))


class _LogChannel:
    """A text channel for the logs, as isinstance(..., discord.TextChannel) checks want."""

    @staticmethod
    def make(log):
        import discord

        class Channel(discord.TextChannel):
            def __init__(self):
                pass

            async def send(self, *args, **kwargs):
                log.append("acted")
        return Channel()


def drive_logging(storage, log, socket, monkeypatch):
    from test_logging_ignores import _message, _user
    from unittest.mock import MagicMock

    from cogs.logging import Logging
    import discord

    channel = _LogChannel.make(log)
    guild = MagicMock()
    guild.id, guild.me = 1111, None
    guild.get_channel = lambda cid: channel if cid == 2222 else None
    update_guild_settings(storage, 1111, {"logging_enabled": True, "logging_channel_id": "2222"})
    bot = MagicMock()
    bot.storage_path = storage
    bot.embeds.create = lambda **kw: discord.Embed(title=kw.get("title"), description=kw.get("description"))
    asyncio.run(Logging(bot).on_message_delete(_message(_user(5555), guild, channel_id=10)))


def _moderation(storage, log):
    from cogs.moderation import Moderation
    from modfakes import make_bot

    cog = Moderation.__new__(Moderation)
    cog.bot = make_bot(storage)
    return cog


def drive_modlog(storage, log, socket, monkeypatch):
    channel = _LogChannel.make(log)
    update_guild_settings(storage, 1, {"mod_log_enabled": True, "mod_log_channel_id": "99"})
    guild = NS(id=1, get_channel=lambda cid: channel if cid == 99 else None)
    target = NS(id=5, mention="<@5>", roles=[], display_name="sam")
    moderator = NS(id=4, mention="<@4>", display_name="mod")
    asyncio.run(_moderation(storage, log)._log_mod_action(guild, event="warn", title="⚠️ Warning", color=None, target=target,
                                                          moderator=moderator, reason="Spam"))


def drive_moderation(storage, log, socket, monkeypatch):
    cog = _moderation(storage, log)

    async def nothing(*args, **kwargs):
        pass

    async def kick(reason=None):
        log.append("acted")
    cog._log_mod_action = cog._try_dm = nothing
    update_guild_settings(storage, 1, {"warn_threshold": 2, "warn_action": "kick"})
    guild = NS(id=1, name="G", me=NS(top_role=10))
    user = NS(id=5, mention="<@5>", top_role=1, kick=kick)
    asyncio.run(cog.escalate_warning(guild, user, 2))


def drive_snipe(storage, log, socket, monkeypatch):
    from cogs import fun as fun_mod
    from cogs.fun import Fun
    from test_snipe import FakeHTTP, make_guild, make_message

    monkeypatch.setattr(fun_mod, "SNIPE_AUDIT_LOG_WAIT_SECONDS", 0)
    fun = Fun(NS(storage_path=storage, http=FakeHTTP()))
    asyncio.run(fun.cog_load())
    asyncio.run(fun.on_message_delete(make_message(make_guild([]))))
    if 7 in fun._snipes:
        log.append("acted")  # kept for /snipe


def drive_music(storage, log, socket, monkeypatch):
    if socket in ("after", "skipped", "queue_ended"):  # the player loop
        from test_music_player import _run, _track

        def setup(h):
            play = h.voice.play

            def playing(source, *, after):
                log.append("acted")
                if socket == "skipped":
                    h.state.skip_requested = True  # someone pressed Skip while it played
                play(source, after=after)
            h.voice.play = playing
        _run([0], [_track("a")], setup)
    elif socket == "cleared":  # Stop: the queue is emptied on purpose
        from test_automations_music import VoiceClient, guild_with_voice, music_cog

        guild, channel = guild_with_voice()
        cog = music_cog(storage, {guild.id: guild})
        guild.voice_client = client = VoiceClient(channel)
        client.playing = True
        stop = client.stop
        client.stop = lambda: (log.append("acted"), stop())[1]

        async def idle(guild_id):
            pass
        cog.schedule_idle_disconnect = idle
        asyncio.run(cog.automation_control(guild, "stop"))
    else:  # left: Discord says the bot is out of voice
        from test_automations_music import guild_with_voice, music_cog

        guild, channel = guild_with_voice()
        cog = music_cog(storage, {guild.id: guild})
        log.append("acted")  # the bot left
        asyncio.run(cog.on_voice_state_update(NS(id=999, guild=guild), NS(channel=channel), NS(channel=None)))


def drive_appeals(storage, log, socket, monkeypatch):
    from test_appeals import AUTH, TestClient, TestServer, _world

    cog, _, _, _ = _world(storage)
    update_guild_settings(storage, 77, {"appeals_enabled": True, "mod_log_channel_id": "99"})
    guild = cog.bot.get_guild(77)

    async def post(embed=None):
        log.append("acted")  # the moderators are told
    guild.get_channel = lambda cid: NS(send=post) if cid == 99 else None

    async def run():
        async with TestClient(TestServer(cog.build_app())) as client:
            await client.post("/v1/guilds/77/appeal", headers=AUTH, json={"user_id": "5", "user_name": "banned#1", "answers": ["I was rude", "", ""]})
    asyncio.run(run())


def drive_starboard(storage, log, socket, monkeypatch):
    import discord

    from cogs.starboard import Starboard
    from modfakes import make_bot

    class Board(discord.TextChannel):
        id = 8

        def __init__(self):
            pass

        async def send(self, content=None, embed=None):
            log.append("acted")
            return NS(id=901, jump_url="https://discord.com/channels/1/8/901")

    author = NS(id=5, display_name="sam", display_avatar=NS(url="https://x/a.png"), name="sam")
    source = NS(id=7, mention="<#7>", name="general")
    message = NS(id=500, author=author, channel=source, content="a good one", attachments=[], embeds=[], jump_url="https://x/500",
                 reactions=[NS(emoji="⭐", count=3)], created_at=datetime.now(timezone.utc))

    async def fetch_message(mid):
        return message
    source.fetch_message = fetch_message
    update_guild_settings(storage, 1, {"starboard_enabled": True, "starboard_channel_id": "8", "starboard_threshold": 3})
    asyncio.run(Starboard(make_bot(storage))._sync_post(NS(id=1), Board(), source, 500, "⭐"))


def drive_tempvoice(storage, log, socket, monkeypatch):
    from test_tempvoice import _world

    cog, hub, member, state, channels, created, deleted = _world(storage)
    guild = cog.bot.get_guild(1)
    make = guild.create_voice_channel

    async def create_voice_channel(*args, **kwargs):
        log.append("acted")
        return await make(*args, **kwargs)
    guild.create_voice_channel = create_voice_channel
    robin = member(5)
    asyncio.run(cog.on_voice_state_update(robin, state(None), state(hub)))
    if socket == "removed":  # the room empties and is deleted
        log.clear()
        room = robin.channel
        delete = room.delete

        async def gone(reason=None):
            log.append("acted")
            await delete(reason=reason)
        room.delete = gone
        room.members.clear()
        asyncio.run(cog.on_voice_state_update(robin, state(room), state(None)))


DRIVERS = {"welcome": drive_welcome, "leave": drive_leave, "member_roles": drive_member_roles, "verification": drive_verification,
           "honeypot": drive_honeypot, "suggestions": drive_suggestions, "automod": drive_automod, "antiraid": drive_antiraid,
           "logging": drive_logging, "moderation": drive_moderation, "modlog": drive_modlog, "snipe": drive_snipe, "music": drive_music,
           "appeals": drive_appeals, "starboard": drive_starboard, "tempvoice": drive_tempvoice}
# the spots each driver knows how to reach (a spot added to a module later fails until its driver learns it)
DRIVEN = {"welcome": ("gate", "after"), "leave": ("gate", "after"), "member_roles": ("gate", "after"), "verification": ("gate", "after"),
          "honeypot": ("gate", "after"), "suggestions": ("gate", "after"), "automod": ("gate", "after"), "antiraid": ("gate", "after", "locked"),
          "logging": ("gate",), "moderation": ("gate", "after"), "modlog": ("gate",), "snipe": ("gate",),
          "music": ("after", "skipped", "queue_ended", "cleared", "left"), "appeals": ("after",), "starboard": ("gate", "after"),
          "tempvoice": ("gate", "after", "removed")}


@pytest.mark.parametrize("key, socket_id", SPOTS, ids=[f"{k}:{s}" for k, s in SPOTS])
def test_module_reaches_its_spots(storage, monkeypatch, key, socket_id):
    """The module asks its gate before it acts and does nothing when the gate says no;
    its After spots run after it acted."""
    if key not in DRIVERS:
        pytest.fail(f"no driver for the {key} module in test_node_events.py DRIVERS")
    if socket_id not in DRIVEN[key]:
        pytest.fail(f"the {key} module's {socket_id} spot isn't driven yet: teach drive_{key} that case, then add it to DRIVEN")
    trigger = builtins.socket_trigger(key, socket_id)
    answers = (True, False) if builtins.is_gate(trigger) else (True,)
    for answer in answers:
        log = []

        async def gate(bot, guild, builtin, **kwargs):
            log.append(f"gate:{builtin}")
            return answer

        def after(bot, guild, builtin, socket="after", **kwargs):
            log.append(f"after:{builtin}:{socket}")

        monkeypatch.setattr(hooks, "gate", gate)
        monkeypatch.setattr(hooks, "after", after)
        place = storage / f"{socket_id}-{answer}"
        place.mkdir()
        DRIVERS[key](place, log, socket_id, monkeypatch)
        if builtins.is_gate(trigger) and answer:
            assert log[0] == f"gate:{key}" and "acted" in log, log
        elif builtins.is_gate(trigger):
            assert log == [f"gate:{key}"], f"the {key} module acted although its gate said no: {log}"
        else:
            spot = f"after:{key}:{socket_id}"
            assert "acted" in log and spot in log, log
            assert log.index(spot) > log.index("acted"), f"{key}: the {socket_id} spot ran before the module acted: {log}"
