"""What the bot is in the middle of, for a scheduled restart that waits until it is quiet (todo board, 2026-12-08).

Slash commands are counted from the moment Discord hands one over until it finishes or fails. One that never
reports back stops counting after STALE seconds, so a lost command can't hold a restart back forever.
"""

from __future__ import annotations

import time

STALE = 15 * 60
_started: dict[int, float] = {}


def command_started(interaction_id: int | None) -> None:
    if interaction_id is not None:
        _started[int(interaction_id)] = time.monotonic()


def command_finished(interaction_id: int | None) -> None:
    if interaction_id is not None:
        _started.pop(int(interaction_id), None)


def commands_running() -> int:
    cutoff = time.monotonic() - STALE
    for key in [k for k, at in _started.items() if at < cutoff]:
        _started.pop(key, None)
    return len(_started)
