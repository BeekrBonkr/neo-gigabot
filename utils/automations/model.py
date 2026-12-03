"""What an automation is: a trigger, optional conditions and a list of steps,
stored as versioned JSON. This file is the catalog of everything that can be
picked (the website builds its forms from it) and the validator every rule
goes through before it is saved, from the website or from Discord.

A rule, version 1:

    {"v": 1,
     "trigger": {"type": "message_sent", "options": {...}},
     "match": "all",                       # or "any": how the conditions combine
     "conditions": [{"type": "has_role", "options": {...}}, ...],
     "steps": [{"type": "send_message", "options": {...}}, ...],
     "cooldown": {"scope": "member", "seconds": 300},
     "bot_actions": false,                 # also react to what the bot itself did
     "layout": {"trigger": [0, 0], "s1": [320, 0]}}  # optional: where the node view draws each part

Steps and conditions may carry an "id" (a short lowercase name, unique in the
rule). The website gives them one, so the node view can place them and the run
log can say which step a line came from.
"""

from __future__ import annotations

import re
from typing import Any

from utils.numbers import is_digits

SCHEMA_VERSION = 1

# Limits, in one place so the owner can change them (not yet confirmed by the owner).
LIMITS: dict[str, int] = {
    "automations_per_guild": 25,
    "steps_per_automation": 25,
    "conditions_per_automation": 10,
    "chain_depth": 5,
    "runs_per_minute": 30,          # per automation, for runs the bot caused; going over pauses it (a loop)
    "runs_per_member_minute": 5,    # per automation and member, for runs a member caused; more are dropped quietly
    "steps_per_minute_guild": 120,  # all automations of one server together
    "runs_per_hour_guild": 500,
    "log_per_automation": 100,
    "name_length": 60,
    "text_length": 2000,
}
COOLDOWN_SCOPES = ("none", "member", "channel", "server")
MAX_COOLDOWN_SECONDS = 7 * 24 * 3600
TEXT_MATCHES = ("contains", "word", "exact", "starts", "regex")
MAX_REGEX_LENGTH = 200
IF_DEPTH = 3            # how many If steps can sit inside each other
LAYOUT_LIMIT = 200      # node positions kept per rule
LAYOUT_RANGE = 100_000  # how far from the middle a node may sit
_PART_ID = re.compile(r"^[a-z0-9]{1,16}$")


class RuleError(ValueError):
    """Raised with a message that is safe to show to the person building the rule."""

    def __init__(self, message: str, *, where: str | None = None) -> None:
        super().__init__(message)
        self.where = where


def field(key: str, label: str, kind: str, *, required: bool = False, default: Any = None, **extra: Any) -> dict[str, Any]:
    """One input of a trigger, condition or step. Kinds: text, template (text
    with {variables}), number, bool, choice, channel, channels, role, roles,
    emoji, duration (seconds), timezone."""
    return {"key": key, "label": label, "kind": kind, "required": required, "default": default, **extra}


TEXT_FILTER = [
    field("match", "How to match", "choice", default="contains", choices=list(TEXT_MATCHES)),
    field("text", "Text", "text", max=500, help="Leave empty to match every message."),
]
WHERE = [field("channels", "Only in these channels", "channels", help="Leave empty for every channel.")]

