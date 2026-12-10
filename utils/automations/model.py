"""What an automation is, stored as versioned JSON. This file is the catalog
of everything that can be picked (the website builds its forms from it) and
the field checks every rule goes through before it is saved, from the website
or from Discord. Rules are node graphs (version 2), described and checked in
utils/automations/graph.py; a version 1 rule (below) is still accepted
everywhere and turned into a graph.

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

from utils.automations import builtins, patterns
from utils.numbers import is_digits

SCHEMA_VERSION = 2

# Limits, in one place so the owner can change them. The per-server count is
# the owner's (2026-12-03); weights and budgets are the plan's proposed numbers.
LIMITS: dict[str, int] = {
    "automations_per_guild": 10,  # owner decision 2026-12-03 (was 5)
    "nodes_per_automation": 60,
    "weight_per_automation": 100,   # node weights (graph.WEIGHTS) added up; publishing is refused over it, drafts may go over
    "evaluations_per_run": 300,     # blocks run and values worked out in one run; going over pauses the automation
    "actions_per_run": 25,          # blocks that act on Discord in one run; going over pauses the automation
    "channels_created_per_10_minutes_guild": 10,
    "actions_per_minute_bot": 1200,  # every server together (20 a second, well under Discord's 50 requests a second for the bot)
    "dms_per_minute_guild": 20,     # DMs to members (the DM block and warn notices); going over pauses the automation
    "dms_per_minute_bot": 120,      # every server together, so no one server gets the bot flagged for DM spam; going over skips the DM
    "role_pings_per_10_minutes_guild": 2,  # messages that ping @everyone, @here or roles; more still go out, without the pings
    # Mass moderation, all automations of one server together; going over pauses the automation (hardening, 2026-12-08)
    "kicks_per_10_minutes_guild": 10,
    "timeouts_per_10_minutes_guild": 20,
    "roles_removed_per_10_minutes_guild": 30,
    "messages_purged_per_10_minutes_guild": 300,
    "channels_deleted_per_10_minutes_guild": 5,  # Delete a channel, all automations of one server together (owner, 2026-12-06)  # Create a channel, all automations of one server together (owner, 2026-12-06)
    "run_busy_seconds": 5,          # time one run keeps the bot busy (not counting waits on Discord); going over pauses it
    "evaluations_per_minute_guild": 1500,  # all automations of one server together; going over fails the run
    "condition_evaluations_per_minute_guild": 6000,  # "Only if" work that didn't pass, on its own count (audit 3 F-124)
    "guild_busy_ms_per_minute": 500,  # bot-wide guard: a server over this share of the bot's time has its runs skipped
    "weight_per_customization": 50,  # a module customization (one socket's blocks); owner-approved plan 2026-12-05
    "gate_evaluations": 100,        # values one module gate may work out; over it the module acts as usual (audit 4 F-161)
    "gate_busy_ms": 250,            # time one module gate may keep the bot busy while the module waits; over it the module acts
    "steps_per_automation": 16,     # only for splitting migrated /autorole automations: 16 Give a role blocks (6 each) stay under the weight cap
    "chain_depth": 5,
    "runs_per_minute": 30,          # per automation, for runs the bot caused; going over pauses it (a loop)
    "runs_per_member_minute": 5,    # per automation and member, for runs a member caused; more are dropped quietly
    "actions_per_minute_guild": 120,  # Discord actions of all automations of one server together
    "runs_per_hour_guild": 500,
    "log_per_automation": 100,
    "name_length": 60,
    "text_length": 2000,
}
COOLDOWN_SCOPES = ("none", "member", "channel", "server")
# Where a variable lives (owner decision 2026-12-03): local (one run), server
# (Global: one value per server, shared by its automations) and member
# (Per-member: one value per member, shared by the server's automations).
VARIABLE_SCOPES = ("local", "server", "member")
# Music blocks (cogs/music.py automation_join and automation_play).
MUSIC_WHEN_BUSY = ("never", "idle", "empty", "always")
MUSIC_CONTROL = ("everyone", "queue", "staff")
MUSIC_ANNOUNCE = ("voice_chat", "channel", "none")
MUSIC_WHEN = ("queue", "next", "now", "idle")
MUSIC_LEAVE_REASONS = ("disconnected", "empty", "idle", "told")
MUSIC_STEPS = ("music_join", "music_play", "music_control", "music_volume", "music_loop", "music_autoplay", "music_leave")
VARIABLE_KINDS = ("number", "text", "boolean")
MAX_COOLDOWN_SECONDS = 7 * 24 * 3600
TEXT_MATCHES = ("contains", "word", "exact", "starts", "regex")
MAX_REGEX_LENGTH = 200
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
    emoji, duration (seconds), timezone, decimal (any number, for operators),
    tag and tags (a server's tag names), form (a form's number)."""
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
                   "fields": [field("channel", "Only this voice channel (optional)", "channel", channel_types=["voice"]),
                              field("startup", "Also run for people already in voice when the bot comes online", "bool", default=False,
                                    help="When the bot starts or reconnects to Discord (at most every 5 minutes), it runs once for each member already in a voice channel (up to 50 per server), "
                                         "so a \"follow members into voice\" automation picks them up again.")]},
    "voice_leave": {"label": "A member leaves a voice channel", "group": "Voice", "provides": ["member", "channel"],
                    "fields": [field("channel", "Only this voice channel (optional)", "channel")]},
    "voice_move": {"label": "A member moves to another voice channel", "group": "Voice", "provides": ["member", "channel", "voice"],
                   "fields": [field("channel", "Only into this voice channel (optional)", "channel")]},
    "case_recorded": {"label": "A moderator acts on a member", "group": "Bot features", "provides": ["member", "case"],
                      "fields": [field("action", "Only this action", "choice", default="any", choices=["any", "warn", "mute", "kick", "ban", "unban"],
                                       help="Warnings, timeouts, kicks and bans from commands, automod and the warning limits. Actions the bot or an automation takes don't count unless \"Also run for messages and changes made by bots\" is on.")]},
    # Forms (owner, 2026-12-07): the answers are outputs on these events ("ans:<type>:<question>", graph.event_port).
    "form_submitted": {"label": "Someone sends a form", "group": "Forms", "provides": ["member", "form", "response"],
                       "fields": [field("form", "Only this form", "form",
                                        help="Pick a form to wire its answers. For anonymous forms there is no member, so member steps are skipped.")]},
    "form_before": {"label": "Someone is about to send a form", "group": "Forms", "provides": ["member", "form", "block"],
                    "fields": [field("form", "Only this form", "form", help="Use Block it to refuse the answers, with your own message.")]},
    "form_decided": {"label": "A form response is approved or denied", "group": "Forms", "provides": ["member", "form", "response"],
                     "fields": [field("form", "Only this form", "form"),
                                field("outcome", "When it is", "choice", default="any", choices=["any", "approved", "denied"],
                                      choice_labels={"any": "Approved or denied", "approved": "Approved", "denied": "Denied"})]},
    "form_ticket": {"label": "A form's ticket changes", "group": "Forms", "provides": ["member", "channel", "form", "response", "ticket"],
                    "fields": [field("form", "Only this form", "form"),
                               field("state", "When it is", "choice", default="any", choices=["any", "solved", "closed", "waiting_staff", "waiting_member"],
                                     choice_labels={"any": "Any change", "solved": "Marked solved", "closed": "Closed",
                                                    "waiting_staff": "Waiting on the staff", "waiting_member": "Waiting on the member"},
                                     help="A closed ticket's channel is gone, so channel steps are skipped for it.")]},
    "form_open_changed": {"label": "A form opens or closes", "group": "Forms", "provides": ["form", "formstate"],
                          "fields": [field("form", "Only this form", "form"),
                                     field("state", "When it", "choice", default="any", choices=["any", "opened", "closed"],
                                           choice_labels={"any": "Opens or closes", "opened": "Opens", "closed": "Closes"},
                                           help="By hand, on its schedule, or when it fills up. Checked once a minute.")]},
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
        "fields": [field("signal", "Signal name", "name", required=True, help="Another automation sends it with a \"Broadcast\" block.")],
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
    # Tags as node trees (owner, 2026-12-06): a tag can start automations, and an automation can post a tag.
    "tag_before": {
        "label": "A tag is about to run", "group": "Tags", "provides": ["member", "channel", "tag", "block"],
        "fields": [field("tags", "Only these tags", "tags", help="Leave empty for every tag. The automation has about 1.5 seconds to decide; "
                                                                 "if it takes longer or breaks, the tag runs as usual.")],
    },
    "tag_used": {
        "label": "A tag is used", "group": "Tags", "provides": ["member", "channel", "tag", "message"],
        "fields": [field("tags", "Only these tags", "tags", help="Leave empty for every tag. The message is the tag's reply; "
                                                                 "a tag with its reply switched off has none, so message steps are skipped.")],
    },
    # New events (node editor v2 plan, 2026-12-03). No new privileged intents: bans come with the default ones.
    "member_banned": {"label": "A member is banned", "group": "Moderation", "provides": ["member"], "fields": [],
                      "help": "Someone was banned, by anyone. The member is the person banned (they have left the server)."},
    "member_unbanned": {"label": "A member is unbanned", "group": "Moderation", "provides": ["member"], "fields": [],
                        "help": "Someone's ban was lifted. They aren't in the server, so steps that act on members can't reach them."},
    "timeout_started": {"label": "A member is timed out", "group": "Moderation", "provides": ["member"], "fields": []},
    "timeout_ended": {"label": "A member's timeout is lifted", "group": "Moderation", "provides": ["member"], "fields": [],
                      "help": "A moderator lifted it early. Discord says nothing when a timeout simply runs out."},
    "thread_created": {"label": "A thread is created", "group": "Channels", "provides": ["member", "channel"],
                       "fields": [field("channels", "Only in these channels", "channels", help="The channel the thread is in. Leave empty for every channel.")],
                       "help": "The channel is the new thread; the member is whoever started it."},
    "channel_created": {"label": "A channel is created", "group": "Channels", "provides": ["channel"], "fields": []},
    "channel_deleted": {"label": "A channel is deleted", "group": "Channels", "provides": ["channel"], "fields": [],
                        "help": "The channel is gone: steps can read its name, but can't post in it."},
    # Music and the bot itself (owner decisions 2026-12-03). The player sets these off,
    # so they run without "bot actions"; they count one level deep, so an automation
    # that keeps refilling its own queue can't spin (utils/automations/hooks.py music).
    "music_track_started": {"label": "A song starts playing", "group": "Music", "provides": ["member", "channel", "track"], "fields": [],
                            "help": "The channel is the voice channel; the member is whoever asked for the song, if a person did."},
    "music_queue_ended": {"label": "The music queue runs out", "group": "Music", "provides": ["channel"], "fields": [],
                          "help": "The last song finished and nothing (not even autoplay) came next. The channel is the voice channel."},
    "music_track_skipped": {"label": "A song is skipped", "group": "Music", "provides": ["member", "channel", "track"], "fields": [],
                            "help": "Someone skipped the song (a button, /music skip, the website or an automation). The song is the one skipped; the member is whoever asked for it, if a person did."},
    "music_queue_cleared": {"label": "The music queue is cleared", "group": "Music", "provides": ["member", "channel"], "fields": [],
                            "help": "Someone stopped the music and cleared the queue (Stop, /music stop, /music clear, the website or an automation). The member is who did it, if a person did."},
    "music_left": {"label": "The bot leaves voice", "group": "Music", "provides": ["channel", "music"],
                   "fields": [field("reason", "Only when", "choice", default="any", choices=["any", *MUSIC_LEAVE_REASONS],
                                    choice_labels={"any": "Any reason", "disconnected": "Someone disconnected it (or Discord dropped it)",
                                                   "empty": "Everyone left", "idle": "The queue stayed empty",
                                                   "told": "It was told to leave (a command, the website or an automation)"})],
                   "help": "The channel is the voice channel it left."},
    "bot_online": {"label": "The bot comes online", "group": "Bot features", "provides": [], "fields": [],
                   "help": "Once after the bot starts or reconnects to Discord (at most every 5 minutes)."},
    # Replaces /schedule (owner decision 2026-12-03); run times: utils/automations/schedule.py.
    "schedule": {
        "label": "On a schedule", "group": "Time", "provides": [],
        "fields": [field("every", "Repeat", "choice", default="daily", choices=["minutes", "daily", "weekly", "monthly", "once"]),
                   field("minutes", "Every (minutes)", "number", default=60, min=10, max=44640, help="For \"every N minutes\": at least 10."),
                   field("at", "At", "text", default="09:00", max=5, help="A 24-hour time like 09:30 (not for \"every N minutes\")."),
                   field("days", "On", "choices", choices=["mon", "tue", "wed", "thu", "fri", "sat", "sun"], help="For weekly."),
                   field("day", "Day of the month", "number", default=1, min=1, max=31,
                         help="For monthly. In a shorter month it runs on the last day."),
                   field("date", "Date", "text", max=10, help="For once, like 2027-01-31."),
                   field("timezone", "Time zone", "timezone", default="UTC")],
    },
}

