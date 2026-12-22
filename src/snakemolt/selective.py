"""Selective promotion: move chosen config keys, rules, or private scripts to a strict live ancestor.

Unlike full promotion (``snakemolt promote C``), selective promotion:
- targets ``--to ANCESTOR`` (default: the immediate parent) along verified live lineage edges;
- keeps the source live with its original parent;
- removes only the transferred local entries from the source so future ancestor edits reach it;
- preserves local values/rules/scripts equal to the target as intentional pins (reported redundant);
- blocks the entire request if any selected item or affected analysis has a conflict or error;
- never alters intermediate analyses, shared workflow files, defaults, run records, or outputs.
"""

from __future__ import annotations

import ast
import copy
import difflib
import io
import json
import os
import re
import secrets
import tokenize
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from . import lineage, overrides, schema, scripts, yamlio
from .errors import SnakemoltError
from .lifecycle import Outcome, ensure_link, files_read_by
from .naming import RESERVED_NAMES, check_name
from .project import Project
from .promote import _leaf_map, _leaves, _rename, _set_path
from .resolve import (
    MISSING,
    RESERVED_KEYS,
    AnalysisFile,
    chain,
    format_config_value,
    get_path,
    parse_analysis,
    parse_pointer,
    pointer,
    read_analysis,
    resolve,
)
from .scan import RULE_RE, USE_RULE_RE
from .txn import Transaction, file_digest

SelectorKind = Literal["config", "rule", "script"]
UnitStatus = Literal["move", "redundant", "blocked"]

_DYNAMIC_NAMES = frozenset({"eval", "exec", "compile", "globals", "locals", "__import__"})
_SNAKEMAKE_KEYWORDS = frozenset({
    "rule", "checkpoint", "use", "include", "module", "subworkflow", "ruleorder", "localrules",
    "configfile", "pepfile", "pepschema", "wildcard_constraints", "envvars", "workdir",
    "scattergather", "container", "containerized", "singularity", "report", "onsuccess",
    "onerror", "onstart", "input", "output", "params", "threads", "resources", "retries",
    "priority", "log", "message", "benchmark", "conda", "envmodules", "shadow", "group",
    "cache", "handover", "default_target", "localrule", "pathvars", "version", "run",
    "shell", "script", "notebook", "wrapper", "template_engine", "cwl", "name",
})
_SINGLE_VALUE_DIRECTIVES = frozenset({"threads", "priority", "message", "retries", "group", "cache", "handover"})
_CONTROL_KEYWORDS = frozenset({"if", "elif", "else", "for", "while", "with", "try", "except", "finally", "match", "case"})
_DIRECTIVE_LINE_RE = re.compile(r"^(?P<indent>[ \t]+)(?P<name>[A-Za-z_]\w*)\s*:(?P<rest>.*)$")
_SUPERSEDES_RE = re.compile(r"^#:\s*@supersedes\s*:\s*(\S+)")
_FSTRING_START = getattr(tokenize, "FSTRING_START", None)
_FSTRING_END = getattr(tokenize, "FSTRING_END", None)


# --- request ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Selector:
    kind: SelectorKind
    raw: str
    key: str  # normalized pointer for config; identifier for rule/script
    path: tuple[str, ...] | None = None

    @property
    def spec(self) -> str:
        return f"{self.kind}:{self.key}"


@dataclass(frozen=True)
class SelectiveRequest:
    source: str
    target: str | None
    selectors: tuple[Selector, ...]


def build_request(
    source: str,
    target: str | None = None,
    configs=(),
    rules=(),
    scripts=(),
) -> SelectiveRequest:
    """Parse and normalize a selective promotion request (rejects empty, duplicates, overlaps)."""
    check_name(source, "source analysis")
    if target is not None:
        if target in RESERVED_NAMES:
            raise SnakemoltError(
                f"Cannot selectively promote into {target!r}: promoting into defaults or reserved names is not supported."
            )
        check_name(target, "target analysis")

    selected: list[Selector] = []
    config_paths: list[tuple[str, ...]] = []
    for raw in configs:
        path = parse_pointer(raw)
        norm = pointer(path)
        for existing_path in config_paths:
            if path == existing_path:
                raise SnakemoltError(f"Duplicate config selector {norm!r}.")
            if path[:len(existing_path)] == existing_path or existing_path[:len(path)] == path:
                raise SnakemoltError(f"Overlapping config selectors {pointer(existing_path)!r} and {norm!r}.")
        config_paths.append(path)
        selected.append(Selector("config", raw, norm, path))

    seen_rules: set[str] = set()
    for raw in rules:
        from .scripts import check_rule_ident

        check_rule_ident(raw, "rule selector")
        if raw in seen_rules:
            raise SnakemoltError(f"Duplicate rule selector {raw!r}.")
        seen_rules.add(raw)
        selected.append(Selector("rule", raw, raw))

    seen_scripts: set[str] = set()
    for raw in scripts:
        from .scripts import check_rule_ident

        check_rule_ident(raw, "script selector")
        if raw in seen_scripts:
            raise SnakemoltError(f"Duplicate script selector {raw!r}.")
        seen_scripts.add(raw)
        selected.append(Selector("script", raw, raw))

    if not selected:
        raise SnakemoltError(
            "Selective promotion requires at least one selector (--config, --rule, or --script)."
        )
    return SelectiveRequest(source=source, target=target, selectors=tuple(selected))


# --- virtual filesystem overlay -----------------------------------------------------------


class VirtualFS:
    """In-memory overlay over a :class:`Project`, keeping empty files distinct from deletions."""

    def __init__(self, project: Project):
        self.project = project
        self.overlay: dict[Path, str | bytes | None] = {}
        self.modes: dict[Path, int] = {}
        self.mtimes: dict[Path, int] = {}

    def exists(self, path: Path) -> bool:
        file_path = Path(path)
        if file_path in self.overlay:
            return self.overlay[file_path] is not None
        return file_path.is_file()

    def read_text(self, path: Path) -> str:
        file_path = Path(path)
        if file_path in self.overlay:
            content = self.overlay[file_path]
            if content is None:
                raise SnakemoltError(f"File removed in virtual plan: {self.project.rel(file_path)}")
            return content.decode("utf-8") if isinstance(content, bytes) else content
        return file_path.read_text()

    def read_bytes(self, path: Path) -> bytes:
        file_path = Path(path)
        if file_path in self.overlay:
            content = self.overlay[file_path]
            if content is None:
                raise SnakemoltError(f"File removed in virtual plan: {self.project.rel(file_path)}")
            return content if isinstance(content, bytes) else content.encode("utf-8")
        return file_path.read_bytes()

    def write_text(self, path: Path, text: str) -> None:
        self.overlay[Path(path)] = text

    def write_bytes(self, path: Path, data: bytes, *, mode: int | None = None,
                    mtime_ns: int | None = None) -> None:
        file_path = Path(path)
        self.overlay[file_path] = data
        if mode is not None:
            self.modes[file_path] = mode
        if mtime_ns is not None:
            self.mtimes[file_path] = mtime_ns

    def delete(self, path: Path) -> None:
        self.overlay[Path(path)] = None

    def loader(self):
        def _load(proj: Project, name: str) -> AnalysisFile:
            config_path = proj.analysis_file(name)
            if config_path in self.overlay:
                content = self.overlay[config_path]
                if content is None:
                    raise SnakemoltError(f"Analysis {name!r} does not exist.")
                config_text = content.decode("utf-8") if isinstance(content, bytes) else content
                return parse_analysis(
                    name, yamlio.loads(config_text, source=proj.rel(config_path)), proj.rel(config_path)
                )
            return read_analysis(proj, name)

        return _load

    def rule_texts(self) -> dict[Path, str | None]:
        out: dict[Path, str | None] = {}
        for file_path, content in self.overlay.items():
            if file_path.suffix == ".smk":
                if content is None:
                    out[file_path] = None
                else:
                    out[file_path] = content.decode("utf-8") if isinstance(content, bytes) else content
        return out

    def writes(self) -> dict[Path, str | bytes]:
        return {file_path: v for file_path, v in self.overlay.items() if v is not None}

    def deletes(self) -> list[Path]:
        return sorted(file_path for file_path, v in self.overlay.items() if v is None)


# --- rule parsing / extraction / merging --------------------------------------------------


@dataclass
class DeclSpan:
    start_line: int  # 1-based inclusive (includes attached comments/annotations)
    decl_line: int  # 1-based line of rule/checkpoint/use rule
    end_line: int  # 1-based exclusive
    header_text: str  # attached comments/annotations
    body_text: str  # statement body
    text: str  # header_text + body_text


def extract_declaration(text: str, decl_line: int) -> DeclSpan:
    """Extract a rule/use-rule statement at ``decl_line`` (1-based) and its attached annotations."""
    lines_keep = text.splitlines(keepends=True)
    lines = text.splitlines()
    if decl_line < 1 or decl_line > len(lines):
        raise SnakemoltError(f"Declaration line {decl_line} is out of range.")
    header, _rest = overrides._split_header(text)
    header_count = len(header.splitlines())
    start = decl_line
    while start - 1 > header_count:
        previous_line = lines[start - 2]
        if not previous_line.strip() or not previous_line.lstrip().startswith("#"):
            break
        if previous_line.startswith(overrides.FROZEN_BLOCK_START) or previous_line.startswith(
            overrides.FROZEN_BLOCK_END
        ):
            break
        start -= 1

    statement_end_exclusive, keep_through = overrides._statement_end(lines, decl_line)
    if statement_end_exclusive is None:
        raise SnakemoltError(f"Cannot safely tokenize statement at line {decl_line}.")
    # Stop before any frozen block delimiter if encountered inside lines.
    stop = min(statement_end_exclusive, len(lines))
    for line_index in range(decl_line, stop):
        if lines[line_index].startswith(overrides.FROZEN_BLOCK_START) or lines[line_index].startswith(
            overrides.FROZEN_BLOCK_END
        ):
            stop = line_index
            break
    min_stop = max(decl_line, keep_through) if keep_through is not None else decl_line
    while stop > min_stop and (not lines[stop - 1].strip() or lines[stop - 1].lstrip().startswith("#")):
        stop -= 1

    def _join_lines(first_index: int, stop_index: int) -> str:
        chunk = "".join(lines_keep[first_index:stop_index])
        return chunk if (not chunk or chunk.endswith("\n")) else chunk + "\n"

    header_text = _join_lines(start - 1, decl_line - 1)
    body_text = _join_lines(decl_line - 1, stop)
    return DeclSpan(
        start_line=start,
        decl_line=decl_line,
        end_line=stop + 1,  # 1-based exclusive
        header_text=header_text,
        body_text=body_text,
        text=header_text + body_text,
    )


def _remove_spans(text: str, spans: list[DeclSpan], analysis: str) -> str:
    """Remove non-overlapping ``DeclSpan`` ranges, keeping surviving lines byte-for-byte."""
    lines = text.splitlines(keepends=True)
    for span in sorted(spans, key=lambda s: s.start_line, reverse=True):
        start_index = span.start_line - 1
        end_index = span.end_line - 1
        del lines[start_index:end_index]
        # Collapse extra blank lines immediately around the deleted span (leave at most one).
        while (
            start_index < len(lines)
            and start_index > 0
            and not lines[start_index].strip()
            and not lines[start_index - 1].strip()
        ):
            del lines[start_index]
    # Trim trailing blank lines, leaving at most one trailing newline.
    while lines and not lines[-1].strip():
        lines.pop()
    result = "".join(lines)
    if result and not result.endswith("\n"):
        result += "\n"
    header, rest = overrides._split_header(result)
    if not rest.strip():
        if header.strip():
            return header if header.endswith("\n") else header + "\n"
        return f"#: @module: Rule overrides of analysis {analysis}.\n"
    return result


def _parse_with_directives(block: str) -> tuple[str, int, list[tuple[str, list[str], str]]] | None:
    """Parse ``use rule ... with:`` into ``(header_line, body_indent, [(name, lines, rest)])``."""
    lines = block.splitlines()
    if not lines or not USE_RULE_RE.match(lines[0]) or not lines[0].rstrip().endswith(":"):
        return None
    header = lines[0]
    body_indent: int | None = None
    directives: list[tuple[str, list[str], str]] = []
    seen: set[str] = set()
    line_index = 1
    while line_index < len(lines):
        raw = lines[line_index]
        stripped_line = raw.strip()
        if not stripped_line or stripped_line.startswith("#"):
            line_index += 1
            continue
        indent = len(raw) - len(raw.lstrip())
        if indent == 0:
            return None
        if body_indent is None:
            body_indent = indent
        elif indent != body_indent:
            return None
        directive_match = _DIRECTIVE_LINE_RE.match(raw)
        if not directive_match:
            return None
        directive_name = directive_match.group("name")
        rest = directive_match.group("rest")
        if directive_name in _CONTROL_KEYWORDS or directive_name in seen:
            return None
        seen.add(directive_name)
        chunk = [raw]
        next_index = line_index + 1
        in_triple: str | None = None
        for quote_marker in ('"""', "'''"):
            if raw.count(quote_marker) % 2 == 1:
                in_triple = quote_marker
        while next_index < len(lines):
            next_line = lines[next_index]
            if in_triple:
                chunk.append(next_line)
                if in_triple in next_line:
                    in_triple = None
                next_index += 1
                continue
            stripped_next_line = next_line.strip()
            if not stripped_next_line:
                chunk.append(next_line)
                next_index += 1
                continue
            if stripped_next_line.startswith("#"):
                if len(next_line) - len(next_line.lstrip()) > body_indent:
                    chunk.append(next_line)
                    next_index += 1
                    continue
                break
            if len(next_line) - len(next_line.lstrip()) <= body_indent:
                break
            for quote_marker in ('"""', "'''"):
                if next_line.count(quote_marker) % 2 == 1:
                    in_triple = quote_marker
            chunk.append(next_line)
            next_index += 1
        while len(chunk) > 1 and not chunk[-1].strip():
            chunk.pop()
        directives.append((directive_name, chunk, rest))
        line_index = next_index
    if body_indent is None or not directives:
        return None
    return header, body_indent, directives


def _directive_has_comments(directive_lines: list[str]) -> bool:
    directive_source = "\n".join(directive_lines) + "\n"
    try:
        for token in tokenize.generate_tokens(io.StringIO(directive_source).readline):
            if token.type == tokenize.COMMENT:
                return True
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return True
    return False


def _parse_params_keywords(directive_lines: list[str], rest: str) -> dict[str, str] | None:
    """Parse a ``params:`` directive if it consists solely of keyword ``name=expr`` entries."""
    if _directive_has_comments(directive_lines):
        return None
    parts = [rest.strip()] if rest.strip() else []
    # Raw lines: stripping them would change the text of multi-line strings.
    parts.extend(directive_lines[1:])
    joined = "\n".join(parts)
    wrapper = f"_f(\n{joined}\n)"
    try:
        tree = ast.parse(wrapper, mode="eval")
    except SyntaxError:
        return None
    call = tree.body
    if not isinstance(call, ast.Call) or call.args:
        return None
    keyword_expressions: dict[str, str] = {}
    for keyword in call.keywords:
        if keyword.arg is None:
            return None  # **kwargs not merged
        source_segment = ast.get_source_segment(wrapper, keyword.value)
        if source_segment is None:
            return None
        keyword_expressions[keyword.arg] = source_segment.strip()
    return keyword_expressions


