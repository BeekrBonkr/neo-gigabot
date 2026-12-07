"""Settings for the whole bot (not one server), changed by the bot's owner from
the owner panel. Each is a whole number kept in settings.db, with a default
and a range here; a value that is missing or out of range reads as the default.
"""

from __future__ import annotations

from pathlib import Path

from utils.db import connect

CREATE_SQL = "CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"

# key -> (default, lowest, highest, what it is)
SETTINGS: dict[str, tuple[int, int, int, str]] = {
    # Music sessions an automation started and told to stay (not leave when the
    # channel empties or the queue runs out), across every server together.
    # Owner decision 2026-12-03: everyone may have one, up to this many at once.
    "music_stay_sessions": (10, 0, 500, "Music sessions that stay in voice, bot-wide"),
    # Premium plan phase 2d (owner, 2026-12-07): roles in the support server,
    # by role ID. 0 is off. Voter: 12 hours after each vote. Supporter: the
    # owner of a server with a 100-day voting streak.
    "voter_role": (0, 0, 2**63 - 1, "Voter role ID in the support server (0 = off)"),
    "supporter_role": (0, 0, 2**63 - 1, "Supporter role ID in the support server (0 = off)"),
}


def ensure_table(storage_path: Path) -> None:
    with connect(storage_path) as connection:
        connection.execute(CREATE_SQL)


def get(storage_path: Path, key: str) -> int:
    default, low, high, _ = SETTINGS[key]
    try:
        ensure_table(storage_path)
        with connect(storage_path) as connection:
            row = connection.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
        value = int(row["value"]) if row else default
    except (ValueError, TypeError):
        return default
    return value if low <= value <= high else default


def set_value(storage_path: Path, key: str, value: int) -> int:
    """Store a setting; raises ValueError with a message for the owner when it is out of range."""
    if key not in SETTINGS:
        raise ValueError("That isn't a bot setting.")
    _, low, high, label = SETTINGS[key]
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{label} must be a whole number from {low} to {high}.")
    ensure_table(storage_path)
    with connect(storage_path) as connection:
        connection.execute("INSERT INTO bot_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                           (key, str(value)))
    return value


def all_settings(storage_path: Path) -> list[dict]:
    """Every bot setting with its value, for the owner panel."""
    return [{"key": key, "value": get(storage_path, key), "default": default, "min": low, "max": high, "label": label}
            for key, (default, low, high, label) in SETTINGS.items()]
