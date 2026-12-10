"""The git commit this process started from, read once at startup, for the owner panel's Operations page.

The checkout keeps changing after a start (a promotion is a fast-forward of the working tree), so this is read
when the process starts and never again: it names the code that is actually running. `pushed` says whether a
remote branch already holds the commit, as far as the last fetch knows: an unpushed commit's GitHub page is a 404.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

GIT_TIMEOUT = 5


def _git(repo: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def web_url(remote: str | None) -> str | None:
    """https://github.com/owner/repo for a GitHub remote (SSH or HTTPS form), else None."""
    found = re.match(r"^(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?$", remote or "")
    return f"https://github.com/{found.group(1)}" if found else None


def read(repo: Path) -> dict[str, Any] | None:
    sha = _git(repo, "rev-parse", "HEAD")
    if not sha:
        return None  # not a git checkout, or no git
    base = web_url(_git(repo, "remote", "get-url", "origin"))
    return {
        "sha": sha,
        "subject": _git(repo, "log", "-1", "--format=%s") or "",
        "branch": _git(repo, "rev-parse", "--abbrev-ref", "HEAD") or "",
        "dirty": bool(_git(repo, "status", "--porcelain", "--untracked-files=no")),
        "pushed": bool(_git(repo, "branch", "-r", "--contains", sha)),
        "url": f"{base}/commit/{sha}" if base else None,
    }
