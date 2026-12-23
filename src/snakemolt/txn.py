"""All-or-nothing lifecycle commands: a project lock, a journal, backups and rollback.

    with Transaction(project, "derive airway airway_x") as tx:
        tx.require_clean([...])          # Git: files read or written have no uncommitted changes
        tx.require_not_running([...])    # no Snakemake run in these analyses
        tx.write(path, text)             # applied only when the block ends without error
        stage = tx.stage_workdir("airway_x")   # build the new working directory here
    # success: files written, stage renamed into results/, journal removed
    # failure: backups restored, created files and stage removed

A crash leaves the journal in ``.snakemolt/journal/``; the next lifecycle command recovers it before
doing anything else: it finishes an operation whose tracked files were all written (the user may have
built on them since) and rolls back any other. ``SNAKEMOLT_FAULT_AT=<point>`` injects a failure for tests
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

from . import gitutil, runs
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
    def retry(failed_function, failed_path, _exc):
        try:
            os.chmod(os.path.dirname(failed_path), 0o700)
            if os.path.isdir(failed_path) and not os.path.islink(failed_path):
                os.chmod(failed_path, 0o700)
            failed_function(failed_path)
        except OSError:
            pass

    if not os.path.lexists(path):
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


def require_no_run(workdir: Path, label: str) -> None:
    """Refuse to go on while Snakemake is running in ``workdir``, shown to the user as ``label``."""
    locks = workdir / ".snakemake" / "locks"
    if locks.is_dir() and any(locks.iterdir()):
        raise SnakemoltError(
            f"Snakemake holds a lock in {label}: a run is in progress or was killed. If no run is active, "
            "run 'snakemake --unlock' in that directory, then retry."
        )
    run_record = runs.live_run_without_lock(workdir)
    if run_record is not None:
        raise SnakemoltError(
            f"A run with --nolock is in progress in {label} (process {run_record['pid']}, record "
            f"{runs.RUNS_DIR}/{run_record['id']}.yaml). Wait for it to end, then retry. If that process is not "
            "Snakemake, the run was killed: delete the record, then retry."
        )


def file_digest(path: Path) -> str | None:
    """Stable identity of ``path`` on disk, or None when absent (without following a final symlink)."""
    file_path = Path(path)
    if not os.path.lexists(file_path):
        return None
    if file_path.is_symlink():
        return "symlink:" + hashlib.sha256(os.fsencode(os.readlink(file_path))).hexdigest()
    if file_path.is_dir():
        return "dir"
    with file_path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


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
        for message in recover(self.project):
            print(f"snakemolt: {message}", file=sys.stderr)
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
        gitutil.require_usable_checkout(self.project.root)
        if not gitutil.is_repo(self.project.root):
            raise SnakemoltError(
                f"{self.project.root} is not inside a Git repository. Lifecycle commands record "
                "commits: run 'git init' and commit the project first."
            )

    def require_clean(self, paths, reason: str = "Snakemolt records the commit these files come from",
                      *, follow_links: bool = True) -> None:
        self.require_repo()
        # missing paths too: an uncommitted deletion of a tracked file is a change
        dirty = gitutil.dirty_paths(self.project.root, list(paths), follow_links=follow_links)
        if dirty:
            listing = "\n".join(f"  {dirty_path}" for dirty_path in dirty)
            raise SnakemoltError(
                f"'{self.operation}' reads or writes files with uncommitted changes:\n{listing}\n"
                f"Commit them first ({reason})."
            )

    def require_committed(self, paths, reason: str) -> None:
        """Every path is in the last commit with exactly its current content."""
        self.require_repo()
        missing = [
            self.project.rel(file_path)
            for file_path in paths
            if not gitutil.is_committed(self.project.root, file_path)
        ]
        if missing:
            listing = "\n".join(f"  {missing_path}" for missing_path in missing)
            raise SnakemoltError(
                f"'{self.operation}' needs files whose current content is not committed (Git may "
                f"ignore them, or be told to overlook their changes):\n{listing}\nCommit them first ({reason})."
            )

    def require_not_running(self, names) -> None:
        for analysis_name in names:
            require_no_run(self.project.workdir(analysis_name), f"results/{analysis_name}")

    # --- planned changes --------------------------------------------------------------
    def write(self, path: Path, text: str | bytes, *, mode: int | None = None,
              mtime_ns: int | None = None) -> None:
        """Plan a write; ``mtime_ns`` keeps a copied file's timestamp (Snakemake compares script mtimes)."""
        target_path = Path(path)
        self.writes[target_path] = text
        if mode is not None:
            self.modes[target_path] = mode
        if mtime_ns is not None:
            self.mtimes[target_path] = mtime_ns

    def delete(self, path: Path) -> None:
        target_path = Path(path)
        if target_path not in self.deletes:
            self.deletes.append(target_path)

    def prune_empty_dirs(self, start: Path, stop_at: Path) -> None:
        """Remove empty directories from ``start`` upward, stopping at (and including) ``stop_at``."""
        self.prune_roots.append((Path(start), Path(stop_at)))

    def stage_workdir(self, name: str) -> Path:
        final = self.project.workdir(name)
        if final.exists() or final.is_symlink():
            raise SnakemoltError(f"results/{name} already exists.")
        stage = final.parent / f".snakemolt-stage-{self.id}-{name}"
        self.stages.append((stage, final))
        self._write_journal("staging")
        final.parent.mkdir(exist_ok=True)
        stage.mkdir()
        return stage

    def remove_workdir(self, name: str) -> None:
        workdir = self.project.workdir(name)
        if workdir.exists():
            self.trash.append((workdir, workdir.parent / f".snakemolt-trash-{self.id}-{name}"))

    # --- journal ----------------------------------------------------------------------
    def _plan(self, state: str, created_dirs: list[str] | None = None) -> dict:
        root = self.project.root
        rel = lambda file_path: str(Path(file_path).relative_to(root))  # noqa: E731
        return {
            "id": self.id,
            "operation": self.operation,
            "state": state,
            "create": [rel(file_path) for file_path in self.writes if not os.path.lexists(file_path)],
            "modify": [rel(file_path) for file_path in self.writes if os.path.lexists(file_path)],
            "delete": [rel(file_path) for file_path in self.deletes if os.path.lexists(file_path)],
            "written": {
                rel(file_path): hashlib.sha256(text if isinstance(text, bytes) else text.encode()).hexdigest()
                for file_path, text in self.writes.items()
            },
            "created_dirs": list(created_dirs or []),
            "stages": [[rel(stage_path), rel(final_path)] for stage_path, final_path in self.stages],
            "trash": [[rel(original_path), rel(trash_path)] for original_path, trash_path in self.trash],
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
        new = [file_path for file_path in self.writes if not os.path.lexists(file_path)]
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
                f"git update-index --no-{flag} <file>" for flag in sorted({flag for _path, flag in flagged})
            )
            raise SnakemoltError(
                f"'{self.operation}' would modify or delete files with Git index flags that prevent "
                f"staging:\n{listing}\nClear the flag first ({hints}), then retry."
            )

    def _verify_expected(self) -> None:
        for file_path, expected in self.expected_digests.items():
            if file_digest(file_path) != expected:
                raise SnakemoltError(
                    f"'{self.operation}' aborted because {self.project.rel(file_path)} changed after planning; retry."
                )

    def _apply(self) -> None:
        root = self.project.root
        overlap = set(self.writes) & set(self.deletes)
        if overlap:
            raise SnakemoltError(
                f"'{self.operation}' scheduled both write and delete for "
                + ", ".join(self.project.rel(file_path) for file_path in sorted(overlap))
            )
        self._refuse_ignored()
        self._refuse_flagged()
        self._verify_expected()
        created_dirs: list[str] = []
        seen_dirs: set[Path] = set()
        for path in self.writes:
            missing: list[Path] = []
            current_dir = path.parent
            while current_dir != root and root in current_dir.parents and not os.path.lexists(current_dir):
                if current_dir not in seen_dirs:
                    missing.append(current_dir)
                    seen_dirs.add(current_dir)
                current_dir = current_dir.parent
            for directory in reversed(missing):
                created_dirs.append(str(directory.relative_to(root)))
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
            current_dir = start
            while current_dir == stop or stop in current_dir.parents:
                if current_dir.is_dir() and not current_dir.is_symlink():
                    try:
                        if any(current_dir.iterdir()):
                            break
                        current_dir.rmdir()
                    except OSError:
                        break
                else:
                    break
                if current_dir == stop:
                    break
                current_dir = current_dir.parent
        if not self.trash:  # removing a working directory stays undoable until it is done
            self._write_journal("moving", plan)
        fault("before-move")
        for original_path, trash in self.trash:
            os.rename(original_path, trash)
            fault(f"after-trash:{original_path.name}")
        for stage, final in self.stages:
            os.rename(stage, final)
            fault(f"after-move:{final.name}")
        self._write_journal("done", plan)
        fault("after-done")
        for _original_path, trash in self.trash:
            rmtree(trash)
        shutil.rmtree(self.journal, ignore_errors=True)

    def _rollback(self) -> None:
        if self.journal.exists():
            rollback(self.project, self.journal)
        else:  # nothing was journaled yet, so nothing was written
            for stage, _ in self.stages:
                rmtree(stage)


