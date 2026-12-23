"""What an output was made from: the code of every rule and the input files behind it.

Snakemake's metadata has both for each output, so the chain can be followed back to the raw data, also
for runs of earlier versions of Snakemolt.
"""

from __future__ import annotations

import os
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import runs
from .project import Project
from .reuse import relative_workdir_path

_MAX_LINES = 10


@dataclass
class Origins:
    label: str
    rules: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))  # name -> versions of its code
    inputs: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))  # name -> recorded checksums
    unrecorded: dict[str, bool] = field(default_factory=dict)  # inputs without a checksum -> changed since read?
    rewritten: list[str] = field(default_factory=list)  # intermediate files that are newer than what used them


def _producers(records: dict[str, dict], path: str) -> list[str]:
    """The recorded outputs that ``path`` is, lies in, or contains."""
    for candidate in (path, *(parent.as_posix() for parent in Path(path).parents)):
        if candidate in records:
            return [candidate]
    return [output for output in records if output.startswith(f"{path}/")]


def _changed_since(path: Path, moment: float) -> bool:
    try:
        return max(os.lstat(path).st_mtime, os.stat(path).st_mtime) > moment
    except OSError:
        return True


def _display_name(project: Project, workdir: Path, name: str) -> str:
    """An input as a path in the project, the same for every analysis that reads it."""
    inside = relative_workdir_path(name)
    if inside is not None:
        return inside
    path, root = Path(os.path.normpath(workdir.resolve() / name)), project.root.resolve()
    return str(path.relative_to(root) if path.is_relative_to(root) else path)


def collect(project: Project, analysis: str, output: str, rule_roots: dict[str, str]) -> Origins:
    """Follow ``output`` back to the raw data. ``rule_roots`` maps private rule versions to the shared rule."""
    workdir = project.workdir(analysis)
    records = dict(runs.metadata_records(workdir))
    origins = Origins(f"{analysis}:{output}")
    waiting, seen = [output], {output}
    while waiting:
        current = waiting.pop()
        metadata = records.get(current) or {}
        started = metadata.get("starttime") or 0
        rule = str(metadata.get("rule"))
        origins.rules[rule_roots.get(rule, rule)].add(str(metadata.get("code")))
        checksums = metadata.get("input_checksums") or {}
        for name in metadata.get("input") or []:
            inside = relative_workdir_path(name)
            producers = _producers(records, inside) if inside is not None else []
            for producer in producers:
                if (records[producer].get("starttime") or 0) > started:
                    origins.rewritten.append(f"{analysis}:{producer} was written again after {analysis}:{current}")
                elif producer not in seen:
                    seen.add(producer)
                    waiting.append(producer)
            if producers:
                continue
            display_name = _display_name(project, workdir, name)
            if name in checksums:
                origins.inputs[display_name].add(checksums[name])
            else:
                changed = _changed_since(workdir / name, started)
                origins.unrecorded[display_name] = origins.unrecorded.get(display_name, False) or changed
    return origins


def _section(title: str, lines: list[str]) -> list[str]:
    if not lines:
        return []
    more = [f"... and {len(lines) - _MAX_LINES} more"] if len(lines) > _MAX_LINES else []
    return [title, *(f"  {line}" for line in [*lines[:_MAX_LINES], *more])]


def compare(left: Origins, right: Origins, already_shown: set[str]) -> tuple[list[str], list[str]]:
    """(differences, notes) as lines of text. ``already_shown``: rules that only one side has, reported before."""

    def one_sided(left_names, right_names) -> dict[str, str]:
        # A side with rewritten files is not fully known, so nothing can be called missing there.
        only_left = set() if right.rewritten else left_names - right_names
        only_right = set() if left.rewritten else right_names - left_names
        return {
            **{name: f"only behind {left.label}" for name in only_left},
            **{name: f"only behind {right.label}" for name in only_right},
        }

    rules = one_sided(left.rules.keys() - already_shown, right.rules.keys() - already_shown)
    for name in left.rules.keys() & right.rules.keys():
        if left.rules[name] != right.rules[name]:
            rules[name] = "different"
    left_inputs, right_inputs = left.inputs.keys() | left.unrecorded, right.inputs.keys() | right.unrecorded
    inputs, unknown = one_sided(left_inputs, right_inputs), []
    for name in left_inputs & right_inputs:
        if name in left.unrecorded or name in right.unrecorded:
            if left.unrecorded.get(name, True) or right.unrecorded.get(name, True):
                unknown.append(name)
        elif left.inputs[name] != right.inputs[name]:
            inputs[name] = "different content"
    differences = _section("Rule code:", [f"{name}: {how}" for name, how in sorted(rules.items())])
    differences += _section("Input files:", [f"{name}: {how}" for name, how in sorted(inputs.items())])
    notes = _section(
        "May differ: these inputs changed or were deleted after at least one of the two results was made, and "
        "Snakemake records no checksum of folders and of files above 1 MB:",
        sorted(unknown),
    )
    notes += _section(
        "Not compared, because the older versions are gone:", sorted({*left.rewritten, *right.rewritten})
    )
    return differences, notes
