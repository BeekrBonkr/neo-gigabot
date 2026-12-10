"""Paid tiers bought through Discord: keeps each server's entitlements up to
date (owner's premium plan, 2026-12-07). See utils/entitlements.py."""

from __future__ import annotations

import logging
import os
import time

import discord
from discord.ext import commands, tasks

from utils import buyer_dms, entitlements, tiers

LOGGER = logging.getLogger(__name__)
API = "https://discord.com/api/v10"
POLL_FAILURES_ALERT = 3  # failed reads in a row before the owner is alerted (audit 5, F-204)
POLL_MINUTES = 5


class Premium(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.storage = bot.storage_path
        entitlements.ensure(self.storage)
        self.poll_ok: bool | None = None
        self.poll_failures = 0  # failed reads in a row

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

    async def _dm(self, user_id: int | None, text: str, *, kind: str = "", guild_id: int | None = None) -> None:
        """A note to a buyer. Only the selling app sends them (Beta reads the
        same purchases and must not message real buyers). Every attempt is in
        the owner panel's buyer message log; the owner can turn them all off."""
        if not user_id or not text:
            return
        where = {"user_id": user_id, "guild_id": guild_id, "kind": kind or "other", "text": text}
        if not buyer_dms.settings(self.storage)["enabled"]:
            buyer_dms.log(self.storage, outcome="off", detail="Buyer messages are turned off", **where)
            return
        if not self.selling_app_is_us():
            buyer_dms.log(self.storage, outcome="skipped", detail="This bot doesn't sell the tiers, so it never messages buyers", **where)
            return
        try:
            user = self.bot.get_user(int(user_id)) or await self.bot.fetch_user(int(user_id))
            await user.send(text)
        except (discord.HTTPException, discord.NotFound) as exc:
            LOGGER.info("Could not message buyer %s: %s", user_id, exc)
            buyer_dms.log(self.storage, outcome="failed", detail=str(exc), **where)
            return
        buyer_dms.log(self.storage, outcome="sent", **where)

    async def _new_purchase(self, ent: dict) -> None:
        """Warn the buyer about a double buy; an upgrade gets a message only if the owner wrote one (Discord swaps the tier)."""
        if not ent.get("guild_id"):
            return
        found = entitlements.overlap(self.storage, ent)
        if found is None:
            return
        kind, values = found
        guild = self.bot.get_guild(int(ent["guild_id"]))
        text = buyer_dms.render(self.storage, kind, server=guild.name if guild else "that server", **values)
        await self._dm(ent.get("user_id"), text, kind=kind, guild_id=int(ent["guild_id"]))

    @commands.Cog.listener()
    async def on_entitlement_create(self, entitlement: discord.Entitlement) -> None:
        self.forget_subscriptions(getattr(entitlement, "user_id", None))
        ent = entitlements.from_object(entitlement)
        new = ent["id"] not in entitlements.known_ids(self.storage)
        self._changed([entitlements.record(self.storage, ent)])
        if new:
            await self._new_purchase(ent)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        """The bot left or was removed from a server someone still pays for: tell them, once per purchase."""
        for row in entitlements.owned(self.storage, guild.id):
            if not (row.get("ends_at")) and int(row.get("kind") or 0) != entitlements.TEST_KIND:
                text = buyer_dms.render(self.storage, "bot_removed", server=guild.name, tier=tiers.TIER_NAMES.get(row["tier"], row["tier"]))
                await self._dm(row.get("user_id"), text, kind="bot_removed", guild_id=guild.id)

    @commands.Cog.listener()
    async def on_entitlement_update(self, entitlement: discord.Entitlement) -> None:
        self.forget_subscriptions(getattr(entitlement, "user_id", None))
        self._changed([entitlements.record(self.storage, entitlements.from_object(entitlement))])

    @commands.Cog.listener()
    async def on_entitlement_delete(self, entitlement: discord.Entitlement) -> None:
        self.forget_subscriptions(getattr(entitlement, "user_id", None))
        self._changed([entitlements.record(self.storage, entitlements.from_object(entitlement), deleted=True)])

    # ---------- subscriptions: status, cancel date and period, for "Your subscriptions" ----------

    SUB_TTL = 300

    async def subscriptions(self, user_id: int, sku_ids: list[str]) -> dict[str, dict] | None:
        """Discord's subscriptions of this member for these SKUs, by entitlement
        id (entitlements.from_subscription). Cached 5 minutes; None when Discord
        can't be asked, so the page falls back to what the entitlement says."""
        app, token = self._app_and_token()
        session = getattr(self.bot, "http_session", None)
        if not token or session is None or session.closed:
            return None
        cache = self.__dict__.setdefault("_subs", {})
        found: dict[str, dict] = {}
        for sku in sorted(set(sku_ids)):
            key = (int(user_id), sku)
            hit = cache.get(key)
            if hit and hit[0] > time.monotonic():
                rows = hit[1]
            else:
                try:
                    async with session.get(f"{API}/skus/{sku}/subscriptions", params={"user_id": str(int(user_id)), "limit": "100"},
                                           headers={"Authorization": f"Bot {token}"}) as response:
                        if response.status != 200:
                            raise RuntimeError(f"Discord answered {response.status}")
                        rows = [entitlements.from_subscription(item) for item in await response.json()]
                except Exception as exc:  # noqa: BLE001 - the page still works from the entitlement
                    LOGGER.info("Could not read subscriptions for %s: %s", user_id, exc)
                    return None
                if len(cache) > 2000:
                    cache.clear()
                cache[key] = (time.monotonic() + self.SUB_TTL, rows)
            for row in rows:
                for ent_id in row["entitlement_ids"]:
                    found[ent_id] = row
        return found

    def forget_subscriptions(self, user_id: int | None = None) -> None:
        cache = self.__dict__.setdefault("_subs", {})
        for key in [k for k in cache if user_id is None or k[0] == int(user_id)]:
            cache.pop(key, None)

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

    async def sync_now(self) -> dict:
        """The owner panel's "Sync with Discord": read every active purchase now."""
        current = await self.fetch_active()
        if current is None:
            raise RuntimeError("The bot can't ask Discord right now (no token or no connection).")
        changed = entitlements.sync(self.storage, current)
        self._changed(changed)
        self.forget_subscriptions()
        return {"active": len(current), "changed": len([g for g in changed if g])}

    async def _api(self, method: str, path: str, body: dict | None = None) -> tuple[int, object]:
        app, token = self._app_and_token()
        session = getattr(self.bot, "http_session", None)
        if not app or not token or session is None or session.closed:
            raise RuntimeError("The bot can't ask Discord right now.")
        async with session.request(method, f"{API}/applications/{app}{path}", json=body, headers={"Authorization": f"Bot {token}"}) as response:
            data = await response.json() if response.content_type == "application/json" else None
            return response.status, data

    async def give_test(self, guild_id: int, tier: str) -> dict:
        """A Discord test entitlement for a server (owner panel). Nothing is charged; it
        has no end until it is removed."""
        sku = entitlements.sku_for(tier)
        if not sku:
            raise ValueError("Pick Plus, Pro or Ultimate.")
        status, data = await self._api("POST", "/entitlements", {"sku_id": sku, "owner_id": str(int(guild_id)), "owner_type": 1})
        if status not in (200, 201) or not isinstance(data, dict):
            raise RuntimeError(f"Discord refused the test entitlement ({status}): {data}")
        ent = entitlements.from_api(data)
        self._changed([entitlements.record(self.storage, ent)])
        return ent

    async def remove_test(self, entitlement_id: int) -> None:
        """Remove a test entitlement (owner panel). Real purchases can't be removed here."""
        row = entitlements.get_row(self.storage, int(entitlement_id))  # by ID, not among the newest 1,000 (audit 5, F-251)
        if row is None or not entitlements.is_test(row):
            raise ValueError("Only test entitlements can be removed here. Real purchases are refunded through Discord.")
        status, data = await self._api("DELETE", f"/entitlements/{int(entitlement_id)}")
        if status not in (200, 204, 404):
            raise RuntimeError(f"Discord refused ({status}): {data}")
        ent = {**row, "id": int(row["id"]), "guild_id": int(row["guild_id"]) if row["guild_id"] else None,
               "user_id": int(row["user_id"]) if row["user_id"] else None, "sku_id": int(row["sku_id"])}
        self._changed([entitlements.record(self.storage, ent, deleted=True)])

    @tasks.loop(minutes=POLL_MINUTES)
    async def poll(self) -> None:
        # The whole body is guarded: discord.py stops a tasks.loop for good on
        # an error, and this poll is how ended or missed purchases are noticed (audit 5, F-204).
        try:
            await self._poll_once()
        except Exception:  # noqa: BLE001
            LOGGER.exception("The entitlement poll failed; it tries again in %s minutes", POLL_MINUTES)

    async def _poll_once(self) -> None:
        asked_at = time.time()  # purchases recorded while the answer is awaited are newer than it (audit 5, F-211)
        try:
            current = await self.fetch_active()
        except Exception as exc:  # noqa: BLE001 - a failed poll keeps what is known
            self.poll_failures += 1
            if self.poll_ok is not False:
                LOGGER.warning("Could not read the entitlements: %s", exc)
            if self.poll_failures == POLL_FAILURES_ALERT:  # the owner hears of it (the alert handler takes ERROR)
                LOGGER.error("Could not read the entitlements %s times in a row: %s", self.poll_failures, exc)
            self.poll_ok = False
            return
        if current is None:
            return
        self.poll_ok = True
        self.poll_failures = 0
        known = entitlements.known_ids(self.storage)
        self._changed(entitlements.sync(self.storage, current, since=asked_at))
        if known:  # a first poll on an empty table is catching up, not news
            for ent in current:
                if ent["id"] not in known and ent["sku_id"] and str(ent["sku_id"]) in entitlements.skus():
                    try:
                        await self._new_purchase(ent)
                    except Exception:  # noqa: BLE001 - one purchase's notice must not stop the others
                        LOGGER.exception("Could not handle the new purchase %s", ent["id"])

    @poll.before_loop
    async def _wait(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Premium(bot))
