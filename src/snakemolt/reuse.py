"""Seed a derived or restored analysis with eligible outputs and Snakemake metadata.

Methods:

* ``reflink`` (default): copy-on-write clones, so the child costs no space until a file changes.
  Pure Python: ``ioctl(FICLONE)`` on Linux (Btrfs, XFS with reflink, OpenZFS >= 2.2) and
  ``clonefile()`` on macOS (APFS). One probe file is cloned first; if that fails nothing is created.
* ``copy``: full copies.
* ``hardlink``: hard links. Snakemake deletes an output before it rewrites it, but anything that
  writes into an existing file changes it in both analyses.

What is transferred: the outputs ``checkable`` vouches for (a current Snakemake record, a run record
that claims a real write, nothing they were made from left behind), their metadata records and logs,
never the entry-point links (the child gets its own) or ``.snakemake/`` state other than
``metadata/``. File and link mtimes are kept,
links pointing inside the parent's directory are rebased onto the child's, and the parent's run
records are copied to ``.runs/inherited/``.
"""

from __future__ import annotations

import errno
import filecmp
import hashlib
import os
import secrets
import shlex
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import gitutil, runs
from .errors import SnakemoltError
from .project import Project
from .txn import require_no_run

METHODS = ("reflink", "copy", "hardlink")
ENTRY_POINTS = {"workflow", "config.yaml", "modifications.smk"}
KEEP_SNAKEMAKE = ("metadata",)  # the rest of .snakemake/ is per-directory state
FICLONE = 0x40049409
CLONE_NOFOLLOW = 0x0001


# --- low-level transfer -------------------------------------------------------------------


def _clonefile_macos(src: Path, dst: Path) -> None:
    import ctypes
    import ctypes.util

    libc = ctypes.CDLL(ctypes.util.find_library("System") or "libSystem.dylib", use_errno=True)
    clonefile = libc.clonefile
    clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    clonefile.restype = ctypes.c_int
    if clonefile(os.fsencode(src), os.fsencode(dst), CLONE_NOFOLLOW) != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number), str(src))


def _ficlone_linux(src: Path, dst: Path) -> None:
    import fcntl

    with open(src, "rb") as source_file, open(dst, "wb") as destination_file:
        try:
            fcntl.ioctl(destination_file.fileno(), FICLONE, source_file.fileno())
        except OSError:
            destination_file.close()
            os.unlink(dst)
            raise


def clone(src: Path, dst: Path) -> None:
    if sys.platform == "darwin":
        _clonefile_macos(src, dst)
    elif sys.platform.startswith("linux"):
        _ficlone_linux(src, dst)
    else:
        raise OSError(errno.ENOTSUP, f"reflinks are not implemented on {sys.platform}", str(src))
    shutil.copymode(src, dst)


def transfer(method: str, src: Path, dst: Path) -> None:
    if method == "reflink":
        clone(src, dst)
    elif method == "hardlink":
        os.link(src, dst)
    elif method == "copy":
        shutil.copy2(src, dst)
    else:
        raise ValueError(method)


def keep_times(src: Path, dst: Path, follow: bool = True) -> None:
    source_stat = os.stat(src, follow_symlinks=follow)
    try:
        os.utime(dst, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns), follow_symlinks=follow)
    except NotImplementedError:  # platforms without lutimes
        if follow:
            raise


# --- what to transfer ---------------------------------------------------------------------


@dataclass
class Inventory:
    files: list[Path] = field(default_factory=list)  # relative paths
    dirs: list[Path] = field(default_factory=list)
    links: list[Path] = field(default_factory=list)
    bytes: int = 0
    metadata_records: int = 0
    records: list[Path] = field(default_factory=list)  # absolute: run records and patches to inherit


def _include_in_inventory(rel: Path) -> bool:
    parts = rel.parts
    if len(parts) == 1 and parts[0] in ENTRY_POINTS:
        return False
    if parts[0] == runs.RUNS_DIR:
        return False
    if parts[0] == ".snakemake":
        return len(parts) == 1 or parts[1] in KEEP_SNAKEMAKE
    return True


