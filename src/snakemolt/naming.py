"""Analysis names: working-directory name = config-file stem = rule-name suffix."""

from __future__ import annotations

import re

from .errors import SnakemoltError

NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*\Z")
RESERVED_NAMES = frozenset({"defaults", "lineage"})


def check_name(name: str, what: str = "analysis name") -> str:
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise SnakemoltError(
            f"Invalid {what} {name!r}: use letters, digits and '_', starting with a letter."
        )
    if name in RESERVED_NAMES:
        raise SnakemoltError(f"Invalid {what} {name!r}: it is reserved.")
    return name