def merge_with_blocks(base_block: str, override_block: str) -> str | None:
    """Merge a stacked child ``use rule ... with:`` block onto its parent's ``with:`` block.

    Supports disjoint directives, single-value scalar directives (``threads``, ``priority``,
    ``message``, ``retries``, ``group``, ``cache``, ``handover``), and pure-keyword ``params:``.
    Returns ``None`` whenever a merge would be ambiguous or drop comments/control flow.
    """
    base_directives = _parse_with_directives(base_block)
    override_directives = _parse_with_directives(override_block)
    if base_directives is None or override_directives is None:
        return None
    base_header, base_indent, base_directive_entries = base_directives
    _override_header, override_indent, override_directive_entries = override_directives
    # The parser skips comment lines between directives; merging would silently drop them.
    # Only the override stub's own hints may go: they carry nothing of the user's.
    for block, indent in ((base_block, base_indent), (override_block, override_indent)):
        for line in block.splitlines()[1:]:
            if (line.strip().startswith("#") and len(line) - len(line.lstrip()) <= indent
                    and not overrides.is_stub_hint(line)):
                return None

    def _reindent(lines_to_shift: list[str], from_indent: int, to_indent: int) -> list[str]:
        if from_indent == to_indent:
            return list(lines_to_shift)
        reindented = []
        indent_padding = " " * to_indent
        for line in lines_to_shift:
            if not line.strip():
                reindented.append("")
            elif len(line) - len(line.lstrip()) >= from_indent:
                reindented.append(indent_padding + line[from_indent:])
            else:
                reindented.append(line)
        return reindented

    merged: dict[str, tuple[list[str], str]] = {
        name: (list(directive_lines), rest) for name, directive_lines, rest in base_directive_entries
    }
    order = [name for name, _, _ in base_directive_entries]
    for directive_name, override_lines, override_rest in override_directive_entries:
        if directive_name not in merged:
            merged[directive_name] = (_reindent(override_lines, override_indent, base_indent), override_rest)
            order.append(directive_name)
        elif directive_name == "params":
            base_lines, base_rest = merged[directive_name]
            base_params = _parse_params_keywords(base_lines, base_rest)
            override_params = _parse_params_keywords(override_lines, override_rest)
            if base_params is None or override_params is None:
                return None
            combined = {**base_params, **override_params}
            indent_padding = " " * base_indent
            inner = " " * (base_indent + 4)
            rendered = [f"{indent_padding}params:"] + [
                f"{inner}{param_name}={param_expression}," for param_name, param_expression in combined.items()
            ]
            merged[directive_name] = (rendered, "")
        elif directive_name in _SINGLE_VALUE_DIRECTIVES:
            base_lines, _ = merged[directive_name]
            if _directive_has_comments(base_lines) or _directive_has_comments(override_lines):
                return None
            merged[directive_name] = (_reindent(override_lines, override_indent, base_indent), override_rest)
        else:
            return None

    out_lines = [base_header]
    for directive_name in order:
        out_lines.extend(merged[directive_name][0])
    return "\n".join(out_lines) + "\n"


def _top_level_symbols(text: str) -> tuple[dict[str, int], list[int]]:
    """Return ``(symbol_name -> line, include_lines)`` for top-level Python statements in ``text``."""
    symbols: dict[str, int] = {}
    includes: list[int] = []
    source = text if text.endswith("\n") else text + "\n"
    level = 0
    depth = 0
    statement_tokens: list[tokenize.TokenInfo] = []

    def flush():
        if not statement_tokens:
            return
        first = statement_tokens[0]
        if first.type != tokenize.NAME:
            return
        keyword = first.string
        if keyword == "include" and len(statement_tokens) >= 2 and statement_tokens[1].string == ":":
            includes.append(first.start[0])
            return
        if keyword in ("def", "class") and len(statement_tokens) >= 2 and statement_tokens[1].type == tokenize.NAME:
            symbols.setdefault(statement_tokens[1].string, statement_tokens[1].start[0])
            return
        if (
            keyword == "async"
            and len(statement_tokens) >= 3
            and statement_tokens[1].string == "def"
            and statement_tokens[2].type == tokenize.NAME
        ):
            symbols.setdefault(statement_tokens[2].string, statement_tokens[2].start[0])
            return
        if keyword == "import":
            token_index = 1
            while token_index < len(statement_tokens):
                if statement_tokens[token_index].type == tokenize.NAME:
                    name = statement_tokens[token_index].string
                    line_number = statement_tokens[token_index].start[0]
                    # Skip dotted tail
                    while token_index + 2 < len(statement_tokens) and statement_tokens[token_index + 1].string == ".":
                        token_index += 2
                    if (
                        token_index + 2 < len(statement_tokens)
                        and statement_tokens[token_index + 1].string == "as"
                        and statement_tokens[token_index + 2].type == tokenize.NAME
                    ):
                        name = statement_tokens[token_index + 2].string
                        token_index += 2
                    symbols.setdefault(name, line_number)
                token_index += 1
            return
        if keyword == "from":
            try:
                import_index = next(
                    token_index
                    for token_index, statement_token in enumerate(statement_tokens)
                    if statement_token.type == tokenize.NAME and statement_token.string == "import"
                )
            except StopIteration:
                return
            token_index = import_index + 1
            while token_index < len(statement_tokens):
                if statement_tokens[token_index].type == tokenize.NAME:
                    name = statement_tokens[token_index].string
                    line_number = statement_tokens[token_index].start[0]
                    if (
                        token_index + 2 < len(statement_tokens)
                        and statement_tokens[token_index + 1].string == "as"
                        and statement_tokens[token_index + 2].type == tokenize.NAME
                    ):
                        name = statement_tokens[token_index + 2].string
                        token_index += 2
                    symbols.setdefault(name, line_number)
                token_index += 1
            return
        if keyword not in _SNAKEMAKE_KEYWORDS and keyword not in _CONTROL_KEYWORDS:
            # Look for simple top-level assignment `x = ...` or `x: T = ...`
            for position, statement_token in enumerate(statement_tokens[1:], 1):
                if statement_token.string == "=" and (position == 1 or statement_tokens[1].string == ":"):
                    symbols.setdefault(keyword, first.start[0])
                    break

    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.INDENT:
                if level == 0:
                    flush()
                    statement_tokens = []
                level += 1
                continue
            if token.type == tokenize.DEDENT:
                level = max(0, level - 1)
                continue
            if token.type == tokenize.NEWLINE:
                if level == 0 and depth == 0:
                    flush()
                    statement_tokens = []
                continue
            if token.type in (tokenize.NL, tokenize.COMMENT, tokenize.ENCODING, tokenize.ENDMARKER):
                continue
            if token.type == tokenize.OP:
                if token.string in "([{":
                    depth += 1
                elif token.string in ")]}":
                    depth = max(0, depth - 1)
            if level == 0:
                statement_tokens.append(token)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    flush()
    return symbols, includes


def _find_rule_refs(text: str, names: set[str], *, line_offset: int = 0) -> list[tuple[str, int]]:
    """Return ``[(rule_name, line)]`` where any name in ``names`` is referenced as a rule."""
    if not names or not text:
        return []
    hits: list[tuple[str, int]] = []
    source = text if text.endswith("\n") else text + "\n"
    statement: list[str] = []
    opens_block = in_block = False
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.NEWLINE:
                opens_block = statement in (["ruleorder", ":"], ["localrules", ":"])
                statement.clear()
                continue
            if token.type == tokenize.INDENT:
                in_block, opens_block = opens_block, False
                continue
            if token.type == tokenize.DEDENT:
                in_block = False
                continue
            if token.type == tokenize.COMMENT:
                match = _SUPERSEDES_RE.match(token.string)
                if match and match.group(1) in names:
                    hits.append((match.group(1), token.start[0] + line_offset))
                continue
            if token.type in (tokenize.NL, tokenize.ENCODING, tokenize.ENDMARKER):
                continue
            opens_block = False
            if token.type == tokenize.NAME and token.string in names:
                if (in_block
                        or statement in (["rule"], ["checkpoint"], ["use", "rule"])
                        or (statement[:2] == ["use", "rule"] and statement[-1] == "as")
                        or statement[-2:] in (["rules", "."], ["checkpoints", "."])
                        or statement[:2] in (["ruleorder", ":"], ["localrules", ":"])):
                    hits.append((token.string, token.start[0] + line_offset))
            statement.append(token.string)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return hits


def _scan_block_dependencies(body_text: str, base_line: int) -> dict:
    """Inspect a rule statement's tokens (outside strings/comments) for dependencies and constructs."""
    source = body_text if body_text.endswith("\n") else body_text + "\n"
    tokens: list[tokenize.TokenInfo] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type not in (
                tokenize.NL,
                tokenize.COMMENT,
                tokenize.ENCODING,
                tokenize.ENDMARKER,
                tokenize.INDENT,
                tokenize.DEDENT,
                tokenize.NEWLINE,
            ):
                tokens.append(token)
    except (tokenize.TokenError, IndentationError, SyntaxError) as e:
        return {"error": f"cannot tokenize rule body near line {base_line}: {e}"}

    dynamic: list[tuple[str, int]] = []
    rule_refs: list[tuple[str, int]] = []
    config_paths: list[tuple[tuple[str, ...], int]] = []
    used_names: list[tuple[str, int]] = []
    private_strings: list[tuple[str, int]] = []

    # Skip first line (the `rule foo:` or `use rule a as b with:` header).
    token_count = len(tokens)
    lambda_params: set[str] = set()
    token_index = 0
    while token_index < token_count:
        token = tokens[token_index]
        line_number = token.start[0] + base_line - 1
        if token.type == tokenize.STRING:
            private_strings.append((token.string, line_number))
            token_index += 1
            continue
        if token.start[0] == 1:
            token_index += 1
            continue
        if token.type == tokenize.NAME:
            prev = tokens[token_index - 1] if token_index > 0 else None
            next_token = tokens[token_index + 1] if token_index + 1 < token_count else None
            if token.string == "lambda":
                cursor = token_index + 1
                while cursor < token_count and tokens[cursor].string != ":":
                    if tokens[cursor].type == tokenize.NAME and tokens[cursor].string != "lambda":
                        lambda_params.add(tokens[cursor].string)
                    cursor += 1
                token_index += 1
                continue
            if token.string in _DYNAMIC_NAMES and next_token and next_token.string == "(":
                dynamic.append((token.string, line_number))
            if (
                token.string in ("getattr", "setattr", "hasattr")
                and token_index + 2 < token_count
                and next_token.string == "("
                and tokens[token_index + 2].string in ("rules", "checkpoints")
            ):
                dynamic.append((f"{token.string}({tokens[token_index + 2].string}, ...)", line_number))
            if token.string in ("rules", "checkpoints"):
                if (
                    next_token
                    and next_token.string == "."
                    and token_index + 2 < token_count
                    and tokens[token_index + 2].type == tokenize.NAME
                ):
                    rule_refs.append((tokens[token_index + 2].string, line_number))
                elif next_token and next_token.string == "[":
                    dynamic.append((f"{token.string}[...]", line_number))
            if token.string == "config" and (prev is None or prev.string != "."):
                path: list[str] = []
                cursor = token_index + 1
                while (
                    cursor + 2 < token_count
                    and tokens[cursor].string == "["
                    and tokens[cursor + 1].type == tokenize.STRING
                    and tokens[cursor + 2].string == "]"
                ):
                    try:
                        key = ast.literal_eval(tokens[cursor + 1].string)
                    except (ValueError, SyntaxError):
                        break
                    if isinstance(key, str):
                        path.append(key)
                    cursor += 3
                if path:
                    config_paths.append((tuple(path), line_number))
                elif (
                    cursor + 3 < token_count
                    and tokens[cursor].string == "."
                    and tokens[cursor + 1].string == "get"
                    and tokens[cursor + 2].string == "("
                    and tokens[cursor + 3].type == tokenize.STRING
                ):
                    # Only treat 1-arg config.get("k") without default as required.
                    if cursor + 4 < token_count and tokens[cursor + 4].string == ")":
                        try:
                            key = ast.literal_eval(tokens[cursor + 3].string)
                        except (ValueError, SyntaxError):
                            key = None
                        if isinstance(key, str):
                            config_paths.append(((key,), line_number))
            is_attr = prev is not None and prev.string == "."
            is_kwarg = next_token is not None and next_token.string == "="
            is_directive = next_token is not None and next_token.string == ":"
            if (not is_attr and not is_kwarg and not is_directive
                    and token.string not in _SNAKEMAKE_KEYWORDS and token.string not in lambda_params):
                used_names.append((token.string, line_number))
        token_index += 1
    return {
        "error": None,
        "dynamic": dynamic,
        "rule_refs": rule_refs,
        "config_paths": config_paths,
        "used_names": used_names,
        "strings": private_strings,
    }


# --- config delta editing -----------------------------------------------------------------


def _empty_map_paths(data, path=()) -> set[tuple[str, ...]]:
    out: set[tuple[str, ...]] = set()
    if isinstance(data, dict):
        if not data and path:
            out.add(path)
        for key, value in data.items():
            out |= _empty_map_paths(value, path + (key,))
    return out


def _delete_and_prune(data: dict, path: tuple[str, ...], pre_existing_empty: set[tuple[str, ...]]) -> None:
    current_mapping: dict = data
    stack: list[tuple[dict, str, tuple[str, ...]]] = []
    for i, key in enumerate(path[:-1]):
        stack.append((current_mapping, key, path[: i + 1]))
        current_mapping = current_mapping[key]
    del current_mapping[path[-1]]
    for parent, key, ancestor_path in reversed(stack):
        if ancestor_path[0] in RESERVED_KEYS:
            break
        if isinstance(parent.get(key), dict) and not parent[key] and ancestor_path not in pre_existing_empty:
            del parent[key]
        else:
            break


def _config_lookup_detail(data: dict, path: tuple[str, ...]) -> tuple[str, object, str | None]:
    """Walk ``path`` in ``data``.

    Returns ``("found", val, None)``, ``("list_index", None, parent_ptr)``,
    ``("scalar_parent", None, parent_ptr)``, or ``("missing", None, None)``.
    """
    current_value: object = data
    for i, segment in enumerate(path):
        if isinstance(current_value, list):
            return "list_index", None, pointer(path[:i])
        if not isinstance(current_value, dict):
            return "scalar_parent", None, pointer(path[:i])
        if segment not in current_value:
            return "missing", None, None
        current_value = current_value[segment]
    return "found", current_value, None


# --- plan dataclasses ---------------------------------------------------------------------


@dataclass
class UnitPlan:
    selector: Selector
    canonical_key: str  # pointer for config; canonical root (or added name) for rule; root for script
    status: UnitStatus
    reason: str = ""
    baseline_source: str | None = None
    # Config fields
    config_path: tuple[str, ...] | None = None
    source_value: object = MISSING
    target_before: object = MISSING
    target_before_origin: str | None = None
    base_value: object = MISSING
    base_origin: str | None = None
    # Rule fields
    rule_kind: str | None = None  # override | added
    old_name: str | None = None
    new_name: str | None = None
    merged_into_target: bool = False
    span: DeclSpan | None = None
    target_span: DeclSpan | None = None
    merged_body: str | None = None
    # Script fields
    old_script_path: str | None = None
    new_script_path: str | None = None
    old_sha256: str | None = None
    new_sha256: str | None = None
    target_before_script: dict | None = None
    # Serialized item metadata for lineage events
    before_target_state: dict = field(default_factory=dict)
    after_target_state: dict = field(default_factory=dict)


