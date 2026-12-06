"""TEST_BOT_IDS: a listed bot counts as a member on a beta build, never on live."""

from types import SimpleNamespace

import pytest

from utils import test_bots


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    test_bots.reset()
    yield
    test_bots.reset()


QA = SimpleNamespace(id=1579025267102326877, bot=True)
OTHER_BOT = SimpleNamespace(id=42, bot=True)
MEMBER = SimpleNamespace(id=193534159212249090, bot=False)


def test_listed_bot_counts_as_a_member_on_a_beta_build(monkeypatch):
    monkeypatch.setenv("BETA_BUILD", "1")
    monkeypatch.setenv("TEST_BOT_IDS", f"{QA.id}, 7")
    assert not test_bots.is_bot(QA)
    assert test_bots.is_bot(OTHER_BOT)
    assert not test_bots.is_bot(MEMBER)


def test_live_never_trusts_a_bot_even_with_the_setting(monkeypatch):
    monkeypatch.delenv("BETA_BUILD", raising=False)
    monkeypatch.setenv("TEST_BOT_IDS", str(QA.id))
    assert test_bots.is_bot(QA)
    assert test_bots.trusted_ids() == frozenset()


def test_without_the_setting_every_bot_is_a_bot(monkeypatch):
    monkeypatch.setenv("BETA_BUILD", "1")
    monkeypatch.delenv("TEST_BOT_IDS", raising=False)
    assert test_bots.is_bot(QA)


def test_webhook_authors_without_an_id_still_count_as_bots(monkeypatch):
    monkeypatch.setenv("BETA_BUILD", "1")
    monkeypatch.setenv("TEST_BOT_IDS", str(QA.id))
    assert test_bots.is_bot(SimpleNamespace(bot=True))
