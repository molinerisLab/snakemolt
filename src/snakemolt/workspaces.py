"""Workspaces: a second copy of the project's code in ``worktrees/<name>/``, to try changes to shared code.

A workspace is a locked Git worktree on the branch ``workspace/<name>``. It is an ordinary project with
its own results, so every command works in it. It can hold the only copy of those results.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from . import gitutil, inspection, lifecycle, reuse, runs
from .errors import SnakemoltError
from .input_links import WORKSPACES_DIR, link_inputs
from .lifecycle import Outcome
from .naming import check_name
from .project import Project
from .resolve import resolve
from .save import listing, require_branch_at_repository_root, require_saved
from .txn import Transaction, fault, require_no_run, rmtree

BRANCH_PREFIX = "workspace/"
_CHECKSUM_LIMIT = 1_000_000  # bytes up to which Snakemake, by default, compares the contents of inputs
_LOCK_REASON = "Can hold the only copy of results. Remove it with: snakemolt workspace remove"


@dataclass(frozen=True)
class Workspace:
    name: str
    project: Project
    state: str  # "ready", "unfinished", "no folder" or "unknown to Git"
    created: float | None  # when it was complete, in seconds since the epoch

    @property
    def branch(self) -> str:
        return BRANCH_PREFIX + self.name


def _marker(workspace: Project) -> Path:
    """Written when a workspace is complete."""
    return workspace.state_dir / "workspace.json"


def _created(workspace: Project) -> float | None:
    """When the workspace was complete, or None if its creation was interrupted."""
    try:
        return float(json.loads(_marker(workspace).read_text())["created_epoch"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def require_main(project: Project) -> None:
    """Refuse a linked checkout: workspaces are managed from the main project."""
    gitutil.require_usable_checkout(project.root)
    if not gitutil.is_linked_checkout(project.root):
        return
    main = gitutil.main_worktree(project.root)
    if main is None:
        raise SnakemoltError(
            f"{project.root} is a linked checkout of a repository without a main project, which workspaces need."
        )
    raise SnakemoltError(f"Run this in the main project: cd {shlex.quote(str(main))}")


def _git_entry(main: Project, folder: Path) -> dict[str, str] | None:
    """What ``git worktree list`` says about ``folder``, which may be gone."""
    entries = gitutil.checkouts(main.root)[1:]
    return next((entry for entry in entries if Path(entry["worktree"]).resolve() == folder.resolve()), None)


def _delete_folder(main: Project, folder: Path) -> None:
    """Delete a workspace's folder and Git's entry for it. The caller has checked that nothing gets lost."""
    entry = _git_entry(main, folder)
    if entry is None:
        return
    rmtree(folder)  # unlike Git, it also deletes outputs that Snakemake has write-protected
    if os.path.lexists(folder):
        raise SnakemoltError(f"Could not delete all of {folder}. Check its permissions, then retry.")
    path = main.rel(folder)
    if "locked" in entry:
        gitutil.run_shown(main.root, "worktree", "unlock", path)
    gitutil.run_shown(main.root, "worktree", "remove", path)


# --- find and list ------------------------------------------------------------------------


def _reconnect(main: Project, folder: Path) -> bool:
    """Whether Git connects ``folder`` to the project, after a repair if one of them was moved or copied."""
    if gitutil.is_connected(folder):
        return True
    git_folder_name = Path((folder / ".git").read_text().strip()).name
    entry = main.root / gitutil.git(main.root, "rev-parse", "--git-path", f"worktrees/{git_folder_name}").strip()
    if not (entry / "gitdir").is_file():
        return False
    recorded = entry / (entry / "gitdir").read_text().strip()
    if recorded.exists() and recorded.resolve().parent.parent == folder.resolve().parent:
        return False  # a copy of another workspace of this project: a repair would disconnect that one
    try:
        gitutil.run_shown(main.root, "worktree", "repair", main.rel(folder))
    except SnakemoltError:
        return False
    return gitutil.is_connected(folder)


def find_all(main: Project) -> list[Workspace]:
    """Every workspace by name, after reconnecting those that were moved or copied with the project."""
    if not gitutil.is_repo(main.root) or gitutil.project_prefix(main.root) or gitutil.is_linked_checkout(main.root):
        return []
    states: dict[str, str] = {}
    folders = main.root / WORKSPACES_DIR
    for folder in sorted(folders.iterdir()) if folders.is_dir() else []:
        if not (folder / ".git").is_file():
            continue
        complete = _created(Project(folder)) is not None
        if not _reconnect(main, folder):
            if complete:
                states[folder.name] = "unknown to Git"
        elif complete:
            states[folder.name] = "ready"
        elif gitutil.current_branch(folder) == BRANCH_PREFIX + folder.name:  # else a checkout of the user's own
            states[folder.name] = "unfinished"
    branches = gitutil.git(main.root, "for-each-ref", "--format=%(refname)", f"refs/heads/{BRANCH_PREFIX}*")
    for ref in branches.splitlines():
        name = ref.removeprefix(f"refs/heads/{BRANCH_PREFIX}")
        if not os.path.lexists(folders / name):
            states.setdefault(name, "no folder")
    workspaces = [(name, Project(folders / name), state) for name, state in sorted(states.items())]
    return [Workspace(name, project, state, _created(project)) for name, project, state in workspaces]


def find(main: Project, name: str) -> Workspace:
    workspaces = {workspace.name: workspace for workspace in find_all(main)}
    if name not in workspaces:
        known = f"The project has: {', '.join(workspaces)}." if workspaces else "The project has none."
        raise SnakemoltError(f"No workspace {name!r}. {known}")
    return workspaces[name]


def _record_names(workdir: Path) -> set[str]:
    return {path.name for inherited in (False, True) for path in runs.list_records(workdir, inherited=inherited)}


def analyses_to_keep(main: Project, workspace: Workspace) -> list[str]:
    """The analyses with a run that the main project lacks; results that ``add`` brought are only copies."""
    project = workspace.project
    return [
        name
        for name in project.analyses()
        if {path.name for path in runs.list_records(project.workdir(name))} - _record_names(main.workdir(name))
    ]


def _last_outcome(workspace: Workspace, name: str) -> str:
    return (inspection.last_run(workspace.project, name) or {}).get("outcome", "unreadable")


def _count_commits(root: Path, of: str, missing_in: str) -> int:
    return int(gitutil.git(root, "rev-list", "--count", f"{missing_in}..{of}"))


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


def _what_is_left(main: Project, workspace: Workspace) -> str:
    """What ``keep`` would bring from a complete workspace, and what it still needs before that."""
    here, there = gitutil.head(main.root), gitutil.head(workspace.project.root)
    parts = []
    if gitutil.changes(workspace.project.root):
        parts.append("unsaved changes")
    commits = _count_commits(main.root, there, missing_in=here)
    if commits:
        parts.append(f"{_counted(commits, 'commit')} to keep")
    analyses = analyses_to_keep(main, workspace)
    if analyses:
        results = ", ".join(f"{name} (last run {_last_outcome(workspace, name)})" for name in analyses)
        parts.append(f"results to keep: {results}")
    behind = _count_commits(main.root, here, missing_in=there)
    if behind:
        parts.append(f"{_counted(behind, 'commit')} behind the main project")
    return "; ".join(parts) or "nothing to keep"


def describe_all(main: Project) -> str:
    """The list of workspaces with what is left to do for each, or "" if there are none."""
    rows = []
    for workspace in find_all(main):
        folder = main.rel(workspace.project.root)
        if workspace.state == "ready":
            rows.append((workspace.name, folder, _what_is_left(main, workspace)))
        elif workspace.state == "unfinished":
            rows.append((workspace.name, folder, _unfinished(workspace.name)))
        elif workspace.state == "no folder":
            back = f"'snakemolt workspace add {workspace.name}' brings it back from its branch"
            rows.append((workspace.name, "no folder", back))
        else:
            rows.append((workspace.name, folder, "unknown to Git: copy what you need from it, then delete the folder"))
    if not rows:
        return ""
    name_width, folder_width = (max(len(row[column]) for row in rows) for column in (0, 1))
    lines = [f"  {name:<{name_width}}  {folder:<{folder_width}}  {text}\n" for name, folder, text in rows]
    return "Workspaces:\n" + "".join(lines)


def _unfinished(name: str) -> str:
    return f"not created completely: 'snakemolt workspace remove {name}'"


def problems(main: Project) -> list[str]:
    """What ``check`` in the main project reports about its workspaces."""
    return [
        f"{main.rel(workspace.project.root)} was {_unfinished(workspace.name)}"
        for workspace in find_all(main)
        if workspace.state == "unfinished"
    ]


# --- add ----------------------------------------------------------------------------------


def _identical_files(first: Path, second: Path) -> list[str]:
    """The tracked files that are the same in two clean checkouts."""
    def tracked(root: Path) -> set[str]:
        return set(gitutil.git(root, "ls-files", "--stage", "-z").split("\0")) - {""}

    return sorted(entry.partition("\t")[2] for entry in tracked(first) & tracked(second))  # "mode blob stage<TAB>path"


def _local_branch(project: Project, branch: str) -> str | None:
    """The commit of ``branch``, or None if it does not exist here."""
    ref = f"refs/heads/{branch}"
    return gitutil.git(project.root, "rev-parse", "--verify", "-q", ref, check=False).strip() or None


def _existing_branch(project: Project, branch: str) -> tuple[str | None, bool]:
    """The commit of ``branch``, or None if it does not exist, and whether it is only on a remote."""
    commit = _local_branch(project, branch)
    if commit:
        return commit, False
    refs = gitutil.git(project.root, "for-each-ref", "--format=%(objectname) %(refname)", f"refs/remotes/*/{branch}")
    remote = [line.split(" ", 1) for line in refs.splitlines() if line.endswith(f"/{branch}")]
    if len(remote) > 1:
        names = ", ".join(ref.removeprefix("refs/remotes/") for _commit, ref in remote)
        raise SnakemoltError(
            f"Branch {branch} is on several remotes ({names}). Choose one: "
            f"git branch {branch} {remote[0][1].removeprefix('refs/remotes/')}"
        )
    return (remote[0][0], True) if remote else (None, False)


def _require_free_place(project: Project, name: str) -> None:
    folder = project.root / WORKSPACES_DIR / name
    if folder.parent.is_symlink():
        raise SnakemoltError(f"{WORKSPACES_DIR} is a link. Workspaces need an ordinary folder there.")
    if os.path.lexists(folder):
        if (folder / ".git").is_file() and _created(Project(folder)) is None:
            raise SnakemoltError(
                f"Workspace {name!r} was not created completely. "
                f"Run 'snakemolt workspace remove {name}', then retry."
            )
        raise SnakemoltError(f"{project.rel(folder)} already exists.")
    for entry in gitutil.checkouts(project.root):
        if entry.get("branch") == f"refs/heads/{BRANCH_PREFIX}{name}" and _git_entry(project, folder) != entry:
            raise SnakemoltError(f"Branch {BRANCH_PREFIX}{name} is checked out in {entry['worktree']}.")


def _checked_results(project: Project, name: str, analyses: list[str], method: str, start: str,
                     branch_exists: bool) -> list[str]:
    """Descriptions of the results to bring, after checking that they can be."""
    descriptions = []
    for analysis in analyses:
        check_name(analysis)
        config = project.rel(project.analysis_file(analysis))
        if not gitutil.git(project.root, "ls-tree", "--name-only", start, "--", config):
            where = f" on branch {BRANCH_PREFIX}{name}" if branch_exists else ""
            raise SnakemoltError(f"Analysis {analysis!r} does not exist{where} (no {config}).")
        workdir = reuse.require_source(project, analysis)
        contents = reuse.inventory(workdir)
        project.state_dir.mkdir(exist_ok=True)
        # Not in results/, which can be a link to another disk: the workspace is on the project's own one.
        problem = reuse.probe(workdir, project.state_dir, method, contents)
        if problem is not None:
            others = "--copy" if method == "hardlink" else "--hardlink (files edited in place change in both) or --copy"
            raise SnakemoltError(
                f"Cannot {'hard-link' if method == 'hardlink' else 'clone'} the files of results/{analysis} into a "
                f"workspace: {problem}. Use {others} (a copy needs up to {reuse.human(contents.bytes)})."
            )
        descriptions.append(f"results/{analysis} ({len(contents.files)} files, {reuse.human(contents.bytes)})")
    return descriptions


def add(project: Project, name: str, analyses: list[str], method: str | None, dry_run: bool) -> Outcome:
    """Create workspace ``name``, or bring it back from its branch, with the results of ``analyses``."""
    check_name(name, "workspace name")
    require_main(project)
    if method and not analyses:
        raise SnakemoltError(
            f"Say which results to bring: snakemolt workspace add {name} ANALYSIS --{_option(method)}"
        )
    method = method or "reflink"
    if dry_run:
        return _preview(project, name, analyses, method)
    with Transaction(project, f"workspace add {name}"):  # only the lock, after recovering a crashed operation
        return _add(project, name, analyses, method)


def _option(method: str) -> str:
    return "reuse-results" if method == "reflink" else method


def _checked_start(project: Project, name: str) -> tuple[str, bool, bool]:
    """The commit where the workspace starts, whether its branch exists, and whether only on a remote."""
    require_branch_at_repository_root(project)
    require_saved(project, "The main project")
    _require_free_place(project, name)
    commit, only_remote = _existing_branch(project, BRANCH_PREFIX + name)
    start = commit or gitutil.head(project.root)
    if start is None:
        raise SnakemoltError("The project has no commit yet. Run 'snakemolt save -m MESSAGE' first.")
    return start, commit is not None, only_remote


def _preview(project: Project, name: str, analyses: list[str], method: str) -> Outcome:
    start, branch_exists, _only_remote = _checked_start(project, name)
    results = _checked_results(project, name, analyses, method, start, branch_exists)
    state = "which exists already" if branch_exists else "which is new"
    return Outcome(
        f"Preview: folder {WORKSPACES_DIR}/{name} on branch {BRANCH_PREFIX}{name}, {state}, at commit {start[:10]}.",
        notes=[f"It would get {description} by {method}." for description in results],
    )


def _add(project: Project, name: str, analyses: list[str], method: str) -> Outcome:
    start, branch_exists, only_remote = _checked_start(project, name)
    _checked_results(project, name, analyses, method, start, branch_exists)
    branch = BRANCH_PREFIX + name
    workspace = Project(project.root / WORKSPACES_DIR / name)
    path = project.rel(workspace.root)
    gitutil.exclude(project.root, f"/{WORKSPACES_DIR}/")
    _delete_folder(project, workspace.root)  # Git remembers a folder that was deleted by hand
    try:
        # Without -b, Git finds the branch here or on the remote.
        target = [path, branch] if branch_exists else ["-b", branch, path]
        gitutil.run_shown(project.root, "worktree", "add", "--lock", "--reason", _LOCK_REASON, *target)
        workspace.state_dir.mkdir(exist_ok=True)
        # Git sets the present time on every file it writes, and Snakemake reruns a rule whose script is
        # newer than its outputs.
        for file in _identical_files(project.root, workspace.root):
            reuse.keep_times(project.root / file, workspace.root / file, follow=False)
        linked = link_inputs(project, workspace)
        if analyses:
            notes = lifecycle.restore(workspace, analyses, method=method, source_project=project).notes
        else:
            notes = lifecycle.worktree_notes(workspace)
        fault("workspace-before-marker")
        marker = _marker(workspace)
        marker.touch()  # `remove` compares this time with those of results, so it needs the filesystem's clock
        marker.write_text(json.dumps({"name": name, "created_epoch": os.stat(marker).st_mtime}) + "\n")
    except BaseException as error:
        created_branch = not branch_exists or only_remote
        _undo_add(project, workspace, start if created_branch else None, error)
        if isinstance(error, OSError):
            raise SnakemoltError(f"Workspace {name!r} was not created: {error}") from error
        raise
    if linked:
        notes.insert(0, f"Linked inputs of the main project: {', '.join(linked)}.")
    story = f"continues branch {branch}" if branch_exists else f"is on the new branch {branch}"
    return Outcome(f"Workspace {name!r} is ready in {path} and {story}.", notes=[*notes, f"Next: cd {path}"])


def _undo_add(project: Project, workspace: Project, created_at: str | None, error: BaseException) -> None:
    """Remove the folder, and the branch if this command created it, at commit ``created_at``."""
    name = workspace.root.name
    try:
        _delete_folder(project, workspace.root)
        if created_at:  # only if it still points there
            gitutil.git(project.root, "update-ref", "-d", f"refs/heads/{BRANCH_PREFIX}{name}", created_at, check=False)
    except (SnakemoltError, OSError) as cleanup:
        raise SnakemoltError(
            f"{error}\nThe unfinished workspace is still there ({cleanup}). Run 'snakemolt workspace remove {name}'."
        ) from error


# --- keep ---------------------------------------------------------------------------------

_NEVER_KEPT = {"results", ".snakemolt"}
_CACHES = {".snakemake", "__pycache__", ".DS_Store"}


def own_ignored_files(workspace: Workspace) -> list[str]:
    """Files made in the workspace that Git ignores, so no command would bring them to the main project."""
    root = workspace.project.root
    return [
        path
        for path in gitutil.ignored_paths(root, [])
        if not (root / path).is_symlink()
        and Path(path).parts[0] not in _NEVER_KEPT
        and not _CACHES & set(Path(path).parts)
    ]


def _require_complete(main: Project, workspace: Workspace) -> None:
    if workspace.state == "unfinished":
        raise SnakemoltError(f"Workspace {workspace.name!r} was {_unfinished(workspace.name)}")
    if workspace.state == "no folder":
        raise SnakemoltError(
            f"Workspace {workspace.name!r} has no folder. "
            f"'snakemolt workspace add {workspace.name}' brings it back from its branch."
        )
    if workspace.state != "ready":
        raise SnakemoltError(f"Git does not know {main.rel(workspace.project.root)}: is it a copy of a workspace?")


def _require_idle(main: Project, *projects: Project) -> None:
    for project in projects:
        for name in project.analyses():
            workdir = project.workdir(name)
            require_no_run(workdir, main.rel(workdir))


def _incomplete(workspace: Workspace, name: str) -> str | None:
    """Why the results of an analysis in the workspace can be incomplete, if its last run says so."""
    outcome = _last_outcome(workspace, name)
    if outcome == "succeeded":
        return None
    return f"the last run of {name} there {'failed' if outcome == 'failed' else 'did not finish'}"


def _require_success(main: Project, workspace: Workspace, analyses: list[str]) -> None:
    """Results that can be incomplete must not take the place of others."""
    for name in analyses:
        reason = _incomplete(workspace, name)
        if reason and os.path.lexists(main.workdir(name)):
            raise SnakemoltError(
                f"results/{name} in workspace {workspace.name!r} may be incomplete: {reason}. It would take the place "
                f"of results/{name} in the main project. Finish the run first:\n"
                f"  cd {main.rel(workspace.project.root)} && snakemolt run {name}\n"
                f"To bring it as it is, first rename results/{name} in the main project."
            )


def _require_replace(main: Project, workspace: Workspace, analyses: list[str]) -> None:
    lines = []
    for name in analyses:
        if os.path.lexists(main.workdir(name)):
            own = {path.name for path in runs.list_records(main.workdir(name))}
            count = len(own - _record_names(workspace.project.workdir(name)))
            lines.append(f"results/{name} ({_counted(count, 'run')} that {'is' if count == 1 else 'are'} only there)")
    if lines:
        raise SnakemoltError(
            f"The main project already has:\n{listing(lines)}\n"
            f"With --replace, the results of workspace {workspace.name!r} take their place. The old ones are set aside "
            f"in {main.rel(workspace.project.results_dir)}/ until you remove the workspace, or stay in the main "
            "project under another name if they cannot be moved."
        )


def _free_name(folder: Path, name: str) -> Path:
    """Where to set aside results of the main project."""
    first = folder / f"{name}.replaced"
    candidate, number = first, 2
    while os.path.lexists(candidate):
        candidate, number = first.with_name(f"{first.name}{number}"), number + 1
    return candidate


def _copy_commands(main: Project, workspace: Workspace, analyses: list[str]) -> list[str]:
    """The commands that copy results that cannot be moved, or nothing if they can.

    A rename needs one filesystem, and the relative links in a working directory need its place.
    """
    moving = [project.workdir(name) for project in (main, workspace.project) for name in analyses]
    folders = [main.results_dir, workspace.project.results_dir, *moving]
    disks = {os.stat(folder).st_dev for folder in (main.root, *folders) if folder.is_dir()}
    if not any(folder.is_symlink() for folder in folders) and len(disks) == 1:
        return []
    commands = []
    for name in analyses:
        if os.path.lexists(main.workdir(name)):
            commands.append(f"mv results/{name} results/{_free_name(main.results_dir, name).name}")
        commands.append(f"snakemolt restore {name} --from {main.rel(workspace.project.root)} --copy")
    return commands


def _checked_keep(main: Project, workspace: Workspace, replace: bool) -> list[str]:
    """The analyses whose results to bring, after every check."""
    main_branch = require_branch_at_repository_root(main)
    path = main.rel(workspace.project.root)
    if require_branch_at_repository_root(workspace.project) != workspace.branch:
        raise SnakemoltError(
            f"Workspace {workspace.name!r} is on another branch. Go back with:\n"
            f"  git -C {path} switch {workspace.branch}"
        )
    require_saved(main, "The main project")
    require_saved(workspace.project, f"Workspace {workspace.name!r}")
    _require_idle(main, main, workspace.project)
    behind = _count_commits(main.root, "HEAD", missing_in=workspace.branch)
    if behind:
        raise SnakemoltError(
            f"The main project has {_counted(behind, 'commit')} that workspace {workspace.name!r} lacks. "
            f"Bring them in, run the analyses again there, then retry:\n  git -C {path} merge {main_branch}\n"
            f"If Git reports a conflict, 'git -C {path} merge --abort' undoes the merge."
        )
    analyses = analyses_to_keep(main, workspace)
    _require_success(main, workspace, analyses)
    if not replace:
        _require_replace(main, workspace, analyses)
    return analyses


def _changed_since_run(project: Project, name: str) -> list[str]:
    """The code and settings of an analysis that changed after its last run started."""
    started = runs.load_record(runs.list_records(project.workdir(name))[-1]).get("start_epoch", 0)
    private = [path for other in project.analyses() for path in (project.rules_file(other), project.scripts_dir(other))]
    tracked = gitutil.git(project.root, "ls-files", "-z", "--", project.rel(project.workflow_dir)).split("\0")
    shared = [project.root / path for path in tracked if path]
    files = {path for path in shared if not any(own == path or own in path.parents for own in private)}
    files |= {path for path in lifecycle.files_read_by(project, resolve(project, name)) if os.path.lexists(path)}
    return sorted(project.rel(path) for path in files if os.lstat(path).st_mtime > started)


def _large_changed_inputs(main: Project, workspace: Workspace) -> list[str]:
    changed = gitutil.git(
        main.root, "diff", "--name-only", "--no-renames", "--diff-filter=d", "-z", f"HEAD..{workspace.branch}"
    )
    files = [path for path in changed.split("\0") if path]
    return [path for path in files if os.lstat(workspace.project.root / path).st_size > _CHECKSUM_LIMIT]


def _keep_notes(main: Project, workspace: Workspace, analyses: list[str]) -> list[str]:
    """What the user should know, found out before anything moves."""
    notes = []
    large = _large_changed_inputs(main, workspace) if analyses else []
    if large:
        notes.append(
            "The rules that read these files will run again in the main project, also for the results from the "
            "workspace. Snakemake compares files above 1 MB only by time, and Git gives them a new one:\n"
            f"{listing(large)}"
        )
    for name in analyses:
        incomplete = _incomplete(workspace, name)
        if incomplete:
            notes.append(f"results/{name} may be incomplete: {incomplete}.")
        changed = _changed_since_run(workspace.project, name)
        if changed:
            notes.append(
                f"results/{name} may be older than the code. Changed after its last run started:\n{listing(changed)}"
            )
    empty = [
        name
        for name in workspace.project.analyses()
        if name not in analyses and not os.path.lexists(main.workdir(name))
    ]
    if empty:
        notes.append(f"No results here yet: snakemolt restore {' '.join(empty)}")
    return notes


def _set_script_times(main: Project, workspace: Workspace, analyses: list[str]) -> None:
    """After the merge, give the scripts of ``analyses`` the time of their last edit, not of the merge.

    Otherwise the rules whose scripts were edited in the workspace run again for the results it brings. The
    other analyses still run them again: Snakemolt compares the contents of scripts. For any other file only
    the time may tell, so those keep the time of the merge.
    """
    for name in analyses:
        scripts = (inspection.last_run(workspace.project, name) or {}).get("scripts") or {}
        for path in {script["path"] for script in scripts.values()}:
            edited, theirs = main.root / path, workspace.project.root / path
            # Later in the workspace: a file that it got from the main project by a merge.
            if not (theirs.exists() and edited.exists()):
                continue
            if os.lstat(theirs).st_mtime_ns < os.lstat(edited).st_mtime_ns:
                reuse.keep_times(theirs, edited, follow=False)


def _move_workdir(source: Path, target: Path, old_root: Path, new_root: Path) -> None:
    """Rename a working directory. Its absolute links into ``old_root`` are first redirected to ``new_root``."""
    for rel in reuse.inventory(source).links:
        link = source / rel
        old_target = os.readlink(link)
        if not os.path.isabs(old_target):
            continue
        new_target = reuse.rebased_target(rel, old_target, old_root, new_root)
        if new_target != old_target:
            redirected = link.with_name(link.name + ".snakemolt.tmp")
            redirected.unlink(missing_ok=True)
            redirected.symlink_to(new_target)
            reuse.keep_times(link, redirected, follow=False)
            os.replace(redirected, link)
    target.parent.mkdir(exist_ok=True)
    os.rename(source, target)


def _move_results(main: Project, workspace: Workspace, analyses: list[str]) -> list[str]:
    """Move each working directory by renames only: any of them can be the only copy."""
    moved = []
    for name in analyses:
        ours, theirs = main.workdir(name), workspace.project.workdir(name)
        moved.append(f"Moved results/{name} here.")
        if os.path.lexists(ours):
            aside = _free_name(workspace.project.results_dir, name)
            _move_workdir(ours, aside, ours, aside)
            moved[-1] += f" The old one is now {main.rel(aside)}."
            fault(f"keep-after-set-aside:{name}")
        _move_workdir(theirs, ours, workspace.project.root, main.root)
        fault(f"keep-after-move:{name}")
    return moved


def keep(project: Project, name: str, replace: bool, dry_run: bool) -> Outcome:
    """Bring the commits of a workspace into the main project, and move the results that were made in it."""
    require_main(project)
    workspace = find(project, name)
    _require_complete(project, workspace)
    if dry_run:
        analyses = _checked_keep(project, workspace, replace)
        commits = _count_commits(project.root, workspace.branch, missing_in="HEAD")
        results = ", ".join(f"results/{analysis}" for analysis in analyses) or "no results"
        notes = _keep_notes(project, workspace, analyses)
        if _copy_commands(project, workspace, analyses):
            notes.append("It would give you the commands that copy the results, because they cannot be moved.")
        stays = only_there(project, workspace, except_for=analyses)
        if stays:
            notes.append(f"These would stay in the workspace:\n{listing(stays)}")
        return Outcome(
            f"Preview: keeping workspace {name!r} would bring {_counted(commits, 'commit')} and {results}.",
            notes=notes,
        )
    # Only the locks, after recovering crashed operations: a rollback would delete what a transaction moves.
    with Transaction(project, f"workspace keep {name}"), Transaction(workspace.project, f"workspace keep {name}"):
        return _keep(project, workspace, replace)


def _keep(main: Project, workspace: Workspace, replace: bool) -> Outcome:
    analyses = _checked_keep(main, workspace, replace)
    commits = _count_commits(main.root, workspace.branch, missing_in="HEAD")
    notes = _keep_notes(main, workspace, analyses)
    if commits:
        try:
            gitutil.run_shown(main.root, "merge", "--ff-only", "--no-overwrite-ignore", workspace.branch)
        except SnakemoltError as error:
            raise SnakemoltError(
                f"Git refused the merge, so nothing changed. If the workspace adds a file that the main project has "
                f"and ignores, move yours away first.\n{error}"
            ) from error
    fault("keep-after-merge")
    copy_commands = _copy_commands(main, workspace, analyses)
    try:
        # Also without a merge: a crash can have come in between.
        _set_script_times(main, workspace, analyses)
        moved = [] if copy_commands else _move_results(main, workspace, analyses)
    except OSError as error:
        raise SnakemoltError(
            f"The code is in the main project, but not all results could be moved: {error}. "
            "Nothing is lost: run the same command again to move the rest."
        ) from error
    message = f"Kept workspace {workspace.name!r}: {_counted(commits, 'commit')} added to the main project."
    if copy_commands:
        notes.append(
            "The results are still in the workspace. They cannot be moved, because a results folder is a link or on "
            f"another disk. Copy them:\n{listing(copy_commands, limit=len(copy_commands))}\n"
            f"Then delete the workspace: snakemolt workspace remove {workspace.name}"
        )
        return Outcome(message, notes=notes)
    if not commits and not analyses:
        message = f"Nothing to keep in workspace {workspace.name!r}."
    if analyses:
        notes.append(f"To see what would run now: snakemolt run {analyses[0]} -n")
    return Outcome(message, notes=[*moved, *notes, _how_to_remove(main, workspace)])


def _how_to_remove(main: Project, workspace: Workspace) -> str:
    path, command = main.rel(workspace.project.root), f"snakemolt workspace remove {workspace.name}"
    stays = only_there(main, workspace)
    if not stays:
        return f"{path} is still there. To delete it: {command}"
    return (
        f"{path} is still there, with files that the main project lacks:\n{listing(stays)}\n"
        f"Copy what you need by hand. To delete the rest for good: {command} --discard-results"
    )


# --- remove -------------------------------------------------------------------------------


def _is_own_file(path: Path, counterpart: Path, created: float) -> bool:
    """Whether a result is missing in the main project, or was made or changed here and differs there.

    A difference alone is not enough: after a rerun in the main project, every older copy differs.
    """
    try:
        there = os.lstat(counterpart)
    except OSError:
        return True
    here = os.lstat(path)
    # Unlike the modification time, this one also changes when an older file is put in its place.
    return here.st_ctime > created and (here.st_size, here.st_mtime_ns) != (there.st_size, there.st_mtime_ns)


def _own_files(folder: Path, counterpart: Path, created: float) -> list[str]:
    own = []
    for dirpath, dirnames, filenames in os.walk(folder):
        here = Path(dirpath)
        dirnames[:] = [name for name in dirnames if name not in _CACHES and here / name != runs.runs_dir(folder)]
        links = [name for name in dirnames if (here / name).is_symlink()]
        for name in [*filenames, *links]:
            if name in _CACHES or (here == folder and name in reuse.ENTRY_POINTS):
                continue
            path = here.relative_to(folder) / name
            if _is_own_file(here / name, counterpart / path, created):
                own.append(str(path))
    return sorted(own)


def results_only_in(workspace: Workspace, main: Project) -> dict[str, str]:
    """What each entry of the workspace's ``results/`` holds that the main project lacks, by name."""
    results = workspace.project.results_dir
    if results.is_symlink() or not results.is_dir():
        return {}  # what a link points to is not deleted
    created = workspace.created or 0
    found = {}
    for entry in sorted(results.iterdir()):
        set_aside = re.fullmatch(r"(.+)\.replaced\d*", entry.name)
        counterpart = main.results_dir / (set_aside[1] if set_aside else entry.name)
        if entry.is_symlink() or entry.name in _CACHES:
            continue
        if not entry.is_dir():
            if _is_own_file(entry, counterpart, created):
                found[entry.name] = "a file"
            continue
        parts = ["old results of the main project"] if set_aside else []
        own_runs = len(_record_names(entry) - _record_names(counterpart))
        if own_runs:
            parts.append(f"{_counted(own_runs, 'run')} that {'is' if own_runs == 1 else 'are'} only there")
        own_files = [] if set_aside else _own_files(entry, counterpart, created)
        if own_files:
            names = ", ".join(own_files[:3]) + (", ..." if len(own_files) > 3 else "")
            parts.append(f"{_counted(len(own_files), 'file')}: {names}")
        if parts:
            found[entry.name] = ", ".join(parts)
    return found


