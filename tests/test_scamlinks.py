from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from utils import automod as rules
from utils import scamlinks
from utils.settings import update_guild_settings


@pytest.mark.parametrize("text, domain", [
    ("Example.COM", "example.com"), ("https://www.example.com/path?q=1", "example.com"), ("http://a.b.example.com:8080", "a.b.example.com"),
    ("https://discord.com@evil.example/login", "evil.example"), ("example.com.", "example.com"), ("bücher.example", "xn--bcher-kva.example"),
    ("not a domain", None), ("localhost", None), ("1.2.3.4", None), ("", None), ("-bad-.com", None),
])
def test_domains_are_normalized(text, domain):
    assert scamlinks.normalize_domain(text) == domain


def test_domains_are_found_in_links_masked_links_and_plain_text():
    text = "claim at [steam](https://steamcommunlty.example/gift) or <http://WWW.Nitro-Free.example> or free-stuff.example/now, mail me@mail.example"
    assert scamlinks.domains_in(text) == ["steamcommunlty.example", "nitro-free.example", "free-stuff.example"]
    assert scamlinks.domains_in("https://discord.com@evil.example/x and https://evil2.example\\@discord.com") == ["evil.example", "evil2.example"]
    assert scamlinks.domains_in("version 1.2.3, e.g. this... file.TXT") == ["file.txt"] and scamlinks.domains_in("") == []


def test_subdomains_match_and_allowed_domains_never_do():
    scam_list = scamlinks.ScamList({"evil.example", "bad.pages.example"}, {"good.evil.example"})
    assert scam_list.is_scam("evil.example") and scam_list.is_scam("login.evil.example") and scam_list.is_scam("bad.pages.example")
    assert not scam_list.is_scam("pages.example") and not scam_list.is_scam("notevil.example") and not scam_list.is_scam("example")
    assert not scam_list.is_scam("good.evil.example") and not scam_list.is_scam("x.good.evil.example")
    assert scam_list.match("see https://ok.example and https://a.evil.example/x") == "a.evil.example"
    assert scam_list.match("https://a.evil.example/x", {"evil.example"}) is None and scam_list.match("hello") is None


def test_feed_is_parsed_from_a_list_or_an_object_and_rejects_anything_else():
    assert scamlinks.parse_feed(["Evil.example", "x", 5, "https://b.example/path"]) == {"evil.example", "b.example"}
    assert scamlinks.parse_feed({"domains": ["a.example"]}) == {"a.example"}
    for bad in ({"error": "rate limited"}, "nope", [], ["x"], None):
        with pytest.raises(scamlinks.FeedError):
            scamlinks.parse_feed(bad)


def test_feed_updates_keep_the_owners_entries(storage):
    assert scamlinks.sync_due(storage, now=1e9)
    assert scamlinks.replace_feed(storage, {"a.example", "b.example", "c.example"}, now=1e9) == (3, 0)
    assert not scamlinks.sync_due(storage, now=1e9 + scamlinks.SYNC_INTERVAL_SECONDS - 1) and scamlinks.sync_due(storage, now=1e9 + scamlinks.SYNC_INTERVAL_SECONDS)
    scamlinks.block(storage, "mine.example")
    scamlinks.block(storage, "a.example")       # the owner's own entry now, so it outlives the feed
    scamlinks.allow(storage, "b.example")       # a false positive in the feed
    assert scamlinks.replace_feed(storage, {"b.example", "d.example"}, now=2e9) == (1, 1)
    scamlinks.clear_cache()
    scam_list = scamlinks.load(storage)
    assert scam_list.blocked == {"a.example", "b.example", "d.example", "mine.example"} and scam_list.allowed == {"b.example"}
    assert not scam_list.is_scam("b.example") and scam_list.is_scam("mine.example") and not scam_list.is_scam("c.example")
    assert scamlinks.status(storage) == {"feed": 2, "owner": 2, "allowed": 1, "last_sync": 2e9}
    scamlinks.block(storage, "b.example")       # blocking again undoes the allow
    scamlinks.allow(storage, "mine.example")    # and allowing undoes a block
    scam_list = scamlinks.load(storage)
    assert scam_list.is_scam("b.example") and not scam_list.is_scam("mine.example")


def test_a_feed_that_lost_most_of_its_domains_is_refused(storage):
    scamlinks.replace_feed(storage, {f"d{n}.example" for n in range(10)}, now=1.0)
    with pytest.raises(scamlinks.FeedError):
        scamlinks.replace_feed(storage, {"d1.example"}, now=2.0)
    assert len(scamlinks.load(storage).blocked) == 10 and scamlinks.last_sync(storage) == 1.0
    assert scamlinks.replace_feed(storage, {f"d{n}.example" for n in range(5)}, now=3.0) == (0, 5)


def test_scam_rule_is_off_by_default_comes_first_and_honors_the_servers_allowed_domains():
    scam_list = scamlinks.ScamList({"evil.example"})
    assert rules.content_violation("https://evil.example", 0, {}, scam_list) is None
    settings = {"automod_scam_action": "delete", "automod_invites_action": "delete"}
    assert rules.content_violation("discord.gg/x https://evil.example", 0, settings, scam_list) == "scam"
    assert rules.content_violation("discord.gg/x https://fine.example", 0, settings, scam_list) == "invites"
    assert rules.content_violation("https://evil.example", 0, settings) is None  # no list, no rule
    allowed = {**settings, "automod_scam_allowed_domains": "Evil.example, other.example"}
    assert rules.content_violation("https://evil.example", 0, allowed, scam_list) is None


def test_automod_removes_a_scam_link_and_syncs_the_feed(storage, monkeypatch):
    from tests.test_automod import _cog, _message

    cog, logged, _ = _cog(storage, monkeypatch)
    update_guild_settings(storage, 1, {"automod_scam_action": "mute"})
    message, deleted, _ = _message(storage, "free nitro https://nitro.evil.example/claim")
    assert asyncio.run(cog.check(message)) is None and deleted == []  # nothing is listed yet

    class Response:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def raise_for_status(self):
            pass

        async def json(self, content_type=None):
            return ["evil.example", "other.example"]

    asked = []

    def get(url, headers=None, timeout=None):
        asked.append((url, headers))
        return Response()

    cog.bot.config = SimpleNamespace(scam_feed_url="https://feed.example/all")
    cog.bot.http_session = SimpleNamespace(get=get, headers={"User-Agent": "test-bot"})
    assert asyncio.run(cog.sync_scam_links()) == (2, 0)
    assert asked == [("https://feed.example/all", {"X-Identity": "test-bot"})]

    assert asyncio.run(cog.check(message)) == "scam" and deleted == [True]
    assert message.author.timed_out is not None and logged == ["🔇 Automod Mute"]
    safe, deleted, _ = _message(storage, "the docs are at https://docs.example")
    assert asyncio.run(cog.check(safe)) is None and deleted == []
