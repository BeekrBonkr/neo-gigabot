"""Bot accounts that count as members, for testing (beta builds only).

Several features skip messages from bots (logging, automod, the honeypot, fun
games, ticket status, the bare-mention help). TEST_BOT_IDS in .env lists bot
accounts, such as a QA bot that drives tests, whose messages are handled like
a member's instead, so those features can be tested by another bot. It only
takes effect together with BETA_BUILD=1, so the live bot never trusts a bot
even if the setting is copied into its .env.
"""

from __future__ import annotations

import os
import re
from typing import Any

_trusted: frozenset[int] | None = None


def trusted_ids() -> frozenset[int]:
    """The test bot IDs in effect (read from the environment once)."""
    global _trusted
    if _trusted is None:
        if os.getenv("BETA_BUILD", "").strip() != "1":
            _trusted = frozenset()
        else:
            raw = os.getenv("TEST_BOT_IDS", "")
            _trusted = frozenset(int(v) for v in re.split(r"[,\s]+", raw) if v.isdigit())
    return _trusted


def reset() -> None:
    """Forget the cached IDs (tests change the environment)."""
    global _trusted
    _trusted = None


def is_bot(user: Any) -> bool:
    """True for a bot account, except a trusted test bot on a beta build."""
    return bool(getattr(user, "bot", False)) and getattr(user, "id", None) not in trusted_ids()