# ---------- triggers ----------
# group: how the builder groups them. provides: which variable groups the
# trigger fills in (utils/automations/variables.py).
TRIGGERS: dict[str, dict[str, Any]] = {
    "message_sent": {
        "label": "A message is sent", "group": "Messages", "provides": ["member", "channel", "message"],
        "fields": [*TEXT_FILTER,
                   field("has_attachment", "Only messages with an attachment", "bool", default=False),
                   field("has_link", "Only messages with a link", "bool", default=False),
                   field("has_invite", "Only messages with a Discord invite", "bool", default=False),
                   *WHERE],
    },
    "message_edited": {
        "label": "A message is edited", "group": "Messages", "provides": ["member", "channel", "message"],
        "fields": [*TEXT_FILTER, *WHERE],
    },
    "message_deleted": {
        "label": "A message is deleted", "group": "Messages", "provides": ["member", "channel", "message"],
        "fields": [*WHERE],
    },
    "reaction_added": {
        "label": "A reaction is added", "group": "Messages", "provides": ["member", "channel", "message", "emoji"],
        "fields": [field("emoji", "Only this emoji", "emoji", help="Leave empty for any emoji."),
                   field("message_id", "Only on this message (ID)", "text", max=20), *WHERE],
    },
    "reaction_removed": {
        "label": "A reaction is removed", "group": "Messages", "provides": ["member", "channel", "message", "emoji"],
        "fields": [field("emoji", "Only this emoji", "emoji"), field("message_id", "Only on this message (ID)", "text", max=20), *WHERE],
    },
    "member_join": {"label": "A member joins", "group": "Members", "provides": ["member"], "fields": []},
    "member_leave": {"label": "A member leaves", "group": "Members", "provides": ["member"], "fields": []},
    "role_added": {
        "label": "A member gets a role", "group": "Members", "provides": ["member", "role"],
        "fields": [field("roles", "Only these roles", "roles", help="Leave empty for any role.")],
    },
    "role_removed": {
        "label": "A member loses a role", "group": "Members", "provides": ["member", "role"],
        "fields": [field("roles", "Only these roles", "roles")],
    },
    "boost_start": {"label": "A member starts boosting", "group": "Members", "provides": ["member"], "fields": []},
    "boost_stop": {"label": "A member stops boosting", "group": "Members", "provides": ["member"], "fields": []},
    "nickname_changed": {"label": "A member changes nickname", "group": "Members", "provides": ["member", "nickname"], "fields": []},
    "voice_join": {"label": "A member joins a voice channel", "group": "Voice", "provides": ["member", "channel"],
                   "fields": [field("channel", "Only this voice channel (optional)", "channel")]},
    "voice_leave": {"label": "A member leaves a voice channel", "group": "Voice", "provides": ["member", "channel"],
                    "fields": [field("channel", "Only this voice channel (optional)", "channel")]},
    "voice_move": {"label": "A member moves to another voice channel", "group": "Voice", "provides": ["member", "channel", "voice"],
                   "fields": [field("channel", "Only into this voice channel (optional)", "channel")]},
    "case_recorded": {"label": "A moderator acts on a member", "group": "Bot features", "provides": ["member", "case"],
                      "fields": [field("action", "Only this action", "choice", default="any", choices=["any", "warn", "mute", "kick", "ban", "unban"],
                                       help="Warnings, timeouts, kicks and bans from commands, automod and the warning limits. Actions the bot or an automation takes don't count unless \"Also for the bot's own actions\" is on.")]},
    "form_submitted": {"label": "Someone sends a form", "group": "Bot features", "provides": ["member", "form"],
                       "fields": [field("form", "Only this form (its title, optional)", "text", max=100,
                                        help="For anonymous forms there is no member, so member steps are skipped.")]},
    "suggestion_posted": {"label": "Someone posts a suggestion", "group": "Bot features", "provides": ["member", "channel", "suggestion"], "fields": []},
    "button_pressed": {
        "label": "Someone presses a button", "group": "Manual", "provides": ["member", "channel"],
        "fields": [field("label", "Button text", "text", required=True, max=80, default="Press me"),
                   field("button_emoji", "Button emoji (optional)", "emoji"),
                   field("style", "Color", "choice", default="primary", choices=["primary", "secondary", "success", "danger"]),
                   field("reply", "What the person sees afterwards (only them)", "template", max=500, default="Done!"),
                   field("message", "Text posted above the button", "template", max=2000,
                         help="Post the button from this page once it is saved, or with /automation button.")],
    },
    "signal_received": {
        "label": "A signal is fired", "group": "Automations", "provides": ["signal", "member", "channel"],
        "fields": [field("signal", "Signal name", "name", required=True, help="Another automation fires it with a \"Fire a signal\" step.")],
    },
    "command_before": {
        "label": "A command is about to run", "group": "Commands", "provides": ["member", "channel", "command", "block"],
        "fields": [field("command", "Only this command", "command", groups=True,
                         help="Leave empty for every command. These can never be blocked: /automation, /settings, /help and /lockdown off. "
                              "The automation has about 1.5 seconds to decide; if it takes longer or breaks, the command runs as usual.")],
    },
    "command_used": {
        "label": "A command was used", "group": "Commands", "provides": ["member", "channel", "command"],
        "fields": [field("command", "Only this command", "command", groups=True,
                         help="Leave empty for every command. A group (like music) means every command in it. Fires after the command has run."),
                   field("result", "Only when it", "choice", default="worked", choices=["any", "worked", "refused", "wrong_channel", "failed", "blocked"],
                         help="Refused: the command said no (a missing permission, a cooldown, the wrong channel, switched off). Failed: it broke.")],
    },
}

# ---------- conditions ----------
# needs: what the trigger has to provide for the condition to mean anything.
CONDITIONS: dict[str, dict[str, Any]] = {
    "has_role": {"label": "The member has a role", "group": "Member", "needs": "member",
                 "fields": [field("roles", "Any of these roles", "roles", required=True)]},
    "lacks_role": {"label": "The member doesn't have a role", "group": "Member", "needs": "member",
                   "fields": [field("roles", "None of these roles", "roles", required=True)]},
    "account_age": {"label": "The account's age", "group": "Member", "needs": "member",
                    "fields": [field("compare", "Is", "choice", default="older", choices=["older", "newer"]),
                               field("days", "Days", "number", required=True, min=0, max=3650)]},
    "member_age": {"label": "Time in the server", "group": "Member", "needs": "member",
                   "fields": [field("compare", "Is", "choice", default="older", choices=["older", "newer"]),
                              field("days", "Days", "number", required=True, min=0, max=3650)]},
    "is_bot": {"label": "The member is a bot", "group": "Member", "needs": "member",
               "fields": [field("value", "Is a bot", "bool", default=True)]},
    "is_boosting": {"label": "The member is boosting", "group": "Member", "needs": "member",
                    "fields": [field("value", "Is boosting", "bool", default=True)]},
    "in_channel": {"label": "In a channel", "group": "Place", "needs": "channel",
                   "fields": [field("channels", "Any of these channels or categories", "channels", required=True)]},
    "not_in_channel": {"label": "Not in a channel", "group": "Place", "needs": "channel",
                       "fields": [field("channels", "None of these channels or categories", "channels", required=True)]},
    "message_text": {"label": "The message text", "group": "Message", "needs": "message",
                     "fields": [field("match", "How to match", "choice", default="contains", choices=list(TEXT_MATCHES)),
                                field("text", "Text", "text", required=True, max=500)]},
    "message_has": {"label": "The message has", "group": "Message", "needs": "message",
                    "fields": [field("what", "What", "choice", default="attachment", choices=["attachment", "link", "invite"]),
                               field("value", "Has it", "bool", default=True)]},
    "message_length": {"label": "The message length", "group": "Message", "needs": "message",
                       "fields": [field("compare", "Is", "choice", default="longer", choices=["longer", "shorter"]),
                                  field("length", "Characters", "number", required=True, min=0, max=4000)]},
    "time_between": {"label": "The time of day", "group": "Time", "needs": None,
                     "fields": [field("start", "From hour (0 to 23)", "number", required=True, min=0, max=23),
                                field("end", "Until hour (0 to 24)", "number", required=True, min=0, max=24),
                                field("timezone", "Time zone", "timezone", default="UTC")]},
    "weekday": {"label": "The day of the week", "group": "Time", "needs": None,
                "fields": [field("days", "On these days", "choices", required=True,
                                 choices=["mon", "tue", "wed", "thu", "fri", "sat", "sun"]),
                           field("timezone", "Time zone", "timezone", default="UTC")]},
    "variable": {"label": "A stored value", "group": "Values", "needs": None,
                 "fields": [field("name", "Name", "name", required=True),
                            field("scope", "Kept", "choice", default="server", choices=["server", "member"]),
                            field("compare", "Is", "choice", default="eq", choices=["eq", "ne", "gt", "lt"]),
                            field("value", "Value", "text", max=200)]},
    "command_option": {"label": "A command option", "group": "Command", "needs": "command",
                       "fields": [field("name", "Option name", "text", required=True, max=32, help="As the command shows it, like query or user."),
                                  field("compare", "Is", "choice", default="eq", choices=["eq", "ne", "contains", "set", "empty", "gt", "lt"]),
                                  field("value", "Value", "text", max=200, help="Members, roles and channels match by ID or by name.")]},
    "chance": {"label": "By chance", "group": "Other", "needs": None,
               "fields": [field("percent", "Percent chance", "number", required=True, min=1, max=99)]},
}

