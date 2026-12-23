import dataclasses
import shlex

import pytest

from snakemolt import cli, guide


def test_every_command_has_exactly_one_guide():
    commands = guide.command_parsers(cli.parser())
    assert sorted(name for group in guide.GROUPS.values() for name in group) == sorted(commands)


@pytest.mark.parametrize("name", guide.GUIDES)
def test_example_is_a_valid_call_of_its_command(name):
    program, *arguments = shlex.split(guide.GUIDES[name].example)
    assert program == "snakemolt" and cli.parser().parse_args(arguments).command == name


@pytest.mark.parametrize("name", guide.GUIDES)
def test_help_shows_the_guide_and_explains_every_argument(name):
    command = guide.command_parsers(cli.parser())[name]
    help_text = " ".join(command.format_help().split())
    for text in dataclasses.astuple(guide.GUIDES[name]):
        assert " ".join(text.split()) in help_text
    assert all(action.help for action in guide.positionals(command) + guide.options(command))


def test_usage_names_what_the_command_needs():
    commands = guide.command_parsers(cli.parser())
    shown = {name: guide.usage(name, commands[name]) for name in ("derive", "run", "restore", "docs", "tree")}
    assert shown == {
        "derive": "derive PARENT CHILD",
        "run": "run ANALYSIS [SNAKEMAKE OPTIONS]",
        "restore": "restore [ANALYSES ...]",
        "docs": "docs build|check",
        "tree": "tree",
    }