def only_there(main: Project, workspace: Workspace, except_for: Sequence[str] = ()) -> list[str]:
    """Results and ignored files that the main project lacks, one line per entry."""
    results = results_only_in(workspace, main)
    lines = [f"results/{name} ({what})" for name, what in results.items() if name not in except_for]
    return lines + [f"{path} (ignored by Git)" for path in own_ignored_files(workspace)]


def _require_nothing_unsaved(workspace: Workspace) -> None:
    project = workspace.project
    if workspace.state == "ready":
        require_branch_at_repository_root(project)  # commits on no branch would be lost
        require_saved(project, f"Workspace {workspace.name!r}")
        return
    # Its creation stopped halfway: Git's list of files can be missing or locked, and files can be absent.
    lock = gitutil.git(project.root, "rev-parse", "--git-path", "index.lock").removesuffix("\n")
    (project.root / lock).unlink(missing_ok=True)
    gitutil.git(project.root, "reset", "-q")
    added = [path for code, path in gitutil.changes(project.root) if code.strip() != "D"]
    if added:
        raise SnakemoltError(
            f"Workspace {workspace.name!r} was not created completely, but it has files of its own:\n{listing(added)}\n"
            "Copy what you need, delete them there, then retry."
        )


def _require_nothing_lost(main: Project, workspace: Workspace) -> None:
    lost = only_there(main, workspace)
    if not lost:
        return
    analyses = analyses_to_keep(main, workspace)
    advice = "Copy what you need by hand."
    if analyses:
        results = ", ".join(f"results/{name}" for name in analyses)
        advice = f"'snakemolt workspace keep {workspace.name}' brings {results}. Copy anything else you need by hand."
    raise SnakemoltError(
        f"Workspace {workspace.name!r} has files that the main project lacks:\n{listing(lost)}\n"
        f"{advice} To delete everything in this list for good, add --discard-results."
    )


