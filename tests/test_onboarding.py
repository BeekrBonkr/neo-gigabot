import asyncio
from datetime import timedelta
from types import SimpleNamespace as NS

import discord

from cogs import onboarding


class Perms:
    def __init__(self, ok=True):
        self.view_channel = self.send_messages = self.embed_links = ok


class Channel:
    def __init__(self, cid, ok=True, public=True, position=0):
        self.id, self._ok, self._public, self.position, self.category, self.sent = cid, ok, public, position, None, []

    def permissions_for(self, who):
        return Perms(self._public if who == "everyone" else self._ok)

    async def send(self, **kwargs):
        self.sent.append(kwargs)


class Embeds:
    def info_embed(self, title, description):
        return discord.Embed(title=title, description=description)


def make_bot(storage, guilds):
    return NS(storage_path=storage, user=NS(name="Neo-GigaBot"), embeds=Embeds(),
              config=NS(website_url="https://neogigabot.com", support_server_invite="https://discord.gg/x"),
              get_guild=lambda gid: guilds.get(gid))


class Adder:
    bot = False
    id = 5

    def __init__(self):
        self.dms = []

    async def send(self, **kwargs):
        self.dms.append(kwargs)


def make_guild(gid, channels, system=None, adder=None):
    entries = [NS(target=NS(id=99), created_at=discord.utils.utcnow() - timedelta(seconds=5), user=adder)] if adder else []

    async def audit_logs(**kwargs):
        for entry in entries:
            yield entry

    return NS(id=gid, name="Test", me=NS(id=99, guild_permissions=NS(view_audit_log=True)), default_role="everyone",
              system_channel=system, text_channels=channels, audit_logs=audit_logs)


def test_the_hello_goes_out_once_to_a_channel_everyone_can_read_and_the_adder_gets_one_dm(storage, monkeypatch):
    monkeypatch.setattr(onboarding, "SETTLE_SECONDS", 0)
    hidden, public = Channel(1, public=False, position=0), Channel(2, position=1)
    adder = Adder()
    guild = make_guild(10, [hidden, public], adder=adder)
    bot = make_bot(storage, {10: guild})
    cog = onboarding.Onboarding(bot)
    asyncio.run(cog.greet(guild))
    asyncio.run(cog.greet(guild))  # added again: nothing more
    assert hidden.sent == [] and len(public.sent) == 1
    embed, view = public.sent[0]["embed"], public.sent[0]["view"]
    assert embed.title == "👋 Thanks for adding Neo-GigaBot!"
    assert [b.url for b in view.children] == ["https://neogigabot.com/app/10", "https://neogigabot.com/commands", "https://discord.gg/x"]
    assert len(adder.dms) == 1 and "Get started" in adder.dms[0]["embed"].description


def test_a_server_the_bot_already_left_gets_nothing(storage, monkeypatch):
    monkeypatch.setattr(onboarding, "SETTLE_SECONDS", 0)
    channel = Channel(2)
    guild = make_guild(11, [channel], system=channel, adder=Adder())
    asyncio.run(onboarding.Onboarding(make_bot(storage, {})).greet(guild))
    assert channel.sent == [] and onboarding.claim(storage, 11)  # not even recorded
