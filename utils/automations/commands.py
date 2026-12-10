"""The bot's own commands, as automations see them.

Three things live here:

- The catalog: every slash command and right-click menu as plain data (its
  options with their types, choices and ranges, and the permission it needs),
  read from the command tree, for the builder's pickers and for checking a
  "Run a command" step against the command's real options.
- SAFE_TO_RUN: the explicit list of commands an automation may run (owner
  decision 2026-12-02). Everything else is refused, with the reason shown in
  the builder. No ban command is ever on it (tests/test_automations_commands.py).
- NEVER_BLOCKABLE: commands a "A command is about to run" automation can't
  block, so a server can't lock itself out of fixing its automations.

The context of a command someone used (its options as variables, facts and
objects) is built here too, from duck-typed objects, so tests need no Discord.
"""

from __future__ import annotations

import re
from typing import Any

import discord
from discord import app_commands

from utils.checks import required_permissions

# ---------- what automations may run ----------

# Owner decision 2026-12-02: posting and info commands, images, and moderation
# short of bans. The exact names are provisional (claude-code's pick).
SAFE_TO_RUN = frozenset({
    # posting and information
    "about", "ping", "server", "userinfo", "coinflip", "roll", "ascii", "8ball", "catfact", "fact", "joke", "reddit", "meme",
    "cursed", "insult", "hug", "kiss", "kill", "slap", "punch", "wave", "stare", "lick", "squish", "trip", "marry", "divorce", "wiki", "weather", "gif", "cute", "beans", "say", "tag", "tags list",
    "image misc pfp", "image misc imageinfo", "image text quote", "warnings view", "modhistory",
    # moderation short of bans
    "warn", "mute", "unmute", "kick", "note add", "slowmode", "lockchannel", "unlockchannel", "suggestion approve", "suggestion deny",
})
# Image commands: every command in these groups, apart from the ones in NOT_SAFE.
SAFE_GROUPS = ("image transform", "image text", "image template", "image effects", "filter", "edit", "animate", "memegen", "audio")
NOT_SAFE = frozenset({"animate togif", "edit collage"})  # they need files someone uploads

# Safe commands whose answer is normally private (ephemeral: only whoever ran
# it sees it). Owner decision 2026-12-02: an automation sends such an answer
# only by DM to the member or to a channel the author chose, never to the
# channel the trigger happened in. Saving refuses "here" for these, and the
# runner holds back any private answer bound for "here" whatever the command,
# so a command missing from this list still can't leak.
PRIVATE_REPLIES = frozenset({"warnings view", "modhistory", "note add", "tags list"})
# Moderation commands whose result became private later (audit UX-21). The
# builder explains them like the ones above, but saving only explains rather
# than refusing "here", so rules saved before keep saving and running (their
# answer is held back like any private answer bound for "here").
PRIVATE_RESULTS = frozenset({"warn", "mute", "unmute", "kick"})
PRIVATE_RESULT_NOTE = ("its answer is private now (only whoever runs it sees it), so it is not posted in the channel it happened in. "
                       "The command still runs. To see the answer, send it by DM to the member or to a channel you choose.")
PRIVATE_REPLY_NOTE = ("Its answer is private (normally only whoever runs it sees it), so it never goes to the channel "
                      "it happened in: send it by DM to the member, to a channel you choose, or nowhere.")

# Never blockable by a "A command is about to run" automation (provisional list).
NEVER_BLOCKABLE = frozenset({"settings", "help", "lockdown off", "lockdown status"})
NEVER_BLOCKABLE_GROUPS = ("automation", "owner")

# Why a command is not on the safe list, for the builder (checked in this order).
_FORMS = frozenset({"form", "settings", "feedback"})
_MENUS = frozenset({"trivia", "tictactoe", "simon", "hotpotato", "poll", "help", "whatsnew", "reactionrole create", "rolemenu create",
                    "verification post", "suggest"})
_CONFIRMS = frozenset({"prune", "role", "tags delete"})
_MASS = frozenset({"purge", "clean", "lockdown on", "lockdown off", "warnings clear", "sticky remove"})