def _delete_checked(main: Project, workspace: Workspace) -> None:
    """Delete the folder with Git, which refuses if a file was added or changed after the checks."""
    path = main.rel(workspace.project.root)
    if "locked" in (_git_entry(main, workspace.project.root) or {}):
        gitutil.run_shown(main.root, "worktree", "unlock", path)
    try:
        if not workspace.project.results_dir.is_symlink():
            rmtree(workspace.project.results_dir)  # Git cannot delete write-protected outputs
        force = ["--force"] if workspace.state == "unfinished" else []  # its missing files count as changes
        gitutil.run_shown(main.root, "worktree", "remove", *force, path)
    except SnakemoltError:
        gitutil.git(main.root, "worktree", "lock", "--reason", _LOCK_REASON, path, check=False)
        raise


def _delete_merged_branch(main: Project, workspace: Workspace) -> str | None:
    """Delete the branch, or say why it stays."""
    branch = workspace.branch
    if _local_branch(main, branch) is None:
        return None
    commits = _count_commits(main.root, branch, missing_in="HEAD")
    if commits:
        return (
            f"Branch {branch} stays: it has {_counted(commits, 'commit')} that the main project lacks. "
            f"'snakemolt workspace add {workspace.name}' brings the workspace back, "
            f"'git branch -D {branch}' deletes the branch for good."
        )
    # -d compares a branch that has an upstream with that one, instead of with the main project.
    upstream = gitutil.git(main.root, "for-each-ref", "--format=%(upstream)", f"refs/heads/{branch}").strip()
    gitutil.run_shown(main.root, "branch", "-D" if upstream else "-d", branch)
    return None


def remove(project: Project, name: str, discard_results: bool) -> Outcome:
    """Delete a workspace's folder, and its branch if the main project has all of its commits."""
    require_main(project)
    with Transaction(project, f"workspace remove {name}"):
        workspace = find(project, name)
        if workspace.state == "no folder":
            _delete_folder(project, workspace.project.root)
        elif workspace.state == "unknown to Git":
            _require_complete(project, workspace)
        else:
            # Recovers a crashed operation there first. It has to end before the folder goes.
            with Transaction(workspace.project, f"workspace remove {name}"):
                _require_nothing_unsaved(workspace)
                _require_idle(project, workspace.project)
                if not discard_results:
                    _require_nothing_lost(project, workspace)
            _delete_checked(project, workspace)
        branch_note = _delete_merged_branch(project, workspace)
    return Outcome(f"Removed workspace {name!r}.", notes=[branch_note] if branch_note else [])
