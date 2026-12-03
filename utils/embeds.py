from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

import discord
from discord.ext import commands

from utils.settings import get_embed_color_value
from utils.user_app import home_guild


@dataclass(slots=True)
class EmbedField:
    name: str
    value: str
    inline: bool = False


@dataclass(slots=True)
class EmbedPayload:
    title: str | None = None
    description: str | None = None
    color: discord.Color | int | None = None
    fields: list[EmbedField] = field(default_factory=list)
    footer: str | None = None
    author_name: str | None = None
    author_icon_url: str | None = None
    thumbnail_url: str | None = None
    image_url: str | None = None
    timestamp: bool = False


# Discord's embed limits. An embed over any of them is refused with a 400, which
# turns a finished command into "Command Failed", so every embed the bot builds
# or sends is cut to fit (fit_embed) instead.
TITLE_LIMIT = 256
DESCRIPTION_LIMIT = 4096
FIELD_COUNT_LIMIT = 25
FIELD_NAME_LIMIT = 256
FIELD_VALUE_LIMIT = 1024
FOOTER_LIMIT = 2048
AUTHOR_LIMIT = 256
TOTAL_LIMIT = 6000


def clip(text: str | None, limit: int) -> str | None:
    """`text` cut to `limit` characters, ending in an ellipsis when cut."""
    if text is None or len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def fit_embed(embed: discord.Embed) -> discord.Embed:
    """Cut an embed's text to Discord's limits, in place, and return it."""
    if embed.title:
        embed.title = clip(str(embed.title), TITLE_LIMIT)
    if embed.description:
        embed.description = clip(str(embed.description), DESCRIPTION_LIMIT)
    fields = embed.fields[:FIELD_COUNT_LIMIT]
    if len(embed.fields) != len(fields) or any(
        len(f.name or "") > FIELD_NAME_LIMIT or len(f.value or "") > FIELD_VALUE_LIMIT for f in fields
    ):
        embed.clear_fields()
        for f in fields:
            embed.add_field(name=clip(f.name, FIELD_NAME_LIMIT), value=clip(f.value, FIELD_VALUE_LIMIT), inline=f.inline)
    if embed.footer and embed.footer.text and len(embed.footer.text) > FOOTER_LIMIT:
        embed.set_footer(text=clip(embed.footer.text, FOOTER_LIMIT), icon_url=embed.footer.icon_url)
    if embed.author and embed.author.name and len(embed.author.name) > AUTHOR_LIMIT:
        embed.set_author(name=clip(embed.author.name, AUTHOR_LIMIT), url=embed.author.url, icon_url=embed.author.icon_url)
    # The whole embed is capped too: the description gives way first, then
    # fields from the end, then the footer.
    over = len(embed) - TOTAL_LIMIT
    if over > 0 and embed.description:
        embed.description = clip(embed.description, max(1, len(embed.description) - over))
    while len(embed) > TOTAL_LIMIT and embed.fields:
        embed.remove_field(len(embed.fields) - 1)
    over = len(embed) - TOTAL_LIMIT
    if over > 0 and embed.footer and embed.footer.text:
        embed.set_footer(text=clip(embed.footer.text, max(1, len(embed.footer.text) - over)), icon_url=embed.footer.icon_url)
    return embed


def _home_guild_id(interaction: discord.Interaction) -> int | None:
    """The server whose accent color applies: none where the bot is used as a
    personal app in a server that never added it."""
    guild = home_guild(interaction)
    return guild.id if guild is not None else None


