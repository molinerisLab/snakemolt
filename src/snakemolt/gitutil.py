"""Thin wrappers around the git command line. Only ``save`` and ``workspace`` commands change the repository."""

from __future__ import annotations

import hashlib
import os
import shlex
import subprocess
import tempfile
from pathlib import Path

from .errors import SnakemoltError

PATCH_CAP_BYTES = 5 * 1024 * 1024


def git(root: Path, *args: str, check: bool = True, ok_codes: tuple = (0,), stdin: str | None = None) -> str:
    try:
        git_result = subprocess.run(["git", "-C", str(root), *args], input=stdin, capture_output=True, text=True)
    except FileNotFoundError:
        raise SnakemoltError("git is not installed or not on PATH.") from None
    if check and git_result.returncode not in ok_codes:
        raise SnakemoltError(f"git {' '.join(args)} failed: {git_result.stderr.strip()}")
    return git_result.stdout


def run_shown(root: Path, *args: str) -> str:
    """Run a Git command that changes something, after showing it to the user."""
    print(f"  git {shlex.join(args)}", flush=True)
    return git(root, *args)


def _parse_porcelain_z(out: str) -> list[tuple[str, str]]:
    """Parse ``git status --porcelain -z`` into ``(XY_code, raw_repo_path)`` pairs."""
    tokens = out.split("\0")
    entries: list[tuple[str, str]] = []
    token_index = 0
    while token_index < len(tokens):
        status_entry = tokens[token_index]
        token_index += 1
        if len(status_entry) < 4:
            continue
        code, path = status_entry[:2], status_entry[3:]
        entries.append((code, path))
        if "R" in code or "C" in code:
            token_index += 1  # consume source path of rename/copy
    return entries


def changes(root: Path) -> list[tuple[str, str]]:
    """``(XY_code, repo-relative path)`` of every uncommitted file; a nested repository's path ends in ``/``."""
    return _parse_porcelain_z(git(root, "status", "--porcelain", "-z", "--untracked-files=all"))


def ignored_paths(root: Path, paths: list[str]) -> list[str]:
    """What exists on disk under ``paths`` and Git ignores, relative to ``root``, its repository's root.

    A folder that an ignore rule matches is listed as a whole, other ignored files one by one.
    """
    out = git(root, "status", "--porcelain", "-z", "--ignored=matching", "--untracked-files=all", "--",
              *(_literal_pathspec(path) for path in paths))
    return [path.rstrip("/") for code, path in _parse_porcelain_z(out) if code == "!!"]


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
    resolved_root = Path(root).resolve()
    if resolved_root == top:
        return None
    return resolved_root.relative_to(top).as_posix()


def is_linked_checkout(root: Path) -> bool:
    """Whether ``root`` was made by ``git worktree add``: its Git folder is inside another checkout's."""
    git_dir = git(root, "rev-parse", "--absolute-git-dir").removesuffix("\n")
    common = git(root, "rev-parse", "--git-common-dir").removesuffix("\n")
    return Path(git_dir).resolve() != (Path(root) / common).resolve()


def checkouts(root: Path) -> list[dict[str, str]]:
    """The fields of each entry of ``git worktree list``, such as ``worktree`` and ``branch``, main one first."""
    records = git(root, "worktree", "list", "--porcelain", "-z", check=False).split("\0\0")
    return [dict(field.partition(" ")[::2] for field in record.split("\0") if field) for record in records if record]


def main_worktree(root: Path) -> Path | None:
    """Find the corresponding project in Git's primary checkout, regardless of branch."""
    from .project import SETTINGS_FILE

    if not is_repo(root) or not is_linked_checkout(root):
        return None
    # Git always lists the main checkout first. Skipping a bare first record
    # would incorrectly elect an arbitrary linked worktree as the cache owner.
    first = next(iter(checkouts(root)), {})
    if "bare" in first or "worktree" not in first:
        return None
    main = Path(first["worktree"])
    candidate = main / (project_prefix(root) or "")
    if not in_tree(main, candidate) or not (candidate / SETTINGS_FILE).is_file():
        return None
    return candidate


