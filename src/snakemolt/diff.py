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


def _show(value) -> str:
    return "(unset)" if value is MISSING else json.dumps(value, default=str)


def _config_leaves(data, path=()):
    if isinstance(data, dict) and data:
        for key, value in data.items():
            yield from _config_leaves(value, path + (key,))
    elif path:
        yield path, data


def config_diff(a: dict, b: dict) -> list[tuple[str, object, object]]:
    left_leaves, right_leaves = dict(_config_leaves(a)), dict(_config_leaves(b))
    changes = []
    for path in sorted(set(left_leaves) | set(right_leaves), key=lambda p: [str(segment) for segment in p]):
        left_value, right_value = left_leaves.get(path, MISSING), right_leaves.get(path, MISSING)
        if not yamlio.values_equal(left_value, right_value):
            changes.append((pointer(path), left_value, right_value))
    return changes


def _rules_now(project: Project, name: str) -> tuple[dict[str, list[list[str]]], dict[str, str]]:
    """(override versions, added rules) of an analysis as its files define them now."""
    plan = overrides.plan(project, resolve(project, name))
    versions = {
        root: [[rule_name, overrides.fingerprint(rule_text)] for rule_name, rule_text in version_blocks]
        for root, version_blocks in overrides.version_blocks(plan).items()
    }
    return versions, {
        rule_name: overrides.fingerprint(rule_text)
        for rule_name, rule_text in overrides.added_blocks(plan).items()
    }


def rules_diff(a: dict, b: dict, compare_text: bool = True) -> list[tuple[str, str, str]]:
    """(rule, how A uses it, how B uses it) where the version chains or their texts differ."""
    changes = []
    for root in sorted(set(a) | set(b)):
        left_versions, right_versions = a.get(root) or [], b.get(root) or []
        if [left_version[0] for left_version in left_versions] != [
            right_version[0] for right_version in right_versions
        ]:
            format_chain = lambda versions: (
                " > ".join(version[0] for version in versions)
                if versions
                else f"{root} (shared rule)"
            )  # noqa: E731
            changes.append((root, format_chain(left_versions), format_chain(right_versions)))
        elif compare_text and left_versions != right_versions:
            differ = [
                left_version[0]
                for left_version, right_version in zip(left_versions, right_versions)
                if left_version != right_version
            ]
            changes.append((root, "same versions", f"different text in {', '.join(differ)}"))
    return changes


def added_diff(a: dict | None, b: dict | None, compare_text: bool = True) -> list[tuple[str, str, str]]:
    """(rule, A, B) for rules that only one side adds, or that both add with different text.

    None stands for a run record older than added-rule fingerprints: nothing is compared.
    """
    if a is None or b is None:
        return []
    changes = []
    for name in sorted(set(a) | set(b)):
        if name not in b:
            changes.append((name, "added", "(none)"))
        elif name not in a:
            changes.append((name, "(none)", "added"))
        elif compare_text and a[name] != b[name]:
            changes.append((name, "added", "added, different text"))
    return changes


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
    changes = []
    for root in sorted(set(a) | set(b)):
        left_script, right_script = a.get(root), b.get(root)
        if left_script is None or right_script is None:
            changes.append(
                (root, _fmt_script(left_script, compare_digest), _fmt_script(right_script, compare_digest))
            )
            continue
        same_loc = left_script.get("path") == right_script.get("path") and left_script.get(
            "owner"
        ) == right_script.get("owner")
        if not same_loc:
            changes.append(
                (root, _fmt_script(left_script, compare_digest), _fmt_script(right_script, compare_digest))
            )
        elif compare_digest and left_script.get("sha256") != right_script.get("sha256"):
            left_digest = (left_script.get("sha256") or "?")[:12]
            right_digest = (right_script.get("sha256") or "?")[:12]
            changes.append(
                (
                    root,
                    f"{left_script.get('owner')} ({left_script.get('path')}, {left_digest})",
                    f"different content ({right_digest})",
                )
            )
    return changes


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


