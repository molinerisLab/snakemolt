"""YAML input/output.

Values are read with PyYAML's safe loader, the same YAML 1.1 semantics Snakemake applies to
config files. Files that analysts edit are rewritten with ruamel.yaml so that comments survive;
every rewrite is checked by reading it back, and falls back to a plain dump if the check fails.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import yaml

from .errors import SnakemoltError


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate explicit mapping keys at every depth."""

    def __init__(self, stream):
        super().__init__(stream)
        self._validated_mappings: set[int] = set()


def _check_unique_mapping_node(loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False) -> None:
    # Validate each MappingNode at most once (before PyYAML's flatten_mapping mutates node.value
    # in place), so valid chained merges like `base -> tuned -> stats` are not re-checked after
    # flattening while genuine duplicates inside inline or anchored merge sources are still caught.
    if id(node) in loader._validated_mappings:
        return
    loader._validated_mappings.add(id(node))
    seen: dict[Any, int] = {}
    for key_node, value_node in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            if isinstance(value_node, yaml.MappingNode):
                _check_unique_mapping_node(loader, value_node, deep=deep)
            elif isinstance(value_node, yaml.SequenceNode):
                for merged_node in value_node.value:
                    if isinstance(merged_node, yaml.MappingNode):
                        _check_unique_mapping_node(loader, merged_node, deep=deep)
            continue
        key = loader.construct_object(key_node, deep=deep)
        try:
            existing = seen.get(key)
        except TypeError:
            continue  # unhashable key: let PyYAML's constructor report its standard error
        line = key_node.start_mark.line + 1
        if existing is not None:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"duplicate key {key!r} (first seen on line {existing})",
                key_node.start_mark,
            )
        seen[key] = line


def _construct_unique_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False):
    _check_unique_mapping_node(loader, node, deep=deep)
    return loader.construct_mapping(node, deep=deep)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def values_equal(left: Any, right: Any) -> bool:
    """Keep scalar types distinct, including booleans, integers and floats."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        if len(left) != len(right):
            return False
        left_by_typed_key = {(type(key), key): value for key, value in left.items()}
        right_by_typed_key = {(type(key), key): value for key, value in right.items()}
        return left_by_typed_key.keys() == right_by_typed_key.keys() and all(
            values_equal(left_by_typed_key[key], right_by_typed_key[key]) for key in left_by_typed_key
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            values_equal(left_item, right_item) for left_item, right_item in zip(left, right)
        )
    if isinstance(left, tuple) and isinstance(right, tuple):
        return len(left) == len(right) and all(
            values_equal(left_item, right_item) for left_item, right_item in zip(left, right)
        )
    return left == right


def loads(text: str, source: str = "<string>") -> dict:
    try:
        data = yaml.load(text, Loader=_UniqueKeyLoader)
    except yaml.YAMLError as e:
        raise SnakemoltError(f"Cannot parse YAML in {source}: {e}") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise SnakemoltError(f"{source} must contain a YAML mapping at the top level.")
    return data


def load(path: Path | str) -> dict:
    path = Path(path)
    try:
        text = path.read_text()
    except FileNotFoundError:
        raise SnakemoltError(f"File not found: {path}") from None
    return loads(text, str(path))


def dumps(data: Any) -> str:
    return yaml.safe_dump(data, sort_keys=False, default_flow_style=False, allow_unicode=True)


def _sync(node, new_value):
    """Make ruamel node ``node`` hold the data ``new_value``, keeping comments of surviving keys."""
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    if isinstance(new_value, dict) and isinstance(node, CommentedMap):
        new_tags = {(type(key) is bool, key) for key in new_value}
        for key in [key for key in node if (type(key) is bool, key) not in new_tags]:
            del node[key]
        existing = {(type(key) is bool, key): key for key in node}
        for key, value in new_value.items():
            tag = (type(key) is bool, key)
            if tag in existing:
                node[existing[tag]] = _sync(node[existing[tag]], value)
            else:
                node[key] = value
        return node
    if isinstance(new_value, list) and isinstance(node, CommentedSeq) and len(new_value) == len(node):
        for index, value in enumerate(new_value):
            node[index] = _sync(node[index], value)
        return node
    return new_value


def render_preserving(old_text: str, new_data: dict) -> str:
    """Return YAML text for ``new_data``, keeping the comments of ``old_text`` where possible."""
    try:
        from ruamel.yaml import YAML

        round_trip_yaml = YAML()
        round_trip_yaml.preserve_quotes = True
        round_trip_yaml.width = 4096
        node = round_trip_yaml.load(old_text) if old_text.strip() else None
        if (
            node is None
            and old_text.strip()
            and all(not line.strip() or line.lstrip().startswith("#") for line in old_text.splitlines())
        ):  # comments only: keep them above the data
            return old_text.rstrip("\n") + "\n" + (dumps(new_data) if new_data else "")
        if node is None or not hasattr(node, "items"):
            return dumps(new_data)
        node = _sync(node, new_data)
        buffer = io.StringIO()
        round_trip_yaml.dump(node, buffer)
        text = buffer.getvalue()
        if values_equal(loads(text), new_data):
            return text
    except Exception:  # any ruamel problem: fall back to a plain dump
        pass
    return dumps(new_data)
