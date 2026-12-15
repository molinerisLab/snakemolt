"""Configuration resolution, shared by the workflow layer and the CLI.

resolve(A):
    f = config/A.yaml
    if "frozen_from" in f: base = {}                 # snapshot: no parent, no defaults
    elif "parent" in f:    base = resolve(parent)    # a frozen parent yields its snapshot
    else:                  base = config/defaults.yaml
    return deep_merge(base, f minus reserved keys)

Maps merge recursively, everything else (lists included) is replaced whole, an omitted key
inherits. There is no deletion. Cycles and missing parents are errors.
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from typing import Any

from . import yamlio
from .errors import SnakemoltError
from .naming import check_name
from .project import Project

RESERVED_KEYS = ("parent", "frozen_from")

Path_ = tuple  # a key path inside the configuration


@dataclass
class AnalysisFile:
    name: str
    data: dict  # settings, reserved keys removed
    parent: str | None = None
    frozen: bool = False
    frozen_from: str | None = None

    @property
    def state(self) -> str:
        return "frozen" if self.frozen else "live"

    @property
    def is_root(self) -> bool:
        return not self.frozen and self.parent is None


def validate_config_values(data: Any, source: str, path: Path_ = ()) -> None:
    """Require values that round-trip through the JSON run record without coercion."""
    if isinstance(data, dict):
        for k, v in data.items():
            if not isinstance(k, str):
                where = f" at {pointer(path)}" if path else ""
                hint = str(k).lower() if isinstance(k, bool) else str(k)
                raise SnakemoltError(
                    f"{source}{where}: mapping key {k!r} must be a string, not {type(k).__name__} "
                    f"(quote it, e.g. {hint!r})."
                )
            validate_config_values(v, source, path + (k,))
    elif isinstance(data, list):
        for i, item in enumerate(data):
            validate_config_values(item, source, path + (i,))
    elif data is not None and (not isinstance(data, (str, bool, int, float))
                               or isinstance(data, float) and not math.isfinite(data)):
        raise SnakemoltError(
            f"{source} at {pointer(path)}: unsupported configuration value {data!r} "
            f"({type(data).__name__}). Use a JSON value or quote the YAML value to keep it as text."
        )


def parse_analysis(name: str, raw: dict, source: str = "") -> AnalysisFile:
    raw = dict(raw)
    source = source or f"config/{name}.yaml"
    validate_config_values(raw, source)
    if "parent" in raw and "frozen_from" in raw:
        raise SnakemoltError(f"{source} sets both 'parent' and 'frozen_from'; keep one.")
    if "parent" in raw:
        parent = raw.pop("parent")
        if parent is None:
            raise SnakemoltError(f"{source}: 'parent' must name an analysis.")
        check_name(parent, f"parent of {name}")
        return AnalysisFile(name, raw, parent=parent)
    if "frozen_from" in raw:
        ff = raw.pop("frozen_from")
        if ff is not None:
            check_name(ff, f"frozen_from of {name}")
        return AnalysisFile(name, raw, frozen=True, frozen_from=ff)
    return AnalysisFile(name, raw)


def read_analysis(project: Project, name: str) -> AnalysisFile:
    check_name(name)
    path = project.analysis_file(name)
    if not project.exists(name):
        raise SnakemoltError(f"Analysis {name!r} does not exist (no {project.rel(path)}).")
    return parse_analysis(name, yamlio.load(path), project.rel(path))


def chain(project: Project, name: str, loader=None) -> list[AnalysisFile]:
    """The analyses whose files make up ``name``'s configuration, base first.

    The chain stops at the first frozen analysis (whose snapshot is the base) or at a live root
    (whose base is ``config/defaults.yaml``). ``loader(project, name)`` replaces
    :func:`read_analysis`, e.g. to see the result of a change before it is written.
    """
    loader = loader or read_analysis
    files: list[AnalysisFile] = []
    seen: list[str] = []
    current = name
    while True:
        if current in seen:
            cycle = " -> ".join([*seen, current])
            raise SnakemoltError(f"Cycle in analysis parents: {cycle}")
        seen.append(current)
        try:
            f = loader(project, current)
        except SnakemoltError:
            if current == name or project.exists(current):
                raise
            raise SnakemoltError(
                f"Analysis {seen[-2]!r} names parent {current!r}, which does not exist."
            ) from None
        files.append(f)
        if f.frozen or f.parent is None:
            break
        current = f.parent
    files.reverse()
    return files


# --- merging ---------------------------------------------------------------------------


def deep_merge(base: dict, over: dict) -> dict:
    """Return a new dict: maps merge recursively, anything else replaces."""
    out = copy.deepcopy(base)
    _merge(out, over, None, None, ())
    return out


def _label_leaves(value: Any, origins: dict, label: str, path: Path_) -> None:
    if isinstance(value, dict) and value:
        for k, v in value.items():
            _label_leaves(v, origins, label, path + (k,))
    else:
        origins[path] = label


def _drop_under(origins: dict, path: Path_) -> None:
    n = len(path)
    for p in [p for p in origins if p[:n] == path]:
        del origins[p]


def _merge(base: dict, over: dict, origins: dict | None, label: str | None, path: Path_) -> None:
    for k, v in over.items():
        p = path + (k,)
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v, origins, label, p)
            if origins is not None and not v and not base[k]:
                origins[p] = label
        else:
            base[k] = copy.deepcopy(v)
            if origins is not None:
                _drop_under(origins, p)
                _label_leaves(base[k], origins, label, p)


@dataclass
class Resolved:
    name: str
    config: dict
    origins: dict = field(default_factory=dict)  # key path -> source label
    chain: list[str] = field(default_factory=list)  # base first
    base: str = "defaults"  # "defaults" or "frozen:<name>"
    frozen: bool = False
    parent: str | None = None
    frozen_from: str | None = None
    cli: dict = field(default_factory=dict)

    @property
    def divergent(self) -> bool:
        return bool(self.cli)


def resolve(project: Project, name: str, cli: dict | None = None, loader=None,
            defaults_loader=None) -> Resolved:
    files = chain(project, name, loader)
    config: dict = {}
    origins: dict = {}
    first = files[0]
    if first.frozen:
        base = f"frozen:{first.name}"
    else:
        base = "defaults"
        defaults = defaults_loader(project) if defaults_loader is not None else yamlio.load(project.defaults_file)
        validate_config_values(defaults, project.rel(project.defaults_file))
        _merge(config, defaults, origins, "defaults", ())
    for f in files:
        label = f"frozen:{f.name}" if f.frozen else f"analysis:{f.name}"
        _merge(config, f.data, origins, label, ())
    if cli:
        validate_config_values(cli, "--config/--configfile")
        _merge(config, cli, origins, "cli", ())
    own = files[-1]
    return Resolved(
        name=name,
        config=config,
        origins=origins,
        chain=[f.name for f in files],
        base=base,
        frozen=own.frozen,
        parent=own.parent,
        frozen_from=own.frozen_from,
        cli=copy.deepcopy(cli or {}),
    )


def get_path(data: dict, path: Path_, default: Any = None) -> Any:
    cur: Any = data
    for k in path:
        if not isinstance(cur, dict) or k not in cur:
            return default
        cur = cur[k]
    return cur


def pointer(path: Path_) -> str:
    return "/" + "/".join(str(k).replace("~", "~0").replace("/", "~1") for k in path)


def parse_pointer(raw: str) -> tuple[str, ...]:
    """Parse an RFC 6901 JSON Pointer (exact inverse of :func:`pointer`).

    Rejects empty strings, the document root (``"/"``), missing leading slashes,
    malformed ``~`` escapes, and reserved top-level keys (``parent``, ``frozen_from``).
    """
    if not isinstance(raw, str) or not raw:
        raise SnakemoltError("Invalid config pointer '': must be a non-empty JSON Pointer starting with '/'.")
    if not raw.startswith("/"):
        raise SnakemoltError(f"Invalid config pointer {raw!r}: must start with '/'.")
    if raw == "/":
        raise SnakemoltError("Invalid config pointer '/': cannot select the document root.")
    parts: list[str] = []
    for seg in raw[1:].split("/"):
        i = 0
        decoded: list[str] = []
        while i < len(seg):
            ch = seg[i]
            if ch == "~":
                if i + 1 >= len(seg) or seg[i + 1] not in ("0", "1"):
                    raise SnakemoltError(
                        f"Invalid config pointer {raw!r}: malformed escape in segment {seg!r} "
                        "(only '~0' and '~1' are valid)."
                    )
                decoded.append("~" if seg[i + 1] == "0" else "/")
                i += 2
            else:
                decoded.append(ch)
                i += 1
        parts.append("".join(decoded))
    if parts[0] in RESERVED_KEYS:
        raise SnakemoltError(
            f"Invalid config pointer {raw!r}: {parts[0]!r} is a reserved key and cannot be promoted."
        )
    return tuple(parts)
