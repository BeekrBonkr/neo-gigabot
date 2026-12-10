"""Forms in Discord: the /form command, the "Open form" button the bot can
post for a form, and answering a short form in a pop-up without leaving
Discord. Forms are built, and longer ones answered, on the website; the rules
of a form are the same either way (utils/forms_service.py).
"""

from __future__ import annotations

import logging
import math
import re
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils import bans, forms, site_access
from utils.forms import FormError
from utils.forms_service import FormsService
from utils.modules import module_enabled
from utils.settings import get_guild_settings
from utils.user_app import home_guild

LOGGER = logging.getLogger(__name__)

FORM_COLOR = discord.Color.blurple()
BUTTON_ID = re.compile(r"gform:open:(?P<form_id>\d+)")
PROGRESS_SECONDS = 30 * 60  # how long half-answered pages are kept between pop-ups
BUTTON_COOLDOWN = 10.0  # seconds between one person's presses of an "Open form" button


def label(text: str, limit: int) -> str:
    """Text the form's maker wrote, as a pop-up shows it: no Markdown, cut to fit."""
    flat = " ".join(forms.plain(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


class OpenFormButton(discord.ui.DynamicItem[discord.ui.Button], template=BUTTON_ID.pattern):
    """The button under a posted form. It carries the form's ID, so it keeps
    working after a restart and for as long as the form exists."""

    def __init__(self, form_id: int, text: str = "Open form") -> None:
        super().__init__(discord.ui.Button(label=text[:80] or "Open form", emoji="📝", style=discord.ButtonStyle.primary, custom_id=f"gform:open:{form_id}"))
        self.form_id = form_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]) -> "OpenFormButton":
        return cls(int(match["form_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("Forms")
        if cog is None:
            return
        wait = cog.button_wait(interaction.user.id)
        if wait > 0:
            await cog.bot.embeds.error_interaction(interaction, "Slow Down", f"Wait {math.ceil(wait)} seconds before pressing this again.", ephemeral=True)
            return
        await cog.open(interaction, self.form_id)


def form_message(bot: Any, form: dict[str, Any], message: dict[str, Any] | None = None) -> tuple[str | None, discord.Embed | None, discord.ui.View]:
    """What the bot posts in a channel for a form: the message chosen for it
    (plain text or an embed), or its title and introduction, and the button."""
    message = message or form["options"].get("button_message") or {}
    view = discord.ui.View(timeout=None)
    view.add_item(OpenFormButton(form["id"], message.get("label") or ("Open a ticket" if form["options"].get("ticket") else "Open form")))
    if message.get("text") or message.get("title"):
        content, embed = FormsService(bot).compose(None, form, None, message)
        return content, embed, view
    asked = len(forms.questions(form["items"]))
    embed = bot.embeds.create(title=f"📝 {label(form['title'], 250)}", description=form["description"] or "Press the button below to fill it in.",
                              color=FORM_COLOR, footer=f"{asked} question{'s' if asked != 1 else ''}")
    return None, embed, view


class CloseTicketButton(discord.ui.DynamicItem[discord.ui.Button], template=r"gform:close:(?P<response_id>\d+)"):
    """The button in a ticket channel that closes it. Keeps working after a restart."""

    def __init__(self, response_id: int) -> None:
        super().__init__(discord.ui.Button(label="Close ticket", emoji="🔒", style=discord.ButtonStyle.danger, custom_id=f"gform:close:{response_id}"))
        self.response_id = response_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]) -> "CloseTicketButton":
        return cls(int(match["response_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("Forms")
        if cog is not None:
            await cog.ask_to_close(interaction, self.response_id)


class SolvedTicketButton(discord.ui.DynamicItem[discord.ui.Button], template=r"gform:solved:(?P<response_id>\d+)"):
    """Marks the ticket solved. The channel stays until it is closed."""

    def __init__(self, response_id: int, *, done: bool = False) -> None:
        super().__init__(discord.ui.Button(label="Solved" if done else "Mark as solved", emoji="✅", style=discord.ButtonStyle.success, disabled=done,
                                           custom_id=f"gform:solved:{response_id}"))
        self.response_id = response_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]) -> "SolvedTicketButton":
        return cls(int(match["response_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("Forms")
        if cog is not None:
            await cog.solve(interaction, self.response_id)


class ReasonCloseButton(discord.ui.DynamicItem[discord.ui.Button], template=r"gform:reason:(?P<response_id>\d+)"):
    """Closes the ticket after asking why. The reason goes in the transcript and to the person."""

    def __init__(self, response_id: int) -> None:
        super().__init__(discord.ui.Button(label="Close with reason", emoji="📝", style=discord.ButtonStyle.secondary, custom_id=f"gform:reason:{response_id}"))
        self.response_id = response_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]) -> "ReasonCloseButton":
        return cls(int(match["response_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("Forms")
        if cog is not None:
            await cog.ask_reason(interaction, self.response_id)


def ticket_view(response_id: int, buttons: list[str] | tuple[str, ...] = ("close",), *, solved: bool = False) -> discord.ui.View:
    """The buttons under a ticket's first message: the ones its form turned on."""
    view = discord.ui.View(timeout=None)
    if "solved" in buttons:
        view.add_item(SolvedTicketButton(response_id, done=solved))
    if "close" in buttons:
        view.add_item(CloseTicketButton(response_id))
    if "reason" in buttons:
        view.add_item(ReasonCloseButton(response_id))
    return view


class CloseReason(discord.ui.Modal, title="Close this ticket"):
    reason = discord.ui.TextInput(label="Reason", style=discord.TextStyle.paragraph, max_length=500, required=True,
                                  placeholder="Why is it being closed? The person who opened it is told.")

    def __init__(self, cog: "Forms", response_id: int) -> None:
        super().__init__(timeout=600)
        self.cog, self.response_id = cog, response_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.close(interaction, self.response_id, str(self.reason.value))


class ConfirmClose(discord.ui.View):
    def __init__(self, cog: "Forms", response_id: int, user_id: int) -> None:
        super().__init__(timeout=120)
        self.cog, self.response_id, self.user_id = cog, response_id, user_id

    @discord.ui.button(label="Close and delete this ticket", style=discord.ButtonStyle.danger, emoji="🔒")
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only whoever asked to close it can confirm.", ephemeral=True)
            return
        await self.cog.close(interaction, self.response_id)


class CloseWithoutTranscript(discord.ui.View):
    """Offered when a ticket's transcript couldn't be saved: close it anyway, losing the conversation."""

    def __init__(self, cog: "Forms", response_id: int, user_id: int, reason: str = "") -> None:
        super().__init__(timeout=300)
        self.cog, self.response_id, self.user_id, self.reason = cog, response_id, user_id, reason

    @discord.ui.button(label="Close without transcript", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only whoever tried to close it can do this.", ephemeral=True)
            return
        await self.cog.close(interaction, self.response_id, self.reason, without_transcript=True)


class FormPopup(discord.ui.Modal):
    """One page of a form answered in Discord: up to five questions and section
    headings. Headings and their text are shown with their formatting."""

    def __init__(self, cog: "Forms", form: dict[str, Any], page: int, *, test: bool = False) -> None:
        pages = forms.discord_pages(form["items"])
        page = min(page, max(len(pages) - 1, 0))  # the form may have shrunk since the button was shown
        title = forms.plain(form["title"])
        title = f"{title[:38].rstrip()} {page + 1}/{len(pages)}" if len(pages) > 1 else title
        super().__init__(title=title[:45], timeout=PROGRESS_SECONDS)
        self.cog, self.form, self.page, self.last, self.test = cog, form, page, page == len(pages) - 1, test
        self.fields: list[tuple[dict[str, Any], discord.ui.Item]] = []
        self.items = pages[page]

    def build(self, saved: dict[str, Any]) -> "FormPopup":
        """Add the page's components, showing what was answered before (after a mistake, or on going back)."""
        for item in self.items:
            if item["kind"] == forms.SECTION:
                self.add_item(discord.ui.TextDisplay(f"## {item['text']}" + (f"\n{item['help']}" if item["help"] else "")))
                continue
            component = self._component(item, saved.get(item["id"]))
            described = label(item["help"], 100) if item["help"] else (label(item["text"], 100) if len(forms.plain(item["text"])) > 45 else None)
            self.add_item(discord.ui.Label(text=label(item["text"], 45), description=described, component=component))
            self.fields.append((item, component))
        return self

    @staticmethod
    def _component(item: dict[str, Any], before: Any) -> discord.ui.Item:
        kind, required = item["kind"], bool(item["required"])
        if kind in ("choice", "dropdown", "checkboxes", "scale"):
            if kind == "scale":
                choices = [str(step) for step in range(item["min"], item["max"] + 1)]
                notes = {choices[0]: item.get("low", ""), choices[-1]: item.get("high", "")}
            else:
                choices, notes = list(item["options"]), {}
            picked = {str(entry) for entry in (before if isinstance(before, list) else [before]) if entry not in (None, "")}
            return discord.ui.Select(
                options=[discord.SelectOption(label=choice[:100], value=str(index), description=(notes.get(choice) or None) and notes[choice][:100],
                                              default=choice in picked) for index, choice in enumerate(choices)],
                min_values=1 if required else 0, max_values=len(choices) if kind == "checkboxes" else 1, required=required,
            )
        if kind in forms.PICKER_KINDS:
            picker = {"member": discord.ui.UserSelect, "role": discord.ui.RoleSelect, "channel": discord.ui.ChannelSelect}[kind]
            extra = {"channel_types": [discord.ChannelType.text, discord.ChannelType.news]} if kind == "channel" else {}
            default = [discord.Object(id=int(before))] if str(before or "").isdigit() else []
            return picker(min_values=1 if required else 0, max_values=1, required=required, default_values=default, **extra)
        hint = {"number": f"A whole number from {item.get('min')} to {item.get('max')}", "date": "A date, like 2026-12-24"}.get(kind)
        return discord.ui.TextInput(
            style=discord.TextStyle.paragraph if kind == "paragraph" else discord.TextStyle.short, required=required,
            max_length={"paragraph": forms.MAX_ANSWER, "short": forms.MAX_SHORT_ANSWER}.get(kind, 20), placeholder=hint,
            default=str(before)[:forms.MAX_ANSWER] if before not in (None, "") else None,
        )

    def entered(self) -> dict[str, Any]:
        answers: dict[str, Any] = {}
        for item, component in self.fields:
            kind = item["kind"]
            if kind in forms.PICKER_KINDS:
                answers[item["id"]] = str(component.values[0].id) if component.values else ""
            elif isinstance(component, discord.ui.Select):
                choices = [str(step) for step in range(item["min"], item["max"] + 1)] if kind == "scale" else item["options"]
                picked = [choices[int(value)] for value in component.values if value.isdigit() and int(value) < len(choices)]
                answers[item["id"]] = picked if kind == "checkboxes" else (picked[0] if picked else "")
            else:
                answers[item["id"]] = component.value
        return answers

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.page_done(interaction, self.form, self.page, self.entered(), test=self.test)


class NextPage(discord.ui.View):
    """Between two pop-ups: Discord opens a pop-up only in answer to a press.
    It leads on to the next page (or, once every page is filled in, sends the
    response), and leads back to any page already filled in."""

    def __init__(self, cog: "Forms", form: dict[str, Any], page: int | None, user_id: int, *, test: bool, again: bool = False,
                 done: tuple[int, ...] = ()) -> None:
        super().__init__(timeout=PROGRESS_SECONDS)
        self.cog, self.form, self.page, self.user_id, self.test = cog, form, page, user_id, test
        pages = forms.discord_pages(form["items"])
        if page is None:
            button = discord.ui.Button(label="Send my answers", style=discord.ButtonStyle.success, emoji="📨")
            button.callback = self.send
        else:
            button = discord.ui.Button(label="Try again" if again else f"Continue to page {page + 1} of {len(pages)}", style=discord.ButtonStyle.primary,
                                       emoji="✏️" if again else "➡️")
            button.callback = self.go
        self.add_item(button)
        earlier = [number for number in sorted(done) if number != page and number < len(pages)]
        if len(earlier) == 1:
            back = discord.ui.Button(label=f"Back to page {earlier[0] + 1}", style=discord.ButtonStyle.secondary, emoji="⬅️")
            back.callback = lambda interaction, number=earlier[0]: self.back(interaction, number)
            self.add_item(back)
        elif earlier:
            menu = discord.ui.Select(placeholder="Go back and change a page", min_values=1, max_values=1, options=[
                discord.SelectOption(label=f"Page {number + 1}", value=str(number), description=self._about(pages[number])) for number in earlier[:25]])
            menu.callback = lambda interaction: self.back(interaction, int(menu.values[0]))
            self.add_item(menu)

    @staticmethod
    def _about(page: list[dict[str, Any]]) -> str | None:
        asked = [label(item["text"], 40) for item in page if item["kind"] != forms.SECTION]
        return label(", ".join(asked), 100) or None

    async def _mine(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message("This form is someone else's to fill in.", ephemeral=True)
        return False

    async def go(self, interaction: discord.Interaction) -> None:
        if await self._mine(interaction):
            await interaction.response.send_modal(self.cog.popup(self.form, self.page, interaction.user.id, test=self.test))

    async def back(self, interaction: discord.Interaction, page: int) -> None:
        if await self._mine(interaction):
            await interaction.response.send_modal(self.cog.popup(self.form, page, interaction.user.id, test=self.test))

    async def send(self, interaction: discord.Interaction) -> None:
        if await self._mine(interaction):
            await self.cog.send_all(interaction, self.form["id"], test=self.test)


class Forms(commands.Cog):
    """Forms a server builds on the website, opened from Discord."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.service = FormsService(bot)
        self._progress: dict[tuple[int, int], dict[str, Any]] = {}  # (user, form) -> pages answered so far
        self._pressed: dict[int, float] = {}  # user -> when they last pressed an "Open form" button

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(OpenFormButton, CloseTicketButton, SolvedTicketButton, ReasonCloseButton)
        self._tidy.start()

    async def cog_unload(self) -> None:
        self._tidy.cancel()
        self.bot.remove_dynamic_items(OpenFormButton, CloseTicketButton, SolvedTicketButton, ReasonCloseButton)

    @tasks.loop(hours=1)
    async def _tidy(self) -> None:
        """Responses a form no longer keeps go, and so does everything of a
        server the bot was removed from long enough ago."""
        try:
            removed = forms.prune(self.bot.storage_path)
            gone = forms.delete_departed(self.bot.storage_path, {guild.id for guild in self.bot.guilds})
            if removed or gone:
                LOGGER.info("Forms: removed %s old responses and the forms of %s departed servers", removed, len(gone))
        except Exception:  # noqa: BLE001 - try again next hour
            LOGGER.exception("Tidying forms failed")

    @_tidy.before_loop
    async def _before_tidy(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        if bans.server_ban(self.bot.storage_path, guild.id, getattr(guild, "owner_id", None)):
            return  # left because of a ban: its forms are kept like the rest of its data (cogs/upkeep.py)
        forms.bot_left(self.bot.storage_path, guild.id)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        forms.bot_returned(self.bot.storage_path, guild.id)

    # ---------- opening a form ----------

    def open_forms(self, guild_id: int, *, drafts: bool = False) -> list[dict[str, Any]]:
        listed = [form for form in forms.list_forms(self.bot.storage_path, guild_id) if form["kind"] == forms.GENERAL]
        return [form for form in listed if forms.is_open(form, form["responses"])[0] or (drafts and form["status"] != forms.OPEN)]

    def is_staff(self, guild: discord.Guild, user: Any) -> bool:
        """Whether this person may read the server's forms: they can try a draft out in Discord."""
        permissions = getattr(user, "guild_permissions", None)
        if permissions is None:
            return False
        settings = get_guild_settings(self.bot.storage_path, guild.id)
        return site_access.access_for(permissions, settings, is_owner=user.id == guild.owner_id)["forms"]["view"]

    def button_wait(self, user_id: int) -> float:
        """Seconds this person has to wait before an "Open form" button
        answers them again (0 if it does now, and the press is counted)."""
        now = time.monotonic()
        for key in [key for key, at in self._pressed.items() if now - at >= BUTTON_COOLDOWN]:
            del self._pressed[key]
        if user_id in self._pressed:
            return BUTTON_COOLDOWN - (now - self._pressed[user_id])
        self._pressed[user_id] = now
        return 0.0

    def saved(self, form_id: int, user_id: int) -> dict[str, Any]:
        now = time.monotonic()
        for key in [key for key, entry in self._progress.items() if now - entry["at"] > PROGRESS_SECONDS]:
            del self._progress[key]
        return self._progress.get((user_id, form_id), {}).get("answers", {})

    def popup(self, form: dict[str, Any], page: int, user_id: int, *, test: bool) -> FormPopup:
        return FormPopup(self, form, page, test=test).build(self.saved(form["id"], user_id))

    async def open(self, interaction: discord.Interaction, form_id: int) -> None:
        """Someone asked for a form, by its button or by /form. A Discord form
        opens its first pop-up; a website form hands out its link. Staff can
        try out a form that is still a draft: what they send is a test."""
        guild = home_guild(interaction)
        form = self.service.get(guild.id, int(form_id)) if guild is not None else None
        if form is None or form["kind"] != forms.GENERAL:
            await self.bot.embeds.error_interaction(interaction, "Form Not Found", "That form no longer exists.", ephemeral=True)
            return
        if not module_enabled(self.bot.storage_path, guild.id, "forms"):
            await self.bot.embeds.error_interaction(interaction, "Turned Off", "Forms are turned off in this server.", ephemeral=True)
            return
        test = form["status"] != forms.OPEN and self.is_staff(guild, interaction.user)
        if form["options"]["answered_in"] != forms.DISCORD:
            await self._send_link(interaction, form)
            return
        if not test:
            try:
                standing = await self.service.standing(guild, form, interaction.user.id)
            except FormError as exc:
                await self.bot.embeds.error_interaction(interaction, "Can't Open Form", str(exc), ephemeral=True)
                return
            if not standing["can_respond"]:
                await self.bot.embeds.info_interaction(interaction, label(form["title"], 200), standing["reason"] or "You can't answer this form right now.", ephemeral=True)
                return
        if not forms.discord_pages(form["items"]):
            await self.bot.embeds.error_interaction(interaction, "No Questions Yet", "This form has no questions yet.", ephemeral=True)
            return
        self._progress[(interaction.user.id, form["id"])] = {"answers": {}, "done": set(), "at": time.monotonic()}
        await interaction.response.send_modal(self.popup(form, 0, interaction.user.id, test=test))

    async def _send_link(self, interaction: discord.Interaction, form: dict[str, Any]) -> None:
        link = self.service.link(form)
        if not link:
            await self.bot.embeds.error_interaction(interaction, "No Website", "This form is answered on the bot's website, which isn't set up here.", ephemeral=True)
            return
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Open the form", url=link, style=discord.ButtonStyle.link, emoji="🌐"))
        asked = len(forms.questions(form["items"]))
        await interaction.response.send_message(
            embed=self.bot.embeds.create(title=f"📝 {label(form['title'], 250)}", color=FORM_COLOR,
                                         description=(form["description"] + "\n\n" if form["description"] else "")
                                         + f"This form has {asked} question{'s' if asked != 1 else ''} and is filled in on the website."),
            view=view, ephemeral=True,
        )

    async def page_done(self, interaction: discord.Interaction, form: dict[str, Any], page: int, answers: dict[str, Any], *, test: bool) -> None:
        """One page was sent: check it, keep it, and offer the next page, or send the whole response."""
        guild = home_guild(interaction)
        fresh = self.service.get(guild.id, form["id"]) if guild is not None else None
        if fresh is None:
            await self.bot.embeds.error_interaction(interaction, "Form Not Found", "That form no longer exists.", ephemeral=True)
            return
        pages = forms.discord_pages(fresh["items"])
        key = (interaction.user.id, fresh["id"])
        progress = self._progress.setdefault(key, {"answers": {}, "done": set(), "at": time.monotonic()})
        progress["answers"].update(answers)
        progress["at"] = time.monotonic()
        done = progress.setdefault("done", set())
        try:
            forms.clean_answers(pages[page] if page < len(pages) else [], answers, self.service.names(guild), partial=True)
        except FormError as exc:
            done.discard(page)
            await interaction.response.send_message(embed=self.bot.embeds.error_embed("Check That Page", str(exc)),
                                                    view=NextPage(self, fresh, page, interaction.user.id, test=test, again=True, done=tuple(done)), ephemeral=True)
            return
        done.add(page)
        if len(pages) == 1:
            await self.take(interaction, fresh, dict(progress["answers"]), test=test)
            return
        ahead = next((number for number in range(len(pages)) if number not in done), None)
        if ahead is None:
            words = f"All {len(pages)} pages are filled in. Nothing is sent until you press **Send my answers**. You can still go back and change a page."
        else:
            words = f"Page {page + 1} of {len(pages)} is saved. Nothing is sent until the end, and you can go back to a page you have filled in."
        await interaction.response.send_message(embed=self.bot.embeds.info_embed(label(fresh["title"], 200), words),
                                                view=NextPage(self, fresh, ahead, interaction.user.id, test=test, done=tuple(done)), ephemeral=True)

    async def send_all(self, interaction: discord.Interaction, form_id: int, *, test: bool) -> None:
        """Every page is filled in and the person pressed Send."""
        guild = home_guild(interaction)
        fresh = self.service.get(guild.id, form_id) if guild is not None else None
        answers = self.saved(form_id, interaction.user.id)
        if fresh is None or not answers:
            await self.bot.embeds.error_interaction(interaction, "Not Sent", "Those answers are no longer kept (they are held for 30 minutes). Open the form again.",
                                                    ephemeral=True)
            return
        await self.take(interaction, fresh, dict(answers), test=test)

    async def take(self, interaction: discord.Interaction, form: dict[str, Any], answers: dict[str, Any], *, test: bool = False) -> None:
        """A whole response from the pop-ups, through the same checks as any other."""
        guild = home_guild(interaction)
        try:
            result = await self.service.respond(guild, form, interaction.user.id, str(interaction.user), answers, test=test, via=forms.DISCORD)
        except FormError as exc:
            await self.bot.embeds.error_interaction(interaction, "Not Sent", str(exc), ephemeral=True)
            return
        self._progress.pop((interaction.user.id, form["id"]), None)
        if result.get("ticket_failed"):
            await self.bot.embeds.error_interaction(interaction, "Ticket Not Opened", "We couldn't open your ticket. Staff have been told, and your answers were kept.",
                                                    ephemeral=True)
            return
        if test:
            await self.bot.embeds.success_interaction(interaction, "Test Sent", f"Your test response to **{label(form['title'], 200)}** is listed with the others, marked as a test. "
                                                      "None of the form's actions ran.", ephemeral=True)
            return
        waiting = " It is waiting to be read, and you will be told what is decided." if form["options"]["review"] and form["options"]["notify_outcome"] else ""
        await self.bot.embeds.success_interaction(interaction, "Sent", f"Your answers to **{label(form['title'], 200)}** were sent.{waiting}", ephemeral=True)

    # ---------- tickets ----------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Keep a ticket's status (in its name) in step with who wrote last."""
        try:
            await self.service.note_message(message)
        except Exception:  # noqa: BLE001 - a status that is not updated must never get in the way of anything else
            LOGGER.exception("Could not update a ticket's status")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        caught = self.service.catch_up()
        if caught:
            LOGGER.info("Checking the names of %d open tickets", caught)

    def _ticket(self, interaction: discord.Interaction, response_id: int) -> tuple[Any, dict[str, Any] | None, dict[str, Any] | None]:
        guild = home_guild(interaction)
        response = forms.get_response(self.bot.storage_path, guild.id, response_id) if guild is not None else None
        form = self.service.get(guild.id, response["form_id"]) if response is not None else None
        return guild, form, response

    async def _allowed(self, interaction: discord.Interaction, response_id: int) -> tuple[Any, dict[str, Any], dict[str, Any]] | None:
        """The ticket a button belongs to, if this person may use its buttons; otherwise they are told why not."""
        guild, form, response = self._ticket(interaction, response_id)
        if form is None or response is None:
            await self.bot.embeds.error_interaction(interaction, "Ticket Form Gone", "This ticket's form no longer exists. Delete it by hand.", ephemeral=True)
            return None
        if not self.service.may_close(guild, form, response, interaction.user):
            await self.bot.embeds.error_interaction(interaction, "Not Allowed", "Only the person who opened this ticket and the staff can do that.", ephemeral=True)
            return None
        return guild, form, response

    async def solve(self, interaction: discord.Interaction, response_id: int) -> None:
        found = await self._allowed(interaction, response_id)
        if found is None:
            return
        _guild, form, response = found
        buttons = forms.ticket_buttons(form, self.service.ticket_action_for(form, response) or {})
        await interaction.response.edit_message(view=ticket_view(response_id, buttons or ["solved"], solved=True))
        try:
            await self.service.solve_ticket(interaction.channel, interaction.user, response)
        except discord.HTTPException as exc:
            LOGGER.info("Could not say a ticket was solved: %s", exc)

    async def ask_reason(self, interaction: discord.Interaction, response_id: int) -> None:
        if await self._allowed(interaction, response_id) is not None:
            await interaction.response.send_modal(CloseReason(self, response_id))

    async def ask_to_close(self, interaction: discord.Interaction, response_id: int) -> None:
        found = await self._allowed(interaction, response_id)
        if found is None:
            return
        guild, form, response = found
        action = self.service.ticket_action_for(form, response) or {}
        saved = ""
        if action.get("log_channel_id"):
            saved = (" A transcript is saved for the staff first." if guild.get_channel(int(action["log_channel_id"])) is not None
                     else " Its transcript channel no longer exists, so no transcript can be saved: you will be asked before it is closed without one.")
        await interaction.response.send_message(embed=self.bot.embeds.warning_embed("Close This Ticket?", f"This {'thread' if isinstance(interaction.channel, discord.Thread) else 'channel'} will be deleted.{saved}"),
                                                view=ConfirmClose(self, response_id, interaction.user.id), ephemeral=True)

    async def close(self, interaction: discord.Interaction, response_id: int, reason: str = "", *, without_transcript: bool = False) -> None:
        guild, form, response = self._ticket(interaction, response_id)
        if form is None or response is None or not self.service.may_close(guild, form, response, interaction.user):
            await self.bot.embeds.error_interaction(interaction, "Can't Close Here", "This ticket can't be closed from here.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        problems: list[str] = []
        try:
            await self.service.close_ticket(guild, interaction.channel, form, response, interaction.user, reason,
                                            without_transcript=without_transcript, problems=problems)
        except discord.HTTPException as exc:
            await interaction.followup.send(embed=self.bot.embeds.error_embed("Not Closed", f"Discord refused: {exc}"), ephemeral=True)
            return
        except FormError as exc:
            await interaction.followup.send(embed=self.bot.embeds.error_embed("Already Closing", str(exc)), ephemeral=True)
            return
        if problems:
            await interaction.followup.send(embed=self.bot.embeds.error_embed(
                "Transcript Not Saved", f"{problems[0]} The ticket was not closed, so nothing is lost. Fix that and close it again, or close it without a transcript."),
                view=CloseWithoutTranscript(self, response_id, interaction.user.id, reason), ephemeral=True)

    # ---------- /form ----------

    async def _complete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        guild = home_guild(interaction)
        if guild is None:
            return []
        typed, staff = current.lower(), self.is_staff(guild, interaction.user)
        return [app_commands.Choice(name=(("Draft (test): " if form["status"] != forms.OPEN else "") + label(form["title"], 80))[:100], value=str(form["id"]))
                for form in self.open_forms(guild.id, drafts=staff) if typed in form["title"].lower()][:25]

    @app_commands.command(name="form", description="Fill in one of this server's forms.")
    @app_commands.describe(form="The form to open. Leave it out to see the ones that are open.")
    @app_commands.autocomplete(form=_complete)
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 5.0)
    async def form(self, interaction: discord.Interaction, form: str | None = None) -> None:
        guild = home_guild(interaction)
        if guild is None:
            await self.bot.embeds.error_interaction(interaction, "Server Only", "Forms belong to a server that has added me.", ephemeral=True)
            return
        available = self.open_forms(guild.id, drafts=self.is_staff(guild, interaction.user))
        if form is None:
            available = [entry for entry in available if entry["status"] == forms.OPEN]
            if not available:
                await self.bot.embeds.info_interaction(interaction, "No Open Forms", "This server has no forms open right now.", ephemeral=True)
                return
            lines = [f"**{label(entry['title'], 100)}**" + (" (website)" if entry["options"]["answered_in"] == forms.WEBSITE else "")
                     + (f"\n{entry['description'][:150]}" if entry["description"] else "") for entry in available[:15]]
            await self.bot.embeds.info_interaction(interaction, "Open Forms", "\n\n".join(lines) + "\n\nRun `/form` again and pick one to fill it in.", ephemeral=True)
            return
        chosen = next((entry for entry in available if str(entry["id"]) == form or entry["title"].lower() == form.lower()), None)
        if chosen is None:
            await self.bot.embeds.error_interaction(interaction, "Form Not Found", "No open form here has that name. Pick one from the list as you type.", ephemeral=True)
            return
        await self.open(interaction, chosen["id"])


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Forms(bot))
