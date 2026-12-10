"""/why and /debug: what is blocked in a server, and why, in plain words.

/why member, /why role and /why bot trace Discord's permission order
(utils/why.py) and name the one setting that decides it, with the smallest
fix. /why command walks the bot's own gate for a command. /debug runs the
health scan (utils/health_checks.py) for one module or all of them, the same
checks the dashboard's Server health page shows.
"""

from __future__ import annotations

import logging
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from utils import health, health_checks, why, why_rules
from utils.settings import get_guild_settings
from utils.website import site_button

LOGGER = logging.getLogger(__name__)

Channel = discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.ForumChannel | discord.Thread

ACTION_CHOICES = [app_commands.Choice(name=why.ACTION_TITLES[key], value=key) for key in why.ACTIONS]
LEVEL_WORDS = {"broken": "Broken", "warning": "Warning", "tip": "Tip"}
MAX_FINDINGS_SHOWN = 6


def _lower_first(text: str) -> str:
    return text[:1].lower() + text[1:]


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _join(names: list[str]) -> str:
    names = list(dict.fromkeys(names))
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def steps_lines(trace: why.Trace, permission: str) -> list[str]:
    """Each step of the trace, for one permission, numbered."""
    flag, perm = why.bit(permission), why.label(permission)
    lines: list[str] = []
    for step in trace.steps:
        if step.kind == "owner":
            lines.append("Server owner: everything allowed.")
        elif step.kind == "base":
            givers = [name for name, allow, _ in step.parts if allow & flag]
            lines.append(f"Server roles: {perm} from {_join(givers)}." if givers else f"Server roles: no role gives {perm}.")
        elif step.kind == "admin":
            lines.append("Administrator: everything allowed, channel overrides skipped.")
        elif step.kind in ("everyone", "roles", "member"):
            allows = [name for name, allow, _ in step.parts if allow & flag]
            denies = [name for name, _, deny in step.parts if deny & flag]
            what = []
            if denies:
                what.append(f"denied for {_join(denies)}")
            if allows:
                what.append(f"allowed for {_join(allows)}")
            lines.append(f"{step.title}: {', then '.join(what) if what else 'no change'}.")
        elif step.kind == "timeout":
            lines.append("Timed out: only View Channel and Read Message History stay.")
        elif step.kind == "implicit" and step.before & flag and not step.after & flag:
            lines.append(f"Channel rules: {perm} taken away (it needs View Channel, Send Messages or Connect first).")
    lines.append(f"Result: {perm} {'allowed' if trace.allows(permission) else 'not allowed'}.")
    return [f"{index}. {line}" for index, line in enumerate(lines, 1)]


def root_blocked(trace: why.Trace, actions: tuple[str, ...]) -> list[str]:
    """Blocked actions, leaving out what only fails because of another: no
    View Channel hides the rest; no Send Messages takes embeds, files and mentions."""
    blocked = [a for a in actions if not trace.allows(why.permission_for(a, trace.channel))]
    if "view" in blocked:
        return ["view"]
    if "send" in blocked or "connect" in blocked:
        dependent = {"attach", "embed", "mention"} if "send" in blocked else {"speak", "stream"}
        return [a for a in blocked if a not in dependent]
    return blocked


