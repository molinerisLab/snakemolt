"""All-or-nothing lifecycle commands: a project lock, a journal, backups and rollback.

    with Transaction(project, "derive airway airway_x") as tx:
        tx.require_clean([...])          # Git: files read or written have no uncommitted changes
        tx.require_not_running([...])    # no Snakemake lock in these analyses
        tx.write(path, text)             # applied only when the block ends without error
        stage = tx.stage_workdir("airway_x")   # build the new working directory here
    # success: files written, stage renamed into results/, journal removed
    # failure: backups restored, created files and stage removed

A crash leaves the journal in ``.snakemolt/journal/``; the next lifecycle command rolls it back
before doing anything else. ``SNAKEMOLT_FAULT_AT=<point>`` injects a failure for tests
(``SNAKEMOLT_FAULT_MODE=crash`` exits without rolling back, like a killed process).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
import shutil
import sys
from pathlib import Path

from . import gitutil
from .errors import SnakemoltError
from .project import Project

FAULT_ENV = "SNAKEMOLT_FAULT_AT"
FAULT_MODE_ENV = "SNAKEMOLT_FAULT_MODE"


class InjectedFault(RuntimeError):
    pass


def fault(point: str) -> None:
    if os.environ.get(FAULT_ENV) == point:
        if os.environ.get(FAULT_MODE_ENV) == "crash":
            os._exit(99)
        raise InjectedFault(f"injected fault at {point}")


def rmtree(path: Path) -> None:
    """``shutil.rmtree`` that also removes read-only directories (protected outputs)."""
    def retry(func, p, _exc):
        try:
            os.chmod(os.path.dirname(p), 0o700)
            if os.path.isdir(p) and not os.path.islink(p):
                os.chmod(p, 0o700)
            func(p)
        except OSError:
            pass

    if not os.path.lexists(path):
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


def running_analyses(project: Project, names) -> list[str]:
    busy = []
    for n in names:
        locks = project.workdir(n) / ".snakemake" / "locks"
        if locks.is_dir() and any(locks.iterdir()):
            busy.append(n)
    return busy


def file_digest(path: Path) -> str | None:
    """Stable identity of ``path`` on disk, or None when absent (without following a final symlink)."""
    p = Path(path)
    if not os.path.lexists(p):
        return None
    if p.is_symlink():
        return "symlink:" + hashlib.sha256(os.fsencode(os.readlink(p))).hexdigest()
    if p.is_dir():
        return "dir"
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class Transaction:
    def __init__(self, project: Project, operation: str):
        self.project = project
        self.operation = operation
        self.id = secrets.token_hex(4)
        self.writes: dict[Path, str | bytes] = {}
        self.modes: dict[Path, int] = {}
        self.mtimes: dict[Path, int] = {}
        self.deletes: list[Path] = []
        self.prune_roots: list[tuple[Path, Path]] = []  # (start_dir, stop_at)
        self.expected_digests: dict[Path, str | None] = {}
        self.stages: list[tuple[Path, Path]] = []  # (stage dir, final dir)
        self.trash: list[tuple[Path, Path]] = []  # (original dir, trash dir)
        self.touched: list[Path] = []
        self._lock_fd = None

    # --- context ----------------------------------------------------------------------
    @property
    def journal_root(self) -> Path:
        return self.project.state_dir / "journal"

    @property
    def journal(self) -> Path:
        return self.journal_root / self.id

    def __enter__(self) -> "Transaction":
        self.project.state_dir.mkdir(exist_ok=True)
        self._lock_fd = open(self.project.state_dir / "lock", "w")
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_fd.close()
            raise SnakemoltError("Another snakemolt command is running in this project.") from None
        for op in recover(self.project):
            import sys

            print(f"snakemolt: rolled back the unfinished operation '{op}'.", file=sys.stderr)
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                try:
                    self._apply()
                except BaseException:
                    self._rollback()
                    raise
            else:
                self._rollback()
        finally:
            if self._lock_fd:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                self._lock_fd.close()
        return False

    # --- preconditions ----------------------------------------------------------------
    def require_repo(self) -> None:
        if not gitutil.is_repo(self.project.root):
            raise SnakemoltError(
                f"{self.project.root} is not inside a Git repository. Lifecycle commands record "
                "commits: run 'git init' and commit the project first."
            )

    def require_clean(self, paths, why: str = "Snakemolt records the commit these files come from",
                      *, follow_links: bool = True) -> None:
        self.require_repo()
        # missing paths too: an uncommitted deletion of a tracked file is a change
        dirty = gitutil.dirty_paths(self.project.root, list(paths), follow_links=follow_links)
        if dirty:
            listing = "\n".join(f"  {d}" for d in dirty)
            raise SnakemoltError(
                f"'{self.operation}' reads or writes files with uncommitted changes:\n{listing}\n"
                f"Commit them first ({why})."
            )

    def require_committed(self, paths, why: str) -> None:
        """Every path is in the last commit with exactly its current content."""
        self.require_repo()
        missing = [self.project.rel(p) for p in paths if not gitutil.is_committed(self.project.root, p)]
        if missing:
            listing = "\n".join(f"  {m}" for m in missing)
            raise SnakemoltError(
                f"'{self.operation}' needs files whose current content is not committed (Git may "
                f"ignore them, or be told to overlook their changes):\n{listing}\nCommit them first ({why})."
            )

    def require_not_running(self, names) -> None:
        busy = running_analyses(self.project, names)
        if busy:
            raise SnakemoltError(
                "Snakemake holds a lock in "
                + ", ".join(f"results/{b}" for b in busy)
                + ": a run is in progress or was killed. If no run is active, run "
                "'snakemake --unlock' in that directory, then retry."
            )

    # --- planned changes --------------------------------------------------------------
    def write(self, path: Path, text: str | bytes, *, mode: int | None = None,
              mtime_ns: int | None = None) -> None:
        """Plan a write; ``mtime_ns`` keeps a copied file's timestamp (Snakemake compares script mtimes)."""
        p = Path(path)
        self.writes[p] = text
        if mode is not None:
            self.modes[p] = mode
        if mtime_ns is not None:
            self.mtimes[p] = mtime_ns

    def delete(self, path: Path) -> None:
        p = Path(path)
        if p not in self.deletes:
            self.deletes.append(p)

    def prune_empty_dirs(self, start: Path, stop_at: Path) -> None:
        """Remove empty directories from ``start`` upward, stopping at (and including) ``stop_at``."""
        self.prune_roots.append((Path(start), Path(stop_at)))

    def stage_workdir(self, name: str) -> Path:
        final = self.project.workdir(name)
        if final.exists() or final.is_symlink():
            raise SnakemoltError(f"results/{name} already exists.")
        stage = self.project.results_dir / f".snakemolt-stage-{self.id}-{name}"
        self.stages.append((stage, final))
        self._write_journal("staging")
        self.project.results_dir.mkdir(exist_ok=True)
        stage.mkdir()
        return stage

    def remove_workdir(self, name: str) -> None:
        d = self.project.workdir(name)
        if d.exists():
            self.trash.append((d, self.project.results_dir / f".snakemolt-trash-{self.id}-{name}"))

    # --- journal ----------------------------------------------------------------------
    def _plan(self, state: str, created_dirs: list[str] | None = None) -> dict:
        root = self.project.root
        rel = lambda p: str(Path(p).relative_to(root))  # noqa: E731
        return {
            "id": self.id,
            "operation": self.operation,
            "state": state,
            "create": [rel(p) for p in self.writes if not os.path.lexists(p)],
            "modify": [rel(p) for p in self.writes if os.path.lexists(p)],
            "delete": [rel(p) for p in self.deletes if os.path.lexists(p)],
            "created_dirs": list(created_dirs or []),
            "stages": [[rel(s), rel(f)] for s, f in self.stages],
            "trash": [[rel(o), rel(t)] for o, t in self.trash],
        }

    def _write_journal(self, state: str, plan: dict | None = None) -> dict:
        self.journal.mkdir(parents=True, exist_ok=True)
        plan = plan or self._plan(state)
        plan["state"] = state
        tmp = self.journal / "plan.json.tmp"
        tmp.write_text(json.dumps(plan, indent=1))
        os.replace(tmp, self.journal / "plan.json")
        return plan

    # --- apply / rollback -------------------------------------------------------------
    def _refuse_ignored(self) -> None:
        """Snakemolt's files belong in Git: refuse to create one that Git would ignore."""
        new = [p for p in self.writes if not os.path.lexists(p)]
        hidden = gitutil.ignored(self.project.root, new)
        if hidden:
            listing = "\n".join(f"  {path} (ignored by {rule})" for path, rule in hidden)
            raise SnakemoltError(
                f"'{self.operation}' would create files that are ignored by Git:\n{listing}\n"
                "Snakemolt records analyses in Git; change the ignore rule or choose another name."
            )

    def _refuse_flagged(self) -> None:
        """Refuse to overwrite or delete files marked skip-worktree or assume-unchanged."""
        flagged = gitutil.flagged_paths(self.project.root, list(self.writes) + list(self.deletes))
        if flagged:
            listing = "\n".join(f"  {path} ({flag})" for path, flag in flagged)
            hints = " or ".join(
                f"git update-index --no-{flag} <file>" for flag in sorted({flag for _p, flag in flagged})
            )
            raise SnakemoltError(
                f"'{self.operation}' would modify or delete files with Git index flags that prevent "
                f"staging:\n{listing}\nClear the flag first ({hints}), then retry."
            )

    def _verify_expected(self) -> None:
        for p, expected in self.expected_digests.items():
            if file_digest(p) != expected:
                raise SnakemoltError(
                    f"'{self.operation}' aborted because {self.project.rel(p)} changed after planning; retry."
                )

    def _apply(self) -> None:
        root = self.project.root
        overlap = set(self.writes) & set(self.deletes)
        if overlap:
            raise SnakemoltError(
                f"'{self.operation}' scheduled both write and delete for "
                + ", ".join(self.project.rel(p) for p in sorted(overlap))
            )
        self._refuse_ignored()
        self._refuse_flagged()
        self._verify_expected()
        created_dirs: list[str] = []
        seen_dirs: set[Path] = set()
        for path in self.writes:
            missing: list[Path] = []
            cur = path.parent
            while cur != root and root in cur.parents and not os.path.lexists(cur):
                if cur not in seen_dirs:
                    missing.append(cur)
                    seen_dirs.add(cur)
                cur = cur.parent
            for d in reversed(missing):
                created_dirs.append(str(d.relative_to(root)))
        plan = self._write_journal("preparing", self._plan("preparing", created_dirs))
        backup = self.journal / "backup"
        for rel in plan["modify"] + plan["delete"]:
            src = root / rel
            dst = backup / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".tmp")
            if os.path.lexists(tmp):
                os.unlink(tmp)
            if src.is_symlink():
                os.symlink(os.readlink(src), tmp)
            else:
                shutil.copy2(src, tmp)
            fault("during-backup")
            os.replace(tmp, dst)
        plan = self._write_journal("applying", plan)
        fault("before-apply")
        for path, text in self.writes.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".snakemolt-{self.id}.tmp")
            if isinstance(text, bytes):
                tmp.write_bytes(text)
            else:
                tmp.write_text(text)
            if path in self.modes:
                os.chmod(tmp, self.modes[path])
            if path in self.mtimes:
                os.utime(tmp, ns=(self.mtimes[path], self.mtimes[path]))
            os.replace(tmp, path)
            self.touched.append(path)
            fault(f"after-write:{path.relative_to(root)}")
        for path in self.deletes:
            if os.path.lexists(path):
                path.unlink()
                self.touched.append(path)
                fault(f"after-delete:{path.relative_to(root)}")
        for start, stop in self.prune_roots:
            cur = start
            while cur == stop or stop in cur.parents:
                if cur.is_dir() and not cur.is_symlink():
                    try:
                        if any(cur.iterdir()):
                            break
                        cur.rmdir()
                    except OSError:
                        break
                else:
                    break
                if cur == stop:
                    break
                cur = cur.parent
        fault("before-move")
        for orig, trash in self.trash:
            os.rename(orig, trash)
            fault(f"after-trash:{orig.name}")
        for stage, final in self.stages:
            os.rename(stage, final)
            fault(f"after-move:{final.name}")
        self._write_journal("done", plan)
        fault("after-done")
        for _orig, trash in self.trash:
            rmtree(trash)
        shutil.rmtree(self.journal, ignore_errors=True)

    def _rollback(self) -> None:
        if self.journal.exists():
            rollback(self.project, self.journal)
        else:  # nothing was journaled yet, so nothing was written
            for stage, _ in self.stages:
                rmtree(stage)


