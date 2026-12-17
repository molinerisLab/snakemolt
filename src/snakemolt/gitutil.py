"""Thin wrappers around the git command line. Snakemolt reads Git state; it never commits."""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
from pathlib import Path

from .errors import SnakemoltError

PATCH_CAP_BYTES = 5 * 1024 * 1024


def git(root: Path, *args: str, check: bool = True, ok_codes: tuple = (0,), stdin: str | None = None) -> str:
    try:
        r = subprocess.run(["git", "-C", str(root), *args], input=stdin, capture_output=True, text=True)
    except FileNotFoundError:
        raise SnakemoltError("git is not installed or not on PATH.") from None
    if check and r.returncode not in ok_codes:
        raise SnakemoltError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def _parse_porcelain_z(out: str) -> list[tuple[str, str]]:
    """Parse ``git status --porcelain -z`` into ``(XY_code, raw_repo_path)`` pairs."""
    tokens = out.split("\0")
    entries: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        rec = tokens[i]
        i += 1
        if len(rec) < 4:
            continue
        code, path = rec[:2], rec[3:]
        entries.append((code, path))
        if "R" in code or "C" in code:
            i += 1  # consume source path of rename/copy
    return entries


def is_repo(root: Path) -> bool:
    try:
        return git(root, "rev-parse", "--is-inside-work-tree", check=False).strip() == "true"
    except SnakemoltError:
        return False


def toplevel(root: Path) -> Path:
    return Path(git(root, "rev-parse", "--show-toplevel").strip())


def project_prefix(root: Path) -> str | None:
    """Project directory relative to the Git repository root, or None if at the root."""
    if not is_repo(root):
        return None
    top = toplevel(root).resolve()
    cur = Path(root).resolve()
    if cur == top:
        return None
    return cur.relative_to(top).as_posix()


def main_worktree(root: Path) -> Path | None:
    """Find the corresponding project in Git's primary checkout, regardless of branch."""
    from .project import SETTINGS_FILE

    if not is_repo(root):
        return None
    git_dir = git(root, "rev-parse", "--absolute-git-dir").removesuffix("\n")
    common = git(root, "rev-parse", "--git-common-dir").removesuffix("\n")
    if Path(git_dir).resolve() == (root / common).resolve():
        return None
    # Git always lists the main checkout first. Skipping a bare first record
    # would incorrectly elect an arbitrary linked worktree as the cache owner.
    first = git(root, "worktree", "list", "--porcelain", "-z", check=False).partition("\0\0")[0]
    fields = first.split("\0")
    if "bare" in fields or not fields[0].startswith("worktree "):
        return None
    main = Path(fields[0].removeprefix("worktree "))
    candidate = main / (project_prefix(root) or "")
    if not in_tree(main, candidate) or not (candidate / SETTINGS_FILE).is_file():
        return None
    return candidate


