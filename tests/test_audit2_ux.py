"""Audit 2 (2026-12-03), UX and command help: what Discord shows people
(names, descriptions, limits, /help) and how replies and flows behave.
Tests marked xfail demonstrate a finding and pass once it is fixed."""

from __future__ import annotations

import ast
import asyncio
import re
from pathlib import Path
from types import SimpleNamespace as NS

import discord
import pytest
from discord import app_commands

from command_tree import real_tree
from modfakes import Member, Role, make_bot, make_guild, make_interaction, said

ROOT = Path(__file__).resolve().parents[1]
NAME = re.compile(r"^[-_\w]{1,32}$")
PLACEHOLDERS = {"…", "...", "-", "No description provided."}


def _slash():
    return real_tree().slash


def _by_name(name):
    return next(c for c in _slash() if c.qualified_name == name)


# ---------- Discord's limits and the text people see in the slash menu ----------

def test_every_command_fits_discords_limits_and_has_a_real_description():
    slash = _slash()
    tops = {(c.root_parent or c).name for c in slash}
    assert len(tops) <= 100, "Discord allows 100 top-level slash commands"
    assert len(real_tree().menus) <= 5, "Discord allows 5 message context menus"
    children: dict[str, int] = {}
    for command in slash:
        assert NAME.match(command.name) and command.name == command.name.lower(), command.qualified_name
        assert 1 <= len(command.description) <= 100 and command.description not in PLACEHOLDERS, command.qualified_name
        assert len(command.parameters) <= 25, command.qualified_name
        for param in command.parameters:
            assert NAME.match(param.name), (command.qualified_name, param.name)
            assert len(param.choices) <= 25, (command.qualified_name, param.name)
            assert all(1 <= len(choice.name) <= 100 for choice in param.choices)
        if command.parent is not None:
            children[command.parent.qualified_name] = children.get(command.parent.qualified_name, 0) + 1
    assert max(children.values()) <= 25, "a group holds at most 25 subcommands"


def test_every_option_has_a_real_description():
    bad = [(c.qualified_name, p.name) for c in _slash() for p in c.parameters
           if not p.description or p.description in PLACEHOLDERS or len(p.description) > 100]
    assert bad == []


def test_option_descriptions_and_choice_labels_are_written_the_same_way():
    """UX-25 (owner decision, text fixes): descriptions are sentence case and
    end with a period; choice labels start with a capital letter."""
    descriptions = [(c.qualified_name, p.name, p.description) for c in _slash() for p in c.parameters
                    if not (p.description[:1].isupper() or p.description[:1].isdigit()) or not p.description.endswith((".", "?", "!"))]
    assert descriptions == []
    labels = [(c.qualified_name, p.name, ch.name) for c in _slash() for p in c.parameters for ch in p.choices
              if not (ch.name[:1].isupper() or not ch.name[:1].isalpha()) and ch.name not in {"iFunny"}]  # a brand keeps its own spelling
    assert labels == []


def test_durations_are_typed_as_text():
    """UX-25 (owner decision, durations): a length of time is typed like 10m or 2h, never as a number of minutes."""
    numbers = (discord.AppCommandOptionType.integer, discord.AppCommandOptionType.number)
    as_numbers = [(c.qualified_name, p.name) for c in _slash() for p in c.parameters
                  if p.type in numbers and p.name in ("minutes", "hours", "seconds", "duration")]
    assert as_numbers == []
    duration = _by_name("lockdown on")._params["duration"]
    assert duration.type is discord.AppCommandOptionType.string and duration.default == "10m"


def test_help_lists_every_top_level_command():
    from cogs.help import CATEGORY_DEFS

    listed = {name for *_, names in CATEGORY_DEFS for name in names}
    tops = {(c.root_parent or c).name for c in _slash()}
    # /help itself, the owner's DM-only tools and the /autorole signpost are deliberately left out
    assert tops - listed <= {"help", "owner", "autorole"}
    assert listed <= tops, f"help names commands that are gone: {sorted(listed - tops)}"


def test_help_mentions_the_right_click_menus():
    source = (ROOT / "cogs" / "help.py").read_text()
    assert "Edit Image" in source and ("right-click" in source.lower() or "Apps" in source)


def test_help_home_lists_every_right_click_menu():
    from cogs.help import MENU_HELP, Help

    tree = real_tree()
    cog = Help.__new__(Help)
    cog.bot = NS(tree=NS(get_command=lambda name: None, get_commands=tree.get_commands), embeds=make_bot(None).embeds, config=None)
    text = cog.build_home_embed().description
    assert "Right-click menus" in text and "**Apps**" in text
    menus = [menu.name for menu in tree.get_commands(type=discord.AppCommandType.message)]
    assert menus and set(menus) <= set(MENU_HELP)
    assert all(f"**{name}** - {MENU_HELP[name]}" in text for name in menus)


