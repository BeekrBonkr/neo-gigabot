"""Module nodes: each module's automatic side drawn as nodes a server can
customize a little (owner decisions 2026-12-05).

Wording (owner, 2026-12-05): automations are fully customizable; modules have
limited node customizing. Nothing a person sees calls a module or its
customizations an automation. "Built-in" is only this code's name for a
module's node layout.

A module's layout is the event it starts on, the module's own code as locked
("sealed") blocks, and the module's settings as knobs on those blocks. It
ships with the bot, is switched on and off by the module's switch, and its
customizations don't count toward the automations cap.

What a server can change, besides the knobs, is what goes in its sockets:

- a gate socket holds conditions only. The module asks it before it acts
  (utils/automations/hooks.py gate). "only_if" gates let the module act when
  the conditions say yes; "skip_when" gates (safety modules) make it stand
  down when they say yes. A broken or slow gate never stops the module.
- an after socket holds blocks that run once the module has acted, with what
  it did (the member, the message it posted, the channel it made).

Each socket's customization is stored as an automation row (builtin column set) whose event is the
socket's own trigger (socket_trigger below), so drafts, publishing, the run
log and the node editor work for customizations as they do for automations,
but lists, counts and wording keep them apart. This
file must not import utils/automations/model.py: model imports it.
"""

from __future__ import annotations

from typing import Any

PREFIX = "builtin:"
GATE_MODES = ("only_if", "skip_when")

# Variables that only a socket fills in (merged into variables.CATALOG).
VARIABLES: dict[str, list[tuple[str, str, str]]] = {
    "starboard": [
        ("starboard.stars", "How many stars the message has", "5"),
        ("starboard.link", "Link to the post on the starboard", "https://discord.com/channels/1/2/3"),
        ("starboard.message_link", "Link to the starred message", "https://discord.com/channels/1/2/4"),
    ],
    "room": [("room.owner", "Who the room was made for", "Sam")],
    "automod": [
        ("automod.rule", "Which rule the message broke", "Invite links"),
        ("automod.action", "What automod did: delete, warn or mute", "warn"),
    ],
    "antiraid": [
        ("antiraid.reason", "Why anti-raid turned them away", "Account too new"),
    ],
    "lockdown": [
        ("lockdown.joins", "How many accounts joined to start it", "10"),
        ("lockdown.minutes", "How long the lockdown lasts, in minutes", "10"),
    ],
    "log": [("log.title", "What happened, as the log's title says", "Message Deleted")],
    "appeal": [("appeal.from", "The name of whoever sent the appeal (they are banned, so not a member)", "Sam")],
    "warning": [
        ("warning.count", "How many warnings the member has (in the window, if one is set)", "3"),
        ("warning.action", "What the warning limit does: mute, kick or ban", "mute"),
    ],
}