# ---------- steps ----------
# bot / editor: Discord permissions the bot and the person saving need.
# danger: saving asks for a confirmation tick.
MESSAGE_FIELDS = [
    field("content", "Message", "template", max=2000),
    field("embed_title", "Embed title (optional)", "template", max=256),
    field("embed_description", "Embed text (optional)", "template", max=4000),
    field("embed_color", "Embed color (#rrggbb)", "text", max=7),
    field("ping_roles", "Let this message ping @everyone and roles", "bool", default=False),
]
STEPS: dict[str, dict[str, Any]] = {
    "send_message": {"label": "Send a message", "group": "Messages", "bot": ["send_messages"], "editor": [],
                     "fields": [field("channel", "Channel", "channel", help="Leave empty for the channel it happened in."), *MESSAGE_FIELDS]},
    "reply": {"label": "Reply to the message", "group": "Messages", "needs": "message", "bot": ["send_messages"], "editor": [],
              "fields": MESSAGE_FIELDS},
    "dm_member": {"label": "Send the member a DM", "group": "Messages", "needs": "member", "bot": [], "editor": [],
                  "fields": MESSAGE_FIELDS[:4]},
    "react": {"label": "React to the message", "group": "Messages", "needs": "message", "bot": ["add_reactions"], "editor": [],
              "fields": [field("emoji", "Emoji", "emoji", required=True)]},
    "delete_message": {"label": "Delete the message", "group": "Messages", "needs": "message", "bot": ["manage_messages"],
                       "editor": ["manage_messages"], "fields": []},
    "pin_message": {"label": "Pin the message", "group": "Messages", "needs": "message", "bot": ["manage_messages"],
                    "editor": ["manage_messages"], "fields": []},
    "create_thread": {"label": "Start a thread on the message", "group": "Messages", "needs": "message",
                      "bot": ["create_public_threads"], "editor": [],
                      "fields": [field("name", "Thread name", "template", required=True, max=100, default="{member.name}'s thread")]},
    "publish_message": {"label": "Publish the message (announcement channels)", "group": "Messages", "needs": "message",
                        "bot": ["manage_messages", "send_messages"], "editor": ["manage_messages"], "fields": []},
    "add_role": {"label": "Give the member a role", "group": "Members", "needs": "member", "bot": ["manage_roles"],
                 "editor": ["manage_roles"], "fields": [field("role", "Role", "role", required=True)]},
    "remove_role": {"label": "Take a role from the member", "group": "Members", "needs": "member", "bot": ["manage_roles"],
                    "editor": ["manage_roles"], "fields": [field("role", "Role", "role", required=True)]},
    "set_nickname": {"label": "Set the member's nickname", "group": "Members", "needs": "member", "bot": ["manage_nicknames"],
                     "editor": ["manage_nicknames"], "fields": [field("nickname", "Nickname", "template", required=True, max=32)]},
    "lock": {"label": "Lock a channel", "group": "Channels", "bot": ["manage_roles"], "editor": ["manage_channels"],
             "fields": [field("channel", "Channel", "channel", help="Leave empty for the channel it happened in.")]},
    "unlock": {"label": "Unlock a channel", "group": "Channels", "bot": ["manage_roles"], "editor": ["manage_channels"],
               "fields": [field("channel", "Channel", "channel")]},
    "slowmode": {"label": "Set slowmode", "group": "Channels", "bot": ["manage_channels"], "editor": ["manage_channels"],
                 "fields": [field("channel", "Channel", "channel"), field("seconds", "Seconds (0 turns it off)", "number", required=True, min=0, max=21600)]},
    "purge": {"label": "Clear recent messages", "group": "Channels", "bot": ["manage_messages", "read_message_history"],
              "editor": ["manage_messages"], "danger": "This can delete many messages automatically.",
              "fields": [field("channel", "Channel", "channel"), field("count", "How many", "number", required=True, min=1, max=100)]},
    "rename_channel": {"label": "Rename a channel", "group": "Channels", "bot": ["manage_channels"], "editor": ["manage_channels"],
                       "fields": [field("channel", "Channel", "channel"),
                                  field("name", "New name", "template", required=True, max=100, default="members-{count}",
                                        help="Discord allows two renames of a channel every 10 minutes; the bot skips a rename that would go past that.")]},
    "warn_member": {"label": "Warn the member", "group": "Moderation", "needs": "member", "bot": [], "editor": ["moderate_members"],
                    "fields": [field("reason", "Reason", "template", required=True, max=500, default="Broke a server rule"),
                               field("notify", "DM them about it", "bool", default=True)]},
    "timeout_member": {"label": "Time out the member", "group": "Moderation", "needs": "member", "bot": ["moderate_members"], "editor": ["moderate_members"],
                       "fields": [field("seconds", "How long", "duration", required=True, min=60, max=28 * 86400, default=600),
                                  field("reason", "Reason", "template", max=500, default="Broke a server rule"),
                                  field("notify", "DM them about it", "bool", default=True)]},
    "kick_member": {"label": "Kick the member", "group": "Moderation", "needs": "member", "bot": ["kick_members"], "editor": ["kick_members"],
                    "danger": "This removes members from the server automatically.",
                    "fields": [field("reason", "Reason", "template", max=500, default="Broke a server rule"),
                               field("notify", "DM them about it", "bool", default=True)]},
    "if": {"label": "If ... otherwise ...", "group": "Flow", "bot": [], "editor": [],
           "fields": [field("match", "How the conditions combine", "choice", default="all", choices=["all", "any"])]},
    "wait": {"label": "Wait", "group": "Flow", "bot": [], "editor": [],
             "fields": [field("seconds", "How long", "duration", required=True, min=60, max=7 * 24 * 3600, default=600)]},
    "run_automation": {"label": "Run another automation", "group": "Flow", "bot": [], "editor": [],
                       "fields": [field("automation", "Automation", "automation", required=True,
                                        help="Its own conditions are checked, and it runs with the permissions of whoever saved it.")]},
    "fire_signal": {"label": "Fire a signal", "group": "Flow", "bot": [], "editor": [],
                    "fields": [field("signal", "Signal name", "name", required=True),
                               field("value", "Value to send with it (optional)", "template", max=200)]},
    "set_variable": {"label": "Store a value", "group": "Values", "bot": [], "editor": [],
                     "fields": [field("name", "Name", "name", required=True),
                                field("scope", "Keep it", "choice", default="server", choices=["server", "member"]),
                                field("value", "Value", "template", max=200)]},
    "change_variable": {"label": "Add to a counter", "group": "Values", "bot": [], "editor": [],
                        "fields": [field("name", "Name", "name", required=True),
                                   field("scope", "Keep it", "choice", default="server", choices=["server", "member"]),
                                   field("amount", "Add (use a minus sign to take away)", "integer", required=True, min=-1000000, max=1000000, default=1)]},
    "stop": {"label": "Stop here", "group": "Flow", "bot": [], "editor": [], "fields": []},
    "run_command": {"label": "Run a command", "group": "Commands", "bot": [], "editor": [],
                    "fields": [field("command", "Command", "command", required=True, runnable=True,
                                     help="It runs as whoever saved this automation, with their permissions. Only commands that work without a person can be picked."),
                               field("channel", "Run it in", "channel", help="Commands that act on \"this channel\" act here. Leave empty for the channel it happened in."),
                               field("reply", "Where its reply goes", "choice", default="here", choices=["here", "channel", "dm", "none"],
                                     help="A private reply (one only whoever runs the command would see) never goes to the channel it happened in: "
                                          "it goes by DM to the member or to a channel you choose."),
                               field("reply_channel", "Reply channel", "channel", help="Only for \"A channel I choose\".")]},
    "block_command": {"label": "Block the command", "group": "Commands", "needs": "block", "bot": [], "editor": [],
                      "fields": [field("message", "What the person sees (only them)", "template", max=500, default="You can't use this command right now.",
                                       help="Leave empty to block without a message. The rest of this automation stops here.")]},
}
# The only steps a "A command is about to run" automation may have: deciding
# has to be quick, so nothing that waits on Discord comes before the decision.
# Acting on the command (logging it, telling a channel) is a job for a
# "A command was used" automation, which sees blocked commands too.
BEFORE_STEPS = ("block_command", "if", "stop", "set_variable", "change_variable")
# Automations marked limit_exempt (only the ones the /autorole migration made,
# owner decision 2026-12-02) skip the rate limits when one of these triggers
# starts them directly. The bot can't cause these, so such a run can't loop;
# anything it chains into is limited as usual.
EXEMPT_TRIGGERS = ("member_join",)
FLOW_TYPES = ("if", "wait", "run_automation", "fire_signal", "set_variable", "change_variable", "stop", "block_command")
_NAME = re.compile(r"^[a-z0-9_-]{1,32}$")

