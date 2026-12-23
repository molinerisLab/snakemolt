"""``snakemolt save``: commit every change of a checkout, for users who do not know Git."""

from __future__ import annotations

from . import gitutil
from .errors import SnakemoltError
from .lifecycle import Outcome
from .project import Project
from .reuse import human
from .txn import Transaction

LARGE_FILE_BYTES = 10_000_000
_CONFLICT_CODES = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}


def listing(lines: list[str], limit: int = 10) -> str:
    return "\n".join(f"  {line}" for line in lines[:limit]) + ("\n  ..." if len(lines) > limit else "")


def require_saved(project: Project, where: str) -> None:
    changed = [path for _code, path in gitutil.changes(project.root)]
    if changed:
        raise SnakemoltError(
            f"{where} has unsaved changes:\n{listing(changed)}\n"
            f"Run 'snakemolt save -m MESSAGE' in {project.root} first."
        )


def require_branch_at_repository_root(project: Project) -> str:
    """The checked-out branch of a project that Snakemolt can commit to."""
    gitutil.require_usable_checkout(project.root)
    if not gitutil.is_repo(project.root) or gitutil.project_prefix(project.root):
        raise SnakemoltError(f"{project.root} must be the root of its Git repository.")
    branch = gitutil.current_branch(project.root)
    if branch is None:
        raise SnakemoltError(
            f"{project.root} is not on a branch, so new commits could get lost. Run 'git switch <branch>' first."
        )
    return branch


def _refuse_conflicts(changes: list[tuple[str, str]]) -> None:
    conflicts = [path for code, path in changes if code in _CONFLICT_CODES]
    if conflicts:
        raise SnakemoltError(
            f"A merge stopped with conflicts in:\n{listing(conflicts)}\n"
            "Resolve them with Git ('git add' each file when it is right), or undo the merge with 'git merge --abort'."
        )


def _refuse_untracked_state(changes: list[tuple[str, str]]) -> None:
    """``results/`` in .gitignore matches a folder, not a link: Git would record the link."""
    top_names = {path.split("/")[0] for code, path in changes if code == "??"}
    exposed = [f"/{name}" for name in ("results", ".snakemolt") if name in top_names]
    if exposed:
        raise SnakemoltError(
            "Results and Snakemolt's own files do not belong in Git, but the ignore rules do not cover them. "
            f"Add to .gitignore:\n{listing(exposed)}"
        )


def _refuse_nested_repositories(changes: list[tuple[str, str]]) -> None:
    nested = [path for code, path in changes if code == "??" and path.endswith("/")]
    if nested:
        raise SnakemoltError(
            f"These folders are Git repositories of their own, so Git would not save their files:\n{listing(nested)}\n"
            f"For a module that belongs to the project, delete the .git inside it (e.g. {nested[0]}.git): its files "
            "are then saved with the project, but the module's own history is gone. "
            "For anything else, add the folder to .gitignore."
        )


def _refuse_large_files(project: Project, changes: list[tuple[str, str]]) -> None:
    large = []
    for _code, path in changes:
        file_path = project.root / path
        if file_path.is_file() and not file_path.is_symlink() and file_path.stat().st_size > LARGE_FILE_BYTES:
            large.append(f"{path} ({human(file_path.stat().st_size)})")
    if large:
        raise SnakemoltError(
            f"These files are larger than {human(LARGE_FILE_BYTES)}, and Git keeps every saved file forever:\n"
            f"{listing(large)}\nAdd them to .gitignore, or save them anyway with --allow-large."
        )


def _require_identity(project: Project) -> None:
    try:
        gitutil.git(project.root, "var", "GIT_AUTHOR_IDENT")
        gitutil.git(project.root, "var", "GIT_COMMITTER_IDENT")
    except SnakemoltError:
        raise SnakemoltError(
            "Git does not know who you are, and records it with every save. Tell it once:\n"
            '  git config --global user.name "Your Name"\n'
            '  git config --global user.email "you@example.org"'
        ) from None


def _change_word(code: str) -> str:
    if code == "??" or "A" in code:
        return "new"
    if "D" in code:
        return "deleted"
    return "renamed" if "R" in code else "changed"


def _checked_changes(project: Project, allow_large: bool) -> list[tuple[str, str]]:
    changes = gitutil.changes(project.root)
    _refuse_conflicts(changes)
    _refuse_untracked_state(changes)
    _refuse_nested_repositories(changes)
    if not allow_large:
        _refuse_large_files(project, changes)
    if changes:
        _require_identity(project)
    for code, path in changes:
        print(f"  {_change_word(code):<8} {path}")
    return changes


def save(project: Project, message: str, *, allow_large: bool = False, dry_run: bool = False) -> Outcome:
    branch = require_branch_at_repository_root(project)
    if dry_run:
        changes = _checked_changes(project, allow_large)
        preview = f"Preview: {len(changes)} file(s) to save on branch {branch}."
        return Outcome(preview if changes else "Nothing to save.")
    with Transaction(project, "save"):  # recovers a crashed operation first, so its leftovers are not saved
        if not _checked_changes(project, allow_large):
            return Outcome("Nothing to save.")
        gitutil.run_shown(project.root, "add", "-A")
        gitutil.run_shown(project.root, "commit", "-q", "-m", message)
    return Outcome(f"Saved on branch {branch} as {gitutil.head(project.root)[:10]}.")
