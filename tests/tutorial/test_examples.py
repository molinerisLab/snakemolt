"""The README and the landing page show only commands and output that the tutorial runs and checks.

Their examples are written like tutorial pages (```bash, then ```output); blocks after a
``<!-- tutorial: skip -->`` line, such as install steps, are not compared.
"""

from pathlib import Path

import pytest

import mdrun

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
TUTORIAL_DIR = REPOSITORY_ROOT / "docs" / "tutorial"


def collect_tutorial_examples() -> tuple[set[str], list[list[str]]]:
    """Every command the tutorial runs, and every output it checks."""
    commands, outputs = set(), []
    for path in mdrun.tutorial_pages(TUTORIAL_DIR):
        for step in mdrun.parse_page(path).steps:
            if isinstance(step, mdrun.CommandBlock):
                commands.update(step.commands)
                if step.expected is not None:
                    outputs.append(step.expected)
    return commands, outputs


@pytest.mark.parametrize("name", ["README.md", "docs/index.md"])
def test_examples_come_from_the_tutorial(name):
    commands, outputs = collect_tutorial_examples()
    examples = [
        step
        for step in mdrun.parse_page(REPOSITORY_ROOT / name).steps
        if isinstance(step, mdrun.CommandBlock)
    ]
    assert examples, f"{name} shows no example"
    for example_block in examples:
        for command in example_block.commands:
            assert command in commands, (
                f"{name}:{example_block.line}: {command!r} is not a command the tutorial runs"
            )
        if example_block.expected is not None:
            assert example_block.expected in outputs, (
                f"{name}:{example_block.line}: this output is not one the tutorial checks"
            )