def inventory(parent_workdir: Path) -> Inventory:
    results = Inventory()
    for dirpath, dirnames, filenames in os.walk(parent_workdir):
        base = Path(dirpath)
        included_dirs = []
        for directory_name in sorted(dirnames):
            rel = (base / directory_name).relative_to(parent_workdir)
            if not _include_in_inventory(rel):
                continue
            if (base / directory_name).is_symlink():
                results.links.append(rel)
            else:
                results.dirs.append(rel)
                included_dirs.append(directory_name)
        dirnames[:] = included_dirs
        for filename in sorted(filenames):
            file_path = base / filename
            rel = file_path.relative_to(parent_workdir)
            if not _include_in_inventory(rel):
                continue
            if file_path.is_symlink():
                results.links.append(rel)
            elif file_path.is_file():
                results.files.append(rel)
                results.bytes += file_path.stat().st_size
                if rel.parts[:2] == (".snakemake", "metadata"):
                    results.metadata_records += 1
    records_dir = runs.runs_dir(parent_workdir)
    for record_dir in (records_dir, records_dir / runs.INHERITED_DIR):
        if record_dir.is_dir():
            results.records += sorted(
                file_path
                for file_path in record_dir.iterdir()
                if file_path.is_file() and file_path.suffix in (".yaml", ".patch")
            )
    return results


def rebased_target(link_rel: Path, target: str, parent_workdir: Path, child_workdir: Path) -> str:
    """The target a copied link needs so that links inside the parent point inside the child."""
    parent_abs = Path(os.path.abspath(parent_workdir))
    parent_real = parent_workdir.resolve()
    if os.path.isabs(target):
        normalized_target = Path(os.path.normpath(target))
        for root in (parent_abs, parent_real):
            if normalized_target == root or root in normalized_target.parents:
                return str(Path(os.path.abspath(child_workdir)) / normalized_target.relative_to(root))
        return target
    normalized_target = Path(os.path.normpath(parent_abs / link_rel.parent / target))
    if normalized_target == parent_abs or parent_abs in normalized_target.parents:
        inside = normalized_target.relative_to(parent_abs)
        return os.path.relpath(Path(os.path.abspath(child_workdir)) / inside,
                               Path(os.path.abspath(child_workdir)) / link_rel.parent)
    return target


# --- checks -------------------------------------------------------------------------------


def human(byte_count: float) -> str:
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if byte_count < 1000 or unit == "TB":
            return f"{byte_count:.0f} {unit}" if unit == "B" else f"{byte_count:.1f} {unit}"
        byte_count /= 1000
    return f"{byte_count} B"


def probe(parent_workdir: Path, dest_dir: Path, method: str, parent_inventory: Inventory) -> str | None:
    """Test between the actual filesystems. An empty inventory needs no source writes."""
    if method == "copy" or not parent_inventory.files:
        return None
    dst = dest_dir / f".snakemolt-probe-{secrets.token_hex(4)}"
    try:
        transfer(method, parent_workdir / parent_inventory.files[0], dst)
        return None
    except OSError as e:
        return e.strerror or str(e)
    finally:
        dst.unlink(missing_ok=True)


def _source_label(project: Project, parent: str, source: Project) -> str:
    return f"results/{parent}" if source == project else str(source.workdir(parent))


def require_source(project: Project, parent: str, source_project: Project | None = None) -> Path:
    source = source_project or project
    source_workdir = source.workdir(parent)
    label = _source_label(project, parent, source)
    if not source_workdir.is_dir() or (source != project and not source.exact_exists(source_workdir)):
        hint = ""
        if source_project is None:
            main_worktree = gitutil.main_worktree(project.root)
            if main_worktree and Project(main_worktree).workdir(parent).is_dir():
                hint = f" To reuse the main checkout's results, add --from {shlex.quote(str(main_worktree))}."
        raise SnakemoltError(f"{label} does not exist, so there are no results to reuse." + hint)
    require_no_run(source_workdir, label)
    pending = runs.incomplete_outputs(source_workdir)
    if pending:
        listing = "\n".join(f"  {output_path}" for output_path in pending[:10]) + (
            "\n  ..." if len(pending) > 10 else ""
        )
        raise SnakemoltError(
            f"{label} has incomplete outputs (a run failed or was killed):\n{listing}\n"
            f"Finish or clean up the run first (e.g. 'snakemake --rerun-incomplete' in {label})."
        )
    return source_workdir


def _record_format() -> int | None:
    try:
        from snakemake.persistence import RECORD_FORMAT_VERSION
    except Exception:  # not importable here: accept any version
        return None
    return RECORD_FORMAT_VERSION