# Permissions everyone needs to build automations at all (Manage Server); the
# panel's Modules area can stand in for it (utils/automations/access.py).
BUILD_PERMISSION = "manage_guild"


def catalog() -> dict[str, Any]:
    """Everything the builder offers, for the website."""
    from utils.automations import variables  # here, so the two modules don't import each other at load

    return {
        "version": SCHEMA_VERSION, "limits": dict(LIMITS), "cooldown_scopes": list(COOLDOWN_SCOPES), "if_depth": IF_DEPTH,
        "triggers": {key: {k: v for k, v in spec.items()} for key, spec in TRIGGERS.items()},
        "conditions": CONDITIONS, "steps": STEPS, "variables": variables.CATALOG,
    }


# ---------- validation ----------

_EMOJI_CUSTOM = re.compile(r"^<a?:[A-Za-z0-9_~]{1,32}:\d{1,20}>$")
_COLOR = re.compile(r"^#?[0-9a-fA-F]{6}$")


def _clean_value(spec: dict[str, Any], raw: Any, where: str) -> Any:
    kind, label = spec["kind"], spec["label"]
    missing = raw is None or raw == "" or raw == []
    if missing:
        if spec.get("required"):
            raise RuleError(f"{label}: this is needed.", where=where)
        default = spec.get("default")
        return list(default) if isinstance(default, list) else default
    if kind in ("text", "template"):
        text = str(raw).strip()
        limit = int(spec.get("max", LIMITS["text_length"]))
        if len(text) > limit:
            raise RuleError(f"{label}: at most {limit} characters.", where=where)
        if spec["key"] == "embed_color":
            if not _COLOR.match(text):
                raise RuleError(f"{label}: give a color like #5865f2.", where=where)
            return "#" + text.lstrip("#").lower()
        return text
    if kind in ("number", "duration"):
        text = str(raw).strip()
        if not is_digits(text):
            raise RuleError(f"{label}: give a whole number.", where=where)
        value = int(text)
        low, high = spec.get("min", 0), spec.get("max", 2**31)
        if not low <= value <= high:
            raise RuleError(f"{label}: give a number from {low} to {high}.", where=where)
        return value
    if kind == "integer":
        text = str(raw).strip()
        sign = -1 if text.startswith("-") else 1
        digits = text.lstrip("+-")
        if not is_digits(digits):
            raise RuleError(f"{label}: give a whole number.", where=where)
        value = sign * int(digits)
        low, high = spec.get("min", -2**31), spec.get("max", 2**31)
        if not low <= value <= high:
            raise RuleError(f"{label}: give a number from {low} to {high}.", where=where)
        return value
    if kind == "name":
        text = str(raw).strip().lower().replace(" ", "_")
        if not _NAME.match(text):
            raise RuleError(f"{label}: use up to 32 lowercase letters, numbers, - and _.", where=where)
        return text
    if kind == "automation":
        text = str(raw).strip()
        if not is_digits(text):
            raise RuleError(f"{label}: choose one.", where=where)
        return text
    if kind == "bool":
        return raw is True or str(raw).lower() in ("1", "true", "on", "yes")
    if kind == "choice":
        if str(raw) not in spec["choices"]:
            raise RuleError(f"{label}: choose one of the options.", where=where)
        return str(raw)
    if kind == "choices":
        values = raw if isinstance(raw, list) else [raw]
        picked = [str(v) for v in values if str(v) in spec["choices"]]
        if spec.get("required") and not picked:
            raise RuleError(f"{label}: choose at least one.", where=where)
        return [c for c in spec["choices"] if c in picked]
    if kind in ("channel", "role"):
        text = str(raw).strip()
        if not is_digits(text):
            raise RuleError(f"{label}: choose one.", where=where)
        return text
    if kind in ("channels", "roles"):
        values = raw if isinstance(raw, list) else str(raw).replace(",", " ").split()
        ids = []
        for value in values:
            text = str(value).strip()
            if not is_digits(text):
                raise RuleError(f"{label}: choose from the list.", where=where)
            if text not in ids:
                ids.append(text)
        if len(ids) > 25:
            raise RuleError(f"{label}: at most 25.", where=where)
        if spec.get("required") and not ids:
            raise RuleError(f"{label}: choose at least one.", where=where)
        return ids
    if kind == "emoji":
        text = str(raw).strip()
        if not (_EMOJI_CUSTOM.match(text) or (0 < len(text) <= 16 and not any(c.isspace() or c.isascii() and c.isalnum() for c in text))):
            raise RuleError(f"{label}: give one emoji.", where=where)
        return text
    if kind == "command":
        from utils.automations import commands  # here: the catalog reads the bot's command tree

        text = " ".join(str(raw).strip().lstrip("/").split())
        found = commands.get(text)
        if found is None and not (spec.get("groups") and text in commands.groups()):
            raise RuleError(f"{label}: the bot has no command /{text[:60]}.", where=where)
        if spec.get("runnable") and found["unattended"]:
            raise RuleError(f"/{text} can't be run by an automation: {found['unattended']}", where=where)
        return text
    if kind == "timezone":
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        text = str(raw).strip()
        try:
            ZoneInfo(text)
        except (ZoneInfoNotFoundError, ValueError):
            raise RuleError(f"{label}: give a time zone name like Europe/Berlin or America/New_York.", where=where) from None
        return text
    raise RuleError(f"{label}: unknown kind of value.", where=where)


