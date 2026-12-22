"""A small static reader of Snakefiles: never evaluates Python.

Shared by override handling (``use rule … as … with:`` lines, rule names, forbidden handler
directives, Python names) and the documentation generator (``#:`` comment blocks).
"""

from __future__ import annotations

import ast
import io
import re
import symtable
import tokenize
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

from .errors import SnakemoltError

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


@lru_cache(maxsize=None)
def defined_names(text: str, path: Path | str = "<string>") -> dict[str, set[str]]:
    """The global Python names a Snakefile defines, each with the statements that define it.

    Snakemake's own parser translates the file to Python, so every way to bind a name is seen,
    except ``import *``. Layout and comments do not matter when two definitions are compared.
    """
    from snakemake import parser

    source = SimpleNamespace(get_path_or_uri=lambda secret_free: str(path))
    workflow = SimpleNamespace(sourcecache=SimpleNamespace(open=lambda _source: io.StringIO(text)))
    try:
        code, _rule_count = parser.parse(source, workflow, {})
        statements = ast.parse(code).body
    except (SyntaxError, tokenize.TokenError) as e:
        raise SnakemoltError(f"Snakemake cannot parse {path}: {e}") from None
    definitions: dict[str, set[str]] = {}
    for statement in statements:
        if isinstance(statement, ast.Import):  # one definition per imported name
            parts = [ast.Import([alias]) for alias in statement.names]
        elif isinstance(statement, ast.ImportFrom):
            parts = [ast.ImportFrom(statement.module, [alias], statement.level) for alias in statement.names]
        else:
            parts = [statement]
        for definition in map(ast.unparse, parts):
            for symbol in symtable.symtable(definition, str(path), "exec").get_symbols():
                is_rule = symbol.get_name().startswith(("__rule_", "__userule_"))  # functions made by the parser
                if (symbol.is_assigned() or symbol.is_imported()) and not is_rule:
                    definitions.setdefault(symbol.get_name(), set()).add(definition)
    return definitions