class EmbedManager:
    """Central helper for creating, sending, editing, and responding with embeds."""

    def __init__(self, bot: commands.Bot | None = None) -> None:
        self.bot = bot
        self.default_color = discord.Color.blurple()
        self.success_color = discord.Color.green()
        self.error_color = discord.Color.red()
        self.warning_color = discord.Color.orange()
        self.info_color = discord.Color.blurple()

    def field(self, name: str, value: str, inline: bool = False) -> EmbedField:
        return EmbedField(name=name, value=value, inline=inline)

    def payload(
        self,
        *,
        title: str | None = None,
        description: str | None = None,
        color: discord.Color | int | None = None,
        fields: Sequence[EmbedField] | None = None,
        footer: str | None = None,
        author_name: str | None = None,
        author_icon_url: str | None = None,
        thumbnail_url: str | None = None,
        image_url: str | None = None,
        timestamp: bool = False,
    ) -> EmbedPayload:
        return EmbedPayload(
            title=title,
            description=description,
            color=color,
            fields=list(fields or []),
            footer=footer,
            author_name=author_name,
            author_icon_url=author_icon_url,
            thumbnail_url=thumbnail_url,
            image_url=image_url,
            timestamp=timestamp,
        )

    def create(
        self,
        *,
        title: str | None = None,
        description: str | None = None,
        color: discord.Color | int | None = None,
        fields: Sequence[EmbedField] | None = None,
        footer: str | None = None,
        author_name: str | None = None,
        author_icon_url: str | None = None,
        thumbnail_url: str | None = None,
        image_url: str | None = None,
        timestamp: bool = False,
    ) -> discord.Embed:
        embed = discord.Embed(
            title=title,
            description=description,
            color=self._coerce_color(color),
            timestamp=discord.utils.utcnow() if timestamp else None,
        )

        for field in fields or []:
            embed.add_field(name=field.name, value=field.value, inline=field.inline)

        if footer:
            embed.set_footer(text=footer)

        if author_name:
            embed.set_author(name=author_name, icon_url=author_icon_url or None)

        if thumbnail_url:
            embed.set_thumbnail(url=thumbnail_url)

        if image_url:
            embed.set_image(url=image_url)

        return fit_embed(embed)

    def success_embed(self, title: str, description: str, **kwargs: Any) -> discord.Embed:
        return self.create(title=title, description=description, color=self.success_color, **kwargs)

    def error_embed(self, title: str, description: str, **kwargs: Any) -> discord.Embed:
        return self.create(title=title, description=description, color=self.error_color, **kwargs)

    def warning_embed(self, title: str, description: str, **kwargs: Any) -> discord.Embed:
        return self.create(title=title, description=description, color=self.warning_color, **kwargs)

    def info_embed(self, title: str, description: str, **kwargs: Any) -> discord.Embed:
        return self.create(title=title, description=description, color=self.info_color, **kwargs)

    async def send(
        self,
        target: commands.Context | discord.abc.Messageable,
        *,
        embed: discord.Embed | None = None,
        payload: EmbedPayload | None = None,
        title: str | None = None,
        description: str | None = None,
        color: discord.Color | int | None = None,
        fields: Sequence[EmbedField] | None = None,
        footer: str | None = None,
        author_name: str | None = None,
        author_icon_url: str | None = None,
        thumbnail_url: str | None = None,
        image_url: str | None = None,
        timestamp: bool = False,
        content: str | None = None,
        **kwargs: Any,
    ) -> discord.Message:
        final_embed = self._resolve_embed(
            embed=embed,
            payload=payload,
            title=title,
            description=description,
            color=color,
            fields=fields,
            footer=footer,
            author_name=author_name,
            author_icon_url=author_icon_url,
            thumbnail_url=thumbnail_url,
            image_url=image_url,
            timestamp=timestamp,
        )
        guild = getattr(target, "guild", None)
        self._apply_guild_accent(final_embed, guild.id if guild is not None else None)
        return await target.send(content=content, embed=final_embed, **kwargs)

    async def respond(
        self,
        interaction: discord.Interaction,
        *,
        embed: discord.Embed | None = None,
        payload: EmbedPayload | None = None,
        title: str | None = None,
        description: str | None = None,
        color: discord.Color | int | None = None,
        fields: Sequence[EmbedField] | None = None,
        footer: str | None = None,
        author_name: str | None = None,
        author_icon_url: str | None = None,
        thumbnail_url: str | None = None,
        image_url: str | None = None,
        timestamp: bool = False,
        content: str | None = None,
        ephemeral: bool = False,
        **kwargs: Any,
    ) -> discord.Message | None:
        final_embed = self._resolve_embed(
            embed=embed,
            payload=payload,
            title=title,
            description=description,
            color=color,
            fields=fields,
            footer=footer,
            author_name=author_name,
            author_icon_url=author_icon_url,
            thumbnail_url=thumbnail_url,
            image_url=image_url,
            timestamp=timestamp,
        )
        self._apply_guild_accent(final_embed, _home_guild_id(interaction))

        if interaction.response.is_done():
            return await interaction.followup.send(
                content=content,
                embed=final_embed,
                ephemeral=ephemeral,
                wait=True,
                **kwargs,
            )

        await interaction.response.send_message(
            content=content,
            embed=final_embed,
            ephemeral=ephemeral,
            **kwargs,
        )
        return None

    async def edit(
        self,
        message: discord.Message,
        *,
        embed: discord.Embed | None = None,
        payload: EmbedPayload | None = None,
        title: str | None = None,
        description: str | None = None,
        color: discord.Color | int | None = None,
        fields: Sequence[EmbedField] | None = None,
        footer: str | None = None,
        author_name: str | None = None,
        author_icon_url: str | None = None,
        thumbnail_url: str | None = None,
        image_url: str | None = None,
        timestamp: bool = False,
        content: str | None = None,
        **kwargs: Any,
    ) -> discord.Message:
        final_embed = self._resolve_embed(
            embed=embed,
            payload=payload,
            title=title,
            description=description,
            color=color,
            fields=fields,
            footer=footer,
            author_name=author_name,
            author_icon_url=author_icon_url,
            thumbnail_url=thumbnail_url,
            image_url=image_url,
            timestamp=timestamp,
        )
        self._apply_guild_accent(final_embed, message.guild.id if message.guild is not None else None)
        return await message.edit(content=content, embed=final_embed, **kwargs)

    async def edit_interaction_response(
        self,
        interaction: discord.Interaction,
        *,
        embed: discord.Embed | None = None,
        payload: EmbedPayload | None = None,
        title: str | None = None,
        description: str | None = None,
        color: discord.Color | int | None = None,
        fields: Sequence[EmbedField] | None = None,
        footer: str | None = None,
        author_name: str | None = None,
        author_icon_url: str | None = None,
        thumbnail_url: str | None = None,
        image_url: str | None = None,
        timestamp: bool = False,
        content: str | None = None,
        **kwargs: Any,
    ) -> discord.InteractionMessage:
        final_embed = self._resolve_embed(
            embed=embed,
            payload=payload,
            title=title,
            description=description,
            color=color,
            fields=fields,
            footer=footer,
            author_name=author_name,
            author_icon_url=author_icon_url,
            thumbnail_url=thumbnail_url,
            image_url=image_url,
            timestamp=timestamp,
        )
        self._apply_guild_accent(final_embed, _home_guild_id(interaction))
        return await interaction.edit_original_response(content=content, embed=final_embed, **kwargs)

    async def success(self, target: commands.Context | discord.abc.Messageable, title: str, description: str, **kwargs: Any) -> discord.Message:
        return await self.send(target, embed=self.success_embed(title, description), **kwargs)

    async def error(self, target: commands.Context | discord.abc.Messageable, title: str, description: str, **kwargs: Any) -> discord.Message:
        return await self.send(target, embed=self.error_embed(title, description), **kwargs)

    async def warning(self, target: commands.Context | discord.abc.Messageable, title: str, description: str, **kwargs: Any) -> discord.Message:
        return await self.send(target, embed=self.warning_embed(title, description), **kwargs)

    async def info(self, target: commands.Context | discord.abc.Messageable, title: str, description: str, **kwargs: Any) -> discord.Message:
        return await self.send(target, embed=self.info_embed(title, description), **kwargs)

    async def success_interaction(self, interaction: discord.Interaction, title: str, description: str, **kwargs: Any) -> discord.Message | None:
        return await self.respond(interaction, embed=self.success_embed(title, description), **kwargs)

    async def error_interaction(self, interaction: discord.Interaction, title: str, description: str, **kwargs: Any) -> discord.Message | None:
        """An error reply, private (ephemeral) unless the caller says otherwise."""
        from utils.automations.hooks import refused  # an error reply means the command said no ("A command was used": refused)

        refused(interaction, "error_reply", description or title)
        kwargs.setdefault("ephemeral", True)
        return await self.respond(interaction, embed=self.error_embed(title, description), **kwargs)

    async def warning_interaction(self, interaction: discord.Interaction, title: str, description: str, **kwargs: Any) -> discord.Message | None:
        return await self.respond(interaction, embed=self.warning_embed(title, description), **kwargs)

    async def error_after_public_defer(self, interaction: discord.Interaction, title: str, description: str) -> None:
        """A private error for a command that deferred publicly ("is
        thinking..."). Discord makes the first follow-up after a defer the
        deferred reply itself, as public as the defer whatever it asks, so the
        thinking message is deleted first and the error is sent on its own,
        seen only by the person."""
        delete = getattr(interaction, "delete_original_response", None)
        if delete is not None:
            try:
                await delete()
            except discord.HTTPException:
                pass
        await interaction.followup.send(embed=self.error_embed(title, description), ephemeral=True)

    async def info_interaction(self, interaction: discord.Interaction, title: str, description: str, **kwargs: Any) -> discord.Message | None:
        return await self.respond(interaction, embed=self.info_embed(title, description), **kwargs)

    def _resolve_embed(
        self,
        *,
        embed: discord.Embed | None,
        payload: EmbedPayload | None,
        title: str | None,
        description: str | None,
        color: discord.Color | int | None,
        fields: Sequence[EmbedField] | None,
        footer: str | None,
        author_name: str | None,
        author_icon_url: str | None,
        thumbnail_url: str | None,
        image_url: str | None,
        timestamp: bool,
    ) -> discord.Embed:
        if embed is not None:
            return fit_embed(embed)

        if payload is not None:
            return self.create(
                title=payload.title,
                description=payload.description,
                color=payload.color,
                fields=payload.fields,
                footer=payload.footer,
                author_name=payload.author_name,
                author_icon_url=payload.author_icon_url,
                thumbnail_url=payload.thumbnail_url,
                image_url=payload.image_url,
                timestamp=payload.timestamp,
            )

        return self.create(
            title=title,
            description=description,
            color=color,
            fields=fields,
            footer=footer,
            author_name=author_name,
            author_icon_url=author_icon_url,
            thumbnail_url=thumbnail_url,
            image_url=image_url,
            timestamp=timestamp,
        )

    def _coerce_color(self, color: discord.Color | int | None) -> discord.Color:
        if color is None:
            return self.default_color
        if isinstance(color, discord.Color):
            return color
        return discord.Color(color)

    def guild_color(self, guild_id: int | None) -> discord.Color | None:
        """The guild's configured accent color, or None if unset/unavailable."""
        if guild_id is None or self.bot is None:
            return None
        storage_path = getattr(self.bot, "storage_path", None)
        if storage_path is None:
            return None
        value = get_embed_color_value(storage_path, guild_id)
        return discord.Color(value) if value is not None else None

    def _apply_guild_accent(self, embed: discord.Embed, guild_id: int | None) -> discord.Embed:
        """Swap the stock accent color for the guild's configured one. Only
        neutral (default/info) embeds are recolored - success/error/warning
        keep their semantic colors."""
        if embed.color is not None and embed.color != self.default_color:
            return embed
        custom = self.guild_color(guild_id)
        if custom is not None:
            embed.color = custom
        return embed
