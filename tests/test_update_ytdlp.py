"""scripts/update_ytdlp.sh and the release picker it uses (audit F-12): only
releases at least three days old, pinned, checked after upgrading, and rolled
back when the check fails. The script runs against a fake venv here."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from ytdlp_pick_release import pick_release  # noqa: E402

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


def files(days_ago: float, *, wheel: bool = True, yanked: bool = False) -> list[dict]:
    stamp = (NOW - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")
    kind = "bdist_wheel" if wheel else "sdist"
    return [{"packagetype": kind, "upload_time_iso_8601": stamp, "yanked": yanked}]


def test_the_newest_release_at_least_three_days_old_is_picked():
    releases = {
        "2026.11.1": files(30),
        "2026.11.23": files(10),
        "2026.12.1": files(2),  # too new
        "2026.12.2.dev0": files(5),  # not a final release
    }
    assert pick_release(releases, NOW, 3) == "2026.11.23"


def test_yanked_wheelless_and_empty_releases_are_skipped():
    releases = {"2026.11.1": files(30), "2026.11.20": files(9, yanked=True), "2026.11.21": files(8, wheel=False), "2026.11.22": []}
    assert pick_release(releases, NOW, 3) == "2026.11.1"
    assert pick_release({"2026.12.1": files(1)}, NOW, 3) is None


def _fake_tree(tmp_path: Path, *, installed: str, newest_old_enough: str, check_ok: bool | None = None, check_ok_for: str | None = None) -> Path:
    tree = tmp_path / "bot"
    (tree / "scripts").mkdir(parents=True)
    for name in ("update_ytdlp.sh", "ytdlp_pick_release.py"):
        shutil.copy(ROOT / "scripts" / name, tree / "scripts" / name)
    bin_dir = tree / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    (tree / "version").write_text(installed)
    (tree / "pip.log").write_text("")
    pip = bin_dir / "pip"
    pip.write_text(f"""#!/bin/bash
cd {tree}
echo "$@" >> pip.log
if [ "$1" = show ]; then echo "Name: yt-dlp"; echo "Version: $(cat version)"; exit 0; fi
for arg in "$@"; do case "$arg" in yt-dlp==*) echo "${{arg#yt-dlp==}}" > version ;; esac; done
""")
    good = check_ok_for if check_ok_for is not None else ("ANY" if check_ok else "NONE")
    python = bin_dir / "python"
    python.write_text(f"""#!/bin/bash
if [ "$1" = scripts/ytdlp_pick_release.py ]; then echo {newest_old_enough}; exit 0; fi
if [ "$1" = -m ]; then
    have=$(cat {tree}/version)
    if [ "{good}" = ANY ] || [ "{good}" = "$have" ]; then echo https://stream.example/audio; exit 0; fi
    exit 1
fi
exec {sys.executable} "$@"
""")
    for path in (pip, python):
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return tree


def _run(tree: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "YTDLP_CHANGED_MARKER": str(tree / "changed"), "BOT_SERVICE_SCOPE": "system"}
    return subprocess.run(["bash", str(tree / "scripts" / "update_ytdlp.sh"), *args], env=env, capture_output=True, text=True, timeout=60)


@pytest.mark.skipif(shutil.which("timeout") is None, reason="needs coreutils timeout")
def test_a_release_that_passes_the_check_is_installed_pinned(tmp_path):
    tree = _fake_tree(tmp_path, installed="2026.11.1", newest_old_enough="2026.11.23", check_ok=True)
    result = _run(tree)
    assert result.returncode == 0, result.stderr
    assert (tree / "version").read_text().strip() == "2026.11.23"
    assert "yt-dlp==2026.11.23" in (tree / "pip.log").read_text()
    assert "--upgrade" not in (tree / "pip.log").read_text()
    assert (tree / "changed").exists()  # the unit restarts the bot


@pytest.mark.skipif(shutil.which("timeout") is None, reason="needs coreutils timeout")
def test_a_release_that_fails_the_check_is_rolled_back_and_nothing_restarts(tmp_path):
    tree = _fake_tree(tmp_path, installed="2026.11.1", newest_old_enough="2026.11.23", check_ok_for="2026.11.1")
    result = _run(tree)
    assert result.returncode != 0
    assert "rolling back" in result.stderr
    assert (tree / "version").read_text().strip() == "2026.11.1"
    assert not (tree / "changed").exists()


def test_nothing_changes_when_already_current_or_on_a_dry_run(tmp_path):
    current = _fake_tree(tmp_path / "a", installed="2026.11.23", newest_old_enough="2026.11.23", check_ok=True)
    result = _run(current)
    assert result.returncode == 0 and "is current" in result.stdout
    assert not (current / "changed").exists()

    dry = _fake_tree(tmp_path / "b", installed="2026.11.1", newest_old_enough="2026.11.23", check_ok=True)
    result = _run(dry, "--dry-run")
    assert result.returncode == 0 and "would upgrade" in result.stdout
    assert (dry / "version").read_text().strip() == "2026.11.1" and not (dry / "changed").exists()