def _render_comparison(
    title_a: str,
    title_b: str,
    left_config: dict,
    right_config: dict,
    left_versions: dict,
    right_versions: dict,
    left_added: dict | None = None,
    right_added: dict | None = None,
    header: list[str] | None = None,
    producers: tuple[str, str] | None = None,
    compare_text: bool = True,
    fingerprint_note: str | None = None,
    scripts_a: dict | None = None,
    scripts_b: dict | None = None,
    compare_scripts: bool = True,
    compare_script_digest: bool = True,
    script_note: str | None = None,
) -> str:
    """``add_a``/``add_b`` are None for a run record older than the added-rule fingerprints."""
    lines = list(header or [])
    config_changes = config_diff(left_config, right_config)
    rule_changes = rules_diff(left_versions, right_versions, compare_text=compare_text)
    added_rule_changes = added_diff(left_added, right_added, compare_text=compare_text)
    script_changes = (
        scripts_diff(scripts_a, scripts_b, compare_digest=compare_script_digest) if compare_scripts else []
    )
    producer_changes = producers if producers and producers[0] != producers[1] else None
    if producer_changes:
        lines.append(f"Producing rule ({title_a} | {title_b}): {producer_changes[0]} | {producer_changes[1]}")
    if config_changes:
        lines.append(f"Configuration ({title_a} | {title_b}):")
        lines += [
            f"  {config_pointer}: {_show(left_value)} | {_show(right_value)}"
            for config_pointer, left_value, right_value in config_changes
        ]
    if rule_changes:
        lines.append(f"Rules ({title_a} | {title_b}):")
        lines += [f"  {root}: {left_value} | {right_value}" for root, left_value, right_value in rule_changes]
    if added_rule_changes:
        lines.append(f"Added rules ({title_a} | {title_b}):")
        lines += [f"  {name}: {left_value} | {right_value}" for name, left_value, right_value in added_rule_changes]
    if script_changes:
        lines.append(f"Scripts ({title_a} | {title_b}):")
        lines += [f"  {root}: {left_value} | {right_value}" for root, left_value, right_value in script_changes]
    if not (config_changes or rule_changes or added_rule_changes or script_changes or producer_changes):
        lines.append(f"No differences in configuration or rule versions between {title_a} and {title_b}.")
    old = [title for title, added in ((title_a, left_added), (title_b, right_added)) if added is None]
    if old:
        lines.append(
            f"Note: the run record of {' and '.join(old)} predates added-rule fingerprints; "
            "rules an analysis adds are not compared."
        )
    if not compare_text:
        lines.append(
            fingerprint_note
            or f"Note: the run records of {title_a} and {title_b} use different rule-fingerprint "
            "formats; rule names are compared, but rule text hashes are not."
        )
    if script_note:
        lines.append(script_note)
    return "\n".join(lines) + "\n"


def _record_header(label: str, rec: dict, extra: str = "") -> str:
    bits = [f"run {rec.get('id')}", str(rec.get("outcome")), str(rec.get("start"))]
    git = rec.get("git") or {}
    if git.get("commit"):
        dirty = git.get("dirty") or any(submodule.get("dirty") for submodule in git.get("modules") or [])
        bits.append(f"commit {git['commit'][:10]}" + (" + uncommitted changes" if dirty else ""))
    if rec.get("divergent"):
        bits.append(f"divergent: {json.dumps(rec.get('cli_overrides'))}")
    return f"{label}: " + ", ".join(bits) + extra


