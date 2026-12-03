"""F-37: .env.example carries no real owner ID, and start.sh names every required key."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from utils.config import load_config

ROOT = Path(__file__).resolve().parents[1]


def test_the_example_env_has_placeholders_not_real_ids():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert not re.search(r"\b\d{17,20}\b", text)
    assert "OWNER_ID=your_" in text and "DISCORD_TOKEN=your_" in text


def test_start_sh_checks_every_required_key():
    script = (ROOT / "start.sh").read_text(encoding="utf-8")
    assert re.search(r"REQUIRED_KEYS=\(DISCORD_TOKEN OWNER_ID\)", script)


def test_a_placeholder_owner_id_explains_itself(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("OWNER_ID", "your_discord_user_id_here")
    with pytest.raises(RuntimeError, match="OWNER_ID"):
        load_config()
    monkeypatch.setenv("OWNER_ID", "123456789012345678")
    assert load_config().owner_id == 123456789012345678
