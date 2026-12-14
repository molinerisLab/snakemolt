"""Inspection: ``diff`` (two analyses, their last runs, or the runs behind two outputs) and ``trace``."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

from . import overrides, runs
from .errors import SnakemoltError
from .project import Project
from .resolve import pointer, resolve

MISSING = object()


def _show(v) -> str:
    return "(unset)" if v is MISSING else json.dumps(v, default=str)


def _leaves(data, path=()):
    if isinstance(data, dict) and data:
        for k, v in data.items():
            yield from _leaves(v, path + (k,))
    elif path:
        yield path, data


def config_diff(a: dict, b: dict) -> list[tuple[str, object, object]]:
    la, lb = dict(_leaves(a)), dict(_leaves(b))
    out = []
    for path in sorted(set(la) | set(lb), key=lambda p: [str(x) for x in p]):
        va, vb = la.get(path, MISSING), lb.get(path, MISSING)
        if va != vb:
            out.append((pointer(path), va, vb))
    return out


def _versions_now(project: Project, name: str) -> dict[str, list[list[str]]]:
    plan = overrides.plan(project, resolve(project, name))
    return {root: [[n, hashlib.sha256(t.encode()).hexdigest()[:12]] for n, t in vs]
            for root, vs in overrides.version_blocks(plan).items()}


def rules_diff(a: dict, b: dict) -> list[tuple[str, str, str]]:
    """(rule, how A uses it, how B uses it) where the version chains or their texts differ."""
    out = []
    for root in sorted(set(a) | set(b)):
        va, vb = a.get(root) or [], b.get(root) or []
        if [x[0] for x in va] != [x[0] for x in vb]:
            fmt = lambda vs: " > ".join(x[0] for x in vs) if vs else f"{root} (shared rule)"  # noqa: E731
            out.append((root, fmt(va), fmt(vb)))
        elif va != vb:
            differ = [x[0] for x, y in zip(va, vb) if x != y]
            out.append((root, "same versions", f"different text in {', '.join(differ)}"))
    return out


def _render(title_a: str, title_b: str, cfg_a: dict, cfg_b: dict, ver_a: dict, ver_b: dict,
            header: list[str] | None = None) -> str:
    out = list(header or [])
    cd = config_diff(cfg_a, cfg_b)
    rd = rules_diff(ver_a, ver_b)
    if cd:
        out.append(f"Configuration ({title_a} | {title_b}):")
        out += [f"  {ptr}: {_show(a)} | {_show(b)}" for ptr, a, b in cd]
    if rd:
        out.append(f"Rules ({title_a} | {title_b}):")
        out += [f"  {root}: {a} | {b}" for root, a, b in rd]
    if not cd and not rd:
        out.append(f"No differences in configuration or rule versions between {title_a} and {title_b}.")
    return "\n".join(out) + "\n"


def _record_header(label: str, rec: dict, extra: str = "") -> str:
    bits = [f"run {rec.get('id')}", str(rec.get("outcome")), str(rec.get("start"))]
    git = rec.get("git") or {}
    if git.get("commit"):
        bits.append(f"commit {git['commit'][:10]}" + (" + uncommitted changes" if git.get("dirty") else ""))
    if rec.get("divergent"):
        bits.append(f"divergent: {json.dumps(rec.get('cli_overrides'))}")
    return f"{label}: " + ", ".join(bits) + extra


def diff(project: Project, a: str, b: str, recorded: bool = False) -> str:
    if project.exists(a) and project.exists(b):
        if not recorded:
            ra, rb = resolve(project, a), resolve(project, b)
            return _render(a, b, ra.config, rb.config, _versions_now(project, a), _versions_now(project, b))
        recs = {}
        for n in (a, b):
            files = runs.list_records(project.workdir(n))
            if not files:
                raise SnakemoltError(f"{n} has no recorded run (results/{n}/.runs/ is empty).")
            recs[n] = runs.load_record(files[-1])
        return _render(a, b, recs[a].get("config") or {}, recs[b].get("config") or {},
                       recs[a].get("rule_versions") or {}, recs[b].get("rule_versions") or {},
                       header=[_record_header(a, recs[a]), _record_header(b, recs[b])])
    if recorded:
        raise SnakemoltError("--recorded compares two analyses' last runs; give two analysis names.")
    found = []
    for x in (a, b):
        t = find_writer(project, x)
        if t.record is None:
            raise SnakemoltError(f"No run record covers {x}:\n" + trace(project, x))
        found.append(t)
    ta, tb = found
    la, lb = ta.label(), tb.label()
    return _render(la, lb, ta.record.get("config") or {}, tb.record.get("config") or {},
                   ta.record.get("rule_versions") or {}, tb.record.get("rule_versions") or {},
                   header=[_record_header(f"{la} written by", ta.record, ta.inherited_note()),
                           _record_header(f"{lb} written by", tb.record, tb.inherited_note())])


# --- trace --------------------------------------------------------------------------------


@dataclass
class Trace:
    analysis: str
    output: str  # path inside the working directory, as Snakemake names it
    record: dict | None
    record_path: Path | None
    writer: dict | None
    metadata: dict | None
    inherited: bool
    incomplete: bool

    def label(self) -> str:
        return f"{self.analysis}:{self.output}"

    def inherited_note(self) -> str:
        if self.inherited and self.record:
            return f" (inherited: written in {self.record.get('analysis')} before its results were reused)"
        return ""


def locate(project: Project, path: str) -> tuple[str, str]:
    """(analysis, output path inside its working directory) for a path given on the command line."""
    results = project.results_dir.resolve()
    candidates = [Path(path)] if os.path.isabs(path) else [Path.cwd() / path, project.root / path]
    for c in candidates:
        c = Path(os.path.abspath(c))
        for base in (Path(os.path.abspath(project.results_dir)), results):
            if base in c.parents:
                rel = c.relative_to(base)
                if len(rel.parts) >= 2:
                    return rel.parts[0], Path(*rel.parts[1:]).as_posix()
    raise SnakemoltError(
        f"{path} is not inside an analysis working directory (results/<analysis>/...)."
    )


def find_writer(project: Project, path: str) -> Trace:
    analysis, out = locate(project, path)
    wd = project.workdir(analysis)
    if not wd.is_dir():
        raise SnakemoltError(f"results/{analysis} does not exist.")
    meta = next((rec for p, rec in runs.metadata_records(wd) if p == out), None)
    incomplete = out in set(runs.incomplete_outputs(wd))
    for inherited in (False, True):
        for f in reversed(runs.list_records(wd, inherited=inherited)):
            try:
                rec = runs.load_record(f)
            except Exception:
                continue
            for w in rec.get("writers") or []:
                if w.get("path") == out:
                    return Trace(analysis, out, rec, f, w, meta, inherited, incomplete)
    return Trace(analysis, out, None, None, None, meta, False, incomplete)


STATES = {
    "recorded": "written by this run, confirmed by Snakemake's metadata",
    "incomplete": "the run started writing it but did not finish it",
    "unknown": "the run used --touch: Snakemake changed the file time, not its content",
}


def trace(project: Project, path: str) -> str:
    t = find_writer(project, path)
    wd = project.workdir(t.analysis)
    exists = (wd / t.output).exists()
    out = [f"{t.label()}" + ("" if exists else "  (the file does not exist now)")]
    meta_time = (t.metadata or {}).get("starttime")
    if t.record is None:
        if t.metadata:
            out.append(
                f"  No run record covers it. Snakemake's metadata: rule {t.metadata.get('rule')}, written "
                f"{runs._iso(meta_time)}. It was written by a run without Snakemolt's hooks "
                "(e.g. --no-hooks) or before the analysis used Snakemolt."
            )
        else:
            out.append("  No run record and no Snakemake metadata: Snakemake did not produce it here.")
    else:
        rec, w = t.record, t.writer
        state = "incomplete" if t.incomplete else w.get("state")
        out.append(f"  writer state: {state} ({STATES.get(state, state)})")
        out.append(f"  rule: {w.get('rule')}, written {w.get('starttime')} -> {w.get('endtime')}")
        out.append("  " + _record_header("run", rec, t.inherited_note()))
        out.append(f"  record: {project.rel(t.record_path)}")
        if rec.get("nolock"):
            out.append("  note: the run used --nolock, so another run could have written in the same window.")
        git = rec.get("git") or {}
        if git.get("patch"):
            out.append(f"  uncommitted changes at run time: {project.rel(t.record_path.with_name(git['patch']))}")
        v = rec.get("versions") or {}
        out.append(f"  Snakemake {v.get('snakemake')}, Snakemolt {v.get('snakemolt')}"
                   + ("" if v.get("checked", True) else " (version check skipped)"))
        w_time = _epoch(w.get("starttime"))
        if meta_time is not None and w_time is not None and meta_time > w_time + runs.SLACK_S:
            out.append(
                f"  warning: Snakemake's metadata shows a later write ({runs._iso(meta_time)}, rule "
                f"{t.metadata.get('rule')}) that no run record covers."
            )
    return "\n".join(out) + "\n"


def _epoch(iso: str | None) -> float | None:
    if not iso:
        return None
    import datetime as dt

    try:
        return dt.datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return None