def clean_options(spec: dict[str, Any], options: Any, where: str) -> dict[str, Any]:
    options = options if isinstance(options, dict) else {}
    return {f["key"]: _clean_value(f, options.get(f["key"]), f"{where}.{f['key']}") for f in spec["fields"]}


def _check_text_match(options: dict[str, Any], where: str) -> None:
    if options.get("match") == "regex" and options.get("text"):
        text = options["text"]
        if len(text) > MAX_REGEX_LENGTH:
            raise RuleError(f"A pattern can be up to {MAX_REGEX_LENGTH} characters.", where=where)
        try:
            re.compile(text)
        except re.error as exc:
            raise RuleError(f"That pattern doesn't work: {exc}.", where=where) from None


def provides(trigger_type: str) -> set[str]:
    return set(TRIGGERS.get(trigger_type, {}).get("provides", []))


def validate_steps(steps: Any, trigger_type: str, where: str = "steps", *, counter: list[int] | None = None, depth: int = 0) -> list[dict[str, Any]]:
    """Steps, checked. `counter` counts steps across nested branches; `depth`
    is how many If steps these sit inside."""
    counter = counter if counter is not None else [0]
    if not isinstance(steps, list):
        raise RuleError("Steps must be a list.", where=where)
    have = provides(trigger_type)
    cleaned = []
    for index, step in enumerate(steps):
        here = f"{where}.{index}"
        if not isinstance(step, dict) or step.get("type") not in STEPS:
            raise RuleError("Choose what this step does.", where=here)
        spec = STEPS[step["type"]]
        counter[0] += 1
        if counter[0] > LIMITS["steps_per_automation"]:
            raise RuleError(f"An automation can have up to {LIMITS['steps_per_automation']} steps.", where=here)
        needs = spec.get("needs")
        if step["type"] == "block_command" and "block" not in have:
            raise RuleError("Only a \"A command is about to run\" automation can block a command.", where=here)
        if needs and needs not in have:
            raise RuleError(f"\"{spec['label']}\" needs a {needs}, and this trigger doesn't have one.", where=here)
        if trigger_type == "command_before" and step["type"] not in BEFORE_STEPS:
            raise RuleError(f"\"{spec['label']}\" can't come before a command runs: there is only a moment to decide. "
                            "Use Block the command, If, Stop and stored values here, and a \"A command was used\" automation "
                            "(it sees blocked commands too) for the rest.", where=here)
        options = clean_options(spec, step.get("options"), here)
        if options.get("scope") == "member" and "member" not in have:
            raise RuleError("This trigger has no member to keep a value for.", where=f"{here}.scope")
        if step["type"] in ("send_message", "reply", "dm_member") and not (options.get("content") or options.get("embed_description") or options.get("embed_title")):
            raise RuleError("Write the message, or an embed title or text.", where=here)
        entry: dict[str, Any] = {"type": step["type"], "options": options}
        part_id = _part_id(step)
        if part_id:
            entry["id"] = part_id
        extra = STEP_EXTRAS.get(step["type"])
        if extra:
            entry.update(extra(step, trigger_type, here, counter, depth))
        cleaned.append(entry)
    return cleaned


