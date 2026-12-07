"""The action commands' GIF library (owner, 2026-12-06): GIPHY links, embedded, never uploaded."""

from __future__ import annotations

import re

from utils import action_gifs

ACTIONS = {"hug", "kiss", "kill", "slap", "punch", "wave", "stare", "lick", "squish", "trip", "marry", "divorce"}


def test_the_library_covers_every_action_with_valid_entries():
    lib = action_gifs.library()
    assert ACTIONS <= set(lib)
    seen = set()
    for action, gifs in lib.items():
        for gif in gifs:
            assert re.fullmatch(r"[A-Za-z0-9]{5,40}", gif["id"]), (action, gif)
            assert gif["theme"] in action_gifs.THEMES, (action, gif)
            assert (action, gif["id"]) not in seen
            seen.add((action, gif["id"]))


def test_a_pick_avoids_recent_repeats_and_links_to_giphy():
    gifs = action_gifs.library()["stare"]
    picks = [action_gifs.pick("stare", 1)["id"] for _ in range(len(gifs))]
    window = min(action_gifs.RECENT, len(gifs) - 1)
    assert all(picks[i] not in picks[max(0, i - window):i] for i in range(len(picks)))
    assert action_gifs.url_of(gifs[0]).startswith("https://media.giphy.com/media/")
    assert action_gifs.pick("no-such-action", 1) is None


def test_an_action_command_sends_its_gif_in_the_embed():
    """The GIF link once got dropped on the way to Discord (info_interaction ignores image_url); the embed must carry it."""
    import asyncio
    from types import SimpleNamespace

    from cogs.fun import Fun, SLAP_MESSAGES
    from utils.embeds import EmbedManager

    sent = []

    class Response:
        def is_done(self):
            return False

        async def send_message(self, **kwargs):
            sent.append(kwargs)

    async def allowed(interaction, name):
        return True

    bot = SimpleNamespace(storage_path=None, ensure_command_allowed=allowed)
    bot.embeds = EmbedManager(None)
    cog = Fun(bot)
    interaction = SimpleNamespace(user=SimpleNamespace(id=1, mention="<@1>"), guild_id=5, guild=None, response=Response())
    asyncio.run(cog._send_action_response(interaction, "slap", SimpleNamespace(id=2, mention="<@2>"), SLAP_MESSAGES, "Slap"))
    embed = sent[0]["embed"]
    assert embed.image.url.startswith("https://media.giphy.com/media/") and embed.footer.text == "Via GIPHY" and "<@2>" in embed.description