def _unchanged(path: Path, metadata: dict) -> bool:
    """Whether ``path`` still has the mtime Snakemake stored as the record's ``endtime``.

    A later write that left the record alone (``--drop-metadata``, an edit by hand) changes
    the mtime: the record then describes content that is gone. Snakemake takes a directory's
    mtime from its ``.snakemake_timestamp``, and a symlink's from the link or its target.
    """
    end = metadata.get("endtime")
    if not isinstance(end, (int, float)):
        return False
    try:
        output_stat = os.stat(path, follow_symlinks=False)
    except OSError:
        return True  # gone (a temp() output): nothing of it is transferred
    if path.is_symlink():
        candidates = [output_stat.st_mtime]
        try:
            candidates.append(os.stat(path).st_mtime)
        except OSError:
            pass
    elif path.is_dir():
        timestamp_path = path / ".snakemake_timestamp"
        try:
            candidates = [os.stat(timestamp_path).st_mtime]
        except OSError:
            candidates = [output_stat.st_mtime]
    else:
        candidates = [output_stat.st_mtime]
    return any(abs(modified_time - end) < 1e-3 for modified_time in candidates)


# Why a file stays behind, in the order the notes are printed.
NO_METADATA, UNRECORDED, TOUCHED, SIBLING, DOWNSTREAM = (
    "no-metadata", "unrecorded", "touched", "sibling", "downstream")


def _latest_output_claims(workdir: Path) -> dict[str, dict]:
    """The latest writer each run record claims, per output path."""
    try:
        return {writer["path"]: writer for _path, _record, writer, _inherited in runs.latest_writers(workdir)}
    except SnakemoltError as e:
        raise SnakemoltError(
            f"Cannot reuse results/{workdir.name}: damaged run record ({e}). "
            "Fix or remove the bad record, or derive without --reuse-results."
        ) from None


def _outputs_by_job(workdir: Path) -> list[set[str]]:
    """The outputs of each job, as the latest run records claim them.

    A writer names its Snakemake job; a writer of a record written before that is grouped with
    every output its rule wrote in the same run, which can only put more files together.
    """
    groups: dict[tuple, set[str]] = {}
    for record, _record, writer, _inherited in runs.latest_writers(workdir):
        job = writer.get("job")
        key = (record, "job", job) if job is not None else (record, "rule", writer.get("rule"))
        groups.setdefault(key, set()).add(writer["path"])
    return list(groups.values())


def _verdict(workdir: Path, path: str, metadata: dict, claim: dict | None, current: int | None) -> str | None:
    """None if the output ``path`` can be reused, else why it stays behind.

    Snakemake's record is current if its format is current, the output is complete and its
    mtime is still the one the record stored. That is not enough: ``--touch`` and runs without
    Snakemolt's hooks rewrite the record too. So the latest run record must also claim the
    output as really written (not touched, not inferred from a killed run), with the same
    Snakemake record and the same size and mtime. An output that is gone (a ``temp()`` file)
    has nothing to compare; its record must still match.
    """
    if metadata.get("incomplete") or (
        current is not None and (metadata.get("record_format_version") or 0) < current
    ):
        return NO_METADATA
    if not _unchanged(workdir / path, metadata):
        return NO_METADATA
    digest = runs.metadata_digest(metadata)
    matches = claim is not None and claim.get("metadata_sha256") == digest
    if matches and claim.get("state") == "unknown":
        return TOUCHED
    if not matches or claim.get("state") != "recorded":
        return UNRECORDED
    if os.path.lexists(workdir / path) and runs.output_stamp(workdir / path) != claim.get("output_stamp"):
        return UNRECORDED
    return None


def _relative_workdir_path(rel: str) -> str | None:
    """``rel`` normalized if it names a path inside the working directory, else None."""
    if os.path.isabs(rel):
        return None
    norm = os.path.normpath(rel)
    return None if norm == ".." or norm.startswith("../") else Path(norm).as_posix()