OPTION_TYPES = ("string", "integer", "number", "boolean", "user", "channel", "role", "mentionable", "attachment")
_ID = re.compile(r"^<(?:@[!&]?|#)?(\d{1,21})>$|^(\d{1,21})$")


def _in_groups(name: str, groups: tuple[str, ...]) -> bool:
    return any(name == group or name.startswith(group + " ") for group in groups)


def is_ban_command(name: str, permissions: list[str] | tuple[str, ...] = ()) -> bool:
    """A command that bans, unbans or needs Ban Members. Automations never run these."""
    return "ban_members" in permissions or any("ban" in word for word in name.lower().split())


def safe_to_run(name: str, permissions: list[str] | tuple[str, ...] = ()) -> bool:
    if is_ban_command(name, permissions) or name in NOT_SAFE:
        return False
    return name in SAFE_TO_RUN or _in_groups(name, SAFE_GROUPS)


def blockable(name: str) -> bool:
    return name not in NEVER_BLOCKABLE and not _in_groups(name, NEVER_BLOCKABLE_GROUPS)


def not_runnable_reason(spec: dict[str, Any]) -> str | None:
    """None when an automation may run the command, otherwise why not."""
    name = spec["name"]
    if spec.get("kind") == "menu":
        return "A right-click menu needs a message or member someone picked."
    if name.startswith("owner"):
        return "Only the bot's owner can use it."
    if name.startswith("automation"):
        return "Automations can't run /automation commands: they could set each other off."
    if is_ban_command(name, spec.get("permissions", [])):
        return "Automations never ban."
    if safe_to_run(name, spec.get("permissions", [])):
        return None
    if name.startswith("music"):
        return "Needs someone in a voice channel, and an automation has nobody there."
    if name in _FORMS:
        return "Opens a form for a person to fill in."
    if name in _CONFIRMS:
        return "Asks for confirmation with a button."
    if name in _MASS:
        return "Acts on many messages, members or channels at once."
    if name in _MENUS:
        return "Shows buttons or a menu that wait for someone to use them."
    if any(o["type"] == "attachment" and o["required"] for o in spec.get("options", [])):
        return "Needs a file someone uploads."
    return "Not on the list of commands automations may run."


# ---------- the catalog ----------

_tree: Any = None
_cache: tuple[Any, dict[str, dict[str, Any]]] | None = None


def bind(tree: Any) -> None:
    """Use this command tree (the Automations cog does it when it loads)."""
    global _tree, _cache
    _tree, _cache = tree, None


def _default_permissions(command: Any) -> list[str]:
    for holder in (command, getattr(command, "parent", None), getattr(command, "root_parent", None)):
        permissions = getattr(holder, "default_permissions", None)
        if permissions is not None:
            return [name for name, value in permissions if value]
    return []


def _option(param: Any) -> dict[str, Any]:
    kind = getattr(param.type, "name", str(param.type))
    return {
        "name": param.display_name, "description": param.description if param.description not in ("…", "...") else "",
        "type": kind if kind in OPTION_TYPES else "string", "required": bool(param.required),
        "choices": [{"name": c.name, "value": c.value} for c in (param.choices or [])],
        "min": param.min_value, "max": param.max_value,
        "channel_types": [getattr(t, "name", str(t)) for t in (getattr(param, "channel_types", None) or [])],
        "autocomplete": bool(getattr(param, "autocomplete", None)),
    }


def describe(command: Any) -> dict[str, Any]:
    menu = isinstance(command, app_commands.ContextMenu)
    name = command.name if menu else command.qualified_name
    permissions = list(dict.fromkeys([*(required_permissions(command) if not menu else []), *_default_permissions(command)]))
    spec = {
        "name": name, "kind": "menu" if menu else "slash", "description": "" if menu else command.description,
        "group": name.split(" ")[0] if not menu else None, "permissions": permissions,
        "options": [] if menu else [_option(p) for p in command.parameters],
        "blockable": blockable(name),
    }
    spec["unattended"] = not_runnable_reason(spec)
    spec["private_reply"] = name in PRIVATE_REPLIES or name in PRIVATE_RESULTS
    spec["danger"] = _danger(name, permissions) if spec["unattended"] is None else None
    return spec


