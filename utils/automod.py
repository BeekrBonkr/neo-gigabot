"""Automod rule checks, kept free of Discord objects so they can be tested.

A rule is on when its `automod_<rule>_action` setting isn't "off". Every rule
that fires deletes the message; "warn" and "mute" add to that.
"""

from __future__ import annotations

import hashlib
import re
import time
import unicodedata
from collections import deque
from typing import Any, Iterable, NamedTuple

from utils.scamlinks import ScamList, domains_in, parse_domain_list
from utils.scamposts import _LOOKALIKES

INVITE_PATTERN = re.compile(r"(?:discord(?:app)?\.com/invite|discord\.gg|discord\.me|dsc\.gg)/[\w-]+", re.IGNORECASE)
SPAM_WINDOW_SECONDS = 8.0
CROSSPOST_WINDOW_SECONDS = 60.0
CROSSPOST_MIN_TEXT = 20
RULES = ("scam", "scampost", "invites", "words", "mentions", "crosspost", "spam")
RULE_LABELS = {
    "scam": "posting a known scam link",
    "scampost": "posting a known scam message",
    "invites": "posting invite links",
    "words": "using a word that isn't allowed here",
    "mentions": "mentioning too many people at once",
    "crosspost": "posting the same message in several channels",
    "spam": "sending messages too quickly",
}