def _dependent_outputs(
    workdir: Path, entries: list[tuple[Path, str, dict]], eligible_outputs: set[str], excluded_paths: set[str]
) -> set[str]:
    """Return eligible outputs that depend directly or indirectly on excluded paths.

    Snakemake decides from an output's own record whether to rerun its job: a merged file
    whose inputs are rebuilt in the child looks current if it is there. So everything made
    from a file that stays behind stays behind too. An input that is gone and has no usable
    record (a temp() file whose record was removed) counts as staying behind.
    """
    inputs = {
        path: [
            relative_input
            for input_path in metadata.get("input") or []
            if isinstance(input_path, str) and (relative_input := _relative_workdir_path(input_path))
        ]
        for _metadata_file, path, metadata in entries
    }
    blocked_paths = set(excluded_paths)
    for path, input_paths in inputs.items():
        blocked_paths.update(
            input_path
            for input_path in input_paths
            if input_path not in eligible_outputs and not os.path.lexists(workdir / input_path)
        )
    dependent_outputs: set[str] = set()
    while True:
        ancestors = {
            ancestor.as_posix()
            for blocked_path in blocked_paths
            for ancestor in Path(blocked_path).parents
            if ancestor != Path(".")
        }
        newly_blocked = {
            path
            for path in eligible_outputs - dependent_outputs
            if any(
                input_path in blocked_paths
                or input_path in ancestors
                or any(
                    parent_dir != Path(".") and parent_dir.as_posix() in blocked_paths
                    for parent_dir in Path(input_path).parents
                )
                for input_path in inputs.get(path, [])
            )
        }
        if not newly_blocked:
            return dependent_outputs
        dependent_outputs |= newly_blocked
        blocked_paths |= newly_blocked


INPUT_CHANGED = "input-changed"
INPUT_UNKNOWN = "input-unknown"


def _unrecorded_input_problem(source_input: Path, own_input: Path, output: Path,
                              compared: dict[tuple[Path, Path], bool]) -> str | None:
    """Check an input for which Snakemake recorded no checksum (by default, any above 1 MB).

    The source's own copy stands for what the job read, unless it changed after the output was made.
    """
    if not source_input.is_file() or not own_input.is_file():
        return INPUT_UNKNOWN
    if source_input.stat().st_mtime_ns > output.lstat().st_mtime_ns:
        return INPUT_UNKNOWN
    pair = (source_input, own_input)
    if pair not in compared:
        compared[pair] = source_input == own_input or filecmp.cmp(source_input, own_input, shallow=False)
    return None if compared[pair] else INPUT_CHANGED


def _input_problem(metadata: dict, destination: Path, digests: dict[Path, str], workdir: Path,
                   output: str, compared: dict[tuple[Path, Path], bool]) -> str | None:
    """Check external inputs against the producing job, even when the new file is older.

    The destination workdir does not exist during staging. Resolve relative paths
    from its final location. Internal products are handled by ``_dependent_outputs``.
    """
    checksums = metadata.get("input_checksums") or {}
    for name in metadata.get("input") or []:
        if not isinstance(name, str) or "://" in name:
            return INPUT_UNKNOWN
        inside = _relative_workdir_path(name)
        if inside is not None:
            parts = Path(inside).parts
            if not parts or parts[0] in ENTRY_POINTS:
                return INPUT_UNKNOWN
            continue
        expected = checksums.get(name) if isinstance(checksums, dict) else None
        try:
            path = (destination / name).resolve()
            if not isinstance(expected, str) or not expected.startswith("sha256:"):
                problem = _unrecorded_input_problem((workdir / name).resolve(), path, workdir / output, compared)
                if problem is not None:
                    return problem
                continue
            if path not in digests:
                if not path.is_file():
                    return INPUT_UNKNOWN
                with path.open("rb") as input_file:
                    digests[path] = "sha256:" + hashlib.file_digest(input_file, "sha256").hexdigest()
        except (OSError, RuntimeError):
            return INPUT_UNKNOWN
        if digests[path] != expected:
            return INPUT_CHANGED
    return None


