"""How other features tell automations that something happened.

Each call is a bot.dispatch, so it costs nothing when the automations cog
isn't loaded, and a feature never waits for an automation to run.
"""

from __future__ import annotations

from typing import Any

import discord



def _send(bot: Any, kind: str, guild: Any, **kwargs: Any) -> None:
    dispatch = getattr(bot, "dispatch", None)
    if dispatch is not None and guild is not None:
        dispatch("automation_hook", kind, guild, **kwargs)


def _plain(text: Any) -> str:
    """Text people wrote, as automations put it in messages: no pings, no Markdown."""
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(text or "")))


def case_recorded(bot: Any, guild: Any, target: Any, moderator: Any, action: str, reason: str | None, count: int) -> None:
    _send(bot, "case_recorded", guild, member=target, by_bot=getattr(moderator, "id", None) == getattr(getattr(bot, "user", None), "id", 0),
          values={"case.action": action, "case.reason": _plain(reason or "No reason given"),
                  "case.moderator": _plain(getattr(moderator, "display_name", None) or getattr(moderator, "name", "")), "case.count": str(count)},
          facts={"case_action": action})


def form_submitted(bot: Any, guild: Any, form: dict[str, Any], user_id: int) -> None:
    member = None if form.get("options", {}).get("anonymous") else guild.get_member(int(user_id))
    _send(bot, "form_submitted", guild, member=member, values={"form.title": _plain(form.get("title")), "form.id": str(form.get("id"))},
          facts={"form_title": str(form.get("title") or ""), "form_id": form.get("id")})


def suggestion_posted(bot: Any, guild: Any, member: Any, channel: Any, suggestion: dict[str, Any], link: str) -> None:
    _send(bot, "suggestion_posted", guild, member=member, channel=channel,
          values={"suggestion.text": _plain(suggestion.get("text")), "suggestion.number": str(suggestion.get("number")), "suggestion.link": link})
