"""Read-only commands: show-config, tree (diff and trace live in their own modules)."""

from __future__ import annotations

from pathlib import Path

import yaml

from . import runs
from .errors import SnakemoltError
from .project import Project
from .resolve import read_analysis, resolve


def _flow(value) -> str:
    text = yaml.safe_dump(value, default_flow_style=True, width=10_000).strip()
    if text.endswith("\n..."):
        text = text[: -len("\n...")]
    return text.removesuffix("...").strip()


def _label(origin: str | None, name: str) -> str:
    if origin is None:
        return ""
    if origin == "defaults":
        return "defaults"
    if origin == "cli":
        return "command line (divergent)"
    kind, _, who = origin.partition(":")
    if kind == "frozen":
        return "frozen snapshot" if who == name else f"frozen snapshot of {who}"
    return "this analysis" if who == name else f"inherited from {who}"


def show_config(project: Project, name: str, origins: bool = True, cli: dict | None = None) -> str:
    r = resolve(project, name, cli=cli)
    lines = []
    if r.frozen:
        head = f"frozen (from {r.frozen_from})" if r.frozen_from else "frozen root"
    elif r.parent:
        head = f"live, parent {r.parent}"
    else:
        head = "live root over config/defaults.yaml"
    lines.append(f"# {name}: {head}; chain: {' > '.join(r.chain)}")

    def emit(d: dict, indent: int, path: tuple) -> None:
        pad = " " * indent
        for k, v in d.items():
            p = path + (k,)
            key = _flow(k) if not isinstance(k, str) else k
            if isinstance(v, dict) and v:
                lines.append(f"{pad}{key}:")
                emit(v, indent + 2, p)
            else:
                note = _label(r.origins.get(p), name) if origins else ""
                lines.append(f"{pad}{key}: {_flow(v)}" + (f"  # {note}" if note else ""))

    emit(r.config, 0, ())
    return "\n".join(lines) + "\n"


def last_run(project: Project, name: str) -> dict | None:
    recs = runs.list_records(project.workdir(name))
    if not recs:
        return None
    try:
        return runs.load_record(recs[-1])
    except Exception:
        return None


def tree(project: Project) -> str:
    names = project.analyses()
    if not names:
        return "No analyses yet: create one with 'snakemolt new <name>'.\n"
    info = {}
    for n in names:
        try:
            f = read_analysis(project, n)
        except SnakemoltError as e:
            info[n] = {"error": str(e)}
            continue
        info[n] = {"parent": f.parent, "frozen": f.frozen, "frozen_from": f.frozen_from}
    children: dict[str | None, list[str]] = {}
    for n, i in info.items():
        up = i.get("parent") if not i.get("frozen") else i.get("frozen_from")
        if up not in info:
            up = None
        children.setdefault(up, []).append(n)

    def tags(n: str, cycle: bool = False) -> str:
        i = info[n]
        t = ["lineage cycle (a reused name?)"] if cycle else []
        if "error" in i:
            return f"  [error: {i['error']}]"
        if i["frozen"]:
            t.append("frozen")
            if i["frozen_from"] and i["frozen_from"] not in info:
                t.append(f"from {i['frozen_from']}, deleted")
        elif i["parent"] and i["parent"] not in info:
            t.append(f"parent {i['parent']} missing")
        rec = last_run(project, n)
        if rec is None:
            t.append("never run" if project.workdir(n).is_dir() else "no working directory")
        else:
            t.append(f"last run {rec.get('outcome')}")
            if rec.get("divergent"):
                t.append("divergent")
        return f"  [{', '.join(t)}]" if t else ""

    lines: list[str] = []
    seen: set[str] = set()

    def walk(n: str, prefix: str, last: bool, top: bool, cycle: bool = False) -> None:
        seen.add(n)
        branch = "" if top else ("└── " if last else "├── ")
        lines.append(f"{prefix}{branch}{n}{tags(n, cycle)}")
        kids = sorted(k for k in children.get(n, []) if k not in seen)
        ext = "" if top else ("    " if last else "│   ")
        for i, k in enumerate(kids):
            walk(k, prefix + ext, i == len(kids) - 1, False)

    for root in sorted(children.get(None, [])):
        walk(root, "", True, True)
    # Analyses no root reaches form a cycle, e.g. a frozen analysis whose frozen_from names a
    # deleted analysis whose name was reused by its own child. Start from a frozen one: its
    # frozen_from is history, the weakest link.
    for n in sorted(info, key=lambda n: (not info[n].get("frozen"), n)):
        if n not in seen:
            walk(n, "", True, True, cycle=True)
    return "\n".join(lines) + "\n"
