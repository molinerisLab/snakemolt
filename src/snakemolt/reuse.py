"""``derive --reuse-results``: start a child from the parent's outputs and Snakemake metadata.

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
import os
import secrets
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import runs
from .errors import SnakemoltError
from .project import Project

METHODS = ("reflink", "copy", "hardlink")
ENTRY_POINTS = {"workflow", "config.yaml", "modifications.smk"}
KEEP_SNAKEMAKE = ("metadata",)  # the rest of .snakemake/ is per-directory state
FICLONE = 0x40049409
CLONE_NOFOLLOW = 0x0001


# --- low-level transfer -------------------------------------------------------------------


def _clonefile_macos(src: Path, dst: Path) -> None:
    import ctypes
    import ctypes.util

    lib = ctypes.CDLL(ctypes.util.find_library("System") or "libSystem.dylib", use_errno=True)
    fn = lib.clonefile
    fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    fn.restype = ctypes.c_int
    if fn(os.fsencode(src), os.fsencode(dst), CLONE_NOFOLLOW) != 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e), str(src))


def _ficlone_linux(src: Path, dst: Path) -> None:
    import fcntl

    with open(src, "rb") as s, open(dst, "wb") as d:
        try:
            fcntl.ioctl(d.fileno(), FICLONE, s.fileno())
        except OSError:
            d.close()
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
    st = os.stat(src, follow_symlinks=follow)
    try:
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=follow)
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


def _wanted(rel: Path) -> bool:
    parts = rel.parts
    if len(parts) == 1 and parts[0] in ENTRY_POINTS:
        return False
    if parts[0] == runs.RUNS_DIR:
        return False
    if parts[0] == ".snakemake":
        return len(parts) == 1 or parts[1] in KEEP_SNAKEMAKE
    return True


def inventory(parent_wd: Path) -> Inventory:
    inv = Inventory()
    for dirpath, dirnames, filenames in os.walk(parent_wd):
        base = Path(dirpath)
        keep = []
        for d in sorted(dirnames):
            rel = (base / d).relative_to(parent_wd)
            if not _wanted(rel):
                continue
            if (base / d).is_symlink():
                inv.links.append(rel)
            else:
                inv.dirs.append(rel)
                keep.append(d)
        dirnames[:] = keep
        for f in sorted(filenames):
            p = base / f
            rel = p.relative_to(parent_wd)
            if not _wanted(rel):
                continue
            if p.is_symlink():
                inv.links.append(rel)
            elif p.is_file():
                inv.files.append(rel)
                inv.bytes += p.stat().st_size
                if rel.parts[:2] == (".snakemake", "metadata"):
                    inv.metadata_records += 1
    rd = runs.runs_dir(parent_wd)
    for d in (rd, rd / runs.INHERITED_DIR):
        if d.is_dir():
            inv.records += sorted(p for p in d.iterdir() if p.is_file() and p.suffix in (".yaml", ".patch"))
    return inv


def rebased_target(link_rel: Path, target: str, parent_wd: Path, child_wd: Path) -> str:
    """The target a copied link needs so that links inside the parent point inside the child."""
    parent_abs = Path(os.path.abspath(parent_wd))
    parent_real = parent_wd.resolve()
    if os.path.isabs(target):
        t = Path(os.path.normpath(target))
        for root in (parent_abs, parent_real):
            if t == root or root in t.parents:
                return str(Path(os.path.abspath(child_wd)) / t.relative_to(root))
        return target
    t = Path(os.path.normpath(parent_abs / link_rel.parent / target))
    if t == parent_abs or parent_abs in t.parents:
        inside = t.relative_to(parent_abs)
        return os.path.relpath(Path(os.path.abspath(child_wd)) / inside,
                               Path(os.path.abspath(child_wd)) / link_rel.parent)
    return target


# --- checks -------------------------------------------------------------------------------


def human(n: float) -> str:
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n} B"


def probe(project: Project, parent_wd: Path, dest_dir: Path, method: str, inv: Inventory) -> str | None:
    """Try ``method`` on one file between the parent and ``dest_dir``. None if it works, else why."""
    if method == "copy":
        return None
    tmp_src = None
    if inv.files:
        src = parent_wd / inv.files[0]
    else:  # nothing to transfer: probe with a scratch file next to the working directories
        tmp_src = project.results_dir / f".snakemolt-probe-{secrets.token_hex(4)}"
        tmp_src.write_text("probe\n")
        src = tmp_src
    dst = dest_dir / f".snakemolt-probe-{secrets.token_hex(4)}"
    try:
        transfer(method, src, dst)
        return None
    except OSError as e:
        return e.strerror or str(e)
    finally:
        for p in (dst, tmp_src):
            if p is not None and (p.exists() or p.is_symlink()):
                p.unlink()


def _preconditions(project: Project, parent: str) -> Path:
    wd = project.workdir(parent)
    if not wd.is_dir():
        raise SnakemoltError(
            f"results/{parent} does not exist, so there are no results to reuse; "
            "derive without --reuse-results."
        )
    pending = runs.incomplete_outputs(wd)
    if pending:
        listing = "\n".join(f"  {x}" for x in pending[:10]) + ("\n  ..." if len(pending) > 10 else "")
        raise SnakemoltError(
            f"results/{parent} has incomplete outputs (a run failed or was killed):\n{listing}\n"
            f"Finish or clean up the parent's run first (e.g. 'snakemake --rerun-incomplete' in results/{parent})."
        )
    return wd


def _record_format() -> int | None:
    try:
        from snakemake.persistence import RECORD_FORMAT_VERSION
    except Exception:  # not importable here: accept any version
        return None
    return RECORD_FORMAT_VERSION


def _unchanged(path: Path, rec: dict) -> bool:
    """Whether ``path`` still has the mtime Snakemake stored as the record's ``endtime``.

    A later write that left the record alone (``--drop-metadata``, an edit by hand) changes
    the mtime: the record then describes content that is gone. Snakemake takes a directory's
    mtime from its ``.snakemake_timestamp``, and a symlink's from the link or its target.
    """
    end = rec.get("endtime")
    if not isinstance(end, (int, float)):
        return False
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return True  # gone (a temp() output): nothing of it is transferred
    if path.is_symlink():
        candidates = [st.st_mtime]
        try:
            candidates.append(os.stat(path).st_mtime)
        except OSError:
            pass
    elif path.is_dir():
        ts = path / ".snakemake_timestamp"
        try:
            candidates = [os.stat(ts).st_mtime]
        except OSError:
            candidates = [st.st_mtime]
    else:
        candidates = [st.st_mtime]
    return any(abs(m - end) < 1e-3 for m in candidates)


# Why a file stays behind, in the order the notes are printed.
NO_METADATA, UNRECORDED, TOUCHED, SIBLING, DOWNSTREAM = (
    "no-metadata", "unrecorded", "touched", "sibling", "downstream")


def _claims(wd: Path) -> dict[str, dict]:
    """The latest writer each run record claims, per output path."""
    try:
        return {w["path"]: w for _p, _rec, w, _inherited in runs.latest_writers(wd)}
    except SnakemoltError as e:
        raise SnakemoltError(
            f"Cannot reuse results/{wd.name}: damaged run record ({e}). "
            "Fix or remove the bad record, or derive without --reuse-results."
        ) from None


def _jobs(wd: Path) -> list[set[str]]:
    """The outputs of each job, as the latest run records claim them.

    A writer names its Snakemake job; a writer of a record written before that is grouped with
    every output its rule wrote in the same run, which can only put more files together.
    """
    groups: dict[tuple, set[str]] = {}
    for record, _rec, w, _inherited in runs.latest_writers(wd):
        job = w.get("job")
        key = (record, "job", job) if job is not None else (record, "rule", w.get("rule"))
        groups.setdefault(key, set()).add(w["path"])
    return list(groups.values())


def _verdict(wd: Path, path: str, rec: dict, claim: dict | None, current: int | None) -> str | None:
    """None if the output ``path`` can be reused, else why it stays behind.

    Snakemake's record is current if its format is current, the output is complete and its
    mtime is still the one the record stored. That is not enough: ``--touch`` and runs without
    Snakemolt's hooks rewrite the record too. So the latest run record must also claim the
    output as really written (not touched, not inferred from a killed run), with the same
    Snakemake record and the same size and mtime. An output that is gone (a ``temp()`` file)
    has nothing to compare; its record must still match.
    """
    if rec.get("incomplete") or (current is not None and (rec.get("record_format_version") or 0) < current):
        return NO_METADATA
    if not _unchanged(wd / path, rec):
        return NO_METADATA
    digest = runs.metadata_digest(rec)
    matches = claim is not None and claim.get("metadata_sha256") == digest
    if matches and claim.get("state") == "unknown":
        return TOUCHED
    if not matches or claim.get("state") != "recorded":
        return UNRECORDED
    if os.path.lexists(wd / path) and runs.output_stamp(wd / path) != claim.get("output_stamp"):
        return UNRECORDED
    return None


def _inside(rel: str) -> str | None:
    """``rel`` normalized if it names a path inside the working directory, else None."""
    if os.path.isabs(rel):
        return None
    norm = os.path.normpath(rel)
    return None if norm == ".." or norm.startswith("../") else Path(norm).as_posix()


def _downstream(wd: Path, entries: list[tuple[Path, str, dict]], ok: set[str], behind: set[str]) -> set[str]:
    """Outputs in ``ok`` made, directly or through other outputs, from a path in ``behind``.

    Snakemake decides from an output's own record whether to rerun its job: a merged file
    whose inputs are rebuilt in the child looks current if it is there. So everything made
    from a file that stays behind stays behind too. An input that is gone and has no usable
    record (a temp() file whose record was removed) counts as staying behind.
    """
    inputs = {path: [x for i in rec.get("input") or [] if isinstance(i, str) and (x := _inside(i))]
              for _f, path, rec in entries}
    bad = set(behind)
    for path, ins in inputs.items():
        bad.update(i for i in ins if i not in ok and not os.path.lexists(wd / i))
    found: set[str] = set()
    while True:
        ancestors = {a.as_posix() for b in bad for a in Path(b).parents if a != Path(".")}
        new = {path for path in ok - found
               if any(i in bad or i in ancestors or any(d != Path(".") and d.as_posix() in bad for d in Path(i).parents)
                      for i in inputs.get(path, []))}
        if not new:
            return found
        found |= new
        bad |= new


def checkable(wd: Path, inv: Inventory) -> tuple[Inventory, dict[str, list[Path]]]:
    """Split ``inv`` into what reuse transfers and the files it leaves behind, by reason.

    Snakemake reruns a job for changed params, code or input only when the output has a
    current metadata record; for an output without one it only logs "missing metadata" and
    keeps the file. Reuse transfers an output only if its record is current and a run record
    vouches for it (see ``_verdict``), only if no other output of its job stays behind (see
    ``_jobs``), and only if nothing it was made from stays behind (see ``_downstream``). With such an output go its metadata record, the files inside it if it is
    a directory(), and the logs its record lists. Everything else stays behind: if it is an
    output, the child's run rebuilds it. Benchmarks have no records and stay behind. Only the
    directories that hold something transferred, and transferred directory() outputs, are created.
    """
    entries = list(runs.metadata_entries(wd))
    if len(entries) != inv.metadata_records or any(p.parts[0] == ".snakemake" for p in inv.links):
        raise SnakemoltError(
            f"Cannot reuse results/{wd.name}: some of its Snakemake metadata records are unreadable "
            "or are links. Rebuild the parent's outputs, or derive without --reuse-results."
        )
    current = _record_format()
    claims = _claims(wd)
    verdicts = {path: _verdict(wd, path, rec, claims.get(path), current) for _f, path, rec in entries}
    ok = {path for path, why in verdicts.items() if why is None}
    recorded = set(verdicts)

    def under(name: str, paths: set[str]) -> bool:
        return name in paths or any(d.as_posix() in paths for d in Path(name).parents)

    def logs_of(paths: set[str]) -> set[str]:
        return {x for _f, path, rec in entries if path in paths
                for x in (rec.get("log") or []) if isinstance(x, str)}

    behind = {path for path, why in verdicts.items() if why is not None}
    unrecorded = {rel.as_posix() for rel in inv.files + inv.links
                  if rel.parts[0] != ".snakemake" and not under(rel.as_posix(), recorded)}
    # Snakemake checks a job's params, code and input only if every output has a record: one
    # output without usable evidence leaves the job's other outputs looking current. Iterate to a
    # fixpoint so logs of sibling- or downstream-dropped jobs also enter ``behind`` and pull any
    # downstream consumer behind with them.
    job_groups = _jobs(wd)
    while True:
        changed = False
        for outputs in job_groups:
            if outputs - ok:
                for path in outputs & ok:
                    verdicts[path] = SIBLING
                    ok.discard(path)
                    behind.add(path)
                    changed = True
        behind |= unrecorded - logs_of(ok)
        dropped = _downstream(wd, entries, ok, behind)
        if dropped:
            for path in dropped:
                verdicts[path] = DOWNSTREAM
                ok.discard(path)
                behind.add(path)
            changed = True
        if not changed:
            break

    ok_records = {f.relative_to(wd) for f, path, _rec in entries if path in ok}
    logs = logs_of(ok)
    log_reason = {}
    for _f, path, rec in entries:
        for x in rec.get("log") or []:
            if isinstance(x, str) and verdicts[path] is not None:
                log_reason.setdefault(x, verdicts[path])

    def keep(rel: Path) -> bool:
        if rel.parts[0] == ".snakemake":
            return rel in ok_records
        name = rel.as_posix()
        return name in logs or under(name, ok)

    def reason(rel: Path) -> str:
        name = rel.as_posix()
        for p in (name, *(d.as_posix() for d in rel.parents)):
            if verdicts.get(p) is not None:
                return verdicts[p]
        return log_reason.get(name, NO_METADATA)

    kept = Inventory(metadata_records=len(ok_records), records=list(inv.records))
    left: dict[str, list[Path]] = {}
    links = set(inv.links)
    for rel in inv.files + inv.links:
        if keep(rel):
            if rel in links:
                kept.links.append(rel)
            else:
                kept.files.append(rel)
                kept.bytes += (wd / rel).stat().st_size
        elif rel.parts[0] != ".snakemake":  # a record whose output stays behind is dropped
            left.setdefault(reason(rel), []).append(rel)
    needed = {d for rel in kept.files + kept.links for d in rel.parents}
    kept.dirs = [d for d in inv.dirs if d in needed or under(d.as_posix(), ok)]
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
        SIBLING: ("of jobs with another output that stays behind also stay behind",
                  "Snakemake checks a job only when all its outputs have current metadata, so the "
                  "child's run rebuilds them."),
        DOWNSTREAM: ("made from files that stay behind also stay behind",
                     "the child's run rebuilds them from the rebuilt files."),
    }
    notes = []
    for why, (what, because) in texts.items():
        files = left.get(why) or []
        if files:
            shown = ", ".join(p.as_posix() for p in files[:3]) + (", ..." if len(files) > 3 else "")
            notes.append(f"{len(files)} file(s) {what} ({shown}): {because}")
    return notes


def report(project: Project, parent: str, method: str = "reflink") -> str:
    """What ``derive --reuse-results`` would transfer, and which methods work here."""
    from .txn import running_analyses

    wd = project.workdir(parent)
    if not wd.is_dir():
        return f"results/{parent} does not exist: there are no results to reuse."
    try:
        inv, left = checkable(wd, inventory(wd))
    except SnakemoltError as e:
        return f"Reusing the results of {parent!r} (results/{parent}):\n  Blocked: {e}"
    lines = [
        f"Reusing the results of {parent!r} (results/{parent}):",
        f"  {len(inv.files)} files ({human(inv.bytes)}), {len(inv.links)} links, "
        f"{inv.metadata_records} Snakemake metadata records, "
        f"{sum(p.suffix == '.yaml' for p in inv.records)} run records to inherit.",
    ]
    scratch = project.results_dir / f".snakemolt-probe-{secrets.token_hex(4)}"
    scratch.mkdir()
    try:
        for m in METHODS:
            why = probe(project, wd, scratch, m, inv)
            mark = "(chosen)" if m == method else ""
            if m == "copy":
                free = shutil.disk_usage(project.results_dir).free
                state = f"works; needs {human(inv.bytes)} (free: {human(free)})"
            else:
                state = "works on this filesystem" if why is None else f"does not work here: {why}"
            lines.append(f"  {m:8} {state} {mark}".rstrip())
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    pending = runs.incomplete_outputs(wd)
    if pending:
        lines.append(f"  Blocked: {len(pending)} incomplete output(s) in results/{parent}.")
    if running_analyses(project, [parent]):
        lines.append(f"  Blocked: Snakemake holds a lock in results/{parent}.")
    for note in _left_notes(left):
        lines.append("  " + note)
    return "\n".join(lines)


# --- the transfer -------------------------------------------------------------------------


def make_reuse(method: str = "reflink"):
    if method not in METHODS:
        raise SnakemoltError(f"Unknown reuse method {method!r}; use one of {', '.join(METHODS)}.")

    def reuse(project: Project, parent: str, child: str, stage: Path) -> dict:
        return transfer_results(project, parent, child, stage, method)

    return reuse


def transfer_results(project: Project, parent: str, child: str, stage: Path, method: str) -> dict:
    from .txn import fault

    parent_wd = _preconditions(project, parent)
    child_wd = project.workdir(child)
    inv, left = checkable(parent_wd, inventory(parent_wd))
    why = probe(project, parent_wd, stage, method, inv)
    if why is not None:
        free = shutil.disk_usage(project.results_dir).free
        raise SnakemoltError(
            f"Cannot {'clone' if method == 'reflink' else 'hard-link'} files from results/{parent} "
            f"into results/{child}: {why}.\n"
            f"Nothing was created. A full copy needs {human(inv.bytes)} ({human(free)} free): "
            f"'snakemolt derive {parent} {child} --copy'"
            + ("" if method == "hardlink" else f", or share the files with '--hardlink'")
            + f". 'snakemolt derive {parent} {child} --reuse-results --dry-run' shows what works here."
        )
    for rel in inv.dirs:
        (stage / rel).mkdir(parents=True, exist_ok=True)
    for i, rel in enumerate(inv.files):
        (stage / rel).parent.mkdir(parents=True, exist_ok=True)
        # Snakemake updates JSON in place, unlike ordinary rule outputs.
        file_method = "copy" if rel.parts[:2] == (".snakemake", "metadata") else method
        transfer(file_method, parent_wd / rel, stage / rel)
        if file_method != "hardlink":  # a hard link already shares the inode's times
            keep_times(parent_wd / rel, stage / rel)
        if i == 0:
            fault("reuse-after-first-file")
    rebased = 0
    for rel in inv.links:
        target = os.readlink(parent_wd / rel)
        new = rebased_target(rel, target, parent_wd, child_wd)
        rebased += new != target
        (stage / rel).parent.mkdir(parents=True, exist_ok=True)
        os.symlink(new, stage / rel)
        keep_times(parent_wd / rel, stage / rel, follow=False)
    inherited = runs.runs_dir(stage) / runs.INHERITED_DIR
    if inv.records:
        inherited.mkdir(parents=True, exist_ok=True)
        for src in inv.records:
            shutil.copy2(src, inherited / src.name)
    for rel in sorted(inv.dirs, key=lambda r: len(r.parts), reverse=True):  # deepest first
        keep_times(parent_wd / rel, stage / rel)
        shutil.copymode(parent_wd / rel, stage / rel)  # protected(directory()) stays read-only
    info = {
        "method": method,
        "files": len(inv.files),
        "bytes": inv.bytes,
        "links": len(inv.links),
        "links_rebased": rebased,
        "metadata_records": inv.metadata_records,
        "inherited_records": sum(p.suffix == ".yaml" for p in inv.records),
        "left_behind": sum(len(v) for v in left.values()),
    }
    left_notes = _left_notes(left)
    if left_notes:
        info["note"] = "\n".join(left_notes)
    if method == "hardlink":
        info["warning"] = (
            f"results/{child} shares its files with results/{parent} through hard links: Snakemake "
            "replaces outputs it reruns, but a tool that writes into an existing file changes it in both."
        )
    return info