# key -> the built-in. module: the key in utils/modules.py MODULES (its switch).
# blocks: the sealed blocks, each with the settings keys it reads (its knobs).
# chain: the order the module editor draws them in (spots and blocks, top to bottom).
# sockets: id -> what a server can plug in there.
BUILTINS: dict[str, dict[str, Any]] = {
    "welcome": {
        "name": "Welcome", "module": "welcome", "settings": "welcome", "chain": ["gate", "greet", "after"],
        "summary": "Greets each new member in your welcome channels (text, embed and the welcome card) and can DM them.",
        "events": ["A member joins"],
        "blocks": [{"id": "greet", "label": "Greet the member", "about": "Posts the greeting in the welcome channels and sends the welcome DM.",
                    "knobs": ["welcome_channel_ids", "join_message", "welcome_styles", "welcome_embed_title", "welcome_embed_color",
                              "welcome_embed_image_url", "welcome_embed_footer", "welcome_card_title", "welcome_card_subtitle",
                              "welcome_dm_message", "welcome_delete_after"]}],
        "sockets": {
            "gate": {"kind": "gate", "mode": "only_if", "label": "Only greet if", "provides": ["member"],
                     "help": "Conditions the new member has to meet to be greeted, like an account older than a day. Members anti-raid turns away are never greeted."},
            "after": {"kind": "after", "label": "After the greeting", "provides": ["member", "channel", "message"],
                      "help": "Runs after the greeting is posted. The channel and message are the first greeting posted; with only a DM set up, there are none."},
        },
    },
    "leave": {
        "name": "Leave messages", "module": "leave", "settings": "leave", "chain": ["gate", "post", "after"],
        "summary": "Posts a message in your leave channels when a member leaves.",
        "events": ["A member leaves"],
        "blocks": [{"id": "post", "label": "Post the leave message", "about": "Posts the leave message in the leave channels (or the welcome channels if none are set).",
                    "knobs": ["leave_channel_ids", "leave_message"]}],
        "sockets": {
            "gate": {"kind": "gate", "mode": "only_if", "label": "Only post if", "provides": ["member"],
                     "help": "Conditions the member who left has to meet for the message, like having been in the server a while."},
            "after": {"kind": "after", "label": "After the leave message", "provides": ["member", "channel", "message"],
                      "help": "Runs after the leave message is posted. The channel and message are the first one posted. The member has already left."},
        },
    },
    "member_roles": {
        "name": "Member roles", "module": "member_roles", "settings": "member_roles", "chain": ["gate", "restore", "after"],
        "summary": "Gives returning members back the roles they had when they left (sticky roles).",
        "events": ["A member who had roles joins again"],
        "blocks": [{"id": "restore", "label": "Give their roles back", "about": "Gives back the roles the member had when they left, except roles above the bot's and staff roles.",
                    "knobs": ["sticky_roles"]}],
        "sockets": {
            "gate": {"kind": "gate", "mode": "only_if", "label": "Only give roles back if", "provides": ["member"],
                     "help": "Conditions the returning member has to meet. When they don't, their roles are kept for next time."},
            "after": {"kind": "after", "label": "After roles are given back", "provides": ["member"],
                      "help": "Runs after the member gets their old roles back."},
        },
    },
    "verification": {
        "name": "Verification", "module": "verification", "settings": "verification", "chain": ["gate", "verify", "after"],
        "summary": "Gives members the verified role when they press the verification button.",
        "events": ["Someone presses the verify button"],
        "blocks": [{"id": "verify", "label": "Verify the member", "about": "Checks the account age and gives the verified role.",
                    "knobs": ["verify_role_id", "verify_min_account_age_days", "verify_message"]}],
        "sockets": {
            "gate": {"kind": "gate", "mode": "only_if", "label": "Only verify if", "provides": ["member", "channel"],
                     "help": "More conditions the member has to meet to be verified. When they don't, they are told to ask a moderator."},
            "after": {"kind": "after", "label": "After a member is verified", "provides": ["member", "channel"],
                      "help": "Runs after the member gets the verified role. The channel is where they pressed the button."},
        },
    },
    "honeypot": {
        "name": "Honeypot", "module": "honeypot", "settings": "honeypot", "chain": ["gate", "catch", "after"],
        "summary": "Removes anyone who posts in the honeypot channel (a trap for scam accounts).",
        "events": ["Someone posts in the honeypot channel"],
        "blocks": [{"id": "catch", "label": "Remove them", "about": "Deletes the message and bans, softbans or kicks whoever posted it. Moderators and bots are never caught.",
                    "knobs": ["honeypot_channel_id", "honeypot_action", "honeypot_exempt_roles", "honeypot_exempt_users"]}],
        "sockets": {
            "gate": {"kind": "gate", "mode": "skip_when", "label": "Leave them alone if", "provides": ["member", "channel", "message"],
                     "help": "When these conditions say yes, the honeypot lets this person be. If it breaks, the honeypot acts as usual."},
            "after": {"kind": "after", "label": "After someone is caught", "provides": ["member", "channel"],
                      "help": "Runs after someone is removed. The member is gone from the server; the channel is the honeypot."},
        },
    },
    "suggestions": {
        "name": "Suggestions", "module": "suggestions", "settings": "suggestions", "chain": ["gate", "post", "after"],
        "summary": "Posts members' /suggest ideas in the suggestions channel with voting buttons.",
        "events": ["Someone uses /suggest"],
        "blocks": [{"id": "post", "label": "Post the suggestion", "about": "Posts the idea with up and down vote buttons in the suggestions channel.",
                    "knobs": ["suggestions_channel_id"]}],
        "sockets": {
            "gate": {"kind": "gate", "mode": "only_if", "label": "Only take a suggestion if", "provides": ["member", "channel"],
                     "help": "Conditions the member has to meet to make a suggestion. The channel is where they used /suggest."},
            "after": {"kind": "after", "label": "After a suggestion is posted", "provides": ["member", "channel", "message", "suggestion"],
                      "help": "Runs after the suggestion is posted. The channel and message are the suggestion's own."},
        },
    },
    "automod": {
        "name": "Automod", "module": "automod", "settings": "automod", "chain": ["gate", "enforce", "after"],
        "summary": "Removes messages that break the rules you turned on (scam links, invites, banned words, mass mentions, spam) and can warn or mute.",
        "events": ["A message breaks one of automod's rules"],
        "blocks": [{"id": "enforce", "label": "Act on the message", "about": "Deletes the message, tells the member why, and warns or mutes them if that rule says so.",
                    "knobs": ["automod_scam_action", "automod_invites_action", "automod_words_action", "automod_banned_words", "automod_mentions_action",
                              "automod_mention_limit", "automod_crosspost_action", "automod_spam_action", "automod_spam_limit"]}],
        "sockets": {
            "gate": {"kind": "gate", "mode": "skip_when", "label": "Let it through if", "provides": ["member", "channel", "message", "automod"],
                     "help": "When these conditions say yes, automod leaves this message alone, like for a role you trust. If it breaks, automod acts as usual."},
            "after": {"kind": "after", "label": "After automod acts", "provides": ["member", "channel", "automod"],
                      "help": "Runs after automod removed a message (and warned or muted, if it did). The channel is where it was posted; the message is gone."},
        },
    },
    "antiraid": {
        "name": "Anti-raid", "module": "antiraid", "settings": "antiraid", "chain": ["gate", "turnaway", "after", "lockdown", "locked"],
        "lanes": [{"id": "join", "label": "A member joins", "chain": ["gate", "turnaway", "after"]},
                  {"id": "raid", "label": "Too many accounts join at once", "chain": ["lockdown", "locked"]}],
        "summary": "Turns away new accounts that are too young and locks the server down when too many accounts join at once.",
        "events": ["A member joins"],
        "blocks": [{"id": "turnaway", "label": "Turn away a new member", "about": "Kicks an account that is too new, or anyone joining during a lockdown, and tells them why.",
                    "knobs": ["antiraid_min_account_age_days"]},
                   {"id": "lockdown", "label": "Lock down on a join wave", "about": "Starts a lockdown when too many accounts join too quickly.",
                    "knobs": ["antiraid_enabled", "antiraid_join_limit", "antiraid_window_seconds", "antiraid_lockdown_minutes"]}],
        "sockets": {
            "gate": {"kind": "gate", "mode": "skip_when", "label": "Let them in if", "provides": ["member", "antiraid"],
                     "help": "When these conditions say yes, anti-raid lets this member stay. The Welcome module still doesn't greet them. If it breaks, anti-raid acts as usual."},
            "after": {"kind": "after", "label": "After someone is turned away", "provides": ["member", "antiraid"],
                      "help": "Runs after anti-raid kicks a new member. They have already left."},
            "locked": {"kind": "after", "label": "After a lockdown starts", "provides": ["lockdown"],
                       "help": "Runs once when a lockdown starts. There is no member or channel: pick where to post in your blocks."},
        },
    },
    "logging": {
        "name": "Activity log", "module": "logging", "settings": "logging", "chain": ["gate", "log"],
        "summary": "Records what happens in the server (edits, deletes, joins, role and channel changes) in a log channel and on the website.",
        "events": ["Something happens that the log records"],
        "blocks": [{"id": "log", "label": "Record it", "about": "Keeps an entry for the website's log and posts it in the log channel.",
                    "knobs": ["logging_channel_id", "ignored_log_channels", "ignored_users", "logging_keep_days"]}],
        "sockets": {
            "gate": {"kind": "gate", "mode": "skip_when", "label": "Don't log when", "provides": ["member", "channel", "log"],
                     "help": "When these conditions say yes, this entry isn't recorded. The member and channel are who and where, when the entry has them."},
        },
    },
    "moderation": {
        "name": "Moderation", "module": "moderation", "settings": "moderation", "chain": ["gate", "escalate", "after"],
        "summary": "The moderation commands, and what happens on its own when a member reaches the warning limit.",
        "events": ["A member reaches the warning limit"],
        "blocks": [{"id": "escalate", "label": "Act on the warning limit", "about": "Mutes, kicks or bans a member once they have enough warnings, and DMs them if that is on.",
                    "knobs": ["warn_threshold", "warn_action", "warn_mute_duration", "warn_window_days", "dm_on_mod_action"]}],
        "sockets": {
            "gate": {"kind": "gate", "mode": "skip_when", "label": "Don't act when", "provides": ["member", "warning"],
                     "help": "When these conditions say yes, reaching the warning limit does nothing this time. If it breaks, the limit acts as usual."},
            "after": {"kind": "after", "label": "After the warning limit acts", "provides": ["member", "warning"],
                      "help": "Runs after the member was muted, kicked or banned for reaching the warning limit."},
        },
    },
    "modlog": {
        "name": "Mod log", "module": "modlog", "settings": "modlog", "chain": ["gate", "post"],
        "summary": "Posts moderation actions (warns, mutes, kicks, bans) in the mod log channel.",
        "events": ["A moderator or the bot acts on a member"],
        "blocks": [{"id": "post", "label": "Post in the mod log", "about": "Posts who did what to whom, and why, in the mod log channel. Cases are recorded either way.",
                    "knobs": ["mod_log_channel_id", "mod_log_events"]}],
        "sockets": {
            "gate": {"kind": "gate", "mode": "skip_when", "label": "Don't post when", "provides": ["member", "case"],
                     "help": "When these conditions say yes, this action isn't posted in the mod log. It is still recorded as a case."},
        },
    },
    "snipe": {
        "name": "Snipe", "module": "snipe", "settings": "snipe", "chain": ["gate", "keep"],
        "summary": "Keeps the last message someone deleted in each channel for a short while, for /snipe.",
        "events": ["Someone deletes their own message"],
        "blocks": [{"id": "keep", "label": "Keep it for /snipe", "about": "Holds the deleted message for /snipe. Messages the bot or a moderator removed are never kept.", "knobs": []}],
        "sockets": {
            "gate": {"kind": "gate", "mode": "skip_when", "label": "Don't keep it when", "provides": ["member", "channel", "message"],
                     "help": "When these conditions say yes, the deleted message isn't kept for /snipe, like in a private channel."},
        },
    },
    "music": {
        "name": "Music", "module": "music", "settings": "music", "chain": ["play", "after", "skipped", "queue_ended", "cleared", "left"],
        "summary": "Plays songs in voice channels from /music and the website's player.",
        "events": ["A song starts playing", "A song is skipped", "The queue runs out", "The queue is cleared", "The bot leaves voice"],
        # one tree per event; nothing is wired between them (owner, B-11)
        "lanes": [{"id": "start", "label": "A song starts playing", "chain": ["play", "after"]},
                  {"id": "skipped", "label": "A song is skipped", "chain": ["skipped"]},
                  {"id": "ended", "label": "The queue runs out", "chain": ["queue_ended"]},
                  {"id": "cleared", "label": "The queue is cleared", "chain": ["cleared"]},
                  {"id": "left", "label": "The bot leaves voice", "chain": ["left"]}],
        "blocks": [{"id": "play", "label": "Play the queue", "about": "Plays the queue in the voice channel, with the server's limits and DJ role.",
                    "knobs": ["music_dj_enabled", "music_dj_role_name", "music_default_volume", "music_max_queue_length", "music_max_track_minutes",
                              "music_autoplay", "music_allow_live"]}],
        "sockets": {
            "after": {"kind": "after", "label": "After a song starts", "provides": ["member", "channel", "track"],
                      "help": "Runs when each song starts. The channel is the voice channel; the member is whoever asked for the song, if a person did."},
            "skipped": {"kind": "after", "label": "After a song is skipped", "provides": ["member", "channel", "track"],
                        "help": "Runs when someone skips a song. The song is the one skipped; the member is whoever asked for it, if a person did."},
            "queue_ended": {"kind": "after", "label": "After the queue runs out", "provides": ["channel"],
                            "help": "Runs when the last song finished and nothing (not even autoplay) came next. The channel is the voice channel."},
            "cleared": {"kind": "after", "label": "After the queue is cleared", "provides": ["member", "channel"],
                        "help": "Runs when someone stops the music and clears the queue. The member is who did it, if a person did."},
            "left": {"kind": "after", "label": "After the bot leaves voice", "provides": ["channel", "music"],
                     "help": "Runs when the bot leaves voice, for any reason ({music.reason} says which). The channel is the one it left: it can't play there now."},
        },
    },
    "appeals": {
        "name": "Ban appeals", "module": "appeals", "settings": "appeals", "chain": ["take", "after"],
        "summary": "Lets banned people ask to be unbanned with the server's appeal form, for staff to review.",
        "events": ["A banned person sends an appeal"],
        "blocks": [{"id": "take", "label": "Take the appeal", "about": "Keeps the appeal for review on the website and posts it in the appeals channel.",
                    "knobs": ["appeals_intro", "appeals_channel_id", "appeals_reappeal_days"]}],
        "sockets": {
            "after": {"kind": "after", "label": "After an appeal is sent", "provides": ["appeal"],
                      "help": "Runs after a banned person sends an appeal. They are not in the server, so there is no member or channel: pick where to post in your blocks."},
        },
    },
    "starboard": {
        "name": "Starboard", "module": "starboard", "settings": "starboard", "chain": ["gate", "sync", "after"],
        "lanes": [{"id": "stars", "label": "A message's stars change", "chain": ["gate", "sync", "after"]}],
        "summary": "Reposts messages that get enough stars to the starboard channel, and keeps their star count up to date.",
        "events": ["A reaction is added", "A reaction is removed", "A message is deleted"],
        "blocks": [{"id": "sync", "label": "Update the starboard", "about": "Counts the stars, posts the message once it has enough and updates the count after that.",
                    "knobs": ["starboard_channel_id", "starboard_threshold", "starboard_emoji", "starboard_allow_selfstar",
                              "starboard_ignore_nsfw", "starboard_include_private"]}],
        "sockets": {
            "gate": {"kind": "gate", "mode": "only_if", "label": "Only post if", "provides": ["member", "channel", "message"],
                     "help": "Asked when a message has enough stars and isn't on the board yet, so a no is asked again on its next star. The member is who wrote the message, the channel is where it was posted."},
            "after": {"kind": "after", "label": "After a message reaches the board", "provides": ["member", "channel", "message", "starboard"],
                      "help": "Runs once per message, when it is first posted on the starboard. The member wrote it; the message is the starred one."},
        },
    },
    "tempvoice": {
        "name": "Temporary voice", "module": "tempvoice", "settings": "tempvoice", "chain": ["gate", "make", "after", "remove", "removed"],
        "lanes": [{"id": "make", "label": "A member joins the hub voice channel", "chain": ["gate", "make", "after"]},
                  {"id": "remove", "label": "A member leaves a voice channel", "chain": ["remove", "removed"]}],
        "summary": "Makes a voice room for each member who joins the hub channel, and removes the room once it is empty.",
        "events": ["A member joins the hub voice channel", "A member leaves a voice channel"],
        "blocks": [{"id": "make", "label": "Make a room", "about": "Makes a voice channel next to the hub (same permissions), gives the member Manage Channel on it and moves them in.",
                    "knobs": ["tempvoice_hub_channel_id", "tempvoice_name", "tempvoice_user_limit"]},
                   {"id": "remove", "label": "Remove an empty room", "about": "Deletes a room once the last person leaves.", "knobs": []}],
        "sockets": {
            "gate": {"kind": "gate", "mode": "only_if", "label": "Only make a room if", "provides": ["member", "channel"],
                     "help": "Conditions a member has to meet to get a room, like having a role. The channel is the hub. Someone who already has a room is still sent back to it."},
            "after": {"kind": "after", "label": "After a room is made", "provides": ["member", "channel", "room"],
                      "help": "Runs once the member has been moved into their new room. The channel is the room."},
            "removed": {"kind": "after", "label": "After a room is removed", "provides": ["channel"],
                        "help": "Runs after an empty room is deleted. The channel is gone: its name can be read, nothing can be posted in it."},
        },
    },
}