def _danger(name: str, permissions: list[str]) -> str | None:
    """The tick a command asks for, worded like the block that does the same
    (Kick, Timeout, Lock: audit 5, F-213)."""
    if "kick_members" in permissions:
        return "This removes members from the server automatically."
    if name == "mute":
        return "This times members out automatically."
    if name == "lockchannel":
        return "This stops everyone from talking in a channel automatically."
    return None


def _walk(tree: Any) -> list[Any]:
    found = [c for c in tree.walk_commands() if isinstance(c, app_commands.Command)]
    for kind in (discord.AppCommandType.message, discord.AppCommandType.user):
        found += list(tree.get_commands(type=kind))
    return found


def specs() -> dict[str, dict[str, Any]]:
    """Every command by its full name ("music play", "Edit Image")."""
    global _cache
    if _tree is None:
        return {}
    found = _walk(_tree)
    key = (id(_tree), len(found))
    if _cache is None or _cache[0] != key:
        _cache = (key, {spec["name"]: spec for spec in map(describe, found)})
    return _cache[1]


def get(name: str) -> dict[str, Any] | None:
    return specs().get(str(name or "").strip())


def find(name: str) -> Any:
    """The slash command itself (to run it), or None."""
    if _tree is None:
        return None
    return next((c for c in _tree.walk_commands() if isinstance(c, app_commands.Command) and c.qualified_name == name), None)


def groups() -> list[str]:
    """Command groups ("music", "music playlist"), which a trigger can pick to mean every command in them."""
    names = set()
    for name, spec in specs().items():
        if spec["kind"] == "slash":
            words = name.split(" ")
            names.update(" ".join(words[:n]) for n in range(1, len(words)))
    return sorted(names)


def catalog() -> list[dict[str, Any]]:
    """The commands for the website's pickers, without the bot owner's."""
    return [spec for name, spec in sorted(specs().items(), key=lambda item: (item[1]["kind"] != "slash", item[0]))
            if not name.startswith("owner")]


# ---------- option values ----------

class OptionError(ValueError):
    """A value that doesn't fit the option, with a message for the builder or the run log."""


def object_id(text: str) -> int | None:
    match = _ID.match(str(text).strip())
    return int(match.group(1) or match.group(2)) if match else None


def check_value(option: dict[str, Any], raw: Any) -> Any:
    """A fixed value from the builder, checked against the option (no Discord
    lookups: members, roles and channels are only checked to be an ID or a
    mention). Returns the value to keep."""
    kind, label = option["type"], option["name"]
    text = str(raw).strip()
    if kind == "attachment":
        raise OptionError(f"{label}: automations can't give files.")
    if option.get("choices"):
        values = {str(c["value"]): c["value"] for c in option["choices"]}
        if text not in values:
            raise OptionError(f"{label}: choose one of " + ", ".join(str(c["name"]) for c in option["choices"][:10]) + ".")
        return text
    if kind in ("integer", "number"):
        try:
            number = int(text) if kind == "integer" else float(text)
        except ValueError:
            raise OptionError(f"{label}: give a {'whole ' if kind == 'integer' else ''}number.") from None
        low, high = option.get("min"), option.get("max")
        if (low is not None and number < low) or (high is not None and number > high):
            raise OptionError(f"{label}: give a number from {low if low is not None else 'any'} to {high if high is not None else 'any'}.")
        return text
    if kind == "boolean":
        if text.lower() not in ("true", "false", "yes", "no", "1", "0", "on", "off"):
            raise OptionError(f"{label}: give true or false.")
        return text.lower()
    if kind in ("user", "channel", "role", "mentionable"):
        if object_id(text) is None:
            raise OptionError(f"{label}: give an ID or a mention, or a variable such as {{member}}.")
        return text
    low, high = option.get("min"), option.get("max")
    if high is not None and len(text) > high or low is not None and len(text) < low:
        raise OptionError(f"{label}: from {low or 0} to {high} characters.")
    return text


