"""Lifecycle commands. Each runs inside a :class:`~snakemolt.txn.Transaction` and commits nothing.

They return an :class:`Outcome` listing the tracked files they changed and a suggested commit.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from . import REPOSITORY, __version__, gitutil, lineage, overrides, scripts, yamlio
from .errors import SnakemoltError
from .input_links import link_inputs, main_project
from .naming import check_name
from .project import SETTINGS_FILE, Project
from .resolve import Resolved, read_analysis, resolve
from .txn import Transaction

DEFAULT_SNAKEMAKE_PIN = "9.27.2"


@dataclass
class Outcome:
    message: str
    changed: list[Path] = field(default_factory=list)
    commit_message: str | None = None
    notes: list[str] = field(default_factory=list)

    def suggestion(self, project: Project) -> str | None:
        if not self.changed or not self.commit_message:
            return None
        files = " ".join(_shell_quote(project.rel(entry_path)) for entry_path in self.changed)
        return f"git add {files} && git commit -m {_shell_quote(self.commit_message)}"


def _shell_quote(argument: str) -> str:
    import shlex

    return shlex.quote(argument)


# --- init ------------------------------------------------------------------------------


def _snakemake_pin() -> str:
    try:
        import snakemake

        return snakemake.__version__
    except Exception:
        return DEFAULT_SNAKEMAKE_PIN


def init(dest: Path, example: bool = False, name: str | None = None) -> Outcome:
    dest = Path(dest).resolve()
    if dest.exists() and any(entry_path.name != ".git" for entry_path in dest.iterdir()):
        raise SnakemoltError(f"{dest} is not empty.")
    name = name or dest.name
    values = {
        "@@PROJECT@@": name,
        "@@SNAKEMOLT_VERSION@@": __version__,
        "@@SNAKEMAKE_VERSION@@": _snakemake_pin(),
        "@@SNAKEMOLT_REPO@@": REPOSITORY,
    }
    skeleton = resources.files("snakemolt") / "skeleton"
    layers = [skeleton / "base"] + ([skeleton / "example"] if example else [])
    dest.mkdir(parents=True, exist_ok=True)
    for layer in layers:
        _copy_tree(Path(str(layer)), dest, values)
    from .docs import build as build_docs

    build_docs(Project(dest))  # the reference pages are tracked, so CI's 'docs check' passes
    notes = []
    if not gitutil.is_repo(dest):
        gitutil.git(dest, "init", "-q", "-b", "main")
        notes.append("Created a Git repository.")
    return Outcome(
        f"Created Snakemolt project {name!r} in {dest}" + (" with the example workflow." if example else "."),
        changed=[dest],
        commit_message="Snakemolt project skeleton",
        notes=notes,
    )


def _copy_tree(source: Path, dest: Path, values: dict) -> None:
    for source_path in sorted(source.rglob("*")):
        rel = source_path.relative_to(source)
        if "__pycache__" in rel.parts or source_path.name == ".DS_Store":
            continue
        target = dest / rel
        if source_path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        data = source_path.read_bytes()
        try:
            text = data.decode()
            for placeholder, replacement in values.items():
                text = text.replace(placeholder, replacement)
            target.write_text(text)
        except UnicodeDecodeError:
            target.write_bytes(data)
        shutil.copymode(source_path, target)


# --- helpers -----------------------------------------------------------------------------


def link_workdir(project: Project, name: str, destination: Path) -> None:
    """Entry points of a working directory (they are links, never copies of the definition)."""
    for entry, target in project.workdir_links(name).items():
        (destination / entry).symlink_to(target)


def ensure_unused(project: Project, name: str) -> None:
    check_name(name)
    taken = [
        candidate_path
        for candidate_path in (
            project.analysis_file(name),
            project.lineage_file(name),
            project.rules_file(name),
            project.scripts_dir(name),
            project.workdir(name),
        )
        if candidate_path.exists() or candidate_path.is_symlink()
    ]
    if taken:
        hint = " (A project rule file workflow/rules/<name>.smk also reserves the name.)"
        if project.exists(name) and not project.workdir(name).exists():
            hint = (f" To create its working directory (a clone has no results/), run "
                    f"'snakemolt restore {name}'.")
        raise SnakemoltError(
            f"Name {name!r} is already used: "
            + ", ".join(project.rel(candidate_path) for candidate_path in taken)
            + "."
            + hint
        )


def files_read_by(project: Project, resolved: Resolved) -> list[Path]:
    """Tracked files that determine an analysis's effective configuration and overrides."""
    files = [project.analysis_file(analysis_name) for analysis_name in resolved.chain]
    if resolved.base == "defaults":
        files.append(project.defaults_file)
    files += [rules_path for _, rules_path in overrides.candidate_files(project, resolved)]  # deleted ones too
    files += scripts.candidate_files(project, resolved)
    return files