# Module customizations: one hidden trigger per socket of a module's nodes
# (utils/automations/builtins.py). Never offered in the builder's event list.
TRIGGERS.update(builtins.socket_triggers(field))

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
    "variable": {"label": "A variable", "group": "Values", "needs": None,
                 "fields": [field("name", "Name", "name", required=True),
                            field("scope", "Kept", "choice", default="server", choices=list(VARIABLE_SCOPES)),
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
    "reply": {"label": "Reply to the message", "group": "Messages", "needs": "message", "bot": ["send_messages", "read_message_history"], "editor": [],
              "fields": MESSAGE_FIELDS},
    "dm_member": {"label": "Send the member a DM", "group": "Messages", "needs": "member", "bot": [], "editor": [],
                  "fields": MESSAGE_FIELDS[:4]},
    "react": {"label": "React to the message", "group": "Messages", "needs": "message", "bot": ["add_reactions", "read_message_history"], "editor": [],
              "fields": [field("emoji", "Emoji", "emoji", required=True)]},
    "delete_message": {"label": "Delete the message", "group": "Messages", "needs": "message", "bot": ["manage_messages"],
                       "editor": ["manage_messages"], "fields": []},
    "pin_message": {"label": "Pin the message", "group": "Messages", "needs": "message", "bot": ["manage_messages"],
                    "editor": ["manage_messages"], "fields": []},
    "unpin_message": {"label": "Unpin the message", "group": "Messages", "needs": "message", "bot": ["manage_messages"],
                      "editor": ["manage_messages"], "fields": []},
    "edit_message": {"label": "Edit a message the bot sent", "group": "Messages", "needs": "message", "bot": [], "editor": [],
                     "help": "Changes the text of a message the bot posted: wire in what a send block gave (Sent message).",
                     "fields": [field("content", "New text", "template", required=True, max=2000)]},
    "remove_reactions": {"label": "Remove reactions", "group": "Messages", "needs": "message", "bot": ["manage_messages"],
                         "editor": ["manage_messages"],
                         "fields": [field("emoji", "Only this emoji", "emoji", help="Leave empty to remove every reaction.")]},
    "create_thread": {"label": "Start a thread on the message", "group": "Messages", "needs": "message",
                      "bot": ["create_public_threads"], "editor": [],
                      "fields": [field("name", "Thread name", "template", required=True, max=100, default="{member.name}'s thread")]},
    "publish_message": {"label": "Publish the message (announcement channels)", "group": "Messages", "needs": "message",
                        "bot": ["manage_messages", "send_messages"], "editor": ["manage_messages"], "fields": []},
    "add_role": {"label": "Give the member a role", "group": "Members", "needs": "member", "bot": ["manage_roles"],
                 "editor": ["manage_roles"], "fields": [field("role", "Role", "role", required=True)]},
    "remove_role": {"label": "Take a role from the member", "group": "Members", "needs": "member", "bot": ["manage_roles"],
                    "editor": ["manage_roles"], "danger": "This takes a role from members automatically.",
                    "fields": [field("role", "Role", "role", required=True)]},
    "temp_role": {"label": "Give the member a role for a while", "group": "Members", "needs": "member", "bot": ["manage_roles"],
                  "editor": ["manage_roles"],
                  "fields": [field("role", "Role", "role", required=True),
                             field("seconds", "For", "duration", required=True, min=60, max=30 * 86400, default=3600),
                             field("again", "If it is already on for a while", "choice", default="extend", choices=["extend", "restart", "keep"],
                                   choice_labels={"extend": "Keep the later end time", "restart": "Start the time again", "keep": "Leave it as it is"},
                                   help="A member who already had the role without a time limit keeps it: the bot never takes back a role it didn't give for a while."),
                             field("reason", "Reason (optional)", "template", max=500)]},
    "toggle_role": {"label": "Give or take a role (toggle)", "group": "Members", "needs": "member", "bot": ["manage_roles"],
                    "editor": ["manage_roles"], "danger": "This takes a role from members automatically (when they already have it).", "fields": [field("role", "Role", "role", required=True),
                                                           field("reason", "Reason (optional)", "template", max=500)],
                    "branches": [{"port": "added", "label": "Added"}, {"port": "removed", "label": "Removed"}]},
    "set_nickname": {"label": "Set the member's nickname", "group": "Members", "needs": "member", "bot": ["manage_nicknames"],
                     "editor": ["manage_nicknames"], "fields": [field("nickname", "Nickname", "template", required=True, max=32)]},
    "create_channel": {"label": "Create a channel", "group": "Channels", "bot": ["manage_channels"], "editor": ["manage_channels"],
                       "fields": [field("kind", "Type", "choice", default="text", choices=["text", "voice", "category"],
                                        choice_labels={"text": "Text channel", "voice": "Voice channel", "category": "Category"}),
                                  field("name", "Name", "template", required=True, max=100, default="{member.name}-room",
                                        help="Discord makes text channel names lowercase with dashes."),
                                  field("topic", "Topic (text channels)", "template", max=1024),
                                  field("parent", "Inside this category", "channel", channel_types=["category"],
                                        help="Leave empty for no category. Not for a category."),
                                  field("roles", "Only these roles can see it", "roles",
                                        help="Leave empty to use the category's or server's permissions. Needs Manage Roles too."),
                                  field("slowmode", "Slowmode seconds (text channels)", "number", default=0, min=0, max=21600),
                                  field("user_limit", "User limit (voice, 0 = none)", "number", default=0, min=0, max=99)]},
    "delete_channel": {"label": "Delete a channel", "group": "Channels", "bot": ["manage_channels"], "editor": ["manage_channels"],
                       "danger": "This deletes a channel and everything in it. It can't be undone.",
                       "fields": [field("channel", "Channel", "channel", help="Leave empty for the channel it happened in."),
                                  field("reason", "Reason (optional)", "template", max=500, help="Shown in the server's audit log.")]},
    "lock": {"label": "Lock a channel", "group": "Channels", "bot": ["manage_roles"], "editor": ["manage_channels"],
             "danger": "This stops everyone from talking in a channel automatically.",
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
    "remove_timeout": {"label": "Lift the member's timeout", "group": "Moderation", "needs": "member", "bot": ["moderate_members"],
                       "editor": ["moderate_members"], "fields": []},
    "move_voice": {"label": "Move the member to a voice channel", "group": "Voice", "needs": "member", "bot": ["move_members"],
                   "editor": ["move_members"], "fields": [field("channel", "Voice channel", "channel", required=True)]},
    "voice_mute": {"label": "Server mute or deafen the member", "group": "Voice", "needs": "member", "bot": ["mute_members", "deafen_members"],
                   "editor": ["mute_members", "deafen_members"],
                   "fields": [field("mute", "Muted", "bool", default=True), field("deafen", "Deafened", "bool", default=False)],
                   "help": "Sets the member's server mute and deafen (both, as chosen). Works only while they are in voice."},
    "disconnect_voice": {"label": "Disconnect the member from voice", "group": "Voice", "needs": "member", "bot": ["move_members"],
                         "editor": ["move_members"], "fields": []},
    "set_topic": {"label": "Set the channel topic", "group": "Channels", "bot": ["manage_channels"], "editor": ["manage_channels"],
                  "fields": [field("channel", "Channel", "channel", help="Leave empty for the channel it happened in."),
                             field("topic", "Topic", "template", max=1024, help="Leave empty to clear it.")]},
    "send_to_log": {"label": "Post in the log channel", "group": "Messages", "bot": [], "editor": [],
                    "help": "Posts in the server's logging channel (set in the bot's settings). Nobody is pinged.",
                    "fields": [field("content", "Text", "template", required=True, max=2000)]},
    "timeout_member": {"label": "Time out the member", "group": "Moderation", "needs": "member", "bot": ["moderate_members"], "editor": ["moderate_members"],
                       "danger": "This times members out automatically.",
                       "fields": [field("seconds", "How long", "duration", required=True, min=60, max=28 * 86400, default=600),
                                  field("reason", "Reason", "template", max=500, default="Broke a server rule"),
                                  field("notify", "DM them about it", "bool", default=True)]},
    "kick_member": {"label": "Kick the member", "group": "Moderation", "needs": "member", "bot": ["kick_members"], "editor": ["kick_members"],
                    "danger": "This removes members from the server automatically.",
                    "fields": [field("reason", "Reason", "template", max=500, default="Broke a server rule"),
                               field("notify", "DM them about it", "bool", default=True)]},
    "if": {"label": "If ... otherwise ...", "group": "Flow", "bot": [], "editor": [],
           "fields": [field("condition", "Condition", "bool", default=True,
                            help="Wire a condition (or and / or / not) in here. Yes runs then, no runs else; next runs after either.")]},
    "wait": {"label": "Wait", "group": "Flow", "bot": [], "editor": [],
             "help": "From 1 second to 7 days.",
             "fields": [field("seconds", "How long", "duration", required=True, min=1, max=7 * 24 * 3600, default=600)]},
    "wait_until": {"label": "Wait until", "group": "Flow", "bot": [], "editor": [],
                   "help": "Waits until the next time the clock shows this time (today, or tomorrow when it has passed), then goes on.",
                   "fields": [field("at", "Time", "text", required=True, max=5, default="09:00", help="A 24-hour time like 18:00."),
                              field("timezone", "Time zone", "timezone", default="UTC")]},
    "run_automation": {"label": "Run another automation", "group": "Flow", "bot": [], "editor": [],
                       "fields": [field("automation", "Automation", "automation", required=True,
                                        help="Its own conditions are checked, and it runs with the permissions of whoever saved it.")]},
    "fire_signal": {"label": "Fire a signal", "group": "Flow", "bot": [], "editor": [],
                    "fields": [field("signal", "Signal name", "name", required=True),
                               field("value", "Value to send with it (optional)", "template", max=200)]},
    "set_variable": {"label": "Store a value", "phrase": "Set a variable", "group": "Values", "bot": [], "editor": [],
                     "fields": [field("name", "Name", "name", required=True),
                                field("scope", "Keep it", "choice", default="server", choices=list(VARIABLE_SCOPES)),
                                field("value", "Value", "template", max=200)]},
    "change_variable": {"label": "Add to a counter", "phrase": "Change a variable", "group": "Values", "bot": [], "editor": [],
                        "fields": [field("name", "Name", "name", required=True),
                                   field("scope", "Keep it", "choice", default="server", choices=list(VARIABLE_SCOPES)),
                                   field("amount", "Add (use a minus sign to take away)", "integer", required=True, min=-1000000, max=1000000, default=1)]},
    "stop": {"label": "Stop here", "group": "Flow", "bot": [], "editor": [], "fields": []},
    "cooldown": {"label": "Only if not done lately (cooldown)", "group": "Flow", "bot": [], "editor": [],
                 "fields": [field("per", "For whom", "choice", default="member", choices=["member", "channel", "server"],
                                  choice_labels={"member": "Each member", "channel": "Each channel", "server": "The whole server"}),
                            field("seconds", "How long", "duration", required=True, min=1, max=MAX_COOLDOWN_SECONDS, default=3600)],
                 "branches": [{"port": "ready", "label": "Ready"}, {"port": "cooling", "label": "On cooldown"}]},
    "run_command": {"label": "Run a command", "group": "Commands", "bot": [], "editor": [],
                    "fields": [field("command", "Command", "command", required=True, runnable=True,
                                     help="It runs as whoever saved this automation, with their permissions. Only commands that work without a person can be picked."),
                               field("channel", "Run it in", "channel", help="Commands that act on \"this channel\" act here. Leave empty for the channel it happened in."),
                               field("reply", "Where its reply goes", "choice", default="here", choices=["here", "channel", "dm", "none"],
                                     help="A private reply (one only whoever runs the command would see) never goes to the channel it happened in: "
                                          "it goes by DM to the member or to a channel you choose."),
                               field("reply_channel", "Reply channel", "channel", help="Only for \"A channel I choose\".")]},
    # Music (owner decisions 2026-12-03): blocks to build a music bot from, such as
    # "follow members into voice" or a 24/7 radio. Saving one needs Manage Server.
    "music_join": {
        "label": "Join a voice channel", "group": "Music", "bot": ["connect", "speak"], "editor": ["manage_guild"],
        "help": "The bot joins (or moves to) a voice channel and remembers how this session behaves. Put it before Play.",
        "fields": [field("channel", "Voice channel", "channel", channel_types=["voice"],
                         help="Leave empty for the voice channel the event happened in, or else the one the member is in."),
                   field("when_busy", "If the bot is in another voice channel", "choice", default="idle", choices=list(MUSIC_WHEN_BUSY),
                         choice_labels={"never": "Stay there (this block fails)", "idle": "Move if nothing is playing there",
                                        "empty": "Move if nobody is listening there", "always": "Always move"}),
                   field("leave_when_empty", "Leave when everyone leaves", "bool", default=True,
                         help="Off: it stays even when nobody is listening. Turning either switch off makes this an always-on session, "
                              "and the bot allows only so many of those at once across all its servers."),
                   field("leave_when_idle", "Leave when the queue runs out", "bool", default=True,
                         help="On: it leaves 3 minutes after the last song. Off: it stays in the channel."),
                   field("control", "Who can change the music", "choice", default="everyone", choices=list(MUSIC_CONTROL),
                         choice_labels={"everyone": "Everyone (the usual music rules)", "queue": "People can only add songs",
                                        "staff": "Only Manage Server and the DJ admin role"},
                         help="Manage Server and the DJ admin role can always change it, and /music clear always works for them."),
                   field("announce", "Post \"Now playing\" in", "choice", default="voice_chat", choices=list(MUSIC_ANNOUNCE),
                         choice_labels={"voice_chat": "The voice channel's own chat", "channel": "A channel I choose", "none": "Nowhere"}),
                   field("announce_channel", "Channel for \"Now playing\"", "channel", help="Only for \"A channel I choose\".")],
    },
    "music_play": {
        "label": "Play a song, stream or playlist", "group": "Music", "bot": [], "editor": ["manage_guild"],
        "help": "Needs the bot in a voice channel (a Join block first). Livestreams play until something skips them.",
        "fields": [field("source", "Play", "choice", default="search", choices=["search", "playlist"],
                         choice_labels={"search": "A search or link", "playlist": "A saved playlist"}),
                   field("query", "Search or link", "template", max=300,
                         help="A song name, or a YouTube, SoundCloud, Bandcamp or Vimeo link: a video, a livestream or a whole playlist."),
                   field("playlist", "Playlist", "text", max=300,
                         help="The name of a playlist of whoever saved this automation, or the website link of anyone's public playlist."),
                   field("when", "When", "choice", default="queue", choices=list(MUSIC_WHEN),
                         choice_labels={"queue": "Add to the end of the queue", "next": "Play next", "now": "Play now (skip what's playing)",
                                        "idle": "Only if nothing is playing"}),
                   field("shuffle", "Shuffle", "bool", default=False, help="For playlists: queue the songs in a random order.")],
    },
    "music_control": {
        "label": "Control the music", "group": "Music", "bot": [], "editor": ["manage_guild"],
        "fields": [field("action", "Do", "choice", default="skip", choices=["skip", "pause", "resume", "stop", "shuffle"],
                         choice_labels={"skip": "Skip the song", "pause": "Pause", "resume": "Resume",
                                        "stop": "Stop and clear the queue", "shuffle": "Shuffle the queue"})],
    },
    "music_volume": {"label": "Set the music volume", "group": "Music", "bot": [], "editor": ["manage_guild"],
                     "fields": [field("percent", "Volume (%)", "number", required=True, default=50, min=0, max=100)]},
    "music_loop": {"label": "Set music looping", "group": "Music", "bot": [], "editor": ["manage_guild"],
                   "fields": [field("mode", "Loop", "choice", default="queue", choices=["off", "track", "queue"],
                                    choice_labels={"off": "Off", "track": "The current song", "queue": "The whole queue"})]},
    "music_autoplay": {"label": "Set music autoplay", "group": "Music", "bot": [], "editor": ["manage_guild"],
                       "help": "Autoplay keeps similar songs coming when the queue runs out. This changes it for this session only.",
                       "fields": [field("mode", "Autoplay", "choice", default="on", choices=["on", "off", "server"],
                                        choice_labels={"on": "On", "off": "Off", "server": "As the server's music settings say"})]},
    "music_leave": {"label": "Leave the voice channel", "group": "Music", "bot": [], "editor": ["manage_guild"],
                    "help": "Stops the music, clears the queue and leaves.", "fields": []},
    "run_tag": {"label": "Run a tag", "group": "Tags", "bot": ["send_messages"], "editor": [],
                "fields": [field("tag", "Tag", "tag", required=True),
                           field("channel", "Channel", "channel", help="Leave empty for the channel it happened in.")]},
    "decide_response": {"label": "Approve or deny the response", "group": "Forms", "needs": "response", "bot": [], "editor": ["manage_guild"],
                        "help": "Only for forms that review responses. The form's own approve or deny actions and its message to the person run too. Ban appeals can be denied but not approved (that would unban).",
                        "fields": [field("decision", "Decision", "choice", default="approve", choices=["approve", "deny"],
                                         choice_labels={"approve": "Approve", "deny": "Deny"}),
                                   field("note", "Note to the person (optional)", "template", max=500)]},
    "set_form_open": {"label": "Open or close a form", "group": "Forms", "bot": [], "editor": ["manage_guild"],
                      "fields": [field("form", "Form", "form", required=True),
                                 field("state", "Make it", "choice", default="open", choices=["open", "closed"],
                                       choice_labels={"open": "Open", "closed": "Closed"})]},
    "post_form_button": {"label": "Post a form's button", "group": "Forms", "bot": ["send_messages", "embed_links"], "editor": [],
                         "help": "Posts the form's message and button, as set on its page.",
                         "fields": [field("form", "Form", "form", required=True),
                                    field("channel", "Channel", "channel", help="Leave empty for the channel it happened in.")]},
    "post_answers": {"label": "Post the answers", "group": "Forms", "needs": "response", "bot": ["send_messages", "embed_links"], "editor": [],
                     "help": "The whole response as an embed, one field a question.",
                     "fields": [field("where", "Send to", "choice", default="channel", choices=["channel", "dm"],
                                      choice_labels={"channel": "A channel", "dm": "The member's DMs"}),
                                field("channel", "Channel", "channel", help="Leave empty for the channel it happened in."),
                                field("text", "Text above the answers (optional)", "template", max=1000)]},
    "block_command": {"label": "Block it", "group": "Commands", "needs": "block", "bot": [], "editor": [],
                      "fields": [field("message", "What the person sees (only them)", "template", max=500, default="You can't use this command right now.",
                                       help="Leave empty to block without a message. The rest of this automation stops here.")]},
}
# The only steps a "A command is about to run" automation may have: deciding
# has to be quick, so nothing that waits on Discord comes before the decision.
# Acting on the command (logging it, telling a channel) is a job for a
# "A command was used" automation, which sees blocked commands too.
# Help for nodes that don't carry their own (owner, 2026-12-06): one plain sentence, a Discord limit only where it
# bites, and for events the variables they give. Shown in the node's "i" and the editor's Help menu.
_NODE_HELP = {
    # ---- events ----
    "member_join": "Runs when someone joins the server, bots included. Gives: member.",
    "member_leave": "Runs when someone leaves, is kicked or is banned; they are already gone. Gives: member.",
    "message_sent": "Runs when someone posts a message that matches your filters. Gives: member, channel, message.",
    "message_edited": "Runs when someone edits a message that matches your filters; message.before has the old text. Gives: member, channel, message.",
    "message_deleted": "Runs when a message is deleted; the message is gone, but its text can still be read. Gives: member, channel, message.",
    "reaction_added": "Runs when someone adds a reaction, optionally only one emoji or one message. Gives: member, channel, message, emoji.",
    "reaction_removed": "Runs when someone takes a reaction back, optionally only one emoji or one message. Gives: member, channel, message, emoji.",
    "role_added": "Runs when a member gets a role, from anyone or anything. Gives: member, role.",
    "role_removed": "Runs when a member loses a role, from anyone or anything. Gives: member, role.",
    "nickname_changed": "Runs when a member's server nickname changes. Gives: member, nickname (before and after).",
    "boost_start": "Runs when a member starts boosting the server. Gives: member.",
    "boost_stop": "Runs when a member's boost ends. Gives: member.",
    "timeout_started": "Runs when a member is timed out, by a moderator or by the bot. Gives: member.",
    "voice_join": "Runs when a member joins a voice channel, optionally only one. Gives: member, channel.",
    "voice_leave": "Runs when a member leaves voice, optionally only one channel. Gives: member, channel.",
    "voice_move": "Runs when a member moves from one voice channel to another; voice.before is the one they left. Gives: member, channel, voice.",
    "channel_created": "Runs when a channel is created in the server. Gives: channel.",
    "button_pressed": "Posts a button with the text you set and runs each time someone presses it. Gives: member, channel.",
    "form_submitted": "Runs when someone sends one of the server's forms, optionally only one form. Gives: member, form, the response, and each answer as an output once a form is picked.",
    "suggestion_posted": "Runs when someone posts a suggestion with the Suggestions module. Gives: member, channel, suggestion.",
    "case_recorded": "Runs when a moderator warns, mutes, kicks, bans or unbans someone through the bot. Gives: member, case.",
    "command_before": "Runs just before a command runs, so your blocks can still block it. Gives: member, channel, command.",
    "command_used": "Runs after a command was used, optionally only when it worked, failed or was refused. Gives: member, channel, command.",
    "tag_before": "Runs just before a tag posts, so your blocks can still block it. Gives: member, channel, tag.",
    "form_before": "Runs just before someone's answers to a form are taken, so your blocks can still refuse them with Block it. Gives: member, form, the answers.",
    "form_decided": "Runs when staff (or an automation) approve or deny a form response. Gives: member, form, the response and its answers.",
    "form_ticket": "Runs when a form's ticket is marked solved, closed, or waits on the staff or the member. Gives: member, the ticket channel, form, response.",
    "form_open_changed": "Runs when a form opens or closes: by hand, on its schedule, or when it fills up. Gives: form.",
    "decide_response": "Approves or denies the response this event is about, like staff would on the website. The form has to review responses.",
    "set_form_open": "Opens or closes one of the server's forms.",
    "post_form_button": "Posts a form's message with its button in a channel, as set on the form's page.",
    "post_answers": "Posts the response's answers as an embed in a channel, or sends them to the member in a DM.",
    "tag_used": "Runs after someone used a tag. Gives: member, channel, tag, and the tag's reply as the message.",
    "schedule": "Runs on the schedule you set, in the time zone you pick; there is no member or channel, so pick where to post. Gives: nothing.",
    "signal_received": "Runs when another automation fires a signal with this name. Gives: signal, and the member and channel it was fired with.",

    # ---- conditions (yes/no reporters) ----
    "has_role": "Yes when the member has any of these roles.",
    "lacks_role": "Yes when the member has none of these roles.",
    "account_age": "Compares how many days old the member's Discord account is.",
    "member_age": "Compares how many days the member has been in this server.",
    "is_bot": "Yes when the member is a bot (or no, if you set it that way).",
    "is_boosting": "Yes when the member is boosting the server (or no, if you set it that way).",
    "in_channel": "Yes when the event happened in one of these channels or categories.",
    "not_in_channel": "Yes when the event happened outside all of these channels and categories.",
    "message_text": "Yes when the message text matches, by contains, whole word, exact, starts with or a regex.",
    "message_has": "Yes when the message has an attachment, a link or a Discord invite (or doesn't, if you set it that way).",
    "message_length": "Compares how many characters the message has.",
    "time_between": "Yes when the current hour is in the range you set, in your time zone; a range like 22 to 6 wraps past midnight.",
    "weekday": "Yes on the days of the week you tick, in your time zone.",
    "variable": "Compares a saved variable with a value.",
    "command_option": "Compares one option the person typed in the command with a value.",
    "chance": "Yes at random, as often as the percent you set.",

    # ---- actions ----
    "send_message": "Posts a message, an embed or both in the channel you pick. A message can be up to 2000 characters.",
    "reply": "Replies to the event's message in the same channel.",
    "dm_member": "Sends the member a direct message. It fails quietly when they have DMs from server members turned off.",
    "react": "Adds an emoji reaction to the event's message. A message can hold up to 20 different emoji.",
    "remove_reactions": "Removes the reactions on the event's message, or only one emoji's.",
    "delete_message": "Deletes the event's message.",
    "pin_message": "Pins the event's message in its channel.",
    "unpin_message": "Unpins the event's message.",
    "publish_message": "Publishes the event's message to servers that follow the channel. Only works in announcement channels, at most 10 times an hour per channel.",
    "create_thread": "Starts a public thread on the event's message with the name you set.",
    "purge": "Deletes up to 100 recent messages in a channel. Discord won't bulk delete messages older than 14 days.",
    "add_role": "Gives the member a role. The bot's own role must be above it in Server Settings.",
    "remove_role": "Takes a role from the member. The bot's own role must be above it in Server Settings.",
    "temp_role": "Gives the member a role and takes it back when the time is up (1 minute to 30 days, within about 30 seconds), even after a restart or if the automation is deleted.",
    "toggle_role": "Takes the role away if the member has it and gives it otherwise, then runs Added or Removed (and Next after either). The bot's own role must be above it.",
    "set_nickname": "Changes the member's server nickname, up to 32 characters. Nobody can change the server owner's nickname.",
    "create_channel": "Makes a text channel, voice channel or category; wire its New channel output into later blocks. At most 10 per server every 10 minutes, and Discord allows 500 channels per server.",
    "delete_channel": "Deletes a channel, thread or category for good, if whoever published the automation could delete it themselves; a category's channels stay. At most 5 per server every 10 minutes.",
    "lock": "Stops @everyone from sending messages in a channel.",
    "unlock": "Lets @everyone send messages in a channel again.",
    "slowmode": "Sets how many seconds members wait between messages in a channel, up to 6 hours; 0 turns it off.",
    "rename_channel": "Renames a channel. Discord allows only 2 renames per channel every 10 minutes.",
    "set_topic": "Sets a channel's topic. Discord allows only 2 topic or name changes per channel every 10 minutes.",
    "warn_member": "Warns the member and records a case, which counts toward the server's warning steps.",
    "timeout_member": "Times the member out, so they can't talk or react, for up to 28 days.",
    "remove_timeout": "Lifts the member's timeout early.",
    "kick_member": "Removes the member from the server; they can come back with an invite. The bot can't kick the owner or anyone with a higher role.",
    "move_voice": "Moves the member to another voice channel, if they are in voice.",
    "disconnect_voice": "Disconnects the member from voice, if they are in voice.",
    "music_control": "Skips, pauses, resumes, stops or shuffles the music that's playing.",
    "music_loop": "Sets the music to loop the current song, the whole queue, or nothing.",
    "music_volume": "Sets the music volume, up to 100 percent.",
    "run_command": "Runs one of the bot's commands in the channel you pick.",
    "block_command": "Stops the command or tag from running and shows the person your message (only them).",
    "run_tag": "Posts one of the server's tags in the channel you pick, the same way /tag does. \"A tag is used\" automations see it only if they let the bot's own actions start them.",

    # ---- control and variables ----
    "if": "Runs the then branch when the condition is yes, and the else branch when it's no.",
    "stop": "Ends this run here; nothing after it runs.",
    "cooldown": "Runs Ready the first time and starts the cooldown, then On cooldown until it is over, for each member, each channel or the whole server; it is kept across restarts.",
    "run_automation": "Runs another automation of this server with the same member and channel, then carries on.",
    "fire_signal": "Fires a signal that every automation listening for its name picks up.",
    "set_variable": "Saves a value under a name, for this run, the member or the whole server.",
    "change_variable": "Adds a number to a saved variable; use a minus sign to take away.",
}
for _key, _text in _NODE_HELP.items():
    _spec = TRIGGERS.get(_key) or CONDITIONS.get(_key) or STEPS.get(_key)
    if _spec is not None and not _spec.get("help"):
        _spec["help"] = _text

BEFORE_STEPS = ("block_command", "if", "stop", "set_variable", "change_variable")
DECIDING_TRIGGERS = ("command_before", "tag_before", "form_before")  # run at once, and may block what is about to happen
# Automations marked limit_exempt (only the ones the /autorole migration made,
# owner decision 2026-12-02) skip the rate limits when one of these triggers
# starts them directly. The bot can't cause these, so such a run can't loop;
# anything it chains into is limited as usual.
EXEMPT_TRIGGERS = ("member_join",)
# Blocks that can give a role: one with moderation permissions can't be given out by an event anyone can cause (access.elevated_problems).
GIVES_ROLE = ("add_role", "toggle_role", "temp_role")
FLOW_TYPES = ("if", "wait", "wait_until", "run_automation", "fire_signal", "set_variable", "change_variable", "stop", "block_command", "cooldown")
_NAME = re.compile(r"^[a-z0-9_-]{1,32}$")  # signals; also how older names are read
VARIABLE_NAME = re.compile(r"^[a-z0-9_]{1,32}$")  # new variable names: {var.x} reads letters, digits and _ (audit 5, F-223)

# Permissions everyone needs to build automations at all (Manage Server); the
# panel's Modules area can stand in for it (utils/automations/access.py).
BUILD_PERMISSION = "manage_guild"


def catalog() -> dict[str, Any]:
    """Everything the builder offers, for the website."""
    from utils.automations import variables  # here, so the two modules don't import each other at load

    from utils.automations import graph, module_graph

    nodes = graph.node_catalog()
    nodes.update(module_graph.node_types())  # the module editor's locked nodes
    triggers = {key: {k: v for k, v in spec.items()} for key, spec in TRIGGERS.items()}
    triggers.update(module_graph.triggers())  # shown only: never valid in a saved rule
    return {
        "version": SCHEMA_VERSION, "limits": dict(LIMITS), "cooldown_scopes": list(COOLDOWN_SCOPES),
        "ping_danger": PING_DANGER,  # the editor offers the tick for a block that pings (audit 5, UX-93)
        "triggers": triggers,
        "conditions": CONDITIONS, "steps": STEPS, "operators": graph.OPERATORS, "variables": variables.CATALOG,
        "nodes": nodes, "socket_types": list(graph.TYPES),
        "builtins": builtins.catalog(),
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
        text = str(raw) if spec.get("strip") is False else str(raw).strip()  # separators keep their spaces
        limit = int(spec.get("max", LIMITS["text_length"]))
        if len(text) > limit:
            raise RuleError(f"{label}: at most {limit} characters.", where=where)
        if spec["key"] == "embed_color":
            if not _COLOR.match(text):
                raise RuleError(f"{label}: give a color like #5865f2.", where=where)
            return "#" + text.lstrip("#").lower()
        return text
    if kind == "decimal":
        try:
            value = float(str(raw).replace(",", "").strip())
        except ValueError:
            raise RuleError(f"{label}: give a number.", where=where) from None
        if value != value or abs(value) > 1e12:  # NaN or far too big
            raise RuleError(f"{label}: give a number.", where=where)
        return int(value) if value == int(value) else value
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
        if spec["key"] == "signal":
            if not _NAME.match(text):
                raise RuleError(f"{label}: use up to 32 lowercase letters, numbers, - and _.", where=where)
        elif not VARIABLE_NAME.match(text):
            raise RuleError(f"{label}: use up to 32 lowercase letters, numbers and _.", where=where)
        return text
    if kind in ("tag", "tags"):
        from utils.tags import NAME_PATTERN, normalize_name

        names = []
        for value in (raw if isinstance(raw, list) else [raw] if kind == "tag" else str(raw).replace(",", " ").split()):
            name = normalize_name(str(value))
            if not NAME_PATTERN.fullmatch(name):
                raise RuleError(f"{label}: choose a tag from the list.", where=where)
            if name not in names:
                names.append(name)
        if len(names) > 25:
            raise RuleError(f"{label}: at most 25.", where=where)
        if kind == "tag":
            return names[0]
        return names
    if kind == "form":
        text = " ".join(str(raw).split())  # a form's number; older automations hold its title
        if len(text) > 100:
            raise RuleError(f"{label}: choose a form.", where=where)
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
        if not is_digits(text) or int(text) == 0:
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
            patterns.check(text)
        except patterns.PatternError as exc:
            raise RuleError(f"That pattern doesn't work: {exc}.", where=where) from None


def provides(trigger_type: str) -> set[str]:
    return set(TRIGGERS.get(trigger_type, {}).get("provides", []))


def _part_id(part: dict[str, Any]) -> str | None:
    """A step's or condition's own id, if it has a usable one (uniqueness is checked over the whole rule)."""
    value = part.get("id")
    return value if isinstance(value, str) and _PART_ID.match(value) else None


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
    """The rule as a checked, cleaned graph (version 1 rules are turned into
    one), or RuleError saying what is wrong first and where."""
    from utils.automations import graph

    return graph.validate(rule)


def blocks(rule: Any) -> list[dict[str, Any]]:
    """Every block (step) of a rule, version 1 or 2, wired in or not."""
    from utils.automations import graph

    return graph.nodes_of(rule, "block")


def reporters(rule: Any) -> list[dict[str, Any]]:
    """Every condition and operator node of a rule."""
    from utils.automations import graph

    return graph.nodes_of(rule, "reporter")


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
    """Every step of a version 1 step list, including those inside branches
    (waits saved before version 2 hold such lists)."""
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


PING_DANGER = "This can ping @everyone or roles automatically (at most twice in 10 minutes per server)."


def dangers(rule: dict[str, Any]) -> list[str]:
    """The warnings someone has to tick before saving this rule."""
    seen = []
    for step in blocks(rule):
        warning = STEPS.get(step["type"], {}).get("danger") or (_command(step) or {}).get("danger")
        if warning and warning not in seen:
            seen.append(warning)
        if step.get("options", {}).get("ping_roles") and PING_DANGER not in seen:
            seen.append(PING_DANGER)
    return seen


def private_reply_notes(rule: dict[str, Any]) -> list[str]:
    """Shown on saving: commands whose private answer won't go "here" (see
    commands.PRIVATE_RESULTS). Explained, not refused."""
    from utils.automations import commands

    notes = []
    for step in blocks(rule):
        name = (_command(step) or {}).get("name")
        if name in commands.PRIVATE_RESULTS and step.get("options", {}).get("reply", "here") == "here":
            note = f"/{name}: {commands.PRIVATE_RESULT_NOTE}"
            if note not in notes:
                notes.append(note)
    return notes


def permissions_needed(rule: dict[str, Any]) -> tuple[set[str], set[str]]:
    """(bot permissions, editor permissions) the rule's steps need."""
    bot, editor = set(), set()
    for step in blocks(rule):
        spec = STEPS.get(step["type"], {})
        bot |= set(spec.get("bot", []))
        editor |= set(spec.get("editor", []))
        editor |= set((_command(step) or {}).get("permissions", []))  # whoever saves it must be able to run the command themselves
        if step["type"] == "create_channel" and step.get("options", {}).get("roles"):
            bot.add("manage_roles")  # "Only these roles can see it" sets permission overwrites
            editor.add("manage_roles")
        if step.get("options", {}).get("ping_roles"):
            bot.add("mention_everyone")
            editor.add("mention_everyone")
    return bot, editor


def role_ids(rule: dict[str, Any]) -> set[int]:
    """Roles the rule's steps give or take (they have to be under the editor's and the bot's top role)."""
    found = set()
    for step in blocks(rule):
        role = step.get("options", {}).get("role")
        if role and is_digits(role):
            found.add(int(role))
    return found


# ---------- Scratch-style names (owner decision 2026-12-03, the list the owner approved) ----------
# What the editor and the run log show. Each spec keeps its older wording as
# "phrase", which reads better inside a sentence (summaries: "When a member
# joins: give the member a role").
SCRATCH_LABELS: dict[str, str] = {
    # events
    "message_sent": "When a message is sent", "message_edited": "When a message is edited", "message_deleted": "When a message is deleted",
    "reaction_added": "When a reaction is added", "reaction_removed": "When a reaction is removed",
    "member_join": "When a member joins", "member_leave": "When a member leaves",
    "role_added": "When a member gets a role", "role_removed": "When a member loses a role",
    "boost_start": "When a member starts boosting", "boost_stop": "When a member stops boosting",
    "nickname_changed": "When a member changes nickname",
    "voice_join": "When a member joins a voice channel", "voice_leave": "When a member leaves a voice channel",
    "voice_move": "When a member moves voice channel", "case_recorded": "When a moderator acts on a member",
    "form_submitted": "When a form is sent", "suggestion_posted": "When a suggestion is posted", "button_pressed": "When a button is pressed",
    "signal_received": "When I receive a broadcast", "command_before": "When a command is about to run", "command_used": "When a command is used",
    "tag_before": "When a tag is about to run", "tag_used": "When a tag is used", "form_before": "When a form is about to be sent",
    "form_decided": "When a response is decided", "form_ticket": "When a form ticket changes", "form_open_changed": "When a form opens or closes",
    "member_banned": "When a member is banned", "member_unbanned": "When a member is unbanned",
    "timeout_started": "When a member is timed out", "timeout_ended": "When a member's timeout is lifted",
    "thread_created": "When a thread is created", "channel_created": "When a channel is created", "channel_deleted": "When a channel is deleted",
    "schedule": "When the schedule fires",
    "music_track_started": "When a song starts", "music_queue_ended": "When the music queue runs out", "music_left": "When the bot leaves voice",
    "music_track_skipped": "When a song is skipped", "music_queue_cleared": "When the music queue is cleared",
    "bot_online": "When the bot comes online",
    # conditions (yes/no Sensing blocks)
    "has_role": "member has role?", "lacks_role": "member doesn't have role?", "account_age": "account age?", "member_age": "time in server?",
    "is_bot": "member is bot?", "is_boosting": "member is boosting?", "in_channel": "in channel?", "not_in_channel": "not in channel?",
    "message_text": "message text matches?", "message_has": "message has?", "message_length": "message length?",
    "time_between": "hour of day?", "weekday": "day of week?", "variable": "variable is?", "command_option": "option is?", "chance": "chance?",
    # blocks
    "send_message": "Send message", "reply": "Reply to message", "dm_member": "DM member", "react": "Add reaction",
    "delete_message": "Delete message", "pin_message": "Pin message", "unpin_message": "Unpin message", "edit_message": "Edit sent message",
    "remove_reactions": "Remove reactions", "create_thread": "Start thread", "publish_message": "Publish message",
    "add_role": "Add role", "remove_role": "Remove role", "toggle_role": "Toggle role", "temp_role": "Add role for", "set_nickname": "Set nickname to", "create_channel": "Create channel", "delete_channel": "Delete channel", "lock": "Lock channel", "unlock": "Unlock channel",
    "slowmode": "Set slowmode to", "purge": "Purge messages", "rename_channel": "Rename channel to", "warn_member": "Warn member",
    "remove_timeout": "Lift timeout", "move_voice": "Move to voice channel", "voice_mute": "Set voice mute / deafen", "disconnect_voice": "Disconnect from voice",
    "set_topic": "Set topic to", "send_to_log": "Post in log channel", "timeout_member": "Timeout member for", "kick_member": "Kick member",
    "if": "If then / else", "wait": "Wait", "wait_until": "Wait until", "run_automation": "Call automation", "fire_signal": "Broadcast",
    "set_variable": "Set variable to", "change_variable": "Change variable by", "stop": "Stop", "cooldown": "Cooldown", "run_command": "Run command",
    "block_command": "Block it", "run_tag": "Run tag", "decide_response": "Approve / deny response", "set_form_open": "Open / close form",
    "post_form_button": "Post form button", "post_answers": "Post answers",
    "music_join": "Join voice channel", "music_play": "Play music", "music_control": "Control music", "music_volume": "Set music volume to",
    "music_loop": "Set music loop to", "music_autoplay": "Set music autoplay to", "music_leave": "Leave voice channel",
}
# A module spot keeps its own name ("Welcome module: after the greeting").
SCRATCH_LABELS.update({key: spec["scratch"] for key, spec in TRIGGERS.items() if spec.get("builtin")})
# Choice values the editor shows with other words.
CHOICE_LABELS: dict[str, dict[str, str]] = {
    "scope": {"local": "Local (this run)", "server": "Global", "member": "Per-member"},
}
for _table in (TRIGGERS, CONDITIONS, STEPS):
    for _key, _spec in _table.items():
        _spec.setdefault("phrase", _spec["label"])
        _spec["label"] = SCRATCH_LABELS.get(_key, _spec["label"])
        for _field in _spec["fields"]:
            if _field["kind"] == "choice" and _field["key"] in CHOICE_LABELS:
                _field["choice_labels"] = CHOICE_LABELS[_field["key"]]

_TRIGGER_TEXT = {key: spec["phrase"][0].lower() + spec["phrase"][1:] for key, spec in TRIGGERS.items()}


def summary(rule: dict[str, Any], names: dict[str, str] | None = None) -> str:
    """One sentence saying what the rule does, for lists. `names` maps channel
    and role IDs to names."""
    names = names or {}

    def name(raw: str, prefix: str) -> str:
        return f"{prefix}{names.get(str(raw), raw)}"

    trigger = rule.get("trigger") if isinstance(rule.get("trigger"), dict) else {}
    trigger_type = trigger.get("type") if isinstance(trigger.get("type"), str) else ""
    text = "When " + _TRIGGER_TEXT.get(trigger_type, "something happens")
    options = trigger.get("options") if isinstance(trigger.get("options"), dict) else {}
    if trigger_type == "schedule":
        from utils.automations import schedule

        text = "On a schedule (" + schedule.describe(options) + ")"
    if options.get("text"):
        text += f" {options.get('match', 'contains').replace('starts', 'starting with').replace('word', 'with the word').replace('exact', 'exactly')} \"{options['text'][:40]}\""
    if options.get("channels"):
        text += " in " + ", ".join(name(c, "#") for c in options["channels"][:3])
    if options.get("roles"):
        text += " (" + ", ".join(name(r, "@") for r in options["roles"][:3]) + ")"
    if trigger_type.startswith("command_"):
        text += f" (/{options['command']})" if options.get("command") else " (any command)"
        if options.get("result") not in (None, "", "any"):
            text += {"worked": " and it worked", "refused": " and it was refused", "wrong_channel": " in the wrong channel",
                     "failed": " and it broke", "blocked": " and an automation blocked it"}.get(options["result"], "")
    from utils.automations import graph

    rule = graph.ensure_v2(rule)
    conditions = _feeding_conditions(rule)
    if conditions:
        joiner = " or " if _only_if_gate(rule) == "or" else " and "
        text += ", if " + joiner.join(CONDITIONS[c["type"]]["phrase"][0].lower() + CONDITIONS[c["type"]]["phrase"][1:] for c in conditions[:3])
        if len(conditions) > 3:
            text += f" (+{len(conditions) - 3})"
    order = graph.flow_order(rule)
    parts = []
    for step in order[:4]:
        label = STEPS.get(step["type"], {}).get("phrase", step["type"])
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
    more = len(order) - 4
    return text + ": " + ", then ".join(parts) + (f" (+{more} more)" if more > 0 else "") + "."




def _feeding_conditions(rule: dict[str, Any]) -> list[dict[str, Any]]:
    """Condition nodes wired (straight or through gates) into the Event's Only if."""
    from utils.automations import graph

    return [n for n in graph.upstream(rule, graph.EVENT_ID, "only_if") if n["type"] in CONDITIONS]


def _only_if_gate(rule: dict[str, Any]) -> str | None:
    source = next((l["from"] for l in rule.get("links", []) if l["to"] == "trigger" and l["toPort"] == "only_if"), None)
    node = next((n for n in rule.get("nodes", []) if n["id"] == source), None)
    return node["type"] if node else None
