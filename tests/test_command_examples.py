import asyncio
import json
import re

import discord
from discord import app_commands
from discord.ext import commands

import main
from utils import command_examples


def public_commands(tmp_path) -> dict[str, app_commands.Command]:
    async def load() -> dict[str, app_commands.Command]:
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none(), help_command=None)
        bot.project_root = main.Path(main.__file__).resolve().parent
        bot.storage_path = tmp_path
        for extension in main.COGS:
            await bot.load_extension(extension)
        found = {command.qualified_name: command for command in bot.tree.walk_commands()
                 if isinstance(command, app_commands.Command) and (command.root_parent or command).name != "owner"}
        for extension in main.COGS:  # stops the background loops the cogs started
            await bot.unload_extension(extension)
        return found

    return asyncio.run(load())


def options_in(example: str, name: str, known: list[str]) -> dict[str, str]:
    """The option:value pairs of an example, split on the command's own option names."""
    rest = example[len("/" + name):]
    if not rest:
        return {}
    marks = sorted((m.start(), m.group(1)) for m in re.finditer(r" (" + "|".join(map(re.escape, known)) + r"):", rest)) if known else []
    assert marks and marks[0][0] == 0, f"{example!r}: everything after the name must be option:value pairs"
    pairs = {}
    for (at, option), (end, _) in zip(marks, marks[1:] + [(len(rest), "")]):
        assert option not in pairs, f"{example!r}: {option} twice"
        pairs[option] = rest[at + len(option) + 2:end]
        assert pairs[option].strip(), f"{example!r}: {option} has no value"
    return pairs


def test_every_command_people_can_run_has_a_typed_example(tmp_path):
    found = public_commands(tmp_path)
    examples = json.loads(command_examples.EXAMPLES_FILE.read_text(encoding="utf-8"))
    missing = sorted(set(found) - set(examples))
    assert not missing, f"add a realistic typed example to utils/command_examples.json for: {missing}"
    assert sorted(set(examples) - set(found)) == []  # a command that is gone should lose its line
    assert list(examples) == sorted(examples)
    for name, example in examples.items():
        command = found[name]
        assert example == "/" + name or example.startswith("/" + name + " "), name
        params = {p.display_name: p for p in command.parameters}
        given = options_in(example, name, list(params))
        assert {p for p, spec in params.items() if spec.required} <= set(given), f"{example!r} leaves out a required option"
        for option, value in given.items():
            spec = params[option]
            if spec.choices:
                assert value in {str(choice.value) for choice in spec.choices}, f"{example!r}: {value!r} is not a choice of {option}"
            if spec.type in (discord.AppCommandOptionType.integer, discord.AppCommandOptionType.number):
                number = float(value)
                assert (spec.min_value is None or number >= spec.min_value) and (spec.max_value is None or number <= spec.max_value), example
            if spec.type is discord.AppCommandOptionType.boolean:
                assert value in ("True", "False"), example
    assert command_examples.example("ping") == "/ping" and command_examples.example("owner restart") is None
