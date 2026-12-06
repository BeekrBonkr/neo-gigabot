"""Member roles: when the server's "Only give roles back if" says no, every stored
role is kept for next time, including ones the bot can't give right now."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from utils.automations import hooks
from utils.settings import update_guild_settings
from utils.sticky_roles import pop_roles as pop_sticky_roles
from utils.sticky_roles import save_roles as save_sticky_roles


class Role:
    def __init__(self, rid, rank):
        self.id, self.rank, self.permissions = rid, rank, SimpleNamespace(value=0)

    def __lt__(self, other):
        return self.rank < other.rank

    def __eq__(self, other):
        return isinstance(other, Role) and other.id == self.id

    __hash__ = object.__hash__


def test_a_gate_saying_no_keeps_every_stored_role(storage, monkeypatch):
    from cogs.moderation import Moderation

    regular, above_bot, bot_top = Role(50, 1), Role(60, 20), Role(99, 10)
    roles = {50: regular, 60: above_bot}
    added = []

    async def add_roles(*given, reason=None):
        added.extend(given)

    async def say_no(*args, **kwargs):
        return False

    guild = SimpleNamespace(id=1, me=SimpleNamespace(top_role=bot_top), get_role=roles.get)
    member = SimpleNamespace(id=5, bot=False, guild=guild, add_roles=add_roles)
    update_guild_settings(storage, 1, {"sticky_roles": True})
    save_sticky_roles(storage, 1, 5, [50, 60])
    monkeypatch.setattr(hooks, "gate", say_no)
    cog = Moderation.__new__(Moderation)
    cog.bot = SimpleNamespace(storage_path=storage)
    asyncio.run(cog.on_member_join(member))
    assert added == [] and sorted(pop_sticky_roles(storage, 1, 5)) == [50, 60]
