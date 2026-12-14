"""Thin wrappers around the git command line. Snakemolt reads Git state; it never commits."""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
from pathlib import Path

from .errors import SnakemoltError

PATCH_CAP_BYTES = 5 * 1024 * 1024


def git(root: Path, *args: str, check: bool = True, ok_codes: tuple = (0,)) -> str:
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    except FileNotFoundError:
        raise SnakemoltError("git is not installed or not on PATH.") from None
    if check and r.returncode not in ok_codes:
        raise SnakemoltError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def is_repo(root: Path) -> bool:
    try:
        return git(root, "rev-parse", "--is-inside-work-tree", check=False).strip() == "true"
    except SnakemoltError:
        return False


def relpath(root: Path, path: Path) -> str:
    """``path`` relative to ``root``, without following a link in its last component.

    Resolving the whole path would check a link's committed target instead of the link.
    """
    p = Path(os.path.abspath(path))
    return (p.parent.resolve().relative_to(Path(root).resolve()) / p.name).as_posix()


def head(root: Path) -> str | None:
    out = git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).strip()
    return out or None


def dirty_paths(root: Path, paths: list[Path]) -> list[str]:
    """Paths among ``paths`` (files or directories) with uncommitted changes, including untracked."""
    if not paths or not is_repo(root):
        return []
    rels = [relpath(root, p) for p in paths]
    # --ignored: a file Git ignores is in no commit either
    out = git(root, "status", "--porcelain", "--untracked-files=all", "--ignored", "--", *rels)
    return [line[3:] + (" (ignored by Git, so in no commit)" if line.startswith("!!") else "")
            for line in out.splitlines() if line.strip()]


def ignored(root: Path, paths: list[Path]) -> list[tuple[str, str]]:
    """(path, rule) for each of ``paths`` that Git ignores and does not track.

    ``rule`` is where the pattern comes from, as ``git check-ignore -v`` gives it:
    ``.gitignore``, ``.git/info/exclude`` or ``core.excludesFile``, with line and pattern.
    """
    if not paths or not is_repo(root):
        return []
    rels = [relpath(root, p) for p in paths]
    # Without -v Git lists only ignored paths; with -v it also lists those a '!' pattern keeps.
    hidden = git(root, "check-ignore", "--", *rels, ok_codes=(0, 1)).splitlines()
    if not hidden:
        return []
    found = []
    for line in git(root, "check-ignore", "-v", "--", *hidden, ok_codes=(0, 1)).splitlines():
        source, _, path = line.partition("\t")
        found.append((path, source))
    return found


def matches_head(root: Path, path: Path) -> bool:
    """Whether ``path`` exists in HEAD with exactly this content (Git's own filters applied).

    Stricter than ``git status``, which hides changes to files marked assume-unchanged or
    skip-worktree, and never lists ignored files.
    """
    committed = blob_id(root, path)
    if committed is None or Path(path).is_symlink():  # Git stores a link's target, not the file
        return False
    return git(root, "hash-object", "--", relpath(root, path), check=False).strip() == committed


def is_dirty(root: Path) -> bool:
    # Ignore dirty submodule worktrees (captured separately in each submodule's patch),
    # while still reporting moved submodule gitlinks and superproject changes.
    return bool(git(root, "status", "--porcelain", "--ignore-submodules=dirty", check=False).strip())


def blob_id(root: Path, path: Path) -> str | None:
    """Git blob id of a file's committed content, or None if it is not committed."""
    rel = relpath(root, path)
    # "./": relative to root, which may be a subdirectory of the repository
    out = git(root, "rev-parse", "--verify", "-q", f"HEAD:./{rel}", check=False).strip()
    return out or None


def show(root: Path, rev: str, path: str) -> str:
    return git(root, "show", f"{rev}:{path}")


def untracked(root: Path) -> list[str]:
    return [x for x in git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0") if x]


def patch(root: Path, cap: int = PATCH_CAP_BYTES, extra: list[str] = ()) -> dict | None:
    """Uncommitted changes, untracked files included; None when the tree is clean.

    ``extra``: more files to add as untracked, such as ignored files a run read.
    """
    if not is_repo(root) or not (is_dirty(root) or extra):
        return None
    # Keep raw diff bytes (including CRLF, non-UTF8 and Git binary patches).
    # Submodule worktrees are captured separately, not as "-dirty" gitlinks.
    files = []
    with tempfile.TemporaryFile() as output:
        def append_diff(*args: str, ok=(0,)):
            cmd = ["git", "-C", str(root), "diff", "--binary", "--no-ext-diff", "--no-textconv", *args]
            result = subprocess.run(cmd, stdout=output, stderr=subprocess.PIPE)
            if result.returncode not in ok:
                raise SnakemoltError(result.stderr.decode(errors="replace").strip())

        if head(root):
            append_diff("--ignore-submodules=dirty", "HEAD")
        else:
            append_diff("--cached")
            append_diff()
        over = False
        listed = untracked(root)
        for rel in listed + [e for e in extra if e not in listed]:
            p = Path(root) / rel
            if p.is_symlink():
                data = os.fsencode(os.readlink(p))
                size, sha = len(data), hashlib.sha256(data).hexdigest()
            elif p.is_dir():  # an untracked repository: Git lists the directory, not its files
                files.append({"path": rel, "repository": True})
                continue
            else:
                with p.open("rb") as f:
                    size, sha = p.stat().st_size, hashlib.file_digest(f, "sha256").hexdigest()
            files.append({"path": rel, "sha256": sha, "size": size})
            if over or output.tell() + size > cap:  # don't encode a file that cannot fit
                over = True
                continue
            append_diff("--no-index", "--", "/dev/null", rel, ok=(0, 1))
        truncated = over or output.tell() > cap
        output.seek(0)
        return {"truncated": truncated, "untracked": files, "data": None if truncated else output.read()}


def submodules(root: Path) -> list[dict]:
    if not is_repo(root):
        return []
    out = git(root, "submodule", "status", "--recursive", check=False)
    subs = []
    for line in out.splitlines():
        if not line.strip():
            continue
        flag = line[0]
        sha, path = line[1:].split(" ", 1)
        if flag != "-" and path.endswith(")"):
            path = path.rsplit(" (", 1)[0]
        dirty = bool(git(Path(root) / path, "status", "--porcelain", "--ignore-submodules=dirty", check=False).strip()) if flag != "-" else None
        subs.append({"path": path, "commit": sha, "state": {" ": "ok", "+": "differs", "-": "uninitialized", "U": "conflict"}.get(flag, flag), "dirty": dirty})
    return subs
