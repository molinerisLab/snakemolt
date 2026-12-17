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
        match = TAG_RE.match(line)
        if match:
            tags[match.group("tag")] = match.group("value").strip()
    return tags


def scan_text(text: str, path: Path | str = "<string>") -> ScanResult:
    scan_result = ScanResult(Path(path))
    block: list[str] = []
    in_triple: str | None = None
    for line_number, raw in enumerate(text.splitlines(), start=1):
        line = raw
        # skip the inside of triple-quoted strings (docstrings, multi-line shell commands)
        if in_triple:
            if in_triple in line:
                in_triple = None
            continue
        for quote_marker in ('"""', "'''"):
            if line.count(quote_marker) % 2 == 1:
                in_triple = quote_marker
        match = DOC_RE.match(line)
        if match:
            block.append(match.group("text"))
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            if not stripped:
                block = []
            continue
        match = USE_RULE_RE.match(line)
        if match:
            bases = [base_rule.strip() for base_rule in match.group("base").split(",")]
            if len(bases) > 1 and not match.group("module"):
                scan_result.errors.append(f"{path}:{line_number}: use one rule per 'use rule' statement")
            for base_rule in bases:
                scan_result.use_rules.append(
                    UseRule(
                        base_rule,
                        match.group("new"),
                        match.group("module"),
                        bool(match.group("with")),
                        line_number,
                        _doc_tags(block),
                    )
                )
            block = []
            continue
        match = RULE_RE.match(line)
        if match:
            scan_result.rules.append(
                RuleDef(match.group("name"), match.group("kind"), line_number, _doc_tags(block))
            )
            block = []
            continue
        match = HANDLER_RE.match(line)
        if match:
            scan_result.handlers.append((match.group("name"), line_number))
        block = []
    return scan_result


def scan_file(path: Path) -> ScanResult:
    return scan_text(Path(path).read_text(), path)