def convert(option: dict[str, Any], text: str, guild: Any) -> Any:
    """A value filled in at run time, turned into what the command expects:
    a member, role or channel object for those options. Raises OptionError."""
    kind, label = option["type"], option["name"]
    text = str(text).strip()
    if not text:
        raise OptionError(f"{label} came out empty.")
    checked = check_value(option, text) if kind not in ("user", "channel", "role", "mentionable") else text
    if option.get("choices"):
        return next(c["value"] for c in option["choices"] if str(c["value"]) == checked)
    if kind == "integer":
        return int(checked)
    if kind == "number":
        return float(checked)
    if kind == "boolean":
        return checked in ("true", "yes", "1", "on")
    if kind in ("user", "channel", "role", "mentionable"):
        found = object_id(text)
        target = None
        if kind in ("user", "mentionable") and found:
            target = guild.get_member(found)
        if target is None and kind in ("role", "mentionable"):
            target = guild.get_role(found) if found else next((r for r in guild.roles if r.name.lower() == text.lower()), None)
        if kind == "channel":
            target = (guild.get_channel(found) or guild.get_thread(found)) if found else \
                next((c for c in guild.channels if c.name.lower() == text.lstrip("#").lower()), None)
            if target is not None:
                return ResolvedChannel(target)
        if target is None:
            raise OptionError(f"{label}: {text[:60]} isn't a {'member of this server' if kind == 'user' else kind} any more.")
        return target
    return checked


class ResolvedChannel:
    """A channel as the command's channel option expects it (discord.py calls
    .resolve() on what Discord sends)."""

    def __init__(self, channel: Any) -> None:
        self.channel = channel
        self.id = channel.id

    def resolve(self) -> Any:
        return self.channel

    def __getattr__(self, name: str) -> Any:
        return getattr(self.channel, name)


# ---------- a command someone used: its context ----------

ERRORS = {
    "cooldown": "on cooldown", "missing_permission": "missing a permission", "bot_missing_permission": "the bot is missing a permission",
    "server_only": "only works in a server", "invalid_value": "an option had a wrong value", "not_allowed": "not allowed",
    "wrong_channel": "used outside the bot channels", "disabled": "switched off in this server", "error_reply": "the command refused",
    "error": "the command broke", "blocked": "blocked by an automation",
}
REFUSALS = ("cooldown", "missing_permission", "bot_missing_permission", "server_only", "invalid_value", "not_allowed",
            "wrong_channel", "disabled", "error_reply")


def result_of(error: str | None) -> str:
    """worked, failed, refused or blocked, from an error kind (None: it worked)."""
    if error is None:
        return "worked"
    if error == "blocked":
        return "blocked"
    return "refused" if error in REFUSALS else "failed"


def _plain(text: Any) -> str:
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(text if text is not None else "")))


def _resolve_channel(guild: Any, value: Any) -> Any:
    getter = getattr(guild, "get_channel_or_thread", None) or getattr(guild, "get_channel", None)
    found = getter(value.id) if getter is not None else None
    return found or value


def option_context(name: str, value: Any, guild: Any) -> tuple[str, str, dict[str, str], Any]:
    """(raw value for conditions, display name, variables, object) of one typed option."""
    if isinstance(value, (discord.Member, discord.User)) or (hasattr(value, "mention") and hasattr(value, "display_name")):
        shown = _plain(getattr(value, "display_name", None) or value.name)
        return str(value.id), shown, {f"option.{name}": value.mention, f"option.{name}.id": str(value.id), f"option.{name}.name": shown}, value
    if isinstance(value, discord.Role) or (hasattr(value, "mention") and hasattr(value, "is_default")):
        shown = _plain(value.name)
        return str(value.id), shown, {f"option.{name}": shown, f"option.{name}.id": str(value.id), f"option.{name}.name": shown}, value
    if isinstance(value, discord.Attachment) or hasattr(value, "filename"):
        return str(value.url), _plain(value.filename), {f"option.{name}": str(value.url), f"option.{name}.name": _plain(value.filename)}, value
    if hasattr(value, "id") and hasattr(value, "name") and hasattr(value, "type"):  # a channel or thread
        channel = _resolve_channel(guild, value)
        shown = _plain(channel.name)
        mention = getattr(channel, "mention", f"<#{channel.id}>")
        return str(channel.id), shown, {f"option.{name}": mention, f"option.{name}.id": str(channel.id), f"option.{name}.name": shown}, channel
    if isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = str(getattr(value, "value", value))
    return text, text, {f"option.{name}": _plain(text)}, value


