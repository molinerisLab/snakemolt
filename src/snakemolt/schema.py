"""The project's configuration schema: composed from the project's and the modules' schemas.

Top-level ``properties`` of every schema are merged into one object schema with
``additionalProperties: false``, so a misspelled top-level key is rejected. (``allOf`` would not
work: ``additionalProperties`` does not see properties declared in ``allOf`` branches.)
Two schemas that define the same top-level key differently are an error.

Validation never injects defaults: defaults come only from ``config/defaults.yaml``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from . import yamlio
from .errors import SnakemoltError
from .project import Project
from .resolve import get_path, pointer

SNAKEMOLT_KEY_SCHEMA = {
    "type": "object",
    "description": "Settings read by Snakemolt itself.",
    "properties": {
        "targets": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Extra targets this analysis requests, besides the project's.",
        }
    },
    "additionalProperties": False,
}


def schema_files(project: Project) -> list[Path]:
    files = []
    if project.schema_file.is_file():
        files.append(project.schema_file)
    if project.modules_dir.is_dir():
        for d in sorted(p for p in project.modules_dir.iterdir() if p.is_dir()):
            for cand in ("config.schema.yaml", "config.schema.yml", "config.schema.json"):
                f = d / "workflow" / "schemas" / cand
                if f.is_file():
                    files.append(f)
                    break
    return files


def _load_schema(path: Path) -> dict:
    if path.suffix == ".json":
        import json

        try:
            return json.loads(path.read_text())
        except ValueError as e:
            raise SnakemoltError(f"Cannot parse {path}: {e}") from None
    return yamlio.load(path)


def compose(project: Project) -> dict:
    props: dict[str, Any] = {"snakemolt": SNAKEMOLT_KEY_SCHEMA}
    owner: dict[str, str] = {"snakemolt": "snakemolt"}
    defs: dict[str, dict[str, Any]] = {"$defs": {}, "definitions": {}}  # kept under their own key,
    defs_owner: dict[tuple[str, str], str] = {}  # so "#/definitions/x" refs still resolve
    required: set[str] = set()
    for path in schema_files(project):
        s = _load_schema(path)
        src = project.rel(path)
        for k, v in (s.get("properties") or {}).items():
            if k in props and props[k] != v:
                raise SnakemoltError(
                    f"Top-level config key {k!r} is defined differently in {owner[k]} and {src}."
                )
            props[k] = v
            owner[k] = src
        for key in defs:
            for k, v in (s.get(key) or {}).items():
                if k in defs[key] and defs[key][k] != v:
                    raise SnakemoltError(
                        f"Schema definition {k!r} differs between {defs_owner[key, k]} and {src}."
                    )
                defs[key][k] = v
                defs_owner[key, k] = src
        required.update(s.get("required") or [])
    schema: dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": props,
        "required": sorted(required),
        "additionalProperties": False,
    }
    for key, found in defs.items():
        if found:
            schema[key] = found
    return schema


def problems(config: dict, schema: dict, defaults: dict | None = None) -> list[str]:
    """Validation problems as one line each, e.g. ``missing /DGE/fdr (defaults.yaml: 0.05)``."""
    from jsonschema import Draft202012Validator

    out = []
    for err in Draft202012Validator(schema).iter_errors(config):
        path = tuple(err.absolute_path)
        if err.validator == "required" and isinstance(err.instance, dict):
            for key in err.validator_value:
                if key in err.instance:
                    continue
                p = path + (key,)
                hint = ""
                if defaults is not None:
                    sentinel = object()
                    d = get_path(defaults, p, sentinel)
                    if d is not sentinel:
                        hint = f" (defaults.yaml: {json.dumps(d, default=str)})"
                out.append(f"missing {pointer(p)}{hint}")
        elif err.validator == "additionalProperties" and isinstance(err.instance, dict):
            known = set((err.schema.get("properties") or {}).keys())
            patterns = [re.compile(p) for p in (err.schema.get("patternProperties") or {})]
            for key in err.instance:
                if key not in known and not any(p.search(key) for p in patterns):
                    out.append(f"unknown {pointer(path + (key,))}")
        else:
            out.append(f"invalid {pointer(path)}: {err.message}")
    return sorted(set(out))


def validate(config: dict, schema: dict, defaults: dict | None = None, what: str = "") -> None:
    found = problems(config, schema, defaults)
    if found:
        head = f"Configuration{' of ' + what if what else ''} does not match the schema:"
        raise SnakemoltError("\n".join([head, *("  " + p for p in found)]))