@dataclass
class AnalysisImpact:
    name: str
    category: str  # adopt | keep | locally_overridden | frozen | unaffected | blocked
    keys: list[tuple[str, object, object]] = field(default_factory=list)
    rules: list[tuple[str, str, str, bool]] = field(default_factory=list)  # root, before, after, rename_only
    added_rules: list[tuple[str, str, str, bool]] = field(default_factory=list)
    scripts: list[tuple[str, str, str, bool]] = field(default_factory=list)  # root, before, after, owner_only
    overridden_items: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


@dataclass
class SelectivePlan:
    request: SelectiveRequest
    source: str
    target: str
    source_parent: str
    edge_chain: list[str]  # [target, ..., source]
    units: list[UnitPlan] = field(default_factory=list)
    renames: dict[str, str] = field(default_factory=dict)
    blocked: list[str] = field(default_factory=list)
    writes: dict[Path, str | bytes] = field(default_factory=dict)
    modes: dict[Path, int] = field(default_factory=dict)
    mtimes: dict[Path, int] = field(default_factory=dict)
    deletes: list[Path] = field(default_factory=list)
    source_removals: list[str] = field(default_factory=list)
    retained_private: list[str] = field(default_factory=list)
    input_hashes: dict[Path, str | None] = field(default_factory=dict)
    impacts: list[AnalysisImpact] = field(default_factory=list)
    diffs: dict[str, str] = field(default_factory=dict)  # rel -> unified diff text or summary
    shared_touched_note: bool = False
    clean_extra: list[Path] = field(default_factory=list)
    live_affected: list[str] = field(default_factory=list)

    @property
    def is_blocked(self) -> bool:
        return bool(self.blocked) or any(unit.status == "blocked" for unit in self.units)

    @property
    def moves(self) -> list[UnitPlan]:
        return [unit for unit in self.units if unit.status == "move"]

    @property
    def redundants(self) -> list[UnitPlan]:
        return [unit for unit in self.units if unit.status == "redundant"]


# --- baseline resolution ------------------------------------------------------------------


class _BaselineResolver:
    def __init__(self, project: Project, source: str, target: str, edge_chain: list[str],
                 source_lineage: dict, target_lineage: dict):
        self.project = project
        self.source = source
        self.target = target
        self.edge_chain = edge_chain
        self.source_lineage = source_lineage
        self.target_lineage = target_lineage
        self.derived = source_lineage.get("derived") or {}
        self.baseline_record = self.derived.get("baseline") or {}
        self._legacy_cache: dict[bool, tuple[dict | None, str | None]] = {}

    def _from_paired_transfer(self, kind: SelectorKind, key: str) -> tuple[dict | None, str | None]:
        target_events = {
            event.get("transfer_id"): event
            for event in (self.target_lineage.get("events") or [])
            if isinstance(event, dict)
            and event.get("type") == "selective_promoted_into"
            and event.get("transfer_id")
        }
        for event in reversed(self.source_lineage.get("events") or []):
            if not isinstance(event, dict) or event.get("type") != "selective_promote":
                continue
            if event.get("into") != self.target:
                continue
            transfer_id = event.get("transfer_id")
            target_event = target_events.get(transfer_id)
            if not transfer_id or target_event is None:
                continue
            if target_event.get("from") != self.source or target_event.get("target") != self.target:
                continue
            if event.get("chain") != self.edge_chain or target_event.get("chain") != self.edge_chain:
                continue
            source_item = next(
                (
                    item
                    for item in (event.get("items") or [])
                    if isinstance(item, dict) and item.get("kind") == kind and item.get("selector") == key
                ),
                None,
            )
            target_item = next(
                (
                    item
                    for item in (target_event.get("items") or [])
                    if isinstance(item, dict) and item.get("kind") == kind and item.get("selector") == key
                ),
                None,
            )
            if source_item is None or target_item is None:
                continue
            source_snapshot, target_snapshot = source_item.get("after_target"), target_item.get("after_target")
            if (
                isinstance(source_snapshot, dict)
                and isinstance(target_snapshot, dict)
                and yamlio.values_equal(source_snapshot, target_snapshot)
            ):
                return source_snapshot, f"transfer:{transfer_id}"
        return None, None

    def _from_evidence(self) -> tuple[dict | None, dict | None]:
        if self.baseline_record.get("evidence_version") != lineage.EVIDENCE_VERSION:
            return None, None
        evidence = self.baseline_record.get("evidence")
        if not isinstance(evidence, dict):
            return None, None
        ancestor = (evidence.get("ancestors") or {}).get(self.target)
        shared = evidence.get("shared_rules")
        if isinstance(ancestor, dict) and isinstance(shared, dict):
            return ancestor, shared
        return None, None

    def _from_legacy(self, need_code: bool) -> tuple[dict | None, str | None]:
        if need_code not in self._legacy_cache:
            if True in self._legacy_cache and not need_code and self._legacy_cache[True][0] is not None:
                self._legacy_cache[False] = self._legacy_cache[True]
            else:
                self._legacy_cache[need_code] = lineage.reconstruct_commit_evidence(
                    self.project,
                    self.derived.get("project_commit"),
                    self.target,
                    self.derived.get("parent"),
                    self.baseline_record.get("chain"),
                    self.baseline_record.get("overrides"),
                    need_code=need_code,
                )
        return self._legacy_cache[need_code]

    def _commit12(self) -> str:
        return str(self.derived.get("project_commit"))[:12]

    def _settle(
        self, item: str, git_state: dict | None, evidence_state: dict | None, same_state
    ) -> tuple[dict | None, str | None, str | None]:
        """Prefer the derivation commit; stored evidence must agree with it, and is used alone only
        when the commit cannot be read (missing after a rewrite, no repository)."""
        if git_state is not None:
            if evidence_state is not None:
                if not same_state(git_state, evidence_state):
                    return None, None, (
                        f"the derivation evidence in {self.project.rel(self.project.lineage_file(self.source))} "
                        f"disagrees with commit {self._commit12()} for {item} "
                        f"(evidence {json.dumps(evidence_state, default=str, sort_keys=True)}, "
                        f"commit {json.dumps(git_state, default=str, sort_keys=True)}); cannot verify the baseline"
                    )
                return git_state, "derived", None
            return git_state, f"legacy_git:{self._commit12()}", None
        if evidence_state is not None:
            return evidence_state, "derived", None
        return None, None, None

    def config_baseline(self, path: tuple[str, ...]) -> tuple[dict | None, str | None, str | None]:
        """Return ``(state, source_label, error)`` where state is ``{present, value, origin}``."""
        config_pointer = pointer(path)
        transfer_snapshot, transfer_source = self._from_paired_transfer("config", config_pointer)
        if transfer_snapshot is not None:
            return transfer_snapshot, transfer_source, None
        evidence_state = None
        ancestor, _shared = self._from_evidence()
        if ancestor is not None:
            evidence_config = lineage.ancestor_config_from_evidence(self.baseline_record, ancestor)
            if evidence_config is not None:
                evidence_value = get_path(evidence_config, path, MISSING)
                origins = ancestor.get("origins") or {}
                evidence_state = {
                    "present": evidence_value is not MISSING,
                    "value": None if evidence_value is MISSING else copy.deepcopy(evidence_value),
                    "origin": origins.get(config_pointer) if evidence_value is not MISSING else None,
                }
        git_state = None
        record, legacy_error = self._from_legacy(need_code=False)
        if record is not None:
            recorded_config = record["ancestor"]["config"]
            recorded_value = get_path(recorded_config, path, MISSING)
            if self.target == self.derived.get("parent") and isinstance(self.baseline_record.get("config"), dict):
                baseline_value = get_path(self.baseline_record["config"], path, MISSING)
                if not yamlio.values_equal(recorded_value, baseline_value):
                    return None, None, (
                        f"reconstructed value at commit {self._commit12()} "
                        "disagrees with recorded baseline.config"
                    )
            git_state = {
                "present": recorded_value is not MISSING,
                "value": None if recorded_value is MISSING else copy.deepcopy(recorded_value),
                "origin": (record["ancestor"].get("origins") or {}).get(config_pointer)
                if recorded_value is not MISSING
                else None,
            }
        state, label, mismatch = self._settle(
            f"config {config_pointer}",
            git_state,
            evidence_state,
            lambda git_snapshot, evidence_snapshot: git_snapshot["present"] == evidence_snapshot["present"]
            and yamlio.values_equal(git_snapshot["value"], evidence_snapshot["value"])
            and git_snapshot["origin"] == evidence_snapshot["origin"],
        )
        if state is not None or mismatch is not None:
            return state, label, mismatch
        if self.target == self.derived.get("parent") and isinstance(self.baseline_record.get("config"), dict):
            baseline_value = get_path(self.baseline_record["config"], path, MISSING)
            return (
                {
                    "present": baseline_value is not MISSING,
                    "value": None if baseline_value is MISSING else copy.deepcopy(baseline_value),
                    "origin": None,
                },
                "legacy_derived_config",
                None,
            )
        return None, None, f"missing verified baseline for {self.target!r} ({legacy_error})"

    def rule_baseline(self, root: str, rule_kind: str, target_rule_name: str) -> tuple[dict | None, str | None, str | None]:
        transfer_snapshot, transfer_source = self._from_paired_transfer("rule", root)
        if transfer_snapshot is not None:
            return transfer_snapshot, transfer_source, None
        evidence_state = None
        ancestor, shared = self._from_evidence()
        if ancestor is not None and shared is not None:
            if rule_kind == "override":
                evidence_state = {
                    "kind": "override",
                    "versions": copy.deepcopy((ancestor.get("rule_versions") or {}).get(root, [])),
                    "shared": copy.deepcopy(shared.get(root)),
                }
            else:
                evidence_state = {"kind": "added",
                            "added": copy.deepcopy((ancestor.get("added_rules") or {}).get(target_rule_name))}
        git_state = None
        record, legacy_error = self._from_legacy(need_code=True)
        if record is not None:
            recorded_ancestor = record["ancestor"]
            recorded_shared_rules = record["shared_rules"]
            if rule_kind == "override":
                if root not in recorded_shared_rules and record.get("submodule_dirs"):
                    if evidence_state is not None:
                        return evidence_state, "derived", None  # the commit cannot show submodule rules
                    return (
                        None,
                        None,
                        (
                            f"shared rule {root!r} cannot be verified from legacy commit "
                            f"(submodules present: {', '.join(record['submodule_dirs'])})"
                        ),
                    )
                git_state = {"kind": "override",
                             "versions": copy.deepcopy((recorded_ancestor.get("rule_versions") or {}).get(root, [])),
                             "shared": copy.deepcopy(recorded_shared_rules.get(root))}
            else:
                git_state = {"kind": "added",
                             "added": copy.deepcopy((recorded_ancestor.get("added_rules") or {}).get(target_rule_name))}

        def same_rule_state(git_snapshot: dict, evidence_snapshot: dict) -> bool:
            if git_snapshot["kind"] == "added":
                return yamlio.values_equal(git_snapshot["added"], evidence_snapshot["added"])
            git_shared, evidence_shared = git_snapshot.get("shared") or {}, evidence_snapshot.get("shared") or {}
            return (
                yamlio.values_equal(git_snapshot["versions"], evidence_snapshot["versions"])
                and git_shared.get("file") == evidence_shared.get("file")
                and git_shared.get("fingerprint") == evidence_shared.get("fingerprint")
            )

        state, label, mismatch = self._settle(f"rule {root}", git_state, evidence_state, same_rule_state)
        if state is not None or mismatch is not None:
            return state, label, mismatch
        return None, None, f"missing verified rule baseline for {self.target!r} ({legacy_error})"

    @staticmethod
    def _script_state(ancestor: dict, shared: dict, root: str) -> dict | None:
        if root in (ancestor.get("scripts") or {}):
            return copy.deepcopy(ancestor["scripts"][root])
        shared_rule = shared.get(root)
        if isinstance(shared_rule, dict) and isinstance(shared_rule.get("script"), dict):
            return {"owner": "shared", **copy.deepcopy(shared_rule["script"])}
        return None

    def script_baseline(self, root: str) -> tuple[dict | None, str | None, str | None]:
        transfer_snapshot, transfer_source = self._from_paired_transfer("script", root)
        if transfer_snapshot is not None:
            return transfer_snapshot, transfer_source, None
        evidence_state = None
        evidence_present = False
        ancestor, shared = self._from_evidence()
        if ancestor is not None and shared is not None:
            evidence_present = True
            evidence_state = self._script_state(ancestor, shared, root)
        git_state = None
        record, legacy_error = self._from_legacy(need_code=True)
        if record is not None:
            git_state = self._script_state(record["ancestor"], record["shared_rules"], root)
            if git_state is None and evidence_state is None:
                return None, None, (
                    f"cannot verify historical script identity for {root!r} from commit {self._commit12()}"
                )
            if git_state is None:
                return None, None, (
                    f"the derivation evidence records a script for {root!r} that commit {self._commit12()} "
                    "does not show; cannot verify the baseline"
                )
            if evidence_present and evidence_state is None:
                return None, None, (
                    f"commit {self._commit12()} shows a script for {root!r} that the derivation evidence "
                    "does not record; cannot verify the baseline"
                )
        state, label, mismatch = self._settle(
            f"script {root}",
            git_state,
            evidence_state,
            lambda git_snapshot, evidence_snapshot: git_snapshot.get("owner") == evidence_snapshot.get("owner")
            and git_snapshot.get("sha256") == evidence_snapshot.get("sha256"),
        )
        if state is not None or mismatch is not None:
            return state, label, mismatch
        if evidence_present:
            return None, None, f"derivation evidence for {self.target!r} has no verified script identity for {root!r}"
        return None, None, f"missing verified script baseline for {self.target!r} ({legacy_error})"


# --- target validation --------------------------------------------------------------------