def checkable(
    workdir: Path, candidate_inventory: Inventory, destination: Path | None = None
) -> tuple[Inventory, dict[str, list[Path]]]:
    """Split ``candidate_inventory`` into what reuse transfers and the files it leaves behind, by reason.

    Snakemake reruns a job for changed params, code or input only when the output has a
    current metadata record; for an output without one it only logs "missing metadata" and
    keeps the file. Reuse transfers an output only if its record is current and a run record
    vouches for it (see ``_verdict``), only if no other output of its job stays behind (see
    ``_outputs_by_job``), and only if its inputs can be reused (see ``_dependent_outputs``).
    Each output travels with its metadata record, any files inside a directory() output,
    and the logs its record lists. Everything else stays behind: if it is an
    output, the child's run rebuilds it. Benchmarks have no records and stay behind. Only the
    directories that hold something transferred, and transferred directory() outputs, are created.
    """
    entries = list(runs.metadata_entries(workdir))
    if len(entries) != candidate_inventory.metadata_records or any(
        link_path.parts[0] == ".snakemake" for link_path in candidate_inventory.links
    ):
        raise SnakemoltError(
            f"Cannot reuse results/{workdir.name}: some of its Snakemake metadata records are unreadable "
            "or are links. Rebuild the parent's outputs, or derive without --reuse-results."
        )
    current = _record_format()
    claims = _latest_output_claims(workdir)
    verdicts = {
        path: _verdict(workdir, path, metadata, claims.get(path), current) for _metadata_file, path, metadata in entries
    }
    unsafe_links = set()
    if destination is not None:
        digests, compared = {}, {}
        for _metadata_file, path, metadata in entries:
            if verdicts[path] is None:
                verdicts[path] = _input_problem(metadata, destination, digests, workdir, path, compared)
        # A link escaping the workdir could point back into a discarded checkout
        # or silently change its referent. Drop its containing directory output too.
        for rel in candidate_inventory.links:
            if not gitutil.in_tree(workdir, workdir / rel):
                unsafe_links.add(rel.as_posix())
                for part in (rel, *rel.parents):
                    name = part.as_posix()
                    if name in verdicts and verdicts[name] is None:
                        verdicts[name] = INPUT_UNKNOWN
    eligible_outputs = {path for path, reason_code in verdicts.items() if reason_code is None}
    recorded = set(verdicts)

    def under(name: str, paths: set[str]) -> bool:
        return name in paths or any(parent_dir.as_posix() in paths for parent_dir in Path(name).parents)

    def logs_of(paths: set[str]) -> set[str]:
        return {
            log_path
            for _metadata_file, path, metadata in entries
            if path in paths
            for log_path in (metadata.get("log") or [])
            if isinstance(log_path, str) and log_path not in unsafe_links
        }

    excluded_paths = {path for path, reason_code in verdicts.items() if reason_code is not None}
    unrecorded = {rel.as_posix() for rel in candidate_inventory.files + candidate_inventory.links
                  if rel.parts[0] != ".snakemake" and not under(rel.as_posix(), recorded)}
    # Snakemake checks a job's params, code and input only if every output has a record: one
    # output without usable evidence leaves the job's other outputs looking current. Iterate to a
    # fixpoint so logs of sibling- or downstream-dropped jobs also enter ``excluded_paths`` and pull any
    # downstream consumer behind with them.
    job_groups = _outputs_by_job(workdir)
    while True:
        changed = False
        for outputs in job_groups:
            if outputs - eligible_outputs:
                for path in outputs & eligible_outputs:
                    verdicts[path] = SIBLING
                    eligible_outputs.discard(path)
                    excluded_paths.add(path)
                    changed = True
        excluded_paths |= unrecorded - logs_of(eligible_outputs)
        dropped = _dependent_outputs(workdir, entries, eligible_outputs, excluded_paths)
        if dropped:
            for path in dropped:
                verdicts[path] = DOWNSTREAM
                eligible_outputs.discard(path)
                excluded_paths.add(path)
            changed = True
        if not changed:
            break

    ok_records = {
        metadata_file.relative_to(workdir) for metadata_file, path, _rec in entries if path in eligible_outputs
    }
    logs = logs_of(eligible_outputs)
    log_reason = {}
    for _metadata_file, path, metadata in entries:
        for log_path in metadata.get("log") or []:
            if isinstance(log_path, str) and verdicts[path] is not None:
                log_reason.setdefault(log_path, verdicts[path])

    def is_kept(rel: Path) -> bool:
        if rel.parts[0] == ".snakemake":
            return rel in ok_records
        name = rel.as_posix()
        return name in logs or under(name, eligible_outputs)

    def reason(rel: Path) -> str:
        name = rel.as_posix()
        if name in unsafe_links:
            return INPUT_UNKNOWN
        for candidate_path in (name, *(parent_dir.as_posix() for parent_dir in rel.parents)):
            if verdicts.get(candidate_path) is not None:
                return verdicts[candidate_path]
        return log_reason.get(name, NO_METADATA)

    kept = Inventory(metadata_records=len(ok_records), records=list(candidate_inventory.records))
    left: dict[str, list[Path]] = {}
    links = set(candidate_inventory.links)
    for rel in candidate_inventory.files + candidate_inventory.links:
        if is_kept(rel):
            if rel in links:
                kept.links.append(rel)
            else:
                kept.files.append(rel)
                kept.bytes += (workdir / rel).stat().st_size
        elif rel.parts[0] != ".snakemake":  # a record whose output stays behind is dropped
            left.setdefault(reason(rel), []).append(rel)
    needed = {parent_dir for rel in kept.files + kept.links for parent_dir in rel.parents}
    kept.dirs = [
        parent_dir
        for parent_dir in candidate_inventory.dirs
        if parent_dir in needed or under(parent_dir.as_posix(), eligible_outputs)
    ]
    return kept, left