def test_every_error_reply_is_private():
    """Error replies go through embeds.error_interaction, which defaults to a
    public reply: every caller has to ask for ephemeral itself."""
    public = []
    for path in [ROOT / "main.py", *sorted((ROOT / "cogs").glob("*.py")), *sorted((ROOT / "utils").rglob("*.py"))]:
        if "garden" in path.name:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "error_interaction":
                flag = next((k.value for k in node.keywords if k.arg == "ephemeral"), None)
                if flag is None or (isinstance(flag, ast.Constant) and flag.value is False):
                    public.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert public == []


def test_generated_images_carry_alt_text():
    tree = ast.parse((ROOT / "utils" / "imaging.py").read_text())
    files = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "File"]
    assert files and all(any(k.arg == "description" for k in n.keywords) for n in files)


# ---------- moderation ----------

def test_ban_and_warnings_accept_someone_who_already_left():
    for name in ("ban", "tempban", "warnings view", "warnings clear"):
        transformer = _by_name(name)._params["user"]._annotation
        assert not isinstance(transformer, app_commands.transformers.MemberTransformer), name


EVERYONE = Role(1, "@everyone", 0, default=True)
TARGET = Role(5, "Member", 1)
ADMIN = Role(3, "Admin", 5, discord.Permissions(administrator=True))
BOT_ROLE = Role(4, "Bot", 9)


@pytest.fixture()
def server(storage, monkeypatch):
    import cogs.moderation as moderation

    monkeypatch.setattr(moderation, "MASS_ACTION_DELAY_SECONDS", 0, raising=False)
    admin = Member(11, "admin", [EVERYONE, ADMIN])
    plain = Member(12, "plain", [EVERYONE, TARGET])
    other = Member(13, "other", [EVERYONE, TARGET])
    me = Member(999, "bot", [EVERYONE, BOT_ROLE], bot=True)
    guild = make_guild(admin, plain, other, me, roles=(EVERYONE, TARGET, ADMIN, BOT_ROLE))
    return NS(cog=moderation.Moderation(make_bot(storage)), guild=guild, admin=admin, plain=plain, other=other)


def test_role_asks_before_changing_every_member(server):
    interaction = make_interaction(server.guild, server.admin)
    asyncio.run(server.cog.role.callback(server.cog, interaction, app_commands.Choice(name="remove", value="remove"), TARGET))
    assert TARGET in server.plain.roles and TARGET in server.other.roles  # nothing changed yet
    assert interaction.response.sent and interaction.response.sent[0][1].get("view") is not None

    view = interaction.response.sent[0][1]["view"]
    assert "**2** member(s)" in said(interaction)
    press = make_interaction(server.guild, server.admin)
    asyncio.run(view.children[0].callback(press))          # Confirm
    assert TARGET not in server.plain.roles and TARGET not in server.other.roles
    assert "Done" in said(interaction)


def test_poll_says_when_it_closes(server):
    """UX-07 (owner decision): /poll makes a Discord poll, which shows its own
    closing time and results; it stays open a day unless told otherwise, up to 7 days."""
    interaction = make_interaction(server.guild, server.admin)
    asyncio.run(server.cog.poll.callback(server.cog, interaction, "Pizza?"))
    content, kwargs = interaction.response.sent[0]
    poll = kwargs["poll"]
    assert isinstance(poll, discord.Poll) and poll.question == "Pizza?" and [a.text for a in poll.answers] == ["Yes", "No"]
    assert poll.duration.total_seconds() == 86400
    interaction = make_interaction(server.guild, server.admin)
    asyncio.run(server.cog.poll.callback(server.cog, interaction, "Day?", "Sat", "Sun", duration="1w"))
    assert interaction.response.sent[0][1]["poll"].duration.days == 7
    interaction = make_interaction(server.guild, server.admin)
    asyncio.run(server.cog.poll.callback(server.cog, interaction, "Day?", duration="8d"))
    assert "Invalid Duration" in said(interaction)


def test_moderation_status_replies_are_private(server):
    server.plain.is_timed_out = lambda: False
    interaction = make_interaction(server.guild, server.admin)
    asyncio.run(server.cog.unmute.callback(server.cog, interaction, server.plain))
    assert "Not Muted" in said(interaction)
    assert interaction.response.sent[0][1].get("ephemeral") is True

    async def timeout(delta, reason=None):
        pass

    server.plain.timeout = timeout
    for command, args in (("warn", ("spam",)), ("mute", ("10m",)), ("kick", ())):
        interaction = make_interaction(server.guild, server.admin)
        asyncio.run(getattr(server.cog, command).callback(server.cog, interaction, server.plain, *args))
        assert interaction.response.sent[0][1].get("ephemeral") is True, command