def _validate_target_and_chain(
    project: Project, source: str, requested_target: str | None
) -> tuple[AnalysisFile, str, list[AnalysisFile], dict, dict]:
    if not project.exists(source):
        raise SnakemoltError(
            f"Source analysis {source!r} does not exist (no exact match for {project.rel(project.analysis_file(source))})."
        )
    source_analysis_file = read_analysis(project, source)
    if source_analysis_file.frozen:
        raise SnakemoltError(f"{source!r} is frozen; only live analyses can be selectively promoted.")
    if source_analysis_file.parent is None:
        raise SnakemoltError(
            f"{source!r} has no parent. Promoting into config/defaults.yaml is not supported."
        )
    target = requested_target if requested_target is not None else source_analysis_file.parent
    if target in RESERVED_NAMES:
        raise SnakemoltError(f"Cannot selectively promote into reserved target {target!r}.")
    if target == source:
        raise SnakemoltError(f"Cannot selectively promote {source!r} into itself.")
    if not project.exists(target):
        raise SnakemoltError(
            f"Target analysis {target!r} does not exist (check exact spelling for {project.rel(project.analysis_file(target))})."
        )
    target_analysis_file = read_analysis(project, target)
    if target_analysis_file.frozen:
        raise SnakemoltError(
            f"Target analysis {target!r} is frozen; selective promotion requires a live ancestor."
        )
    source_chain = chain(project, source)
    names = [analysis_file.name for analysis_file in source_chain]
    if target not in names:
        # Explain frozen boundary or descendant if applicable.
        if source_chain[0].frozen:
            current_ancestor = source_chain[0].frozen_from
            seen = {source_chain[0].name}
            while current_ancestor and current_ancestor not in seen:
                if current_ancestor == target:
                    raise SnakemoltError(
                        f"Cannot promote {source!r} to {target!r}: path crosses frozen boundary at "
                        f"{source_chain[0].name!r}."
                    )
                seen.add(current_ancestor)
                try:
                    chain_file = read_analysis(project, current_ancestor)
                    current_ancestor = chain_file.frozen_from if chain_file.frozen else chain_file.parent
                except SnakemoltError:
                    break
        try:
            target_chain_names = [analysis_file.name for analysis_file in chain(project, target)]
            if source in target_chain_names:
                raise SnakemoltError(
                    f"Target {target!r} is a descendant of {source!r}, not an ancestor."
                )
        except SnakemoltError as e:
            if "is a descendant of" in str(e):
                raise
        raise SnakemoltError(
            f"Target {target!r} is not a strict live ancestor of {source!r} "
            f"(current live chain: {' -> '.join(names)})."
        )
    target_index = names.index(target)
    edge_chain = source_chain[target_index:]
    if any(analysis_file.frozen for analysis_file in edge_chain):
        frozen_names = [analysis_file.name for analysis_file in edge_chain if analysis_file.frozen]
        raise SnakemoltError(
            f"Cannot traverse frozen analysis ({', '.join(frozen_names)}) between {source!r} and {target!r}."
        )
    # Verify every traversed live edge against recorded parentage.
    source_lineage: dict | None = None
    for analysis_file in edge_chain[1:]:
        lineage_path = project.lineage_file(analysis_file.name)
        if not project.exact_exists(lineage_path):
            raise SnakemoltError(
                f"Cannot verify live edge {analysis_file.parent} -> {analysis_file.name}: missing {project.rel(lineage_path)} "
                "(only analyses created with 'snakemolt derive' have recorded parentage)."
            )
        edge_lineage = lineage.load(project, analysis_file.name)
        if not isinstance(edge_lineage, dict) or edge_lineage.get("analysis") != analysis_file.name:
            raise SnakemoltError(
                f"Lineage file {project.rel(lineage_path)} does not match analysis {analysis_file.name!r}."
            )
        derivation = edge_lineage.get("derived") or {}
        if derivation.get("parent") != analysis_file.parent:
            raise SnakemoltError(
                f"Cannot verify live edge {analysis_file.parent} -> {analysis_file.name}: {project.rel(project.analysis_file(analysis_file.name))} "
                f"sets parent {analysis_file.parent!r}, but {project.rel(lineage_path)} records derived parent {derivation.get('parent')!r}."
            )
        if analysis_file.name == source:
            source_lineage = edge_lineage
    target_lineage = lineage.load(project, target) or {}
    return source_analysis_file, target, edge_chain, source_lineage or {}, target_lineage


# --- planning -----------------------------------------------------------------------------


def _record_hash(hashes: dict[Path, str | None], path: Path) -> None:
    destination_path = Path(path)
    if destination_path not in hashes:
        hashes[destination_path] = file_digest(destination_path)


def _check_exact_dest(project: Project, path: Path) -> str | None:
    if os.path.lexists(path) and not project.exact_exists(path):
        return f"Case-only filename mismatch at destination {project.rel(path)}; check exact spelling."
    return None


def _compute_unified_diff(project: Project, path: Path, new_content: str | bytes | None) -> str:
    rel = project.rel(path)
    existed = path.is_file()
    if new_content is None:
        if not existed:
            return ""
        raw = path.read_bytes()
        try:
            old_lines = raw.decode("utf-8").splitlines(keepends=True)
        except UnicodeDecodeError:
            return f"--- a/{rel}\n+++ /dev/null\n(binary file deleted, {len(raw)} bytes)\n"
        return "".join(difflib.unified_diff(old_lines, [], fromfile=f"a/{rel}", tofile="/dev/null"))
    if isinstance(new_content, bytes):
        try:
            new_text = new_content.decode("utf-8")
        except UnicodeDecodeError:
            old_size = path.stat().st_size if existed else 0
            return f"--- {'a/' + rel if existed else '/dev/null'}\n+++ b/{rel}\n(binary file, {old_size} -> {len(new_content)} bytes)\n"
    else:
        new_text = new_content
    old_lines: list[str] = []
    if existed:
        try:
            old_lines = path.read_bytes().decode("utf-8").splitlines(keepends=True)
        except UnicodeDecodeError:
            return f"--- a/{rel}\n+++ b/{rel}\n(binary -> text, {len(new_text)} chars)\n"
    new_lines = new_text.splitlines(keepends=True)
    return "".join(
        difflib.unified_diff(
            old_lines, new_lines,
            fromfile=f"a/{rel}" if existed else "/dev/null",
            tofile=f"b/{rel}",
        )
    )