def diff(project: Project, a: str, b: str, recorded: bool = False) -> str:
    if project.exists(a) and project.exists(b):
        if not recorded:
            left_analysis, right_analysis = resolve(project, a), resolve(project, b)
            (left_versions, left_added), (right_versions, right_added) = (
                _rules_now(project, a),
                _rules_now(project, b),
            )
            rule_catalog, _amb = scripts.shared_rules_catalog(project)
            left_scripts = scripts.effective_summary(project, left_analysis, catalog=rule_catalog)
            right_scripts = scripts.effective_summary(project, right_analysis, catalog=rule_catalog)
            return _render_comparison(
                a,
                b,
                left_analysis.config,
                right_analysis.config,
                left_versions,
                right_versions,
                left_added,
                right_added,
                scripts_a=left_scripts,
                scripts_b=right_scripts,
            )
        records = {}
        for analysis_name in (a, b):
            files = runs.list_records(project.workdir(analysis_name))
            if not files:
                raise SnakemoltError(
                    f"{analysis_name} has no recorded run (results/{analysis_name}/.runs/ is empty)."
                )
            records[analysis_name] = runs.load_record(files[-1])
        compare_text, fingerprint_note = _fingerprint_note(
            a, b, records[a].get("fingerprint_version"), records[b].get("fingerprint_version")
        )
        compare_scripts, compare_digests, script_note = _script_fingerprint_note(
            a,
            b,
            records[a].get("scripts"),
            records[b].get("scripts"),
            records[a].get("script_fingerprint_version"),
            records[b].get("script_fingerprint_version"),
        )
        return _render_comparison(
            a,
            b,
            records[a].get("config") or {},
            records[b].get("config") or {},
            records[a].get("rule_versions") or {},
            records[b].get("rule_versions") or {},
            records[a].get("added_rules"),
            records[b].get("added_rules"),
            header=[_record_header(a, records[a]), _record_header(b, records[b])],
            compare_text=compare_text,
            fingerprint_note=fingerprint_note,
            scripts_a=records[a].get("scripts"),
            scripts_b=records[b].get("scripts"),
            compare_scripts=compare_scripts,
            compare_script_digest=compare_digests,
            script_note=script_note,
        )
    if recorded:
        raise SnakemoltError("--recorded compares two analyses' last runs; give two analysis names.")
    found = []
    for output_path in (a, b):
        output_trace = find_writer(project, output_path)
        if output_trace.record is None or output_trace.problem:
            raise SnakemoltError(f"Cannot confirm the producer of {output_path}:\n" + trace(project, output_path))
        found.append(output_trace)
    left_trace, right_trace = found
    left_label, right_label = left_trace.label(), right_trace.label()
    compare_text, fingerprint_note = _fingerprint_note(
        left_label,
        right_label,
        left_trace.record.get("fingerprint_version"),
        right_trace.record.get("fingerprint_version"),
    )
    compare_scripts, compare_digests, script_note = _script_fingerprint_note(
        left_label,
        right_label,
        left_trace.record.get("scripts"),
        right_trace.record.get("scripts"),
        left_trace.record.get("script_fingerprint_version"),
        right_trace.record.get("script_fingerprint_version"),
    )
    return _render_comparison(
        left_label,
        right_label,
        left_trace.record.get("config") or {},
        right_trace.record.get("config") or {},
        left_trace.record.get("rule_versions") or {},
        right_trace.record.get("rule_versions") or {},
        left_trace.record.get("added_rules"),
        right_trace.record.get("added_rules"),
        header=[
            _record_header(f"{left_label} written by", left_trace.record, left_trace.inherited_note()),
            _record_header(f"{right_label} written by", right_trace.record, right_trace.inherited_note()),
        ],
        producers=(str(left_trace.writer.get("rule")), str(right_trace.writer.get("rule"))),
        compare_text=compare_text,
        fingerprint_note=fingerprint_note,
        scripts_a=left_trace.record.get("scripts"),
        scripts_b=right_trace.record.get("scripts"),
        compare_scripts=compare_scripts,
        compare_script_digest=compare_digests,
        script_note=script_note,
    )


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
    for candidate in candidates:
        candidate = Path(os.path.abspath(candidate))
        for base in (Path(os.path.abspath(project.results_dir)), results):
            if base in candidate.parents:
                rel = candidate.relative_to(base)
                if len(rel.parts) >= 2:
                    return rel.parts[0], Path(*rel.parts[1:]).as_posix()
    raise SnakemoltError(
        f"{path} is not inside an analysis working directory (results/<analysis>/...)."
    )


