from __future__ import annotations

import asyncio
from types import SimpleNamespace

from cogs.tempvoice import TempVoice, channel_name
from utils import tempvoice as store
from utils.settings import update_guild_settings


def test_channel_names_come_from_the_template_and_fit_discords_limit():
    member = SimpleNamespace(display_name="Robin", name="robin")
    assert channel_name("{name}'s channel", member) == "Robin's channel" and channel_name("🎧 {user}", member) == "🎧 robin"
    assert channel_name("", member) == "Robin's channel" and channel_name("   ", member) == "Robin's channel"
    assert len(channel_name("x" * 500, member)) == 100


class Person:
    pass


def _world(storage):
    channels, created, deleted = {}, [], []

    class Channel:
        def __init__(self, cid, category=None):
            self.id, self.category, self.members = cid, category, []
            channels[cid] = self

        async def delete(self, reason=None):
            deleted.append(self.id)
            channels.pop(self.id, None)

    async def create_voice_channel(name, category=None, overwrites=None, user_limit=0, reason=None):
        channel = Channel(100 + len(created), category)
        created.append((name, user_limit, category))
        return channel

    guild = SimpleNamespace(id=1, me=object(), get_channel=channels.get, create_voice_channel=create_voice_channel)
    hub = Channel(50, category="Voice")

    def member(uid, name="Robin", bot=False, can_move=True):
        async def move_to(channel, reason=None):
            if not can_move:
                import discord
                raise discord.HTTPException(SimpleNamespace(status=400, reason="x"), "not connected")
            me.channel = channel
            channel.members.append(me)

        me = Person()  # hashable, because the member is a key in the channel's permission overwrites
        me.__dict__.update(id=uid, bot=bot, display_name=name, name=name.lower(), guild=guild, move_to=move_to, channel=None)
        return me

    cog = TempVoice(SimpleNamespace(storage_path=storage, get_guild=lambda gid: guild if gid == 1 else None))
    update_guild_settings(storage, 1, {"tempvoice_hub_channel_id": "50", "tempvoice_user_limit": 4})
    state = lambda channel: SimpleNamespace(channel=channel)  # noqa: E731
    return cog, hub, member, state, channels, created, deleted


def test_joining_the_hub_creates_a_channel_and_emptying_it_deletes_it(storage):
    cog, hub, member, state, channels, created, deleted = _world(storage)
    robin = member(5)
    asyncio.run(cog.on_voice_state_update(robin, state(None), state(hub)))
    assert created == [("Robin's channel", 4, "Voice")] and robin.channel.id == 100 and store.get(storage, 100)["owner_id"] == 5
    asyncio.run(cog.on_voice_state_update(robin, state(hub), state(robin.channel)))   # the move itself: nothing new
    assert len(created) == 1 and deleted == []
    mine = robin.channel
    mine.members.clear()
    asyncio.run(cog.on_voice_state_update(robin, state(mine), state(None)))
    assert deleted == [100] and store.get(storage, 100) is None


def test_one_channel_per_member_bots_and_other_channels_are_ignored(storage):
    cog, hub, member, state, channels, created, deleted = _world(storage)
    robin = member(5)
    asyncio.run(cog.on_voice_state_update(robin, state(None), state(hub)))
    asyncio.run(cog.on_voice_state_update(robin, state(robin.channel), state(hub)))   # back in the hub: sent to the channel they have
    assert len(created) == 1 and robin.channel.id == 100
    asyncio.run(cog.on_voice_state_update(member(6, bot=True), state(None), state(hub)))
    other = SimpleNamespace(id=60, members=[], category=None)
    asyncio.run(cog.on_voice_state_update(member(7), state(None), state(other)))
    asyncio.run(cog.on_voice_state_update(member(7), state(other), state(None)))      # an ordinary empty channel is never deleted
    assert len(created) == 1 and deleted == []


def test_a_channel_nobody_could_be_moved_into_is_cleaned_up_and_restarts_sweep_empties(storage):
    cog, hub, member, state, channels, created, deleted = _world(storage)
    asyncio.run(cog.on_voice_state_update(member(8, can_move=False), state(None), state(hub)))
    assert deleted == [100] and store.all_channels(storage) == []
    robin = member(5)
    asyncio.run(cog.on_voice_state_update(robin, state(None), state(hub)))
    robin.channel.members.clear()                       # emptied while the bot was down
    store.add(storage, 999, 1, 5)                       # and one whose channel is already gone
    asyncio.run(cog.on_ready())
    assert 101 in deleted and store.all_channels(storage) == []


def test_a_new_channel_keeps_the_restrictions_of_the_hub_it_came_from(storage):
    import discord

    cog, hub, member, state, channels, created, deleted = _world(storage)
    sent = {}
    everyone, verified = object(), object()
    hub.overwrites = {
        everyone: discord.PermissionOverwrite(view_channel=False, connect=False),
        verified: discord.PermissionOverwrite(view_channel=True, connect=True),
    }
    guild = hub_guild = cog.bot.get_guild(1)
    make = guild.create_voice_channel

    async def create_voice_channel(name, overwrites=None, **kwargs):
        sent.update(overwrites)
        return await make(name, overwrites=overwrites, **kwargs)

    hub_guild.create_voice_channel = create_voice_channel
    robin = member(7)
    asyncio.run(cog.create_for(robin, hub))
    assert sent[everyone].view_channel is False and sent[everyone].connect is False and sent[verified].connect is True
    assert sent[robin].manage_channels is True and sent[guild.me].view_channel is True


def test_a_room_nobody_could_be_moved_into_fires_no_after_spots(storage, monkeypatch):
    from utils.automations import hooks

    cog, hub, member, state, channels, created, deleted = _world(storage)
    afters = []
    monkeypatch.setattr(hooks, "after", lambda bot, guild, key, socket="after", **k: afters.append(socket))
    asyncio.run(cog.on_voice_state_update(member(8, can_move=False), state(None), state(hub)))
    assert deleted == [100] and afters == []  # its "made" spot never ran, so neither does "removed"
    robin = member(5)
    asyncio.run(cog.on_voice_state_update(robin, state(None), state(hub)))
    mine = robin.channel
    mine.members.clear()
    asyncio.run(cog.on_voice_state_update(robin, state(mine), state(None)))
    assert afters == ["after", "removed"]


def test_a_long_rate_limit_tells_the_person_in_the_hub_once_and_stops_asking_discord(storage, caplog):
    import discord

    cog, hub, member, state, channels, created, deleted = _world(storage)
    tries, said = [], []

    async def limited(name, **kwargs):
        tries.append(name)
        raise discord.RateLimited(51421.0)

    async def send(text, allowed_mentions=None, delete_after=None):
        said.append((text, delete_after))

    hub.guild = None
    hub.send = send
    robin = member(5)
    robin.mention = "<@5>"
    robin.guild.create_voice_channel = limited
    robin.guild.name = "Dev"
    with caplog.at_level("WARNING"):
        asyncio.run(cog.on_voice_state_update(robin, state(None), state(hub)))
    assert tries == ["Robin's channel"] and created == []
    assert len(said) == 1 and "<@5>" in said[0][0] and "about 14 hours" in said[0][0] and said[0][1] == 120
    assert not any(r.levelname == "ERROR" for r in caplog.records) and "rate-limited" in caplog.text
    # leaving and joining again tries again (discord.py answers from its own bucket), but the note is not repeated within 10 minutes
    asyncio.run(cog.on_voice_state_update(robin, state(hub), state(None)))
    asyncio.run(cog.on_voice_state_update(robin, state(None), state(hub)))
    assert len(tries) == 2 and len(said) == 1

