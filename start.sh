#!/bin/bash
# Entrypoint used by neo-gigabot.service (and safe to run by hand for local
# testing). Resolves its own directory so it works regardless of cwd or how
# systemd invokes it, then execs the bot so the python process replaces this
# shell (PID 1 of the unit's cgroup stays the bot itself - systemd's
# Restart=on-failure and `systemctl stop` signal it directly instead of an
# intermediate shell).
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"

if [ ! -x ".venv/bin/python3" ]; then
    echo "error: .venv/bin/python3 not found. Set up the venv first:" >&2
    echo "  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
    exit 1
fi

REQUIRED_KEYS=(DISCORD_TOKEN OWNER_ID)

if [ ! -f ".env" ]; then
    echo "error: .env not found. Copy .env.example to .env and fill in ${REQUIRED_KEYS[*]}." >&2
    exit 1
fi

# Every required key must have a real value, from the environment or from .env
# (empty or still the "your_..." placeholder from .env.example does not count).
missing=()
for key in "${REQUIRED_KEYS[@]}"; do
    value="${!key:-}"
    if [ -z "$value" ]; then
        value="$(grep -E "^[[:space:]]*${key}[[:space:]]*=" .env | tail -n 1 | cut -d= -f2- | tr -d "\"' " || true)"
    fi
    case "$value" in
        "" | your_*) missing+=("$key") ;;
    esac
done
if [ "${#missing[@]}" -gt 0 ]; then
    echo "error: fill in ${missing[*]} in .env (see .env.example for what each one is)." >&2
    exit 1
fi

exec .venv/bin/python3 main.py
