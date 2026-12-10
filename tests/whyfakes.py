"""Small servers built from real discord.py roles, overwrites and channels, so
permission answers can be checked against discord.py's own permissions_for."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace as NS

import discord
from discord.abc import _Overwrites
from discord.utils import SnowflakeList

P = discord.Permissions

EVERYONE_DEFAULT = P(view_channel=True, send_messages=True, read_message_history=True, add_reactions=True,
                     embed_links=True, attach_files=True, connect=True, speak=True, use_application_commands=True,
                     send_messages_in_threads=True)


class World:
    def __init__(self, guild_id: int = 1000, owner_id: int = 1, everyone: P | None = None):
        self.guild = NS(id=guild_id, owner_id=owner_id, name="Test", roles=[], channels=[], members=[],
                        _state=NS(self_id=999), me=None)
        self.guild.get_role = lambda rid: next((r for r in self.guild.roles if r.id == rid), None)
        self.guild.get_member = lambda mid: next((m for m in self.guild.members if m.id == mid), None)
        self.guild.get_channel = lambda cid: next((c for c in self.guild.channels if c.id == cid), None)
        self.guild.get_thread = lambda cid: None
        self._next = guild_id + 1
        self.everyone = self.role("@everyone", everyone if everyone is not None else EVERYONE_DEFAULT, position=0, role_id=guild_id)
        self.guild.default_role = self.everyone

    def _id(self) -> int:
        self._next += 1
        return self._next

    def role(self, name: str, perms: P | None = None, *, position: int = 1, managed: bool = False, role_id: int | None = None) -> discord.Role:
        data = {"id": role_id or self._id(), "name": name, "permissions": str((perms or P.none()).value), "position": position, "managed": managed}
        role = discord.Role(guild=self.guild, state=NS(), data=data)
        self.guild.roles.append(role)
        return role

    def member(self, name: str, *roles: discord.Role, timed_out: bool = False, bot: bool = False, member_id: int | None = None) -> "FakeMember":
        member = FakeMember(member_id or self._id(), name, self.everyone, list(roles), self.guild, timed_out=timed_out, bot=bot)
        self.guild.members.append(member)
        if bot:
            self.guild.me = member
        return member

    def _channel(self, cls, name: str, overwrites, category=None):
        channel = object.__new__(cls)
        channel.id = self._id()
        channel.name = name
        channel.guild = self.guild
        channel._state = self.guild._state
        channel.category_id = getattr(category, "id", None)
        channel._overwrites = [_ow(target, ow) for target, ow in (overwrites or {}).items()]
        self.guild.channels.append(channel)
        return channel

    def text(self, name: str, overwrites=None, category=None) -> discord.TextChannel:
        return self._channel(discord.TextChannel, name, overwrites, category)

    def voice(self, name: str, overwrites=None, category=None) -> discord.VoiceChannel:
        return self._channel(discord.VoiceChannel, name, overwrites, category)

    def category(self, name: str, overwrites=None) -> discord.CategoryChannel:
        return self._channel(discord.CategoryChannel, name, overwrites)


def _ow(target, overwrite: discord.PermissionOverwrite) -> _Overwrites:
    allow, deny = overwrite.pair()
    kind = 0 if isinstance(target, discord.Role) else 1
    return _Overwrites({"id": target.id, "allow": str(allow.value), "deny": str(deny.value), "type": kind})


class FakeMember:
    def __init__(self, member_id, name, everyone, roles, guild, *, timed_out=False, bot=False):
        self.id, self.name, self.display_name, self.guild, self.bot = member_id, name, name, guild, bot
        self._everyone = everyone
        self._extra = roles
        self._roles = SnowflakeList([r.id for r in roles])
        self.timed_out_until = discord.utils.utcnow() + dt.timedelta(hours=1) if timed_out else None
        self.mention = f"<@{member_id}>"

    @property
    def roles(self):
        return [self._everyone, *sorted(self._extra, key=lambda r: r.position)]

    @property
    def top_role(self):
        return max(self.roles, key=lambda r: r.position)

    @property
    def guild_permissions(self):
        if self.guild.owner_id == self.id:
            return P.all()
        value = 0
        for role in self.roles:
            value |= role.permissions.value
        perms = P(value)
        return P.all() if perms.administrator else perms

    def is_timed_out(self):
        return self.timed_out_until is not None and self.timed_out_until > discord.utils.utcnow()

    def add(self, role):
        self._extra.append(role)
        self._roles = SnowflakeList([r.id for r in self._extra])

    def __str__(self):
        return self.name
