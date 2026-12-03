#!/usr/bin/env python3
"""Pick the yt-dlp release update_ytdlp.sh may install: the newest final
release whose files have all been on PyPI for at least MIN_AGE_DAYS, so a bad
or hijacked release has time to be noticed and pulled before the bot runs it.

Usage: ytdlp_pick_release.py [min_age_days]
Prints the version, or nothing when no release qualifies. Reads PyPI's JSON
API (https://pypi.org/pypi/yt-dlp/json) with the standard library only."""

from __future__ import annotations

import json
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    from packaging.version import InvalidVersion, Version
except ImportError:  # pip always carries a copy
    from pip._vendor.packaging.version import InvalidVersion, Version

PYPI_URL = "https://pypi.org/pypi/yt-dlp/json"
MIN_AGE_DAYS = 3


def _uploaded(file: dict) -> datetime | None:
    stamp = file.get("upload_time_iso_8601") or file.get("upload_time")
    if not stamp:
        return None
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def pick_release(releases: dict[str, list[dict]], now: datetime, min_age_days: float = MIN_AGE_DAYS) -> str | None:
    """The newest version in PyPI's `releases` map that is a final release,
    has a wheel, is not yanked, and whose newest file is at least
    `min_age_days` old at `now`."""
    cutoff = now - timedelta(days=min_age_days)
    best: Version | None = None
    for raw, files in releases.items():
        try:
            version = Version(raw)
        except InvalidVersion:
            continue
        if version.is_prerelease or version.is_devrelease or not files:
            continue
        if any(file.get("yanked") for file in files):
            continue
        if not any(file.get("packagetype") == "bdist_wheel" for file in files):
            continue  # the script installs wheels only
        stamps = [_uploaded(file) for file in files]
        if any(stamp is None for stamp in stamps) or max(stamps) > cutoff:
            continue
        if best is None or version > best:
            best = version
    return str(best) if best is not None else None


def main(argv: list[str]) -> int:
    min_age = float(argv[1]) if len(argv) > 1 else MIN_AGE_DAYS
    request = urllib.request.Request(PYPI_URL, headers={"Accept": "application/json", "User-Agent": "ytdlp-update-check"})
    with urllib.request.urlopen(request, timeout=30) as response:
        data = json.load(response)
    chosen = pick_release(data.get("releases", {}), datetime.now(timezone.utc), min_age)
    if chosen:
        print(chosen)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