def socket_trigger(builtin: str, socket: str) -> str:
    return f"{PREFIX}{builtin}:{socket}"


def parse_trigger(trigger_type: Any) -> tuple[str, str] | None:
    """(built-in key, socket id) of a socket's trigger, or None for any other trigger."""
    if not isinstance(trigger_type, str) or not trigger_type.startswith(PREFIX):
        return None
    parts = trigger_type[len(PREFIX):].split(":")
    if len(parts) != 2 or parts[0] not in BUILTINS or parts[1] not in BUILTINS[parts[0]]["sockets"]:
        return None
    return parts[0], parts[1]


def socket_of(trigger_type: Any) -> dict[str, Any] | None:
    found = parse_trigger(trigger_type)
    return BUILTINS[found[0]]["sockets"][found[1]] if found else None


def is_gate(trigger_type: Any) -> bool:
    return (socket_of(trigger_type) or {}).get("kind") == "gate"


def is_socket(trigger_type: Any) -> bool:
    return parse_trigger(trigger_type) is not None


def customizes(thing: Any) -> bool:
    """A module customization: a row with its spot set, or a rule on a spot's
    trigger. What people read about it never calls it an automation (audit 4 UX-77)."""
    if not isinstance(thing, dict):
        return False
    if thing.get("builtin"):
        return True
    trigger = thing.get("trigger")
    return is_socket(trigger.get("type") if isinstance(trigger, dict) else None)


