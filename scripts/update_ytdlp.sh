#!/bin/bash
# Upgrade yt-dlp inside the bot's venv and restart the service only if the
# version actually changed. YouTube breaks stale yt-dlp releases every few
# weeks (symptom in the journal: ffmpeg "HTTP error 403 Forbidden" on every
# track), so this is meant to run from a systemd timer - see
# neo-gigabot-ytdlp-update.{service,timer}.
#
# Only a release that has been on PyPI for at least YTDLP_MIN_AGE_DAYS (3)
# is installed, pinned to that exact version, so a bad or hijacked release
# has time to be pulled first. After upgrading, a quick extraction check
# (YTDLP_CHECK_URL) has to give a stream URL; if it does not, the previous
# version is put back and the bot is not restarted.
#
# Safe to run by hand as the repo owner:  scripts/update_ytdlp.sh
# (then it upgrades but can only restart the service if you have sudo rights).
# scripts/update_ytdlp.sh --dry-run  says what it would install and changes nothing.
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")/.."

DRY_RUN=0
if [ "${1:-}" = "--dry-run" ]; then
    DRY_RUN=1
fi

PIP=.venv/bin/pip
PYTHON=.venv/bin/python
MIN_AGE_DAYS=${YTDLP_MIN_AGE_DAYS:-3}
# A short, long-lived public video; any URL yt-dlp should always handle works.
CHECK_URL=${YTDLP_CHECK_URL:-https://www.youtube.com/watch?v=jNQXAC9IVRw}
CHECK_TIMEOUT=${YTDLP_CHECK_TIMEOUT:-120}
# The live bot is a system unit. A test copy run as a systemd user unit sets
# BOT_SERVICE and BOT_SERVICE_SCOPE=user (see neo-gigabot-beta-ytdlp-update.service).
SERVICE=${BOT_SERVICE:-neo-gigabot}
SCOPE=${BOT_SERVICE_SCOPE:-system}
OWNER=$(stat -c %U .)

# When run as root (by hand) do the venv work as the repo owner so nothing
# in .venv ends up root-owned.
as_owner() {
    if [ "$(id -u)" -eq 0 ] && [ "$OWNER" != "root" ]; then
        runuser -u "$OWNER" -- "$@"
    else
        "$@"
    fi
}
run_pip() { as_owner "$PIP" "$@"; }

version() { run_pip show yt-dlp 2>/dev/null | awk '/^Version:/ {print $2}'; }

# Wheels only (no setup script is run), one exact version, no other dependencies: yt-dlp itself, then the
# yt-dlp-ejs version that release asks for. yt-dlp solves YouTube's JavaScript challenges with deno and the
# yt-dlp-ejs scripts, and each release supports exactly one yt-dlp-ejs version (without it, formats go missing).
install_version() {
    run_pip install --quiet --only-binary=:all: --no-deps "yt-dlp==$1"
    local ejs
    ejs=$(as_owner "$PYTHON" -c '
import importlib.metadata as m, re
for requirement in m.requires("yt-dlp") or []:
    found = re.match(r"yt-dlp-ejs\s*==\s*([^;\s]+)", requirement)
    if found:
        print(found.group(1))
        break
') || ejs=""
    if [ -n "$ejs" ]; then
        run_pip install --quiet --only-binary=:all: --no-deps "yt-dlp-ejs==$ejs" \
            || echo "could not install yt-dlp-ejs $ejs; YouTube may lose some formats" >&2
    fi
}

# yt-dlp has to find a playable stream for CHECK_URL, as the bot would.
extraction_works() {
    local url
    url=$(as_owner timeout "$CHECK_TIMEOUT" "$PYTHON" -m yt_dlp --quiet --no-warnings --no-playlist \
        -f bestaudio/best --get-url "$CHECK_URL" 2>/dev/null | head -n 1) || return 1
    case "$url" in
        https://*|http://*) return 0 ;;
        *) return 1 ;;
    esac
}

before=$(version)
target=$(as_owner "$PYTHON" scripts/ytdlp_pick_release.py "$MIN_AGE_DAYS") || {
    echo "could not read yt-dlp releases from PyPI; not changing anything" >&2
    exit 1
}
if [ -z "$target" ]; then
    echo "no yt-dlp release is at least $MIN_AGE_DAYS days old; not changing anything"
    exit 0
fi

newer=$(as_owner "$PYTHON" -c '
import sys
try:
    from packaging.version import Version
except ImportError:
    from pip._vendor.packaging.version import Version
print(1 if not sys.argv[1] or Version(sys.argv[2]) > Version(sys.argv[1]) else 0)
' "$before" "$target")
if [ "$newer" != "1" ]; then
    echo "yt-dlp ${before} is current (newest release at least $MIN_AGE_DAYS days old: $target); not restarting $SERVICE"
    exit 0
fi

if [ "$DRY_RUN" -eq 1 ]; then
    echo "dry run: would upgrade yt-dlp ${before:-none} -> $target, check $CHECK_URL, and restart $SERVICE if it works"
    exit 0
fi

install_version "$target"
after=$(version)
if [ "$after" != "$target" ]; then
    echo "yt-dlp $target did not install (have ${after:-none})" >&2
    [ -n "$before" ] && [ "$after" != "$before" ] && install_version "$before"
    exit 1
fi

if ! extraction_works; then
    echo "yt-dlp $target failed the extraction check on $CHECK_URL; rolling back to ${before:-none}" >&2
    if [ -n "$before" ]; then
        install_version "$before"
        echo "yt-dlp rolled back to $(version); not restarting $SERVICE" >&2
    else
        echo "there was no earlier version to roll back to" >&2
    fi
    exit 1
fi

echo "yt-dlp upgraded $before -> $after (extraction check passed)"
if [ "$SCOPE" = "user" ]; then
    if systemctl --user is-active --quiet "$SERVICE"; then
        systemctl --user restart "$SERVICE"
    fi
    exit 0
fi
# From the timer this runs as the bot's user, not root: leave a marker, and the
# unit's own ExecStartPost restarts the bot (only if it is running).
if [ -n "${YTDLP_CHANGED_MARKER:-}" ]; then
    touch "$YTDLP_CHANGED_MARKER"
    exit 0
fi
# Only restart when the service is actually running; a stopped bot stays stopped.
if systemctl is-active --quiet "$SERVICE"; then
    if [ "$(id -u)" -eq 0 ]; then
        systemctl restart "$SERVICE"
    else
        sudo -n systemctl restart "$SERVICE" || echo "could not restart $SERVICE (no sudo); restart it manually" >&2
    fi
fi
