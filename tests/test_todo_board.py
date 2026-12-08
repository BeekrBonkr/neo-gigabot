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


# ---------- item 6: errors outside commands, one by one, for the owner's Errors page ----------

def _record(name, message, *args, exc=None, **extra):
    import logging
    import sys
    info = None
    if exc is not None:
        try:
            raise exc
        except Exception:  # noqa: BLE001
            info = sys.exc_info()
    record = logging.LogRecord(name, logging.ERROR, __file__, 1, message, args, info)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_each_error_is_kept_with_its_source_server_type_and_trimmed_traceback():
    from utils import error_alerts
    from utils.error_alerts import ErrorAlerts

    handler = ErrorAlerts(clock=lambda: 1000.0)
    handler.emit(_record("listener.on_member_join", "Unhandled error in %s", "on_member_join", exc=KeyError("x"), guild_id=123456789012345678))
    handler.emit(_record("discord.ext.tasks", "Unhandled exception in internal background task %r.", "sweep", exc=RuntimeError("loop")))
    handler.emit(_record("utils.automations.engine", "Automation run failed in guild %s", 928933760597123072, exc=ValueError("bad")))
    handler.emit(_record("cogs.music", "Failed to disconnect after voice channel emptied."))
    handler.emit(_record("cogs.panel_bridge", "Panel bridge request failed: %s %s", "GET", "/v1/x", exc=OSError("y" * 9000)))
    handler.emit(_record("cogs.schedules", "Feed failed"))
    handler.emit(_record("cogs.anything", "Picked", source="music"))
    handler.emit(_record("cogs.x", "a command", alert=False))  # slash command failures stay on the command log only
    handler.emit(_record("utils.content_filter", "refused", urgent=True))  # urgent alerts aren't errors
    batch = handler.take_batch(None)
    entries = batch["entries"]
    assert [e["source"] for e in entries] == ["listener", "task", "automations", "music", "bridge", "other", "music"]
    assert entries[0]["guild_id"] == "123456789012345678" and entries[0]["error"] == "KeyError" and "Traceback" in entries[0]["traceback"]
    assert entries[2]["guild_id"] == "928933760597123072" and entries[3]["guild_id"] == "" and entries[3]["traceback"] == ""
    assert len(entries[4]["traceback"]) <= error_alerts.MAX_TRACEBACK and entries[4]["traceback"].rstrip().endswith("y" * 50)
    assert all(e["ts"] == 1000.0 for e in entries) and [e["seq"] for e in entries] == sorted({e["seq"] for e in entries})
    # the same two-step hand-over as the alerts: a lost batch comes again, an acknowledged one doesn't
    assert len(handler.take_batch(None)["entries"]) == 7
    last = handler.take_batch(None)
    assert handler.take_batch(last["id"])["entries"] == []


def test_waiting_entries_are_capped():
    from utils import error_alerts
    from utils.error_alerts import ErrorAlerts

    handler = ErrorAlerts(clock=lambda: 1.0)
    for n in range(error_alerts.MAX_ENTRIES + 50):
        handler.emit(_record("cogs.x", f"boom {n}"))
    entries = handler.take_batch(None)["entries"]
    assert len(entries) == error_alerts.MAX_ENTRIES and entries[-1]["message"] == f"boom {error_alerts.MAX_ENTRIES + 49}"
