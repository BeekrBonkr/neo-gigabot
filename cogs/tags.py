from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from utils import tags as store
from utils import tiers
from utils.automations import hooks
from utils.automations.commands import option_context
from utils.website import site_link

NO_MENTIONS = discord.AllowedMentions.none()


async def tag_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if interaction.guild is None:
        return []
    names = [tag["name"] for tag in store.list_tags(interaction.client.storage_path, interaction.guild.id)]
    needle = current.lower()
    return [app_commands.Choice(name=name, value=name) for name in names if needle in name][:25]


async def option_hint(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """While typing in a text slot: which of the picked tag's options it fills."""
    if interaction.guild is None:
        return []
    picked = str(getattr(interaction.namespace, "name", "") or "")
    found = store.get_tag(interaction.client.storage_path, interaction.guild.id, picked) if picked else None
    focused = next((o.get("name") for o in (interaction.data or {}).get("options", []) if o.get("focused")), "")
    option = next((o for slot, o in store.option_slots((found or {}).get("options") or []) if slot == focused), None)
    if option is None or not current:
        return []
    hint = f"{option['name']}: {option['description']}" if option["description"] else option["name"]
    return [app_commands.Choice(name=f"{current[:40]}  ({hint})"[:100], value=current[:100])]


class Tags(commands.Cog):
    """Custom commands: admins save a reply under a name, and anyone can post
    it with /tag. Good for rules, FAQs and links people keep asking for."""

    tags = app_commands.Group(
        name="tags", description="Create and manage this server's custom commands.", guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="tag", description="Post one of this server's saved replies.")
    @app_commands.describe(name="Which tag to post.", text="For tags with options: a text value.", text2="For tags with options: a second text value.",
                           text3="For tags with options: a third text value.", number="For tags with options: a number.",
                           number2="For tags with options: a second number.", member="For tags with options: a member.",
                           channel="For tags with options: a channel.", role="For tags with options: a role.",
                           yes_no="For tags with options: yes or no.")
    @app_commands.autocomplete(name=tag_autocomplete, text=option_hint, text2=option_hint, text3=option_hint)
    @app_commands.checks.cooldown(2, 5.0)
    @app_commands.guild_only()
    async def tag(self, interaction: discord.Interaction, name: str, text: str | None = None, text2: str | None = None, text3: str | None = None,
                  number: float | None = None, number2: float | None = None, member: discord.Member | None = None,
                  channel: discord.abc.GuildChannel | None = None, role: discord.Role | None = None,
                  yes_no: bool | None = None) -> None:
        typed = {"text": text, "text2": text2, "text3": text3, "number": number, "number2": number2, "member": member, "channel": channel,
                 "role": role, "yes_no": yes_no}
        found = store.get_tag(self.bot.storage_path, interaction.guild.id, name)
        if found is None:
            names = [t["name"] for t in store.list_tags(self.bot.storage_path, interaction.guild.id)]
            hint = "Available: " + ", ".join(f"`{n}`" for n in names[:30]) if names else "This server has no tags yet."
            await self.bot.embeds.error_interaction(interaction, "No Such Tag", hint, ephemeral=True)
            return
        # Its options (owner, 2026-12-06): filled from /tag's typed slots, in order by type.
        values: dict[str, str] = {}
        wires: dict[str, str] = {}  # option name -> raw value (an ID for members, channels and roles), for the event node's option outputs
        missing = []
        for slot, option in store.option_slots(found.get("options") or []):
            value = typed.get(slot)
            if value is None:
                if option["required"]:
                    missing.append(f"`{option['name']}` (fill in **{slot}**)")
                continue
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            raw, _, variables, _ = option_context(option["name"], value, interaction.guild)
            values.update(variables)
            wires[option["name"]] = raw
        if missing:
            await self.bot.embeds.error_interaction(interaction, "Something's Missing", f"/tag {found['name']} needs " + ", ".join(missing) + ".",
                                                    ephemeral=True)
            return
        found["option_values"], found["option_wires"] = values, wires
        # Tags as node trees (owner, 2026-12-06): "A tag is about to run" may block it, "A tag is used" follows it.
        automations = self.bot.get_cog("Automations")
        if automations is not None and await automations.before_tag(interaction, found):
            return
        found = {**(store.get_tag(self.bot.storage_path, interaction.guild.id, name, count_use=True) or found), "option_values": values, "option_wires": wires}
        message = None
        if found.get("reply", 1):
            # Tags are written by admins but posted by anyone, so they never ping.
            await interaction.response.send_message(found["content"], allowed_mentions=NO_MENTIONS)
            try:
                message = await interaction.original_response()
            except discord.HTTPException:
                message = None
        else:
            # Reply switched off: only its automations run. Discord needs an answer, so answer and take it away.
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await interaction.delete_original_response()
            except discord.HTTPException:
                pass
        hooks.tag_used(self.bot, interaction.guild, interaction.user, interaction.channel, found, message)

    @tags.command(name="list", description="List this server's tags.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def list_tags(self, interaction: discord.Interaction) -> None:
        found = store.list_tags(self.bot.storage_path, interaction.guild.id)
        lines = [f"`{t['name']}` · used {t['uses']} time(s)" for t in found] or ["No tags yet. Create one with `/tags set`."]
        website = site_link(self.bot, "website", f"/app/{interaction.guild.id}/tags")
        if website:
            lines.append(f"\n🌐 Tags are easier to write and edit on the {website}.")
        await self.bot.embeds.respond(interaction, embed=self.bot.embeds.info_embed(f"Tags ({len(found)}/{tiers.limit('tags', interaction.guild.id)})", "\n".join(lines)), ephemeral=True)

    @tags.command(name="set", description="Create a tag, or replace the text of an existing one.")
    @app_commands.describe(name="Short name, like rules or faq.", content="What the bot posts for this tag.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def set_tag(self, interaction: discord.Interaction, name: str, content: app_commands.Range[str, 1, store.MAX_CONTENT_LENGTH]) -> None:
        try:
            saved, created = store.set_tag(self.bot.storage_path, interaction.guild.id, name, content.replace("\\n", "\n"), interaction.user.id)
        except store.TagError as exc:
            await self.bot.embeds.error_interaction(interaction, "Tag Not Saved", str(exc), ephemeral=True)
            return
        await self.bot.embeds.success_interaction(
            interaction, "Tag Created" if created else "Tag Updated", f"Members can post it with `/tag {saved['name']}`.", ephemeral=True
        )

    @tags.command(name="delete", description="Delete a tag.")
    @app_commands.describe(name="The tag to delete.")
    @app_commands.autocomplete(name=tag_autocomplete)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def delete_tag(self, interaction: discord.Interaction, name: str) -> None:
        from cogs.moderation import ConfirmView

        tag = store.get_tag(self.bot.storage_path, interaction.guild.id, name)
        if tag is None:
            await self.bot.embeds.error_interaction(interaction, "No Such Tag", "There is no tag with that name.", ephemeral=True)
            return

        async def run() -> None:
            removed = store.delete_tag(self.bot.storage_path, interaction.guild.id, name)
            embed = (self.bot.embeds.success_embed("Tag Deleted", f"Deleted `{removed['name']}`.") if removed is not None
                     else self.bot.embeds.info_embed("Already Gone", "Someone else deleted that tag meanwhile."))
            await interaction.edit_original_response(embed=embed, view=None)

        async def cancelled() -> None:
            try:
                await interaction.edit_original_response(embed=self.bot.embeds.info_embed("Kept", f"`{tag['name']}` was not deleted."), view=None)
            except discord.HTTPException:
                pass

        view = ConfirmView(author_id=interaction.user.id, on_confirm=run, on_cancel=cancelled)
        await interaction.response.send_message(
            embed=self.bot.embeds.warning_embed("Delete Tag?", f"Delete `{tag['name']}`? Members will no longer be able to post it with `/tag`."),
            view=view, ephemeral=True,
        )
        view.message = await interaction.original_response()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Tags(bot))
