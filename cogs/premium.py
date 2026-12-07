"""Paid tiers bought through Discord: keeps each server's entitlements up to
date (owner's premium plan, 2026-12-07). See utils/entitlements.py."""

from __future__ import annotations

import logging
import os

import discord
from discord.ext import commands, tasks

from utils import entitlements, tiers

LOGGER = logging.getLogger(__name__)
API = "https://discord.com/api/v10"
POLL_MINUTES = 5


class Premium(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.storage = bot.storage_path
        entitlements.ensure(self.storage)
        self.poll_ok: bool | None = None

    async def cog_load(self) -> None:
        self.poll.start()

    async def cog_unload(self) -> None:
        self.poll.cancel()

    def _app_and_token(self) -> tuple[str, str]:
        """Whose entitlements to read: this app's, or (on Beta) the selling app's."""
        app = os.getenv("ENTITLEMENT_APP_ID", "").strip() or str(self.bot.application_id or "")
        token = os.getenv("ENTITLEMENT_BOT_TOKEN", "").strip() or os.getenv("DISCORD_TOKEN", "")
        return app, token

    def selling_app_is_us(self) -> bool:
        app, _ = self._app_and_token()
        return app == str(self.bot.application_id or "")

    def _changed(self, guilds) -> None:
        for gid in guilds:
            if gid:
                tiers.forget(gid)

    # ---------- the gateway: only the app that sells the SKUs gets these ----------

    @commands.Cog.listener()
    async def on_entitlement_create(self, entitlement: discord.Entitlement) -> None:
        self._changed([entitlements.record(self.storage, entitlements.from_object(entitlement))])

    @commands.Cog.listener()
    async def on_entitlement_update(self, entitlement: discord.Entitlement) -> None:
        self._changed([entitlements.record(self.storage, entitlements.from_object(entitlement))])

    @commands.Cog.listener()
    async def on_entitlement_delete(self, entitlement: discord.Entitlement) -> None:
        self._changed([entitlements.record(self.storage, entitlements.from_object(entitlement), deleted=True)])

    # ---------- the poll: catches anything the gateway missed, and is how Beta reads them ----------

    async def fetch_active(self) -> list[dict] | None:
        """Every active entitlement for our SKUs, or None when it can't ask
        (then nothing kept is changed)."""
        app, token = self._app_and_token()
        session = getattr(self.bot, "http_session", None)
        if not app or not token or session is None or session.closed:
            return None
        found: list[dict] = []
        after = None
        sku_ids = ",".join(entitlements.skus())
        while True:
            params = {"exclude_ended": "true", "exclude_deleted": "true", "limit": "100", "sku_ids": sku_ids}
            if after:
                params["after"] = after
            async with session.get(f"{API}/applications/{app}/entitlements", params=params, headers={"Authorization": f"Bot {token}"}) as response:
                if response.status != 200:
                    raise RuntimeError(f"Discord answered {response.status} for the entitlements list")
                page = await response.json()
            found.extend(entitlements.from_api(item) for item in page)
            if len(page) < 100:
                return found
            after = page[-1]["id"]

    @tasks.loop(minutes=POLL_MINUTES)
    async def poll(self) -> None:
        try:
            current = await self.fetch_active()
        except Exception as exc:  # noqa: BLE001 - a failed poll keeps what is known
            if self.poll_ok is not False:
                LOGGER.warning("Could not read the entitlements: %s", exc)
            self.poll_ok = False
            return
        if current is None:
            return
        self.poll_ok = True
        self._changed(entitlements.sync(self.storage, current))

    @poll.before_loop
    async def _wait(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Premium(bot))
