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
        def __init__(self, cid, category=None, overwrites=None, name="room"):
            self.id, self.category, self.members, self.name, self.user_limit = cid, category, [], name, 0
            self.overwrites, self.sent, self.edits = dict(overwrites or {}), [], []
            self.guild = guild
            channels[cid] = self

        def overwrites_for(self, target):
            import discord
            return self.overwrites.get(target, discord.PermissionOverwrite())

        async def send(self, *args, **kwargs):
            self.sent.append((args, kwargs))
            return SimpleNamespace(id=900 + len(self.sent))

        async def edit(self, **kwargs):
            self.edits.append(kwargs)
            if "overwrites" in kwargs:
                self.overwrites = dict(kwargs["overwrites"])
            for key in ("name", "user_limit"):
                if key in kwargs:
                    setattr(self, key, kwargs[key])

        def get_partial_message(self, message_id):
            async def edit(**kwargs):
                self.sent.append((("edit", message_id), kwargs))
            return SimpleNamespace(edit=edit)

        async def delete(self, reason=None):
            deleted.append(self.id)
            channels.pop(self.id, None)

    async def create_voice_channel(name, category=None, overwrites=None, user_limit=0, reason=None):
        channel = Channel(100 + len(created), category, overwrites, name)
        created.append((name, user_limit, category))
        return channel

    people = {}
    guild = SimpleNamespace(id=1, me=Person(), get_channel=channels.get, create_voice_channel=create_voice_channel, get_member=people.get,
                            default_role=Person())
    hub = Channel(50, category="Voice")

    def member(uid, name="Robin", bot=False, can_move=True):
        async def move_to(channel, reason=None):
            if not can_move:
                import discord
                raise discord.HTTPException(SimpleNamespace(status=400, reason="x"), "not connected")
            me.channel = channel
            channel.members.append(me)

        me = Person()  # hashable, because the member is a key in the channel's permission overwrites
        me.__dict__.update(id=uid, bot=bot, display_name=name, name=name.lower(), guild=guild, move_to=move_to, channel=None, mention=f"<@{uid}>")
        people[uid] = me
        return me

    cog = TempVoice(SimpleNamespace(storage_path=storage, get_guild=lambda gid: guild if gid == 1 else None))
    update_guild_settings(storage, 1, {"tempvoice_hub_channel_id": "50", "tempvoice_user_limit": 4, "tempvoice_grace_seconds": 0})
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


def _grace(storage, seconds):
    update_guild_settings(storage, 1, {"tempvoice_grace_seconds": seconds})


def test_a_new_room_gets_its_info_message_with_buttons_and_the_owner_can_manage_permissions(storage):
    cog, hub, member, state, channels, created, deleted = _world(storage)
    robin = member(5)
    asyncio.run(cog.on_voice_state_update(robin, state(None), state(hub)))
    room = robin.channel
    assert room.overwrites[robin].manage_roles is True and room.overwrites[robin].manage_channels is True
    (args, kwargs), = room.sent
    assert args == ("<@5>",) and "belongs to <@5>" in kwargs["embed"].description
    ids = [item.custom_id for item in kwargs["view"].children]
    assert ids == ["tvroom:lock:100", "tvroom:hide:100", "tvroom:limit:100", "tvroom:rename:100", "tvroom:give:100"]
    assert store.get(storage, 100)["info_message_id"] == 901


def test_an_empty_room_waits_out_the_grace_period_and_coming_back_keeps_it(storage):
    cog, hub, member, state, channels, created, deleted = _world(storage)
    _grace(storage, 1)
    robin = member(5)

    async def scenario():
        await cog.on_voice_state_update(robin, state(None), state(hub))
        room = robin.channel
        room.members.clear()
        await cog.on_voice_state_update(robin, state(room), state(None))
        assert deleted == []                                   # not right away
        await asyncio.sleep(0.3)
        room.members.append(robin)
        await cog.on_voice_state_update(robin, state(None), state(room))   # back in time
        await asyncio.sleep(1.1)
        assert deleted == []
        room.members.clear()
        await cog.on_voice_state_update(robin, state(room), state(None))
        await asyncio.sleep(1.2)
        assert deleted == [100] and store.get(storage, 100) is None

    asyncio.run(scenario())


def test_when_the_owner_leaves_the_room_passes_on_after_the_grace_period_unless_they_return(storage):
    cog, hub, member, state, channels, created, deleted = _world(storage)
    _grace(storage, 1)
    robin, sam = member(5), member(6, "Sam")

    async def scenario():
        await cog.on_voice_state_update(robin, state(None), state(hub))
        room = robin.channel
        room.members.append(sam)
        # Robin leaves and comes back in time: still Robin's
        room.members.remove(robin)
        await cog.on_voice_state_update(robin, state(room), state(None))
        await asyncio.sleep(0.2)
        room.members.append(robin)
        await cog.on_voice_state_update(robin, state(None), state(room))
        await asyncio.sleep(1.1)
        assert store.get(storage, 100)["owner_id"] == 5
        # Robin leaves for good: Sam gets it, with the owner's permissions
        room.members.remove(robin)
        await cog.on_voice_state_update(robin, state(room), state(None))
        await asyncio.sleep(1.2)
        assert store.get(storage, 100)["owner_id"] == 6
        assert room.overwrites[sam].manage_roles is True and robin not in room.overwrites
        assert any("<@6> this room is yours now" in (args[0] if args else "") for args, _ in room.sent)
        assert deleted == []

    asyncio.run(scenario())


class _Response:
    def __init__(self):
        self.sent, self.modal = [], None

    async def send_message(self, text=None, **kwargs):
        self.sent.append(text)

    async def send_modal(self, modal):
        self.modal = modal

    async def defer(self, **kwargs):
        pass

    def is_done(self):
        return False  # lenient: answers after a defer still land in `sent`


def test_only_the_owner_or_staff_use_the_buttons_and_lock_closes_the_room_to_everyone(storage):
    import discord

    cog, hub, member, state, channels, created, deleted = _world(storage)
    robin, sam = member(5), member(6, "Sam")
    sam.guild_permissions = discord.Permissions.none()
    asyncio.run(cog.on_voice_state_update(robin, state(None), state(hub)))
    room = robin.channel
    guild = robin.guild

    def press(user, action):
        interaction = SimpleNamespace(guild=guild, user=user, response=_Response())
        asyncio.run(cog.button(interaction, 100, action))
        return interaction.response

    assert "Only <@5>" in press(sam, "lock").sent[0] and room.edits == []
    assert press(robin, "lock").sent == ["Locked: nobody new can join (people already in stay)."]
    assert room.overwrites[guild.default_role].connect is False
    assert press(robin, "lock").sent == ["Unlocked."] and room.overwrites[guild.default_role].connect is None
    assert isinstance(press(robin, "rename").modal, discord.ui.Modal)
    assert press(robin, "give").sent == ["Nobody else is in the room to give it to."]
