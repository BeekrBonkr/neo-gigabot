"""The panel bridge's routes for automations (mixed into cogs/panel_bridge.py).

Building an automation needs Manage Server, or managing the Modules area of
the server's pages (utils/automations/access.py). Saving also checks that the
person may have the bot do each step themselves: the automation then runs
with their permissions. The bot checks all of it for every request; it never
relies on the website for it.
"""

from __future__ import annotations

import logging
from typing import Any

import discord
from aiohttp import web

from utils import tiers
from utils.automations import access, builtins, graph, loops, model, module_graph, store, templates, variables
from utils.automations import commands as command_catalog
from utils.automations.engine import Engine
from utils.automations.variables import available
from utils.modules import module_enabled
from utils.numbers import is_digits
from utils.settings import get_guild_settings, update_guild_settings

LOGGER = logging.getLogger(__name__)


class AutomationRoutes:
    """Needs, from the class it is mixed into: bot, storage, Error, _guild, _json, _user_id."""

    def add_automation_routes(self, router: Any) -> None:
        router.add_get("/v1/automations/catalog", self.h_automation_catalog)
        router.add_get("/v1/guilds/{guild_id}/automations", self.h_automations)
        router.add_get("/v1/guilds/{guild_id}/automations/{automation_id}", self.h_automation)
        router.add_post("/v1/guilds/{guild_id}/automations", self.h_automations_action)
        router.add_get("/v1/guilds/{guild_id}/automation-variables", self.h_automation_variables)
        router.add_get("/v1/guilds/{guild_id}/module-nodes/{key}", self.h_module_nodes)
        router.add_post("/v1/guilds/{guild_id}/module-nodes/{key}", self.h_module_nodes_action)
        router.add_post("/v1/guilds/{guild_id}/automation-variables", self.h_automation_variables_action)

    def _builder(self, guild: discord.Guild, user_id: int, *, module: bool = False) -> discord.Member:
        member = guild.get_member(user_id)
        if member is None:
            raise self.Error(403, "You are not a member of this server.")
        if not access.may_build(self.storage, guild, member):
            what = "Changing a module's nodes" if module else "Building automations"  # never call modules automations (audit 4 UX-77)
            raise self.Error(403, f"{what} needs the Manage Server permission, or the permission this server chose for changing modules on the website.")
        return member

    def _names(self, guild: discord.Guild) -> dict[str, str]:
        return {str(c.id): c.name for c in getattr(guild, "channels", [])} | {str(r.id): r.name for r in getattr(guild, "roles", [])}

    def _automation_view(self, guild: discord.Guild, entry: dict[str, Any], stats: dict[int, dict[str, Any]], names: dict[str, str]) -> dict[str, Any]:
        try:
            summary = model.summary(entry["rule"], names)
        except Exception:  # noqa: BLE001 - one odd row must not take the whole list down (audit 5, F-198)
            LOGGER.exception("Could not summarize automation %s", entry.get("id"))
            summary = "When something happens"
        editor = guild.get_member(int(entry["updated_by"]))
        return {
            "id": entry["id"], "name": entry["name"], "enabled": entry["enabled"], "active": entry["active"], "paused_reason": entry["paused_reason"],
            "migrated": entry["limit_exempt"],  # made from /autorole roles, and skips the rate limits
            "rule": entry["rule"], "summary": summary, "trigger": (entry["rule"].get("trigger") or {}).get("type"),
            "updated_by": str(entry["updated_by"]), "updated_by_name": editor.display_name if editor else None,
            "created_at": entry["created_at"], "updated_at": entry["updated_at"],
            "stats": stats.get(entry["id"], {"last": None, "today": 0, "failed": 0}),
            "published": entry["published"], "draft": entry["draft"], "draft_updated_at": entry["draft_updated_at"], "version": entry["version"],
            "draft_name": entry["draft_name"],
            "unfinished": store.unfinished(entry),
            "builtin": entry.get("builtin", ""),  # a module customization's spot ('' for an automation)
        }

    async def h_automation_catalog(self, request: web.Request) -> web.Response:
        catalog = model.catalog()
        catalog["variables_for"] = {key: [{"name": n, "about": a, "sample": s} for n, a, s in available(spec.get("provides", []))]
                                    for key, spec in model.TRIGGERS.items()}
        catalog["templates"] = templates.gallery()
        catalog["template_categories"] = list(templates.CATEGORIES)
        # The bot's commands for the command pickers: options for the step's form, the permission each needs
        # (whoever saves it must have it), and why some can't be run or blocked.
        catalog["commands"] = [{**spec, "needs": [access.label(p) for p in spec["permissions"]]} for spec in command_catalog.catalog()]
        catalog["command_groups"] = command_catalog.groups()
        catalog["before_steps"] = list(model.BEFORE_STEPS)
        return web.json_response(catalog)

    async def h_automations(self, request: web.Request) -> web.Response:
        guild = self._guild(request)
        user_id = self._user_id(request, request.query.get("user_id", ""))
        member = guild.get_member(user_id)
        can_build = member is not None and access.may_build(self.storage, guild, member)
        if not can_build:
            raise self.Error(403, "Building automations needs the Manage Server permission.")
        names = self._names(guild)
        stats = store.run_stats(self.storage, guild.id)
        everything = [self._automation_view(guild, entry, stats, names) for entry in store.list_for_guild(self.storage, guild.id)]
        # Module customizations aren't automations: they are listed (and counted) apart.
        entries = [e for e in everything if not e["builtin"]]
        customized = {e["builtin"]: e for e in everything if e["builtin"]}
        return web.json_response({"automations": entries, "customizations": customized,
                                  "module_on": module_enabled(self.storage, guild.id, "automations"),
                                  "limits": {**model.LIMITS, "automations_per_guild": tiers.limit("automations", guild.id)}, "can_build": can_build})

    async def h_module_nodes(self, request: web.Request) -> web.Response:
        """A module's node layout for one server: its sealed blocks with their
        knobs' current values, and what the server put in each spot."""
        guild = self._guild(request)
        member = self._builder(guild, self._user_id(request, request.query.get("user_id", "")), module=True)
        key = request.match_info["key"]
        spec = next((b for b in builtins.catalog() if b["key"] == key), None)
        if spec is None:
            raise self.Error(404, "That module has no node view yet.")
        settings = get_guild_settings(self.storage, guild.id)
        knobs = {k: settings.get(k) for block in spec["blocks"] for k in block["knobs"]}
        names = self._names(guild)
        stats = store.run_stats(self.storage, guild.id)
        found = store.customizations(self.storage, guild.id)
        spots = {s["id"]: (self._automation_view(guild, found[s["trigger"]], stats, names) if s["trigger"] in found else None) for s in spec["sockets"]}
        # the whole module on one canvas, for the module editor (what each spot opens: its draft if it has one)
        canvas = module_graph.compose(key, {spot: (view["draft"] or view["rule"]) if view else None for spot, view in spots.items()})
        for spot, view in spots.items():
            canvas["spots"][spot]["version"] = view["version"] if view else None
            try:
                canvas["spots"][spot]["problems"] = (graph.check(view["draft"] or view["rule"])[1] + access.bot_problems(guild, view["draft"] or view["rule"])) if view else []
            except model.RuleError as exc:
                canvas["spots"][spot]["problems"] = [{"level": "error", "message": str(exc), "node": None, "field": None}]
        # the module's settings (automod's word list, the honeypot) only for those who may see the Modules area (audit 4 F-151)
        shown = {"knobs": knobs} if access.modules_access(self.storage, guild, member)["view"] else {}
        return web.json_response({"module": spec, "module_on": module_enabled(self.storage, guild.id, spec["module"]), **shown,
                                  "customizations": spots, "names": names, "canvas": canvas})

    async def h_module_nodes_action(self, request: web.Request) -> web.Response:
        """Save the module editor: every spot that came (spot id -> {rule, version},
        an empty rule clearing the spot). Publish checks every spot before it
        stores any, so a refusal changes nothing."""
        guild = self._guild(request)
        body = await self._json(request)
        member = self._builder(guild, self._user_id(request, str(body.get("user_id", ""))), module=True)
        if not access.modules_access(self.storage, guild, member)["manage"]:
            # a spot can make a safety or logging module stand down, so it needs what switching the module off needs (audit 4 F-150)
            raise self.Error(403, "Changing a module's nodes needs the permission this server chose for changing modules on the website.")
        key = request.match_info["key"]
        if key not in builtins.BUILTINS:
            raise self.Error(404, "That module has no node view yet.")
        action = str(body.get("action", ""))
        if action == "dryrun":
            return web.json_response(await self._module_dryrun(guild, member, key, body))
        if action not in ("draft", "publish"):
            raise self.Error(400, "Unknown action.")
        spec = builtins.BUILTINS[key]
        sent = body.get("spots") if isinstance(body.get("spots"), dict) else {}
        found = store.customizations(self.storage, guild.id)
        plan = []
        for spot, socket in spec["sockets"].items():
            if spot not in sent:
                continue
            item = sent[spot] if isinstance(sent[spot], dict) else {}
            rule = item.get("rule")
            try:
                if isinstance(rule, dict):
                    store.check_shape(rule)
            except model.RuleError as exc:
                raise self.Error(400, f"{socket['label']}: {exc}") from None
            empty = not isinstance(rule, dict) or not [n for n in rule.get("nodes") or [] if isinstance(n, dict)]
            if not empty and store.socket_for(rule) != builtins.socket_trigger(key, spot):
                raise self.Error(400, f"{socket['label']}: a customization stays in its spot.")
            plan.append((spot, socket, found.get(builtins.socket_trigger(key, spot)), None if empty else rule, item.get("version")))
        for spot, socket, existing, rule, version in plan:
            # the version the page opened: a spot someone else filled or changed since is refused, not overwritten (audit 4 F-156)
            if existing is None or (rule is None and action == "draft" and existing["published"]):
                continue  # nothing there, or a draft that leaves what runs alone
            if not version or str(version) != existing["version"]:
                raise self.Error(409, f"{socket['label']}: someone else changed this spot since you opened the editor. Reload the page to see their version, then make your changes again.")
        if action == "publish":
            checked = []
            for spot, socket, existing, rule, version in plan:
                if rule is not None:
                    try:
                        rule = model.validate_rule(rule)
                    except model.RuleError as exc:
                        raise self.Error(400, f"{socket['label']}: {exc}", field=f"{spot}|{exc.where or ''}") from None
                    problems = access.editor_problems(guild, member, rule, self.storage)
                    if problems:
                        raise self.Error(403, f"{socket['label']}: {problems[0]}")
                    unconfirmed = [warning for warning in model.dangers(rule) if not body.get("confirmed")]
                    if unconfirmed:
                        raise self.Error(409, f"Confirm this first: {unconfirmed[0]}", field="confirm")
                    try:
                        store.check_calls(self.storage, guild.id, rule)
                    except store.AutomationError as exc:
                        raise self.Error(400, f"{socket['label']}: {exc}") from None
                checked.append((spot, socket, existing, rule, version))
            plan = checked
        else:
            for spot, socket, existing, rule, version in plan:  # a draft too is refused whole, before any spot is stored (audit 4 F-157)
                try:
                    if rule is not None:
                        store.check_draft(rule)
                except model.RuleError as exc:
                    raise self.Error(400, f"{socket['label']}: {exc}", field=f"{spot}|{exc.where or ''}") from None
                except store.AutomationError as exc:
                    raise self.Error(400, f"{socket['label']}: {exc}") from None
        plan.sort(key=lambda item: item[3] is None)  # clearing a spot can't be undone, so it comes after every save
        done, out = [], {}
        for spot, socket, existing, rule, version in plan:
            name = builtins.addon_name(key, spot)
            try:
                if rule is None:
                    # an emptied spot: publishing clears it; a draft only clears one that never ran
                    if existing and (action == "publish" or not existing["published"]):
                        store.delete(self.storage, guild.id, existing["id"])
                        done.append(f"cleared {socket['label'].lower()}")
                        existing = None
                    # a kept row keeps its version, so the editor still sends the spot when it publishes (audit 4 F-158)
                    out[spot] = {"version": existing["version"] if existing else None, "problems": []}
                    continue
                if action == "publish":
                    saved = store.save(self.storage, guild.id, name, rule, member.id, existing["id"] if existing else None, enabled=True,
                                       expected_updated_at=str(version) if existing else None)
                else:
                    saved = store.save_draft(self.storage, guild.id, name, rule, member.id, existing["id"] if existing else None,
                                             expected_version=str(version) if existing else None)
            except store.AutomationConflict as exc:
                raise self.Error(409, f"{socket['label']}: {exc}") from None
            except model.RuleError as exc:
                raise self.Error(400, f"{socket['label']}: {exc}", field=f"{spot}|{exc.where or ''}") from None
            except store.AutomationError as exc:
                raise self.Error(400, f"{socket['label']}: {exc}") from None
            current = saved["draft"] or saved["rule"]
            out[spot] = {"version": saved["version"], "problems": graph.check(current)[1] + access.bot_problems(guild, current)}
            done.append(socket["label"].lower())
        verb = "Published" if action == "publish" else "Saved a draft of"
        detail = f"{verb} the {spec['name']} module's nodes" if done else f"Nothing changed in the {spec['name']} module's nodes"
        return web.json_response({"ok": True, "detail": detail, "spots": out})

    async def h_automation(self, request: web.Request) -> web.Response:
        guild = self._guild(request)
        self._builder(guild, self._user_id(request, request.query.get("user_id", "")))
        raw = request.match_info["automation_id"]
        entry = store.get(self.storage, guild.id, int(raw)) if is_digits(raw) else None
        if entry is None:
            raise self.Error(404, "That automation no longer exists.")
        names = self._names(guild)
        view = self._automation_view(guild, entry, store.run_stats(self.storage, guild.id), names)
        try:  # what the editor opens (the draft if there is one), with its problems listed by node
            view["problems"] = (graph.check(entry["draft"] or entry["rule"])[1] + access.bot_problems(guild, entry["draft"] or entry["rule"])
                                + loops.problems(store.list_for_guild(self.storage, guild.id), entry["id"], entry["draft"] or entry["rule"]))
        except model.RuleError as exc:
            view["problems"] = [{"level": "error", "message": str(exc), "node": None, "field": None}]
        view["runs"] = store.runs(self.storage, guild.id, entry["id"], int(request.query.get("runs", "100")) if is_digits(request.query.get("runs", "100")) else 100)
        return web.json_response({"automation": view, "module_on": module_enabled(self.storage, guild.id, "automations")})

    async def h_automation_variables(self, request: web.Request) -> web.Response:
        guild = self._guild(request)
        self._builder(guild, self._user_id(request, request.query.get("user_id", "")))
        return web.json_response({"variables": store.list_variables(self.storage, guild.id), "limit": store.MAX_VARIABLE_NAMES,
                                  "kinds": list(model.VARIABLE_KINDS)})

    async def h_automation_variables_action(self, request: web.Request) -> web.Response:
        """The Variables page: declare (or change), delete, reset, or set a global value."""
        guild = self._guild(request)
        body = await self._json(request)
        member = self._builder(guild, self._user_id(request, str(body.get("user_id", ""))))
        action, name = str(body.get("action", "")), str(body.get("name", "")).strip().lower()
        try:
            if action == "define":
                saved = store.define_variable(self.storage, guild.id, name, body.get("scope"), body.get("kind"), body.get("default"), member.id)
                return web.json_response({"ok": True, "detail": f"Saved the variable {saved['name']}", "variable": saved})
            known = {d["name"]: d for d in store.variable_defs(self.storage, guild.id)}
            in_use = {v["name"] for v in store.list_variables(self.storage, guild.id)}
            if name not in known and name not in in_use:
                raise self.Error(404, "That variable doesn't exist.")
            if action == "delete":
                store.delete_variable(self.storage, guild.id, name)
                return web.json_response({"ok": True, "detail": f"Deleted the variable {name}"})
            if action == "reset":
                store.reset_variable(self.storage, guild.id, name)
                return web.json_response({"ok": True, "detail": f"Reset {name} to its starting value"})
            if action == "set":
                definition = known.get(name)
                if definition is not None and definition["scope"] != "server":
                    raise self.Error(400, "Only a global variable has one value to set here.")
                from utils.automations.engine import _typed

                store.set_value(self.storage, guild.id, None, name, _typed(str(body.get("value", ""))[:200], definition and definition["kind"]))
                return web.json_response({"ok": True, "detail": f"Set {name}"})
        except store.AutomationError as exc:
            raise self.Error(400, str(exc), field="variable") from None
        raise self.Error(400, "Unknown action.")

    async def _module_dryrun(self, guild: Any, member: Any, key: str, body: dict[str, Any]) -> dict[str, Any]:
        """The whole module on a sample event (owner, B-01): each event's tree in order, its gate asked, what
        the module would do, and its After spots run with dry=True, so nothing is posted, given or taken.
        The rules are the page's (spot id -> rule or None), saved or not."""
        from cogs.automations import DiscordExecutor, sample_event  # loaded by then, like the automations dry run

        spec = builtins.BUILTINS[key]
        sent = body.get("rules") if isinstance(body.get("rules"), dict) else {}
        channel_raw = str(body.get("channel_id", ""))
        channel = guild.get_channel(int(channel_raw)) if is_digits(channel_raw) else None
        if channel is None:
            channel = next((c for c in getattr(guild, "text_channels", []) if c.permissions_for(member).view_channel), None)
        engine = Engine(self.storage, DiscordExecutor(self.bot))
        blocks = {b["id"]: b for b in spec["blocks"]}
        lanes = []
        for lane in module_graph.lanes(key):
            acts = True
            items = []
            for item in lane["chain"]:
                if item in blocks:
                    items.append({"kind": "block", "label": blocks[item]["label"], "acts": acts,
                                  "result": "The module would do this" if acts else "Skipped: the gate stood the module down"})
                    continue
                socket = spec["sockets"][item]
                raw = sent.get(item)
                entry = {"kind": socket["kind"], "spot": item, "label": socket["label"]}
                if not isinstance(raw, dict) or not [n for n in raw.get("nodes") or [] if isinstance(n, dict) and n.get("type") != "comment"]:
                    entry.update(empty=True, result="Nothing here" if socket["kind"] == "after" else "No conditions: the module acts")
                    items.append(entry)
                    continue
                if socket["kind"] == "after" and not acts:
                    entry.update(skipped=True, result="Skipped: the gate stood the module down")
                    items.append(entry)
                    continue
                try:
                    rule = model.validate_rule(raw)
                except model.RuleError as exc:
                    entry.update(error=str(exc), result=f"Can't run: {exc}")
                    items.append(entry)
                    continue
                automation = {"id": 0, "guild_id": guild.id, "name": builtins.addon_name(key, item), "updated_by": member.id, "rule": rule}
                event = sample_event(automation, guild, member, channel, self.storage)
                for provided in socket["provides"]:  # what only the module fills in, with sample values
                    for name, _, sample in variables.CATALOG.get(provided, []):
                        event.values.setdefault(name, sample)
                result = await engine.run(automation, event, dry=True) or {}
                if socket["kind"] == "gate":
                    passed = result.get("status") != "skipped"
                    acts = passed if socket.get("mode", "only_if") == "only_if" else not passed
                    entry.update(acts=acts, result="The module would act" if acts else "The module would stand down")
                else:
                    entry.update(result="Would run" if result.get("status") != "skipped" else "Its Only if said no")
                entry["run"] = result
                items.append(entry)
            lanes.append({"id": lane["id"], "label": lane["label"], "acts": acts, "items": items})
        return {"ok": True, "module": spec["name"], "lanes": lanes}

    def _rule_or_error(self, raw: Any) -> dict[str, Any]:
        try:
            return model.validate_rule(raw)
        except model.RuleError as exc:
            raise self.Error(400, str(exc), field=exc.where) from None

    @staticmethod
    async def _tell_risky_save(guild: Any, member: Any, saved: dict[str, Any], rule: dict[str, Any], before: dict[str, Any] | None) -> None:
        """Post in the log channel when an automation with risky blocks (the ones that ask for a
        confirmation tick) is published, or its risks or its saver change, so staff see it even
        if someone else built it (hardening, 2026-12-08)."""
        risks = model.dangers(rule)
        if not risks:
            return
        # a row that was never published (saved as a draft first, the editor's usual order) counts as new (audit 5, F-209)
        if before is not None and not before.get("published"):
            before = None
        if before is not None and model.dangers(before.get("rule") or {}) == risks and int(before.get("updated_by") or 0) == member.id:
            return
        channel = access._log_channel(guild)
        if channel is None:
            return
        embed = discord.Embed(title="Automation with risky blocks published", color=discord.Color.orange(),
                              description=f"**{discord.utils.escape_markdown(saved['name'])}**, published by {member.mention}. It runs with their permissions.\n"
                                          + "\n".join(f"• {risk}" for risk in risks))
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, AttributeError):
            pass  # the log channel is gone or closed to the bot: the save still stands

    async def h_automations_action(self, request: web.Request) -> web.Response:
        guild = self._guild(request)
        body = await self._json(request)
        member = self._builder(guild, self._user_id(request, str(body.get("user_id", ""))))
        action = str(body.get("action", ""))
        raw_id = str(body.get("id", ""))
        automation_id = int(raw_id) if is_digits(raw_id) else None
        if action in ("save", "draft") and store.socket_for(body.get("rule")):
            # a module's spot is saved only through its module's editor, which checks Modules access and versions (audit 4 F-182)
            raise self.Error(400, "A module's spot is changed in that module's editor, not here.")
        if action == "save":
            rule = self._rule_or_error(body.get("rule"))
            problems = access.editor_problems(guild, member, rule, self.storage)
            if problems:
                raise self.Error(403, problems[0])
            looping = loops.problems(store.list_for_guild(self.storage, guild.id), automation_id, rule)
            if looping:
                raise self.Error(400, looping[0]["message"])
            unconfirmed = [warning for warning in model.dangers(rule) if not body.get("confirmed")]
            if unconfirmed:
                raise self.Error(409, f"Confirm this first: {unconfirmed[0]}", field="confirm")
            # the server's first published automation (a draft or not) sets the module up (audit 3 UX-59)
            # (module customizations aren't automations, so they don't count: audit 4 UX-81)
            first = not any(entry["published"] and not entry["builtin"] for entry in store.list_for_guild(self.storage, guild.id))
            before = store.get(self.storage, guild.id, automation_id) if automation_id else None
            try:
                saved = store.save(self.storage, guild.id, body.get("name"), rule, member.id, automation_id,
                                   # Publish makes it run: it switches the automation on (audit 3 UX-59)
                                   enabled=True if body.get("enabled") is None else bool(body.get("enabled")),
                                   expected_updated_at=str(body["updated_at"]) if automation_id and body.get("updated_at") else None)
            except store.AutomationConflict as exc:  # someone else saved it meanwhile (audit F-109)
                raise self.Error(409, str(exc)) from None
            except store.AutomationError as exc:
                raise self.Error(400, str(exc), field="name") from None
            if first and not get_guild_settings(self.storage, guild.id).get("automations_enabled"):
                update_guild_settings(self.storage, guild.id, {"automations_enabled": True})  # building the first one is setting the module up
            await self._tell_risky_save(guild, member, saved, rule, before)
            return web.json_response({"ok": True, "detail": f"{'Published' if before else 'Created'} the automation {saved['name']}", "id": saved["id"],
                                      "version": saved["version"],
                                      "warnings": access.bot_warnings(guild, rule) + model.private_reply_notes(rule), "before": before})
        if action == "draft":
            # Saving unfinished work: nothing that runs changes, so only building rights are needed (checked above).
            try:
                saved = store.save_draft(self.storage, guild.id, body.get("name"), body.get("rule"), member.id, automation_id,
                                         expected_version=str(body["version"]) if automation_id and body.get("version") else None)
            except store.AutomationConflict as exc:
                raise self.Error(409, str(exc)) from None
            except model.RuleError as exc:
                raise self.Error(400, str(exc), field=exc.where) from None
            except store.AutomationError as exc:
                raise self.Error(400, str(exc), field="name") from None
            current = saved["draft"] or saved["rule"]
            problems = (graph.check(current)[1] + access.bot_problems(guild, current)
                        + loops.problems(store.list_for_guild(self.storage, guild.id), saved["id"], current))
            return web.json_response({"ok": True, "detail": f"Saved a draft of {saved['name']}", "id": saved["id"], "version": saved["version"],
                                      "problems": problems, "published": saved["published"]})
        if action == "dryrun":
            rule = self._rule_or_error(body.get("rule"))
            from cogs.automations import DiscordExecutor, sample_event  # the cog module is loaded by then; imported here to keep the import order free

            channel_raw = str(body.get("channel_id", ""))
            channel = guild.get_channel(int(channel_raw)) if is_digits(channel_raw) else None
            if channel is None:
                channel = next((c for c in getattr(guild, "text_channels", []) if c.permissions_for(member).view_channel), None)
            automation = {"id": 0, "guild_id": guild.id, "name": str(body.get("name") or "Draft"), "updated_by": member.id, "rule": rule}
            event = sample_event(automation, guild, member, channel, self.storage)
            sample = str(body.get("sample_text", ""))[:2000]
            if sample and "message" in model.provides(rule["trigger"]["type"]):
                event.facts["content"] = sample
                event.values["message.content"] = sample
            result = await Engine(self.storage, DiscordExecutor(self.bot)).run(automation, event, dry=True, skip_conditions=bool(body.get("skip_conditions")))
            problems = access.editor_problems(guild, member, rule, self.storage)
            return web.json_response({"ok": True, "result": result, "problems": problems,
                                      "warnings": access.bot_warnings(guild, rule) + model.private_reply_notes(rule),
                                      "dangers": model.dangers(rule), "summary": model.summary(rule, self._names(guild))})
        if automation_id is None:
            raise self.Error(400, "Choose an automation.")
        entry = store.get(self.storage, guild.id, automation_id)
        if entry is None:
            raise self.Error(404, "That automation no longer exists.")
        if action == "discard_draft":
            try:
                version = body.get("version") or body.get("updated_at")
                store.discard_draft(self.storage, guild.id, automation_id, expected_version=str(version) if version else None)
            except store.AutomationError as exc:
                raise self.Error(409, str(exc)) from None
            return web.json_response({"ok": True, "detail": f"Went back to the published version of {entry['name']}"})
        if action == "toggle":
            turn_on = bool(body.get("enabled", not entry["active"]))
            if turn_on:
                # whoever switches it on must be able to do its steps themselves too (audit F-85)
                problem = access.runtime_problem(self.storage, guild, entry) or next(iter(access.editor_problems(guild, member, entry["rule"], self.storage)), None)
                if problem:
                    raise self.Error(409, problem)
            try:
                store.set_enabled(self.storage, guild.id, automation_id, turn_on)
            except store.AutomationError as exc:
                raise self.Error(409, str(exc)) from None
            return web.json_response({"ok": True, "detail": f"Switched {entry['name']} {'on' if turn_on else 'off'}"})
        if action == "post_button":
            if entry["rule"]["trigger"]["type"] != "button_pressed":
                raise self.Error(400, "That automation doesn't start with a button.")
            channel_raw = str(body.get("channel_id", ""))
            channel = guild.get_channel(int(channel_raw)) if is_digits(channel_raw) else None
            if channel is None or not hasattr(channel, "send"):
                raise self.Error(400, "Choose a channel.", field="channel")
            from cogs.automations import post_button
            from utils.automations.engine import StepError

            try:
                await post_button(entry, guild, channel, member, self.storage)
            except StepError as exc:
                raise self.Error(409, str(exc)) from None
            return web.json_response({"ok": True, "detail": f"Posted the button for {entry['name']} in #{channel.name}"})
        if action == "delete":
            store.delete(self.storage, guild.id, automation_id)
            return web.json_response({"ok": True, "detail": f"Deleted the automation {entry['name']}", "before": entry})
        raise self.Error(400, "Unknown action.")
