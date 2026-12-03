"""/snipe keeps only messages people deleted themselves (audit F-28): not
what the bot deleted, nor what a moderator removed (seen in the audit log
when the bot can read it)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import discord
import pytest

from cogs import fun as fun_mod
from cogs.fun import Fun

GUILD_ID = 4242
AUTHOR_ID = 11


class FakeHTTP:
    def __init__(self) -> None:
        self.deleted: list[tuple[int, int]] = []

    async def delete_message(self, channel_id, message_id, *, reason=None):
        self.deleted.append((channel_id, message_id))


def entry(entry_id, *, target=AUTHOR_ID, channel=7, count=1, age=0.0):
    return SimpleNamespace(
        id=entry_id, target=SimpleNamespace(id=target), extra=SimpleNamespace(channel=SimpleNamespace(id=channel), count=count),
        created_at=discord.utils.utcnow() - timedelta(seconds=age),
    )


def make_guild(entries=None, *, audit_log=True):
    def audit_logs(limit, action):
        async def gen():
            for item in entries or []:
                yield item
        return gen()

    me = SimpleNamespace(guild_permissions=SimpleNamespace(view_audit_log=audit_log))
    return SimpleNamespace(id=GUILD_ID, me=me, audit_logs=audit_logs)


def make_message(guild, message_id=100, content="oops"):
    author = SimpleNamespace(id=AUTHOR_ID, bot=False, display_avatar=SimpleNamespace(url="https://cdn.discordapp.com/a.png"), __str__=lambda: "robin")
    return SimpleNamespace(id=message_id, author=author, guild=guild, channel=SimpleNamespace(id=7), content=content, attachments=[])


@pytest.fixture()
def cog(storage, monkeypatch):
    monkeypatch.setattr(fun_mod, "SNIPE_AUDIT_LOG_WAIT_SECONDS", 0)
    bot = SimpleNamespace(storage_path=storage, http=FakeHTTP())
    fun = Fun(bot)
    asyncio.run(fun.cog_load())
    return fun


def test_a_message_the_author_deleted_is_kept(cog):
    asyncio.run(cog.on_message_delete(make_message(make_guild([]))))
    assert cog._snipes[7]["content"] == "oops"


def test_a_message_the_bot_deleted_is_not_kept_even_without_the_audit_log(cog):
    asyncio.run(cog.bot.http.delete_message(7, 100, reason="automod"))  # any cog deleting through discord.py
    assert cog.bot.http.deleted == [(7, 100)]
    asyncio.run(cog.on_message_delete(make_message(make_guild(audit_log=False))))
    assert 7 not in cog._snipes


def test_a_message_a_moderator_deleted_is_not_kept(cog):
    asyncio.run(cog.on_message_delete(make_message(make_guild([entry(1)]))))
    assert 7 not in cog._snipes


def test_repeat_deletes_folded_into_an_old_entry_are_caught_by_its_count(cog):
    old = entry(1, count=1, age=600)
    asyncio.run(cog.on_message_delete(make_message(make_guild([old]))))  # an old entry: the author's own delete
    assert cog._snipes[7]["content"] == "oops"
    del cog._snipes[7]
    asyncio.run(cog.on_message_delete(make_message(make_guild([entry(1, count=2, age=600)]), 101, "second")))
    assert 7 not in cog._snipes


def test_entries_for_other_people_or_channels_do_not_count(cog):
    asyncio.run(cog.on_message_delete(make_message(make_guild([entry(1, target=99), entry(2, channel=8)]))))
    assert cog._snipes[7]["content"] == "oops"


def test_unloading_puts_the_http_call_back(cog):
    patched = cog.bot.http.delete_message
    asyncio.run(cog.cog_unload())
    assert cog.bot.http.delete_message is not patched
