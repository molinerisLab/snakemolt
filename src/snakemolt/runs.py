"""Run records: one YAML file per run in ``results/<A>/.runs/``.

Handlers are registered last in ``workflow/Snakefile`` (``SM.finalize()``), so plain ``snakemake``
and ``snakemolt run`` write the same records. No record is written for dry runs, runs with nothing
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
import sys
import tempfile
import time
from pathlib import Path

from . import __version__, gitutil, yamlio
from .overrides import version_blocks

RUNS_DIR = ".runs"
INHERITED_DIR = "inherited"
SLACK_S = 2.0  # tolerance when comparing a recorded starttime (whole seconds) with Snakemake's metadata


def _now() -> float:
    return time.time()


def fs_now(workdir: Path) -> float:
    """The filesystem's clock now, as seen in ``workdir/.snakemake``.

    Snakemake's ``starttime`` is the mtime of the job's marker in ``.snakemake/incomplete``,
    so a run's start must be measured on the same clock: file times can differ from
    ``time.time()`` (coarse kernel clocks, a network filesystem's server clock).
    """
    d = Path(workdir) / ".snakemake"
    d.mkdir(exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".snakemolt-clock-", dir=d)
    try:
        os.close(fd)
        return os.stat(name).st_mtime
    finally:
        os.unlink(name)


def _iso(t: float | None) -> str | None:
    if t is None:
        return None
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(timespec="seconds")


def decode_record_name(parts: list[str]) -> str:
    """Snakemake splits long base64 names into directories whose names start with '@'."""
    joined = "".join(p[1:] if p.startswith("@") else p for p in parts)
    return base64.urlsafe_b64decode(joined.encode()).decode()


def metadata_records(workdir: Path, since: float | None = None):
    """Yield (output path, record) from ``.snakemake/metadata``, newer than ``since`` if given."""
    root = Path(workdir) / ".snakemake" / "metadata"
    if not root.is_dir():
        return
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            full = Path(dirpath) / f
            if since is not None and full.stat().st_mtime < since:
                continue
            parts = list(full.relative_to(root).parts)
            try:
                out = decode_record_name(parts)
                rec = json.loads(full.read_text())
            except (ValueError, OSError):
                continue
            yield out, rec


def incomplete_outputs(workdir: Path) -> list[str]:
    root = Path(workdir) / ".snakemake" / "incomplete"
    found = []
    if root.is_dir():
        for dirpath, _dirs, files in os.walk(root):
            for f in files:
                try:
                    found.append(decode_record_name(list((Path(dirpath) / f).relative_to(root).parts)))
                except ValueError:
                    pass
    return sorted(found)


def writers_since(workdir: Path, start: float, end: float | None = None, touch: bool = False) -> list[dict]:
    out = []
    for path, rec in metadata_records(workdir, since=start):
        st = rec.get("starttime") or rec.get("endtime")
        if st is None or st < start or (end is not None and st > end):
            continue
        if touch:
            state = "unknown"
        elif rec.get("incomplete"):
            state = "incomplete"
        else:
            state = "recorded"
        out.append({
            "path": path,
            "rule": rec.get("rule"),
            "state": state,
            "starttime": _iso(rec.get("starttime")),
            "endtime": _iso(rec.get("endtime")),
        })
    incomplete = set(incomplete_outputs(workdir))
    for w in out:
        if w["path"] in incomplete:
            w["state"] = "incomplete"
    return sorted(out, key=lambda w: w["path"])


def runs_dir(workdir: Path) -> Path:
    return Path(workdir) / RUNS_DIR


def list_records(workdir: Path, inherited: bool = False) -> list[Path]:
    d = runs_dir(workdir) / INHERITED_DIR if inherited else runs_dir(workdir)
    return sorted(d.glob("*.yaml")) if d.is_dir() else []


def load_record(path: Path) -> dict:
    return yamlio.load(path)


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(yamlio.dumps(data))
    os.replace(tmp, path)


def _sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _jsonable(obj):
    """Config values as plain YAML-able data."""
    return json.loads(json.dumps(obj, default=str))


class RunRecorder:
    def __init__(self, ctx):
        self.ctx = ctx
        self.workflow = ctx.workflow
        self.path: Path | None = None
        self.record: dict | None = None

    # registration ---------------------------------------------------------------------
    def register(self) -> None:
        wf = self.workflow
        es = getattr(wf, "execution_settings", None)
        if getattr(es, "no_hooks", False):
            print("Snakemolt: --no-hooks is set; this run will not be recorded in .runs/.", file=sys.stderr)
        wf.onstart(self.onstart)
        wf.onsuccess(self.onsuccess)
        wf.onerror(self.onerror)

    # helpers --------------------------------------------------------------------------
    def _workdir(self) -> Path:
        return Path.cwd()

    def _software(self) -> dict:
        envs, containers = {}, set()
        for rule in getattr(self.workflow, "rules", []):
            env = getattr(rule, "conda_env", None)
            if env is not None and not callable(env):
                p = env.get_path_or_uri(secret_free=True) if hasattr(env, "get_path_or_uri") else str(env)
                if str(p).endswith((".yaml", ".yml")) and not str(p).startswith(("http:", "https:")):
                    path = Path(p).resolve()
                    envs[self.ctx.project.rel(path)] = _sha256(path)
            img = getattr(rule, "container_img", None)
            if isinstance(img, str):
                containers.add(img)
        return {"conda_envs": dict(sorted(envs.items())), "containers": sorted(containers)}

    def _targets(self) -> dict:
        dag = getattr(self.workflow, "dag", None) or getattr(self.workflow, "_dag", None)
        files = sorted(str(f) for f in getattr(dag, "targetfiles", []) or [])
        rules = sorted(getattr(r, "name", str(r)) for r in getattr(dag, "targetrules", []) or [])
        return {"files": files, "rules": rules}

    def close_interrupted(self) -> None:
        """Close records left 'running' by a killed run, attributing only evidenced outputs."""
        for p in list_records(self._workdir()):
            if self.path is not None and p == self.path:
                continue
            try:
                rec = load_record(p)
            except Exception:
                continue
            if rec.get("outcome") != "running":
                continue
            start = rec.get("start_fs", rec.get("start_epoch"))
            if start is not None:
                rec["writers"] = writers_since(self._workdir(), start, end=self._start_fs, touch=rec.get("mode") == "touch")
            rec["outcome"] = "interrupted"
            rec["closed_by"] = self.record.get("id") if self.record else None
            rec["end"] = None
            _write(p, rec)

    # handlers -------------------------------------------------------------------------
    def onstart(self, log=None) -> None:
        try:
            self._onstart(log)
        except Exception as e:  # never break the user's run because of bookkeeping
            print(f"Snakemolt: could not write the run record: {e}", file=sys.stderr)

    def _onstart(self, log) -> None:
        ctx, wf = self.ctx, self.workflow
        self._start = _now()
        wd = self._workdir()
        self._start_fs = fs_now(wd)  # writers are jobs whose marker is newer than this (see fs_now)
        runs_dir(wd).mkdir(exist_ok=True)
        stamp = dt.datetime.fromtimestamp(self._start, dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        rid = f"{stamp}_{secrets.token_hex(3)}"
        self.path = runs_dir(wd) / f"{rid}.yaml"
        es = getattr(wf, "execution_settings", None)
        root = ctx.project.root
        repo = gitutil.is_repo(root)
        patch = gitutil.patch(root) if repo else None
        r = ctx.resolved
        self.record = {
            "schema_version": 1,
            "id": rid,
            "analysis": ctx.name,
            "outcome": "running",
            "start": _iso(self._start),
            "start_epoch": self._start,
            "start_fs": self._start_fs,
            "end": None,
            "mode": "touch" if getattr(wf, "touch", False) else "normal",
            "nolock": not getattr(es, "lock", True),
            "lineage": {
                "state": "frozen" if r.frozen else "live",
                "parent": r.parent,
                "frozen_from": r.frozen_from,
                "chain": r.chain,
                "base": r.base,
            },
            "targets": self._targets(),
            "versions": {
                "snakemake": ctx.versions["installed"]["snakemake"],
                "snakemolt": __version__,
                "checked": ctx.versions["checked"],
            },
            "rerun_triggers": sorted(str(getattr(t, "name", t)).lower() for t in (getattr(wf, "rerun_triggers", None) or [])),
            "cli_overrides": _jsonable(r.cli),
            "divergent": r.divergent,
            "config": _jsonable(self.ctx.config),
            "overrides": [ctx.project.rel(f) for _, f in ctx.override_plan.files],
            "rule_versions": {
                root: [[name, hashlib.sha256(text.encode()).hexdigest()[:12]] for name, text in vs]
                for root, vs in version_blocks(ctx.override_plan).items()
            },
            "git": {
                "commit": gitutil.head(root) if repo else None,
                "dirty": bool(patch) if repo else None,
                "patch": None,
                "patch_truncated": bool(patch and patch["truncated"]),
                "untracked": patch["untracked"] if patch else [],
                "modules": gitutil.submodules(root) if repo else [],
            },
            "software": self._software(),
            "input_manifest": _jsonable(ctx.input_manifest(ctx.config)) if ctx.input_manifest else None,
            "snakemake_log": [str(x) for x in (log if isinstance(log, (list, tuple)) else [log] if log else [])],
            "writers": [],
        }
        if patch and patch["text"]:
            pp = self.path.with_suffix(".patch")
            pp.write_text(patch["text"])
            self.record["git"]["patch"] = pp.name
        _write(self.path, self.record)
        self.close_interrupted()

    def _finish(self, outcome: str) -> None:
        if self.record is None or self.path is None:
            return
        end = _now()
        self.record["outcome"] = outcome
        self.record["end"] = _iso(end)
        self.record["writers"] = writers_since(
            self._workdir(), self.record["start_fs"], end=fs_now(self._workdir()), touch=self.record["mode"] == "touch"
        )
        _write(self.path, self.record)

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
