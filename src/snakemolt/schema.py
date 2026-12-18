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
        for module_dir in sorted(
            candidate_dir for candidate_dir in project.modules_dir.iterdir() if candidate_dir.is_dir()
        ):
            for cand in ("config.schema.yaml", "config.schema.yml", "config.schema.json"):
                schema_path = module_dir / "workflow" / "schemas" / cand
                if schema_path.is_file():
                    files.append(schema_path)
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


def _translate_dependencies(schema_node: Any, source_label: str) -> Any:
    """Translate Draft-7 ``dependencies`` keywords into Draft 2020-12 equivalents."""
    if not isinstance(schema_node, dict):
        return schema_node
    translated = dict(schema_node)
    if "dependencies" in translated:
        dependencies = translated.pop("dependencies")
        if not isinstance(dependencies, dict):
            raise SnakemoltError(f"{source_label}: 'dependencies' must be a mapping.")
        raw_dependent_required = translated.get("dependentRequired")
        if raw_dependent_required is not None and not isinstance(raw_dependent_required, dict):
            raise SnakemoltError(f"{source_label}: 'dependentRequired' must be a mapping.")
        raw_dependent_schemas = translated.get("dependentSchemas")
        if raw_dependent_schemas is not None and not isinstance(raw_dependent_schemas, dict):
            raise SnakemoltError(f"{source_label}: 'dependentSchemas' must be a mapping.")
        dependent_required = dict(raw_dependent_required) if raw_dependent_required is not None else {}
        dependent_schemas = dict(raw_dependent_schemas) if raw_dependent_schemas is not None else {}
        for key, dependency in dependencies.items():
            if isinstance(dependency, list):
                if not all(isinstance(item, str) for item in dependency):
                    raise SnakemoltError(
                        f"{source_label}: 'dependencies' entry for {key!r} must contain only property-name strings."
                    )
                existing = dependent_required.get(key, [])
                if not isinstance(existing, list) or not all(isinstance(item, str) for item in existing):
                    raise SnakemoltError(
                        f"{source_label}: 'dependentRequired' entry for {key!r} must be a list of property names."
                    )
                dependent_required[key] = list(dict.fromkeys([*existing, *dependency]))
            elif isinstance(dependency, (dict, bool)):
                if key in dependent_schemas:
                    dependent_schemas[key] = {"allOf": [dependent_schemas[key], dependency]}
                else:
                    dependent_schemas[key] = dependency
            else:
                raise SnakemoltError(
                    f"{source_label}: invalid 'dependencies' entry for {key!r} "
                    "(expected a list of property names or a schema)."
                )
        if dependent_required:
            translated["dependentRequired"] = dependent_required
        if dependent_schemas:
            translated["dependentSchemas"] = dependent_schemas
    for map_key in ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas"):
        if isinstance(translated.get(map_key), dict):
            translated[map_key] = {
                key: _translate_dependencies(dependency, source_label)
                for key, dependency in translated[map_key].items()
            }
    for sub_key in ("if", "then", "else", "not", "items", "additionalProperties", "propertyNames", "contains",
                    "unevaluatedProperties", "unevaluatedItems", "additionalItems", "contentSchema"):
        if isinstance(translated.get(sub_key), dict):
            translated[sub_key] = _translate_dependencies(translated[sub_key], source_label)
    for list_key in ("allOf", "anyOf", "oneOf", "prefixItems"):
        if isinstance(translated.get(list_key), list):
            translated[list_key] = [_translate_dependencies(item, source_label) for item in translated[list_key]]
    return translated