def rollback(project: Project, journal: Path) -> None:
    root = project.root
    plan = json.loads((journal / "plan.json").read_text())
    state = plan.get("state")
    if state == "done":  # everything applied; only cleanup was missing
        for _orig, trash in plan.get("trash", []):
            rmtree(root / trash)
        shutil.rmtree(journal, ignore_errors=True)
        return
    if state in ("staging", "preparing"):
        # No tracked files or final working directories have been modified yet; never touch
        # originals or restore from incomplete backups.
        for stage, _final in plan.get("stages", []):
            rmtree(root / stage)
        shutil.rmtree(journal, ignore_errors=True)
        return
    for rel in plan.get("create", []):
        p = root / rel
        if os.path.lexists(p):
            p.unlink()
    for rel in plan.get("create", []) + plan.get("modify", []):  # a write interrupted before its rename
        p = root / rel
        for tmp in p.parent.glob(p.name + ".snakemolt-*.tmp") if p.parent.exists() else []:
            tmp.unlink()
    backup = journal / "backup"
    for rel in plan.get("modify", []) + plan.get("delete", []):
        src = backup / rel
        if os.path.lexists(src):
            dst = root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".snakemolt-restore.tmp")
            if os.path.lexists(tmp):
                os.unlink(tmp)
            if src.is_symlink():
                os.symlink(os.readlink(src), tmp)
            else:
                shutil.copy2(src, tmp)
            os.replace(tmp, dst)
    for stage, final in plan.get("stages", []):
        s, f = root / stage, root / final
        if f.exists() and not s.exists():
            os.rename(f, s)
        rmtree(s)
    for orig, trash in plan.get("trash", []):
        o, t = root / orig, root / trash
        if t.exists() and not o.exists():
            os.rename(t, o)
    for rel in reversed(plan.get("created_dirs", [])):
        d = root / rel
        if d.is_dir() and not d.is_symlink():
            try:
                d.rmdir()
            except OSError:
                pass
    shutil.rmtree(journal, ignore_errors=True)


def recover(project: Project) -> list[str]:
    """Roll back operations left unfinished by a crash. Returns their descriptions."""
    jr = project.state_dir / "journal"
    done = []
    if jr.is_dir():
        for j in sorted(jr.iterdir()):
            if (j / "plan.json").is_file():
                op = json.loads((j / "plan.json").read_text()).get("operation", "?")
                rollback(project, j)
                done.append(op)
            else:
                shutil.rmtree(j, ignore_errors=True)
    return done
