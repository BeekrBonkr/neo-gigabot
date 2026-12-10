"""How other features tell automations that something happened.

Each call is a bot.dispatch, so it costs nothing when the automations cog
isn't loaded, and a feature never waits for an automation to run.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

import discord

from utils import usage_counts


# Set while an automation's step is being carried out (utils/automations/engine.py),
# to how many automations deep that run is. Whatever the step sets off (a case a
# /warn it ran records, a suggestion /suggest posts) counts as the bot's own and one
# level deeper, so automations can't keep starting each other; and a warning it
# gives never escalates into a ban.
RUNNING: ContextVar[int | None] = ContextVar("automation_running", default=None)

# Channels the bot is about to make (by name) or delete (by id): tickets, temporary
# voice channels, the honeypot. "A channel is created / deleted" counts them as the
# bot's own, so they don't start automations unless bot actions are on (audit 3 F-147).
_OWN_CHANNELS: dict[tuple, float] = {}
OWN_CHANNEL_SECONDS = 60


def bot_channel(guild_id: int, *, name: str | None = None, channel_id: int | None = None) -> None:
    """Say the bot is about to make a channel called `name`, or delete `channel_id`."""
    import time

    now = time.monotonic()
    if len(_OWN_CHANNELS) > 2000:
        for key in [k for k, until in _OWN_CHANNELS.items() if until < now]:
            del _OWN_CHANNELS[key]
    if name is not None:
        _OWN_CHANNELS[(int(guild_id), "name", str(name).lower())] = now + OWN_CHANNEL_SECONDS
    if channel_id is not None:
        _OWN_CHANNELS[(int(guild_id), "id", int(channel_id))] = now + OWN_CHANNEL_SECONDS


def is_bot_channel(guild_id: int, channel: Any) -> bool:
    import time

    now = time.monotonic()
    keys = ((int(guild_id), "id", int(getattr(channel, "id", 0) or 0)), (int(guild_id), "name", str(getattr(channel, "name", "")).lower()))
    return any(_OWN_CHANNELS.get(key, 0) > now for key in keys)


def _send(bot: Any, kind: str, guild: Any, **kwargs: Any) -> None:
    dispatch = getattr(bot, "dispatch", None)
    depth = RUNNING.get()
    if depth is not None:
        kwargs.update(by_bot=True, depth=depth + 1)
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


ANSWER_WIRE = {"short": "text", "paragraph": "text", "choice": "text", "dropdown": "text", "checkboxes": "text", "date": "text",
               "number": "number", "scale": "number", "member": "member", "role": "role", "channel": "channel"}


def form_context(form: dict[str, Any], answers: list[dict[str, Any]] | None = None,
                 response: dict[str, Any] | None = None) -> tuple[dict[str, str], dict[str, Any]]:
    """(values, facts) of a form event (owner, 2026-12-07): the form, the response, and each answer as
    {answer.q3} (plus .id and .name for members, roles and channels) and as the event node's outputs."""
    values = {"form.title": _plain(form.get("title")), "form.id": str(form.get("id"))}
    facts: dict[str, Any] = {"form_title": str(form.get("title") or ""), "form_id": form.get("id"), "form_answers": {}}
    for entry in answers or []:
        qid = str(entry.get("id") or "")
        if not qid:
            continue
        kind, shown, raw = entry.get("kind"), str(entry.get("answer") or ""), entry.get("value")
        if kind in ("member", "channel") and raw:
            values[f"answer.{qid}"] = f"<@{raw}>" if kind == "member" else f"<#{raw}>"
        else:
            values[f"answer.{qid}"] = _plain(shown)
        if kind in ("member", "role", "channel"):
            values[f"answer.{qid}.id"], values[f"answer.{qid}.name"] = str(raw or ""), _plain(shown)
        facts["form_answers"][qid] = raw if raw not in (None, "", []) else None
    if response is not None:
        hidden = form.get("options", {}).get("anonymous")
        facts["response_id"] = response.get("id")
        values.update({"response.number": str(response.get("number") or ""), "response.status": str(response.get("status") or ""),
                       "response.note": _plain(response.get("decision_note") or ""),
                       "response.decided_by": f"<@{response['decided_by']}>" if response.get("decided_by") else "",
                       "response.from": "Someone" if hidden else _plain(response.get("user_name") or "")})
    return values, facts


def _form_member(guild: Any, form: dict[str, Any], user_id: Any) -> Any:
    return None if form.get("options", {}).get("anonymous") else guild.get_member(int(user_id))


