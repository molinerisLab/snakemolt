"""Opt-in Git branches with working directories owned by the primary checkout."""

from __future__ import annotations

import os
import shlex

from . import gitutil, lifecycle, reuse
from .errors import SnakemoltError
from .naming import check_name
from .project import Project
from .txn import Transaction


def _destination(primary: Project, name: str) -> Project:
    return Project(primary.root.with_name(primary.root.name + "-variants") / name)


def checkout_for(project: Project, name: str) -> Project:
    """Only route a missing local definition to its own linked Git checkout."""
    check_name(name)
    if project.exists(name):
        return project
    candidate = _destination(project, name)
    if not candidate.settings_file.is_file() or candidate.root.resolve() != candidate.root:
        return project
    if gitutil.main_worktree(candidate.root) != project.root or not candidate.exists(name):
        return project
    if candidate.workdir(name).resolve() != project.workdir(name).resolve():
        return project
    return candidate


def _connect_results(primary: Project, destination: Project, child: str) -> None:
    primary.results_dir.mkdir(exist_ok=True)
    destination.state_dir.mkdir(exist_ok=True)
    destination.results_dir.mkdir()
    store = destination.state_dir / "shared-results"
    store.symlink_to(os.path.relpath(primary.results_dir, store.parent), target_is_directory=True)
    link = destination.results_dir / child
    link.symlink_to(os.path.relpath(store / child, link.parent), target_is_directory=True)


def derive_worktree(project: Project, parent: str, child: str, method: str | None,
                    dry_run: bool) -> tuple[Project, lifecycle.Outcome]:
    check_name(parent)
    check_name(child)
    source = checkout_for(project, parent)
    if not source.exists(parent):
        raise SnakemoltError(f"Analysis {parent!r} does not exist.")
    if not gitutil.is_repo(source.root) or gitutil.project_prefix(source.root):
        raise SnakemoltError("--worktree requires a project at the Git repository root.")
    gitutil.refuse_submodules(source.root)
    primary = Project(gitutil.main_worktree(source.root) or source.root)
    destination = _destination(primary, child)
    branch = f"variants/{child}"
    revision = gitutil.head(source.root)
    if not revision or gitutil.git(source.root, "status", "--porcelain"):
        raise SnakemoltError("Commit changes in the source checkout before using --worktree.")
    if destination.root.parent.is_symlink() or os.path.lexists(destination.root):
        raise SnakemoltError(f"Cannot create a fresh checkout at {destination.root}.")
    if gitutil.git(source.root, "branch", "--list", branch):
        raise SnakemoltError(f"Branch {branch} already exists.")
    lifecycle.ensure_unused(primary, child)
    if source != primary:
        lifecycle.ensure_unused(source, child)
    description = f"Branch {branch} at {revision}, checkout {destination.root}, results {primary.workdir(child)}."
    if dry_run:
        notes = [reuse.report(primary, parent, method, source, child, verify_inputs=True)] if method else []
        return destination, lifecycle.Outcome("Preview: " + description, notes=notes)

    with Transaction(primary, f"derive {parent} {child} --worktree"):
        lifecycle.ensure_unused(primary, child)
        gitutil.git(source.root, "worktree", "add", "-b", branch, str(destination.root), revision)
        try:
            _connect_results(primary, destination, child)
            seed = reuse.make_reuse(method, source) if method else None
            outcome = lifecycle.derive(destination, parent, child, reuse=seed)
        except BaseException as error:
            # Git refuses removal if someone edited the checkout during setup.
            # Compare-and-delete the branch only if it still points at our SHA.
            try:
                gitutil.git(source.root, "worktree", "remove", str(destination.root))
                gitutil.git(source.root, "update-ref", "-d", f"refs/heads/{branch}", revision)
            except SnakemoltError as cleanup:
                raise SnakemoltError(f"{error}. Inspect {destination.root} and {branch}: {cleanup}") from error
            if isinstance(error, OSError):
                raise SnakemoltError(str(error)) from error
            raise
    outcome.notes.extend([description, f"Before committing: cd {shlex.quote(str(destination.root))}"])
    return destination, outcome