def _left_notes(left: dict[str, list[Path]]) -> list[str]:
    texts = {
        NO_METADATA: ("without current Snakemake metadata stay behind",
                      "Snakemake could not tell whether they are up to date, so the child's run "
                      "rebuilds the ones that are outputs."),
        UNRECORDED: ("without a matching run record stay behind",
                     "no record of a Snakemolt run says which run wrote them as they are now (they were "
                     "written with --no-hooks, by a run that was killed, or changed since), so the "
                     "child's run rebuilds them."),
        TOUCHED: ("of jobs last run with --touch stay behind",
                  "--touch updated their metadata without producing content, so the child's run rebuilds them."),
        INPUT_CHANGED: ("with changed external input stay behind",
                        "the data differs from what these results were made from."),
        INPUT_UNKNOWN: ("with unverifiable external input or link stay behind",
                        "a file is missing, outside the workdir via a link, or changed in the source after these results were made."),
        SIBLING: ("of jobs with another output that stays behind also stay behind",
                  "Snakemake checks a job only when all its outputs have current metadata, so the "
                  "child's run rebuilds them."),
        DOWNSTREAM: ("made from files that stay behind also stay behind",
                     "the child's run rebuilds them from the rebuilt files."),
    }
    notes = []
    for reason_code, (what, because) in texts.items():
        files = left.get(reason_code) or []
        if files:
            shown = ", ".join(excluded_path.as_posix() for excluded_path in files[:3]) + (
                ", ..." if len(files) > 3 else ""
            )
            notes.append(f"{len(files)} file(s) {what} ({shown}): {because}")
    return notes


def _select_reusable_results(project: Project, parent: str, child: str, source: Project, *, verify_inputs=False):
    source_workdir = source.workdir(parent)
    destination = project.workdir(child) if source != project or verify_inputs else None
    try:
        return checkable(source_workdir, inventory(source_workdir), destination)
    except SnakemoltError as e:
        if source == project:
            raise
        raise SnakemoltError(f"Source {source_workdir}: {e}") from None


def report(project: Project, parent: str, method: str = "reflink",
           source_project: Project | None = None, child: str | None = None, *, verify_inputs=False) -> str:
    """Preview eligibility using the same final paths as transfer_results."""
    source = source_project or project
    label = _source_label(project, parent, source)
    lines = [f"Reusing the results of {parent!r} ({label}):"]
    try:
        source_workdir = require_source(project, parent, source_project)
        reusable, excluded_by_reason = _select_reusable_results(
            project, parent, child or parent, source, verify_inputs=verify_inputs
        )
    except SnakemoltError as e:
        return lines[0] + f"\n  Blocked: {e}"
    lines.append(
        f"  {len(reusable.files)} files ({human(reusable.bytes)}), {len(reusable.links)} links, "
        f"{reusable.metadata_records} Snakemake metadata records, "
        f"{sum(record_path.suffix == '.yaml' for record_path in reusable.records)} run records to inherit."
    )
    # A missing results/ would be created on the project filesystem.
    dest = project.results_dir if project.results_dir.is_dir() else project.root
    with tempfile.TemporaryDirectory(prefix=".snakemolt-probe-", dir=dest) as scratch:
        for candidate_method in METHODS:
            probe_error = probe(source_workdir, Path(scratch), candidate_method, reusable)
            mark = "(chosen)" if candidate_method == method else ""
            if candidate_method == "copy":
                free_bytes = shutil.disk_usage(dest).free
                state = f"works; needs {human(reusable.bytes)} (free: {human(free_bytes)})"
            elif not reusable.files:
                state = "no files to probe"
            else:
                state = "works on this filesystem" if probe_error is None else f"does not work here: {probe_error}"
            lines.append(f"  {candidate_method:8} {state} {mark}".rstrip())
    if method == "hardlink":
        lines.append("  Warning: in-place writes change files in both working directories.")
    lines.extend("  " + note for note in _left_notes(excluded_by_reason))
    return "\n".join(lines)