# --- restore -----------------------------------------------------------------------------


def worktree_notes(project: Project) -> list[str]:
    """Best-effort setup after commit. Never replace a local cache; link user data only in workspaces."""
    notes = []
    try:
        main_worktree = gitutil.main_worktree(project.root)
        if main_worktree is None:
            return notes
        main = main_project(project)
        if main is not None:
            linked = link_inputs(main, project)
            if linked:
                notes.append(f"Linked inputs of the main project: {', '.join(linked)}.")
        elif (main_worktree / "data").is_dir() and not os.path.lexists(project.root / "data"):
            notes.append(
                f"Inputs in {main_worktree / 'data'} are not linked automatically. "
                "Make them available at the configured paths if needed."
            )
        local = project.state_dir / "envs"
        if not os.path.lexists(local):
            shared = Project(main_worktree).state_dir / "envs"
            shared.mkdir(parents=True, exist_ok=True)
            local.symlink_to(os.path.relpath(shared, local.parent), target_is_directory=True)
            notes.append(f"Linked .snakemolt/envs to {shared}.")
    except (OSError, SnakemoltError, RuntimeError) as e:
        notes.append(f"Warning: could not share files with the main checkout: {e}")
    return notes


_NO_ANALYSES = "No analyses yet: create one with 'snakemolt new <name>'."


def _analyses_to_restore(project: Project, names: list[str] | None) -> list[str]:
    for name in names or []:
        check_name(name)
        if not project.exists(name):
            raise SnakemoltError(f"Analysis {name!r} does not exist (no {project.rel(project.analysis_file(name))}).")
    return list(dict.fromkeys(names or project.analyses()))


def _restore_results(project: Project, names: list[str] | None, method: str,
                     source: Project, dry_run: bool) -> Outcome:
    from . import reuse

    def select() -> list[str]:
        wanted = _analyses_to_restore(project, names)
        for name in wanted:
            if os.path.lexists(project.workdir(name)):
                raise SnakemoltError(f"results/{name} already exists. Restore with reuse needs a fresh directory.")
            reuse.require_source(project, name, source)
        return wanted

    if dry_run:
        wanted = select()
        reports = [reuse.report(project, analysis_name, method, source) for analysis_name in wanted]
        return Outcome("\n".join(reports) or _NO_ANALYSES)
    notes = []
    transfer = reuse.make_reuse(method, source)
    with Transaction(project, " ".join(["restore", *(names or [])])) as transaction:
        wanted = select()  # after crash recovery, before staging any analysis
        for name in wanted:
            stage = transaction.stage_workdir(name)
            reuse_info = transfer(project, name, name, stage)
            link_workdir(project, name, stage)
            notes.append(f"Created results/{name}/ by {method} ({reuse_info['files']} files, "
                         f"{reuse.human(reuse_info['bytes'])}, {reuse_info['metadata_records']} metadata records).")
            if reuse_info.get("note"):
                notes.append(reuse_info["note"])
            if reuse_info.get("warning"):
                notes.append("Warning: " + reuse_info["warning"])
    if not wanted:
        return Outcome(_NO_ANALYSES)
    return Outcome("Restored " + ", ".join(wanted) + ".", notes=notes + worktree_notes(project))


