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
import json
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
        for key, config_value in data.items():
            if not isinstance(key, str):
                where = f" at {pointer(path)}" if path else ""
                hint = str(key).lower() if isinstance(key, bool) else str(key)
                raise SnakemoltError(
                    f"{source}{where}: mapping key {key!r} must be a string, not {type(key).__name__} "
                    f"(quote it, e.g. {hint!r})."
                )
            validate_config_values(config_value, source, path + (key,))
    elif isinstance(data, list):
        for item_index, item in enumerate(data):
            validate_config_values(item, source, path + (item_index,))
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
        frozen_from = raw.pop("frozen_from")
        if frozen_from is not None:
            check_name(frozen_from, f"frozen_from of {name}")
        return AnalysisFile(name, raw, frozen=True, frozen_from=frozen_from)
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
            analysis_file = loader(project, current)
        except SnakemoltError:
            if current == name or project.exists(current):
                raise
            raise SnakemoltError(
                f"Analysis {seen[-2]!r} names parent {current!r}, which does not exist."
            ) from None
        files.append(analysis_file)
        if analysis_file.frozen or analysis_file.parent is None:
            break
        current = analysis_file.parent
    files.reverse()
    return files


# --- merging ---------------------------------------------------------------------------


def deep_merge(base: dict, over: dict) -> dict:
    """Return a new dict: maps merge recursively, anything else replaces."""
    merged_config = copy.deepcopy(base)
    _merge(merged_config, over, None, None, ())
    return merged_config


def _label_leaves(value: Any, origins: dict, label: str, path: Path_) -> None:
    if isinstance(value, dict) and value:
        for key, config_value in value.items():
            _label_leaves(config_value, origins, label, path + (key,))
    else:
        origins[path] = label


def _remove_descendant_origins(origins: dict, path: Path_) -> None:
    prefix_length = len(path)
    for origin_path in [origin_path for origin_path in origins if origin_path[:prefix_length] == path]:
        del origins[origin_path]


def _merge(base: dict, over: dict, origins: dict | None, label: str | None, path: Path_) -> None:
    for key, config_value in over.items():
        key_path = path + (key,)
        if isinstance(config_value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], config_value, origins, label, key_path)
            if origins is not None and not config_value and not base[key]:
                origins[key_path] = label
        else:
            base[key] = copy.deepcopy(config_value)
            if origins is not None:
                _remove_descendant_origins(origins, key_path)
                _label_leaves(base[key], origins, label, key_path)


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
    for analysis_file in files:
        label = f"frozen:{analysis_file.name}" if analysis_file.frozen else f"analysis:{analysis_file.name}"
        _merge(config, analysis_file.data, origins, label, ())
    if cli:
        validate_config_values(cli, "--config/--configfile")
        _merge(config, cli, origins, "cli", ())
    requested_analysis_file = files[-1]
    return Resolved(
        name=name,
        config=config,
        origins=origins,
        chain=[analysis_file.name for analysis_file in files],
        base=base,
        frozen=requested_analysis_file.frozen,
        parent=requested_analysis_file.parent,
        frozen_from=requested_analysis_file.frozen_from,
        cli=copy.deepcopy(cli or {}),
    )


def get_path(data: dict, path: Path_, default: Any = None) -> Any:
    current_value: Any = data
    for key in path:
        if not isinstance(current_value, dict) or key not in current_value:
            return default
        current_value = current_value[key]
    return current_value


def pointer(path: Path_) -> str:
    return "/" + "/".join(str(key).replace("~", "~0").replace("/", "~1") for key in path)


MISSING = object()  # a config key that is not set, distinct from a YAML null


def format_config_value(value: Any) -> str:
    """Show a config value in messages: JSON, or ``(unset)`` for :data:`MISSING`."""
    return "(unset)" if value is MISSING else json.dumps(value, default=str)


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
    for segment in raw[1:].split("/"):
        position = 0
        decoded: list[str] = []
        while position < len(segment):
            character = segment[position]
            if character == "~":
                if position + 1 >= len(segment) or segment[position + 1] not in ("0", "1"):
                    raise SnakemoltError(
                        f"Invalid config pointer {raw!r}: malformed escape in segment {segment!r} "
                        "(only '~0' and '~1' are valid)."
                    )
                decoded.append("~" if segment[position + 1] == "0" else "/")
                position += 2
            else:
                decoded.append(character)
                position += 1
        parts.append("".join(decoded))
    if parts[0] in RESERVED_KEYS:
        raise SnakemoltError(
            f"Invalid config pointer {raw!r}: {parts[0]!r} is a reserved key and cannot be promoted."
        )
    return tuple(parts)