def test_tag_delete_asks_first(storage, server):
    from cogs.tags import Tags
    from utils import tags as tag_store

    tag_store.set_tag(storage, server.guild.id, "rules", "Be nice.", server.admin.id)
    cog = Tags(make_bot(storage))
    interaction = make_interaction(server.guild, server.admin)
    asyncio.run(cog.delete_tag.callback(cog, interaction, "rules"))
    assert tag_store.get_tag(storage, server.guild.id, "rules") is not None
    view = interaction.response.sent[0][1]["view"]
    asyncio.run(view.children[1].callback(make_interaction(server.guild, server.admin)))   # Cancel
    assert tag_store.get_tag(storage, server.guild.id, "rules") is not None and "Kept" in said(interaction)
    interaction = make_interaction(server.guild, server.admin)
    asyncio.run(cog.delete_tag.callback(cog, interaction, "rules"))
    asyncio.run(interaction.response.sent[0][1]["view"].children[0].callback(make_interaction(server.guild, server.admin)))   # Confirm
    assert tag_store.get_tag(storage, server.guild.id, "rules") is None and "Tag Deleted" in said(interaction)


# ---------- the bot's DMs and the personal app ----------

def test_server_only_music_commands_are_refused_in_the_bots_dms():
    from test_user_app import MEMBER, command, interaction
    from test_user_app import make_bot as app_bot
    from utils import user_app

    bot = app_bot()
    assert asyncio.run(user_app.gate(bot, interaction(MEMBER), command("music play"))) is False


def test_help_works_as_a_personal_app():
    from utils import user_app

    assert user_app.works_as_user_app("help") and user_app.works_as_user_app("whatsnew")


# ---------- image panels ----------

def test_image_panels_disable_themselves_on_timeout():
    from cogs.image_menu import EffectPicker, MoshPanel

    for view in (EffectPicker, MoshPanel):
        assert view.on_timeout is not discord.ui.View.on_timeout, view.__name__


# ---------- automations in Discord ----------

def test_automation_new_warns_when_the_module_is_off(storage):
    from cogs.automations import Automations
    from test_automations_discord import setup_server
    from utils.automations import store
    from utils.settings import update_guild_settings

    bot, guild, channel, mod, sam, low, high = setup_server(storage)
    store.save(storage, guild.id, "Earlier", {"trigger": {"type": "member_join"}, "steps": [{"type": "add_role", "options": {"role": "1"}}]}, mod.id)
    update_guild_settings(storage, guild.id, {"automations_enabled": False})  # switched off on the website
    cog = Automations(bot)
    interaction = make_interaction(guild, mod, channel)
    asyncio.run(cog.new.callback(cog, interaction, "auto-role", name="Second", role=low))
    text = said(interaction)
    assert "Automation Created" in text
    assert "module" in text.lower() and "off" in text.lower()


def test_vote_and_simon_buttons_have_text_labels():
    from cogs.fun import SimonView
    from cogs.suggestions import SuggestionView

    async def build():
        return SuggestionView(None), SimonView(author_id=1)

    votes, simon = asyncio.run(build())
    for view in (votes, simon):
        assert all(getattr(item, "label", None) for item in view.children), type(view).__name__


# ---------- /settings ----------

def _dashboard(storage, category, website=""):
    from cogs.settings import SettingsDashboardView

    bot = make_bot(storage)
    bot.config.website_url = website
    return SettingsDashboardView(bot, 42, 11, category)


def test_settings_reaches_every_module(storage):
    """UX-05: every module is on a /settings page; the ones the other pages
    don't cover are listed on More Modules with their state and where to set
    them up, and can be switched on and off there."""
    from cogs.settings import CATEGORIES, MORE_MODULES
    from utils.modules import MODULES
    from utils.settings import get_guild_settings

    on_their_own_page = {"welcome", "leave", "member_roles", "moderation", "modlog", "logging", "starboard", "music"}
    assert {value for value, *_ in CATEGORIES} >= on_their_own_page - {"leave", "member_roles"}
    listed = [module for module, *_ in MORE_MODULES]
    assert len(listed) == len(set(listed)) and set(listed) | on_their_own_page == set(MODULES)

    view = _dashboard(storage, "modules", website="https://example.test")
    settings = get_guild_settings(storage, 42)
    view._rebuild_items(settings)
    text = view._build_embed(settings).description
    assert "**Automations**: ⚫ Off. Built on the website" in text and "https://example.test/app/42/automations" in text
    assert "**Forms**: 🟢 On" in text and "https://example.test/app/42/forms" in text
    assert "**Automod**: ⚫ Off. Set up on the [website](https://example.test/app/42/settings/automod)." in text
    assert "Every setting here is also on the" not in text

    switches = view.children[1]
    switches._values = ["automod", "forms"]
    interaction = make_interaction(NS(id=42), NS(id=11))
    asyncio.run(switches.callback(interaction))
    after = get_guild_settings(storage, 42)
    assert after["automod_enabled"] is True and after["forms_enabled"] is True and after["tags_enabled"] is False


def test_greeting_no_longer_claims_settings_does_everything():
    from cogs.settings import Settings

    cog = Settings(make_bot(None))
    guild = NS(id=42, name="Test")
    assert "everything" not in cog._intro_text(guild, dm=True)
    cog.bot.config.website_url = "https://example.test"
    text = cog._intro_text(guild, dm=True)
    assert "does the same" not in text and "automations, forms" in text