def is_connected(root: Path) -> bool:
    """False if ``root`` is a linked checkout whose Git folder is missing or belongs to another checkout.

    Git stores absolute paths both ways. After the project is moved, Git finds nothing. After it is
    copied, the copy's linked checkouts still use the original's Git folder and would commit there.
    """
    link = Path(root) / ".git"
    if not link.is_file():
        return True
    git_dir = Path(root) / link.read_text().removeprefix("gitdir:").strip()
    if not git_dir.is_dir():
        return False
    back_link = git_dir / "gitdir"
    if not back_link.is_file():  # a submodule's Git folder has none
        return True
    recorded = git_dir / back_link.read_text().strip()
    return recorded.exists() and recorded.samefile(link)


def require_usable_checkout(root: Path) -> None:
    """Refuse a checkout in which Snakemolt would record wrong or incomplete commits."""
    if not is_connected(root):
        root = Path(root).resolve()
        if root.parent.name == "worktrees":
            repair = f"Run 'snakemolt workspace list' in the main project ({root.parent.parent})"
        else:
            repair = f"Run 'git worktree repair {shlex.quote(str(root))}' in the main project"
        raise SnakemoltError(
            f"Git no longer connects {root} to its project, probably because one of them was moved or copied. "
            f"{repair} to reconnect it."
        )
    if (Path(root) / ".snakemolt/shared-results").is_symlink():
        raise SnakemoltError(
            f"{root} was made by 'derive --worktree', which workspaces replace. Its results are already in the main "
            "project's results/. Commit your changes here, then run "
            f"'git merge {current_branch(root) or head(root)}' in the main project, and use it there."
        )
    refuse_submodules(root)


def _safe_resolve(path: Path) -> Path | None:
    """Resolve ``path``, returning None on ``OSError`` or Python 3.12's ``RuntimeError`` for symlink loops."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return None


def in_tree(base: Path, path: Path) -> bool:
    resolved_path = _safe_resolve(path)
    resolved_base = _safe_resolve(base)
    return (
        resolved_path is not None
        and resolved_base is not None
        and (resolved_path == resolved_base or resolved_base in resolved_path.parents)
    )


def relpath(root: Path, path: Path) -> str:
    """``path`` relative to ``root``, without following a link in its last component.

    Resolving the whole path would check a link's committed target instead of the link.
    """
    absolute_path = Path(os.path.abspath(path))
    return (absolute_path.parent.resolve().relative_to(Path(root).resolve()) / absolute_path.name).as_posix()


def head(root: Path) -> str | None:
    out = git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).strip()
    return out or None


def current_branch(root: Path) -> str | None:
    """Name of the checked-out branch, or None when HEAD points directly at a commit."""
    return git(root, "symbolic-ref", "-q", "--short", "HEAD", check=False).strip() or None


def exclude(root: Path, pattern: str) -> None:
    """Add ``pattern`` to the repository's untracked ignore file, which all its checkouts share."""
    exclude_file = Path(root) / git(root, "rev-parse", "--git-path", "info/exclude").removesuffix("\n")
    text = exclude_file.read_text() if exclude_file.is_file() else ""
    if pattern in text.splitlines():
        return
    exclude_file.parent.mkdir(exist_ok=True)
    with exclude_file.open("a") as stream:
        stream.write(("\n" if text and not text.endswith("\n") else "") + pattern + "\n")


def _literal_pathspec(rel: str) -> str:
    """Wrap a path as a Git literal pathspec so glob characters (``[``, ``*``, ``?``, ``:``) match literally."""
    return f":(literal){rel}"


def _enclosing_repo(path: Path) -> Path | None:
    """Resolved Git toplevel enclosing ``path`` (walking up from absent directories), or None."""
    directory = path
    while not directory.exists() and directory != directory.parent:
        directory = directory.parent
    if directory.is_file():
        directory = directory.parent
    return toplevel(directory).resolve() if directory.is_dir() and is_repo(directory) else None


def submodule_paths(root: Path) -> list[str]:
    """Paths of all submodules (index entries of mode 160000) of the Git repository that contains ``root``."""
    if not is_repo(root):
        return []
    staged_entries = git(toplevel(root), "ls-files", "--stage", "-z").split("\0")
    return [entry.partition("\t")[2] for entry in staged_entries if entry.startswith("160000 ")]


