"""Save a running bot's music sessions from its web player data, so the bot
picks them up after a restart even if the running code can't save them itself
(utils/music_resume.py takes this shape too). Run it right before the restart:

    .venv/bin/python scripts/carry_music_over.py [--panel-env ../neogigabot-panel/.env]

It reads BRIDGE_URL and BRIDGE_TOKEN from the panel's .env and writes
storage/music_resume.json in the current checkout.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path


def read_env(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--panel-env", default=str(Path.cwd().parent / "neogigabot-panel" / ".env"))
    args = parser.parse_args()
    env = read_env(Path(args.panel_env))
    request = urllib.request.Request(env["BRIDGE_URL"].rstrip("/") + "/v1/music", headers={"Authorization": f"Bearer {env['BRIDGE_TOKEN']}"})
    with urllib.request.urlopen(request, timeout=10) as response:
        sessions = json.load(response).get("sessions", [])
    sessions = [s for s in sessions if s.get("current") or s.get("queue")]
    target = Path("storage") / "music_resume.json"
    target.write_text(json.dumps({"saved_at": time.time(), "sessions": sessions}), encoding="utf-8")
    for s in sessions:
        print(f"saved: {s['guild_name']} / {s['channel']}: {(s.get('current') or {}).get('title')} at {s.get('position')}s, {s.get('queue_length', 0)} queued")
    print(f"{len(sessions)} session(s) saved to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
