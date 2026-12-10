"""Ready-made automations most servers start from. Each is a normal rule with
a few blanks ("ask"): the website opens it in the builder with the blanks
marked, and /automation new fills them from the command's options.

Slots a template can ask for: channel, role, text (what to look for, or a
tag's name) and message (what to say).
"""

from __future__ import annotations

import copy
from typing import Any

CATEGORIES = ("Welcome", "Roles", "Moderation", "Engagement", "Utility", "Commands", "Tags", "Forms", "Music", "Fun")
SLOTS = ("channel", "role", "text", "message")


def _send(content: str, channel: str = "") -> dict[str, Any]:
    return {"type": "send_message", "options": {"channel": channel, "content": content}}


TEMPLATES: list[dict[str, Any]] = [
    {
        "key": "auto-role", "name": "Give new members a role", "category": "Welcome",
        "description": "Everyone who joins gets a role straight away.",
        "rule": {"trigger": {"type": "member_join"}, "steps": [{"type": "add_role", "options": {"role": ""}}]},
        "ask": [{"slot": "role", "label": "Role to give", "path": ["steps", 0, "options", "role"]}],
    },
    {
        "key": "welcome-after-verify", "name": "Welcome members once they are verified", "category": "Welcome",
        "description": "When someone gets your verified role, greet them in a channel.",
        "rule": {"trigger": {"type": "role_added", "options": {"roles": []}},
                 "steps": [_send("Welcome {mention}! You're now verified in {server}. 🎉")]},
        "ask": [{"slot": "role", "label": "Verified role", "path": ["trigger", "options", "roles"], "list": True},
                {"slot": "channel", "label": "Where to greet them", "path": ["steps", 0, "options", "channel"]},
                {"slot": "message", "label": "Greeting", "path": ["steps", 0, "options", "content"], "optional": True}],
    },
    {
        "key": "goodbye", "name": "Say goodbye when someone leaves", "category": "Welcome",
        "description": "Post a short note when a member leaves.",
        "rule": {"trigger": {"type": "member_leave"}, "steps": [_send("{member.name} has left. We're now {count} members.")]},
        "ask": [{"slot": "channel", "label": "Where to post", "path": ["steps", 0, "options", "channel"]},
                {"slot": "message", "label": "Message", "path": ["steps", 0, "options", "content"], "optional": True}],
    },
    {
        "key": "thank-boosters", "name": "Thank boosters", "category": "Roles",
        "description": "Thank members who boost the server, in a channel of your choice.",
        "rule": {"trigger": {"type": "boost_start"}, "steps": [_send("Thank you {mention} for boosting {server}! 💜")]},
        "ask": [{"slot": "channel", "label": "Where to thank them", "path": ["steps", 0, "options", "channel"]},
                {"slot": "message", "label": "Message", "path": ["steps", 0, "options", "content"], "optional": True}],
    },
    {
        "key": "role-congrats", "name": "Congratulate members on a new role", "category": "Roles",
        "description": "When someone gets one of your roles, say so in a channel.",
        "rule": {"trigger": {"type": "role_added", "options": {"roles": []}},
                 "steps": [_send("Congratulations {mention}, you are now **{role}**!")]},
        "ask": [{"slot": "role", "label": "Which role", "path": ["trigger", "options", "roles"], "list": True},
                {"slot": "channel", "label": "Where to post", "path": ["steps", 0, "options", "channel"]}],
    },
    {
        "key": "quarantine-new-accounts", "name": "Hold back brand-new accounts", "category": "Moderation",
        "description": "Accounts younger than 7 days get a quarantine role, and moderators are told.",
        "rule": {"trigger": {"type": "member_join"},
                 "conditions": [{"type": "account_age", "options": {"compare": "newer", "days": 7}}],
                 "steps": [{"type": "add_role", "options": {"role": ""}},
                           _send("{mention} joined with an account only {member.created_ago} old and was given the quarantine role.")]},
        "ask": [{"slot": "role", "label": "Quarantine role", "path": ["steps", 0, "options", "role"]},
                {"slot": "channel", "label": "Moderators' channel", "path": ["steps", 1, "options", "channel"]}],
    },
    {
        "key": "no-invites", "name": "Delete Discord invites", "category": "Moderation",
        "description": "Messages with an invite to another server are deleted, and the sender is told why.",
        "rule": {"trigger": {"type": "message_sent", "options": {"has_invite": True}},
                 "steps": [{"type": "delete_message", "options": {}},
                           {"type": "dm_member", "options": {"content": "Invites to other servers aren't allowed in {server}, so your message was removed."}}]},
        "ask": [],
    },
    {
        "key": "media-only", "name": "Keep a channel for pictures only", "category": "Moderation",
        "description": "Messages without an attachment are removed from one channel.",
        "rule": {"trigger": {"type": "message_sent", "options": {"channels": []}},
                 "conditions": [{"type": "message_has", "options": {"what": "attachment", "value": False}}],
                 "steps": [{"type": "delete_message", "options": {}},
                           {"type": "dm_member", "options": {"content": "{channel} is for pictures and videos only, so your message was removed."}}]},
        "ask": [{"slot": "channel", "label": "Pictures-only channel", "path": ["trigger", "options", "channels"], "list": True}],
    },
    {
        "key": "no-links", "name": "Remove links from a channel", "category": "Moderation",
        "description": "Messages with links are removed from one channel.",
        "rule": {"trigger": {"type": "message_sent", "options": {"has_link": True, "channels": []}},
                 "steps": [{"type": "delete_message", "options": {}},
                           {"type": "dm_member", "options": {"content": "Links aren't allowed in {channel}, so your message was removed."}}]},
        "ask": [{"slot": "channel", "label": "Channel without links", "path": ["trigger", "options", "channels"], "list": True}],
    },
    {
        "key": "auto-responder", "name": "Answer a keyword", "category": "Engagement",
        "description": "When a message contains a word, the bot replies. Good for FAQs like \"how do I join\".",
        "rule": {"trigger": {"type": "message_sent", "options": {"match": "word", "text": ""}},
                 "cooldown": {"scope": "channel", "seconds": 30},
                 "steps": [{"type": "reply", "options": {"content": ""}}]},
        "ask": [{"slot": "text", "label": "Word or phrase to answer", "path": ["trigger", "options", "text"]},
                {"slot": "message", "label": "Reply", "path": ["steps", 0, "options", "content"]}],
    },
    {
        "key": "suggestion-votes", "name": "Add vote reactions in a channel", "category": "Engagement",
        "description": "Every message in a channel gets 👍 and 👎 so people can vote on it.",
        "rule": {"trigger": {"type": "message_sent", "options": {"channels": []}},
                 "steps": [{"type": "react", "options": {"emoji": "👍"}}, {"type": "react", "options": {"emoji": "👎"}}]},
        "ask": [{"slot": "channel", "label": "Channel", "path": ["trigger", "options", "channels"], "list": True}],
    },
    {
        "key": "auto-thread", "name": "Start a thread on every message", "category": "Utility",
        "description": "Each message in a channel gets its own thread, so replies stay together.",
        "rule": {"trigger": {"type": "message_sent", "options": {"channels": []}},
                 "steps": [{"type": "create_thread", "options": {"name": "{member.name}: {message.content}"}}]},
        "ask": [{"slot": "channel", "label": "Channel", "path": ["trigger", "options", "channels"], "list": True}],
    },
    {
        "key": "auto-publish", "name": "Publish announcements automatically", "category": "Utility",
        "description": "Messages in an announcement channel are published to the servers that follow it.",
        "rule": {"trigger": {"type": "message_sent", "options": {"channels": []}}, "steps": [{"type": "publish_message", "options": {}}]},
        "ask": [{"slot": "channel", "label": "Announcement channel", "path": ["trigger", "options", "channels"], "list": True}],
    },
    {
        "key": "role-after-messages", "name": "Give a role after 10 messages", "category": "Roles",
        "description": "Counts each member's messages and gives a role on their 10th.",
        "rule": {"trigger": {"type": "message_sent"},
                 "steps": [{"type": "change_variable", "options": {"name": "messages", "scope": "member", "amount": 1}},
                           {"type": "if", "options": {"match": "all"},
                            "conditions": [{"type": "variable", "options": {"name": "messages", "scope": "member", "compare": "eq", "value": "10"}}],
                            "then": [{"type": "add_role", "options": {"role": ""}}], "otherwise": []}]},
        "ask": [{"slot": "role", "label": "Role to give", "path": ["steps", 1, "then", 0, "options", "role"]}],
    },
    {
        "key": "verify-nudge", "name": "Remind people who haven't verified", "category": "Welcome",
        "description": "An hour after someone joins, if they still don't have your verified role, the bot DMs them a reminder.",
        "rule": {"trigger": {"type": "member_join"},
                 "steps": [{"type": "wait", "options": {"seconds": 3600}},
                           {"type": "if", "options": {"match": "all"}, "conditions": [{"type": "lacks_role", "options": {"roles": []}}],
                            "then": [{"type": "dm_member", "options": {"content": "Hi {member.name}! Don't forget to verify in {server} to see the rest of the server."}}],
                            "otherwise": []}]},
        "ask": [{"slot": "role", "label": "Verified role", "path": ["steps", 1, "conditions", 0, "options", "roles"], "list": True}],
    },
    {
        "key": "lockdown-command", "name": "Start a lockdown with !lockdown", "category": "Moderation",
        "description": "When someone with your moderator role writes !lockdown, the bot broadcasts \"lockdown\". Pair it with \"Lock a channel on lockdown\".",
        "rule": {"trigger": {"type": "message_sent", "options": {"match": "exact", "text": "!lockdown"}},
                 "conditions": [{"type": "has_role", "options": {"roles": []}}],
                 "steps": [{"type": "fire_signal", "options": {"signal": "lockdown", "value": "{member.name}"}},
                           {"type": "reply", "options": {"content": "Lockdown started."}}]},
        "ask": [{"slot": "role", "label": "Moderator role", "path": ["conditions", 0, "options", "roles"], "list": True}],
    },
    {
        "key": "lockdown-lock", "name": "Lock a channel on lockdown", "category": "Moderation",
        "description": "Locks a channel when the \"lockdown\" broadcast comes in. Make one for each channel to lock.",
        "rule": {"trigger": {"type": "signal_received", "options": {"signal": "lockdown"}},
                 "steps": [{"type": "send_message", "options": {"channel": "", "content": "🔒 This channel is locked for now (lockdown started by {signal.value})."}},
                           {"type": "lock", "options": {"channel": ""}}]},
        "ask": [{"slot": "channel", "label": "Channel to lock", "path": ["steps", 0, "options", "channel"]},
                {"slot": "channel", "label": "Channel to lock", "path": ["steps", 1, "options", "channel"]}],
    },
    {
        "key": "thanks-counter", "name": "Count the thank-yous", "category": "Fun",
        "description": "Every \"thank you\" adds to a server counter, and the bot reacts and keeps score.",
        "rule": {"trigger": {"type": "message_sent", "options": {"match": "word", "text": "thanks"}},
                 "cooldown": {"scope": "member", "seconds": 60},
                 "steps": [{"type": "change_variable", "options": {"name": "thanks", "scope": "server", "amount": 1}},
                           {"type": "react", "options": {"emoji": "💛"}}]},
        "ask": [],
    },
    {
        "key": "voice-role-join", "name": "Give a role while in voice chat", "category": "Roles",
        "description": "Gives a role when someone joins a voice channel. Pair it with \"Take the voice role when they leave\".",
        "rule": {"trigger": {"type": "voice_join"}, "steps": [{"type": "add_role", "options": {"role": ""}}]},
        "ask": [{"slot": "role", "label": "Voice role", "path": ["steps", 0, "options", "role"]}],
    },
    {
        "key": "voice-role-leave", "name": "Take the voice role when they leave", "category": "Roles",
        "description": "Takes the voice role back when someone leaves voice chat.",
        "rule": {"trigger": {"type": "voice_leave"}, "steps": [{"type": "remove_role", "options": {"role": ""}}]},
        "ask": [{"slot": "role", "label": "Voice role", "path": ["steps", 0, "options", "role"]}],
    },
    {
        "key": "member-counter", "name": "Show the member count in a channel name", "category": "Utility",
        "description": "Renames a channel (a voice channel works well) to the member count whenever someone joins or leaves. Make a second one for leaving.",
        "rule": {"trigger": {"type": "member_join"},
                 "steps": [{"type": "rename_channel", "options": {"channel": "", "name": "Members: {count}"}}]},
        "ask": [{"slot": "channel", "label": "Channel to rename", "path": ["steps", 0, "options", "channel"]}],
    },
    {
        "key": "invite-strikes", "name": "Three strikes for invite links", "category": "Moderation",
        "description": "Deletes invite links and counts them for each member. On the third, they get a one-hour timeout.",
        "rule": {"trigger": {"type": "message_sent", "options": {"has_invite": True}},
                 "steps": [{"type": "delete_message", "options": {}},
                           {"type": "change_variable", "options": {"name": "invite_strikes", "scope": "member", "amount": 1}},
                           {"type": "if", "options": {"match": "all"},
                            "conditions": [{"type": "variable", "options": {"name": "invite_strikes", "scope": "member", "compare": "gt", "value": "2"}}],
                            "then": [{"type": "timeout_member", "options": {"seconds": 3600, "reason": "Posted invite links three times"}},
                                     {"type": "set_variable", "options": {"name": "invite_strikes", "scope": "member", "value": "0"}}],
                            "otherwise": [{"type": "dm_member", "options": {"content": "Invite links aren't allowed in {server}. That's strike {member.var.invite_strikes} of 3."}}]}]},
        "ask": [],
    },
    {
        "key": "good-morning", "name": "Say good morning back", "category": "Fun",
        "description": "Answers \"good morning\" with a random greeting, at most once every 10 minutes per member.",
        "rule": {"trigger": {"type": "message_sent", "options": {"match": "contains", "text": "good morning"}},
                 "cooldown": {"scope": "member", "seconds": 600},
                 "steps": [{"type": "reply", "options": {"content": "{random:Good morning|Morning|Rise and shine}, {member.name}! ☀️"}}]},
        "ask": [],
    },
    {
        "key": "thank-suggestions", "name": "Thank people for their suggestions", "category": "Commands",
        "description": "After someone posts an idea with /suggest, send them a thank-you DM that repeats it.",
        "rule": {"trigger": {"type": "command_used", "options": {"command": "suggest", "result": "worked"}},
                 "steps": [{"type": "dm_member", "options": {"content": "Thanks for your suggestion in {server}! We'll take a look at: {option.idea}"}}]},
        "ask": [{"slot": "message", "label": "Thank-you message", "path": ["steps", 0, "options", "content"], "optional": True}],
    },
    {
        "key": "log-ban-command", "name": "Log every use of /ban", "category": "Commands",
        "description": "Post who used /ban, on whom, why and how it went in a mod channel, refused tries included.",
        "rule": {"trigger": {"type": "command_used", "options": {"command": "ban", "result": "any"}},
                 "steps": [_send("🔨 {member.name} used /ban on {option.user.name} ({option.user.id}). Reason: {option.reason}. Result: {command.result} {command.error}")]},
        "ask": [{"slot": "channel", "label": "Mod channel", "path": ["steps", 0, "options", "channel"]}],
    },
    {
        "key": "wrong-channel-dm", "name": "Tell people where commands go", "category": "Commands",
        "description": "When someone uses a command outside your bot channels, DM them where to use it.",
        "rule": {"trigger": {"type": "command_used", "options": {"command": "", "result": "wrong_channel"}},
                 "cooldown": {"scope": "member", "seconds": 300},
                 "steps": [{"type": "dm_member", "options": {"content": "Hi {member.name}! In {server}, commands like /{command.name} go in {command.where}."}}]},
        "ask": [{"slot": "message", "label": "Message", "path": ["steps", 0, "options", "content"], "optional": True}],
    },
    {
        "key": "music-channel-only", "name": "Keep music commands in one channel", "category": "Commands",
        "description": "Blocks /music commands outside the channel you choose, and tells the person privately.",
        "rule": {"trigger": {"type": "command_before", "options": {"command": "music"}},
                 "conditions": [{"type": "not_in_channel", "options": {"channels": []}}],
                 "steps": [{"type": "block_command", "options": {"message": "Music commands go in the music channel, {member.name}."}}]},
        "ask": [{"slot": "channel", "label": "The music channel", "path": ["conditions", 0, "options", "channels"], "list": True},
                {"slot": "message", "label": "What they see", "path": ["steps", 0, "options", "message"], "optional": True}],
    },
    {
        "key": "warn-invites", "name": "Warn people who post invite links", "category": "Commands",
        "description": "Deletes the invite and runs /warn on the poster, so it counts like a moderator's warning. Whoever saves it needs Timeout Members.",
        "rule": {"trigger": {"type": "message_sent", "options": {"has_invite": True}},
                 "steps": [{"type": "delete_message", "options": {}},
                           {"type": "run_command", "options": {"command": "warn", "reply": "none"},
                            "args": {"user": "{member}", "reason": "Posted an invite link in #{channel.name}"}}]},
        "ask": [],
    },
]
# Tags as node trees (owner, 2026-12-06). The tag is asked for as text (its name), so /automation new can fill it too.
_TAG = {"slot": "text", "label": "Which tag (its name)", "path": ["trigger", "options", "tags"], "list": True}
TEMPLATES += [
    {
        "key": "tag-gives-role", "name": "A tag that gives a role", "category": "Tags",
        "description": "Whoever uses the tag gets a role, and the tag still posts its reply. Good for /tag agree under your rules.",
        "rule": {"trigger": {"type": "tag_used", "options": {"tags": []}}, "steps": [{"type": "add_role", "options": {"role": ""}}]},
        "ask": [_TAG, {"slot": "role", "label": "Role to give", "path": ["steps", 0, "options", "role"]}],
    },
    {
        "key": "tag-staff-only", "name": "A tag only staff can use", "category": "Tags",
        "description": "Members without your staff role are stopped before the tag posts, and told why (only they see it).",
        "rule": {"trigger": {"type": "tag_before", "options": {"tags": []}},
                 "conditions": [{"type": "lacks_role", "options": {"roles": []}}],
                 "steps": [{"type": "block_command", "options": {"message": "Only staff can use /tag {tag.name}."}}]},
        "ask": [_TAG, {"slot": "role", "label": "Staff role", "path": ["conditions", 0, "options", "roles"], "list": True},
                {"slot": "message", "label": "What they see", "path": ["steps", 0, "options", "message"], "optional": True}],
    },
    {
        "key": "tag-opens-thread", "name": "A tag that opens a help thread", "category": "Tags",
        "description": "The tag posts its reply, then starts a thread on it for the person who used it.",
        "rule": {"trigger": {"type": "tag_used", "options": {"tags": []}},
                 "steps": [{"type": "create_thread", "options": {"name": "{tag.name}: {member.name}"}}]},
        "ask": [_TAG],
    },
]
# Forms (owner, 2026-12-07): the forms events and blocks.
_FORM = {"slot": "text", "label": "Which form (its title)", "path": ["trigger", "options", "form"], "optional": True}
TEMPLATES += [
    {
        "key": "form-approved-role", "name": "Give a role when a response is approved", "category": "Forms",
        "description": "When staff approve someone's response (a staff application, say), they get a role.",
        "rule": {"trigger": {"type": "form_decided", "options": {"form": "", "outcome": "approved"}}, "steps": [{"type": "add_role", "options": {"role": ""}}]},
        "ask": [_FORM, {"slot": "role", "label": "Role to give", "path": ["steps", 0, "options", "role"]}],
    },
    {
        "key": "form-open-announce", "name": "Announce when a form opens", "category": "Forms",
        "description": "When a form opens (by hand, on its schedule, or by another automation), say so in a channel.",
        "rule": {"trigger": {"type": "form_open_changed", "options": {"form": "", "state": "opened"}},
                 "steps": [{"type": "send_message", "options": {"channel": "", "content": "📝 **{form.title}** is open! Answer it while you can."}}]},
        "ask": [{"slot": "text", "label": "Which form (its title)", "path": ["trigger", "options", "form"]},
                {"slot": "channel", "label": "Where to announce it", "path": ["steps", 0, "options", "channel"]}],
    },
    {
        "key": "form-answers-to-channel", "name": "Post every response in a channel", "category": "Forms",
        "description": "Each time someone sends a form, its answers go to a staff channel as a neat embed.",
        "rule": {"trigger": {"type": "form_submitted", "options": {"form": ""}},
                 "steps": [{"type": "post_answers", "options": {"where": "channel", "channel": "", "text": "New response from {member}"}}]},
        "ask": [_FORM, {"slot": "channel", "label": "Staff channel", "path": ["steps", 0, "options", "channel"]}],
    },
]
# Music (owner decision 2026-12-03): building blocks for a music bot, not a feature of its own.
_ALWAYS_ON = {"leave_when_empty": False, "leave_when_idle": False, "control": "staff", "announce": "none"}
TEMPLATES += [
    {
        "key": "follow-into-voice", "name": "Play music when someone joins voice", "category": "Music",
        "description": "When a member joins a voice channel, the bot follows them in and plays what you choose. "
                       "It leaves when everyone has gone, and picks people up again when the bot starts or reconnects.",
        "rule": {"trigger": {"type": "voice_join", "options": {"channel": "", "startup": True}},
                 "steps": [{"type": "music_join", "options": {"when_busy": "idle"}},
                           {"type": "music_play", "options": {"query": "", "when": "idle"}}]},
        "ask": [{"slot": "text", "label": "What to play (a search, a link or a livestream)", "path": ["steps", 1, "options", "query"]},
                {"slot": "channel", "label": "Only this voice channel", "path": ["trigger", "options", "channel"], "optional": True}],
    },
    {
        "key": "radio-24-7", "name": "24/7 radio in a voice channel", "category": "Music",
        "description": "Whenever the bot comes online it joins your voice channel and plays a livestream or a looping playlist, "
                       "and never leaves on its own. Only staff can change it. Add \"Rejoin voice when disconnected\" to bring it back after a kick.",
        "rule": {"trigger": {"type": "bot_online"},
                 "steps": [{"type": "music_join", "options": {"channel": "", "when_busy": "always", **_ALWAYS_ON}},
                           {"type": "music_loop", "options": {"mode": "queue"}},
                           {"type": "music_play", "options": {"query": "", "when": "idle"}}]},
        "ask": [{"slot": "channel", "label": "Voice channel for the radio", "path": ["steps", 0, "options", "channel"]},
                {"slot": "text", "label": "What to play (a livestream or playlist link works best)", "path": ["steps", 2, "options", "query"]}],
    },
    {
        "key": "rejoin-voice", "name": "Rejoin voice when disconnected", "category": "Music",
        "description": "If someone disconnects the bot from voice, it comes back after 30 seconds and starts playing again. "
                       "Pairs with the 24/7 radio.",
        "rule": {"trigger": {"type": "music_left", "options": {"reason": "disconnected"}},
                 "steps": [{"type": "wait", "options": {"seconds": 30}},
                           {"type": "music_join", "options": {"channel": "", "when_busy": "never", **_ALWAYS_ON}},
                           {"type": "music_loop", "options": {"mode": "queue"}},
                           {"type": "music_play", "options": {"query": "", "when": "idle"}}]},
        "ask": [{"slot": "text", "label": "What to play once it's back", "path": ["steps", 3, "options", "query"]}],
    },
]
_BY_KEY = {template["key"]: template for template in TEMPLATES}


class TemplateError(ValueError):
    """Raised with a message that is safe to show."""


def get(key: str) -> dict[str, Any] | None:
    return _BY_KEY.get(key)


def gallery() -> list[dict[str, Any]]:
    """Every template, for the website."""
    return [copy.deepcopy(template) for template in TEMPLATES]


def _set(rule: dict[str, Any], path: list[Any], value: Any) -> None:
    node: Any = rule
    for part in path[:-1]:
        if isinstance(node, dict):
            node = node.setdefault(part, {})
        else:
            node = node[part]
    node[path[-1]] = value


def fill(key: str, values: dict[str, Any]) -> dict[str, Any]:
    """The template's rule with its blanks filled from `values` (slot -> value).
    Raises TemplateError naming a missing blank."""
    template = get(key)
    if template is None:
        raise TemplateError("There is no template with that name.")
    rule = copy.deepcopy(template["rule"])
    for ask in template["ask"]:
        value = values.get(ask["slot"])
        if value in (None, ""):
            if ask.get("optional"):
                continue
            raise TemplateError(f"This template needs a {ask['slot']}: {ask['label']}.")
        _set(rule, ask["path"], [str(value)] if ask.get("list") else str(value))
    return rule