def restore(project: Project, names: list[str] | None = None, *, method: str | None = None,
            source_project: Project | None = None, dry_run: bool = False) -> Outcome:
    """Create missing working directories of tracked analyses, e.g. in a fresh clone.

    ``results/`` is not tracked, so a clone has the analyses' files but none of their working
    directories. Plain restore only repairs links. Reuse requires absent targets
    and stages all selected analyses together.
    """
    if method or source_project or dry_run:
        if not method or not source_project or source_project.root.samefile(project.root):
            raise SnakemoltError("Restoring results needs a reuse mode and --from DIR in a different checkout.")
        return _restore_results(project, names, method, source_project, dry_run)
    created, relinked = [], []
    with Transaction(project, " ".join(["restore", *(names or [])])) as transaction:
        wanted = _analyses_to_restore(project, names)  # after crash recovery, which can add or remove some
        for analysis_name in wanted:
            if not project.workdir(analysis_name).exists() and not project.workdir(analysis_name).is_symlink():
                link_workdir(project, analysis_name, transaction.stage_workdir(analysis_name))
                created.append(analysis_name)
    if not wanted:
        return Outcome(_NO_ANALYSES)
    for analysis_name in wanted:
        workdir = project.workdir(analysis_name)
        if analysis_name in created or not workdir.is_dir():
            continue
        links = project.workdir_links(analysis_name)
        missing = [
            link_name
            for link_name in links
            if not (workdir / link_name).exists() and not (workdir / link_name).is_symlink()
        ]
        for link_name in missing:
            (workdir / link_name).symlink_to(links[link_name])
        if missing:
            relinked.append(f"results/{analysis_name}/ ({', '.join(missing)})")
    parts = []
    if created:
        parts.append(
            "Created "
            + ", ".join(f"results/{analysis_name}/" for analysis_name in created)
            + ": no outputs yet, the first run builds them."
        )
    if relinked:
        parts.append("Added missing links in " + "; ".join(relinked) + ".")
    return Outcome(" ".join(parts) or "Every analysis already has its working directory.",
                   notes=worktree_notes(project))


# --- new / derive ------------------------------------------------------------------------


def new(project: Project, name: str) -> Outcome:
    check_name(name)
    with Transaction(project, f"new {name}") as transaction:  # recovers a crashed operation first
        ensure_unused(project, name)
        transaction.require_repo()
        config_path = project.analysis_file(name)
        transaction.write(
            config_path, f"# Analysis {name}: only the settings that differ from config/defaults.yaml.\n"
        )
        stage = transaction.stage_workdir(name)
        link_workdir(project, name, stage)
    return Outcome(
        f"Created analysis {name!r}: {project.rel(config_path)} and results/{name}/.",
        changed=[config_path],
        commit_message=f"New analysis {name}",
        notes=worktree_notes(project),
    )


def derive(project: Project, parent: str, child: str, reuse=None) -> Outcome:
    """Create a live child of ``parent``. Without ``reuse`` it starts with no outputs."""
    check_name(child)
    with Transaction(project, f"derive {parent} {child}") as transaction:  # recovers a crashed operation first
        read_analysis(project, parent)  # exists?
        ensure_unused(project, child)
        resolved_parent = resolve(project, parent)
        transaction.require_clean(files_read_by(project, resolved_parent))
        config_path = project.analysis_file(child)
        lineage_path = project.lineage_file(child)
        reuse_info = None
        stage = transaction.stage_workdir(child)
        if reuse is not None:
            reuse_info = reuse(project, parent, child, stage)
        link_workdir(project, child, stage)
        data = lineage.empty(child)
        notes = []
        if reuse_info and reuse_info.get("note"):
            notes.append(reuse_info.pop("note"))
        if reuse_info and reuse_info.get("warning"):
            notes.append("Warning: " + reuse_info.pop("warning"))
        data["derived"] = lineage.derived(project, resolved_parent, reuse=reuse_info)
        transaction.write(
            config_path,
            yamlio.dumps({"parent": parent}) + f"# Settings of {child} that differ from {parent}:\n",
        )
        transaction.write(lineage_path, lineage.dumps(data))
    if reuse_info:
        from .reuse import human

        reuse_description = (
            f", reusing {parent}'s results by {reuse_info['method']} ({reuse_info['files']} files, "
            f"{human(reuse_info['bytes'])}, {reuse_info['metadata_records']} metadata records)"
        )
    else:
        reuse_description = ", with no outputs"
    return Outcome(
        f"Derived {child!r} from {parent!r}{reuse_description}.",
        changed=[config_path, lineage_path],
        commit_message=f"Derive {child} from {parent}",
        notes=notes + worktree_notes(project),
    )


# --- freeze ------------------------------------------------------------------------------


def _leaf_pointers(data, path=()) -> list[str]:
    from .resolve import pointer

    if isinstance(data, dict) and data:
        pointers = []
        for key, value in data.items():
            pointers += _leaf_pointers(value, path + (key,))
        return pointers
    return [pointer(path)] if path else []


