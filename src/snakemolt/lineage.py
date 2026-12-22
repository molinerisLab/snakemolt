"""Tracked lineage files: ``config/lineage/<A>.yaml``.

They hold the derivation baseline (the parent's effective configuration, the Git blobs of the
override files in its chain, and optional versioned per-ancestor evidence when the child was
derived) plus freeze and promote events. The current parent lives in ``config/<A>.yaml``
(``parent:``); ``check`` verifies the two agree.
"""

from __future__ import annotations

import copy
import datetime as dt
import re
from pathlib import Path

from . import __version__, gitutil, overrides, scripts, yamlio
from .errors import SnakemoltError
from .naming import NAME_RE, RESERVED_NAMES
from .project import Project
from .resolve import Resolved, parse_analysis, pointer, resolve

SCHEMA_VERSION = 1
EVIDENCE_VERSION = 1

_COMMIT_RE = re.compile(r"^[0-9a-f]{40}\Z")


def today() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def load(project: Project, name: str) -> dict | None:
    lineage_path = project.lineage_file(name)
    return yamlio.load(lineage_path) if lineage_path.is_file() else None


def empty(name: str) -> dict:
    return {"schema_version": SCHEMA_VERSION, "analysis": name, "derived": None, "events": []}


def _content_blob(root, input_path):
    """Git blob id of ``f``'s actual content (following file and directory symlinks in POSIX order)."""
    if gitutil.is_repo(root):
        top = gitutil.toplevel(root)
        _entries, final, link_error = gitutil.resolve_chain(top, input_path)
        if link_error is None and final is not None and gitutil.in_tree(top, final):
            owner = gitutil.owning_repo(top, final)
            return gitutil.blob_id(owner, final)
        return None
    return gitutil.blob_id(root, input_path)


def snapshot_ancestor_state(
    project: Project,
    resolved: Resolved,
    plan: overrides.OverridePlan,
    bindings: dict[str, scripts.Binding],
    *,
    texts: dict[Path, str | None] | None = None,
    include_config: bool = True,
) -> dict:
    """Normalized state of one ancestor used in baseline evidence and selective promotion events."""
    version_blocks = overrides.version_blocks(plan, texts=texts)
    added_blocks = overrides.added_blocks(plan, texts=texts)
    versions = {
        root: [
            [version.name, version.analysis, overrides.fingerprint(rule_text)]
            for version, (_version_name, rule_text) in zip(plan.versions[root], version_blocks[root])
        ]
        for root in sorted(plan.versions)
    }
    added = {
        name: {"analysis": analysis, "fingerprint": overrides.fingerprint(added_blocks[name])}
        for name, analysis, _rules_path in sorted(plan.new_rules, key=lambda x: x[0])
    }
    origins = {
        pointer(config_path): origin
        for config_path, origin in sorted(
            resolved.origins.items(), key=lambda origin_entry: [str(segment) for segment in origin_entry[0]]
        )
    }
    scripts_evidence = {
        root: {"owner": binding.owner, "path": project.rel(binding.abs_path), "sha256": binding.sha256}
        for root, binding in sorted(bindings.items())
    }
    entry: dict = {
        "frozen": resolved.frozen,
        "parent": resolved.parent,
        "chain": list(resolved.chain),
        "origins": origins,
        "rule_versions": versions,
        "added_rules": added,
        "scripts": scripts_evidence,
    }
    if include_config:
        entry["config"] = copy.deepcopy(resolved.config)
    else:
        entry["config_ref"] = "baseline.config"
    return entry


def _build_evidence(project: Project, parent: Resolved) -> dict:
    shared = scripts.shared_rules_evidence(project)
    ancestors: dict[str, dict] = {}
    for ancestor_name in parent.chain:
        ancestor_resolved = parent if ancestor_name == parent.name else resolve(project, ancestor_name)
        ancestor_plan = overrides.plan(project, ancestor_resolved)
        ancestor_bindings = scripts.resolve_bindings(project, ancestor_resolved)
        ancestors[ancestor_name] = snapshot_ancestor_state(
            project, ancestor_resolved, ancestor_plan, ancestor_bindings, include_config=(ancestor_name != parent.name),
        )
    return {"shared_rules": shared, "ancestors": ancestors}


def baseline(project: Project, parent: Resolved) -> dict:
    files = overrides.chain_files(project, parent)
    root = project.root
    return {
        "config": copy.deepcopy(parent.config),
        "chain": list(parent.chain),
        "overrides": {project.rel(source_path): _content_blob(root, source_path) for _, source_path in files},
        "evidence_version": EVIDENCE_VERSION,
        "evidence": _build_evidence(project, parent),
    }


def derived(project: Project, parent: Resolved, reuse: dict | None = None) -> dict:
    return {
        "parent": parent.name,
        "date": today(),
        "project_commit": gitutil.head(project.root),
        "snakemolt_version": __version__,
        "baseline": baseline(project, parent),
        "reuse": reuse,
    }


def event(project: Project, kind: str, **fields) -> dict:
    return {"type": kind, "date": today(), "commit": gitutil.head(project.root), **fields}