# Step types with more than options (branches): type -> function adding keys.
STEP_EXTRAS: dict[str, Any] = {}  # filled in below validate_rule


def validate_conditions(conditions_raw: Any, trigger_type: str, where: str) -> list[dict[str, Any]]:
    if not isinstance(conditions_raw, list):
        raise RuleError("Conditions must be a list.", where=where)
    if len(conditions_raw) > LIMITS["conditions_per_automation"]:
        raise RuleError(f"An automation can have up to {LIMITS['conditions_per_automation']} conditions.", where=where)
    have = provides(trigger_type)
    conditions = []
    for index, condition in enumerate(conditions_raw):
        here = f"{where}.{index}"
        if not isinstance(condition, dict) or condition.get("type") not in CONDITIONS:
            raise RuleError("Choose what this condition checks.", where=here)
        spec = CONDITIONS[condition["type"]]
        if spec["needs"] and spec["needs"] not in have:
            raise RuleError(f"\"{spec['label']}\" needs a {spec['needs']}, and this trigger doesn't have one.", where=here)
        options = clean_options(spec, condition.get("options"), here)
        _check_text_match(options, f"{here}.text")
        if condition["type"] == "time_between" and options["start"] == options["end"]:
            raise RuleError("The start and end hour can't be the same.", where=here)
        if options.get("scope") == "member" and "member" not in have:
            raise RuleError("This trigger has no member to keep a value for.", where=f"{here}.scope")
        entry = {"type": condition["type"], "options": options}
        part_id = _part_id(condition)
        if part_id:
            entry["id"] = part_id
        conditions.append(entry)
    return conditions


def _part_id(part: dict[str, Any]) -> str | None:
    """A step's or condition's own id, if it has a usable one (uniqueness is checked over the whole rule)."""
    value = part.get("id")
    return value if isinstance(value, str) and _PART_ID.match(value) else None


def _if_extras(step: dict[str, Any], trigger_type: str, where: str, counter: list[int], depth: int) -> dict[str, Any]:
    """An If step's conditions and its two branches. Ifs can sit inside each other IF_DEPTH deep."""
    conditions = validate_conditions(step.get("conditions") or [], trigger_type, f"{where}.conditions")
    if not conditions:
        raise RuleError("Add a condition for this If step.", where=f"{where}.conditions")
    branches = {}
    for key in ("then", "otherwise"):
        raw = step.get(key) or []
        if depth + 1 >= IF_DEPTH and any(isinstance(s, dict) and s.get("type") == "if" for s in raw if isinstance(raw, list)):
            raise RuleError(f"If steps can sit inside each other only {IF_DEPTH} deep. Use \"Run another automation\" for deeper logic.", where=f"{where}.{key}")
        branches[key] = validate_steps(raw, trigger_type, f"{where}.{key}", counter=counter, depth=depth + 1)
    if not branches["then"] and not branches["otherwise"]:
        raise RuleError("Add a step to at least one branch of this If step.", where=f"{where}.then")
    return {"conditions": conditions, **branches}


