"""Tracked lineage files: ``config/lineage/<A>.yaml``.

They hold the derivation baseline (the parent's effective configuration and the Git blobs of the
override files in its chain, when the child was derived) and the freeze/promote events. The
current parent lives in ``config/<A>.yaml`` (``parent:``); ``check`` verifies the two agree.
"""

from __future__ import annotations

import datetime as dt

from . import __version__, gitutil, overrides, yamlio
from .project import Project
from .resolve import Resolved

SCHEMA_VERSION = 1


def today() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def load(project: Project, name: str) -> dict | None:
    f = project.lineage_file(name)
    return yamlio.load(f) if f.is_file() else None


def empty(name: str) -> dict:
    return {"schema_version": SCHEMA_VERSION, "analysis": name, "derived": None, "events": []}


def _content_blob(root, f):
    """Git blob id of ``f``'s actual content (following file and directory symlinks in POSIX order)."""
    if gitutil.is_repo(root):
        top = gitutil.toplevel(root)
        _entries, final, err = gitutil.resolve_chain(top, f)
        if err is None and final is not None and gitutil.in_tree(top, final):
            owner = gitutil.owning_repo(top, final)
            return gitutil.blob_id(owner, final)
        return None
    return gitutil.blob_id(root, f)


def baseline(project: Project, parent: Resolved) -> dict:
    files = overrides.chain_files(project, parent)
    root = project.root
    return {
        "config": parent.config,
        "chain": parent.chain,
        "overrides": {
            project.rel(f): _content_blob(root, f) for _, f in files
        },
    }


def derived(project: Project, parent: Resolved, reuse: dict | None = None) -> dict:
    return {
        "parent": parent.name,
        "date": today(),
        "project_commit": gitutil.head(project.root),
        "snakemolt_version": __version__,
        "baseline": baseline(project, parent),
        "reuse": reuse,
    }


def event(project: Project, kind: str, **fields) -> dict:
    return {"type": kind, "date": today(), "commit": gitutil.head(project.root), **fields}


def dumps(data: dict) -> str:
    return "# Written by snakemolt: derivation baseline and lifecycle events. Do not edit.\n" + yamlio.dumps(data)
