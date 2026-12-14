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


def loads(text: str, source: str = "<string>") -> dict:
    try:
        data = yaml.safe_load(text)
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


def _sync(node, new):
    """Make ruamel node ``node`` hold the data ``new``, keeping comments of surviving keys."""
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    if isinstance(new, dict) and isinstance(node, CommentedMap):
        for k in [k for k in node if k not in new]:
            del node[k]
        for k, v in new.items():
            if k in node:
                node[k] = _sync(node[k], v)
            else:
                node[k] = v
        return node
    if isinstance(new, list) and isinstance(node, CommentedSeq) and len(new) == len(node):
        for i, v in enumerate(new):
            node[i] = _sync(node[i], v)
        return node
    return new


def render_preserving(old_text: str, new_data: dict) -> str:
    """Return YAML text for ``new_data``, keeping the comments of ``old_text`` where possible."""
    try:
        from ruamel.yaml import YAML

        rt = YAML()
        rt.preserve_quotes = True
        rt.width = 4096
        node = rt.load(old_text) if old_text.strip() else None
        if node is None and old_text.strip() and all(
            not l.strip() or l.lstrip().startswith("#") for l in old_text.splitlines()
        ):  # comments only: keep them above the data
            return old_text.rstrip("\n") + "\n" + (dumps(new_data) if new_data else "")
        if node is None or not hasattr(node, "items"):
            return dumps(new_data)
        node = _sync(node, new_data)
        buf = io.StringIO()
        rt.dump(node, buf)
        text = buf.getvalue()
        if loads(text) == new_data:
            return text
    except Exception:  # any ruamel problem: fall back to a plain dump
        pass
    return dumps(new_data)
