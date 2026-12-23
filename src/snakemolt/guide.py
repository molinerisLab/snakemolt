"""What each command is for, shown by ``snakemolt <command> --help`` and by the command menu."""

from __future__ import annotations

import argparse
import textwrap
from dataclasses import dataclass

_HELP_WIDTH = 78


@dataclass(frozen=True)
class CommandGuide:
    purpose: str
    use_when: str  # completes "Use it when: "
    example: str  # starts with "snakemolt "
    next_step: str  # completes "Next: "


GROUPS: dict[str, dict[str, CommandGuide]] = {
    "Create and run": {
        "init": CommandGuide(
            purpose=(
                "Create a project: a folder with the workflow, settings and documentation layout that "
                "Snakemolt expects."
            ),
            use_when="you are starting a project.",
            example="snakemolt init demo --example",
            next_step="cd demo, commit the skeleton, then snakemolt new base",
        ),
        "new": CommandGuide(
            purpose=(
                "Create an independent analysis over the project defaults, with its own settings file and "
                "results folder."
            ),
            use_when="the analysis should not follow another one.",
            example="snakemolt new base",
            next_step="snakemolt run base -c1",
        ),
        "derive": CommandGuide(
            purpose=(
                "Create a child analysis that keeps following its parent. You change only what differs."
            ),
            use_when="you want to try a variation of an existing analysis.",
            example="snakemolt derive base top10",
            next_step="edit config/top10.yaml, then snakemolt run top10 -c1",
        ),
        "run": CommandGuide(
            purpose=(
                "Run Snakemake for one analysis, in its own results folder. Everything after the name goes "
                "to Snakemake."
            ),
            use_when="you want to produce or update results.",
            example="snakemolt run base -c1",
            next_step="snakemolt tree shows how the run ended",
        ),
        "restore": CommandGuide(
            purpose=(
                "Create the missing results folders of analyses that are already in Git, empty or filled "
                "from another checkout. It also finishes or undoes an interrupted command."
            ),
            use_when="you just cloned the project, or Snakemolt reports an interrupted command.",
            example="snakemolt restore base",
            next_step="snakemolt run base -c1",
        ),
    },
    "Change and save": {
        "override": CommandGuide(
            purpose=(
                "Give one analysis its own version of a rule, or with --script its own copy of the rule's "
                "script. Its live children follow it; other analyses keep the shared one."
            ),
            use_when="settings alone cannot express the change.",
            example="snakemolt override top10 count_words",
            next_step="edit workflow/rules/top10.smk and commit it",
        ),
        "freeze": CommandGuide(
            purpose=(
                "Write the full current settings and the inherited private rules and scripts into the "
                "analysis, which then stops following its parent."
            ),
            use_when="its results go into a figure or a paper.",
            example="snakemolt freeze top10",
            next_step="commit the changed files",
        ),
        "promote": CommandGuide(
            purpose=(
                "Move an analysis's changes into its parent. Without --config, everything moves and the "
                "analysis is frozen. With --config, only the settings you name move, into the parent or the "
                "ancestor given by --to, and the analysis stays live. Rules and scripts move only without "
                "--config. Shared files, run records and outputs are never changed."
            ),
            use_when="a change proved useful for the parent too.",
            example="snakemolt promote top10 --preview",
            next_step="run it again without --preview to apply it",
        ),
        "delete": CommandGuide(
            purpose=(
                "Remove an analysis's settings, private rules and private scripts. Its results stay unless "
                "you add --workdir."
            ),
            use_when="you no longer need it and no live child follows it.",
            example="snakemolt delete top10",
            next_step="commit the removal",
        ),
        "workspace": CommandGuide(
            purpose=(
                "Try a change to shared code, such as a script or a module, in a second copy of the project with "
                "its own results. The main project stays as it is."
            ),
            use_when="a change would affect analyses that must not change yet.",
            example="snakemolt workspace add trial base",
            next_step="cd worktrees/trial, edit, run, then snakemolt save",
        ),
        "save": CommandGuide(
            purpose=(
                "List every changed and new file, then commit them all with Git. It stops on files that do not "
                "belong there, such as very large ones."
            ),
            use_when="you want to keep the present state of the project.",
            example="snakemolt save -m 'Trim adapters before counting'",
            next_step="git push shares it, if the project has a remote",
        ),
    },
    "Inspect and document": {
        "tree": CommandGuide(
            purpose=(
                "Show how the analyses descend from each other, which are frozen and how each last run ended."
            ),
            use_when="you want an overview of the project.",
            example="snakemolt tree",
            next_step="snakemolt show-config base explains one analysis",
        ),
        "show-config": CommandGuide(
            purpose="Print the full settings an analysis runs with, and where each value comes from.",
            use_when="you wonder why a setting has its value.",
            example="snakemolt show-config top10",
            next_step="change a value in config/top10.yaml",
        ),
        "check": CommandGuide(
            purpose=(
                "Check the settings, rules, scripts and lineage of every analysis without running anything."
            ),
            use_when="you are about to commit or start a long run.",
            example="snakemolt check",
            next_step="fix the errors; warnings do not fail the check",
        ),
        "diff": CommandGuide(
            purpose=(
                "Compare the settings, rules and scripts of two analyses. Give two output files instead to "
                "compare what they were made from, back to the input files. Their contents are not compared."
            ),
            use_when="you want to know why two results differ.",
            example="snakemolt diff base top10",
            next_step="add --recorded to compare their last runs",
        ),
        "trace": CommandGuide(
            purpose="Show which rule, run and commit wrote an output file.",
            use_when="you need to know where a result came from.",
            example="snakemolt trace results/base/results/stats/top_words.tsv",
            next_step="snakemolt diff FILE FILE compares two outputs",
        ),
        "docs": CommandGuide(
            purpose=(
                "Build the reference pages from the #: comments in the workflow, or check that they are up "
                "to date."
            ),
            use_when="you changed rules or their comments.",
            example="snakemolt docs build",
            next_step="commit docs/reference/",
        ),
    },
}