class Why(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    why_group = app_commands.Group(
        name="why", description="Find out why someone, a role or the bot can't do something.", guild_only=True,
        default_permissions=discord.Permissions(manage_roles=True),
    )

    # ---------- replies ----------

    def _health_button(self, guild_id: int) -> discord.ui.View | None:
        button = site_button(self.bot, "Server health", f"/app/{guild_id}/health")
        if button is None:
            return None
        view = discord.ui.View()
        view.add_item(button)
        return view

    async def _reply(self, interaction: discord.Interaction, embed: discord.Embed, *, health_link: bool = False) -> None:
        kwargs: dict[str, Any] = {}
        view = self._health_button(interaction.guild.id) if health_link else None
        if view is not None:
            kwargs["view"] = view
        await self.bot.embeds.respond(interaction, embed=embed, ephemeral=True, **kwargs)

    def _trace_embed(self, trace: why.Trace, action: str | None, extra: list[str] | None = None) -> discord.Embed:
        e = self.bot.embeds
        name, where = trace.subject, trace.channel_name
        can, cant = ("can", "can't")
        actions = (action,) if action else why.everyday_actions(trace.channel)
        blocked = root_blocked(trace, actions)
        description: list[str] = []
        if action:
            permission = why.permission_for(action, trace.channel)
            reason = trace.reason(permission)
            doing = _lower_first(why.ACTION_TITLES[action])
            if not blocked:
                title, color = f"{name} {can} {doing} in {where}", e.success_color
                description.append(f"**Why:** {reason.sentence}")
            else:
                title, color = f"{name} {cant} {doing} in {where}", e.warning_color
                description += self._why_and_fix(trace, permission)
            focus = permission
        elif not blocked:
            title, color = f"{name} {can} do everything here", e.success_color
            checked = ", ".join(_lower_first(why.ACTION_TITLES[a]) for a in actions)
            description.append(f"Checked in {where}: {checked}.")
            focus = why.permission_for("view", trace.channel)
            if trace.shortcut:
                description.append(f"**Why:** {trace.reason(focus).sentence}")
            else:
                focus = why.permission_for(actions[1] if len(actions) > 1 else actions[0], trace.channel)
        else:
            count = len(blocked)
            title = (f"{name} {cant} {_lower_first(why.ACTION_TITLES[blocked[0]])} in {where}" if count == 1
                     else f"{name} {cant} do {count} things in {where}")
            color = e.warning_color
            for index, act in enumerate(blocked):
                permission = why.permission_for(act, trace.channel)
                if count > 1:
                    description.append(f"**{why.ACTION_TITLES[act]}**")
                description += self._why_and_fix(trace, permission)
                if index < count - 1:
                    description.append("")
            focus = why.permission_for(blocked[0], trace.channel)
        fields = [e.field("Steps", _clip("\n".join(steps_lines(trace, focus)), 1024))]
        if extra:
            fields.append(e.field("Neogigabot", _clip("\n".join(f"- {line}" for line in extra), 1024)))
        return e.create(title=_clip(title, 256), description=_clip("\n".join(description), 4000), color=color, fields=fields)

    def _why_and_fix(self, trace: why.Trace, permission: str) -> list[str]:
        reason = trace.reason(permission)
        lines = [f"**Why:** {reason.sentence}"]
        if why.looks_deliberate(trace, reason):
            lines.append("**Fix:** this looks deliberate (a timeout or a mute role), so I'm not suggesting one.")
        else:
            fix = why.fix_for(trace, permission)
            if fix:
                lines.append(f"**Fix:** {fix}")
        return lines

    async def _channel(self, interaction: discord.Interaction, channel: Any) -> Any:
        target = channel or interaction.channel
        if target is None or getattr(target, "guild", None) is None:
            await self.bot.embeds.error_interaction(interaction, "No Channel", "Pick a channel in this server to check.", ephemeral=True)
            return None
        return target

    # ---------- /why member ----------

    @why_group.command(name="member", description="Why a member can or can't do something in a channel.")
    @app_commands.describe(
        member="The member to check.",
        channel="The channel to check. Leave it empty for this one.",
        action="One thing to check, such as sending messages. Leave it empty to check everything.",
    )
    @app_commands.choices(action=ACTION_CHOICES)
    @app_commands.checks.has_permissions(manage_roles=True)
    async def member(self, interaction: discord.Interaction, member: discord.Member, channel: Channel | None = None,
                     action: str | None = None) -> None:
        target = await self._channel(interaction, channel)
        if target is None:
            return
        if action and action not in why.actions_for(target):
            action = None  # a voice-only action in a text channel, or the other way: check everything instead
        try:
            trace = why.explain(target, member)
        except ValueError:
            await self.bot.embeds.error_interaction(interaction, "Can't Check That", "I can't see that thread's parent channel.", ephemeral=True)
            return
        try:
            extra = why_rules.rules(self.bot.storage_path, interaction.guild, member, target)
        except Exception:  # noqa: BLE001 - the Discord answer still stands without the bot's own rules
            LOGGER.exception("why: reading the bot's own rules failed in guild %s", interaction.guild.id)
            extra = []
        await self._reply(interaction, self._trace_embed(trace, action, extra))

    # ---------- /why role ----------

    @why_group.command(name="role", description="What a role on its own can and can't do in a channel.")
    @app_commands.describe(
        role="The role to check.",
        channel="The channel to check. Leave it empty for this one.",
        action="One thing to check. Leave it empty to check everything.",
    )
    @app_commands.choices(action=ACTION_CHOICES)
    @app_commands.checks.has_permissions(manage_roles=True)
    async def role(self, interaction: discord.Interaction, role: discord.Role, channel: Channel | None = None,
                   action: str | None = None) -> None:
        target = await self._channel(interaction, channel)
        if target is None:
            return
        try:
            trace = why.explain(target, role)
        except ValueError:
            await self.bot.embeds.error_interaction(interaction, "Can't Check That", "I can't see that thread's parent channel.", ephemeral=True)
            return
        embed = self._trace_embed(trace, action if action in why.actions_for(target) else None)
        embed.set_footer(text="A role on its own: members also get @everyone and their other roles.")
        await self._reply(interaction, embed)

    # ---------- /why bot ----------

    @why_group.command(name="bot", description="Why I can't work in a channel, or can't give a role.")
    @app_commands.describe(channel="A channel I should work in.", role="A role I should be able to give.")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def bot_(self, interaction: discord.Interaction, channel: Channel | None = None, role: discord.Role | None = None) -> None:
        guild, e = interaction.guild, self.bot.embeds
        me = guild.me
        if channel is None and role is None:
            await e.error_interaction(interaction, "Pick Something", "Pick a channel or a role for me to check. For a full check of every module, use `/debug`.", ephemeral=True)
            return
        if role is not None:
            problem = why.role_problem(role, me)
            users = self._role_users(guild, role)
            used = f"\n\n**Used by:** {', '.join(users)}." if users else ""
            if problem is None:
                embed = e.create(title=_clip(f"I can give @{role.name}", 256), color=e.success_color,
                                 description=f"**Why:** @{role.name} is below my highest role (@{me.top_role.name}) and I have **Manage Roles**.{used}")
            else:
                fix = why.role_fix(role, me)
                embed = e.create(title=_clip(f"I can't give @{role.name}", 256), color=e.warning_color,
                                 description=f"**Why:** {problem}" + (f"\n**Fix:** {fix}" if fix else "") + used)
            if channel is None:
                await self._reply(interaction, embed)
                return
            await self._reply(interaction, embed)  # the channel answer follows as a second message
        trace = why.explain(channel, me, me=True)
        embed = self._trace_embed(trace, None)
        findings, _ = health_checks.scan(guild, self.bot.storage_path)
        here = [f for f in findings if f["target_id"] == channel.id]
        if here:
            embed.add_field(name="Modules here", value=_clip("\n".join(f"- **{f['title']}**: {f['detail']}" for f in here[:4]), 1024), inline=False)
        if role is not None:
            await interaction.followup.send(embed=embed, ephemeral=True)
            return
        await self._reply(interaction, embed, health_link=bool(here))

    def _role_users(self, guild: discord.Guild, role: discord.Role) -> list[str]:
        users: list[str] = []
        settings = get_guild_settings(self.bot.storage_path, guild.id)
        if str(settings.get("verify_role_id") or "") == str(role.id):
            users.append("Verification")
        try:
            from utils import reactionroles, rolemenus

            if any(int(r["role_id"]) == role.id for r in reactionroles.list_for_guild(self.bot.storage_path, guild.id)):
                users.append("Reaction roles")
            if any(role.id in menu["role_ids"] for menu in rolemenus.list_menus(self.bot.storage_path, guild.id)):
                users.append("Role menus")
        except Exception:  # noqa: BLE001
            pass
        return users

    # ---------- /why command ----------

    def _commands(self) -> dict[str, app_commands.Command]:
        return {command.qualified_name: command for command in self.bot.tree.walk_commands()
                if isinstance(command, app_commands.Command) and command.qualified_name.split(" ", 1)[0] != "owner"}

    async def _command_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        text = current.lower().lstrip("/")
        names = sorted(name for name in self._commands() if text in name)
        return [app_commands.Choice(name=f"/{name}", value=name) for name in names[:25]]

    @why_group.command(name="command", description="Why a member can or can't use one of my commands.")
    @app_commands.describe(command="The command, such as play or warn.", member="The member to check. Leave it empty for yourself.")
    @app_commands.autocomplete(command=_command_autocomplete)
    @app_commands.checks.has_permissions(manage_roles=True)
    async def command(self, interaction: discord.Interaction, command: str, member: discord.Member | None = None) -> None:
        e = self.bot.embeds
        found = self._commands().get(command.lower().lstrip("/").strip())
        if found is None:
            await e.error_interaction(interaction, "Unknown Command", f"I don't have a `/{command.lstrip('/')}` command.", ephemeral=True)
            return
        who = member or interaction.user
        await interaction.response.defer(ephemeral=True)
        steps = why_rules.command_steps(self.bot.storage_path, interaction.guild, who, found)
        discord_line, discord_ok = await self._integrations(interaction.guild, who, found)
        steps.append((discord_ok, discord_line))
        blocked = [line for ok, line in steps if not ok]
        name = getattr(who, "display_name", who.name)
        if blocked:
            embed = e.create(title=_clip(f"{name} can't use /{found.qualified_name}", 256), color=e.warning_color,
                             description="**Why:** " + blocked[0])
        else:
            embed = e.create(title=_clip(f"{name} can use /{found.qualified_name}", 256), color=e.success_color,
                             description="Nothing in my settings or Discord's stops them.")
        embed.add_field(name="Steps", value=_clip("\n".join(f"{i}. {line}" for i, (_, line) in enumerate(steps, 1)), 1024), inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def _integrations(self, guild: discord.Guild, member: discord.Member, command: app_commands.Command) -> tuple[str, bool]:
        """Discord's Integrations overrides for the command, read on demand (one API call)."""
        root = command.root_parent or command
        perms = member.guild_permissions
        defaults = getattr(root, "default_permissions", None)
        missing_default = bool(defaults) and not perms.administrator and guild.owner_id != member.id and (perms.value & defaults.value) != defaults.value
        try:
            remote = next((c for c in await self.bot.tree.fetch_commands() if c.name == root.name), None)
            overrides = (await remote.fetch_permissions(guild)).permissions if remote is not None else []
        except discord.NotFound:
            overrides = []
        except Exception:  # noqa: BLE001 - an API hiccup: say so rather than guess
            return "Discord's Integrations settings: I couldn't read them right now.", True
        member_ids = {member.id}
        role_ids = {r.id for r in member.roles}
        for entry in overrides:
            if getattr(entry, "id", None) in member_ids and entry.type == discord.AppCommandPermissionType.user:
                return f"Server Settings > Integrations {'allows' if entry.permission else 'blocks'} /{root.name} for them by name.", bool(entry.permission)
        role_entries = [entry for entry in overrides if entry.type == discord.AppCommandPermissionType.role and entry.id in role_ids and entry.id != guild.id]
        if role_entries:
            if any(entry.permission for entry in role_entries):
                return f"Server Settings > Integrations allows /{root.name} for one of their roles.", True
            return f"Server Settings > Integrations blocks /{root.name} for their roles.", False
        everyone = next((entry for entry in overrides if entry.type == discord.AppCommandPermissionType.role and entry.id == guild.id), None)
        if everyone is not None:
            return f"Server Settings > Integrations {'allows' if everyone.permission else 'blocks'} /{root.name} for @everyone.", bool(everyone.permission)
        if missing_default:
            needed = [p for p, on in defaults if on]
            return (f"Discord hides /{root.name} from members without {', '.join('**' + why.label(p) + '**' for p in needed)} "
                    "unless Server Settings > Integrations allows them.", False)
        return "Discord's Integrations settings: nothing stops them.", True

    # ---------- /debug ----------

    @app_commands.command(name="debug", description="Check a module's setup and my permissions for it.")
    @app_commands.describe(module="The module to check. Leave it empty to check every module that is on.")
    @app_commands.choices(module=[app_commands.Choice(name=health_checks.module_name(m), value=m)
                                  for m in [*health_checks.checkable(), health_checks.SERVER]])
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def debug(self, interaction: discord.Interaction, module: str | None = None) -> None:
        guild, e = interaction.guild, self.bot.embeds
        storage = self.bot.storage_path
        settings = get_guild_settings(storage, guild.id)
        if module:
            on = health_checks.is_on(settings, module)
            findings = health_checks.run_module(guild, module, settings, storage) if on else []
            if on:
                health.replace_scan(storage, guild.id, findings, modules=[module])
            name = health_checks.module_name(module)
            if not on:
                embed = e.create(title=_clip(f"{name} is turned off", 256), color=e.info_color,
                                 description=f"**{name}** is turned off in this server, so there's nothing to check. Turn it on in `/settings` or on the dashboard.")
                await self._reply(interaction, embed)
                return
            problems = [p for p in health.open_problems(storage, guild.id) if p["module"] == module]
            await self._reply(interaction, self._debug_embed(problems, name), health_link=bool(problems))
            return
        findings, covered = health_checks.scan(guild, storage)
        health.replace_scan(storage, guild.id, findings, modules=covered)
        problems = health.open_problems(storage, guild.id)
        await self._reply(interaction, self._debug_embed(problems, None), health_link=True)

    def _debug_embed(self, problems: list[dict[str, Any]], name: str | None) -> discord.Embed:
        e = self.bot.embeds
        if not problems:
            title = f"{name} looks fine" if name else "Everything checks out"
            return e.create(title=title, color=e.success_color,
                            description="I checked its setup and my permissions for it." if name else "I checked every module that is on, and my permissions for each.")
        broken = sum(1 for p in problems if p["level"] == "broken")
        count = len(problems)
        what = f"{count} problem{'s' if count != 1 else ''}"
        title = f"{name}: {what}" if name else f"{what} found"
        color = e.error_color if broken else e.warning_color
        lines: list[str] = []
        for problem in problems[:MAX_FINDINGS_SHOWN]:
            seen = f" (happened {problem['count']} times)" if problem["source"] == "recorded" and int(problem["count"]) > 1 else ""
            lines.append(f"**{LEVEL_WORDS.get(problem['level'], problem['level'])}: {problem['title']}**{seen}")
            lines.append(problem["detail"])
            if problem.get("fix"):
                lines.append(f"**Fix:** {problem['fix']}")
            lines.append("")
        if count > MAX_FINDINGS_SHOWN:
            lines.append(f"And {count - MAX_FINDINGS_SHOWN} more on the dashboard's Server health page.")
        return e.create(title=_clip(title, 256), description=_clip("\n".join(lines).strip(), 4000), color=color)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Why(bot))