def snapshot_text(name: str, resolved: Resolved, date: str) -> str:
    source = f"from {resolved.parent}" if resolved.parent else "from config/defaults.yaml"
    head = (
        f"# Frozen snapshot of analysis {name}, taken {date} {source}.\n"
        "# It holds the full configuration: defaults and parent changes no longer apply.\n"
        "# Edit it only to correct a value or to add a key that newer workflow code requires\n"
        "# ('snakemolt check' names them).\n"
    )
    from . import yamlio

    return head + yamlio.dumps({"frozen_from": resolved.parent, **resolved.config})


def live_children(project: Project, name: str, *, strict: bool = False) -> list[str]:
    children = []
    for analysis_name in project.analyses():
        try:
            analysis_file = read_analysis(project, analysis_name)
        except SnakemoltError:
            if strict:
                raise
            continue
        if analysis_file.parent == name or (
            strict
            and analysis_file.parent
            and project.analysis_file(analysis_file.parent).is_file()
            and project.analysis_file(analysis_file.parent).samefile(project.analysis_file(name))
        ):
            children.append(analysis_name)
    return children


@dataclass
class FreezeChanges:
    writes: dict  # Path -> text: the snapshot config and, if anything is copied, the rules file
    event: dict  # fields of the lineage event (without type/date/commit)
    stats: dict = field(default_factory=dict)  # Path -> {"mode", "mtime_ns"} of copied scripts


def freeze_changes(project: Project, name: str, resolved: Resolved, plan, analysis_file) -> FreezeChanges:
    """What freezing ``name`` writes, computed from its current (pre-change) state."""
    writes = {project.analysis_file(name): snapshot_text(name, resolved, lineage.today())}
    files = overrides.chain_files(project, resolved)
    rules_text = overrides.frozen_rules_text(project, name, files, resolved.parent)
    if rules_text is not None:
        rules_path = project.rules_file(name)
        broken = overrides.analyze([(name, rules_path)], project=project, texts={rules_path: rules_text}).problems
        if broken:
            raise SnakemoltError(
                f"Freezing {name} would leave {project.rel(rules_path)} unusable:\n"
                + "\n".join(f"  {problem}" for problem in broken)
                + f"\nCheck how {project.rel(rules_path)} is laid out (its '#: @module:' block, then the rules)."
            )
        writes[rules_path] = rules_text
    script_writes, copied_scripts, script_stats = scripts.freeze_script_changes(project, name, resolved)
    writes.update(script_writes)
    event = dict(
        frozen_from=resolved.parent,
        keys=_leaf_pointers(analysis_file.data),
        rules=sorted(
            {
                version.name
                for versions in plan.versions.values()
                for version in versions
                if version.analysis == name
            }
            | {rule_name for rule_name, owner, _ in plan.new_rules if owner == name}
        ),
        copied=[project.rel(rules_path) for owner, rules_path in files if owner != name],
        **({"copied_scripts": copied_scripts} if copied_scripts else {}),
    )
    return FreezeChanges(writes, event, script_stats)


def ensure_link(project: Project, name: str) -> str | None:
    """Add the modifications.smk link once an analysis has a rules file.

    Preserves an existing non-symlink file or directory and returns a warning instead of crashing.
    """
    if not (project.rules_file(name).exists() and project.workdir(name).is_dir()):
        return None
    link = project.workdir(name) / "modifications.smk"
    if link.is_symlink():
        return None
    if link.exists():
        return (
            f"Warning: results/{name}/modifications.smk already exists and is not a symlink; "
            f"kept it as is (expected a symlink to ../../workflow/rules/{name}.smk)."
        )
    link.symlink_to(project.workdir_links(name)["modifications.smk"])
    return None