def make_selective_plan(project: Project, request: SelectiveRequest) -> SelectivePlan:
    """Build a complete, read-only selective promotion plan in memory."""
    source_analysis, target, edge_chain, source_lineage, target_lineage = _validate_target_and_chain(
        project,
        request.source,
        request.target,
    )
    source = request.source
    edge_names = [analysis_file.name for analysis_file in edge_chain]
    intermediates = edge_names[1:-1]  # strictly between target and source
    plan = SelectivePlan(
        request=request,
        source=source,
        target=target,
        source_parent=source_analysis.parent,
        edge_chain=edge_names,
    )
    proposed_files = VirtualFS(project)
    hashes = plan.input_hashes

    resolved_source = resolve(project, source)
    resolved_target = resolve(project, target)
    source_plan = overrides.plan(project, resolved_source)
    target_plan = overrides.plan(project, resolved_target)
    if source_plan.problems:
        plan.blocked += [f"{source}'s rule overrides: {problem}" for problem in source_plan.problems]
    if target_plan.problems:
        plan.blocked += [f"{target}'s rule overrides: {problem}" for problem in target_plan.problems]

    for input_path in (
        *files_read_by(project, resolved_source),
        *files_read_by(project, resolved_target),
        *(project.lineage_file(analysis_name) for analysis_name in edge_names),
        *schema.schema_files(project),
    ):
        _record_hash(hashes, input_path)

    try:
        source_manifest = scripts.load_manifest(project, source)
        target_manifest = scripts.load_manifest(project, target)
        source_bindings = scripts.resolve_bindings(project, resolved_source)
        target_bindings = scripts.resolve_bindings(project, resolved_target)
    except SnakemoltError as e:
        plan.blocked.append(str(e))
        source_manifest, target_manifest, source_bindings, target_bindings = {}, {}, {}, {}

    plan.blocked += [
        f"{source}'s private scripts: {problem}"
        for problem in scripts.check_supersedes_compat(source_plan, source_bindings, resolved_source)
    ]
    plan.blocked += [
        f"{target}'s private scripts: {problem}"
        for problem in scripts.check_supersedes_compat(target_plan, target_bindings, resolved_target)
    ]

    shared_catalog, shared_ambiguous = scripts.shared_rules_catalog(project)
    shared_evidence_now = scripts.shared_rules_evidence(project)
    for info in shared_catalog.values():
        _record_hash(hashes, project.root / info.rel)
        if info.script_rel:
            _record_hash(hashes, project.root / info.script_rel)

    baselines = _BaselineResolver(project, source, target, edge_names, source_lineage, target_lineage)

    source_config_path = project.analysis_file(source)
    target_config_path = project.analysis_file(target)
    source_config = yamlio.load(source_config_path)
    target_config = yamlio.load(target_config_path)
    pre_existing_empty = _empty_map_paths(source_config)

    source_rules_path = project.rules_file(source)
    target_rules_path = project.rules_file(target)
    source_rules_text = source_rules_path.read_text() if source_rules_path.is_file() else ""
    target_rules_text = target_rules_path.read_text() if target_rules_path.is_file() else ""
    copied_ranges = overrides.copied_ranges(source_rules_text) if source_rules_text else []

    from .lifecycle import known_rules

    all_known_shared = known_rules(project) | set(shared_catalog)
    target_defined = {version.name for versions in target_plan.versions.values() for version in versions} | {
        rule_name for rule_name, _, _ in target_plan.new_rules
    }

    # --- 1. Resolve each selector & run baseline 3-way check ------------------------------
    seen_canon_rules: dict[str, str] = {}
    seen_canon_scripts: dict[str, str] = {}

    for selector in request.selectors:
        if selector.kind == "config":
            assert selector.path is not None
            path = selector.path
            norm = selector.key
            lookup_kind, source_value, lookup_stop_pointer = _config_lookup_detail(source_analysis.data, path)
            if lookup_kind == "list_index":
                plan.units.append(
                    UnitPlan(
                        selector,
                        norm,
                        "blocked",
                        f"Config pointer {norm!r} indexes into a list at {lookup_stop_pointer!r}; select the whole "
                        f"list instead.",
                    )
                )
                continue
            if lookup_kind == "scalar_parent":
                plan.units.append(
                    UnitPlan(
                        selector,
                        norm,
                        "blocked",
                        f"Config pointer {norm!r} cannot descend through non-mapping value at "
                        f"{lookup_stop_pointer!r} in {source}.",
                    )
                )
                continue
            if lookup_kind == "missing":
                effective_lookup_kind, _effective_value, effective_stop_pointer = _config_lookup_detail(
                    resolved_source.config, path
                )
                if effective_lookup_kind == "list_index":
                    block_reason = (
                        f"Config pointer {norm!r} indexes into a list at {effective_stop_pointer!r}; "
                        "select the whole list instead."
                    )
                elif effective_lookup_kind == "found":
                    origin = resolved_source.origins.get(path, "an ancestor or defaults")
                    block_reason = f"Config pointer {norm!r} is inherited ({origin}), not explicitly owned by {source}."
                else:
                    block_reason = f"Config pointer {norm!r} is not set in {source}."
                plan.units.append(UnitPlan(selector, norm, "blocked", block_reason))
                continue
            if isinstance(source_value, dict):
                leaves = sorted(pointer(path + leaf_path) for leaf_path, _ in _leaves(source_value))
                if leaves:
                    block_reason = (
                        f"Config pointer {norm!r} addresses a mapping, not a leaf value. "
                        f"Select individual leaf pointers instead: {', '.join(leaves)}."
                    )
                else:
                    block_reason = f"Config pointer {norm!r} addresses an empty mapping with no eligible leaf pointers."
                plan.units.append(UnitPlan(selector, norm, "blocked", block_reason))
                continue

            # Shape-change checks on target delta and effective target config.
            shape_error = None
            for segment_index in range(len(path) - 1):
                prefix = path[: segment_index + 1]
                raw_value = get_path(target_config, prefix, MISSING)
                effective_value = get_path(resolved_target.config, prefix, MISSING)
                if (raw_value is not MISSING and not isinstance(raw_value, dict)) or (
                    effective_value is not MISSING and not isinstance(effective_value, dict)
                ):
                    shape_error = (
                        f"Promoting {norm!r} would replace non-mapping value at {pointer(prefix)!r} "
                        f"in {target}."
                    )
                    break
            if shape_error is None:
                current_raw_value = get_path(target_config, path, MISSING)
                current_effective_value = get_path(resolved_target.config, path, MISSING)
                if isinstance(current_raw_value, dict) or isinstance(current_effective_value, dict):
                    shape_error = (
                        f"Promoting {norm!r} would replace mapping at {norm!r} in {target} with a non-mapping value."
                    )
            if shape_error is not None:
                plan.units.append(UnitPlan(selector, norm, "blocked", shape_error, config_path=path))
                continue

            target_current_value = get_path(resolved_target.config, path, MISSING)
            target_current_origin = resolved_target.origins.get(path) if target_current_value is not MISSING else None
            target_current_state = {
                "present": target_current_value is not MISSING,
                "value": None if target_current_value is MISSING else copy.deepcopy(target_current_value),
                "origin": target_current_origin,
            }
            if target_current_value is not MISSING and yamlio.values_equal(source_value, target_current_value):
                plan.units.append(
                    UnitPlan(
                        selector,
                        norm,
                        "redundant",
                        f"{target} already has {norm} = {format_config_value(source_value)}; leaving {source}'s "
                        f"local pin untouched.",
                        config_path=path,
                        source_value=source_value,
                        target_before=target_current_value,
                        target_before_origin=target_current_origin,
                    )
                )
                continue

            baseline_state, baseline_source, baseline_error = baselines.config_baseline(path)
            if baseline_state is None:
                plan.units.append(
                    UnitPlan(
                        selector,
                        norm,
                        "blocked",
                        f"{norm}: {baseline_error}",
                        config_path=path,
                        source_value=source_value,
                        target_before=target_current_value,
                        target_before_origin=target_current_origin,
                    )
                )
                continue
            baseline_value = baseline_state["value"] if baseline_state.get("present") else MISSING
            baseline_origin = baseline_state.get("origin")
            same_value = yamlio.values_equal(target_current_value, baseline_value)
            same_origin = (baseline_origin is None) or (target_current_origin == baseline_origin)
            if same_value and same_origin:
                plan.units.append(
                    UnitPlan(
                        selector,
                        norm,
                        "move",
                        baseline_source=baseline_source,
                        config_path=path,
                        source_value=copy.deepcopy(source_value),
                        target_before=target_current_value,
                        target_before_origin=target_current_origin,
                        base_value=baseline_value,
                        base_origin=baseline_origin,
                        before_target_state=target_current_state,
                        after_target_state={
                            "present": True,
                            "value": copy.deepcopy(source_value),
                            "origin": f"analysis:{target}",
                        },
                    )
                )
            elif same_value and not same_origin:
                plan.units.append(
                    UnitPlan(
                        selector,
                        norm,
                        "blocked",
                        f"Conflict at {norm}: ownership in {target} changed from {baseline_origin!r} to "
                        f"{target_current_origin!r} "
                        f"since baseline ({baseline_source}) even though value stayed "
                        f"{format_config_value(target_current_value)}.",
                        baseline_source=baseline_source,
                        config_path=path,
                        source_value=source_value,
                        target_before=target_current_value,
                        target_before_origin=target_current_origin,
                        base_value=baseline_value,
                        base_origin=baseline_origin,
                    )
                )
            elif yamlio.values_equal(source_value, baseline_value):
                plan.units.append(
                    UnitPlan(
                        selector,
                        norm,
                        "blocked",
                        f"Stale reversal at {norm}: {source} has baseline value {format_config_value(source_value)}, "
                        f"while {target} "
                        f"changed it to {format_config_value(target_current_value)} (since {baseline_source}).",
                        baseline_source=baseline_source,
                        config_path=path,
                        source_value=source_value,
                        target_before=target_current_value,
                        target_before_origin=target_current_origin,
                        base_value=baseline_value,
                        base_origin=baseline_origin,
                    )
                )
            else:
                plan.units.append(
                    UnitPlan(
                        selector,
                        norm,
                        "blocked",
                        f"Conflict at {norm}: baseline {format_config_value(baseline_value)} ({baseline_source}), "
                        f"{target} now {format_config_value(target_current_value)}, "
                        f"{source} proposes {format_config_value(source_value)}.",
                        baseline_source=baseline_source,
                        config_path=path,
                        source_value=source_value,
                        target_before=target_current_value,
                        target_before_origin=target_current_origin,
                        base_value=baseline_value,
                        base_origin=baseline_origin,
                    )
                )

        elif selector.kind == "rule":
            raw = selector.raw
            # Match owned override versions first.
            matched_root = None
            matched_versions: list[overrides.Version] = []
            for root, versions in source_plan.versions.items():
                if raw == root or any(version.name == raw for version in versions):
                    matched_root = root
                    matched_versions = list(versions)
                    break
            matched_added = [entry for entry in source_plan.new_rules if entry[0] == raw]

            if matched_root is not None:
                if matched_root in seen_canon_rules:
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Duplicate rule selector {raw!r}: already selected as {seen_canon_rules[matched_root]!r}.",
                        )
                    )
                    continue
                seen_canon_rules[matched_root] = raw
                source_versions = [version for version in matched_versions if version.analysis == source]
                if not source_versions:
                    owning_analyses = sorted({version.analysis for version in matched_versions})
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Rule {raw!r} is inherited from {', '.join(owning_analyses)}, not owned by {source}.",
                        )
                    )
                    continue
                if len(source_versions) > 1:
                    override_locations = ", ".join(
                        f"{project.rel(version.file)}:{version.line}" for version in source_versions
                    )
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Ambiguous ownership of rule {matched_root!r} in {source}: multiple overrides "
                            f"({override_locations}).",
                        )
                    )
                    continue
                source_version = source_versions[0]
                if source_version.copied:
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Rule {source_version.name!r} ({project.rel(source_version.file)}:{source_version.line}) is inside a copied frozen block, not owned by {source}.",
                        )
                    )
                    continue
                if source_version.file != source_rules_path or not source_rules_text:
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Rule {source_version.name!r} is not defined in {project.rel(source_rules_path)}.",
                        )
                    )
                    continue
                if not source_version.name.endswith(f"_{source}"):
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Rule {source_version.name!r} ({project.rel(source_version.file)}:{source_version.line}) does not end with '_{source}'.",
                        )
                    )
                    continue
                new_name = source_version.name[: -len(source)] + target
                source_rule_lines = source_rules_text.splitlines()
                if (
                    len(source_rule_lines[source_version.line - 1])
                    - len(source_rule_lines[source_version.line - 1].lstrip())
                    != 0
                ):
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Rule {source_version.name!r} ({project.rel(source_version.file)}:{source_version.line}) is indented/conditional and cannot be safely extracted.",
                        )
                    )
                    continue
                try:
                    span = extract_declaration(source_rules_text, source_version.line)
                except SnakemoltError as e:
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"{project.rel(source_version.file)}:{source_version.line}: {e}",
                        )
                    )
                    continue
                if any(
                    not (span.end_line - 1 < start_line or span.start_line > end_line)
                    for start_line, end_line in copied_ranges
                ):
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Rule {source_version.name!r} ({project.rel(source_version.file)}:{source_version.line}) overlaps a copied frozen block.",
                        )
                    )
                    continue

                # Check target-side ownership and visibility.
                target_versions = [
                    version
                    for version in target_plan.versions.get(matched_root, [])
                    if version.analysis == target and not version.copied
                ]
                copied_versions = [
                    version
                    for version in target_plan.versions.get(matched_root, [])
                    if version.analysis == target and version.copied
                ]
                target_visible_version = target_plan.newest(matched_root)
                merged_body: str | None = None
                target_span: DeclSpan | None = None
                merged_into_target = False
                if new_name in all_known_shared or any(
                    rule_name == new_name for rule_name, _, _ in target_plan.new_rules
                ):
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Renaming {source_version.name!r} to {new_name!r} collides with an existing rule {new_name!r}.",
                        )
                    )
                    continue
                if len(target_versions) > 1:
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Target {target!r} has multiple owned overrides of {matched_root!r}; cannot merge automatically.",
                        )
                    )
                    continue
                if target_versions:
                    target_version = target_versions[0]
                    if source_version.extends != target_version.name:
                        plan.units.append(
                            UnitPlan(
                                selector,
                                matched_root,
                                "blocked",
                                f"{source_version.name!r} extends {source_version.extends!r}, not {target}'s owned {target_version.name!r} "
                                f"({project.rel(target_version.file)}:{target_version.line}); reconcile and merge by hand.",
                            )
                        )
                        continue
                    try:
                        target_span = extract_declaration(target_rules_text, target_version.line)
                    except SnakemoltError as e:
                        plan.units.append(
                            UnitPlan(
                                selector,
                                matched_root,
                                "blocked",
                                f"{project.rel(target_version.file)}:{target_version.line}: {e}",
                            )
                        )
                        continue
                    merged_body = merge_with_blocks(target_span.body_text, span.body_text)
                    if merged_body is None:
                        plan.units.append(
                            UnitPlan(
                                selector,
                                matched_root,
                                "blocked",
                                f"Cannot safely merge stacked 'with:' block {source_version.name!r} ({project.rel(source_version.file)}:{source_version.line}) "
                                f"into {target_version.name!r} ({project.rel(target_version.file)}:{target_version.line}). Copy the desired directive into "
                                f"{target_version.name!r} manually, remove {source_version.name!r}, commit, and retry.",
                            )
                        )
                        continue
                    # Check if redundant (merged equals target's existing normalized directives).
                    if _parse_with_directives(merged_body) is not None and (
                        overrides.fingerprint(merged_body) == overrides.fingerprint(target_span.body_text)
                        or _normalize_with_for_eq(merged_body) == _normalize_with_for_eq(target_span.body_text)
                    ):
                        plan.units.append(
                            UnitPlan(
                                selector,
                                matched_root,
                                "redundant",
                                f"{target}'s {target_version.name!r} already has the same directives as {source_version.name!r}; keeping local pin in {source}.",
                                rule_kind="override",
                                old_name=source_version.name,
                                new_name=new_name,
                            )
                        )
                        continue
                    merged_into_target = True
                else:
                    if new_name in target_defined or any(version.name == new_name for version in copied_versions):
                        plan.units.append(
                            UnitPlan(
                                selector,
                                matched_root,
                                "blocked",
                                f"Renaming {source_version.name!r} to {new_name!r} collides with an existing rule {new_name!r} in {target}'s chain.",
                            )
                        )
                        continue
                    if source_version.extends != target_visible_version:
                        if not (
                            source_version.extends
                            in (
                                [version.name for version in target_plan.versions.get(matched_root, [])]
                                + [matched_root]
                            )
                            and source_version.supersedes == target_visible_version
                        ):
                            extended_version_owner = next(
                                (
                                    version.analysis
                                    for version in matched_versions
                                    if version.name == source_version.extends
                                ),
                                None,
                            )
                            if extended_version_owner in intermediates:
                                block_reason = (
                                    f"{source_version.name!r} extends {extended_version_owner}-only version "
                                    f"{source_version.extends!r}, which is not "
                                    f"visible at {target!r} (visible: {target_visible_version!r}). Promote "
                                    f"{extended_version_owner}'s version "
                                    f"first or rebase {source_version.name!r} manually."
                                )
                            else:
                                block_reason = (
                                    f"{source_version.name!r} extends {source_version.extends!r}, which does not match the version visible "
                                    f"at {target!r} ({target_visible_version!r})."
                                )
                            plan.units.append(UnitPlan(selector, matched_root, "blocked", block_reason))
                            continue

                # Check target rule baseline.
                target_version_blocks = overrides.version_blocks(target_plan)
                now_versions = [
                    [version.name, version.analysis, overrides.fingerprint(version_text)]
                    for version, (_block_version_name, version_text) in zip(
                        target_plan.versions.get(matched_root, []), target_version_blocks.get(matched_root, [])
                    )
                ]
                now_shared = shared_evidence_now.get(matched_root)
                target_current_state = {"kind": "override", "versions": now_versions, "shared": now_shared}
                baseline_state, baseline_source, baseline_error = baselines.rule_baseline(
                    matched_root, "override", new_name
                )
                if baseline_state is None:
                    plan.units.append(
                        UnitPlan(selector, matched_root, "blocked", f"rule {matched_root}: {baseline_error}")
                    )
                    continue
                if matched_root in shared_ambiguous:
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Shared rule {matched_root!r} is defined ambiguously in multiple workflow files.",
                        )
                    )
                    continue
                if baseline_state.get("shared") is None and now_shared is not None:
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Conflict on rule {matched_root!r}: no baseline identity recorded for shared rule {matched_root!r}.",
                        )
                    )
                    continue
                if not yamlio.values_equal(baseline_state.get("versions"), now_versions):
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Conflict on rule {matched_root!r}: {target}'s override chain changed since baseline "
                            f"({baseline_source}) "
                            f"from {baseline_state.get('versions')} to {now_versions}.",
                        )
                    )
                    continue
                if not yamlio.values_equal(
                    (baseline_state.get("shared") or {}).get("fingerprint"),
                    (now_shared or {}).get("fingerprint"),
                ):
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Conflict on rule {matched_root!r}: shared rule {matched_root!r} changed since baseline "
                            f"({baseline_source}).",
                        )
                    )
                    continue
                if (baseline_state.get("shared") or {}).get("file") != (now_shared or {}).get("file"):
                    plan.units.append(
                        UnitPlan(
                            selector,
                            matched_root,
                            "blocked",
                            f"Conflict on rule {matched_root!r}: shared rule file moved from "
                            f"{(baseline_state.get('shared') or {}).get('file')!r} to "
                            f"{(now_shared or {}).get('file')!r} since baseline ({baseline_source}).",
                        )
                    )
                    continue

                if matched_root in shared_catalog:
                    plan.clean_extra.append(project.root / shared_catalog[matched_root].rel)
                plan.renames[source_version.name] = new_name
                plan.units.append(
                    UnitPlan(
                        selector,
                        matched_root,
                        "move",
                        baseline_source=baseline_source,
                        rule_kind="override",
                        old_name=source_version.name,
                        new_name=new_name,
                        merged_into_target=merged_into_target,
                        span=span,
                        target_span=target_span,
                        merged_body=merged_body,
                        before_target_state=target_current_state,
                    )
                )

            elif matched_added:
                if raw in seen_canon_rules:
                    plan.units.append(UnitPlan(selector, raw, "blocked", f"Duplicate rule selector {raw!r}."))
                    continue
                seen_canon_rules[raw] = raw
                if len(matched_added) > 1:
                    plan.units.append(UnitPlan(selector, raw, "blocked", f"Ambiguous added rule {raw!r}."))
                    continue
                added_rule_name, added_rule_owner, added_rule_file = matched_added[0]
                if added_rule_owner != source:
                    plan.units.append(
                        UnitPlan(
                            selector,
                            raw,
                            "blocked",
                            f"Rule {added_rule_name!r} is inherited from {added_rule_owner}, not owned by {source}.",
                        )
                    )
                    continue
                added_rule_line = source_plan.lines[added_rule_name]
                if any(start_line <= added_rule_line <= end_line for start_line, end_line in copied_ranges):
                    plan.units.append(
                        UnitPlan(
                            selector,
                            raw,
                            "blocked",
                            f"Rule {added_rule_name!r} ({project.rel(added_rule_file)}:{added_rule_line}) is inside "
                            f"a copied frozen block, not owned by {source}.",
                        )
                    )
                    continue
                if not added_rule_name.endswith(f"_{source}"):
                    plan.units.append(
                        UnitPlan(
                            selector,
                            raw,
                            "blocked",
                            f"Rule {added_rule_name!r} ({project.rel(added_rule_file)}:{added_rule_line}) does not "
                            f"end with '_{source}'.",
                        )
                    )
                    continue
                source_rule_lines = source_rules_text.splitlines()
                if (
                    len(source_rule_lines[added_rule_line - 1]) - len(source_rule_lines[added_rule_line - 1].lstrip())
                    != 0
                ):
                    plan.units.append(
                        UnitPlan(
                            selector,
                            raw,
                            "blocked",
                            f"Rule {added_rule_name!r} ({project.rel(added_rule_file)}:{added_rule_line}) is "
                            f"indented/conditional and cannot be safely extracted.",
                        )
                    )
                    continue
                try:
                    span = extract_declaration(source_rules_text, added_rule_line)
                except SnakemoltError as e:
                    plan.units.append(
                        UnitPlan(selector, raw, "blocked", f"{project.rel(added_rule_file)}:{added_rule_line}: {e}")
                    )
                    continue
                if any(
                    not (span.end_line - 1 < start_line or span.start_line > end_line)
                    for start_line, end_line in copied_ranges
                ):
                    plan.units.append(
                        UnitPlan(
                            selector,
                            raw,
                            "blocked",
                            f"Rule {added_rule_name!r} ({project.rel(added_rule_file)}:{added_rule_line}) overlaps a "
                            f"copied frozen block.",
                        )
                    )
                    continue
                if added_rule_name in source_manifest:
                    plan.units.append(
                        UnitPlan(
                            selector,
                            raw,
                            "blocked",
                            f"Added rule {added_rule_name!r} has a private script binding in {source}; renaming it "
                            f"on promotion "
                            "is not supported automatically.",
                        )
                    )
                    continue
                new_name = added_rule_name[: -len(source)] + target
                # Check if target already owns an identical added rule.
                target_added_rule = next((e for e in target_plan.new_rules if e[0] == new_name), None)
                if target_added_rule is not None:
                    if target_added_rule[1] == target and target_rules_text:
                        target_block_text = overrides.block_text(target_rules_text, target_plan.lines[new_name])
                        if _rename(span.body_text, {added_rule_name: new_name}) == target_block_text:
                            plan.units.append(
                                UnitPlan(
                                    selector,
                                    raw,
                                    "redundant",
                                    f"{target} already defines identical rule {new_name!r}; keeping local pin in {source}.",
                                    rule_kind="added",
                                    old_name=added_rule_name,
                                    new_name=new_name,
                                )
                            )
                            continue
                    plan.units.append(
                        UnitPlan(
                            selector,
                            raw,
                            "blocked",
                            f"Renaming {added_rule_name!r} to {new_name!r} collides with existing rule {new_name!r} "
                            f"(owned by {target_added_rule[1]}).",
                        )
                    )
                    continue
                if new_name in all_known_shared or new_name in target_defined:
                    plan.units.append(
                        UnitPlan(
                            selector,
                            raw,
                            "blocked",
                            f"Renaming {added_rule_name!r} to {new_name!r} collides with existing rule {new_name!r}.",
                        )
                    )
                    continue
                baseline_state, baseline_source, baseline_error = baselines.rule_baseline(raw, "added", new_name)
                if baseline_state is None:
                    plan.units.append(UnitPlan(selector, raw, "blocked", f"rule {raw}: {baseline_error}"))
                    continue
                if baseline_state.get("added") is not None:
                    plan.units.append(
                        UnitPlan(
                            selector,
                            raw,
                            "blocked",
                            f"Conflict on rule {raw!r}: {target} had {new_name!r} at baseline ({baseline_source}) "
                            f"and removed it.",
                        )
                    )
                    continue
                plan.renames[added_rule_name] = new_name
                plan.units.append(
                    UnitPlan(
                        selector,
                        raw,
                        "move",
                        baseline_source=baseline_source,
                        rule_kind="added",
                        old_name=added_rule_name,
                        new_name=new_name,
                        span=span,
                        before_target_state={"kind": "added", "added": None},
                    )
                )
            else:
                plan.units.append(
                    UnitPlan(
                        selector,
                        raw,
                        "blocked",
                        f"Unknown rule {raw!r}: not owned by {source}.",
                    )
                )

        elif selector.kind == "script":
            root = source_plan.root_of(selector.raw)
            if root in seen_canon_scripts:
                plan.units.append(
                    UnitPlan(
                        selector,
                        root,
                        "blocked",
                        f"Duplicate script selector {selector.raw!r}: already selected as {seen_canon_scripts[root]!r}.",
                    )
                )
                continue
            seen_canon_scripts[root] = selector.raw
            if root not in source_manifest:
                if root in source_bindings:
                    block_reason = (
                        f"Private script for {root!r} is inherited from {source_bindings[root].owner}, "
                        f"not owned by {source}."
                    )
                else:
                    block_reason = f"{source} has no private script binding for {root!r}."
                plan.units.append(UnitPlan(selector, root, "blocked", block_reason))
                continue
            source_binding = source_manifest[root]
            try:
                source_bytes = scripts.read_binding_bytes(project, source_binding)
                source_digest = scripts.sha256_bytes(source_bytes)
            except SnakemoltError as e:
                plan.units.append(UnitPlan(selector, root, "blocked", str(e)))
                continue
            if root in target_bindings:
                target_binding = target_bindings[root]
                target_state = {
                    "owner": target_binding.owner,
                    "path": project.rel(target_binding.abs_path),
                    "sha256": target_binding.sha256,
                }
            else:
                try:
                    shared_script_path = scripts.resolve_shared_script(project, root, override_plan=target_plan)
                    _record_hash(hashes, shared_script_path)
                    target_state = {
                        "owner": "shared",
                        "path": project.rel(shared_script_path),
                        "sha256": scripts.sha256_bytes(shared_script_path.read_bytes()),
                    }
                    plan.clean_extra.append(shared_script_path)
                except SnakemoltError as e:
                    plan.units.append(UnitPlan(selector, root, "blocked", f"script {root}: {e}"))
                    continue
            if target_state["sha256"] == source_digest:
                plan.units.append(
                    UnitPlan(
                        selector,
                        root,
                        "redundant",
                        f"{target}'s effective script for {root!r} already matches {source}'s bytes ({source_digest[:12]}); "
                        f"keeping local pin in {source}.",
                        old_script_path=project.rel(source_binding.abs_path),
                        old_sha256=source_digest,
                        new_sha256=source_digest,
                        target_before_script=target_state,
                    )
                )
                continue
            baseline_state, baseline_source, baseline_error = baselines.script_baseline(root)
            if baseline_state is None:
                plan.units.append(UnitPlan(selector, root, "blocked", f"script {root}: {baseline_error}"))
                continue
            same_owner = baseline_state.get("owner") == target_state["owner"]
            same_sha = baseline_state.get("sha256") == target_state["sha256"]
            if not (same_owner and same_sha):
                if source_digest == baseline_state.get("sha256"):
                    block_reason = (
                        f"Stale reversal on script {root!r}: {source} matches baseline "
                        f"({str(baseline_state.get('sha256'))[:12]}), while {target} is now "
                        f"{target_state['owner']} ({target_state['sha256'][:12]})."
                    )
                else:
                    block_reason = (
                        f"Conflict on script {root!r}: baseline {baseline_state.get('owner')} "
                        f"({str(baseline_state.get('sha256'))[:12]}, {baseline_source}), {target} now "
                        f"{target_state['owner']} ({target_state['sha256'][:12]}), {source} proposes {source_digest[:12]}."
                    )
                plan.units.append(
                    UnitPlan(
                        selector,
                        root,
                        "blocked",
                        block_reason,
                        old_sha256=source_digest,
                        target_before_script=target_state,
                    )
                )
                continue
            # Check for intervening binding that would mask the promoted script.
            masker = None
            for intermediate in intermediates:
                try:
                    intermediate_manifest = scripts.load_manifest(project, intermediate)
                except SnakemoltError as e:
                    plan.units.append(UnitPlan(selector, root, "blocked", str(e)))
                    masker = intermediate
                    break
                if root in intermediate_manifest:
                    plan.units.append(
                        UnitPlan(
                            selector,
                            root,
                            "blocked",
                            f"Promoting script {root!r} to {target!r} would be masked by intervening private script "
                            f"binding in {intermediate!r} ({project.rel(intermediate_manifest[root].abs_path)}). "
                            f"Promote to {intermediate!r} first or reconcile manually.",
                        )
                    )
                    masker = intermediate
                    break
            if masker is not None:
                continue
            fname = Path(source_binding.rel_path).name
            script_relative_path = f"{root}/{fname}"
            script_destination = project.scripts_dir(target) / script_relative_path
            try:
                scripts._check_no_symlinks_under(
                    project.analysis_scripts_dir, script_destination, project.rel(script_destination)
                )
            except SnakemoltError as e:
                plan.units.append(UnitPlan(selector, root, "blocked", str(e)))
                continue
            if os.path.lexists(script_destination):
                destination_error = _check_exact_dest(project, script_destination)
                if destination_error:
                    plan.units.append(UnitPlan(selector, root, "blocked", destination_error))
                    continue
                if not (root in target_manifest and target_manifest[root].abs_path == script_destination):
                    plan.units.append(
                        UnitPlan(
                            selector,
                            root,
                            "blocked",
                            f"Destination {project.rel(script_destination)} already exists and is not {target}'s "
                            f"binding for {root!r}.",
                        )
                    )
                    continue
            # Check no other binding in source manifest shares the same script file path.
            if any(
                other_r != root and other_b.abs_path == source_binding.abs_path
                for other_r, other_b in source_manifest.items()
            ):
                plan.units.append(
                    UnitPlan(
                        selector,
                        root,
                        "blocked",
                        f"Source script {project.rel(source_binding.abs_path)} is referenced by multiple bindings in {source}'s manifest; refusing to delete.",
                    )
                )
                continue
            plan.shared_touched_note = True
            plan.units.append(
                UnitPlan(
                    selector,
                    root,
                    "move",
                    baseline_source=baseline_source,
                    old_script_path=project.rel(source_binding.abs_path),
                    new_script_path=project.rel(script_destination),
                    old_sha256=source_digest,
                    new_sha256=source_digest,
                    target_before_script=target_state,
                    before_target_state=target_state,
                    after_target_state={
                        "owner": target,
                        "path": project.rel(script_destination),
                        "sha256": source_digest,
                    },
                )
            )

    if not resolved_target.frozen and resolved_target.parent is None:
        plan.shared_touched_note = True

    # --- 2. Apply config moves to VirtualFS (first, so rule config-dep check sees them) ---
    config_moves = [unit for unit in plan.moves if unit.selector.kind == "config"]
    if config_moves:
        new_target_config = copy.deepcopy(target_config)
        new_source_config = copy.deepcopy(source_config)
        for unit in config_moves:
            assert unit.config_path is not None
            _set_path(new_target_config, unit.config_path, unit.source_value)
            _delete_and_prune(new_source_config, unit.config_path, pre_existing_empty)
            plan.source_removals.append(f"config {unit.canonical_key} from {project.rel(source_config_path)}")
        rendered_target_config = yamlio.render_preserving(target_config_path.read_text(), new_target_config)
        rendered_source_config = yamlio.render_preserving(source_config_path.read_text(), new_source_config)
        if not yamlio.values_equal(yamlio.loads(rendered_target_config), new_target_config):
            plan.blocked.append(
                f"Internal check failed: rendered {project.rel(target_config_path)} does not round-trip cleanly."
            )
        if not yamlio.values_equal(yamlio.loads(rendered_source_config), new_source_config):
            plan.blocked.append(
                f"Internal check failed: rendered {project.rel(source_config_path)} does not round-trip cleanly."
            )
        proposed_files.write_text(target_config_path, rendered_target_config)
        proposed_files.write_text(source_config_path, rendered_source_config)

    target_resolved_after = resolve(project, target, loader=proposed_files.loader())

    # --- 2b. Config keys a promoted script reads must exist at the target -----------------
    for unit in [unit for unit in plan.moves if unit.selector.kind == "script"]:
        source_binding = source_manifest[unit.canonical_key]
        try:
            needed = scripts.script_config_paths(
                scripts.read_binding_bytes(project, source_binding), source_binding.abs_path.suffix
            )
        except SnakemoltError as e:
            unit.status, unit.reason = "blocked", str(e)
            continue
        absent = [
            (config_path, line_number)
            for config_path, line_number in needed
            if get_path(target_resolved_after.config, config_path, MISSING) is MISSING
        ]
        if absent:
            unit.status = "blocked"
            unit.reason = (
                f"Script {project.rel(source_binding.abs_path)} reads config key(s) absent from {target!r}: "
                + ", ".join(
                    f"{pointer(config_path)} (line {line_number})"
                    for config_path, line_number in dict.fromkeys(absent)
                )
                + ". Select those keys with --config as well."
            )

    # --- 3. Rule dependency checks & apply rule moves to VirtualFS ------------------------
    rule_moves = [unit for unit in plan.moves if unit.selector.kind == "rule"]
    if rule_moves:
        source_symbols, source_includes = _top_level_symbols(source_rules_text)
        intermediate_symbols: dict[str, tuple[str, int]] = {}
        intermediate_includes: list[tuple[str, int]] = []
        for intermediate in intermediates:
            rules_path = project.rules_file(intermediate)
            if rules_path.is_file():
                file_symbols, file_include_lines = _top_level_symbols(rules_path.read_text())
                for intermediate_symbol_name, line_number in file_symbols.items():
                    intermediate_symbols.setdefault(intermediate_symbol_name, (project.rel(rules_path), line_number))
                for line_number in file_include_lines:
                    intermediate_includes.append((project.rel(rules_path), line_number))
        if source_includes:
            plan.blocked.append(
                f"{project.rel(source_rules_path)} contains top-level 'include:' at line(s) "
                f"{', '.join(str(line_number) for line_number in source_includes)}; cannot verify self-contained rule extraction."
            )
        if intermediate_includes:
            plan.blocked.append(
                "Intermediate rule file(s) contain top-level 'include:' ("
                + ", ".join(f"{rule_name}:{l}" for rule_name, l in intermediate_includes)
                + "); cannot verify self-contained rule extraction."
            )
        selected_old_names = {unit.old_name for unit in rule_moves if unit.old_name}
        target_avail_rules = (
            set(all_known_shared) | target_defined | set(target_plan.versions) | set(shared_catalog)
        )
        for unit in rule_moves:
            assert unit.span is not None and unit.old_name and unit.new_name
            dependencies = _scan_block_dependencies(unit.span.body_text, unit.span.decl_line)
            if dependencies["error"]:
                unit.status = "blocked"
                unit.reason = dependencies["error"]
                continue
            if dependencies["dynamic"]:
                unit.status = "blocked"
                unit.reason = f"Rule {unit.old_name!r} uses unsupported dynamic construct(s): " + ", ".join(
                    f"{what} (line {line_number})" for what, line_number in dependencies["dynamic"]
                )
                continue
            bad_refs = [
                (ref, line_number)
                for ref, line_number in dependencies["rule_refs"]
                if ref not in target_avail_rules and ref not in selected_old_names
            ]
            if bad_refs:
                unit.status = "blocked"
                unit.reason = (
                    f"Rule {unit.old_name!r} references rule(s) not available at {target!r}: "
                    + ", ".join(f"{ref!r} (line {line_number})" for ref, line_number in bad_refs)
                    + ". Select them together or promote their dependencies first."
                )
                continue
            clashing_symbols = []
            for symbol_name, line_number in dependencies["used_names"]:
                if symbol_name in source_symbols:
                    clashing_symbols.append(
                        f"{symbol_name!r} ({project.rel(source_rules_path)}:{source_symbols[symbol_name]})"
                    )
                elif symbol_name in intermediate_symbols:
                    symbol_file, symbol_line = intermediate_symbols[symbol_name]
                    clashing_symbols.append(f"{symbol_name!r} ({symbol_file}:{symbol_line})")
            if clashing_symbols:
                unit.status = "blocked"
                unit.reason = (
                    f"Rule {unit.old_name!r} depends on local symbol(s)/helper(s) not included automatically: "
                    + ", ".join(dict.fromkeys(clashing_symbols))
                )
                continue
            missing_config_keys = [
                (config_path, line_number)
                for config_path, line_number in dependencies["config_paths"]
                if get_path(target_resolved_after.config, config_path, MISSING) is MISSING
            ]
            if missing_config_keys:
                unit.status = "blocked"
                unit.reason = (
                    f"Rule {unit.old_name!r} references config key(s) absent from {target!r}: "
                    + ", ".join(
                        f"{pointer(config_path)} (line {line_number})"
                        for config_path, line_number in missing_config_keys
                    )
                    + ". Select those keys with --config as well."
                )
                continue
            private_scripts_marker = f"analysis_scripts/{source}"
            private_path_lines = [
                line_number for s, line_number in dependencies["strings"] if private_scripts_marker in s
            ]
            if private_path_lines:
                unit.status = "blocked"
                unit.reason = (
                    f"Rule {unit.old_name!r} references private script path under {private_scripts_marker!r} "
                    f"(line {', '.join(str(line_number) for line_number in private_path_lines)})."
                )
                continue

        # Check remaining source file and all other analyses for dangling references to retired names.
        active_rule_moves = [unit for unit in rule_moves if unit.status == "move"]
        if active_rule_moves:
            spans_to_drop = [unit.span for unit in active_rule_moves if unit.span is not None]
            new_source_rules_text = _remove_spans(source_rules_text, spans_to_drop, source)
            retired = {unit.old_name for unit in active_rule_moves if unit.old_name}
            for ref_name, line_number in _find_rule_refs(new_source_rules_text, retired):
                plan.blocked.append(
                    f"Retired rule name {ref_name!r} is still referenced in {project.rel(source_rules_path)}:{line_number}."
                )
            for other in project.analyses():
                if other == source:
                    continue
                other_rules_path = project.rules_file(other)
                if other_rules_path.is_file():
                    _record_hash(hashes, other_rules_path)
                    plan.clean_extra.append(other_rules_path)
                    for ref_name, line_number in _find_rule_refs(other_rules_path.read_text(), retired):
                        plan.blocked.append(
                            f"Retired rule name {ref_name!r} is referenced in {project.rel(other_rules_path)}:{line_number}."
                        )

            # Build target's new rules file (replacing merged spans first, then appending new ones).
            new_target_rules_text = target_rules_text
            merge_units = [
                unit
                for unit in active_rule_moves
                if unit.merged_into_target and unit.target_span and unit.merged_body
            ]
            if merge_units:
                target_rule_lines = new_target_rules_text.splitlines(keepends=True)
                for unit in sorted(merge_units, key=lambda x: x.target_span.decl_line, reverse=True):
                    assert unit.target_span is not None and unit.merged_body is not None
                    renamed_merged = _rename(unit.merged_body, plan.renames, rename_supersedes=True)
                    start_index = unit.target_span.decl_line - 1
                    end_index = unit.target_span.end_line - 1
                    target_rule_lines[start_index:end_index] = renamed_merged.splitlines(keepends=True)
                new_target_rules_text = "".join(target_rule_lines)
            append_units = [unit for unit in active_rule_moves if not unit.merged_into_target]
            if append_units:
                if not new_target_rules_text:
                    new_target_rules_text = f"#: @module: Rule overrides of analysis {target}.\n"
                if not new_target_rules_text.endswith("\n"):
                    new_target_rules_text += "\n"
                parts = [new_target_rules_text]
                for unit in append_units:
                    assert unit.span is not None
                    renamed = _rename(unit.span.text, plan.renames, rename_supersedes=True).strip("\n")
                    parts.append(f"\n# Promoted from {source} on {lineage.today()[:10]}:\n{renamed}\n")
                new_target_rules_text = "".join(parts)

            destination_error = _check_exact_dest(project, target_rules_path)
            if destination_error:
                plan.blocked.append(destination_error)
            _record_hash(hashes, target_rules_path)
            _record_hash(hashes, source_rules_path)
            proposed_files.write_text(target_rules_path, new_target_rules_text)
            proposed_files.write_text(source_rules_path, new_source_rules_text)
            for unit in active_rule_moves:
                plan.source_removals.append(f"rule {unit.old_name} from {project.rel(source_rules_path)}")

    # --- 4. Apply script moves to VirtualFS -----------------------------------------------
    script_moves = [unit for unit in plan.moves if unit.selector.kind == "script"]
    if script_moves:
        target_entries = {
            rule_name: scripts.binding_to_entry(binding) for rule_name, binding in target_manifest.items()
        }
        source_entries = {
            rule_name: scripts.binding_to_entry(binding) for rule_name, binding in source_manifest.items()
        }
        for unit in script_moves:
            root = unit.canonical_key
            source_binding = source_manifest[root]
            data = scripts.read_binding_bytes(project, source_binding)
            source_file_stat = scripts.file_stat(source_binding.abs_path)
            fname = Path(source_binding.rel_path).name
            script_relative_path = f"{root}/{fname}"
            script_destination = project.scripts_dir(target) / script_relative_path
            _record_hash(hashes, script_destination)
            _record_hash(hashes, source_binding.abs_path)
            if root in target_manifest and target_manifest[root].abs_path != script_destination:
                replaced_script_path = target_manifest[root].abs_path
                _record_hash(hashes, replaced_script_path)
                proposed_files.delete(replaced_script_path)
            proposed_files.write_bytes(script_destination, data, **source_file_stat)
            target_entries[root] = {
                "path": script_relative_path,
                "source_owner": source,
                "source_path": project.rel(source_binding.abs_path),
                "base_sha256": unit.new_sha256,
                **({"base_rule": source_binding.base_rule} if source_binding.base_rule else {}),
            }
            del source_entries[root]
            proposed_files.delete(source_binding.abs_path)
            plan.source_removals.append(f"script {project.rel(source_binding.abs_path)}")
        target_manifest_path = project.scripts_manifest(target)
        source_manifest_path = project.scripts_manifest(source)
        _record_hash(hashes, target_manifest_path)
        _record_hash(hashes, source_manifest_path)
        proposed_files.write_text(target_manifest_path, scripts.dump_manifest(target, target_entries))
        if source_entries:
            proposed_files.write_text(source_manifest_path, scripts.dump_manifest(source, source_entries))
        else:
            proposed_files.delete(source_manifest_path)

    # --- 5. Enforce strict allowed write set ----------------------------------------------
    allowed_writes: set[Path] = {
        source_config_path,
        target_config_path,
        source_rules_path,
        target_rules_path,
        project.scripts_manifest(source),
        project.scripts_manifest(target),
    }
    for unit in plan.moves:
        if unit.selector.kind == "script" and unit.new_script_path and unit.old_script_path:
            allowed_writes.add(project.root / unit.new_script_path)
            allowed_writes.add(project.root / unit.old_script_path)
            if unit.canonical_key in target_manifest:
                allowed_writes.add(target_manifest[unit.canonical_key].abs_path)
    for proposed_path in list(proposed_files.overlay):
        if proposed_path not in allowed_writes:
            plan.blocked.append(
                f"Internal guard: attempted to modify disallowed path {project.rel(proposed_path)}."
            )

    # --- 6. Verify after-state of source, target, intermediates, and all analyses ---------
    loader = proposed_files.loader()
    rule_texts = proposed_files.rule_texts()
    script_overlay = proposed_files.overlay

    source_after = resolve(project, source, loader=loader)
    target_after = resolve(project, target, loader=loader)
    source_plan_after = overrides.plan(project, source_after, texts=rule_texts)
    target_plan_after = overrides.plan(project, target_after, texts=rule_texts)
    try:
        source_bindings_after = scripts.resolve_bindings(project, source_after, overlay=script_overlay)
        target_bindings_after = scripts.resolve_bindings(project, target_after, overlay=script_overlay)
    except SnakemoltError as e:
        plan.blocked.append(f"Private scripts invalid after promotion: {e}")
        source_bindings_after, target_bindings_after = {}, {}

    # Intermediate config masking check.
    for unit in [unit for unit in plan.moves if unit.selector.kind == "config"]:
        assert unit.config_path is not None
        got = get_path(source_after.config, unit.config_path, MISSING)
        got_origin = source_after.origins.get(unit.config_path)
        if not yamlio.values_equal(got, unit.source_value) or got_origin != f"analysis:{target}":
            masker = None
            for intermediate in intermediates:
                intermediate_analysis_file = loader(project, intermediate)
                if get_path(intermediate_analysis_file.data, unit.config_path, MISSING) is not MISSING:
                    masker = intermediate
            if masker:
                plan.blocked.append(
                    f"Promoting {unit.canonical_key} to {target!r} is masked by intermediate analysis {masker!r} "
                    f"(so {source!r} resolves to {format_config_value(got)} from {got_origin}). "
                    f"Promote to {masker!r} first or reconcile {masker!r} manually."
                )
            else:
                plan.blocked.append(
                    f"After removing {unit.canonical_key} from {source!r}, it would resolve to "
                    f"{format_config_value(got)} "
                    f"({got_origin}) instead of {format_config_value(unit.source_value)} from {target!r}."
                )

    # Check source retains all unselected config values.
    moved_config_paths = {
        unit.config_path for unit in plan.moves if unit.selector.kind == "config" and unit.config_path
    }
    for path, source_value in _leaf_map(resolved_source.config).items():
        if path in moved_config_paths:
            continue
        if not yamlio.values_equal(get_path(source_after.config, path, MISSING), source_value):
            plan.blocked.append(
                f"Source {source!r} would lose unselected setting {pointer(path)} "
                f"({format_config_value(source_value)} -> "
                f"{format_config_value(get_path(source_after.config, path, MISSING))})."
            )

    # Verify target rule landing & no new problems & no masking on source.
    plan.blocked += [
        f"{target}'s rule file after promotion: {problem}"
        for problem in target_plan_after.problems
        if problem not in target_plan.problems
    ]
    plan.blocked += [
        f"{source}'s rule file after promotion: {problem}"
        for problem in source_plan_after.problems
        if problem not in source_plan.problems
    ]
    plan.blocked += [
        f"{target}'s private scripts after promotion: {problem}"
        for problem in scripts.check_supersedes_compat(target_plan_after, target_bindings_after, target_after)
    ]
    plan.blocked += [
        f"{source}'s private scripts after promotion: {problem}"
        for problem in scripts.check_supersedes_compat(source_plan_after, source_bindings_after, source_after)
    ]

    target_rule_names = {
        version.name for versions in target_plan_after.versions.values() for version in versions
    } | {rule_name for rule_name, _, _ in target_plan_after.new_rules}
    target_version_blocks_after = overrides.version_blocks(target_plan_after, texts=rule_texts)
    target_added_blocks_after = overrides.added_blocks(target_plan_after, texts=rule_texts)
    for unit in [unit for unit in plan.moves if unit.selector.kind == "rule"]:
        assert unit.new_name is not None
        if unit.new_name not in target_rule_names:
            plan.blocked.append(
                f"Rule {unit.old_name!r} -> {unit.new_name!r} would not land in {target}'s rule plan."
            )
            continue
        if unit.rule_kind == "override":
            if source_plan_after.newest(unit.canonical_key) != unit.new_name:
                plan.blocked.append(
                    f"After removing {unit.old_name!r}, {source!r} would resolve rule {unit.canonical_key!r} to "
                    f"{source_plan_after.newest(unit.canonical_key)!r} instead of {unit.new_name!r} (masked by an intermediate rule)."
                )
            unit.after_target_state = {
                "kind": "override",
                "versions": [
                    [version.name, version.analysis, overrides.fingerprint(version_text)]
                    for version, (_block_version_name, version_text) in zip(
                        target_plan_after.versions.get(unit.canonical_key, []),
                        target_version_blocks_after.get(unit.canonical_key, []),
                    )
                ],
                "shared": shared_evidence_now.get(unit.canonical_key),
            }
        else:
            if not any(rule_name == unit.new_name for rule_name, _, _ in source_plan_after.new_rules):
                plan.blocked.append(
                    f"After promotion, {source!r} would no longer inherit added rule {unit.new_name!r}."
                )
            unit.after_target_state = {
                "kind": "added",
                "added": {
                    "analysis": target,
                    "fingerprint": overrides.fingerprint(target_added_blocks_after[unit.new_name]),
                },
            }

    # Schema validation across all analyses & impact classification.
    defaults = yamlio.load(project.defaults_file) if project.defaults_file.is_file() else {}
    composed = None
    try:
        composed = schema.compose(project)
    except SnakemoltError as e:
        plan.blocked.append(str(e))

    moved_roots_rule = {unit.canonical_key for unit in plan.moves if unit.selector.kind == "rule"}
    moved_roots_script = {unit.canonical_key for unit in plan.moves if unit.selector.kind == "script"}
    all_analyses = project.analyses()

    for name in all_analyses:
        try:
            before_resolved = resolve(project, name)
            after_resolved = resolve(project, name, loader=loader)
        except SnakemoltError as e:
            plan.blocked.append(f"Cannot inspect analysis {name!r}: {e}")
            plan.impacts.append(AnalysisImpact(name, "blocked", problems=[str(e)]))
            continue

        in_target = target in before_resolved.chain
        in_source = source in before_resolved.chain
        if in_target or in_source:
            if name not in (source, target):
                plan.live_affected.append(name)

        before_override_plan = overrides.plan(project, before_resolved)
        after_override_plan = overrides.plan(project, after_resolved, texts=rule_texts)
        try:
            before_script_summary = scripts.effective_summary(
                project, before_resolved, before_override_plan, catalog=shared_catalog
            )
            after_script_summary = scripts.effective_summary(
                project, after_resolved, after_override_plan, overlay=script_overlay, catalog=shared_catalog
            )
            after_script_bindings = scripts.resolve_bindings(project, after_resolved, overlay=script_overlay)
            supersedes_problems = scripts.check_supersedes_compat(
                after_override_plan, after_script_bindings, after_resolved
            )
        except SnakemoltError as e:
            if in_target or in_source:
                plan.blocked.append(f"{name}'s private scripts: {e}")
            plan.impacts.append(AnalysisImpact(name, "blocked" if (in_target or in_source) else "unaffected", problems=[str(e)]))
            continue

        new_problems = [
            problem for problem in after_override_plan.problems if problem not in before_override_plan.problems
        ]
        new_problems += [problem for problem in supersedes_problems if problem not in new_problems]
        if composed is not None and (in_target or in_source):
            try:
                if name in (source, target):
                    after_bad = schema.problems(after_resolved.config, composed, defaults)
                else:
                    before_bad = set(schema.problems(before_resolved.config, composed, defaults))
                    after_bad = [
                        problem
                        for problem in schema.problems(after_resolved.config, composed, defaults)
                        if problem not in before_bad
                    ]
            except SnakemoltError as e:
                plan.blocked.append(str(e))
                after_bad = []
            if after_bad:
                new_problems.append("schema: " + "; ".join(after_bad))
                plan.blocked.append(f"{name}'s configuration would not validate: " + "; ".join(after_bad))

        if new_problems and name not in (source, target):
            for problem in new_problems:
                if not problem.startswith("schema: "):
                    plan.blocked.append(f"{name}: {problem}")

        # Detailed before/after diffs (values, ordered version chains + fingerprints, added rules, scripts).
        before_config, after_config = _leaf_map(before_resolved.config), _leaf_map(after_resolved.config)
        key_diffs = []
        for path in sorted(
            set(before_config) | set(after_config),
            key=lambda key_path: [str(segment) for segment in key_path],
        ):
            before_value, after_value = before_config.get(path, MISSING), after_config.get(path, MISSING)
            if not yamlio.values_equal(before_value, after_value):
                key_diffs.append((pointer(path), before_value, after_value))

        before_blocks = overrides.version_blocks(before_override_plan)
        after_blocks = overrides.version_blocks(after_override_plan, texts=rule_texts)
        rule_diffs = []
        for root in sorted(set(before_blocks) | set(after_blocks)):
            before_versions = before_blocks.get(root, [])
            after_versions = after_blocks.get(root, [])
            before_signature = [
                (version_name, overrides.fingerprint(block_text))
                for version_name, block_text in before_versions
            ]
            after_signature = [
                (version_name, overrides.fingerprint(block_text))
                for version_name, block_text in after_versions
            ]
            if before_signature != after_signature:
                # Rename-only check when source/descendant moved from old_name to new_name.
                rename_only = False
                if in_source and root in moved_roots_rule:
                    if len(before_versions) == len(after_versions) and all(
                        (
                            plan.renames.get(before_name, before_name) == after_name
                            and _rename(before_text, plan.renames, rename_supersedes=True) == after_text
                        )
                        for (before_name, before_text), (after_name, after_text) in zip(before_versions, after_versions)
                    ):
                        rename_only = True
                    elif len(before_versions) == len(after_versions) + 1 and any(
                        unit.merged_into_target and unit.canonical_key == root for unit in plan.moves
                    ):
                        rename_only = True
                format_versions = lambda versions: (
                    " > ".join(version_name for version_name, _ in versions)
                    if versions
                    else f"{root} (shared)"
                )  # noqa: E731
                rule_diffs.append(
                    (root, format_versions(before_versions), format_versions(after_versions), rename_only)
                )

        before_added = overrides.added_blocks(before_override_plan)
        after_added = overrides.added_blocks(after_override_plan, texts=rule_texts)
        added_diffs = []
        if in_source:
            # Pair renamed added rules so they display as rename-only.
            handled_added_rules: set[str] = set()
            for rule_name in sorted(before_added):
                renamed_rule = plan.renames.get(rule_name, rule_name)
                if renamed_rule != rule_name and renamed_rule in after_added:
                    same = (
                        _rename(before_added[rule_name], plan.renames, rename_supersedes=True)
                        == after_added[renamed_rule]
                    )
                    added_diffs.append((renamed_rule, rule_name, renamed_rule, same))
                    handled_added_rules.add(renamed_rule)
                elif rule_name not in after_added:
                    added_diffs.append((rule_name, rule_name, "(none)", False))
                elif before_added[rule_name] != after_added[rule_name]:
                    added_diffs.append((rule_name, "added", "added (changed)", False))
            for rule_name in sorted(after_added):
                if rule_name not in before_added and rule_name not in handled_added_rules:
                    added_diffs.append((rule_name, "(none)", rule_name, False))
        else:
            for rule_name in sorted(set(before_added) | set(after_added)):
                if rule_name not in after_added:
                    added_diffs.append((rule_name, rule_name, "(none)", False))
                elif rule_name not in before_added:
                    added_diffs.append((rule_name, "(none)", rule_name, False))
                elif before_added[rule_name] != after_added[rule_name]:
                    added_diffs.append((rule_name, "added", "added (changed)", False))

        script_diffs = []
        for root in sorted(set(before_script_summary) | set(after_script_summary)):
            before_script, after_script = before_script_summary.get(root), after_script_summary.get(root)
            if before_script != after_script:
                owner_only = (
                    isinstance(before_script, dict)
                    and isinstance(after_script, dict)
                    and before_script.get("sha256") == after_script.get("sha256")
                )
                before_label = (
                    f"{before_script['owner']}:{before_script['sha256'][:12]}" if before_script else "(none)"
                )
                after_label = f"{after_script['owner']}:{after_script['sha256'][:12]}" if after_script else "(none)"
                script_diffs.append((root, before_label, after_label, owner_only))

        has_behavior_change = (
            bool(key_diffs)
            or any(not is_rename_only for *_, is_rename_only in rule_diffs)
            or any(not is_rename_only for *_, is_rename_only in added_diffs)
            or any(not is_ownership_only for *_, is_ownership_only in script_diffs)
        )
        overridden_items: list[str] = []
        if in_target and not in_source and name != target:
            for unit in plan.moves:
                if unit.selector.kind == "config" and unit.config_path:
                    effective_origin = after_resolved.origins.get(unit.config_path)
                    if effective_origin and effective_origin != f"analysis:{target}":
                        overridden_items.append(unit.canonical_key)
                elif unit.selector.kind == "rule" and unit.rule_kind == "override":
                    if after_override_plan.newest(unit.canonical_key) != unit.new_name:
                        overridden_items.append(unit.canonical_key)
                elif unit.selector.kind == "script":
                    if root := unit.canonical_key:
                        if after_script_summary.get(root, {}).get("owner") != target:
                            overridden_items.append(root)

        if new_problems:
            category = "blocked"
        elif in_source:
            category = "keep"
        elif in_target:
            if has_behavior_change or (name == target and bool(plan.moves)):
                category = "adopt"
            elif overridden_items:
                category = "locally_overridden"
            else:
                category = "unaffected"
        elif before_resolved.frozen or before_resolved.base.startswith("frozen:"):
            category = "frozen"
        else:
            category = "unaffected"

        plan.impacts.append(
            AnalysisImpact(
                name=name,
                category=category,
                keys=key_diffs,
                rules=rule_diffs,
                added_rules=added_diffs,
                scripts=script_diffs,
                overridden_items=overridden_items,
                problems=new_problems,
            )
        )

    # --- 7. Retained private items in source & diffs --------------------------------------
    source_file_after = loader(project, source)
    for leaf_path, _v in _leaves(source_file_after.data):
        plan.retained_private.append(pointer(leaf_path))
    for root, versions in sorted(source_plan_after.versions.items()):
        for version in versions:
            if version.analysis == source and not version.copied:
                plan.retained_private.append(version.name)
    for rule_name, owner, _f in sorted(source_plan_after.new_rules):
        if owner == source:
            plan.retained_private.append(rule_name)
    for rule_name, b in sorted(source_bindings_after.items()):
        if b.owner == source:
            plan.retained_private.append(f"script:{rule_name}")

    # Deduplicate blockers while preserving order.
    plan.blocked = list(dict.fromkeys(plan.blocked))
    if not plan.is_blocked:
        plan.writes = proposed_files.writes()
        plan.modes = dict(proposed_files.modes)
        plan.mtimes = {
            modified_path: mtime
            for modified_path, mtime in proposed_files.mtimes.items()
            if modified_path in plan.writes
        }
        plan.deletes = proposed_files.deletes()
        for modified_path, content in sorted(proposed_files.overlay.items()):
            file_diff = _compute_unified_diff(project, modified_path, content)
            if file_diff:
                plan.diffs[project.rel(modified_path)] = file_diff
    return plan