def _run_command_extras(step: dict[str, Any], trigger_type: str, where: str, counter: list[int], depth: int) -> dict[str, Any]:
    """A Run a command step's option values, checked against the command's
    real options: names, required ones, and fixed values against their type,
    choices, range and length. A value with {variables} is checked when it runs."""
    from utils.automations import commands

    options = step.get("options") or {}
    spec = commands.get(" ".join(str(options.get("command", "")).strip().lstrip("/").split()))
    if spec is None:
        return {"args": {}}  # clean_options already refused it
    raw = step.get("args") if isinstance(step.get("args"), dict) else {}
    known = {o["name"]: o for o in spec["options"]}
    unknown = sorted(set(raw) - set(known))
    if unknown:
        raise RuleError(f"/{spec['name']} has no option {unknown[0]}.", where=f"{where}.args.{unknown[0]}")
    args = {}
    for name, option in known.items():
        value = raw.get(name)
        text = "" if value is None else str(value).strip()
        here = f"{where}.args.{name}"
        if not text:
            if option["required"]:
                raise RuleError(f"{name}: /{spec['name']} needs this.", where=here)
            continue
        if option["type"] == "attachment":
            raise RuleError(f"{name}: automations can't give files.", where=here)
        if len(text) > 500:
            raise RuleError(f"{name}: at most 500 characters.", where=here)
        if "{" not in text:
            try:
                text = commands.check_value(option, text)
            except commands.OptionError as exc:
                raise RuleError(str(exc), where=here) from None
        args[name] = text
    have = provides(trigger_type)
    if spec["name"] in commands.PRIVATE_REPLIES and options.get("reply", "here") == "here":
        raise RuleError(f"/{spec['name']}: {commands.PRIVATE_REPLY_NOTE}", where=f"{where}.reply")
    if options.get("reply") == "channel" and not options.get("reply_channel"):
        raise RuleError("Choose the channel for its reply.", where=f"{where}.reply_channel")
    if options.get("reply") == "dm" and "member" not in have:
        raise RuleError("This trigger has no member to send the reply to.", where=f"{where}.reply")
    return {"args": args}