def refuse_submodules(root: Path) -> None:
    """The project's commits and patches hold only a submodule's commit id, not the files that a run uses."""
    paths = submodule_paths(root)
    if paths:
        listing = "\n".join(f"  {path}" for path in paths)
        raise SnakemoltError(
            f"Git submodules are not supported, because the project's commits do not contain their files:\n{listing}\n"
            "To track the files in the project, for each one: run 'git rm --cached <path>', delete <path>/.git and "
            "the submodule's entry in .gitmodules, if any, then 'git add' the folder and commit. "
            "The module's own history does not come along: keep its original repository."
        )


def _outermost_nested_repo(top_real: Path, inner_top: Path) -> Path:
    """The Git repository directly inside ``top_real`` that is or contains the nested ``inner_top``."""
    outermost = inner_top
    enclosing_repo = _enclosing_repo(outermost.parent)
    while enclosing_repo is not None and enclosing_repo != top_real and in_tree(top_real, enclosing_repo):
        outermost = enclosing_repo
        enclosing_repo = _enclosing_repo(outermost.parent)
    return outermost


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
    raw_path = Path(path) if os.path.isabs(path) else Path.cwd() / path
    top_abs = Path(os.path.abspath(top))
    rel: Path | None = None
    for base in (top_abs, top_real):
        try:
            rel = raw_path.relative_to(base)
            break
        except ValueError:
            pass
    if rel is None:
        prefix = Path(raw_path.anchor)
        for component_index, path_component in enumerate(raw_path.parts[1:], start=1):
            if path_component == "..":
                prefix = prefix.parent
            else:
                next_prefix = prefix / path_component
                if not os.path.lexists(next_prefix):
                    break
                resolved_prefix = _safe_resolve(next_prefix)
                if resolved_prefix is None or not os.path.exists(resolved_prefix):
                    break
                prefix = resolved_prefix
            if prefix == top_real:
                rel = Path(*raw_path.parts[component_index + 1:])
                break
    if rel is None:
        return [raw_path], None, "outside"

    def under_top(entry_path: Path) -> bool:
        return entry_path == top_real or top_real in entry_path.parents

    def ancestor_of_top(entry_path: Path) -> bool:
        return entry_path == top_real or entry_path in top_real.parents

    current_path = top_real
    parts = list(rel.parts)
    symlink_remaining = 0
    entries: list[Path] = []
    seen_entries: set[str] = set()
    hops = 0

    def record(entry_path: Path) -> None:
        key = str(entry_path)
        if key not in seen_entries:
            seen_entries.add(key)
            entries.append(entry_path)

    while parts:
        path_component = parts.pop(0)
        from_symlink = symlink_remaining > 0
        if symlink_remaining:
            symlink_remaining -= 1
        if path_component in ("", "."):
            continue
        if path_component == "..":
            current_path = current_path.parent
            continue
        next_path = current_path / path_component
        if not os.path.lexists(next_path):
            if from_symlink:
                return entries, None, "broken"
            tail = Path(current_path, path_component, *parts)
            if not under_top(current_path):
                return entries, tail, "outside"
            record(tail)
            return entries, None, None  # genuinely absent optional path
        if next_path.is_symlink():
            if under_top(current_path):
                record(next_path)
            else:
                try:
                    if not ancestor_of_top(next_path.resolve()):
                        return entries, next_path, "outside"
                except (OSError, RuntimeError):
                    return entries, next_path, "outside"
            hops += 1
            if hops > max_hops:
                return entries, None, "loop"
            raw = os.readlink(next_path)
            if os.path.isabs(raw):
                link_target = Path(raw)
                current_path = Path(link_target.anchor)
                target_parts = list(link_target.parts[1:])
            else:
                target_parts = list(Path(raw).parts)
            parts = target_parts + parts
            symlink_remaining += len(target_parts)
            continue
        current_path = next_path

    final = _safe_resolve(current_path)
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
    for index_entry in out.split("\0"):
        if len(index_entry) >= 3 and index_entry[1] == " ":
            tag, rel = index_entry[0], index_entry[2:]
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
    fd, temporary_index = tempfile.mkstemp(prefix=".snakemolt-idx-")
    os.close(fd)
    os.unlink(temporary_index)
    try:
        env = {**os.environ, "GIT_INDEX_FILE": temporary_index}
        git_result = subprocess.run(["git", "-C", str(top), "read-tree", "HEAD"], env=env, capture_output=True)
        if git_result.returncode != 0:
            raise SnakemoltError(git_result.stderr.decode(errors="replace").strip())
        git_command = [
            "git",
            "-C",
            str(top),
            "diff",
            *args,
            "--",
            *(_literal_pathspec(pathspec) for pathspec in paths),
        ]
        git_result = subprocess.run(git_command, env=env, capture_output=True)
        if git_result.returncode != 0:
            raise SnakemoltError(git_result.stderr.decode(errors="replace").strip())
        return git_result.stdout
    finally:
        if os.path.exists(temporary_index):
            os.unlink(temporary_index)