def _normalize_with_for_eq(block: str) -> list[tuple[str, object]] | None:
    parsed = _parse_with_directives(block)
    if parsed is None:
        return None
    directives: list[tuple[str, object]] = []
    for directive_name, directive_lines, rest in parsed[2]:
        if directive_name == "params":
            parameters = _parse_params_keywords(directive_lines, rest)
            directives.append(
                (directive_name, sorted(parameters.items()) if parameters is not None else directive_lines)
            )
        else:
            directives.append((directive_name, [line.strip() for line in directive_lines]))
    return sorted(directives, key=lambda x: x[0])


# --- rendering ----------------------------------------------------------------------------


def render_selective(project: Project, plan: SelectivePlan, *, preview: bool = True) -> str:
    source, target = plan.source, plan.target
    lines = [f"Selective promotion  {source} -> {target}"]
    if plan.moves:
        move_labels = []
        for unit in plan.moves:
            if unit.selector.kind == "config":
                move_labels.append(
                    f"{unit.canonical_key}: {format_config_value(unit.target_before)} -> "
                    f"{format_config_value(unit.source_value)}"
                )
            elif unit.selector.kind == "rule":
                tag = " (merged)" if unit.merged_into_target else ""
                move_labels.append(f"{unit.old_name} -> {unit.new_name}{tag}")
            elif unit.selector.kind == "script":
                move_labels.append(f"script {unit.canonical_key}: {unit.old_script_path} -> {unit.new_script_path}")
        lines.append(f"Move                 {', '.join(move_labels)}")
    else:
        lines.append("Move                 (none)")

    adopt = [impact.name for impact in plan.impacts if impact.category == "adopt"]
    if adopt:
        lines.append(f"Adopt correction     {', '.join(adopt)}")
    keep = [impact for impact in plan.impacts if impact.category == "keep"]
    if keep and plan.moves:
        via = plan.edge_chain[1] if len(plan.edge_chain) > 2 else target
        keep_parts = []
        for impact in keep:
            if impact.name == source:
                keep_parts.append(
                    f"{source} (now inherits through {via})"
                    if via != target
                    else f"{source} (now inherits from {target})"
                )
            else:
                keep_parts.append(impact.name)
        lines.append(f"Keep correction      {', '.join(keep_parts)}")
    local_overrides = [impact for impact in plan.impacts if impact.overridden_items]
    if local_overrides:
        lines.append(
            "Locally overridden   "
            + ", ".join(f"{impact.name} ({', '.join(impact.overridden_items)})" for impact in local_overrides)
        )
    if plan.retained_private:
        lines.append(f"Keep private in {source}    {', '.join(plan.retained_private)}")
    else:
        lines.append(f"Keep private in {source}    (none)")
    if plan.redundants:
        lines.append("Redundant (kept)     " + ", ".join(unit.canonical_key for unit in plan.redundants))
    outside = [impact.name for impact in plan.impacts if impact.category in ("frozen", "unaffected")]
    if outside:
        lines.append(f"Outside live chain   {', '.join(outside)}")
    lines.append(f"Source after apply   {source} remains live, parent {plan.source_parent}")

    if plan.renames:
        lines.append(
            "Renames              " + ", ".join(f"{after} -> {before}" for after, before in plan.renames.items())
        )
    if plan.source_removals:
        lines.append("Remove from source   " + ", ".join(plan.source_removals))

    # Detailed per-unit summary (values, ownership, digests).
    lines.append("")
    lines.append("Selected units:")
    for unit in plan.units:
        if unit.selector.kind == "config":
            if unit.status == "move":
                lines.append(
                    f"  [move] {unit.canonical_key}: {target} {format_config_value(unit.target_before)} "
                    f"({unit.target_before_origin or 'unset'}) "
                    f"-> {format_config_value(unit.source_value)} (analysis:{target}); baseline "
                    f"{format_config_value(unit.base_value)} ({unit.baseline_source})"
                )
            elif unit.status == "redundant":
                lines.append(f"  [redundant] {unit.canonical_key}: {unit.reason}")
            else:
                lines.append(f"  [blocked] {unit.canonical_key}: {unit.reason}")
        elif unit.selector.kind == "rule":
            if unit.status == "move":
                action = "merge into" if unit.merged_into_target else "move to"
                lines.append(
                    f"  [move] rule {unit.canonical_key}: {unit.old_name} ({action} {unit.new_name}, baseline {unit.baseline_source})"
                )
            elif unit.status == "redundant":
                lines.append(f"  [redundant] rule {unit.canonical_key}: {unit.reason}")
            else:
                lines.append(f"  [blocked] rule {unit.canonical_key}: {unit.reason}")
        elif unit.selector.kind == "script":
            if unit.status == "move":
                target_script_before = unit.target_before_script or {}
                lines.append(
                    f"  [move] script {unit.canonical_key}: {target_script_before.get('owner', '?')} "
                    f"({(target_script_before.get('sha256') or '?')[:12]}) -> {target} "
                    f"({(unit.new_sha256 or '?')[:12]}); "
                    f"baseline {unit.baseline_source}"
                )
            elif unit.status == "redundant":
                lines.append(f"  [redundant] script {unit.canonical_key}: {unit.reason}")
            else:
                lines.append(f"  [blocked] script {unit.canonical_key}: {unit.reason}")

    # Per-analysis diffs (distinguishing renames from behavior changes).
    detail_impacts = [
        impact
        for impact in plan.impacts
        if impact.keys or impact.rules or impact.added_rules or impact.scripts
    ]
    if detail_impacts:
        lines.append("")
        lines.append("Effective impacts:")
        for impact in detail_impacts:
            parts = [
                f"{config_pointer}: {format_config_value(before)} -> {format_config_value(after)}"
                for config_pointer, before, after in impact.keys
            ]
            for root, before, after, is_rename_only in impact.rules:
                parts.append(f"rule {root}: {before} -> {after}" + (" (rename only)" if is_rename_only else ""))
            for root, before, after, is_rename_only in impact.added_rules:
                parts.append(f"added rule {root}: {before} -> {after}" + (" (rename only)" if is_rename_only else ""))
            for root, before, after, is_ownership_only in impact.scripts:
                parts.append(
                    f"script {root}: {before} -> {after}"
                    + (" (same bytes, ownership moved)" if is_ownership_only else "")
                )
            lines.append(f"  {impact.name} [{impact.category}]: " + "; ".join(parts))

    if plan.is_blocked:
        lines.append("")
        lines.append("Conflicts / blockers:")
        for unit in plan.units:
            if unit.status == "blocked":
                lines.append(f"  {unit.selector.spec}: {unit.reason}")
        for blocker in plan.blocked:
            lines.append(f"  {blocker}")
        lines.append("Status               BLOCKED (no files changed)")
    else:
        lines.append("")
        lines.append("Conflicts            none")
        if plan.shared_touched_note:
            lines.append(
                "Note                 shared workflow files and config/defaults.yaml are NOT modified "
                "(direct edits there remain project-wide)."
            )
        if plan.diffs:
            lines.append("")
            lines.append("File diffs:")
            for _rel, diff_text in sorted(plan.diffs.items()):
                lines.append(diff_text.rstrip("\n"))
        if preview:
            lines.append("Preview only         no files changed")
    return "\n".join(lines)


