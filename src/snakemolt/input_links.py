"""Links from a workspace to the inputs that Git does not track, which only the main project has."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath

from . import gitutil
from .errors import SnakemoltError
from .project import Project, SETTINGS_FILE
from .reuse import keep_times

WORKSPACES_DIR = "worktrees"
_DEFAULT_PATHS = ["data"]
_NEVER_LINKED = {"results", WORKSPACES_DIR, ".snakemolt", ".git"}


def main_project(project: Project) -> Project | None:
    """The main project if ``project`` is one of its workspaces, else None."""
    main = gitutil.main_worktree(project.root)
    if main is None or project.root.resolve().parent != main.resolve() / WORKSPACES_DIR:
        return None
    return Project(main)


def linked_paths(project: Project) -> list[str]:
    """The paths whose untracked files workspaces share, from ``[workspace] link`` in the settings."""
    paths = project.settings().get("workspace", {}).get("link", _DEFAULT_PATHS)
    if not isinstance(paths, list) or not all(isinstance(path, str) and _can_be_linked(path) for path in paths):
        raise SnakemoltError(
            f"[workspace] link in {SETTINGS_FILE} must be a list of paths inside the project, such as "
            f'["data", "references"], and none of {", ".join(sorted(_NEVER_LINKED))}.'
        )
    return [PurePosixPath(path).as_posix() for path in paths]


def _can_be_linked(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return bool(parts) and parts[0] != "/" and ".." not in parts and parts[0] not in _NEVER_LINKED


def link_inputs(main: Project, workspace: Project) -> list[str]:
    """Link what the main project's Git ignores under the shared paths; returns the new links.

    Files that the main project neither tracks nor ignores are left out: hiding a link to one would
    hide the file in the main project too, because all checkouts share ``.git/info/exclude``.
    """
    created = []
    for path in gitutil.ignored_paths(main.root, linked_paths(main)):
        source, link = main.root / path, workspace.root / path
        # A parent folder can be a link of the user's own, which leads out of the workspace.
        if os.path.lexists(link) or not gitutil.in_tree(workspace.root, link.parent):
            continue
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(os.path.relpath(source.parent.resolve() / source.name, link.parent.resolve()))
        # Snakemake compares the link's own time when it has no checksum of the input (above 1 MB).
        keep_times(source, link, follow=False)
        created.append(path)
    # A rule such as "data/" matches the folder in the main project, but not a link.
    visible = {path for _code, path in gitutil.changes(workspace.root)} if created else set()
    for path in created:
        if path in visible:
            gitutil.exclude(main.root, "/" + _escaped(path))
    return created


def _escaped(path: str) -> str:
    """``path`` as an ignore rule that matches only itself."""
    return "".join(f"\\{character}" if character in "\\*?[" else character for character in path)
