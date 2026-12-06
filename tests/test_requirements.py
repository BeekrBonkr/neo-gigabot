"""requirements.txt floors that matter for security (audit F-56)."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_pynacl_has_a_floor_past_the_libsodium_advisory():
    lines = [line.split("#")[0].strip().lower() for line in (ROOT / "requirements.txt").read_text().splitlines()]
    assert "pynacl>=1.6" in lines


def test_voice_dependencies_are_listed_without_the_extra_that_caps_pynacl():
    """discord.py[voice] (up to 2.7.1) asks for PyNaCl<1.6, which clashes with the floor
    above, so a fresh `pip install -r requirements.txt` failed. Its two packages are
    listed directly instead (checked with pip install --dry-run --ignore-installed)."""
    lines = [line.split("#")[0].strip().lower() for line in (ROOT / "requirements.txt").read_text().splitlines()]
    assert not any(line.startswith("discord.py[") for line in lines)
    assert any(line.startswith("discord.py>=") for line in lines) and "davey>=0.1.0" in lines