# --- the transfer -------------------------------------------------------------------------


def make_reuse(method: str = "reflink", source_project: Project | None = None):
    if method not in METHODS:
        raise SnakemoltError(f"Unknown reuse method {method!r}; use one of {', '.join(METHODS)}.")

    def reuse(project: Project, parent: str, child: str, stage: Path) -> dict:
        return transfer_results(project, parent, child, stage, method, source_project)

    return reuse


def transfer_results(project: Project, parent: str, child: str, stage: Path, method: str,
                     source_project: Project | None = None) -> dict:
    from .txn import fault

    source = source_project or project
    label = _source_label(project, parent, source)
    parent_workdir = require_source(project, parent, source_project)
    child_workdir = project.workdir(child)
    reusable, excluded_by_reason = _select_reusable_results(project, parent, child, source)
    probe_error = probe(parent_workdir, stage, method, reusable)
    if probe_error is not None:
        free_bytes = shutil.disk_usage(stage).free
        command = f"restore {parent}" if child == parent else f"derive {parent} {child}"
        if source != project:
            command += f" --from {shlex.quote(str(source.root))}"
        raise SnakemoltError(
            f"Cannot {'clone' if method == 'reflink' else 'hard-link'} files from {label} "
            f"into results/{child}: {probe_error}.\n"
            f"Nothing was created. A full copy needs {human(reusable.bytes)} ({human(free_bytes)} free): "
            f"'snakemolt {command} --copy'"
            + (
                ""
                if method == "hardlink"
                else ", or share the files with '--hardlink' (in-place writes affect both)"
            )
            + f". 'snakemolt {command} --reuse-results --dry-run' shows what works here."
        )
    for rel in reusable.dirs:
        (stage / rel).mkdir(parents=True, exist_ok=True)
    for file_index, rel in enumerate(reusable.files):
        (stage / rel).parent.mkdir(parents=True, exist_ok=True)
        # Snakemake updates JSON in place, unlike ordinary rule outputs.
        file_method = "copy" if rel.parts[:2] == (".snakemake", "metadata") else method
        transfer(file_method, parent_workdir / rel, stage / rel)
        if file_method != "hardlink":  # a hard link already shares the inode's times
            keep_times(parent_workdir / rel, stage / rel)
        if file_index == 0:
            fault("reuse-after-first-file")
    rebased = 0
    for rel in reusable.links:
        target = os.readlink(parent_workdir / rel)
        rebased_link_target = rebased_target(rel, target, parent_workdir, child_workdir)
        rebased += rebased_link_target != target
        (stage / rel).parent.mkdir(parents=True, exist_ok=True)
        os.symlink(rebased_link_target, stage / rel)
        keep_times(parent_workdir / rel, stage / rel, follow=False)
    inherited = runs.runs_dir(stage) / runs.INHERITED_DIR
    if reusable.records:
        inherited.mkdir(parents=True, exist_ok=True)
        for src in reusable.records:
            shutil.copy2(src, inherited / src.name)
    for rel in sorted(reusable.dirs, key=lambda r: len(r.parts), reverse=True):  # deepest first
        keep_times(parent_workdir / rel, stage / rel)
        shutil.copymode(parent_workdir / rel, stage / rel)  # protected(directory()) stays read-only
    info = {
        "method": method,
        "files": len(reusable.files),
        "bytes": reusable.bytes,
        "links": len(reusable.links),
        "links_rebased": rebased,
        "metadata_records": reusable.metadata_records,
        "inherited_records": sum(record_path.suffix == ".yaml" for record_path in reusable.records),
        "left_behind": sum(len(excluded_paths) for excluded_paths in excluded_by_reason.values()),
    }
    left_notes = _left_notes(excluded_by_reason)
    if source != project:
        left_notes.insert(0, f"Source: {label}")
    if left_notes:
        info["note"] = "\n".join(left_notes)
    if method == "hardlink":
        info["warning"] = (
            f"results/{child} shares its files with {label} through hard links: Snakemake "
            "replaces outputs it reruns, but a tool that writes into an existing file changes it in both."
        )
    return info