def freeze(project: Project, name: str) -> Outcome:
    """Replace an analysis's deltas by its full effective configuration and overrides."""
    from . import schema, yamlio

    check_name(name)
    with Transaction(project, f"freeze {name}") as transaction:  # recovers a crashed operation first
        analysis_file = read_analysis(project, name)
        if analysis_file.frozen:
            origin = f" (frozen from {analysis_file.frozen_from})" if analysis_file.frozen_from else ""
            raise SnakemoltError(f"{name} is already frozen{origin}.")
        resolved = resolve(project, name)
        plan = overrides.plan(project, resolved)
        overrides.require_clean(plan)
        defaults = yamlio.load(project.defaults_file) if project.defaults_file.is_file() else {}
        schema.validate(resolved.config, schema.compose(project), defaults=defaults, what=name)
        config_path, rules, lineage_path = (
            project.analysis_file(name),
            project.rules_file(name),
            project.lineage_file(name),
        )
        transaction.require_clean(files_read_by(project, resolved) + [lineage_path])
        transaction.require_not_running([name])

        freeze_plan = freeze_changes(project, name, resolved, plan, analysis_file)
        for path, text in freeze_plan.writes.items():
            transaction.write(path, text, **freeze_plan.stats.get(path, {}))
        rules_text = freeze_plan.writes.get(rules)
        data = lineage.load(project, name) or lineage.empty(name)
        data.setdefault("events", []).append(lineage.event(project, "freeze", **freeze_plan.event))
        transaction.write(lineage_path, lineage.dumps(data))
    link_note = ensure_link(project, name)
    script_paths = [script_path for script_path in freeze_plan.writes if script_path not in (config_path, rules)]
    changed = [config_path, lineage_path] + ([rules] if rules_text is not None else []) + sorted(script_paths)
    notes = [link_note] if link_note else []
    live_child_names = live_children(project, name)
    if live_child_names:
        notes.append(
            f"Live children ({', '.join(live_child_names)}) now start from {name}'s snapshot: later changes to "
            f"{name}'s former ancestors and to config/defaults.yaml no longer reach them."
        )
    source = f"from {resolved.parent}" if resolved.parent else "from config/defaults.yaml"
    tail = f", {project.rel(rules)} its full overrides" if rules_text is not None else ""
    if script_paths:
        tail += f", and {project.rel(project.scripts_dir(name))}/ its copied private scripts"
    return Outcome(
        f"Froze {name!r} {source}: {project.rel(config_path)} now holds its full configuration{tail}.",
        changed=changed,
        commit_message=f"Freeze {name}",
        notes=notes,
    )


# --- delete ------------------------------------------------------------------------------


def delete(project: Project, name: str, workdir: bool = False) -> Outcome:
    """Remove an analysis's tracked files (and, with ``workdir``, its results)."""
    check_name(name)
    with Transaction(project, f"delete {name}") as transaction:  # recovers a crashed operation first
        read_analysis(project, name)  # exists?
        live_child_names = live_children(project, name, strict=True)
        if live_child_names:
            raise SnakemoltError(
                f"{name} has live children ({', '.join(live_child_names)}), which inherit from it. Freeze them first "
                f"('snakemolt freeze <child>') or delete them."
            )
        config_path, rules, lineage_path = (
            project.analysis_file(name),
            project.rules_file(name),
            project.lineage_file(name),
        )
        managed_scripts, unmanaged_scripts = scripts.managed_files_of(project, name)
        if unmanaged_scripts:
            raise SnakemoltError(
                f"Cannot delete {name!r}: {project.rel(project.scripts_dir(name))}/ contains unmanaged files "
                "that Snakemolt will not delete or orphan:\n"
                + "\n".join(f"  {project.rel(unmanaged_path)}" for unmanaged_path in unmanaged_scripts)
                + "\nMove or remove them first, then retry."
            )
        files = [
            tracked_path
            for tracked_path in (config_path, rules, lineage_path)
            if tracked_path.exists() or tracked_path.is_symlink()
        ] + managed_scripts
        transaction.require_clean(files, reason="deleted files must be recoverable from Git", follow_links=False)
        transaction.require_committed(files, reason="deleted files must be recoverable from Git")
        transaction.require_not_running([name])
        for tracked_path in files:
            transaction.delete(tracked_path)
        if os.path.lexists(project.scripts_dir(name)):
            for tracked_path in managed_scripts:
                transaction.prune_empty_dirs(tracked_path.parent, project.analysis_scripts_dir)
            transaction.prune_empty_dirs(project.scripts_dir(name), project.analysis_scripts_dir)
        if workdir:
            transaction.remove_workdir(name)
    frozen = []
    for analysis_name in project.analyses():
        try:
            if read_analysis(project, analysis_name).frozen_from == name:
                frozen.append(analysis_name)
        except SnakemoltError:
            pass
    notes = []
    if frozen:
        notes.append(f"Frozen analyses ({', '.join(frozen)}) keep 'frozen_from: {name}' as history.")
    results_path = project.workdir(name)
    if not workdir and results_path.is_dir():
        notes.append(
            f"results/{name} was kept, with its outputs; its links now point to nothing. Remove it "
            f"by hand when you no longer need it (rm -rf results/{name})."
        )
    gone = "its tracked files" + (" and results/" + name if workdir else "")
    return Outcome(
        f"Deleted analysis {name!r}: {gone}. Git history keeps the files.",
        changed=files,
        commit_message=f"Delete analysis {name}",
        notes=notes,
    )


