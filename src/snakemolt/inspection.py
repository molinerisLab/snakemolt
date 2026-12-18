"""Read-only commands: show-config, tree (diff and trace live in their own modules)."""

from __future__ import annotations

from pathlib import Path

import yaml

from . import runs
from .errors import SnakemoltError
from .project import Project
from .resolve import read_analysis, resolve


def _yaml_flow(value) -> str:
    text = yaml.safe_dump(value, default_flow_style=True, width=10_000).strip()
    if text.endswith("\n..."):
        text = text[: -len("\n...")]
    return text.strip()


def _origin_label(origin: str | None, name: str) -> str:
    if origin is None:
        return ""
    if origin == "defaults":
        return "defaults"
    if origin == "cli":
        return "command line (divergent)"
    kind, _, source_analysis = origin.partition(":")
    if kind == "frozen":
        return "frozen snapshot" if source_analysis == name else f"frozen snapshot of {source_analysis}"
    return "this analysis" if source_analysis == name else f"inherited from {source_analysis}"


def show_config(project: Project, name: str, origins: bool = True, cli: dict | None = None) -> str:
    resolved = resolve(project, name, cli=cli)
    lines = []
    if resolved.frozen:
        lineage_summary = f"frozen (from {resolved.frozen_from})" if resolved.frozen_from else "frozen root"
    elif resolved.parent:
        lineage_summary = f"live, parent {resolved.parent}"
    else:
        lineage_summary = "live root over config/defaults.yaml"
    lines.append(f"# {name}: {lineage_summary}; chain: {' > '.join(resolved.chain)}")

    def append_config_lines(config: dict, indent: int, path: tuple) -> None:
        pad = " " * indent
        for config_key, value in config.items():
            key_path = path + (config_key,)
            key = _yaml_flow(config_key) if not isinstance(config_key, str) else config_key
            if isinstance(value, dict) and value:
                lines.append(f"{pad}{key}:")
                append_config_lines(value, indent + 2, key_path)
            else:
                note = _origin_label(resolved.origins.get(key_path), name) if origins else ""
                lines.append(f"{pad}{key}: {_yaml_flow(value)}" + (f"  # {note}" if note else ""))

    append_config_lines(resolved.config, 0, ())
    return "\n".join(lines) + "\n"


def last_run(project: Project, name: str) -> dict | None:
    record_paths = runs.list_records(project.workdir(name))
    if not record_paths:
        return None
    try:
        return runs.load_record(record_paths[-1])
    except Exception:
        return None


def tree(project: Project) -> str:
    names = project.analyses()
    if not names:
        return "No analyses yet: create one with 'snakemolt new <name>'.\n"
    analysis_info = {}
    for analysis_name in names:
        try:
            analysis_file = read_analysis(project, analysis_name)
        except SnakemoltError as e:
            analysis_info[analysis_name] = {"error": str(e)}
            continue
        analysis_info[analysis_name] = {
            "parent": analysis_file.parent,
            "frozen": analysis_file.frozen,
            "frozen_from": analysis_file.frozen_from,
        }
    children: dict[str | None, list[str]] = {}
    for analysis_name, details in analysis_info.items():
        parent_name = details.get("parent") if not details.get("frozen") else details.get("frozen_from")
        if parent_name not in analysis_info:
            parent_name = None
        children.setdefault(parent_name, []).append(analysis_name)

    def analysis_labels(analysis_name: str, cycle: bool = False) -> str:
        details = analysis_info[analysis_name]
        labels = ["lineage cycle (a reused name?)"] if cycle else []
        if "error" in details:
            return f"  [error: {details['error']}]"
        if details["frozen"]:
            labels.append("frozen")
            if details["frozen_from"] and details["frozen_from"] not in analysis_info:
                labels.append(f"from {details['frozen_from']}, deleted")
        elif details["parent"] and details["parent"] not in analysis_info:
            labels.append(f"parent {details['parent']} missing")
        run_record = last_run(project, analysis_name)
        if run_record is None:
            labels.append("never run" if project.workdir(analysis_name).is_dir() else "no working directory")
        else:
            labels.append(f"last run {run_record.get('outcome')}")
            if run_record.get("divergent"):
                labels.append("divergent")
        return f"  [{', '.join(labels)}]" if labels else ""

    lines: list[str] = []
    seen: set[str] = set()

    def append_branch(analysis_name: str, prefix: str, last: bool, is_top_level: bool, cycle: bool = False) -> None:
        seen.add(analysis_name)
        branch = "" if is_top_level else ("└── " if last else "├── ")
        lines.append(f"{prefix}{branch}{analysis_name}{analysis_labels(analysis_name, cycle)}")
        child_names = sorted(child_name for child_name in children.get(analysis_name, []) if child_name not in seen)
        branch_padding = "" if is_top_level else ("    " if last else "│   ")
        for child_index, child_name in enumerate(child_names):
            append_branch(child_name, prefix + branch_padding, child_index == len(child_names) - 1, False)

    for root in sorted(children.get(None, [])):
        append_branch(root, "", True, True)
    # Analyses no root reaches form a cycle, e.g. a frozen analysis whose frozen_from names a
    # deleted analysis whose name was reused by its own child. Start from a frozen one: its
    # frozen_from is history, the weakest link.
    for analysis_name in sorted(
        analysis_info, key=lambda analysis_name: (not analysis_info[analysis_name].get("frozen"), analysis_name)
    ):
        if analysis_name not in seen:
            append_branch(analysis_name, "", True, True, cycle=True)
    return "\n".join(lines) + "\n"