def form_submitted(bot: Any, guild: Any, form: dict[str, Any], user_id: int, response: dict[str, Any] | None = None) -> None:
    usage_counts.bump(getattr(bot, "storage_path", None), getattr(guild, "id", None), "forms", f"submitted_{form.get('kind') or 'form'}")
    values, facts = form_context(form, (response or {}).get("answers"), response)
    _send(bot, "form_submitted", guild, member=_form_member(guild, form, user_id), values=values, facts=facts)


def form_decided(bot: Any, guild: Any, form: dict[str, Any], response: dict[str, Any], approved: bool) -> None:
    values, facts = form_context(form, response.get("answers"), response)
    facts["form_outcome"] = "approved" if approved else "denied"
    values["response.outcome"] = facts["form_outcome"]
    _send(bot, "form_decided", guild, member=_form_member(guild, form, response["user_id"]), values=values, facts=facts)


TICKET_STATES = {"solved": "solved", "closed": "closed", "staff": "waiting_staff", "them": "waiting_member"}  # forms.py ticket states


def form_ticket(bot: Any, guild: Any, form: dict[str, Any], response: dict[str, Any], state: str, channel: Any = None, by: Any = None,
                reason: str = "") -> None:
    """A form's ticket was solved, closed, or now waits on the staff or the member (forms.py ticket states)."""
    values, facts = form_context(form, None, response)
    facts["form_state"] = TICKET_STATES.get(state, state)
    values.update({"ticket.state": facts["form_state"].replace("_", " "), "ticket.by": _plain(getattr(by, "display_name", None) or ""),
                   "ticket.reason": _plain(reason), "ticket.number": str(response.get("number") or response.get("id") or "")})
    _send(bot, "form_ticket", guild, member=_form_member(guild, form, response["user_id"]), channel=channel, values=values, facts=facts)


def form_open_changed(bot: Any, guild: Any, form: dict[str, Any], opened: bool, why: str = "") -> None:
    values, facts = form_context(form)
    facts["form_state"] = "opened" if opened else "closed"
    values.update({"form.state": facts["form_state"], "form.why": _plain(why)})
    _send(bot, "form_open_changed", guild, values=values, facts=facts)


def refused(interaction: Any, kind: str, text: str = "") -> None:
    """Mark a command that said no without raising (an error reply, the wrong
    channel), so "A command was used" reports it as refused, not as worked."""
    extras = getattr(interaction, "extras", None)
    if isinstance(extras, dict) and "automation_refused" not in extras:
        extras["automation_refused"] = kind
        extras["automation_refused_text"] = str(text or "")[:200]


def command_used(bot: Any, interaction: Any, command: Any, error: str | None = None, error_text: str = "") -> None:
    """A command finished, was refused or was blocked (error is an error kind
    of utils/automations/commands.py ERRORS, None when it worked). Only in
    servers that added the bot, never for the bot owner's commands, and never
    for commands an automation ran (that could loop)."""
    extras = getattr(interaction, "extras", None) or {}
    if command is None or extras.get("automation_run") or extras.get("automation_reported"):
        return
    guild = getattr(interaction, "guild", None)
    is_guild = getattr(interaction, "is_guild_integration", None)
    if guild is None or (is_guild is not None and not is_guild()):
        return
    from utils.automations.commands import command_name  # here: it reads discord's command classes

    if command_name(command).startswith("owner"):
        return
    if error is None and extras.get("automation_refused"):
        error, error_text = extras["automation_refused"], extras.get("automation_refused_text", "")
    if isinstance(getattr(interaction, "extras", None), dict):
        interaction.extras["automation_reported"] = True  # once per use, whichever path reports it first
    dispatch = getattr(bot, "dispatch", None)
    if dispatch is not None:
        dispatch("automation_command", interaction, command, error, error_text)


def tag_values(tag: dict[str, Any]) -> dict[str, str]:
    """A tag's variables, for "A tag is about to run" and "A tag is used"."""
    return {"tag.name": str(tag.get("name") or ""), "tag.text": str(tag.get("content") or ""), "tag.uses": str(tag.get("uses") or 0),
            **(tag.get("option_values") or {})}  # option.NAME: what the person filled in for the tag's options


def tag_facts(tag: dict[str, Any]) -> dict[str, Any]:
    """The tag's name, and its options' raw values for the event node's option outputs."""
    return {"tag_name": str(tag.get("name") or ""), "tag_options": dict(tag.get("option_wires") or {})}


def tag_used(bot: Any, guild: Any, member: Any, channel: Any, tag: dict[str, Any], message: Any = None) -> None:
    """A tag ran (by /tag or an automation's Run a tag). `message` is its reply, if it posted one."""
    kwargs: dict[str, Any] = {"member": member, "channel": channel, "values": tag_values(tag), "facts": tag_facts(tag)}
    if message is not None:
        kwargs["message"] = message
    _send(bot, "tag_used", guild, **kwargs)