# --- override ----------------------------------------------------------------------------


def known_rules(project: Project) -> set[str]:
    """Rule names the project's workflow defines, found statically (modules get their import prefix).

    Read like the reference documentation: every Snakefile and ``.smk`` file under ``workflow/``,
    rules inside ``if``/``else`` blocks included; analysis rule files are left out.
    """
    from .docs import collect, rule_index

    docs, _findings = collect(project)
    return {
        name
        for name, (file_doc, rule_doc) in rule_index(docs).items()
        if file_doc.group != "analysis" and rule_doc.kind != "override"
    }


def override(project: Project, analysis: str, rule: str, *, script: bool = False) -> Outcome:
    """Append a rule override stub, or with ``script=True`` create a private editable script copy."""
    if script:
        return override_script(project, analysis, rule)
    check_name(analysis)
    with Transaction(project, f"override {analysis} {rule}") as transaction:  # recovers a crashed operation first
        resolved = resolve(project, analysis)
        # The analysis's own file may hold unfinished edits (adding several stubs in a row is
        # normal), but the version the stub extends must come from committed ancestor files.
        transaction.require_clean(
            [
                rules_path
                for owner, rules_path in overrides.candidate_files(project, resolved)
                if owner != analysis
            ],
            reason="the stub extends the newest committed version of the rule",
        )
        plan = overrides.plan(project, resolved)
        overrides.require_clean(plan)
        root = plan.root_of(rule)
        base = plan.newest(root)
        for version in plan.versions.get(root, []):
            if version.analysis == analysis and not version.copied:
                raise SnakemoltError(
                    f"{analysis} already overrides {root!r} as {version.name!r} "
                    f"({project.rel(version.file)}:{version.line}); edit that block instead."
                )
        notes = []
        if root not in known_rules(project) and not plan.versions.get(root):
            notes.append(
                f"Warning: no rule {root!r} found in the project's Snakefiles or modules "
                "(module rules carry their import prefix, e.g. stats_top_words)."
            )
        new_name = f"{root}_{analysis}"
        rules_path = project.rules_file(analysis)
        old = (
            rules_path.read_text()
            if rules_path.exists()
            else f"#: @module: Rule overrides of analysis {analysis}.\n"
        )
        if old and not old.endswith("\n"):
            old += "\n"
        stub = (
            f"\n#:\n#: @summary: TODO what {analysis} changes in {root}\n#:\n"
            f"use rule {base} as {new_name} with:\n"
            + "".join(f"    {header_line}\n" for header_line in overrides.stub_hint(root))
        )
        transaction.require_not_running([analysis])
        transaction.write(rules_path, old + stub)
    if link_note := ensure_link(project, analysis):
        notes.append(link_note)
    extends = f"the shared rule {root!r}" if base == root else f"{base!r}"
    return Outcome(
        f"Appended 'use rule {base} as {new_name} with:' to {project.rel(rules_path)} (extends {extends}).",
        changed=[rules_path],
        commit_message=f"{analysis}: override {root}",
        notes=notes,
    )