def hidden_changes(root: Path) -> list[str]:
    """Repo-relative paths with edits or deletions hidden from ``git status`` by index flags."""
    if not is_repo(root) or not head(root):
        return []
    top = toplevel(root)
    candidates = _active_flagged_paths(top)
    if not candidates:
        return []
    out = _diff_temp_index(top, ["--name-only", "-z"], candidates)
    return [relative_path for relative_path in out.decode(errors="surrogateescape").split("\0") if relative_path]


def flagged_paths(root: Path, paths: list[Path]) -> list[tuple[str, str]]:
    """``(display path, flag)`` for paths marked ``skip-worktree`` or ``assume-unchanged``."""
    if not paths or not is_repo(root):
        return []
    top = toplevel(root)
    flags = {rel: ("skip-worktree" if tag == "S" else "assume-unchanged") for tag, rel in _flagged_files(top)}
    if not flags:
        return []
    found = []
    for candidate_path in paths:
        candidate_path = Path(candidate_path)
        if in_tree(top, candidate_path.parent):
            repo_relative_path = relpath(top, candidate_path)
            if repo_relative_path in flags:
                shown = (
                    relpath(root, candidate_path)
                    if in_tree(root, candidate_path.parent)
                    else repo_relative_path
                )
                found.append((shown, flags[repo_relative_path]))
    return found


def link_matches_head(root: Path, path: Path) -> bool:
    """Whether symlink ``path`` is committed in HEAD as a symlink with the same target string."""
    rel = relpath(root, path)
    entry = git(root, "ls-tree", "-z", "HEAD", "--", _literal_pathspec(rel), check=False).split("\0")[0]
    if not entry.startswith("120000 blob "):
        return False
    committed = entry.split()[2].split("\t")[0]
    git_result = subprocess.run(
        ["git", "-C", str(root), "hash-object", "--stdin"],
        input=os.fsencode(os.readlink(path)),
        capture_output=True,
    )
    return git_result.returncode == 0 and git_result.stdout.decode().strip() == committed