def example_options(spec: dict[str, Any]) -> dict[str, str]:
    """The option values of the command's typed example ("/warn user:@Sam reason:Spam"), for test runs."""
    from utils.command_examples import example  # here: the examples file is only read for test runs

    text = example(spec["name"]) or ""
    rest = text[len("/" + spec["name"]):]
    names = [o["name"] for o in spec.get("options", [])]
    if not rest or not names:
        return {}
    marks = sorted((m.start(), m.group(1)) for m in re.finditer(r" (" + "|".join(map(re.escape, names)) + r"):", rest))
    return {option: rest[at + len(option) + 2:end].strip() for (at, option), (end, _) in zip(marks, marks[1:] + [(len(rest), "")])}


def sample_context(wanted: str, result: str | None, *, before: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    """(facts, variables) as if someone had just used the trigger's command, for dry runs."""
    spec = get(wanted) or next((s for n, s in specs().items() if n.startswith(wanted + " ")), None) if wanted else get("ping")
    name = spec["name"] if spec else (wanted or "ping")
    typed = example_options(spec) if spec else {}
    facts: dict[str, Any] = {"command_name": name, "command_kind": spec["kind"] if spec else "slash",
                             "command_options": dict(typed), "command_option_names": dict(typed)}
    values: dict[str, Any] = {"command.name": name, "command.kind": facts["command_kind"],
                              "command.options": ", ".join(f"{k}: {v}" for k, v in typed.items()) or "nothing"}
    for key, value in typed.items():
        values[f"option.{key}"] = _plain(value)
        values[f"option.{key}.name"] = _plain(value.lstrip("@#"))
    if not before:
        outcome = result if result in ("worked", "refused", "failed", "blocked") else ("refused" if result == "wrong_channel" else "worked")
        error = "wrong_channel" if result == "wrong_channel" else ({"refused": "error_reply", "failed": "error", "blocked": "blocked"}.get(outcome))
        facts.update({"command_result": outcome, "command_error": error or ""})
        values.update({"command.result": outcome, "command.error": ERRORS.get(error, "") if error else ""})
    return facts, values


def command_name(command: Any) -> str:
    return command.name if isinstance(command, app_commands.ContextMenu) else getattr(command, "qualified_name", getattr(command, "name", ""))


def context(interaction: Any, command: Any, guild: Any, *, error: str | None = None, error_text: str = "", before: bool = False
            ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]:
    """(facts, variables, objects, summary) of a command someone used."""
    name = command_name(command)
    menu = isinstance(command, app_commands.ContextMenu)
    facts: dict[str, Any] = {"command_name": name, "command_kind": "menu" if menu else "slash"}
    values: dict[str, Any] = {"command.name": name, "command.kind": "menu" if menu else "slash"}
    objects: dict[str, Any] = {}
    raw, names, shown = {}, {}, []
    if menu:
        data = getattr(interaction, "data", None) or {}
        target = data.get("target_id")
        if target:
            channel_id = getattr(interaction, "channel_id", 0)
            link = f"https://discord.com/channels/{guild.id}/{channel_id}/{target}"
            is_message = getattr(command, "type", None) == discord.AppCommandType.message
            raw["target"], names["target"] = str(target), str(target)
            values["option.target"] = link if is_message else f"<@{target}>"
            values["option.target.id"] = str(target)
            shown.append(f"target: {values['option.target']}")
    else:
        for key, value in getattr(interaction, "namespace", None) or []:
            text, display, more, thing = option_context(key, value, guild)
            raw[key], names[key] = text, display
            values.update(more)
            objects[key] = thing
            shown.append(f"{key}: {display}"[:120])
        for param in getattr(command, "parameters", []):  # options left out are empty, not a leftover {option.x}
            values.setdefault(f"option.{param.display_name}", "")
    facts.update({"command_options": raw, "command_option_names": names})
    values["command.options"] = ", ".join(shown)[:1000] or "nothing"
    if not before:
        result = result_of(error)
        facts.update({"command_result": result, "command_error": error or ""})
        values.update({"command.result": result, "command.error": (error_text or ERRORS.get(error or "", "")) if error else ""})
    summary = f"/{name}" if not menu else name
    return facts, values, {"options": objects}, summary