def override_script(project: Project, analysis: str, rule: str) -> Outcome:
    """Create a private tracked copy of ``rule``'s effective local script for ``analysis``."""
    check_name(analysis)
    scripts.check_rule_ident(rule)
    with Transaction(project, f"override {analysis} {rule} --script") as transaction:
        resolved = resolve(project, analysis)
        plan = overrides.plan(project, resolved)
        overrides.require_clean(plan)
        root = plan.root_of(rule)
        own_manifest = scripts.load_manifest(project, analysis)
        if root in own_manifest:
            raise SnakemoltError(
                f"{analysis} already has a private script for {root!r}: "
                f"{project.rel(own_manifest[root].abs_path)}; edit that file instead."
            )
        chain = scripts.chain_analyses(resolved)
        chain_positions = {analysis_name: index for index, analysis_name in enumerate(chain)}
        # Ancestor positions whose bindings an explicit @supersedes bypasses: strictly after the
        # version the superseding rule extends, up to the superseded version's owner, and before
        # the superseding analysis itself (the same window check_supersedes_compat reports).
        bypassed: set[int] = set()
        versions = plan.versions.get(root) or []
        by_name = {version.name: version for version in versions}
        for version in versions:
            if not version.supersedes or version.analysis not in chain_positions:
                continue
            superseded_version = by_name.get(version.supersedes)
            if superseded_version is None or superseded_version.analysis not in chain_positions:
                continue
            base_version = by_name.get(version.extends)
            base_position = (
                chain_positions[base_version.analysis]
                if (base_version and base_version.analysis in chain_positions)
                else -1
            )
            bypassed.update(
                range(
                    base_position + 1,
                    min(chain_positions[version.analysis], chain_positions[superseded_version.analysis] + 1),
                )
            )

        inherited_binding = None
        for ancestor in chain[:-1]:
            if chain_positions[ancestor] in bypassed:
                continue
            ancestor_manifest = scripts.load_manifest(project, ancestor)
            if root in ancestor_manifest:
                inherited_binding = ancestor_manifest[root]

        if inherited_binding is not None:
            where = project.rel(project.scripts_manifest(inherited_binding.owner))
            scripts._check_contained_regular(project, inherited_binding.owner, inherited_binding.abs_path, where)
            source_path = inherited_binding.abs_path
            source_owner = inherited_binding.owner
            source_relative_path = project.rel(source_path)
            scripts.check_supported_script(source_path)
        else:
            source_path = scripts.resolve_shared_script(project, root, override_plan=plan)
            source_owner = "shared"
            source_relative_path = project.rel(source_path)
            scripts.check_supported_script(source_path)

        clean_inputs = (
            [
                rules_path
                for owner, rules_path in overrides.candidate_files(project, resolved)
                if owner != analysis
            ]
            + [project.scripts_manifest(owner) for owner in chain[:-1]]
            + [source_path]
        )
        transaction.require_clean(
            clean_inputs,
            reason="the private script copy records the committed version it was copied from",
        )
        transaction.require_not_running([analysis])
        script_relative_path = f"{root}/{source_path.name}"
        destination_path = project.scripts_dir(analysis) / script_relative_path
        scripts._check_no_symlinks_under(
            project.analysis_scripts_dir, destination_path, project.rel(destination_path)
        )
        if os.path.lexists(destination_path) or project.exact_exists(destination_path):
            raise SnakemoltError(
                f"{project.rel(destination_path)} already exists; refusing to overwrite an existing private script."
            )
        manifest_path = project.scripts_manifest(analysis)
        if os.path.lexists(manifest_path):
            scripts._check_no_symlinks_under(
                project.analysis_scripts_dir, manifest_path, project.rel(manifest_path)
            )
        data = source_path.read_bytes()
        source_file_stat = scripts.file_stat(source_path)
        entries = {rule_name: scripts.binding_to_entry(binding) for rule_name, binding in own_manifest.items()}
        entries[root] = {
            "path": script_relative_path,
            "source_owner": source_owner,
            "source_path": source_relative_path,
            "base_sha256": scripts.sha256_bytes(data),
            "base_rule": plan.newest(root),
        }
        # Same bytes and mtime as the source: Snakemake's script-mtime check does not rerun
        # anything until the copy is edited.
        transaction.write(destination_path, data, **source_file_stat)
        transaction.write(manifest_path, scripts.dump_manifest(analysis, entries))
    notes = [
        f"Edit {project.rel(destination_path)} directly; {source_relative_path} was left unchanged.",
        f"This copy is private to {analysis} and its live descendants (whole-file replacement; "
        f"later edits to the source script do not merge automatically). Direct edits to shared "
        f"files under workflow/ remain project-wide.",
    ]
    return Outcome(
        f"Copied private script for {root!r} (from {source_owner}: {source_relative_path}) to "
        f"{project.rel(destination_path)}.",
        changed=[destination_path, manifest_path],
        commit_message=f"{analysis}: private script for {root}",
        notes=notes,
    )