# From these states on, every tracked file of an operation has been written.
_ALL_WRITTEN = ("moving", "done")


def _read_plan(journal: Path) -> dict:
    try:
        return json.loads((journal / "plan.json").read_text())
    except ValueError:  # for example, emptied by a power failure
        raise SnakemoltError(
            f"Cannot read {journal / 'plan.json'}, left by an interrupted command. Compare your files with "
            f"the originals in its backup directory, if any, then delete {journal}."
        ) from None


def finish(project: Project, journal: Path) -> None:
    """Complete an operation whose tracked files were all written: remaining moves and cleanup."""
    root = project.root
    plan = _read_plan(journal)
    for stage, final in plan.get("stages", []):
        stage_path, final_path = root / stage, root / final
        # without its definition, the user has discarded the analysis since
        if stage_path.exists() and not os.path.lexists(final_path) and project.exists(final_path.name):
            os.rename(stage_path, final_path)
        rmtree(stage_path)
    for _original_rel, trash in plan.get("trash", []):
        rmtree(root / trash)
    shutil.rmtree(journal, ignore_errors=True)


def _edited_files(root: Path, journal: Path, plan: dict) -> list[str]:
    """Files of a partly written operation that have neither their old nor their new content."""
    edited = []
    for rel in plan.get("create", []) + plan.get("modify", []) + plan.get("delete", []):
        known = (None, file_digest(journal / "backup" / rel), plan.get("written", {}).get(rel))
        if file_digest(root / rel) not in known:
            edited.append(rel)
    return edited


