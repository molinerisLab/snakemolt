"""The questions that complete a command chosen in the menu, asked in the normal terminal."""

from __future__ import annotations

import argparse
import contextlib
import os
import shlex
import sys
from collections.abc import Callable

from .guide import command_parsers, options, positionals
from .project import Project

with contextlib.suppress(ImportError):
    import readline  # noqa: F401  (lets the Up arrow recall earlier answers in input())

ANALYSIS_ARGUMENTS = frozenset({"analysis", "analyses", "parent", "a", "b"})

ReadLine = Callable[[str], str]


def ask_command(
    root_parser: argparse.ArgumentParser,
    name: str,
    project: Project | None,
    global_options: list[str],
    read_line: ReadLine = input,
) -> list[str] | None:
    """Ask for what the command needs and return its argument list, or None to go back to the menu."""
    command_parser = command_parsers(root_parser)[name]
    command_parser.print_help()
    print()
    try:
        while True:
            try:
                arguments = _ask_arguments(command_parser, project, read_line)
                if arguments is None:
                    return None
                command_line = [*global_options, name, *arguments]
                root_parser.parse_args(command_line)
                break
            except ValueError as error:  # an unclosed quote, from shlex
                print(f"snakemolt {name}: error: {error}", file=sys.stderr)
            except SystemExit:  # argparse has already printed what is wrong
                pass
            print()
        print(f"\n  snakemolt {shlex.join(command_line)}")
        confirmed = read_line("Run it? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return None
    return command_line if confirmed else None


def _choices(argument: argparse.Action, project: Project | None) -> list[str]:
    """What can be picked by number for an argument; empty when any text is expected."""
    if argument.choices:
        return list(argument.choices)
    if project is None:
        return []
    if argument.dest in ANALYSIS_ARGUMENTS:
        return project.analyses()
    if argument.dest == "workspace":
        from .workspaces import find_all

        return [workspace.name for workspace in find_all(project)]
    if argument.dest == "rule":
        from .lifecycle import known_rules

        return sorted(known_rules(project))
    return []


def _ask_arguments(
    command_parser: argparse.ArgumentParser, project: Project | None, read_line: ReadLine
) -> list[str] | None:
    """The command's arguments and options as typed words, or None if a required answer is left empty."""
    words: list[str] = []
    takes_snakemake_options = False
    for argument in positionals(command_parser):
        if argument.nargs == argparse.REMAINDER:
            takes_snakemake_options = True
            continue
        several = argument.nargs == "*"
        answers = _ask_argument(argument, _choices(argument, project), several, read_line)
        if not answers and not several:
            return None
        words += answers
        if isinstance(argument, argparse._SubParsersAction) and answers[0] in argument.choices:
            more = _ask_arguments(argument.choices[answers[0]], project, read_line)
            return None if more is None else words + more

    for option in options(command_parser):
        if option.required:
            answers = _ask_argument(option, [], False, read_line)
            if not answers:
                return None
            words += [option.option_strings[-1], *answers]

    if takes_snakemake_options or options(command_parser):
        if takes_snakemake_options:
            prompt = "Snakemake options, such as -c1 (needed unless a profile sets the cores)> "
        else:
            prompt = "options (Enter for none)> "
        words += shlex.split(read_line(prompt))
    # No shell reads these words, so "~" is expanded here.
    return [os.path.expanduser(word) for word in words]


def _ask_argument(
    argument: argparse.Action, choices: list[str], several: bool, read_line: ReadLine
) -> list[str]:
    """One argument's values; several are split like a shell line, otherwise the whole answer is one."""
    print(f"{argument.dest}: {argument.help}")
    for number, choice in enumerate(choices, start=1):
        print(f"  {number}  {choice}")
    while True:
        answer = read_line(f"{argument.dest}> ").strip()
        answers = shlex.split(answer) if several else [answer] if answer else []
        if not choices or not any(_is_number_outside(word, choices) for word in answers):
            return [_picked(word, choices) for word in answers]
        print(f"Pick a number from 1 to {len(choices)}, or type a name.")


def _is_number_outside(word: str, choices: list[str]) -> bool:
    """Whether a word is a number that picks nothing in the list."""
    return word.isdecimal() and not 1 <= int(word) <= len(choices)


def _picked(word: str, choices: list[str]) -> str:
    return choices[int(word) - 1] if choices and word.isdecimal() else word