def dirty_paths(root: Path, paths: list[Path], *, follow_links: bool = True) -> list[str]:
    """Paths among ``paths`` with uncommitted changes, including untracked, ignored,
    every file/directory symlink hop (when ``follow_links``), and edits hidden by index flags."""
    if not paths or not is_repo(root):
        return []
    top = toplevel(root)
    has_head = head(top) is not None
    problems: list[str] = []
    seen: set[str] = set()

    def add(key: str, message: str) -> None:
        if key not in seen:
            seen.add(key)
            problems.append(message)

    to_check: list[Path] = []
    seen_paths: set[str] = set()

    def enqueue(candidate_path: Path) -> None:
        resolved_parent = _safe_resolve(candidate_path.parent)
        if resolved_parent is None:
            return
        key = str(resolved_parent / candidate_path.name)
        if key not in seen_paths:
            seen_paths.add(key)
            to_check.append(Path(key))

    for candidate_path in paths:
        candidate_path = Path(candidate_path)
        if follow_links:
            entries, final, link_error = resolve_chain(top, candidate_path)
            rel = relpath(top, candidate_path) if in_tree(top, candidate_path.parent) else str(candidate_path)
            if link_error == "broken":
                add(rel, f"{rel} (broken symlink)")
            elif link_error == "loop":
                add(rel, f"{rel} (symlink loop)")
            elif link_error == "outside":
                add(f"outside:{rel}", f"{rel} (symlink points outside the Git repository: {final})")
            for entry in entries:
                if in_tree(top, entry.parent):
                    enqueue(entry)
        else:
            if _safe_resolve(candidate_path.parent) is None:
                add(str(candidate_path), f"{candidate_path} (symlink loop)")
                continue
            enqueue(candidate_path)
            if candidate_path.is_symlink() and not candidate_path.exists():
                rel = relpath(top, candidate_path) if in_tree(top, candidate_path.parent) else str(candidate_path)
                add(rel, f"{rel} (broken symlink)")

    in_repo = [candidate_path for candidate_path in to_check if in_tree(top, candidate_path.parent)]
    if in_repo:
        rels = [relpath(top, candidate_path) for candidate_path in in_repo]
        # --ignored + -z: handles accented/quoted names and files Git ignores; :(literal) disables globs
        out = git(top, "status", "--porcelain", "-z", "--untracked-files=all", "--ignored",
                  "--", *(_literal_pathspec(pathspec) for pathspec in rels))
        for code, path in _parse_porcelain_z(out):
            suffix = " (ignored by Git, so in no commit)" if code == "!!" else ""
            add(path, path + suffix)

    top_real = top.resolve()
    repo_cache: dict[str, Path | None] = {}
    flagged = set(_active_flagged_paths(top)) if has_head else set()
    verify = []
    for candidate_path in in_repo:
        rel = relpath(top, candidate_path)
        if rel in seen:
            continue
        parent_key = str(candidate_path.parent.resolve())
        if parent_key not in repo_cache:
            repo_cache[parent_key] = _enclosing_repo(candidate_path.parent)
        parent_repo_top = repo_cache[parent_key]
        if parent_repo_top is not None and parent_repo_top != top_real and in_tree(top_real, parent_repo_top):
            add(rel, f"{rel} (inside an untracked Git repository)")
            continue
        if has_head and (candidate_path.is_file() or candidate_path.is_symlink() or rel in flagged):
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
    for candidate_path in paths:
        candidate_path = Path(candidate_path)
        candidate_paths = resolve_chain(top, candidate_path)[0] if follow_links else [candidate_path]
        for candidate in candidate_paths:
            resolved_parent = _safe_resolve(candidate.parent)
            if resolved_parent is None or not (resolved_parent == top_real or top_real in resolved_parent.parents):
                continue
            key = str(resolved_parent / candidate.name)
            if key not in seen:
                seen.add(key)
                expanded.append(Path(key))
    if not expanded:
        return []
    rels = [relpath(top_real, candidate) for candidate in expanded]
    # Without -v Git lists only ignored paths (honoring '!' negation); --stdin -z avoids quoting.
    raw_hidden = git(top_real, "check-ignore", "--stdin", "-z", ok_codes=(0, 1), stdin="\0".join(rels) + "\0")
    hidden = [relative_path for relative_path in raw_hidden.split("\0") if relative_path]
    if not hidden:
        return []
    raw_verbose = git(top_real, "check-ignore", "-v", "--stdin", "-z", ok_codes=(0, 1), stdin="\0".join(hidden) + "\0")
    fields = raw_verbose.split("\0")
    prefix = project_prefix(root)
    found: list[tuple[str, Path, str]] = []
    for field_index in range(0, len(fields) - 3, 4):
        source, line_number, pattern, path = fields[field_index : field_index + 4]
        if not path:
            continue
        display = path[len(prefix) + 1:] if prefix and path.startswith(prefix + "/") else path
        found.append((display, top_real / path, f"{source}:{line_number}:{pattern}"))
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
    for candidate_path in paths:
        candidate_path = Path(candidate_path)
        _entries, final, link_error = resolve_chain(top, candidate_path)
        if link_error is not None:
            shown = (
                relpath(root, candidate_path)
                if candidate_path.parent.exists() and in_tree(root, candidate_path.parent)
                else str(candidate_path)
            )
            detail = (
                str(final)
                if final is not None
                else (os.readlink(candidate_path) if candidate_path.is_symlink() else None)
            )
            out.append((shown, link_error, detail))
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
    candidate_paths: list[str] = []
    nested_untracked: list[Path] = []
    repo_cache: dict[str, Path | None] = {}
    for candidate_path in paths:
        candidate_path = Path(candidate_path)
        entries, _final, _link_error = resolve_chain(top, candidate_path)
        for step in entries:
            if step.parent.exists() and in_tree(top, step.parent) and not in_tree(root, step.parent):
                parent_key = str(step.parent.resolve())
                if parent_key not in repo_cache:
                    repo_cache[parent_key] = _enclosing_repo(step.parent)
                parent_repo_top = repo_cache[parent_key]
                if parent_repo_top is not None and parent_repo_top != top_real and in_tree(top_real, parent_repo_top):
                    outermost_nested_repo = _outermost_nested_repo(top_real, parent_repo_top)
                    if outermost_nested_repo not in nested_untracked:
                        nested_untracked.append(outermost_nested_repo)
                    continue
                rel = relpath(top, step)
                if rel not in candidate_paths:
                    candidate_paths.append(rel)
    found: list[Path] = []
    if candidate_paths:
        out = git(top, "status", "--porcelain", "-z", "--untracked-files=all",
                  "--", *(_literal_pathspec(pathspec) for pathspec in candidate_paths), check=False)
        found = [top_real / path for code, path in _parse_porcelain_z(out) if code == "??"]
    for nested_path in nested_untracked:
        if nested_path not in found:
            found.append(nested_path)
    return found