def rollback(project: Project, journal: Path) -> None:
    root = project.root
    plan = _read_plan(journal)
    state = plan.get("state")
    if state == "done":  # everything applied; only cleanup was missing
        finish(project, journal)
        return
    if state in ("staging", "preparing"):
        # No tracked files or final working directories have been modified yet; never touch
        # originals or restore from incomplete backups.
        for stage, _final in plan.get("stages", []):
            rmtree(root / stage)
        shutil.rmtree(journal, ignore_errors=True)
        return
    edited = _edited_files(root, journal, plan)
    if edited:
        listing = "\n".join(f"  {rel}" for rel in edited)
        raise SnakemoltError(
            f"Cannot undo '{plan.get('operation', '?')}': these files changed after it was interrupted:\n{listing}\n"
            "Move them out of the project, run 'snakemolt restore', then put your changes back."
        )
    for rel in plan.get("create", []):
        file_path = root / rel
        if os.path.lexists(file_path):
            file_path.unlink()
    for rel in plan.get("create", []) + plan.get("modify", []):  # a write interrupted before its rename
        file_path = root / rel
        for tmp in file_path.parent.glob(file_path.name + ".snakemolt-*.tmp") if file_path.parent.exists() else []:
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
        stage_path, final_path = root / stage, root / final
        if final_path.exists() and not stage_path.exists():
            os.rename(final_path, stage_path)
        rmtree(stage_path)
    for original_rel, trash in plan.get("trash", []):
        original_path, trash_path = root / original_rel, root / trash
        if trash_path.exists() and not original_path.exists():
            os.rename(trash_path, original_path)
    for rel in reversed(plan.get("created_dirs", [])):
        directory = root / rel
        if directory.is_dir() and not directory.is_symlink():
            try:
                directory.rmdir()
            except OSError:
                pass
    shutil.rmtree(journal, ignore_errors=True)


def recover(project: Project) -> list[str]:
    """Finish or roll back operations interrupted by a crash. Returns a message for each.

    From state ``moving`` on, the project looks complete and the user may have committed or run the
    new analysis, so undoing the operation could delete their work. Before that, undoing it is refused
    if one of its files was edited since.
    """
    journal_root = project.state_dir / "journal"
    done = []
    if journal_root.is_dir():
        for journal in sorted(journal_root.iterdir()):
            if (journal / "plan.json").is_file():
                plan = _read_plan(journal)
                operation = plan.get("operation", "?")
                if plan.get("state") in _ALL_WRITTEN:
                    finish(project, journal)
                    done.append(f"finished the interrupted operation '{operation}'.")
                else:
                    rollback(project, journal)
                    done.append(f"rolled back the unfinished operation '{operation}'.")
            else:
                shutil.rmtree(journal, ignore_errors=True)
    return done


def interrupted_operations(project: Project) -> list[str]:
    """Messages for journals left by a crash; empty while the command that owns them still runs."""
    plans = sorted((project.state_dir / "journal").glob("*/plan.json"))
    if not plans:
        return []
    with open(project.state_dir / "lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        return [_interruption(path.parent) for path in plans if path.is_file()]


def _interruption(journal: Path) -> str:
    try:
        plan = _read_plan(journal)
    except SnakemoltError as error:
        return str(error)
    action = "finish" if plan.get("state") in _ALL_WRITTEN else "undo"
    return (
        f"'{plan.get('operation', '?')}' was interrupted before it completed. "
        f"Run 'snakemolt restore' to {action} it."
    )
