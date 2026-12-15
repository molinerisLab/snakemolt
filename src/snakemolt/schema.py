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
        try:
            data = json.loads(path.read_text())
        except ValueError as e:
            raise SnakemoltError(f"Cannot parse {path}: {e}") from None
        if not isinstance(data, dict):
            raise SnakemoltError(f"{path} must contain a JSON object at the top level.")
        return data
    return yamlio.load(path)


_META_KEYS = frozenset({
    "$schema", "$id", "$comment", "title", "description", "examples", "default",
    "readOnly", "writeOnly", "deprecated",
})
_MERGED_KEYS = frozenset({
    "type", "properties", "required", "$defs", "definitions", "patternProperties", "additionalProperties",
})
_CONSTRAINT_KEYS = frozenset({
    "if", "then", "else", "allOf", "anyOf", "oneOf", "not",
    "dependentRequired", "dependentSchemas", "dependencies",
})
_KNOWN_TOP_KEYS = _META_KEYS | _MERGED_KEYS | _CONSTRAINT_KEYS


def _translate_dependencies(obj: Any, src: str) -> Any:
    """Translate Draft-7 ``dependencies`` keywords into Draft 2020-12 equivalents."""
    if not isinstance(obj, dict):
        return obj
    out = dict(obj)
    if "dependencies" in out:
        deps = out.pop("dependencies")
        if not isinstance(deps, dict):
            raise SnakemoltError(f"{src}: 'dependencies' must be a mapping.")
        raw_req = out.get("dependentRequired")
        if raw_req is not None and not isinstance(raw_req, dict):
            raise SnakemoltError(f"{src}: 'dependentRequired' must be a mapping.")
        raw_sch = out.get("dependentSchemas")
        if raw_sch is not None and not isinstance(raw_sch, dict):
            raise SnakemoltError(f"{src}: 'dependentSchemas' must be a mapping.")
        dep_req = dict(raw_req) if raw_req is not None else {}
        dep_sch = dict(raw_sch) if raw_sch is not None else {}
        for k, v in deps.items():
            if isinstance(v, list):
                if not all(isinstance(item, str) for item in v):
                    raise SnakemoltError(
                        f"{src}: 'dependencies' entry for {k!r} must contain only property-name strings."
                    )
                prev = dep_req.get(k, [])
                if not isinstance(prev, list) or not all(isinstance(item, str) for item in prev):
                    raise SnakemoltError(
                        f"{src}: 'dependentRequired' entry for {k!r} must be a list of property names."
                    )
                dep_req[k] = list(dict.fromkeys([*prev, *v]))
            elif isinstance(v, (dict, bool)):
                if k in dep_sch:
                    dep_sch[k] = {"allOf": [dep_sch[k], v]}
                else:
                    dep_sch[k] = v
            else:
                raise SnakemoltError(
                    f"{src}: invalid 'dependencies' entry for {k!r} "
                    "(expected a list of property names or a schema)."
                )
        if dep_req:
            out["dependentRequired"] = dep_req
        if dep_sch:
            out["dependentSchemas"] = dep_sch
    for map_key in ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas"):
        if isinstance(out.get(map_key), dict):
            out[map_key] = {k: _translate_dependencies(v, src) for k, v in out[map_key].items()}
    for sub_key in ("if", "then", "else", "not", "items", "additionalProperties", "propertyNames", "contains",
                    "unevaluatedProperties", "unevaluatedItems", "additionalItems", "contentSchema"):
        if isinstance(out.get(sub_key), dict):
            out[sub_key] = _translate_dependencies(out[sub_key], src)
    for list_key in ("allOf", "anyOf", "oneOf", "prefixItems"):
        if isinstance(out.get(list_key), list):
            out[list_key] = [_translate_dependencies(item, src) for item in out[list_key]]
    return out


