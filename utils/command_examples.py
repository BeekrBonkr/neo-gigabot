"""A typed example for every slash command people can run, for the website's
command list: "/ban user:@Spammer reason:Posting scam links".

The examples live in command_examples.json, one line per command (its full
name, as in command_dates.json). They are written by hand with realistic
values. A new command needs one; tests/test_command_examples.py fails until it
has one, and checks each example against the command's real options. The bot
owner's own commands and right-click menus have none."""

from __future__ import annotations

import functools
import json
from pathlib import Path

EXAMPLES_FILE = Path(__file__).with_name("command_examples.json")


@functools.lru_cache(maxsize=1)
def _examples() -> dict[str, str]:
    return json.loads(EXAMPLES_FILE.read_text(encoding="utf-8"))


def example(name: str) -> str | None:
    """How someone might type this command, or None if it has no example."""
    return _examples().get(name)
