"""Thin wrappers around the git command line. Snakemolt reads Git state; it never commits."""

from __future__ import annotations

import hashlib
import subprocess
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


def head(root: Path) -> str | None:
    out = git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).strip()
    return out or None


def dirty_paths(root: Path, paths: list[Path]) -> list[str]:
    """Paths among ``paths`` (files or directories) with uncommitted changes, including untracked."""
    if not paths or not is_repo(root):
        return []
    rels = [str(Path(p).resolve().relative_to(Path(root).resolve())) for p in paths]
    out = git(root, "status", "--porcelain", "--untracked-files=all", "--", *rels)
    return [line[3:] for line in out.splitlines() if line.strip()]


def is_dirty(root: Path) -> bool:
    return bool(git(root, "status", "--porcelain", check=False).strip())


def blob_id(root: Path, path: Path) -> str | None:
    """Git blob id of a file's committed content, or None if it is not committed."""
    rel = Path(path).resolve().relative_to(Path(root).resolve())
    out = git(root, "rev-parse", "--verify", "-q", f"HEAD:{rel}", check=False).strip()
    return out or None


def show(root: Path, rev: str, path: str) -> str:
    return git(root, "show", f"{rev}:{path}")


def untracked(root: Path) -> list[str]:
    return [x for x in git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0") if x]


def patch(root: Path, cap: int = PATCH_CAP_BYTES) -> dict | None:
    """Uncommitted changes, untracked files included; None when the tree is clean."""
    if not is_repo(root) or not is_dirty(root):
        return None
    diff = git(root, "diff", "HEAD", "--binary") if head(root) else ""
    new = untracked(root)
    parts = [diff]
    files = []
    for rel in new:
        p = Path(root) / rel
        try:
            data = p.read_bytes()
        except OSError:
            continue
        files.append({"path": rel, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)})
        parts.append(git(root, "diff", "--binary", "--no-index", "/dev/null", rel, ok_codes=(0, 1)))
    text = "".join(parts)
    if len(text.encode()) > cap:
        return {"truncated": True, "untracked": files, "text": None}
    return {"truncated": False, "untracked": files, "text": text}


def submodules(root: Path) -> list[dict]:
    if not is_repo(root):
        return []
    out = git(root, "submodule", "status", "--recursive", check=False)
    subs = []
    for line in out.splitlines():
        if not line.strip():
            continue
        flag, rest = line[0], line[1:].split()
        sha, path = rest[0], rest[1]
        dirty = bool(git(Path(root) / path, "status", "--porcelain", check=False).strip()) if flag != "-" else None
        subs.append({"path": path, "commit": sha, "state": {" ": "ok", "+": "differs", "-": "uninitialized", "U": "conflict"}.get(flag, flag), "dirty": dirty})
    return subs