def validate_rule(rule: Any) -> dict[str, Any]:
    """The rule, normalized, or RuleError saying what is wrong and where."""
    if not isinstance(rule, dict):
        raise RuleError("An automation must be a JSON object.")
    version = rule.get("v", SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        raise RuleError(f"This automation was made for a newer version ({version}).")
    trigger = rule.get("trigger")
    if not isinstance(trigger, dict) or trigger.get("type") not in TRIGGERS:
        raise RuleError("Choose what starts this automation.", where="trigger")
    trigger_type = trigger["type"]
    trigger_options = clean_options(TRIGGERS[trigger_type], trigger.get("options"), "trigger")
    _check_text_match(trigger_options, "trigger.text")
    if trigger_type == "command_before" and trigger_options.get("command"):
        from utils.automations.commands import blockable

        if not blockable(trigger_options["command"]):
            raise RuleError(f"/{trigger_options['command']} can never be blocked, so a server can always fix its automations.", where="trigger.command")
    have = provides(trigger_type)
    conditions = validate_conditions(rule.get("conditions") or [], trigger_type, "conditions")
    steps = validate_steps(rule.get("steps"), trigger_type)
    if not steps:
        raise RuleError("Add at least one step.", where="steps")
    cooldown = rule.get("cooldown") if isinstance(rule.get("cooldown"), dict) else {}
    scope = str(cooldown.get("scope") or "none")
    if scope not in COOLDOWN_SCOPES:
        raise RuleError("Choose who the cooldown applies to.", where="cooldown")
    seconds_raw = str(cooldown.get("seconds") or 0)
    if not is_digits(seconds_raw) or int(seconds_raw) > MAX_COOLDOWN_SECONDS:
        raise RuleError("A cooldown is a number of seconds, up to a week.", where="cooldown")
    seconds = int(seconds_raw) if scope != "none" else 0
    if scope == "member" and "member" not in have or scope == "channel" and "channel" not in have:
        raise RuleError(f"This trigger has no {scope} to keep a cooldown for.", where="cooldown")
    match = "any" if rule.get("match") == "any" else "all"
    cleaned = {
        "v": SCHEMA_VERSION,
        "trigger": {"type": trigger_type, "options": trigger_options},
        "match": match, "conditions": conditions, "steps": steps,
        "cooldown": {"scope": scope if seconds else "none", "seconds": seconds},
        "bot_actions": rule.get("bot_actions") is True,  # only a real true: the text "false" stays off (audit F-108)
    }
    ids = _unique_ids(cleaned)
    layout = _layout(rule.get("layout"), ids)
    if layout:
        cleaned["layout"] = layout
    return cleaned


def _unique_ids(rule: dict[str, Any]) -> set[str]:
    """Every step and condition id of the rule. A repeated id is dropped from
    the later part (the website gives it a new one), so ids stay unique."""
    seen: set[str] = set()

    def keep(part: dict[str, Any]) -> None:
        part_id = part.get("id")
        if part_id is None:
            return
        if part_id in seen or part_id in ("trigger",):
            del part["id"]
        else:
            seen.add(part_id)

    for condition in rule["conditions"]:
        keep(condition)
    for step in walk_steps(rule["steps"]):
        keep(step)
        for condition in step.get("conditions", []) if step["type"] == "if" else []:
            keep(condition)
    return seen


def _layout(raw: Any, ids: set[str]) -> dict[str, list[int]]:
    """Node positions from the website's node view, for the trigger and parts
    that exist; anything else is left out. Only drawing, never behavior."""
    if not isinstance(raw, dict):
        return {}
    layout: dict[str, list[int]] = {}
    for key, point in raw.items():
        if len(layout) >= LAYOUT_LIMIT:
            break
        if key != "trigger" and key not in ids:
            continue
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            continue
        if not all(isinstance(n, (int, float)) and not isinstance(n, bool) and abs(n) <= LAYOUT_RANGE for n in point):
            continue
        layout[key] = [int(round(point[0])), int(round(point[1]))]
    return layout


def walk_steps(steps: list[dict[str, Any]]):
    """Every step, including those inside branches."""
    for step in steps:
        yield step
        for key in ("then", "otherwise"):
            if isinstance(step.get(key), list):
                yield from walk_steps(step[key])


def _command(step: dict[str, Any]) -> dict[str, Any] | None:
    """The command a Run a command step runs, from the catalog."""
    if step.get("type") != "run_command":
        return None
    from utils.automations import commands

    return commands.get(step.get("options", {}).get("command", ""))


def dangers(rule: dict[str, Any]) -> list[str]:
    """The warnings someone has to tick before saving this rule."""
    seen = []
    for step in walk_steps(rule.get("steps", [])):
        warning = STEPS.get(step["type"], {}).get("danger") or (_command(step) or {}).get("danger")
        if warning and warning not in seen:
            seen.append(warning)
    return seen


def private_reply_notes(rule: dict[str, Any]) -> list[str]:
    """Shown on saving: commands whose private answer won't go "here" (see
    commands.PRIVATE_RESULTS). Explained, not refused."""
    from utils.automations import commands

    notes = []
    for step in walk_steps(rule.get("steps", [])):
        name = (_command(step) or {}).get("name")
        if name in commands.PRIVATE_RESULTS and step.get("options", {}).get("reply", "here") == "here":
            note = f"/{name}: {commands.PRIVATE_RESULT_NOTE}"
            if note not in notes:
                notes.append(note)
    return notes


def permissions_needed(rule: dict[str, Any]) -> tuple[set[str], set[str]]:
    """(bot permissions, editor permissions) the rule's steps need."""
    bot, editor = set(), set()
    for step in walk_steps(rule.get("steps", [])):
        spec = STEPS.get(step["type"], {})
        bot |= set(spec.get("bot", []))
        editor |= set(spec.get("editor", []))
        editor |= set((_command(step) or {}).get("permissions", []))  # whoever saves it must be able to run the command themselves
        if step.get("options", {}).get("ping_roles"):
            bot.add("mention_everyone")
            editor.add("mention_everyone")
    return bot, editor


def role_ids(rule: dict[str, Any]) -> set[int]:
    """Roles the rule's steps give or take (they have to be under the editor's and the bot's top role)."""
    found = set()
    for step in walk_steps(rule.get("steps", [])):
        role = step.get("options", {}).get("role")
        if role and is_digits(role):
            found.add(int(role))
    return found


_TRIGGER_TEXT = {key: spec["label"][0].lower() + spec["label"][1:] for key, spec in TRIGGERS.items()}


def summary(rule: dict[str, Any], names: dict[str, str] | None = None) -> str:
    """One sentence saying what the rule does, for lists. `names` maps channel
    and role IDs to names."""
    names = names or {}

    def name(raw: str, prefix: str) -> str:
        return f"{prefix}{names.get(str(raw), raw)}"

    trigger = rule.get("trigger", {})
    text = "When " + _TRIGGER_TEXT.get(trigger.get("type"), "something happens")
    options = trigger.get("options", {})
    if options.get("text"):
        text += f" {options.get('match', 'contains').replace('starts', 'starting with').replace('word', 'with the word').replace('exact', 'exactly')} \"{options['text'][:40]}\""
    if options.get("channels"):
        text += " in " + ", ".join(name(c, "#") for c in options["channels"][:3])
    if options.get("roles"):
        text += " (" + ", ".join(name(r, "@") for r in options["roles"][:3]) + ")"
    if trigger.get("type", "").startswith("command_"):
        text += f" (/{options['command']})" if options.get("command") else " (any command)"
        if options.get("result") not in (None, "", "any"):
            text += {"worked": " and it worked", "refused": " and it was refused", "wrong_channel": " in the wrong channel",
                     "failed": " and it broke", "blocked": " and an automation blocked it"}.get(options["result"], "")
    conditions = rule.get("conditions", [])
    if conditions:
        joiner = " and " if rule.get("match") != "any" else " or "
        text += ", if " + joiner.join(CONDITIONS[c["type"]]["label"][0].lower() + CONDITIONS[c["type"]]["label"][1:] for c in conditions[:3])
        if len(conditions) > 3:
            text += f" (+{len(conditions) - 3})"
    parts = []
    for step in rule.get("steps", [])[:4]:
        label = STEPS.get(step["type"], {}).get("label", step["type"])
        label = label[0].lower() + label[1:]
        role = step.get("options", {}).get("role")
        channel = step.get("options", {}).get("channel")
        if step["type"] == "run_command" and step.get("options", {}).get("command"):
            label = f"run /{step['options']['command']}"
        if role:
            label += f" {name(role, '@')}"
        if channel:
            label += f" in {name(channel, '#')}"
        parts.append(label)
    more = len(rule.get("steps", [])) - 4
    return text + ": " + ", then ".join(parts) + (f" (+{more} more)" if more > 0 else "") + "."


STEP_EXTRAS["if"] = _if_extras
STEP_EXTRAS["run_command"] = _run_command_extras
