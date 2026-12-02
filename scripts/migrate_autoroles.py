#!/usr/bin/env python3
"""Move every server's /autorole roles into an automation, and report counts.

Usage:
    python scripts/migrate_autoroles.py [--storage DIR] [--dry-run]

The bot does the same at startup (cogs/automations.py, on_ready); this runs
it by hand, e.g. against a copy of the storage first. It logs in with the
bot's token over Discord's REST API only (no gateway), so it can run while
the bot is up, to read each server's roles and owner. Safe to re-run: a
server already done is skipped. The old `autoroles` setting is never
changed. Restart the bot afterwards so it reloads its automations.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

import discord  # noqa: E402

from utils.automations import migrate_autoroles as mig  # noqa: E402
from utils.config import load_config  # noqa: E402


def counts(storage: Path) -> dict[str, int]:
    connection = sqlite3.connect(storage / "settings.db")
    rows = connection.execute("SELECT data FROM guild_settings").fetchall()
    tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    with_roles = sum(1 for (data,) in rows if json.loads(data).get("autoroles"))
    found = {
        "servers": len(rows),
        "servers_with_autoroles": with_roles,
        "autorole_ids": sum(len(json.loads(data).get("autoroles") or []) for (data,) in rows),
        "automations": connection.execute("SELECT COUNT(*) FROM automations").fetchone()[0] if "automations" in tables else 0,
        "migrated_automations": 0, "markers": 0,
    }
    columns = {r[1] for r in connection.execute("PRAGMA table_info(automations)")} if "automations" in tables else set()
    if "limit_exempt" in columns:
        found["migrated_automations"] = connection.execute("SELECT COUNT(*) FROM automations WHERE limit_exempt = 1").fetchone()[0]
    if "automation_migrations" in tables:
        found["markers"] = connection.execute("SELECT COUNT(*) FROM automation_migrations WHERE key = ?", (mig.KEY,)).fetchone()[0]
    connection.close()
    return found


async def run(storage: Path, dry_run: bool) -> list[dict]:
    config = load_config()
    client = discord.Client(intents=discord.Intents.none())
    await client.login(config.token)
    results = []
    try:
        connection = sqlite3.connect(storage / "settings.db")
        guild_ids = [int(r[0]) for r in connection.execute("SELECT guild_id FROM guild_settings")]
        connection.close()
        for guild_id in guild_ids:
            try:
                guild = await client.fetch_guild(guild_id)
                me = await guild.fetch_member(client.user.id)
            except discord.HTTPException as exc:
                print(f"  {guild_id}: skipped, the bot can't see this server ({exc.status})")
                continue
            result = mig.migrate_guild(storage, mig.snapshot(guild, me), dry_run=dry_run)
            if result is None:
                print(f"  {guild_id} ({guild.name}): nothing to do")
                continue
            results.append(result)
            print(f"  {guild_id} ({guild.name}): {result['outcome']}, keeps {result['kept']}, skips {result['skipped']}, "
                  f"already covered {result['already_covered']}, {'on' if result['enabled'] else 'off'}, created {result['created_ids']}")
    finally:
        await client.close()
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--storage", type=Path, default=PROJECT_ROOT / "storage", help="the bot's storage folder (holds settings.db)")
    parser.add_argument("--dry-run", action="store_true", help="show what would happen, write nothing")
    args = parser.parse_args()
    print("before:", counts(args.storage))
    asyncio.run(run(args.storage, args.dry_run))
    print("after: ", counts(args.storage))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