def dumps(data: dict) -> str:
    return "# Written by snakemolt: derivation baseline and lifecycle events. Do not edit.\n" + yamlio.dumps(data)


def ancestor_config_from_evidence(base: dict, ancestor_entry: dict) -> dict | None:
    if ancestor_entry.get("config_ref") == "baseline.config":
        config = base.get("config")
        return config if isinstance(config, dict) else None
    config = ancestor_entry.get("config")
    return config if isinstance(config, dict) else None


def reconstruct_commit_evidence(
    project: Project,
    commit: str | None,
    target_name: str,
    expected_parent: str | None,
    expected_chain: list[str] | None,
    expected_override_blobs: dict[str, str | None] | None,
    *,
    need_code: bool = False,
) -> tuple[dict | None, str | None]:
    """Reconstruct ``{"ancestor": ..., "shared_rules": ...}`` for a legacy derivation commit.

    Reads Git objects only (never modifies the working tree). Returns ``(data, None)`` on full
    verification or ``(None, reason)`` if any required object, symlink, submodule or recorded
    blob cannot be verified.
    """
    if not commit or not isinstance(commit, str) or not _COMMIT_RE.match(commit):
        return None, "legacy lineage record has no full Git commit SHA"
    if not gitutil.is_repo(project.root):
        return None, "project is not inside a Git repository"
    top = gitutil.toplevel(project.root)
    if gitutil.git(top, "cat-file", "-t", commit, check=False).strip() != "commit":
        return None, f"recorded commit {commit[:12]} is not present in this repository"
    prefix = gitutil.project_prefix(project.root)
    path_prefix = f"{prefix}/" if prefix else ""

    ls_tree_args = ["ls-tree", "-r", "-z", commit]
    if prefix:
        ls_tree_args += ["--", gitutil._literal_pathspec(prefix)]
    raw_tree = gitutil.git(top, *ls_tree_args, check=False)
    tree: dict[str, tuple[str, str]] = {}  # project-rel POSIX -> (mode, sha)
    for tree_entry in raw_tree.split("\0"):
        if not tree_entry or "\t" not in tree_entry:
            continue
        entry_metadata, path = tree_entry.split("\t", 1)
        parts = entry_metadata.split()
        if len(parts) < 3:
            continue
        mode, _object_type, blob_sha = parts[0], parts[1], parts[2]
        if path_prefix:
            if not path.startswith(path_prefix):
                continue
            rel = path[len(path_prefix):]
        else:
            rel = path
        tree[rel] = (mode, blob_sha)

    blob_cache: dict[str, bytes] = {}

    def has_submodule_or_symlink_prefix(rel: str) -> str | None:
        relative_path = Path(rel)
        for ancestor in (*reversed(relative_path.parents), relative_path):
            ancestor_path = ancestor.as_posix()
            if ancestor_path == ".":
                continue
            entry = tree.get(ancestor_path)
            if entry is not None:
                mode, _ = entry
                if mode == "120000":
                    return f"{ancestor_path} is a symlink at commit {commit[:12]} and cannot be verified statically"
                if mode == "160000":
                    return f"{ancestor_path} is a Git submodule at commit {commit[:12]} and cannot be verified statically"
        return None

    def read_blob(rel: str) -> tuple[bytes | None, str | None]:
        read_error = has_submodule_or_symlink_prefix(rel)
        if read_error:
            return None, read_error
        entry = tree.get(rel)
        if entry is None:
            return None, None
        mode, _sha = entry
        if mode not in ("100644", "100755"):
            return None, f"{rel} has unsupported mode {mode} at commit {commit[:12]}"
        if rel not in blob_cache:
            try:
                blob_cache[rel] = gitutil.show_bytes(top, commit, path_prefix + rel)
            except SnakemoltError as e:
                return None, str(e)
        return blob_cache[rel], None

    def read_required_text(rel: str) -> tuple[str | None, str | None]:
        data, read_error = read_blob(rel)
        if read_error:
            return None, read_error
        if data is None:
            return None, None
        try:
            return data.decode("utf-8"), None
        except UnicodeDecodeError:
            return None, f"{rel} at commit {commit[:12]} is not valid UTF-8"

    def loader(_project, name: str):
        rel = f"config/{name}.yaml"
        file_text, read_error = read_required_text(rel)
        if read_error:
            raise SnakemoltError(read_error)
        if file_text is None:
            raise SnakemoltError(f"missing {rel} at commit {commit[:12]}")
        return parse_analysis(name, yamlio.loads(file_text, source=f"{commit[:12]}:{rel}"), rel)

    def defaults_loader(_project):
        file_text, read_error = read_required_text("config/defaults.yaml")
        if read_error:
            raise SnakemoltError(read_error)
        if file_text is None:
            raise SnakemoltError(f"missing config/defaults.yaml at commit {commit[:12]}")
        return yamlio.loads(file_text, source=f"{commit[:12]}:config/defaults.yaml")

    try:
        if expected_parent:
            parent_resolved = resolve(project, expected_parent, loader=loader, defaults_loader=defaults_loader)
            if isinstance(expected_chain, list) and parent_resolved.chain != expected_chain:
                return None, (
                    f"chain of {expected_parent!r} at commit {commit[:12]} ({parent_resolved.chain}) "
                    f"does not match recorded chain ({expected_chain})"
                )
        target_resolved = resolve(project, target_name, loader=loader, defaults_loader=defaults_loader)
    except SnakemoltError as e:
        return None, str(e)

    if expected_parent and target_name not in parent_resolved.chain:
        return None, f"{target_name!r} was not on {expected_parent!r}'s chain at commit {commit[:12]}"

    # Verify recorded override blobs match the committed tree.
    if isinstance(expected_override_blobs, dict):
        for rel, expected_sha in expected_override_blobs.items():
            read_error = has_submodule_or_symlink_prefix(rel)
            if read_error:
                return None, read_error
            entry = tree.get(rel)
            committed_sha = entry[1] if entry is not None else None
            if expected_sha is None or committed_sha != expected_sha:
                return None, (
                    f"override file {rel} at commit {commit[:12]} does not match recorded blob "
                    f"(expected {expected_sha}, found {committed_sha})"
                )

    rule_texts: dict[Path, str | None] = {}
    overlay: dict[Path, str | bytes | None] = {}
    for ancestor in scripts.chain_analyses(target_resolved):
        rules_rel = f"workflow/rules/{ancestor}.smk"
        file_text, read_error = read_required_text(rules_rel)
        if read_error:
            return None, read_error
        rules_path = project.rules_file(ancestor)
        rule_texts[rules_path] = file_text
        overlay[rules_path] = file_text

        manifest_rel = f"workflow/analysis_scripts/{ancestor}/manifest.yaml"
        manifest_text, read_error = read_required_text(manifest_rel)
        if read_error:
            return None, read_error
        manifest_path = project.scripts_manifest(ancestor)
        overlay[manifest_path] = manifest_text
        if manifest_text is not None:
            try:
                manifest_bindings = scripts.parse_manifest(
                    manifest_text, project, ancestor, f"{commit[:12]}:{manifest_rel}"
                )
            except SnakemoltError as e:
                return None, str(e)
            for binding in manifest_bindings.values():
                script_rel = f"workflow/analysis_scripts/{ancestor}/{binding.rel_path}"
                script_bytes, read_error = read_blob(script_rel)
                if read_error:
                    return None, read_error
                if script_bytes is None:
                    return None, f"missing managed script {script_rel} at commit {commit[:12]}"
                overlay[binding.abs_path] = script_bytes

    target_plan = overrides.plan(project, target_resolved, texts=rule_texts)
    if target_plan.problems:
        return None, f"rule overrides of {target_name!r} at commit {commit[:12]} had problems: {'; '.join(target_plan.problems)}"
    try:
        target_bindings = scripts.resolve_bindings(project, target_resolved, overlay=overlay)
    except SnakemoltError as e:
        return None, str(e)

    shared_evidence: dict[str, dict] = {}
    submodule_dirs: list[str] = []
    if need_code:
        # Collect tracked workflow Snakefiles/.smk at commit.
        analyses_at_commit = {
            Path(rel).stem
            for rel, (mode, _sha) in tree.items()
            if rel.startswith("config/") and rel.count("/") == 1 and rel.endswith(".yaml")
            and Path(rel).stem not in RESERVED_NAMES and NAME_RE.match(Path(rel).stem)
            and mode in ("100644", "100755")
        }
        files_map: dict[str, str] = {}
        for rel, (mode, _sha) in sorted(tree.items()):
            if mode == "160000" and rel.startswith("workflow/"):
                submodule_dirs.append(rel)
                continue
            if not rel.startswith("workflow/"):
                continue
            relative_path = Path(rel)
            workflow_relative_path = Path(*relative_path.parts[1:])
            if any(part.startswith(".") for part in workflow_relative_path.parts) or workflow_relative_path.parts[0] in ("profiles", "analysis_scripts"):
                continue
            if (
                workflow_relative_path.parts[0] == "rules"
                and len(workflow_relative_path.parts) == 2
                and relative_path.stem in analyses_at_commit
            ):
                continue
            if relative_path.name == "Snakefile" or relative_path.suffix in (".smk", ".snakefile"):
                file_text, read_error = read_required_text(rel)
                if read_error:
                    return None, read_error
                if file_text is not None:
                    files_map[rel] = file_text

        def _bytes_reader(script_rel: str) -> bytes | None:
            data, read_error = read_blob(script_rel)
            return None if read_error else data

        shared_evidence = scripts.shared_rules_evidence(
            project, files_map=files_map, bytes_reader=_bytes_reader, analysis_names=analyses_at_commit,
        )

    ancestor_state = snapshot_ancestor_state(
        project, target_resolved, target_plan, target_bindings, texts=rule_texts, include_config=True
    )
    return {"ancestor": ancestor_state, "shared_rules": shared_evidence, "submodule_dirs": submodule_dirs}, None