def compose(project: Project) -> dict:
    props: dict[str, Any] = {"snakemolt": SNAKEMOLT_KEY_SCHEMA}
    owner: dict[str, str] = {"snakemolt": "snakemolt"}
    pattern_props: dict[str, Any] = {}
    pattern_owner: dict[str, str] = {}
    defs: dict[str, dict[str, Any]] = {"$defs": {}, "definitions": {}}  # kept under their own key,
    defs_owner: dict[tuple[str, str], str] = {}  # so "#/definitions/x" refs still resolve
    required: set[str] = set()
    constraints: list[dict[str, Any]] = []
    for path in schema_files(project):
        src = project.rel(path)
        s = _translate_dependencies(_load_schema(path), src)
        unknown = sorted(set(s) - _KNOWN_TOP_KEYS, key=str)
        if unknown:
            raise SnakemoltError(
                f"{src}: unsupported top-level schema keyword(s): {', '.join(repr(k) for k in unknown)}."
            )
        if "type" in s and s["type"] != "object":
            raise SnakemoltError(f"{src}: top-level schema 'type' must be 'object', not {s['type']!r}.")
        if "additionalProperties" in s and not isinstance(s["additionalProperties"], bool):
            raise SnakemoltError(
                f"{src}: top-level 'additionalProperties' subschemas cannot be merged across schemas; "
                "use 'properties' or 'patternProperties' instead."
            )
        for section_key in ("properties", "patternProperties", "$defs", "definitions"):
            if section_key in s:
                if not isinstance(s[section_key], dict):
                    raise SnakemoltError(f"{src}: {section_key!r} must be a mapping.")
                if not all(isinstance(k, str) for k in s[section_key]):
                    raise SnakemoltError(f"{src}: keys of {section_key!r} must be strings.")
        for k, v in (s.get("properties") or {}).items():
            if k in props and not yamlio.values_equal(props[k], v):
                raise SnakemoltError(
                    f"Top-level config key {k!r} is defined differently in {owner[k]} and {src}."
                )
            props[k] = v
            owner[k] = src
        for k, v in (s.get("patternProperties") or {}).items():
            if k in pattern_props and not yamlio.values_equal(pattern_props[k], v):
                raise SnakemoltError(
                    f"Top-level patternProperty {k!r} is defined differently in {pattern_owner[k]} and {src}."
                )
            pattern_props[k] = v
            pattern_owner[k] = src
        for key in defs:
            for k, v in (s.get(key) or {}).items():
                if k in defs[key] and not yamlio.values_equal(defs[key][k], v):
                    raise SnakemoltError(
                        f"Schema definition {k!r} differs between {defs_owner[key, k]} and {src}."
                    )
                defs[key][k] = v
                defs_owner[key, k] = src
        if "required" in s:
            req = s["required"]
            if not isinstance(req, list) or not all(isinstance(x, str) for x in req):
                raise SnakemoltError(f"{src}: 'required' must be a list of property names.")
            required.update(req)
        branch = {k: s[k] for k in _CONSTRAINT_KEYS if k in s}
        if branch:
            constraints.append(branch)
    schema: dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": props,
        "required": sorted(required),
        "additionalProperties": False,
    }
    if pattern_props:
        schema["patternProperties"] = pattern_props
    if constraints:
        schema["allOf"] = constraints
    for key, found in defs.items():
        if found:
            schema[key] = found
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError

    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as e:
        raise SnakemoltError(f"Composed configuration schema is invalid: {e.message}") from None
    return schema


def problems(config: dict, schema: dict, defaults: dict | None = None) -> list[str]:
    """Validation problems as one line each, e.g. ``missing /DGE/fdr (defaults.yaml: 0.05)``."""
    from jsonschema import Draft202012Validator
    from referencing.exceptions import Unresolvable

    out = []
    try:
        errs = list(Draft202012Validator(schema).iter_errors(config))
    except Unresolvable as e:
        cause = getattr(e, "cause", e)
        detail = str(cause).split(" does not exist within ", 1)[0]
        raise SnakemoltError(f"Configuration schema has an unresolved $ref: {detail}") from None
    for err in errs:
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