def compose(project: Project) -> dict:
    props: dict[str, Any] = {"snakemolt": SNAKEMOLT_KEY_SCHEMA}
    owner: dict[str, str] = {"snakemolt": "snakemolt"}
    pattern_props: dict[str, Any] = {}
    pattern_owner: dict[str, str] = {}
    definitions: dict[str, dict[str, Any]] = {"$defs": {}, "definitions": {}}  # kept under their own key,
    definition_owners: dict[tuple[str, str], str] = {}  # so "#/definitions/x" refs still resolve
    required: set[str] = set()
    constraints: list[dict[str, Any]] = []
    for path in schema_files(project):
        schema_source = project.rel(path)
        schema_fragment = _translate_dependencies(_load_schema(path), schema_source)
        unknown = sorted(set(schema_fragment) - _KNOWN_TOP_KEYS, key=str)
        if unknown:
            raise SnakemoltError(
                f"{schema_source}: unsupported top-level schema keyword(s): {', '.join(repr(key_name) for key_name in unknown)}."
            )
        if "type" in schema_fragment and schema_fragment["type"] != "object":
            raise SnakemoltError(
                f"{schema_source}: top-level schema 'type' must be 'object', not {schema_fragment['type']!r}."
            )
        if "additionalProperties" in schema_fragment and not isinstance(
            schema_fragment["additionalProperties"], bool
        ):
            raise SnakemoltError(
                f"{schema_source}: top-level 'additionalProperties' subschemas cannot be merged across schemas; "
                "use 'properties' or 'patternProperties' instead."
            )
        for section_key in ("properties", "patternProperties", "$defs", "definitions"):
            if section_key in schema_fragment:
                if not isinstance(schema_fragment[section_key], dict):
                    raise SnakemoltError(f"{schema_source}: {section_key!r} must be a mapping.")
                if not all(isinstance(key_name, str) for key_name in schema_fragment[section_key]):
                    raise SnakemoltError(f"{schema_source}: keys of {section_key!r} must be strings.")
        for key_name, property_schema in (schema_fragment.get("properties") or {}).items():
            if key_name in props and not yamlio.values_equal(props[key_name], property_schema):
                raise SnakemoltError(
                    f"Top-level config key {key_name!r} is defined differently in {owner[key_name]} and {schema_source}."
                )
            props[key_name] = property_schema
            owner[key_name] = schema_source
        for key_name, property_schema in (schema_fragment.get("patternProperties") or {}).items():
            if key_name in pattern_props and not yamlio.values_equal(pattern_props[key_name], property_schema):
                raise SnakemoltError(
                    f"Top-level patternProperty {key_name!r} is defined differently in {pattern_owner[key_name]} and {schema_source}."
                )
            pattern_props[key_name] = property_schema
            pattern_owner[key_name] = schema_source
        for key in definitions:
            for key_name, property_schema in (schema_fragment.get(key) or {}).items():
                if key_name in definitions[key] and not yamlio.values_equal(
                    definitions[key][key_name], property_schema
                ):
                    raise SnakemoltError(
                        f"Schema definition {key_name!r} differs between {definition_owners[key, key_name]} and {schema_source}."
                    )
                definitions[key][key_name] = property_schema
                definition_owners[key, key_name] = schema_source
        if "required" in schema_fragment:
            required_keys = schema_fragment["required"]
            if not isinstance(required_keys, list) or not all(
                isinstance(required_key, str) for required_key in required_keys
            ):
                raise SnakemoltError(f"{schema_source}: 'required' must be a list of property names.")
            required.update(required_keys)
        branch = {
            key_name: schema_fragment[key_name]
            for key_name in _CONSTRAINT_KEYS
            if key_name in schema_fragment
        }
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
    for key, found in definitions.items():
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

    messages = []
    try:
        validation_errors = list(Draft202012Validator(schema).iter_errors(config))
    except Unresolvable as e:
        cause = getattr(e, "cause", e)
        detail = str(cause).split(" does not exist within ", 1)[0]
        raise SnakemoltError(f"Configuration schema has an unresolved $ref: {detail}") from None
    for err in validation_errors:
        path = tuple(err.absolute_path)
        if err.validator == "required" and isinstance(err.instance, dict):
            for key in err.validator_value:
                if key in err.instance:
                    continue
                key_path = path + (key,)
                hint = ""
                if defaults is not None:
                    sentinel = object()
                    default_value = get_path(defaults, key_path, sentinel)
                    if default_value is not sentinel:
                        hint = f" (defaults.yaml: {json.dumps(default_value, default=str)})"
                messages.append(f"missing {pointer(key_path)}{hint}")
        elif err.validator == "additionalProperties" and isinstance(err.instance, dict):
            known = set((err.schema.get("properties") or {}).keys())
            patterns = [re.compile(key_path) for key_path in (err.schema.get("patternProperties") or {})]
            for key in err.instance:
                if key not in known and not any(key_path.search(key) for key_path in patterns):
                    messages.append(f"unknown {pointer(path + (key,))}")
        else:
            messages.append(f"invalid {pointer(path)}: {err.message}")
    return sorted(set(messages))


def validate(config: dict, schema: dict, defaults: dict | None = None, what: str = "") -> None:
    found = problems(config, schema, defaults)
    if found:
        head = f"Configuration{' of ' + what if what else ''} does not match the schema:"
        raise SnakemoltError("\n".join([head, *("  " + problem for problem in found)]))