GUIDES: dict[str, CommandGuide] = {name: guide for group in GROUPS.values() for name, guide in group.items()}


# argparse has no public listing of a parser's arguments: these three functions read the private one.


def command_parsers(root_parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    """The parser of every command, by command name."""
    commands = next(
        action for action in root_parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    return dict(commands.choices)


def positionals(command_parser: argparse.ArgumentParser) -> list[argparse.Action]:
    return [action for action in command_parser._actions if not action.option_strings]


def options(command_parser: argparse.ArgumentParser) -> list[argparse.Action]:
    """The command's options, without --help."""
    return [action for action in command_parser._actions if action.option_strings and action.dest != "help"]


def usage(command_name: str, command_parser: argparse.ArgumentParser) -> str:
    """The command with the arguments it takes, such as ``derive PARENT CHILD``."""
    words = [command_name]
    for argument in positionals(command_parser):
        if argument.choices:
            words.append("|".join(argument.choices))
        elif argument.nargs == argparse.REMAINDER:
            words.append("[SNAKEMAKE OPTIONS]")
        elif argument.nargs == "*":
            words.append(f"[{argument.dest.upper()} ...]")
        else:
            words.append(argument.dest.upper())
    return " ".join(words)


def _wrap(text: str) -> str:
    return textwrap.fill(text, _HELP_WIDTH, break_long_words=False, break_on_hyphens=False)


def add_guides(root_parser: argparse.ArgumentParser) -> None:
    """Show each command's guide in its --help."""
    for name, command_parser in command_parsers(root_parser).items():
        guide = GUIDES[name]
        command_parser.formatter_class = argparse.RawDescriptionHelpFormatter
        command_parser.description = _wrap(guide.purpose)
        # The example stays on one line so that it can be copied.
        command_parser.epilog = "\n".join(
            [
                _wrap(f"Use it when: {guide.use_when}"),
                "Example:",
                f"  {guide.example}",
                _wrap(f"Next: {guide.next_step}"),
            ]
        )
