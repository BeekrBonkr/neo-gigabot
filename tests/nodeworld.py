"""A small fake server for the node catalog tests (test_node_catalog.py,
test_node_events.py): every Discord call an action can make is recorded, so
each test can say what the block did."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import discord

from modfakes import Member, Role, make_bot, make_guild
from utils.automations import store
from utils.settings import update_guild_settings

ADMIN = discord.Permissions(administrator=True)


class Channel:
    def __init__(self, channel_id, name, guild=None, *, voice=False, category=False):
        self.id, self.name, self.mention, self.guild = channel_id, name, f"<#{channel_id}>", guild
        self.type = discord.ChannelType.category if category else discord.ChannelType.voice if voice else discord.ChannelType.text
        self.category_id, self.category, self.topic, self.slowmode_delay = 300, None, "", 0
        self.sent, self.calls, self.members = [], [], []
        self.overwrites = {}
        if voice:
            self.bitrate, self.user_limit = 64000, 0

    def is_nsfw(self):
        return False

    def permissions_for(self, member):
        if member.guild_permissions.administrator:  # as in Discord: an administrator has everything in every channel
            return discord.Permissions.all()
        allowed = discord.Permissions(member.guild_permissions.value | discord.Permissions(
            view_channel=True, send_messages=True, read_message_history=True, connect=True, speak=True).value)
        for name in getattr(self, "denied", {}).get(member.id, ()):  # a permission overwrite taking something away here
            setattr(allowed, name, False)
        return allowed

    async def delete(self, reason=None):
        self.calls.append(("delete", reason))
        if getattr(self, "refuse_code", None):
            raise discord.HTTPException(NS(status=400, reason="Bad Request"), {"code": self.refuse_code, "message": "Cannot delete a channel required for Community Servers"})
        self.deleted = True

    async def send(self, content=None, embed=None, allowed_mentions=None, **kwargs):
        self.sent.append(content if embed is None else (content, embed))
        return NS(id=900 + len(self.sent), channel=self, content=content)

    async def edit(self, reason=None, **changes):
        self.calls.append(("edit", changes))
        for key, value in changes.items():
            setattr(self, key, value)

    def overwrites_for(self, target):
        return self.overwrites.get(target.id, discord.PermissionOverwrite())

    async def set_permissions(self, target, overwrite=None, reason=None):
        self.overwrites[target.id] = overwrite
        self.calls.append(("permissions", target.id, overwrite.send_messages))

    async def purge(self, limit=100, check=None, reason=None):
        gone = [NS(pinned=False) for _ in range(limit)]
        self.calls.append(("purge", limit))
        return gone

    async def fetch_message(self, message_id):
        raise discord.NotFound(NS(status=404, reason="gone"), "Unknown Message")

    def __str__(self):
        return self.name


class Message:
    def __init__(self, message_id, author, channel, content="hello there"):
        self.id, self.author, self.channel, self.content = message_id, author, channel, content
        self.attachments, self.mentions, self.pinned, self.calls = [], [], False, []
        self.guild = channel.guild
        self.jump_url = f"https://discord.com/channels/4242/{channel.id}/{message_id}"
        self.created_at = datetime.now(timezone.utc)

    async def reply(self, content=None, embed=None, allowed_mentions=None):
        self.calls.append(("reply", content))
        return NS(id=self.id + 1, channel=self.channel)

    async def add_reaction(self, emoji):
        self.calls.append(("react", emoji))

    async def delete(self):
        self.calls.append(("delete",))

    async def create_thread(self, name, reason=None):
        self.calls.append(("thread", name))

    async def publish(self):
        self.calls.append(("publish",))

    async def pin(self, reason=None):
        self.calls.append(("pin",))

    async def unpin(self, reason=None):
        self.calls.append(("unpin",))

    async def edit(self, content=None, allowed_mentions=None):
        self.calls.append(("edit", content))

    async def clear_reactions(self):
        self.calls.append(("clear",))

    async def clear_reaction(self, emoji):
        self.calls.append(("clear", emoji))


class Person(Member):
    """A member every member block can act on."""

    def __init__(self, member_id, name, roles):
        super().__init__(member_id, name, roles)
        self.display_name, self.nick, self.voice, self.timed_out_until = name, None, None, None
        self.created_at = datetime.now(timezone.utc) - timedelta(days=400)
        self.joined_at = datetime.now(timezone.utc) - timedelta(days=3)
        self.premium_since, self.calls = None, []

    async def edit(self, reason=None, **changes):
        self.calls.append(("edit", changes))
        for key, value in changes.items():
            setattr(self, key, value)

    async def timeout(self, until, reason=None):
        self.calls.append(("timeout", until))
        self.timed_out_until = None if until is None else datetime.now(timezone.utc) + until

    async def move_to(self, channel, reason=None):
        self.calls.append(("move", getattr(channel, "id", None)))

    async def send(self, content=None, embed=None, allowed_mentions=None, **kwargs):
        self.dms.append(content if embed is None else embed)


class World:
    """One server: the bot, a moderator who saves the automations (admin, so no
    permission check gets in the way), Sam the member, a text channel, a voice
    channel and a log channel."""

    def __init__(self, storage):
        from cogs.automations import Automations

        self.storage = storage
        everyone = Role(4242, "@everyone", 0, default=True)
        self.low, mods, self.top, bot_role = Role(1, "Low", 1), Role(2, "Mods", 5, ADMIN), Role(3, "Top", 9), Role(8, "Bot", 8, ADMIN)
        bot_member = Member(999, "bot", [everyone, bot_role], bot=True)
        bot_member.display_name = "bot"
        self.mod = Person(10, "mod", [everyone, mods])
        self.sam = Person(20, "sam", [everyone])
        self.guild = guild = make_guild(bot_member, self.mod, self.sam, roles=(everyone, self.low, mods, self.top, bot_role))
        self.channel = Channel(70, "general", guild)
        self.voice = Channel(80, "lounge", guild, voice=True)
        self.log = Channel(90, "log", guild)
        self.category = Channel(300, "Rooms", guild, category=True)
        self.channels = {c.id: c for c in (self.channel, self.voice, self.log, self.category)}
        self.created = []  # (kind, name, what it was made with) for each channel a block created
        guild.create_text_channel = self._creator("text")
        guild.create_voice_channel = self._creator("voice")
        guild.create_category = self._creator("category")
        guild.get_channel = self.channels.get
        guild.get_thread = lambda cid: None
        guild.member_count, guild.premium_tier, guild.premium_subscription_count = 3, 0, 0
        guild.channels, guild.roles = list(self.channels.values()), [everyone, self.low, mods, self.top, bot_role]
        guild.text_channels, guild.voice_channels, guild.stage_channels = [self.channel, self.log], [self.voice], []
        guild.icon, guild.voice_client = None, None
        self.bot = bot = make_bot(storage)
        bot.guilds = [guild]
        bot.get_guild = lambda gid: guild if gid == guild.id else None
        bot.dispatched = []
        self.cogs = {}
        bot.get_cog = self.cogs.get
        bot.dispatch = self._dispatch
        update_guild_settings(storage, guild.id, {"automations_enabled": True, "logging_channel_id": str(self.log.id)})
        self.cog = Automations(bot)
        self.cogs["Automations"] = self.cog

    def _creator(self, kind):
        async def create(name, **made_with):
            channel = Channel(600 + len(self.created), name.lower().replace(" ", "-") if kind == "text" else name, self.guild,
                              voice=kind == "voice", category=kind == "category")
            channel.topic, channel.made_with = made_with.get("topic") or "", made_with
            self.channels[channel.id] = channel
            self.created.append((kind, channel.name, made_with))
            return channel
        return create

    def _dispatch(self, name, *args, **kwargs):
        self.bot.dispatched.append((name, args, kwargs))

    def message(self, content="hello there", author=None, message_id=500):
        return Message(message_id, author or self.sam, self.channel, content)

    def save(self, rule, name="Test"):
        return store.save(self.storage, self.guild.id, name, rule, self.mod.id)

    def process(self, event):
        """Runs every automation that listens for this event, as the bot would."""
        return asyncio.run(self.cog.engine.process(event))

    def fire(self, action):
        """Runs `action` (a coroutine, or a call that may give one) as discord.py would: what it
        dispatches goes to the automations cog's listeners, and every event that reaches the engine
        is run. Gives the run results."""
        events, original = [], self.cog.engine.dispatch
        self.cog.engine.dispatch = events.append

        async def go():
            outcome = action() if callable(action) else action
            if asyncio.iscoroutine(outcome):
                await outcome
            while self.bot.dispatched:
                name, args, kwargs = self.bot.dispatched.pop(0)
                if name == "automation_hook":
                    await self.cog.on_automation_hook(*args, **kwargs)
                elif name == "automation_command":
                    await self.cog.on_automation_command(*args, **kwargs)
            results = []
            for event in events:  # a run can add events of its own (a broadcast): they run too
                results += await self.cog.engine.process(event)
            return results
        try:
            return asyncio.run(go())
        finally:
            self.cog.engine.dispatch = original


def command_use(world, name="say", options=(), member=None):
    """Someone using /name with these (option, value) pairs: the interaction and command the cog's hooks get."""
    from modfakes import make_interaction

    interaction = make_interaction(world.guild, member or world.sam, world.channel)
    interaction.extras, interaction.namespace, interaction.data = {}, list(options), {"options": []}
    command = NS(qualified_name=name, name=name, parent=None, parameters=[], extras={})
    return interaction, command