def _music(bot: Any, kind: str, guild: Any, **kwargs: Any) -> None:
    """The music player can be running inside the task of the automation step
    that started it, so RUNNING can't say whose these are. They never count as
    the bot's own (automations see them without "bot actions"). A song a member
    asked for is theirs: it gets the member's throttle (extra runs are dropped
    quietly), so members skipping through a queue can't get an automation paused
    (audit 4 F-165). Everything else counts one level deep, so an automation that
    keeps refilling its own queue counts as a loop and is paused instead of spinning."""
    dispatch = getattr(bot, "dispatch", None)
    if dispatch is not None and guild is not None:
        depth = 0 if kwargs.get("member") is not None else 1
        dispatch("automation_hook", kind, guild, by_bot=False, depth=depth, **kwargs)


def track_details(guild: Any, track: Any) -> dict[str, Any]:
    """Who asked for a song and its variables, for "A song starts playing" and the Music module's After spot."""
    requester_id = getattr(track, "requested_by_id", None)
    member = guild.get_member(int(requester_id)) if requester_id and hasattr(guild, "get_member") else None
    return {"member": member,
            "values": {"track.title": _plain(getattr(track, "title", "")), "track.link": str(getattr(track, "webpage_url", "") or ""),
                       "track.requester": _plain(getattr(track, "requested_by_name", "") or ""),
                       "track.live": "yes" if getattr(track, "is_live", False) else "no"},
            "facts": {"track_live": bool(getattr(track, "is_live", False))}}


def music_track_started(bot: Any, guild: Any, channel: Any, track: Any) -> None:
    _music(bot, "music_track_started", guild, channel=channel, **track_details(guild, track))


def music_queue_ended(bot: Any, guild: Any, channel: Any) -> None:
    _music(bot, "music_queue_ended", guild, channel=channel)


def music_track_skipped(bot: Any, guild: Any, channel: Any, track: Any) -> None:
    _music(bot, "music_track_skipped", guild, channel=channel, **track_details(guild, track))


def music_queue_cleared(bot: Any, guild: Any, channel: Any, member: Any = None) -> None:
    _music(bot, "music_queue_cleared", guild, channel=channel, member=member)


def music_left(bot: Any, guild: Any, channel: Any, reason: str) -> None:
    _music(bot, "music_left", guild, channel=channel, values={"music.reason": reason}, facts={"music_reason": reason})


def suggestion_posted(bot: Any, guild: Any, member: Any, channel: Any, suggestion: dict[str, Any], link: str) -> None:
    _send(bot, "suggestion_posted", guild, member=member, channel=channel,
          values={"suggestion.text": _plain(suggestion.get("text")), "suggestion.number": str(suggestion.get("number")), "suggestion.link": link})


# ---------- modules' node spots (utils/automations/builtins.py) ----------


async def gate(bot: Any, guild: Any, builtin: str, *, member: Any = None, channel: Any = None, message: Any = None,
               values: dict[str, Any] | None = None) -> bool:
    """Ask a module's gate whether it may act now: True to act. Costs a dictionary
    lookup when the server has no gate there, and never stops the module when
    the gate is broken, slow, or the automations cog isn't loaded."""
    from utils.automations import builtins

    spec = builtins.BUILTINS[builtin]["sockets"].get("gate")
    get_cog = getattr(bot, "get_cog", None)
    cog = get_cog("Automations") if callable(get_cog) and spec else None
    if cog is None or guild is None:
        return True
    try:
        return await cog.module_gate(guild, builtins.socket_trigger(builtin, "gate"), spec.get("mode", "only_if"),
                                     member=member, channel=channel, message=message, values=values)
    except Exception:  # noqa: BLE001 - failing open
        return True


def after(bot: Any, guild: Any, builtin: str, socket: str = "after", *, member: Any = None, channel: Any = None, message: Any = None,
          values: dict[str, Any] | None = None, facts: dict[str, Any] | None = None, music: bool = False) -> None:
    """A module has acted: run what the server put in that After spot. `music`:
    counted like the music player's own events (see _music), so a customization
    that keeps refilling the queue is paused as a loop."""
    from utils.automations import builtins

    usage_counts.bump(getattr(bot, "storage_path", None), getattr(guild, "id", None), builtin, "acted" if socket == "after" else socket)
    kwargs: dict[str, Any] = {"member": member, "channel": channel, "values": values or {}, "facts": facts or {}}
    if message is not None:
        kwargs["message"] = message
    (_music if music else _send)(bot, builtins.socket_trigger(builtin, socket), guild, **kwargs)
