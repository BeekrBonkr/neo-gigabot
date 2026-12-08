from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils import tiers
from utils.automations.store import clear_cache as clear_automation_cache
from utils.reactionroles import clear_reaction_role_cache
from utils.scamlinks import clear_cache as clear_scam_cache
from utils.scamposts import clear_cache as clear_scam_post_cache
from utils.settings import clear_settings_caches
from utils.stickies import clear_cache as clear_sticky_cache


@pytest.fixture()
def storage(tmp_path: Path) -> Path:
    """A fresh storage directory per test, with the module-level caches reset
    so state can't leak between tests that happen to reuse a tmp path string."""
    clear_settings_caches()
    clear_reaction_role_cache()
    clear_sticky_cache()
    clear_automation_cache()
    clear_scam_cache()
    clear_scam_post_cache()
    storage_path = tmp_path / "storage"
    storage_path.mkdir()
    tiers._storage = None
    tiers.member_guilds = None
    tiers.forget()
    if "cogs.automations" in sys.modules:  # the bot-wide DM cap is shared by every executor
        sys.modules["cogs.automations"].DiscordExecutor._bot_dms.clear()
    yield storage_path
    tiers._storage = None
    tiers.member_guilds = None
    tiers.forget()
    clear_settings_caches()
    clear_reaction_role_cache()


@pytest.fixture(autouse=True)
def _no_content_filter_models(request, monkeypatch):
    """Image tests don't run the content filter's models (slow); a test marked
    real_models does, when they are downloaded."""
    if request.node.get_closest_marker("real_models") is None:
        from utils import content_filter

        monkeypatch.setattr(content_filter, "models_ready", lambda: False)


def pytest_configure(config):
    config.addinivalue_line("markers", "real_models: run the content filter's real models (skipped when not downloaded)")


@pytest.fixture(autouse=True)
def _fresh_risky_notice_counts():
    """The risky-publish notice is limited per server (audit 5, F-222); each test starts fresh."""
    from utils.automations import access

    access._risky_told.clear()
    access._risky_held.clear()