def is_committed(root: Path, path: Path) -> bool:
    """Whether ``path`` exists in HEAD with the same entry type and no uncommitted or hidden edits.

    Uses ``git status`` (and an independent scratch-index diff)
    rather than ``git hash-object`` so clean files committed before a ``.gitattributes`` filter
    change (e.g. CRLF with ``text=auto``) are not falsely flagged.
    """
    candidate_path = Path(path)
    if not is_repo(root) or head(root) is None or not os.path.lexists(candidate_path):
        return False
    top = toplevel(root)
    if not in_tree(top, candidate_path.parent):
        return False
    if candidate_path.is_symlink():
        return link_matches_head(root, candidate_path)
    if not candidate_path.is_file():
        return False
    rel = relpath(root, candidate_path)
    entry = git(root, "ls-tree", "-z", "HEAD", "--", _literal_pathspec(rel), check=False).split("\0")[0]
    if not entry or entry.startswith("120000 ") or entry.startswith("160000 "):
        return False
    top_rel = relpath(top, candidate_path)
    status = git(top, "status", "--porcelain", "-z", "--untracked-files=all", "--ignored",
                 "--", _literal_pathspec(top_rel))
    return not status and not _diff_temp_index(top, ["--name-only", "-z"], [top_rel])


def is_dirty(root: Path) -> bool:
    # Scope untracked files to ``root`` (so sibling directories outside a nested project do
    # not pollute it), while still reporting tracked changes and hidden edits.
    if not is_repo(root):
        return False
    if git(root, "status", "--porcelain", "-z", "--untracked-files=no", check=False):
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
    git_result = subprocess.run(["git", "-C", str(root), "show", f"{rev}:{path}"], capture_output=True)
    if git_result.returncode != 0:
        raise SnakemoltError(f"git show {rev}:{path} failed: {git_result.stderr.decode(errors='replace').strip()}")
    return git_result.stdout


def _symlink_add_patch(top: Path, rel: str, target_bytes: bytes) -> bytes:
    """Emit a ``new file mode 120000`` Git patch for symlink ``rel`` without touching ``.git/``.

    ``git diff --no-index -- /dev/null <link>`` produces empty output when ``<link>`` points to a
    directory; using an isolated scratch index and object directory handles every symlink cleanly.
    """
    with tempfile.TemporaryDirectory(prefix="snakemolt-link-") as scratch:
        objects_dir = os.path.join(scratch, "objs")
        os.makedirs(objects_dir)
        env = {**os.environ, "GIT_INDEX_FILE": os.path.join(scratch, "idx"), "GIT_OBJECT_DIRECTORY": objects_dir}

        def run_git(*cmd: str, input_bytes: bytes | None = None) -> bytes:
            git_result = subprocess.run(
                ["git", "-C", str(top), *cmd], input=input_bytes, env=env, capture_output=True
            )
            if git_result.returncode != 0:
                error_message = git_result.stderr.decode(errors="replace").strip() or f"git {cmd[0]} failed"
                raise SnakemoltError(error_message)
            return git_result.stdout

        sha = run_git("hash-object", "-w", "--stdin", input_bytes=target_bytes).decode().strip()
        empty_tree = run_git("mktree", input_bytes=b"").decode().strip()
        run_git("update-index", "--add", "--cacheinfo", f"120000,{sha},{rel}")
        return run_git("diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", empty_tree)


