"""requirements.txt floors that matter for security (audit F-56)."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_pynacl_has_a_floor_past_the_libsodium_advisory():
    lines = [line.split("#")[0].strip().lower() for line in (ROOT / "requirements.txt").read_text().splitlines()]
    assert "pynacl>=1.6" in lines
