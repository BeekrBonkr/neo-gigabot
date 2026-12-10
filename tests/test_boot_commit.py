"""The commit a process started from (utils/boot_commit.py), shown on the owner panel's Operations page."""

from __future__ import annotations

import subprocess

from utils import boot_commit


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_github_remotes_become_web_links():
    assert boot_commit.web_url("git@github.com:Owner/neo-gigabot.git") == "https://github.com/Owner/neo-gigabot"
    assert boot_commit.web_url("https://github.com/Owner/neo-gigabotPanel.git") == "https://github.com/Owner/neo-gigabotPanel"
    assert boot_commit.web_url("ssh://git@github.com/Owner/repo") == "https://github.com/Owner/repo"
    assert boot_commit.web_url("git@gitlab.com:Owner/repo.git") is None and boot_commit.web_url(None) is None


def test_reads_the_checked_out_commit(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "remote", "add", "origin", "git@github.com:Owner/repo.git")
    (tmp_path / "a.txt").write_text("one")
    _git(tmp_path, "add", "a.txt")
    _git(tmp_path, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "First change")
    found = boot_commit.read(tmp_path)
    assert len(found["sha"]) == 40 and found["subject"] == "First change"
    assert found["url"] == "https://github.com/Owner/repo/commit/" + found["sha"]
    assert found["pushed"] is False and found["dirty"] is False
    (tmp_path / "a.txt").write_text("two")
    assert boot_commit.read(tmp_path)["dirty"] is True


def test_no_checkout_means_no_commit(tmp_path):
    assert boot_commit.read(tmp_path / "missing") is None
