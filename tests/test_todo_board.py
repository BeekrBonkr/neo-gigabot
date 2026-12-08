"""Todo board work (2026-12-08): the queued items that touch the bot."""

from __future__ import annotations

from utils import playlists, tiers

SERVER = 928933760597123072


# ---------- item 4: links to the website's Tiers and benefits page ----------

def test_limit_messages_link_to_compare_the_tiers_when_there_is_a_website(storage, monkeypatch):
    monkeypatch.setenv("WEBSITE_URL", "https://bot.example/")
    monkeypatch.delenv("PREMIUM_PURCHASE", raising=False)
    tiers.load(storage)
    try:
        assert tiers.tiers_page() == "https://bot.example/premium"
        free = tiers.vote_hint("tags", SERVER)
        assert free.startswith(" Servers that vote get Plus for free, with") and free.endswith(" Compare the tiers: https://bot.example/premium")
        assert "$1.99" not in free  # buying is only mentioned once it is on sale (UX-110)
        monkeypatch.setenv("PREMIUM_PURCHASE", "1")
        monkeypatch.setattr(tiers, "tier", lambda guild_id: "plus")
        monkeypatch.setattr(tiers, "limit", lambda key, guild_id: tiers.PLUS[key])
        above = tiers.vote_hint("tags", SERVER)
        assert above == f" Pro gives {tiers.PRO['tags']:,} {tiers.NOUNS['tags']}: see https://bot.example/premium"  # the link once, not twice
        monkeypatch.setenv("PREMIUM_PURCHASE", "0")
        assert tiers.vote_hint("tags", SERVER) == " Compare the tiers: https://bot.example/premium"  # comparing is always offered
        assert tiers.vote_hint("nope", SERVER) == "" and tiers.vote_hint("tags", None) == ""
    finally:
        tiers._storage = None


def test_no_website_means_no_tiers_link(monkeypatch):
    monkeypatch.setenv("WEBSITE_URL", "not a url")
    assert tiers.tiers_page() == "" and tiers.compare_line() == ""
    assert "http" not in playlists.vote_hint("playlists", 10) and "see the Tiers page on the website" in playlists.vote_hint("playlists", 25)


def test_playlist_limits_link_to_the_tiers_page(monkeypatch):
    monkeypatch.setenv("WEBSITE_URL", "https://bot.example")
    assert playlists.vote_hint("playlists", 10).endswith("see `/vote`. Compare the tiers: https://bot.example/premium")
    assert playlists.vote_hint("playlists", 25).endswith("see https://bot.example/premium")


def test_vote_has_a_compare_tiers_link_button(storage, monkeypatch):
    from cogs import voting

    tiers.load(storage)
    try:
        monkeypatch.delenv("PREMIUM_PURCHASE", raising=False)
        monkeypatch.setenv("WEBSITE_URL", "https://bot.example")
        links = [c for c in voting.link_view(SERVER, remind=False).children if getattr(c, "url", None) == "https://bot.example/premium"]
        assert len(links) == 1 and links[0].label == "Compare tiers"
        monkeypatch.delenv("WEBSITE_URL")
        assert not [c for c in voting.link_view(SERVER, remind=False).children if "premium" in str(getattr(c, "url", "") or "")]
    finally:
        tiers._storage = None
