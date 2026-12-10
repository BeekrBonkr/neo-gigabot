"""Regular expressions typed into automations, matched in linear time.

Patterns run against member text on the event loop, so Python's `re` (which can
backtrack for minutes on a pattern like `(a+)+$`) is never used for them. RE2
has no backreferences or lookarounds; patterns that need those are refused when
saving, with RE2's own reason.
"""

from __future__ import annotations

import functools
import logging

LOGGER = logging.getLogger(__name__)

try:
    import re2
except ImportError:  # pragma: no cover - google-re2 is in requirements.txt
    re2 = None
    LOGGER.error("google-re2 is not installed: automation patterns are switched off until it is (pip install -r requirements.txt)")

# Member text is cut to this before a pattern sees it.
MAX_MATCHED_TEXT = 4000


class PatternError(ValueError):
    pass


@functools.lru_cache(maxsize=512)
def _compiled(pattern: str):
    if re2 is None:
        raise PatternError("patterns are switched off on this bot right now")
    options = re2.Options()
    options.case_sensitive = False
    options.log_errors = False
    options.max_mem = 8 << 20
    try:
        return re2.compile(pattern, options)
    except re2.error as exc:
        reason = exc.args[0] if exc.args else exc
        if isinstance(reason, bytes):
            reason = reason.decode("utf-8", "replace")
        raise PatternError(str(reason)) from None


def check(pattern: str) -> None:
    """Raise PatternError if the pattern can't be used."""
    _compiled(pattern)


def search(pattern: str, text: str) -> bool:
    """True if the pattern is found in the text (case ignored). A broken pattern never matches."""
    try:
        compiled = _compiled(pattern)
    except PatternError:
        return False
    return compiled.search((text or "")[:MAX_MATCHED_TEXT]) is not None
