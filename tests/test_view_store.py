"""F-107: messages with buttons do not each leave a live view in discord.py's
view store. The persistent registration made in cog_load answers the clicks."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs.suggestions import Suggestions
from cogs.verification import Verification


def _sent_views():
    views = []

    async def send(embed=None, view=None):
        views.append(view)
        return NS(id=99, jump_url="https://discord.com/x")

    return views, send


def test_a_posted_verification_message_keeps_no_live_view(storage):
    views, send = _sent_views()
    bot = NS(storage_path=storage, embeds=MagicMock(success_interaction=AsyncMock(), error_interaction=AsyncMock()), config=NS(website_url=""))
    cog = Verification(bot)
    cog._role = lambda guild, settings: (object(), "")
    interaction = NS(guild=NS(id=1), channel=NS(send=send, mention="#verify"))
    asyncio.run(Verification.post.callback(cog, interaction, None))
    assert len(views) == 1 and views[0].is_finished() and views[0].children  # buttons still sent


def test_a_posted_suggestion_keeps_no_live_view(storage, monkeypatch):
    views, send = _sent_views()
    channel = MagicMock(spec=discord.TextChannel, id=70, mention="#ideas")
    channel.send = send
    bot = NS(storage_path=storage, embeds=MagicMock(success_interaction=AsyncMock(), error_interaction=AsyncMock()), get_user=lambda _id: None)
    cog = Suggestions(bot)
    monkeypatch.setattr(cog, "_channel", lambda guild: channel)
    monkeypatch.setattr("cogs.suggestions.hooks.suggestion_posted", lambda *a, **k: None)
    user = NS(id=5, display_name="Sam", display_avatar=NS(url="https://x"), name="sam", mention="<@5>")
    interaction = NS(guild=NS(id=1), user=user)
    asyncio.run(Suggestions.suggest.callback(cog, interaction, "A good idea"))
    assert len(views) == 1 and views[0].is_finished() and views[0].children