def _safe_resolve(path: Path) -> Path | None:
    """Resolve ``path``, returning None on ``OSError`` or Python 3.12's ``RuntimeError`` for symlink loops."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return None


def in_tree(base: Path, path: Path) -> bool:
    p = _safe_resolve(path)
    b = _safe_resolve(base)
    return p is not None and b is not None and (p == b or b in p.parents)


def relpath(root: Path, path: Path) -> str:
    """``path`` relative to ``root``, without following a link in its last component.

    Resolving the whole path would check a link's committed target instead of the link.
    """
    p = Path(os.path.abspath(path))
    return (p.parent.resolve().relative_to(Path(root).resolve()) / p.name).as_posix()


def head(root: Path) -> str | None:
    out = git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).strip()
    return out or None


def _lit(rel: str) -> str:
    """Wrap a path as a Git literal pathspec so glob characters (``[``, ``*``, ``?``, ``:``) match literally."""
    return f":(literal){rel}"


def _enclosing_repo(path: Path) -> Path | None:
    """Resolved Git toplevel enclosing ``path`` (walking up from absent directories), or None."""
    d = path
    while not d.exists() and d != d.parent:
        d = d.parent
    if d.is_file():
        d = d.parent
    return toplevel(d).resolve() if d.is_dir() and is_repo(d) else None


def _gitlink_commit(top: Path, sub_rel: str) -> str | None:
    """Committed submodule SHA (mode 160000) at ``sub_rel`` in ``top``'s HEAD, or None."""
    entry = git(top, "ls-tree", "-z", "HEAD", "--", _lit(sub_rel), check=False).split("\0")[0]
    if entry.startswith("160000 commit "):
        return entry.split()[2].split("\t")[0]
    return None


def _is_registered_submodule(top: Path, sub_rel: str) -> bool:
    """Whether ``sub_rel`` is a submodule gitlink (mode 160000) in ``top``'s HEAD or index."""
    staged = git(top, "ls-files", "-z", "--stage", "--", _lit(sub_rel), check=False).split("\0")[0]
    if staged.startswith("160000 "):
        return True
    return head(top) is not None and _gitlink_commit(top, sub_rel) is not None


def _nested_repo_chain(top_real: Path, inner_top: Path) -> list[Path]:
    """Nested Git repositories strictly inside ``top_real`` down to ``inner_top``, outermost first."""
    chain: list[Path] = []
    cur: Path | None = inner_top
    while cur is not None and cur != top_real and in_tree(top_real, cur):
        chain.append(cur)
        cur = _enclosing_repo(cur.parent)
    chain.reverse()
    return chain


def owning_repo(top: Path, path: Path) -> Path:
    """Resolved owning repository (``top`` or deepest registered submodule) containing ``path``."""
    top_real = top.resolve()
    owner = top_real
    enc = _enclosing_repo(path if path.is_dir() else path.parent)
    if enc is not None and enc != top_real and in_tree(top_real, enc):
        for child_r in _nested_repo_chain(top_real, enc):
            if _is_registered_submodule(owner, child_r.relative_to(owner).as_posix()):
                owner = child_r
            else:
                break
    return owner


def resolve_chain(top: Path, path: Path, max_hops: int = 40) -> tuple[list[Path], Path | None, str | None]:
    """Walk ``path`` in POSIX component order, recording every file or directory symlink traversed.

    Unlike ``os.path.normpath``, ``..`` is evaluated AFTER following any preceding directory
    symlink, matching the kernel and ``Path.resolve(strict=True)``.

    Returns ``(entries, final, error)`` where:
    - ``entries`` holds every symlink inside ``top`` traversed along the way plus ``final``;
    - ``final`` is the strictly resolved target path (or None if absent/broken/loop);
    - ``error`` is ``"broken"``, ``"loop"``, ``"outside"``, or None.
    """
    top_real = top.resolve()
    # Anchor relative paths without os.path.abspath collapsing '..' before directory symlinks are walked.
    raw_p = Path(path) if os.path.isabs(path) else Path.cwd() / path
    top_abs = Path(os.path.abspath(top))
    rel: Path | None = None
    for base in (top_abs, top_real):
        try:
            rel = raw_p.relative_to(base)
            break
        except ValueError:
            pass
    if rel is None:
        prefix = Path(raw_p.anchor)
        for idx, comp in enumerate(raw_p.parts[1:], start=1):
            if comp == "..":
                prefix = prefix.parent
            else:
                nxt_pre = prefix / comp
                if not os.path.lexists(nxt_pre):
                    break
                resolved_pre = _safe_resolve(nxt_pre)
                if resolved_pre is None or not os.path.exists(resolved_pre):
                    break
                prefix = resolved_pre
            if prefix == top_real:
                rel = Path(*raw_p.parts[idx + 1:])
                break
    if rel is None:
        return [raw_p], None, "outside"

    def under_top(p: Path) -> bool:
        return p == top_real or top_real in p.parents

    def ancestor_of_top(p: Path) -> bool:
        return p == top_real or p in top_real.parents

    cur = top_real
    parts = list(rel.parts)
    symlink_remaining = 0
    entries: list[Path] = []
    seen_entries: set[str] = set()
    hops = 0

    def record(p: Path) -> None:
        key = str(p)
        if key not in seen_entries:
            seen_entries.add(key)
            entries.append(p)

    while parts:
        comp = parts.pop(0)
        from_symlink = symlink_remaining > 0
        if symlink_remaining:
            symlink_remaining -= 1
        if comp in ("", "."):
            continue
        if comp == "..":
            cur = cur.parent
            continue
        nxt = cur / comp
        if not os.path.lexists(nxt):
            if from_symlink:
                return entries, None, "broken"
            tail = Path(cur, comp, *parts)
            if not under_top(cur):
                return entries, tail, "outside"
            record(tail)
            return entries, None, None  # genuinely absent optional path
        if nxt.is_symlink():
            if under_top(cur):
                record(nxt)
            else:
                try:
                    if not ancestor_of_top(nxt.resolve()):
                        return entries, nxt, "outside"
                except (OSError, RuntimeError):
                    return entries, nxt, "outside"
            hops += 1
            if hops > max_hops:
                return entries, None, "loop"
            raw = os.readlink(nxt)
            if os.path.isabs(raw):
                tp = Path(raw)
                cur = Path(tp.anchor)
                tparts = list(tp.parts[1:])
            else:
                tparts = list(Path(raw).parts)
            parts = tparts + parts
            symlink_remaining += len(tparts)
            continue
        cur = nxt

    final = _safe_resolve(cur)
    if final is None:
        return entries, None, "loop"
    if not under_top(final):
        return entries, final, "outside"
    try:
        strict_final = Path(os.path.realpath(path, strict=True))
    except OSError:
        return entries, None, "broken"
    if strict_final != final:
        if not under_top(strict_final):
            return entries, strict_final, "outside"
        final = strict_final
    record(final)
    return entries, final, None


def _flagged_files(top: Path) -> list[tuple[str, str]]:
    """``(tag, repo-relative path)`` for tracked files marked skip-worktree or assume-unchanged."""
    out = git(top, "ls-files", "-v", "-z", check=False)
    flagged = []
    for rec in out.split("\0"):
        if len(rec) >= 3 and rec[1] == " ":
            tag, rel = rec[0], rec[2:]
            if tag == "S" or tag.islower():
                flagged.append((tag, rel))
    return flagged


def _active_flagged_paths(top: Path) -> list[str]:
    """Flagged repo-relative paths to compare against HEAD (excluding absent sparse-checkout entries)."""
    flagged = _flagged_files(top)
    if not flagged:
        return []
    sparse = git(top, "config", "--bool", "core.sparseCheckout", check=False).strip() == "true"
    return [
        rel for tag, rel in flagged
        if not (sparse and tag == "S" and not os.path.lexists(top / rel))
    ]


def _diff_temp_index(top: Path, args: list[str], paths: list[str]) -> bytes:
    """Diff working-tree ``paths`` against HEAD using a scratch index (ignores index flags)."""
    if not paths or not head(top):
        return b""
    fd, idx = tempfile.mkstemp(prefix=".snakemolt-idx-")
    os.close(fd)
    os.unlink(idx)
    try:
        env = {**os.environ, "GIT_INDEX_FILE": idx}
        r = subprocess.run(["git", "-C", str(top), "read-tree", "HEAD"], env=env, capture_output=True)
        if r.returncode != 0:
            raise SnakemoltError(r.stderr.decode(errors="replace").strip())
        cmd = ["git", "-C", str(top), "diff", *args, "--ignore-submodules=dirty", "--", *(_lit(p) for p in paths)]
        r = subprocess.run(cmd, env=env, capture_output=True)
        if r.returncode != 0:
            raise SnakemoltError(r.stderr.decode(errors="replace").strip())
        return r.stdout
    finally:
        if os.path.exists(idx):
            os.unlink(idx)


def hidden_changes(root: Path) -> list[str]:
    """Repo-relative paths with edits or deletions hidden from ``git status`` by index flags."""
    if not is_repo(root) or not head(root):
        return []
    top = toplevel(root)
    candidates = _active_flagged_paths(top)
    if not candidates:
        return []
    out = _diff_temp_index(top, ["--name-only", "-z"], candidates)
    return [x for x in out.decode(errors="surrogateescape").split("\0") if x]


def flagged_paths(root: Path, paths: list[Path]) -> list[tuple[str, str]]:
    """``(display path, flag)`` for paths marked ``skip-worktree`` or ``assume-unchanged``."""
    if not paths or not is_repo(root):
        return []
    top = toplevel(root)
    flags = {rel: ("skip-worktree" if tag == "S" else "assume-unchanged") for tag, rel in _flagged_files(top)}
    if not flags:
        return []
    found = []
    for p in paths:
        p = Path(p)
        if in_tree(top, p.parent):
            r = relpath(top, p)
            if r in flags:
                shown = relpath(root, p) if in_tree(root, p.parent) else r
                found.append((shown, flags[r]))
    return found


def link_matches_head(root: Path, path: Path) -> bool:
    """Whether symlink ``path`` is committed in HEAD as a symlink with the same target string."""
    rel = relpath(root, path)
    entry = git(root, "ls-tree", "-z", "HEAD", "--", _lit(rel), check=False).split("\0")[0]
    if not entry.startswith("120000 blob "):
        return False
    committed = entry.split()[2].split("\t")[0]
    r = subprocess.run(
        ["git", "-C", str(root), "hash-object", "--stdin"],
        input=os.fsencode(os.readlink(path)),
        capture_output=True,
    )
    return r.returncode == 0 and r.stdout.decode().strip() == committed


def dirty_paths(root: Path, paths: list[Path], *, follow_links: bool = True) -> list[str]:
    """Paths among ``paths`` with uncommitted changes, including untracked, ignored,
    every file/directory symlink hop (when ``follow_links``), and edits hidden by index flags."""
    if not paths or not is_repo(root):
        return []
    top = toplevel(root)
    has_head = head(top) is not None
    problems: list[str] = []
    seen: set[str] = set()

    def add(key: str, msg: str) -> None:
        if key not in seen:
            seen.add(key)
            problems.append(msg)

    to_check: list[Path] = []
    seen_paths: set[str] = set()

    def enqueue(p: Path) -> None:
        rp = _safe_resolve(p.parent)
        if rp is None:
            return
        key = str(rp / p.name)
        if key not in seen_paths:
            seen_paths.add(key)
            to_check.append(Path(key))

    for p in paths:
        p = Path(p)
        if follow_links:
            entries, final, err = resolve_chain(top, p)
            rel = relpath(top, p) if in_tree(top, p.parent) else str(p)
            if err == "broken":
                add(rel, f"{rel} (broken symlink)")
            elif err == "loop":
                add(rel, f"{rel} (symlink loop)")
            elif err == "outside":
                add(f"outside:{rel}", f"{rel} (symlink points outside the Git repository: {final})")
            for entry in entries:
                if in_tree(top, entry.parent):
                    enqueue(entry)
        else:
            if _safe_resolve(p.parent) is None:
                add(str(p), f"{p} (symlink loop)")
                continue
            enqueue(p)
            if p.is_symlink() and not p.exists():
                rel = relpath(top, p) if in_tree(top, p.parent) else str(p)
                add(rel, f"{rel} (broken symlink)")

    in_repo = [p for p in to_check if in_tree(top, p.parent)]
    if in_repo:
        rels = [relpath(top, p) for p in in_repo]
        # --ignored + -z: handles accented/quoted names and files Git ignores; :(literal) disables globs
        out = git(top, "status", "--porcelain", "-z", "--untracked-files=all", "--ignored",
                  "--", *(_lit(r) for r in rels))
        for code, path in _parse_porcelain_z(out):
            suffix = " (ignored by Git, so in no commit)" if code == "!!" else ""
            add(path, path + suffix)

    top_real = top.resolve()
    repo_cache: dict[str, Path | None] = {}
    flagged = set(_active_flagged_paths(top)) if has_head else set()
    verify = []
    for p in in_repo:
        rel = relpath(top, p)
        if rel in seen:
            continue
        pk = str(p.parent.resolve())
        if pk not in repo_cache:
            repo_cache[pk] = _enclosing_repo(p.parent)
        p_top = repo_cache[pk]
        if p_top is not None and p_top != top_real and in_tree(top_real, p_top):
            parent_r = top_real
            for child_r in _nested_repo_chain(top_real, p_top):
                sub_rel = child_r.relative_to(parent_r).as_posix()
                shown_sub = child_r.relative_to(top_real).as_posix()
                expected_sha = _gitlink_commit(parent_r, sub_rel) if head(parent_r) is not None else None
                if expected_sha is None:
                    add(rel, f"{rel} (inside an untracked Git repository)")
                    break
                if head(child_r) != expected_sha:
                    add(rel, f"{rel} (submodule {shown_sub} commit differs from superproject HEAD)")
                    break
                parent_r = child_r
            else:
                if dirty_paths(p_top, [p], follow_links=False):
                    shown_sub = p_top.relative_to(top_real).as_posix()
                    add(rel, f"{rel} (uncommitted changes in submodule {shown_sub})")
            continue
        if has_head and (p.is_file() or p.is_symlink() or rel in flagged):
            verify.append(rel)

    # A cached stat match can hide edits even on unflagged files. Compare
    # only the requested files with a fresh HEAD index, respecting Git filters.
    if verify:
        changed = _diff_temp_index(top, ["--name-only", "-z"], verify)
        for rel in changed.decode(errors="surrogateescape").split("\0"):
            if not rel:
                continue
            if (top / rel).is_symlink():
                add(rel, f"{rel} (symlink differs from HEAD)")
            elif rel in flagged:
                kind = "modified" if os.path.lexists(top / rel) else "deleted"
                add(rel, f"{rel} ({kind}, hidden by Git index flags)")
            else:
                add(rel, f"{rel} (content differs from HEAD)")

    return problems


def ignored_entries(root: Path, paths: list[Path], *, follow_links: bool = False) -> list[tuple[str, Path, str]]:
    """``(display_path, abs_path, rule)`` for each path (and, when ``follow_links``, every
    file/directory symlink and target traversed in POSIX order) that Git ignores."""
    if not paths or not is_repo(root):
        return []
    top = toplevel(root)
    top_real = top.resolve()
    expanded: list[Path] = []
    seen: set[str] = set()
    for p in paths:
        p = Path(p)
        cands = resolve_chain(top, p)[0] if follow_links else [p]
        for cand in cands:
            rp = _safe_resolve(cand.parent)
            if rp is None or not (rp == top_real or top_real in rp.parents):
                continue
            key = str(rp / cand.name)
            if key not in seen:
                seen.add(key)
                expanded.append(Path(key))
    if not expanded:
        return []
    # Partition by registered submodule: ``git -C top check-ignore`` exits 128 on paths inside a
    # registered submodule, while untracked/ignored nested repos are checked cleanly by ``top``.
    by_repo: dict[Path, list[str]] = {}
    owner_cache: dict[str, Path] = {}
    for cand in expanded:
        pk = str(cand.parent)
        owner = owner_cache.get(pk)
        if owner is None:
            owner = owning_repo(top_real, cand.parent)
            owner_cache[pk] = owner
        by_repo.setdefault(owner, []).append(relpath(owner, cand))
    prefix = project_prefix(root)
    found: list[tuple[str, Path, str]] = []
    for owner, rels in by_repo.items():
        # Without -v Git lists only ignored paths (honoring '!' negation); --stdin -z avoids quoting.
        raw_hidden = git(owner, "check-ignore", "--stdin", "-z", ok_codes=(0, 1), stdin="\0".join(rels) + "\0")
        hidden = [x for x in raw_hidden.split("\0") if x]
        if not hidden:
            continue
        raw_verbose = git(owner, "check-ignore", "-v", "--stdin", "-z", ok_codes=(0, 1), stdin="\0".join(hidden) + "\0")
        fields = raw_verbose.split("\0")
        owner_prefix = "" if owner == top_real else owner.relative_to(top_real).as_posix() + "/"
        for i in range(0, len(fields) - 3, 4):
            source, linenum, pattern, path = fields[i : i + 4]
            if not path:
                continue
            full_rel = owner_prefix + path
            rule = f"{owner_prefix if source and not os.path.isabs(source) else ''}{source}:{linenum}:{pattern}"
            display = full_rel[len(prefix) + 1:] if prefix and full_rel.startswith(prefix + "/") else full_rel
            found.append((display, owner / path, rule))
    return found


def ignored(root: Path, paths: list[Path], *, follow_links: bool = False) -> list[tuple[str, str]]:
    """(path, rule) for each of ``paths`` (and, when ``follow_links``, symlink chains) that Git ignores."""
    return [(display, rule) for display, _abs, rule in ignored_entries(root, paths, follow_links=follow_links)]


def link_problems(root: Path, paths: list[Path]) -> list[tuple[str, str, str | None]]:
    """``(display_path, kind, detail)`` for broken, cyclic, or out-of-repo symlink chains."""
    if not paths or not is_repo(root):
        return []
    top = toplevel(root)
    out: list[tuple[str, str, str | None]] = []
    for p in paths:
        p = Path(p)
        _entries, final, err = resolve_chain(top, p)
        if err is not None:
            shown = relpath(root, p) if p.parent.exists() and in_tree(root, p.parent) else str(p)
            detail = str(final) if final is not None else (os.readlink(p) if p.is_symlink() else None)
            out.append((shown, err, detail))
    return out


def outside_links(root: Path, paths: list[Path]) -> list[tuple[str, str]]:
    """``(path, target)`` for symlinks in ``paths`` whose chain steps outside the Git repo."""
    return [(shown, detail or "") for shown, kind, detail in link_problems(root, paths) if kind == "outside"]


def external_untracked_links(root: Path, paths: list[Path]) -> list[Path]:
    """Absolute paths of untracked symlink-chain hops outside ``root`` (inside ``toplevel``)."""
    if not paths or not is_repo(root):
        return []
    top = toplevel(root)
    top_real = top.resolve()
    if top_real == Path(root).resolve():
        return []
    has_head = head(top) is not None
    cands: list[str] = []
    nested_untracked: list[Path] = []
    repo_cache: dict[str, Path | None] = {}
    for p in paths:
        p = Path(p)
        entries, _final, _err = resolve_chain(top, p)
        for step in entries:
            if step.parent.exists() and in_tree(top, step.parent) and not in_tree(root, step.parent):
                pk = str(step.parent.resolve())
                if pk not in repo_cache:
                    repo_cache[pk] = _enclosing_repo(step.parent)
                s_top = repo_cache[pk]
                if s_top is not None and s_top != top_real and in_tree(top_real, s_top):
                    outer_sub = _nested_repo_chain(top_real, s_top)[0]
                    sub_rel = outer_sub.relative_to(top_real).as_posix()
                    if (not has_head or _gitlink_commit(top, sub_rel) is None) and outer_sub not in nested_untracked:
                        nested_untracked.append(outer_sub)
                    continue
                rel = relpath(top, step)
                if rel not in cands:
                    cands.append(rel)
    found: list[Path] = []
    if cands:
        out = git(top, "status", "--porcelain", "-z", "--untracked-files=all",
                  "--", *(_lit(r) for r in cands), check=False)
        found = [top_real / path for code, path in _parse_porcelain_z(out) if code == "??"]
    for sub in nested_untracked:
        if sub not in found:
            found.append(sub)
    return found


def is_committed(root: Path, path: Path) -> bool:
    """Whether ``path`` exists in HEAD with the same entry type and no uncommitted or hidden edits.

    Uses ``git status`` (and an independent scratch-index diff)
    rather than ``git hash-object`` so clean files committed before a ``.gitattributes`` filter
    change (e.g. CRLF with ``text=auto``) are not falsely flagged.
    """
    p = Path(path)
    if not is_repo(root) or head(root) is None or not os.path.lexists(p):
        return False
    top = toplevel(root)
    if not in_tree(top, p.parent):
        return False
    if p.is_symlink():
        return link_matches_head(root, p)
    if not p.is_file():
        return False
    rel = relpath(root, p)
    entry = git(root, "ls-tree", "-z", "HEAD", "--", _lit(rel), check=False).split("\0")[0]
    if not entry or entry.startswith("120000 ") or entry.startswith("160000 "):
        return False
    top_rel = relpath(top, p)
    status = git(top, "status", "--porcelain", "-z", "--untracked-files=all", "--ignored",
                 "--", _lit(top_rel))
    return not status and not _diff_temp_index(top, ["--name-only", "-z"], [top_rel])


def matches_head(root: Path, path: Path) -> bool:
    """Whether ``path`` exists in HEAD as a regular file with no uncommitted or hidden edits."""
    return not Path(path).is_symlink() and is_committed(root, path)


def is_dirty(root: Path) -> bool:
    # Ignore dirty submodule worktrees (captured separately in each submodule's patch),
    # scope untracked files to ``root`` (so sibling directories outside a nested project do
    # not pollute it), while still reporting tracked changes, moved gitlinks, and hidden edits.
    if not is_repo(root):
        return False
    if git(root, "status", "--porcelain", "-z", "--untracked-files=no", "--ignore-submodules=dirty", check=False):
        return True
    if untracked(root):
        return True
    return bool(hidden_changes(root))


def blob_id(root: Path, path: Path) -> str | None:
    """Git blob id of a file's committed content, or None if it is not committed."""
    rel = relpath(root, path)
    # "./": relative to root, which may be a subdirectory of the repository
    out = git(root, "rev-parse", "--verify", "-q", f"HEAD:./{rel}", check=False).strip()
    return out or None


def show(root: Path, rev: str, path: str) -> str:
    return git(root, "show", f"{rev}:{path}")


def show_bytes(root: Path, rev: str, path: str) -> bytes:
    r = subprocess.run(["git", "-C", str(root), "show", f"{rev}:{path}"], capture_output=True)
    if r.returncode != 0:
        raise SnakemoltError(f"git show {rev}:{path} failed: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def _symlink_add_patch(top: Path, rel: str, target_bytes: bytes) -> bytes:
    """Emit a ``new file mode 120000`` Git patch for symlink ``rel`` without touching ``.git/``.

    ``git diff --no-index -- /dev/null <link>`` produces empty output when ``<link>`` points to a
    directory; using an isolated scratch index and object directory handles every symlink cleanly.
    """
    with tempfile.TemporaryDirectory(prefix="snakemolt-link-") as scratch:
        objs = os.path.join(scratch, "objs")
        os.makedirs(objs)
        env = {**os.environ, "GIT_INDEX_FILE": os.path.join(scratch, "idx"), "GIT_OBJECT_DIRECTORY": objs}

        def run_git(*cmd: str, input_bytes: bytes | None = None) -> bytes:
            r = subprocess.run(["git", "-C", str(top), *cmd], input=input_bytes, env=env, capture_output=True)
            if r.returncode != 0:
                msg = r.stderr.decode(errors="replace").strip() or f"git {cmd[0]} failed"
                raise SnakemoltError(msg)
            return r.stdout

        sha = run_git("hash-object", "-w", "--stdin", input_bytes=target_bytes).decode().strip()
        empty_tree = run_git("mktree", input_bytes=b"").decode().strip()
        run_git("update-index", "--add", "--cacheinfo", f"120000,{sha},{rel}")
        return run_git("diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", empty_tree)


def untracked(root: Path) -> list[str]:
    return [x for x in git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0") if x]


def patch(root: Path, cap: int = PATCH_CAP_BYTES, extra: list[Path | str] = ()) -> dict | None:
    """Uncommitted changes, untracked files inside ``root`` included; None when clean.

    All paths in the generated patch are relative to the Git repository root so ``git apply``
    at the repository root restores nested projects to the right subdirectory, without sweeping
    up unrelated untracked files outside ``root``.
    ``extra``: absolute ``Path``s (or ``root``-relative strings) to add as untracked, such as
    ignored files or external symlink targets.
    """
    if not is_repo(root) or not (is_dirty(root) or extra):
        return None
    top = toplevel(root)
    prefix = project_prefix(root)
    extra_rels: list[str] = []
    for e in extra:
        p = Path(e)
        if not p.is_absolute():
            p = Path(root) / p
        if os.path.lexists(p) and p.parent.exists() and in_tree(top, p.parent):
            rel = relpath(top, p)
            if rel not in extra_rels:
                extra_rels.append(rel)
    # Keep raw diff bytes (including CRLF, non-UTF8 and Git binary patches).
    # Submodule worktrees are captured separately, not as "-dirty" gitlinks.
    files = []
    with tempfile.TemporaryFile() as output:
        def append_diff(*args: str, ok=(0,)):
            cmd = ["git", "-C", str(top), "diff", "--binary", "--no-ext-diff", "--no-textconv", *args]
            result = subprocess.run(cmd, stdout=output, stderr=subprocess.PIPE)
            if result.returncode not in ok:
                raise SnakemoltError(result.stderr.decode(errors="replace").strip())

        has_head = head(top) is not None
        flagged = _active_flagged_paths(top) if has_head else []
        if has_head:
            if flagged:
                in_head = [f for f in flagged if git(top, "ls-tree", "-z", "HEAD", "--", _lit(f), check=False).strip()]
                not_in_head = [f for f in flagged if f not in set(in_head) and os.path.lexists(top / f)]
                # Exclude all flagged paths from ordinary diff HEAD (which would emit stale staged
                # index hunks instead of the executed working tree), then diff them directly from HEAD.
                excludes = [f":(literal,exclude){f}" for f in flagged]
                append_diff("--ignore-submodules=dirty", "HEAD", "--", ".", *excludes)
                if in_head:
                    output.write(_diff_temp_index(top, ["--binary", "--no-ext-diff", "--no-textconv"], in_head))
                for f in not_in_head:
                    if f not in extra_rels:
                        extra_rels.append(f)
            else:
                append_diff("--ignore-submodules=dirty", "HEAD")
        else:
            append_diff("--cached")
            append_diff()
        over = False
        # Untracked files scoped to the project directory, encoded relative to the repo root
        listed = [f"{prefix}/{u}" if prefix else u for u in untracked(root)]
        for rel in listed + [e for e in extra_rels if e not in listed]:
            p = top / rel
            link_bytes: bytes | None = None
            if p.is_symlink():
                link_bytes = os.fsencode(os.readlink(p))
                size, sha = len(link_bytes), hashlib.sha256(link_bytes).hexdigest()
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
            if link_bytes is not None:
                output.write(_symlink_add_patch(top, rel, link_bytes))
            else:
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
        dirty = is_dirty(Path(root) / path) if flag != "-" else None
        subs.append({"path": path, "commit": sha, "state": {" ": "ok", "+": "differs", "-": "uninitialized", "U": "conflict"}.get(flag, flag), "dirty": dirty})
    return subs
