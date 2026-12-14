"""The README and the landing page show only commands and output that the tutorial runs and checks.

Their examples are written like tutorial pages (```bash, then ```output); blocks after a
``<!-- tutorial: skip -->`` line, such as install steps, are not compared.
"""

from pathlib import Path

import pytest

import mdrun

ROOT = Path(__file__).resolve().parents[2]
TUTORIAL = ROOT / "docs" / "tutorial"


def tutorial_runs() -> tuple[set[str], list[list[str]]]:
    """Every command the tutorial runs, and every output it checks."""
    commands, outputs = set(), []
    for path in mdrun.pages(TUTORIAL):
        for step in mdrun.parse(path).steps:
            if isinstance(step, mdrun.Commands):
                commands.update(step.cmds)
                if step.expected is not None:
                    outputs.append(step.expected)
    return commands, outputs


@pytest.mark.parametrize("name", ["README.md", "docs/index.md"])
def test_examples_come_from_the_tutorial(name):
    commands, outputs = tutorial_runs()
    examples = [s for s in mdrun.parse(ROOT / name).steps if isinstance(s, mdrun.Commands)]
    assert examples, f"{name} shows no example"
    for ex in examples:
        for cmd in ex.cmds:
            assert cmd in commands, f"{name}:{ex.line}: {cmd!r} is not a command the tutorial runs"
        if ex.expected is not None:
            assert ex.expected in outputs, f"{name}:{ex.line}: this output is not one the tutorial checks"