# --- apply --------------------------------------------------------------------------------


def _item_record(unit: UnitPlan, source: str, target: str) -> dict:
    rec: dict = {
        "kind": unit.selector.kind,
        "selector": unit.canonical_key,
        "old_owner": source,
        "new_owner": target,
        "baseline_source": unit.baseline_source,
        "before_target": copy.deepcopy(unit.before_target_state),
        "after_target": copy.deepcopy(unit.after_target_state),
    }
    if unit.selector.kind == "config":
        rec["source_value"] = copy.deepcopy(unit.source_value)
    elif unit.selector.kind == "rule":
        rec["rule_kind"] = unit.rule_kind
        rec["old_name"] = unit.old_name
        rec["new_name"] = unit.new_name
        rec["merged"] = unit.merged_into_target
    elif unit.selector.kind == "script":
        rec["old_path"] = unit.old_script_path
        rec["new_path"] = unit.new_script_path
        rec["old_sha256"] = unit.old_sha256
        rec["new_sha256"] = unit.new_sha256
    return rec


def promote_selective(project: Project, request: SelectiveRequest, *, apply: bool = True) -> tuple[Outcome, int]:
    """Preview or atomically apply a selective promotion. Returns ``(Outcome, exit_code)``."""
    if not apply:
        plan = make_selective_plan(project, request)
        text = render_selective(project, plan, preview=True)
        return Outcome(text), (2 if plan.is_blocked else 0)

    operation_label = f"promote {request.source} --to {request.target or 'parent'} (selective)"
    with Transaction(project, operation_label) as transaction:
        plan = make_selective_plan(project, request)
        text = render_selective(project, plan, preview=False)
        if plan.is_blocked:
            raise SnakemoltError(text)
        if not plan.moves:
            return Outcome(
                text + "\n\nAll selected items already match the target (local pins preserved); no files changed."
            ), 0

        source, target = plan.source, plan.target
        resolved_source = resolve(project, source)
        resolved_target = resolve(project, target)
        # Every analysis whose state the plan checked: an uncommitted edit there could hide a
        # conflict that the committed file brings back.
        affected_inputs = [
            input_path
            for analysis_name in plan.live_affected
            for input_path in files_read_by(project, resolve(project, analysis_name))
        ]
        clean_paths = (
            files_read_by(project, resolved_source)
            + files_read_by(project, resolved_target)
            + affected_inputs
            + schema.schema_files(project)
            + [project.lineage_file(analysis_name) for analysis_name in plan.edge_chain]
            + list(plan.clean_extra)
            + list(plan.writes)
            + list(plan.deletes)
        )
        transaction.require_clean(
            clean_paths, reason="selective promotion requires clean tracked inputs and destinations"
        )
        if plan.deletes:
            transaction.require_committed(plan.deletes, reason="removed managed files must be recoverable from Git")
        transaction.require_not_running([source, target, *plan.live_affected])
        transaction.expected_digests = dict(plan.input_hashes)

        for path, data in plan.writes.items():
            transaction.write(path, data, mode=plan.modes.get(path), mtime_ns=plan.mtimes.get(path))
        for path in plan.deletes:
            transaction.delete(path)
            if project.analysis_scripts_dir in path.parents:
                transaction.prune_empty_dirs(path.parent, project.analysis_scripts_dir)

        transfer_id = secrets.token_hex(8)
        items = [_item_record(unit, source, target) for unit in plan.moves]
        selectors_list = [unit.selector.spec for unit in plan.moves]
        file_hashes: dict[str, str | None] = {}
        for changed_path, data in sorted(plan.writes.items()):
            raw = data if isinstance(data, bytes) else data.encode("utf-8")
            file_hashes[project.rel(changed_path)] = scripts.sha256_bytes(raw)
        for changed_path in sorted(plan.deletes):
            file_hashes[project.rel(changed_path)] = None

        common = dict(
            transfer_id=transfer_id,
            chain=list(plan.edge_chain),
            selectors=selectors_list,
            renames=dict(plan.renames),
            items=items,
            file_hashes=file_hashes,
        )
        source_lineage = lineage.load(project, source) or lineage.empty(source)
        source_lineage.setdefault("events", []).append(
            lineage.event(
                project,
                "selective_promote",
                source=source,
                into=target,
                removed_from_source=list(plan.source_removals),
                **common,
            )
        )
        transaction.write(project.lineage_file(source), lineage.dumps(source_lineage))

        target_lineage = lineage.load(project, target) or lineage.empty(target)
        target_lineage.setdefault("events", []).append(
            lineage.event(project, "selective_promoted_into", **{"from": source}, target=target, **common)
        )
        transaction.write(project.lineage_file(target), lineage.dumps(target_lineage))

    link_notes = [link_note for who in (target, source) if (link_note := ensure_link(project, who))]
    changed = sorted(set([*plan.writes, *plan.deletes, project.lineage_file(source), project.lineage_file(target)]))
    notes = [text, *link_notes]
    rerun = [impact.name for impact in plan.impacts if impact.category == "adopt"]
    if rerun:
        notes.append(
            "Promotion updated definitions only (no jobs ran and no past results were modified). "
            "To inspect reruns: 'snakemake -n' in "
            + ", ".join(f"results/{analysis_name}" for analysis_name in rerun)
            + "."
        )
    notes.append("Changed paths:\n" + "\n".join(f"  {project.rel(changed_path)}" for changed_path in changed))
    return Outcome(
        f"Selectively promoted {len(plan.moves)} item(s) from {source} into {target}; {source} remains live (parent {plan.source_parent}).",
        changed=changed,
        commit_message=f"Selectively promote {source} -> {target}: {', '.join(unit.canonical_key for unit in plan.moves)}",
        notes=notes,
    ), 0


__all__ = [
    "SelectivePlan",
    "SelectiveRequest",
    "Selector",
    "VirtualFS",
    "build_request",
    "extract_declaration",
    "make_selective_plan",
    "merge_with_blocks",
    "promote_selective",
    "render_selective",
]
