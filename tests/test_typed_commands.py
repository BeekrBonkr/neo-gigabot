"""Typed slash commands for a test bot: parsing (utils/typed_commands.py)."""

import pytest

from utils import test_bots, typed_commands as tc


def test_options_split_on_known_names_and_keep_spaces():
    assert tc.split_options("member:<@1> channel:<#2> action:send messages", ["member", "channel", "action"]) == {
        "member": "<@1>", "channel": "<#2>", "action": "send messages"}
    assert tc.split_options("", ["a"]) == {}
    assert tc.split_options("module:welcome as:<@5>", ["module"]) == {"module": "welcome", "as": "<@5>"}
    with pytest.raises(tc.TypedCommandError):
        tc.split_options("stray words module:x", ["module"])


def test_mentions_and_ids():
    assert tc._snowflake("<@!12>") == 12 and tc._snowflake("<@&13>") == 13 and tc._snowflake("<#14>") == 14 and tc._snowflake("15") == 15
    with pytest.raises(tc.TypedCommandError):
        tc._snowflake("bob")


def test_only_trusted_bots_on_a_beta_build(monkeypatch):
    from types import SimpleNamespace as NS

    monkeypatch.setenv("TEST_BOT_IDS", "7")
    monkeypatch.setenv("BETA_BUILD", "0")
    test_bots.reset()
    assert not tc.enabled_for(NS(bot=True, id=7))
    monkeypatch.setenv("BETA_BUILD", "1")
    test_bots.reset()
    assert tc.enabled_for(NS(bot=True, id=7)) and not tc.enabled_for(NS(bot=False, id=7)) and not tc.enabled_for(NS(bot=True, id=8))
    test_bots.reset()
