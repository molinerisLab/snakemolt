"""Inspection: ``diff`` (two analyses, their last runs, or the runs behind two outputs) and ``trace``."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

from . import overrides, runs, scripts, yamlio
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
        if not yamlio.values_equal(va, vb):
            out.append((pointer(path), va, vb))
    return out


def _rules_now(project: Project, name: str) -> tuple[dict[str, list[list[str]]], dict[str, str]]:
    """(override versions, added rules) of an analysis as its files define them now."""
    plan = overrides.plan(project, resolve(project, name))
    versions = {root: [[n, overrides.fingerprint(t)] for n, t in vs]
                for root, vs in overrides.version_blocks(plan).items()}
    return versions, {n: overrides.fingerprint(t) for n, t in overrides.added_blocks(plan).items()}


def rules_diff(a: dict, b: dict, compare_text: bool = True) -> list[tuple[str, str, str]]:
    """(rule, how A uses it, how B uses it) where the version chains or their texts differ."""
    out = []
    for root in sorted(set(a) | set(b)):
        va, vb = a.get(root) or [], b.get(root) or []
        if [x[0] for x in va] != [x[0] for x in vb]:
            fmt = lambda vs: " > ".join(x[0] for x in vs) if vs else f"{root} (shared rule)"  # noqa: E731
            out.append((root, fmt(va), fmt(vb)))
        elif compare_text and va != vb:
            differ = [x[0] for x, y in zip(va, vb) if x != y]
            out.append((root, "same versions", f"different text in {', '.join(differ)}"))
    return out


def added_diff(a: dict | None, b: dict | None, compare_text: bool = True) -> list[tuple[str, str, str]]:
    """(rule, A, B) for rules that only one side adds, or that both add with different text.

    None stands for a run record older than added-rule fingerprints: nothing is compared.
    """
    if a is None or b is None:
        return []
    out = []
    for name in sorted(set(a) | set(b)):
        if name not in b:
            out.append((name, "added", "(none)"))
        elif name not in a:
            out.append((name, "(none)", "added"))
        elif compare_text and a[name] != b[name]:
            out.append((name, "added", "added, different text"))
    return out


def _fingerprint_note(title_a: str, title_b: str, ver_a: int | None, ver_b: int | None) -> tuple[bool, str | None]:
    """Return ``(compare_text, note)`` for two records' ``fingerprint_version`` values.

    Records without a ``fingerprint_version`` were produced by incompatible unversioned
    algorithms and are never compared by hash, even against each other.
    """
    if ver_a is not None and ver_a == ver_b:
        return True, None
    missing = [t for t, v in ((title_a, ver_a), (title_b, ver_b)) if v is None]
    if missing:
        return False, (
            f"Note: the run record of {' and '.join(missing)} predates versioned rule fingerprints; "
            "rule names are compared, but rule text hashes are not."
        )
    return False, (
        f"Note: the run records of {title_a} and {title_b} use different rule-fingerprint "
        f"formats ({ver_a} vs {ver_b}); rule names are compared, but rule text hashes are not."
    )


def _fmt_script(info: dict | None, show_digest: bool = True) -> str:
    if not isinstance(info, dict):
        return "(none)"
    owner = info.get("owner") or "unknown"
    path = info.get("path") or "(unknown)"
    sha = info.get("sha256")
    if show_digest and isinstance(sha, str) and sha:
        return f"{owner} ({path}, {sha[:12]})"
    return f"{owner} ({path})"


def scripts_diff(a: dict | None, b: dict | None, compare_digest: bool = True) -> list[tuple[str, str, str]]:
    """(rule, A, B) where effective script path, owner, or content digest differ."""
    if a is None or b is None:
        return []
    out = []
    for root in sorted(set(a) | set(b)):
        va, vb = a.get(root), b.get(root)
        if va is None or vb is None:
            out.append((root, _fmt_script(va, compare_digest), _fmt_script(vb, compare_digest)))
            continue
        same_loc = va.get("path") == vb.get("path") and va.get("owner") == vb.get("owner")
        if not same_loc:
            out.append((root, _fmt_script(va, compare_digest), _fmt_script(vb, compare_digest)))
        elif compare_digest and va.get("sha256") != vb.get("sha256"):
            sa = (va.get("sha256") or "?")[:12]
            sb = (vb.get("sha256") or "?")[:12]
            out.append((root, f"{va.get('owner')} ({va.get('path')}, {sa})", f"different content ({sb})"))
    return out


def _script_fingerprint_note(
    title_a: str, title_b: str, sa: dict | None, sb: dict | None, va: int | None, vb: int | None,
) -> tuple[bool, bool, str | None]:
    if not isinstance(sa, dict) or not isinstance(sb, dict):
        missing = [t for t, s in ((title_a, sa), (title_b, sb)) if not isinstance(s, dict)]
        return False, False, (
            f"Note: the run record of {' and '.join(missing)} predates script identity records; "
            "script identities are unknown and not compared."
        )
    if va is not None and va == vb:
        return True, True, None
    missing = [t for t, v in ((title_a, va), (title_b, vb)) if v is None]
    if missing:
        return True, False, (
            f"Note: the run record of {' and '.join(missing)} predates versioned script digests; "
            "script paths and owners are compared, but content digests are not."
        )
    return True, False, (
        f"Note: the run records of {title_a} and {title_b} use different script-fingerprint "
        f"formats ({va} vs {vb}); script paths and owners are compared, but content digests are not."
    )


def _render(title_a: str, title_b: str, cfg_a: dict, cfg_b: dict, ver_a: dict, ver_b: dict,
            add_a: dict | None = None, add_b: dict | None = None,
            header: list[str] | None = None, producers: tuple[str, str] | None = None,
            compare_text: bool = True, fingerprint_note: str | None = None,
            scripts_a: dict | None = None, scripts_b: dict | None = None,
            compare_scripts: bool = True, compare_script_digest: bool = True,
            script_note: str | None = None) -> str:
    """``add_a``/``add_b`` are None for a run record older than the added-rule fingerprints."""
    out = list(header or [])
    cd = config_diff(cfg_a, cfg_b)
    rd = rules_diff(ver_a, ver_b, compare_text=compare_text)
    ad = added_diff(add_a, add_b, compare_text=compare_text)
    sd = scripts_diff(scripts_a, scripts_b, compare_digest=compare_script_digest) if compare_scripts else []
    pd = producers if producers and producers[0] != producers[1] else None
    if pd:
        out.append(f"Producing rule ({title_a} | {title_b}): {pd[0]} | {pd[1]}")
    if cd:
        out.append(f"Configuration ({title_a} | {title_b}):")
        out += [f"  {ptr}: {_show(a)} | {_show(b)}" for ptr, a, b in cd]
    if rd:
        out.append(f"Rules ({title_a} | {title_b}):")
        out += [f"  {root}: {a} | {b}" for root, a, b in rd]
    if ad:
        out.append(f"Added rules ({title_a} | {title_b}):")
        out += [f"  {name}: {a} | {b}" for name, a, b in ad]
    if sd:
        out.append(f"Scripts ({title_a} | {title_b}):")
        out += [f"  {root}: {a} | {b}" for root, a, b in sd]
    if not (cd or rd or ad or sd or pd):
        out.append(f"No differences in configuration or rule versions between {title_a} and {title_b}.")
    old = [t for t, added in ((title_a, add_a), (title_b, add_b)) if added is None]
    if old:
        out.append(f"Note: the run record of {' and '.join(old)} predates added-rule fingerprints; "
                   "rules an analysis adds are not compared.")
    if not compare_text:
        out.append(
            fingerprint_note
            or f"Note: the run records of {title_a} and {title_b} use different rule-fingerprint "
               "formats; rule names are compared, but rule text hashes are not."
        )
    if script_note:
        out.append(script_note)
    return "\n".join(out) + "\n"


def _record_header(label: str, rec: dict, extra: str = "") -> str:
    bits = [f"run {rec.get('id')}", str(rec.get("outcome")), str(rec.get("start"))]
    git = rec.get("git") or {}
    if git.get("commit"):
        dirty = git.get("dirty") or any(m.get("dirty") for m in git.get("modules") or [])
        bits.append(f"commit {git['commit'][:10]}" + (" + uncommitted changes" if dirty else ""))
    if rec.get("divergent"):
        bits.append(f"divergent: {json.dumps(rec.get('cli_overrides'))}")
    return f"{label}: " + ", ".join(bits) + extra


def diff(project: Project, a: str, b: str, recorded: bool = False) -> str:
    if project.exists(a) and project.exists(b):
        if not recorded:
            ra, rb = resolve(project, a), resolve(project, b)
            (va, aa), (vb, ab) = _rules_now(project, a), _rules_now(project, b)
            cat, _amb = scripts.shared_rules_catalog(project)
            sa = scripts.effective_summary(project, ra, catalog=cat)
            sb = scripts.effective_summary(project, rb, catalog=cat)
            return _render(a, b, ra.config, rb.config, va, vb, aa, ab, scripts_a=sa, scripts_b=sb)
        recs = {}
        for n in (a, b):
            files = runs.list_records(project.workdir(n))
            if not files:
                raise SnakemoltError(f"{n} has no recorded run (results/{n}/.runs/ is empty).")
            recs[n] = runs.load_record(files[-1])
        compare_text, fp_note = _fingerprint_note(
            a, b, recs[a].get("fingerprint_version"), recs[b].get("fingerprint_version")
        )
        cmp_s, cmp_sd, s_note = _script_fingerprint_note(
            a, b, recs[a].get("scripts"), recs[b].get("scripts"),
            recs[a].get("script_fingerprint_version"), recs[b].get("script_fingerprint_version"),
        )
        return _render(a, b, recs[a].get("config") or {}, recs[b].get("config") or {},
                       recs[a].get("rule_versions") or {}, recs[b].get("rule_versions") or {},
                       recs[a].get("added_rules"), recs[b].get("added_rules"),
                       header=[_record_header(a, recs[a]), _record_header(b, recs[b])],
                       compare_text=compare_text, fingerprint_note=fp_note,
                       scripts_a=recs[a].get("scripts"), scripts_b=recs[b].get("scripts"),
                       compare_scripts=cmp_s, compare_script_digest=cmp_sd, script_note=s_note)
    if recorded:
        raise SnakemoltError("--recorded compares two analyses' last runs; give two analysis names.")
    found = []
    for x in (a, b):
        t = find_writer(project, x)
        if t.record is None or t.problem:
            raise SnakemoltError(f"Cannot confirm the producer of {x}:\n" + trace(project, x))
        found.append(t)
    ta, tb = found
    la, lb = ta.label(), tb.label()
    compare_text, fp_note = _fingerprint_note(
        la, lb, ta.record.get("fingerprint_version"), tb.record.get("fingerprint_version")
    )
    cmp_s, cmp_sd, s_note = _script_fingerprint_note(
        la, lb, ta.record.get("scripts"), tb.record.get("scripts"),
        ta.record.get("script_fingerprint_version"), tb.record.get("script_fingerprint_version"),
    )
    return _render(la, lb, ta.record.get("config") or {}, tb.record.get("config") or {},
                   ta.record.get("rule_versions") or {}, tb.record.get("rule_versions") or {},
                   ta.record.get("added_rules"), tb.record.get("added_rules"),
                   header=[_record_header(f"{la} written by", ta.record, ta.inherited_note()),
                           _record_header(f"{lb} written by", tb.record, tb.inherited_note())],
                   producers=(str(ta.writer.get("rule")), str(tb.writer.get("rule"))),
                   compare_text=compare_text, fingerprint_note=fp_note,
                   scripts_a=ta.record.get("scripts"), scripts_b=tb.record.get("scripts"),
                   compare_scripts=cmp_s, compare_script_digest=cmp_sd, script_note=s_note)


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
    problem: str | None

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
    for f, rec, writer, inherited in runs.latest_writers(wd):
        if writer["path"] == out:
            problem = ("Snakemake marks this output incomplete" if incomplete
                       else runs.writer_problem(wd / out, writer, meta))
            return Trace(analysis, out, rec, f, writer, meta, inherited, problem)
    return Trace(analysis, out, None, None, None, meta, False, "no recorded writer")


def trace(project: Project, path: str) -> str:
    t = find_writer(project, path)
    wd = project.workdir(t.analysis)
    path = wd / t.output
    now = "" if path.exists() else "  (a broken link now)" if path.is_symlink() else "  (the file does not exist now)"
    out = [f"{t.label()}{now}"]
    if t.record is None:
        if t.metadata:
            out.append(
                f"  No run record covers it. Snakemake metadata lists rule {t.metadata.get('rule')}. "
                "The producer is unknown."
            )
        else:
            out.append("  No run record and no Snakemake metadata: no evidence that Snakemake produced it here.")
    else:
        rec, w = t.record, t.writer
        if t.problem:
            out.append("  writer state: unknown")
            out.append(f"  warning: {t.problem}.")
            label = "last recorded run for this path"
        else:
            out.append("  writer state: recorded (matches Snakemake metadata and output stamp)")
            label = "run"
        out.append(f"  rule: {w.get('rule')}, recorded {w.get('starttime')} -> {w.get('endtime')}")
        ws = w.get("script")
        if isinstance(ws, dict) and ws.get("owner") != "shared":
            out.append(f"  script: {ws.get('path')} (owner: {ws.get('owner')}, sha256: {(ws.get('sha256') or '?')[:12]})")
        out.append("  " + _record_header(label, rec, t.inherited_note() if not t.problem else ""))
        out.append(f"  record: {project.rel(t.record_path)}")
        if rec.get("nolock"):
            out.append("  note: the run used --nolock.")
        git = rec.get("git") or {}
        if git.get("patch"):
            out.append(f"  uncommitted changes at run time: {project.rel(t.record_path.with_name(git['patch']))}")
        v = rec.get("versions") or {}
        out.append(f"  Snakemake {v.get('snakemake')}, Snakemolt {v.get('snakemolt')}"
                   + ("" if v.get("checked", True) else " (version check skipped)"))
        if git.get("patch_truncated"):
            out.append("  warning: project patch exceeds the capture limit.")
        if git.get("patch_error"):
            out.append(f"  warning: failed to capture project patch: {git['patch_error']}")
        for module in git.get("modules", []):
            if module.get("patch"):
                patch = project.rel(t.record_path.with_name(module["patch"]))
                out.append(f"  uncommitted changes in {module['path']}: {patch}")
            if module.get("patch_truncated") or module.get("patch_error"):
                out.append(f"  warning: incomplete patch for {module['path']}.")
    return "\n".join(out) + "\n"
