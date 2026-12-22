"""Run records: one YAML file per run in ``results/<A>/.runs/``.

``SM.finalize()`` in ``workflow/Snakefile`` arranges for the handlers, so plain ``snakemake`` and
``snakemolt run`` write the same records. No record is written for dry runs, runs with nothing
to do (Snakemake returns before ``onstart``) or ``--no-hooks`` runs.

Writer evidence comes from Snakemake's own metadata records (``.snakemake/metadata``): an output
whose record was written by this run (``starttime`` at or after the run start) is ``recorded``.
``--touch`` runs rewrite metadata without writing the outputs, so their outputs are ``unknown``.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import secrets
import socket
import sys
import tempfile
import time
from itertools import groupby
from pathlib import Path

from . import __version__, gitutil, scripts, yamlio
from .errors import SnakemoltError
from .overrides import FINGERPRINT_VERSION, added_blocks, fingerprint, version_blocks

RUNS_DIR = ".runs"
INHERITED_DIR = "inherited"


def _now() -> float:
    return time.time()


def fs_now(workdir: Path) -> float:
    """The filesystem's clock now, as seen in ``workdir/.snakemake``.

    Snakemake's ``starttime`` is the mtime of the job's marker in ``.snakemake/incomplete``,
    so a run's start must be measured on the same clock: file times can differ from
    ``time.time()`` (coarse kernel clocks, a network filesystem's server clock).
    """
    probe_dir = Path(workdir) / ".snakemake"
    probe_dir.mkdir(exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".snakemolt-clock-", dir=probe_dir)
    try:
        os.close(fd)
        return os.stat(name).st_mtime
    finally:
        os.unlink(name)


def _utc_timestamp(epoch_seconds: float | None) -> str | None:
    if epoch_seconds is None:
        return None
    return dt.datetime.fromtimestamp(epoch_seconds, dt.timezone.utc).isoformat(timespec="seconds")


def decode_record_name(parts: list[str]) -> str:
    """Snakemake splits long base64 names into directories whose names start with '@'."""
    joined = "".join(part[1:] if part.startswith("@") else part for part in parts)
    return base64.urlsafe_b64decode(joined.encode()).decode()


def metadata_entries(workdir: Path, since: float | None = None):
    """Yield (record file, output path, record) from ``.snakemake/metadata``, newer than ``since`` if given."""
    root = Path(workdir) / ".snakemake" / "metadata"
    if not root.is_dir():
        return
    for dirpath, _dirs, files in os.walk(root):
        for filename in files:
            full = Path(dirpath) / filename
            if since is not None and full.stat().st_mtime < since:
                continue
            parts = list(full.relative_to(root).parts)
            try:
                output_path = decode_record_name(parts)
                metadata = json.loads(full.read_text())
            except (ValueError, OSError):
                continue
            if isinstance(metadata, dict):
                yield full, output_path, metadata


def metadata_records(workdir: Path, since: float | None = None):
    """Yield (output path, record) from ``.snakemake/metadata``, newer than ``since`` if given."""
    for _file, output_path, metadata in metadata_entries(workdir, since):
        yield output_path, metadata


def incomplete_outputs(workdir: Path) -> list[str]:
    root = Path(workdir) / ".snakemake" / "incomplete"
    found = []
    if root.is_dir():
        for dirpath, _dirs, files in os.walk(root):
            for filename in files:
                try:
                    found.append(decode_record_name(list((Path(dirpath) / filename).relative_to(root).parts)))
                except ValueError:
                    pass
    return sorted(found)


def metadata_digest(record: dict) -> str:
    # Include the unrounded Snakemake timestamps, rule, parameters and inputs.
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def output_stamp(path: Path) -> dict | None:
    """Cheap evidence of replacement even when --drop-metadata leaves old JSON."""
    try:
        if path.is_symlink():
            return {"link_mtime_ns": path.lstat().st_mtime_ns}
        if path.is_dir():
            path = path / ".snakemake_timestamp"
        file_stat = path.stat()
        return {"size": file_stat.st_size, "mtime_ns": file_stat.st_mtime_ns}
    except OSError:
        return None


def writer_problem(path: Path, writer: dict, metadata: dict | None) -> str | None:
    """Shared evidence policy for trace and output comparisons."""
    state = writer.get("state")
    if state != "recorded":
        return {
            "unknown": "--touch changed metadata without producing content",
            "unconfirmed": ("the run was killed, and a write in its time window may have come from "
                            "another run without Snakemolt's hooks"),
        }.get(state, "the writer is incomplete")
    if not metadata:
        return "missing or unreadable Snakemake metadata"
    if metadata.get("incomplete"):
        return "Snakemake marks this output incomplete"
    if not writer.get("metadata_sha256"):
        return "legacy record lacks a metadata fingerprint"
    if metadata_digest(metadata) != writer["metadata_sha256"]:
        if (isinstance(metadata.get("starttime"), (float, int))
                and isinstance(writer.get("start_epoch"), (float, int))
                and metadata["starttime"] > writer["start_epoch"]):
            return "Snakemake's metadata shows a later write that no run record covers"
        return "Snakemake metadata differs from the recorded writer"
    if not writer.get("output_stamp") or output_stamp(path) != writer["output_stamp"]:
        return "the output is missing or has changed since it was recorded"
    return None


def writers_since(workdir: Path, start: float, end: float | None = None, touch: bool = False) -> list[dict]:
    writers = []
    for path, metadata in metadata_records(workdir, since=start):
        job_start = metadata.get("starttime") or metadata.get("endtime")
        if job_start is None or job_start < start or (end is not None and job_start > end):
            continue
        if touch:
            state = "unknown"
        elif metadata.get("incomplete"):
            state = "incomplete"
        else:
            state = "recorded"
        writers.append(
            {
                "path": path,
                "rule": metadata.get("rule"),
                # Snakemake gives every output of one job the same job_hash: it groups the outputs
                # (as a string: YAML would round a large integer in some readers)
                "job": None if metadata.get("job_hash") is None else str(metadata["job_hash"]),
                "state": state,
                "metadata_sha256": metadata_digest(metadata),
                "output_stamp": output_stamp(workdir / path),
                "start_epoch": job_start,
                "starttime": _utc_timestamp(metadata.get("starttime")),
                "endtime": _utc_timestamp(metadata.get("endtime")),
            }
        )
    incomplete = set(incomplete_outputs(workdir))
    for writer in writers:
        if writer["path"] in incomplete:
            writer["state"] = "incomplete"
    return sorted(writers, key=lambda writer: writer["path"])


def runs_dir(workdir: Path) -> Path:
    return Path(workdir) / RUNS_DIR


def list_records(workdir: Path, inherited: bool = False) -> list[Path]:
    records_dir = runs_dir(workdir) / INHERITED_DIR if inherited else runs_dir(workdir)
    files = sorted(records_dir.glob("*.yaml")) if records_dir.is_dir() else []
    # The random suffix has no chronological meaning within one second.
    ordered = []
    for _, group in groupby(files, key=lambda p: p.stem.split("_")[0]):
        batch = list(group)
        if len(batch) > 1:
            batch.sort(key=lambda p: load_record(p).get("start_epoch", 0))
        ordered.extend(batch)
    return ordered


def latest_writers(workdir: Path):
    """Yield the most recent recorded claim per output, own before inherited."""
    seen = set()
    for inherited in (False, True):
        for path in reversed(list_records(workdir, inherited=inherited)):
            record = load_record(path)
            interrupted = record.get("outcome") == "interrupted"
            for writer in record.get("writers") or []:
                if not isinstance(writer, dict) or not isinstance(writer.get("path"), str):
                    raise SnakemoltError(f"Malformed writer in {path}")
                if writer["path"] not in seen:
                    seen.add(writer["path"])
                    if interrupted and writer.get("state") == "recorded":
                        writer = {**writer, "state": "unconfirmed"}
                    yield path, record, writer, inherited


def load_record(path: Path) -> dict:
    return yamlio.load(path)


def process_alive(run_record: dict) -> bool | None:
    """Whether the process that wrote the record still exists; None if it ran on another machine."""
    pid = run_record.get("pid")
    if not isinstance(pid, int) or run_record.get("host") != socket.gethostname():
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # e.g. EPERM: a process we may not signal exists
        return True
    return True


def live_run_without_lock(workdir: Path) -> dict | None:
    """The record of a run started with ``--nolock`` on this machine that is still in progress."""
    for record_path in reversed(list_records(workdir)):
        # Records can be long, so parse only the few that can match.
        if "\noutcome: running\n" not in record_path.read_text():
            continue
        run_record = load_record(record_path)
        if run_record.get("nolock") and process_alive(run_record):
            return run_record
    return None


def _write_run_record(path: Path, data: dict) -> None:
    temporary_path = path.with_suffix(".yaml.tmp")
    temporary_path.write_text(yamlio.dumps(data))
    os.replace(temporary_path, path)


def _sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _jsonable(value):
    """Config values as plain YAML-able data."""
    return json.loads(json.dumps(value, default=str))


def _in_turn(first, second):
    """One Snakemake handler that calls two."""

    def handler(log):
        first(log)
        second(log)

    return handler


class RunRecorder:
    def __init__(self, context):
        self.ctx = context
        self.workflow = context.workflow
        self.path: Path | None = None
        self.record: dict | None = None

    # registration ---------------------------------------------------------------------
    def register(self) -> None:
        """Record this run next to the project's own ``onstart``, ``onsuccess`` and ``onerror``.

        Snakemake keeps one handler of each kind, so each becomes the two in turn. The project's
        ``onstart`` goes first, because a run that it stops has nothing to record. At the end the
        record goes first, so that it is complete even if the project's handler fails.
        """
        workflow = self.workflow
        no_hooks = workflow.execution_settings is not None and workflow.execution_settings.no_hooks
        # the processes Snakemake starts for single jobs always get --no-hooks
        if no_hooks and workflow.is_main_process and not workflow.dryrun:
            print("Snakemolt: --no-hooks is set; this run will not be recorded in .runs/.", file=sys.stderr)
        workflow._onstart = _in_turn(workflow._onstart, self.onstart)
        workflow._onsuccess = _in_turn(self.onsuccess, workflow._onsuccess)
        workflow._onerror = _in_turn(self.onerror, workflow._onerror)

    # helpers --------------------------------------------------------------------------
    def _workdir(self) -> Path:
        return Path.cwd()

    def _software(self) -> dict:
        envs, containers = {}, set()
        for rule in getattr(self.workflow, "rules", []):
            env = getattr(rule, "conda_env", None)
            if env is not None and not callable(env):
                environment_path = (
                    env.get_path_or_uri(secret_free=True) if hasattr(env, "get_path_or_uri") else str(env)
                )
                if str(environment_path).endswith((".yaml", ".yml")) and not str(environment_path).startswith(
                    ("http:", "https:")
                ):
                    if not Path(environment_path).is_absolute():
                        environment_path = rule.basedir.join(environment_path).get_path_or_uri(secret_free=True)
                    path = Path(environment_path).resolve()
                    envs[self.ctx.project.rel(path)] = _sha256(path)
            container_image = getattr(rule, "container_img", None)
            if isinstance(container_image, str):
                containers.add(container_image)
        return {"conda_envs": dict(sorted(envs.items())), "containers": sorted(containers)}

    def _targets(self) -> dict:
        dag = getattr(self.workflow, "dag", None) or getattr(self.workflow, "_dag", None)
        files = sorted(str(output_file) for output_file in getattr(dag, "targetfiles", []) or [])
        rules = sorted(getattr(rule, "name", str(rule)) for rule in getattr(dag, "targetrules", []) or [])
        return {"files": files, "rules": rules}

    def _planned_outputs(self) -> set[str] | None:
        """Outputs of the jobs this run has scheduled so far, None if unknown.

        Snakemake lets runs with disjoint outputs share a working directory, and a run with
        --no-hooks records nothing: a write that falls in this run's time window is this
        run's only if one of its own jobs produces that file. A finished checkpoint leaves the DAG
        when Snakemake re-evaluates it (and clears ``_needrun`` without re-adding already-finished
        jobs discovered after an earlier checkpoint), so the run unions
        ``needrun_jobs(exclude_finished=False)`` with ``dag._finished`` and combines ``onstart``
        with the end of the run.
        """
        dag = getattr(self.workflow, "dag", None) or getattr(self.workflow, "_dag", None)
        try:
            planned = list(dag.needrun_jobs(exclude_finished=False))
            planned.extend(getattr(dag, "_finished", ()) or ())
            return {str(output_file) for job in planned for output_file in job.output}
        except Exception:
            return None

    def _foreign_locks(self) -> bool:
        """Whether ``.snakemake/locks`` holds a lock that is not this run's own."""
        locks_dir = self._workdir() / ".snakemake" / "locks"
        if not locks_dir.is_dir():
            return False
        own = getattr(getattr(self.workflow, "persistence", None), "_lockfile", None)
        own = {os.path.abspath(lock_file) for lock_file in own.values()} if isinstance(own, dict) else set()
        return any(os.path.abspath(lock_file) not in own for lock_file in locks_dir.iterdir())

    def _still_running(self, run_record: dict) -> bool:
        """A record left 'running' belongs to a live run if its process exists. On another
        machine (a shared filesystem), or for a record without a process id, a lock held by
        another Snakemake run means it may still be running."""
        alive = process_alive(run_record)
        return self._foreign_locks() if alive is None else alive

    def close_interrupted(self) -> None:
        """Close records left 'running' by a killed run.

        A killed run never listed what it wrote. Of the outputs it planned, those written
        between its start and this run's are kept as its writers, but as ``unconfirmed``: a run
        with --no-hooks (or --rerun-incomplete after an --unlock) in that window leaves the same
        traces, so trace, diff and reuse do not take them as evidence.
        """
        for record_path in list_records(self._workdir()):
            if self.path is not None and record_path == self.path:
                continue
            try:
                record = load_record(record_path)
            except Exception:
                continue
            if record.get("outcome") != "running" or self._still_running(record):
                continue
            start = record.get("start_fs", record.get("start_epoch"))
            planned = record.pop("planned_outputs", None)
            if start is not None:
                writers = writers_since(
                    self._workdir(), start, end=self._start_fs, touch=record.get("mode") == "touch"
                )
                writers = writers if not isinstance(planned, list) else [
                    writer for writer in writers if writer["path"] in set(planned)]
                for writer in writers:
                    if writer["state"] == "recorded":
                        writer["state"] = "unconfirmed"
                record["writers"] = writers
            record["outcome"] = "interrupted"
            record["closed_by"] = self.record.get("id") if self.record else None
            record["end"] = None
            _write_run_record(record_path, record)

    # handlers -------------------------------------------------------------------------
    def onstart(self, log=None) -> None:
        try:
            self._onstart(log)
        except Exception as e:  # never break the user's run because of bookkeeping
            print(f"Snakemolt: could not write the run record: {e}", file=sys.stderr)

    def _onstart(self, log) -> None:
        context, workflow = self.ctx, self.workflow
        self._start = _now()
        workdir = self._workdir()
        self._start_fs = fs_now(workdir)  # writers are jobs whose marker is newer than this (see fs_now)
        runs_dir(workdir).mkdir(exist_ok=True)
        stamp = dt.datetime.fromtimestamp(self._start, dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        run_id = f"{stamp}_{secrets.token_hex(3)}"
        self.path = runs_dir(workdir) / f"{run_id}.yaml"
        execution_settings = getattr(workflow, "execution_settings", None)
        root = context.project.root
        repo = gitutil.is_repo(root)
        modules = gitutil.submodules(root) if repo else []
        ignored = self._ignored_inputs() if repo else []
        outside = self._outside_inputs() if repo else []
        external_untracked = self._external_untracked_inputs() if repo else []
        prefix = gitutil.project_prefix(root) if repo else None
        resolved = context.resolved
        self.record = {
            "schema_version": 1,
            "id": run_id,
            "analysis": context.name,
            "outcome": "running",
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "start": _utc_timestamp(self._start),
            "start_epoch": self._start,
            "start_fs": self._start_fs,
            "end": None,
            "mode": "touch" if getattr(workflow, "touch", False) else "normal",
            "nolock": not getattr(execution_settings, "lock", True),
            "lineage": {
                "state": "frozen" if resolved.frozen else "live",
                "parent": resolved.parent,
                "frozen_from": resolved.frozen_from,
                "chain": resolved.chain,
                "base": resolved.base,
            },
            "targets": self._targets(),
            "versions": {
                "snakemake": context.versions["installed"]["snakemake"],
                "snakemolt": __version__,
                "checked": context.versions["checked"],
            },
            "rerun_triggers": sorted(
                str(getattr(trigger, "name", trigger)).lower()
                for trigger in (getattr(workflow, "rerun_triggers", None) or [])
            ),
            "cli_overrides": _jsonable(resolved.cli),
            "divergent": resolved.divergent,
            "config": _jsonable(self.ctx.config),
            "overrides": [context.project.rel(source_path) for _, source_path in context.override_plan.files],
            "fingerprint_version": FINGERPRINT_VERSION,
            "rule_versions": {
                root: [[name, fingerprint(text)] for name, text in versions]
                for root, versions in version_blocks(context.override_plan).items()
            },
            "added_rules": {
                name: fingerprint(text) for name, text in added_blocks(context.override_plan).items()
            },
            "script_fingerprint_version": scripts.SCRIPT_FINGERPRINT_VERSION,
            "scripts": {
                rule_name: dict(script_info)
                for rule_name, script_info in sorted(
                    (getattr(context, "effective_scripts", None) or {}).items()
                )
            },
            "git": {
                "commit": gitutil.head(root) if repo else None,
                "dirty": (gitutil.is_dirty(root) or bool(ignored) or bool(outside) or bool(external_untracked))
                if repo
                else None,
                "modules": modules,
                **({"project_prefix": prefix} if prefix else {}),
                # analysis files Git ignores: no commit has them, so the patch carries them
                "ignored_inputs": [path for path, _absolute_path, _rule in ignored],
                **({"outside_inputs": [path for path, _target in outside]} if outside else {}),
            },
            "software": self._software(),
            "input_manifest": _jsonable(context.input_manifest(context.config))
            if context.input_manifest
            else None,
            "snakemake_log": [
                str(log_path)
                for log_path in (log if isinstance(log, (list, tuple)) else [log] if log else [])
            ],
            "writers": [],
        }
        self._planned_start = self._planned_outputs()
        if self._planned_start is not None:  # removed when the run ends: used to close a killed run
            self.record["planned_outputs"] = sorted(self._planned_start)
        self._save_patch(
            root,
            self.record["git"],
            self.path.with_suffix(".patch"),
            extra=[*[absolute_path for _display_path, absolute_path, _rule in ignored], *external_untracked],
        )
        saved = bool(self.record["git"].get("patch")) and not self.record["git"].get("patch_truncated") and not self.record["git"].get("patch_error")
        for path, _absolute_path, rule in ignored:
            tail = ("the run's patch keeps its content." if saved
                    else "the run's patch could not keep its content.")
            print(f"Snakemolt: {path} is ignored by Git ({rule}), so no commit contains it; {tail}",
                  file=sys.stderr)
        for path, target in outside:
            print(f"Snakemolt: {path} is a symlink pointing outside the Git repository ({target}), "
                  "so neither the commit nor the run's patch captures its content.", file=sys.stderr)
        for i, module in enumerate(modules):
            if module["dirty"]:
                self._save_patch(root / module["path"], module, self.path.with_suffix(f".module-{i}.patch"))
        _write_run_record(self.path, self.record)
        self.close_interrupted()

    def _read_inputs(self) -> list[Path]:
        context = self.ctx
        project, resolved = context.project, context.resolved
        files = [project.analysis_file(analysis_name) for analysis_name in resolved.chain] + [
            source_path for _, source_path in context.override_plan.files
        ]
        files += scripts.candidate_files(project, resolved)
        files += [project.defaults_file, project.settings_file]
        return [source_path for source_path in files if source_path.exists() or source_path.is_symlink()]

    def _ignored_inputs(self) -> list[tuple[str, Path, str]]:
        """(display_path, abs_path, ignore rule) for analysis files/symlink chains this run reads that Git ignores."""
        try:
            return gitutil.ignored_entries(self.ctx.project.root, self._read_inputs(), follow_links=True)
        except SnakemoltError as e:
            print(f"Snakemolt: could not ask Git which files it ignores: {e}", file=sys.stderr)
            return []

    def _outside_inputs(self) -> list[tuple[str, str]]:
        """(path, target) for symlinks read by this run that point outside the Git repository."""
        try:
            return gitutil.outside_links(self.ctx.project.root, self._read_inputs())
        except SnakemoltError:
            return []

    def _external_untracked_inputs(self) -> list[Path]:
        """Untracked symlink-chain hops outside the nested project (inside the Git repository)."""
        try:
            return gitutil.external_untracked_links(self.ctx.project.root, self._read_inputs())
        except SnakemoltError:
            return []

    @staticmethod
    def _save_patch(root: Path, git_info: dict, destination: Path, extra: list[str] = ()) -> None:
        git_info.update(patch=None, patch_truncated=False, untracked=[])
        if not git_info.get("dirty"):
            return
        try:
            patch = gitutil.patch(root, extra=list(extra))
            if patch:
                git_info.update(patch_truncated=patch["truncated"], untracked=patch["untracked"])
                base = None
                for untracked_file in patch["untracked"]:
                    if untracked_file.get("repository"):
                        if base is None:
                            base = gitutil.toplevel(root) if gitutil.is_repo(root) else root
                        print(
                            f"Snakemolt: {base}/{untracked_file['path']} is an untracked Git repository; "
                            "its files are not in the run's patch.",
                            file=sys.stderr,
                        )
                if patch["truncated"]:
                    print(f"Snakemolt: patch for {root} exceeds 5 MiB. Changes cannot be restored.", file=sys.stderr)
                elif patch["data"]:
                    destination.write_bytes(patch["data"])
                    git_info["patch"] = destination.name
        except (OSError, SnakemoltError, UnicodeError) as e:
            git_info["patch_error"] = str(e)
            print(f"Snakemolt: could not capture changes in {root}: {e}", file=sys.stderr)

    def _finish(self, outcome: str) -> None:
        if self.record is None or self.path is None:
            return
        end = _now()
        self.record["outcome"] = outcome
        self.record["end"] = _utc_timestamp(end)
        writers = writers_since(
            self._workdir(), self.record["start_fs"], end=fs_now(self._workdir()), touch=self.record["mode"] == "touch"
        )
        start, end_ = getattr(self, "_planned_start", None), self._planned_outputs()
        planned = None if start is None and end_ is None else (start or set()) | (end_ or set())
        self.record.pop("planned_outputs", None)
        kept = writers if planned is None else [writer for writer in writers if writer["path"] in planned]
        recorded_scripts = self.record.get("scripts") or {}
        for writer in kept:
            rname = writer.get("rule")
            if rname:
                script_info = recorded_scripts.get(self.ctx.override_plan.root_of(rname))
                if script_info is not None:
                    writer["script"] = dict(script_info)
        self.record["writers"] = kept
        _write_run_record(self.path, self.record)

    def onsuccess(self, log=None) -> None:
        try:
            self._finish("succeeded")
        except Exception as e:
            print(f"Snakemolt: could not complete the run record: {e}", file=sys.stderr)

    def onerror(self, log=None) -> None:
        try:
            self._finish("failed")
        except Exception as e:
            print(f"Snakemolt: could not complete the run record: {e}", file=sys.stderr)