def module_of(automation: Any) -> dict[str, Any] | None:
    """The module a customization belongs to (its BUILTINS entry), None for an automation."""
    found = parse_trigger(automation.get("builtin")) if isinstance(automation, dict) else None
    return BUILTINS[found[0]] if found else None


def addon_name(builtin: str, socket: str) -> str:
    """The name a socket's customization gets (names are unique per server, automations included)."""
    return f"{BUILTINS[builtin]['name']} module: {BUILTINS[builtin]['sockets'][socket]['label'].lower()}"


def socket_triggers(field) -> dict[str, dict[str, Any]]:
    """A trigger per socket, for model.TRIGGERS. hidden: the builder never offers
    them; a customization starts on its socket's trigger and can't change it."""
    triggers = {}
    for key, builtin in BUILTINS.items():
        for socket_id, socket in builtin["sockets"].items():
            label = f"{builtin['name']} module: {socket['label'].lower()}"
            triggers[socket_trigger(key, socket_id)] = {
                "label": label, "group": "Modules", "provides": list(socket["provides"]), "fields": [], "hidden": True,
                "scratch": f"When the {builtin['name']} module gets to \"{socket['label']}\"", "builtin": key, "socket": socket_id, "socket_kind": socket["kind"], "mode": socket.get("mode", "only_if"), "help": socket["help"],
            }
    return triggers


def catalog() -> list[dict[str, Any]]:
    """Every module with nodes, for the website, with its sockets' triggers."""
    out = []
    for key, builtin in BUILTINS.items():
        out.append({
            "key": key, "name": builtin["name"], "module": builtin["module"], "settings": builtin["settings"], "summary": builtin["summary"],
            "events": list(builtin["events"]), "blocks": [dict(block) for block in builtin["blocks"]],
            "sockets": [{"id": socket_id, **socket, "trigger": socket_trigger(key, socket_id), "name": addon_name(key, socket_id)}
                        for socket_id, socket in builtin["sockets"].items()],
        })
    return out