def find_writer(project: Project, path: str) -> Trace:
    analysis, output_path = locate(project, path)
    workdir = project.workdir(analysis)
    if not workdir.is_dir():
        raise SnakemoltError(f"results/{analysis} does not exist.")
    meta = next(
        (record for metadata_path, record in runs.metadata_records(workdir) if metadata_path == output_path),
        None,
    )
    incomplete = output_path in set(runs.incomplete_outputs(workdir))
    for record_path, record, writer, inherited in runs.latest_writers(workdir):
        if writer["path"] == output_path:
            problem = ("Snakemake marks this output incomplete" if incomplete
                       else runs.writer_problem(workdir / output_path, writer, meta))
            return Trace(analysis, output_path, record, record_path, writer, meta, inherited, problem)
    return Trace(analysis, output_path, None, None, None, meta, False, "no recorded writer")


def trace(project: Project, path: str) -> str:
    output_trace = find_writer(project, path)
    workdir = project.workdir(output_trace.analysis)
    path = workdir / output_trace.output
    now = "" if path.exists() else "  (a broken link now)" if path.is_symlink() else "  (the file does not exist now)"
    lines = [f"{output_trace.label()}{now}"]
    if output_trace.record is None:
        if output_trace.metadata:
            lines.append(
                f"  No run record covers it. Snakemake metadata lists rule {output_trace.metadata.get('rule')}. "
                "The producer is unknown."
            )
        else:
            lines.append("  No run record and no Snakemake metadata: no evidence that Snakemake produced it here.")
    else:
        record, writer = output_trace.record, output_trace.writer
        if output_trace.problem:
            lines.append("  writer state: unknown")
            lines.append(f"  warning: {output_trace.problem}.")
            label = "last recorded run for this path"
        else:
            lines.append("  writer state: recorded (matches Snakemake metadata and output stamp)")
            label = "run"
        lines.append(f"  rule: {writer.get('rule')}, recorded {writer.get('starttime')} -> {writer.get('endtime')}")
        writer_script = writer.get("script")
        if isinstance(writer_script, dict) and writer_script.get("owner") != "shared":
            lines.append(
                f"  script: {writer_script.get('path')} (owner: {writer_script.get('owner')}, sha256: {(writer_script.get('sha256') or '?')[:12]})"
            )
        lines.append(
            "  "
            + _record_header(label, record, output_trace.inherited_note() if not output_trace.problem else "")
        )
        lines.append(f"  record: {project.rel(output_trace.record_path)}")
        if record.get("nolock"):
            lines.append("  note: the run used --nolock.")
        git = record.get("git") or {}
        if git.get("patch"):
            lines.append(
                f"  uncommitted changes at run time: {project.rel(output_trace.record_path.with_name(git['patch']))}"
            )
        versions = record.get("versions") or {}
        lines.append(
            f"  Snakemake {versions.get('snakemake')}, Snakemolt {versions.get('snakemolt')}"
            + ("" if versions.get("checked", True) else " (version check skipped)")
        )
        if git.get("patch_truncated"):
            lines.append("  warning: project patch exceeds the capture limit.")
        if git.get("patch_error"):
            lines.append(f"  warning: failed to capture project patch: {git['patch_error']}")
        for module in git.get("modules", []):
            if module.get("patch"):
                patch = project.rel(output_trace.record_path.with_name(module["patch"]))
                lines.append(f"  uncommitted changes in {module['path']}: {patch}")
            if module.get("patch_truncated") or module.get("patch_error"):
                lines.append(f"  warning: incomplete patch for {module['path']}.")
    return "\n".join(lines) + "\n"