def fold(text: str) -> str:
    """Text as the banned-word rule compares it: fullwidth and other
    compatibility forms made plain (NFKC), invisible format characters such
    as zero-width spaces taken out, case folded, and letters from other
    alphabets that look like Latin ones turned into those. Combining marks
    (strikethrough, Zalgo, the invisible grapheme joiner, variation selectors,
    accents) come off too, as in scamposts.words (audit 5, F-226)."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(char for char in text if unicodedata.category(char) not in ("Cf", "Mn", "Me"))
    return text.casefold().translate(_LOOKALIKES)


def banned_words(raw: str) -> list[str]:
    """The banned word list as entered (commas or new lines), folded the way
    messages are (see fold)."""
    return [word for word in (fold(part.strip()) for part in re.split(r"[,\n]", raw or "")) if word]


def word_pattern(words: list[str]) -> re.Pattern[str] | None:
    """Matches any banned word or phrase as a whole word, in any case."""
    if not words:
        return None
    return re.compile(r"(?<!\w)(?:" + "|".join(re.escape(word) for word in sorted(words, key=len, reverse=True)) + r")(?!\w)", re.IGNORECASE)


def rule_action(settings: dict[str, Any], rule: str) -> str:
    action = str(settings.get(f"automod_{rule}_action", "off"))
    return action if action in ("delete", "warn", "mute") else "off"


def any_rule_enabled(settings: dict[str, Any]) -> bool:
    return any(rule_action(settings, rule) != "off" for rule in RULES)


def staff_rules(settings: dict[str, Any]) -> set[str]:
    """The rules this server also applies to its moderators and owner."""
    return {str(rule) for rule in settings.get("automod_staff_rules") or [] if rule in RULES}


def for_staff(settings: dict[str, Any]) -> dict[str, Any]:
    """The settings as they apply to a moderator: every rule is off except
    the ones the server chose to apply to everyone."""
    kept = staff_rules(settings)
    return {**settings, **{f"automod_{rule}_action": "off" for rule in RULES if rule not in kept}}


def content_violation(content: str, mention_count: int, settings: dict[str, Any], scam_list: ScamList | None = None) -> str | None:
    """The first content rule this message breaks: "scam", "invites", "words"
    or "mentions". Spam is about timing and is checked separately. The scam
    rule needs the shared list of scam domains (utils/scamlinks.py)."""
    if scam_list is not None and rule_action(settings, "scam") != "off":
        if scam_list.match(content or "", parse_domain_list(str(settings.get("automod_scam_allowed_domains", "")))):
            return "scam"
    if rule_action(settings, "invites") != "off" and INVITE_PATTERN.search(content or ""):
        return "invites"
    if rule_action(settings, "words") != "off":
        pattern = word_pattern(banned_words(str(settings.get("automod_banned_words", ""))))
        if pattern is not None and pattern.search(fold(content)):
            return "words"
    if rule_action(settings, "mentions") != "off" and mention_count >= int(settings.get("automod_mention_limit", 6) or 6):
        return "mentions"
    return None


class SpamTracker:
    """Remembers when each member last spoke, per server."""

    def __init__(self) -> None:
        self._seen: dict[tuple[int, int], deque[float]] = {}

    def hit(self, guild_id: int, user_id: int, limit: int, now: float | None = None) -> bool:
        """Record a message; True when it is the `limit`-th within the window.
        The count starts over after a hit, so one burst is one violation."""
        now = time.monotonic() if now is None else now
        stamps = self._seen.setdefault((guild_id, user_id), deque())
        while stamps and stamps[0] <= now - SPAM_WINDOW_SECONDS:
            stamps.popleft()
        stamps.append(now)
        if len(self._seen) > 5000:  # forget members who went quiet
            for key in [k for k, v in self._seen.items() if not v or v[-1] <= now - SPAM_WINDOW_SECONDS]:
                del self._seen[key]
        if len(stamps) >= limit:
            stamps.clear()
            return True
        return False


def message_fingerprint(content: str, attachments: Iterable[tuple[str, int]] = ()) -> str | None:
    """What makes two messages "the same": the text without case and spacing,
    plus each attachment's name and size (an upload gets a new address every
    time, but the file is the same). None for a message too slight to judge:
    short text with no link and no attachment, such as "lol"."""
    text = " ".join((content or "").lower().split())
    files = sorted((str(name).lower(), int(size)) for name, size in attachments)
    if not files and len(text) < CROSSPOST_MIN_TEXT and not domains_in(text):
        return None
    return hashlib.sha1(repr((text, files)).encode("utf-8")).hexdigest()


class Crosspost(NamedTuple):
    """A crosspost that reached the limit. `copies` are the earlier messages,
    as (channel id, message id), still to be removed. `repeat` is True for a
    further copy sent after the limit was already reached."""
    copies: list[tuple[int, int]]
    repeat: bool


class CrosspostTracker:
    """Remembers what each member posted where, for a minute. The same
    message in several channels at once is what a hacked account does."""

    def __init__(self) -> None:
        # (guild, member) -> fingerprint -> [posts as (time, channel, message), caught until]
        self._seen: dict[tuple[int, int], dict[str, list[Any]]] = {}

    def hit(self, guild_id: int, user_id: int, fingerprint: str, channel_id: int, message_id: int, limit: int, now: float | None = None) -> Crosspost | None:
        """Record a message. Returns a Crosspost when it is the copy that
        reaches `limit` different channels within the window, and for every
        further copy while the member keeps going."""
        now = time.monotonic() if now is None else now
        cutoff = now - CROSSPOST_WINDOW_SECONDS
        if len(self._seen) > 5000:  # forget members who went quiet
            for key in [k for k, prints in self._seen.items() if all(e[1] <= now and not any(t > cutoff for t, _, _ in e[0]) for e in prints.values())]:
                del self._seen[key]
        prints = self._seen.setdefault((guild_id, user_id), {})
        for key in [k for k, e in prints.items() if k != fingerprint and e[1] <= now and not any(t > cutoff for t, _, _ in e[0])]:
            del prints[key]
        entry = prints.setdefault(fingerprint, [[], 0.0])
        if entry[1] > now:
            entry[1] = now + CROSSPOST_WINDOW_SECONDS
            return Crosspost([], True)
        entry[0] = [post for post in entry[0] if post[0] > cutoff] + [(now, channel_id, message_id)]
        if len({channel for _, channel, _ in entry[0]}) < limit:
            return None
        copies = [(channel, message) for _, channel, message in entry[0] if message != message_id]
        entry[0], entry[1] = [], now + CROSSPOST_WINDOW_SECONDS
        return Crosspost(copies, False)
