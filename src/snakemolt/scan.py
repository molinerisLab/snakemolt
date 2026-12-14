"""A small static reader of Snakefiles: never evaluates Python.

Shared by override handling (``use rule … as … with:`` lines, rule names, forbidden handler
directives) and the documentation generator (``#:`` comment blocks).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

USE_RULE_RE = re.compile(
    r"^(?P<indent>\s*)use\s+rule\s+(?P<base>[^\s]+(?:\s*,\s*[^\s]+)*)\s+"
    r"(?:from\s+(?P<module>\w+)\s+)?(?:as\s+(?P<new>[\w*]+))?\s*(?P<with>with\s*:)?"
)
RULE_RE = re.compile(r"^(?P<indent>\s*)(?P<kind>rule|checkpoint)\s+(?P<name>\w+)\s*:")
HANDLER_RE = re.compile(r"^\s*(?P<name>onstart|onsuccess|onerror)\s*:")
DOC_RE = re.compile(r"^\s*#:(?P<text>.*)$")
TAG_RE = re.compile(r"^\s*@(?P<tag>[\w-]+)\s*:\s*(?P<value>.*)$")


@dataclass
class UseRule:
    base: str
    new: str | None
    module: str | None
    with_: bool
    line: int
    doc: dict = field(default_factory=dict)  # @tags of the #: block right above


@dataclass
class RuleDef:
    name: str
    kind: str
    line: int
    doc: dict = field(default_factory=dict)


@dataclass
class ScanResult:
    path: Path
    use_rules: list[UseRule] = field(default_factory=list)
    rules: list[RuleDef] = field(default_factory=list)
    handlers: list[tuple[str, int]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _doc_tags(block: list[str]) -> dict:
    tags = {}
    for line in block:
        m = TAG_RE.match(line)
        if m:
            tags[m.group("tag")] = m.group("value").strip()
    return tags


def scan_text(text: str, path: Path | str = "<string>") -> ScanResult:
    res = ScanResult(Path(path))
    block: list[str] = []
    in_triple: str | None = None
    for i, raw in enumerate(text.splitlines(), start=1):
        line = raw
        # skip the inside of triple-quoted strings (docstrings, multi-line shell commands)
        if in_triple:
            if in_triple in line:
                in_triple = None
            continue
        for q in ('"""', "'''"):
            if line.count(q) % 2 == 1:
                in_triple = q
        m = DOC_RE.match(line)
        if m:
            block.append(m.group("text"))
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            if not stripped:
                block = []
            continue
        m = USE_RULE_RE.match(line)
        if m:
            bases = [b.strip() for b in m.group("base").split(",")]
            if len(bases) > 1 and not m.group("module"):
                res.errors.append(f"{path}:{i}: use one rule per 'use rule' statement")
            for b in bases:
                res.use_rules.append(
                    UseRule(b, m.group("new"), m.group("module"), bool(m.group("with")), i, _doc_tags(block))
                )
            block = []
            continue
        m = RULE_RE.match(line)
        if m:
            res.rules.append(RuleDef(m.group("name"), m.group("kind"), i, _doc_tags(block)))
            block = []
            continue
        m = HANDLER_RE.match(line)
        if m:
            res.handlers.append((m.group("name"), i))
        block = []
    return res


def scan_file(path: Path) -> ScanResult:
    return scan_text(Path(path).read_text(), path)