def untracked(root: Path) -> list[str]:
    return [
        relative_path
        for relative_path in git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
        if relative_path
    ]


def patch(root: Path, max_bytes: int = PATCH_CAP_BYTES, extra: list[Path | str] = ()) -> dict | None:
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
    for extra_path in extra:
        source_path = Path(extra_path)
        if not source_path.is_absolute():
            source_path = Path(root) / source_path
        if os.path.lexists(source_path) and source_path.parent.exists() and in_tree(top, source_path.parent):
            rel = relpath(top, source_path)
            if rel not in extra_rels:
                extra_rels.append(rel)
    # Keep raw diff bytes (including CRLF, non-UTF8 and Git binary patches).
    files = []
    with tempfile.TemporaryFile() as output:
        def append_diff(*args: str, ok=(0,)):
            git_command = ["git", "-C", str(top), "diff", "--binary", "--no-ext-diff", "--no-textconv", *args]
            result = subprocess.run(git_command, stdout=output, stderr=subprocess.PIPE)
            if result.returncode not in ok:
                raise SnakemoltError(result.stderr.decode(errors="replace").strip())

        has_head = head(top) is not None
        flagged = _active_flagged_paths(top) if has_head else []
        if has_head:
            if flagged:
                in_head = [
                    tracked_file
                    for tracked_file in flagged
                    if git(top, "ls-tree", "-z", "HEAD", "--", _literal_pathspec(tracked_file), check=False).strip()
                ]
                not_in_head = [
                    tracked_file
                    for tracked_file in flagged
                    if tracked_file not in set(in_head) and os.path.lexists(top / tracked_file)
                ]
                # Exclude all flagged paths from ordinary diff HEAD (which would emit stale staged
                # index hunks instead of the executed working tree), then diff them directly from HEAD.
                excludes = [f":(literal,exclude){tracked_file}" for tracked_file in flagged]
                append_diff("HEAD", "--", ".", *excludes)
                if in_head:
                    output.write(_diff_temp_index(top, ["--binary", "--no-ext-diff", "--no-textconv"], in_head))
                for tracked_file in not_in_head:
                    if tracked_file not in extra_rels:
                        extra_rels.append(tracked_file)
            else:
                append_diff("HEAD")
        else:
            append_diff("--cached")
            append_diff()
        over = False
        # Untracked files scoped to the project directory, encoded relative to the repo root
        listed = [f"{prefix}/{untracked_file}" if prefix else untracked_file for untracked_file in untracked(root)]
        for rel in listed + [extra_path for extra_path in extra_rels if extra_path not in listed]:
            source_path = top / rel
            link_bytes: bytes | None = None
            if source_path.is_symlink():
                link_bytes = os.fsencode(os.readlink(source_path))
                size, sha = len(link_bytes), hashlib.sha256(link_bytes).hexdigest()
            elif source_path.is_dir():  # an untracked repository: Git lists the directory, not its files
                files.append({"path": rel, "repository": True})
                continue
            else:
                with source_path.open("rb") as source_stream:
                    size, sha = source_path.stat().st_size, hashlib.file_digest(source_stream, "sha256").hexdigest()
            files.append({"path": rel, "sha256": sha, "size": size})
            if over or output.tell() + size > max_bytes:  # don't encode a file that cannot fit
                over = True
                continue
            if link_bytes is not None:
                output.write(_symlink_add_patch(top, rel, link_bytes))
            else:
                append_diff("--no-index", "--", "/dev/null", rel, ok=(0, 1))
        truncated = over or output.tell() > max_bytes
        output.seek(0)
        return {"truncated": truncated, "untracked": files, "data": None if truncated else output.read()}
