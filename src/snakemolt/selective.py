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
from .promote import MISSING, _leaf_map, _leaves, _rename, _set_path
from .resolve import (
    RESERVED_KEYS,
    AnalysisFile,
    chain,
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


def _show(v) -> str:
    return "(unset)" if v is MISSING else json.dumps(v, default=str)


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

    sels: list[Selector] = []
    cfg_paths: list[tuple[str, ...]] = []
    for raw in configs:
        path = parse_pointer(raw)
        norm = pointer(path)
        for ex in cfg_paths:
            if path == ex:
                raise SnakemoltError(f"Duplicate config selector {norm!r}.")
            if path[:len(ex)] == ex or ex[:len(path)] == path:
                raise SnakemoltError(f"Overlapping config selectors {pointer(ex)!r} and {norm!r}.")
        cfg_paths.append(path)
        sels.append(Selector("config", raw, norm, path))

    seen_rules: set[str] = set()
    for raw in rules:
        from .scripts import check_rule_ident

        check_rule_ident(raw, "rule selector")
        if raw in seen_rules:
            raise SnakemoltError(f"Duplicate rule selector {raw!r}.")
        seen_rules.add(raw)
        sels.append(Selector("rule", raw, raw))

    seen_scripts: set[str] = set()
    for raw in scripts:
        from .scripts import check_rule_ident

        check_rule_ident(raw, "script selector")
        if raw in seen_scripts:
            raise SnakemoltError(f"Duplicate script selector {raw!r}.")
        seen_scripts.add(raw)
        sels.append(Selector("script", raw, raw))

    if not sels:
        raise SnakemoltError(
            "Selective promotion requires at least one selector (--config, --rule, or --script)."
        )
    return SelectiveRequest(source=source, target=target, selectors=tuple(sels))


# --- virtual filesystem overlay -----------------------------------------------------------


class VirtualFS:
    """In-memory overlay over a :class:`Project`, keeping empty files distinct from deletions."""

    def __init__(self, project: Project):
        self.project = project
        self.overlay: dict[Path, str | bytes | None] = {}
        self.modes: dict[Path, int] = {}
        self.mtimes: dict[Path, int] = {}

    def exists(self, path: Path) -> bool:
        p = Path(path)
        if p in self.overlay:
            return self.overlay[p] is not None
        return p.is_file()

    def read_text(self, path: Path) -> str:
        p = Path(path)
        if p in self.overlay:
            val = self.overlay[p]
            if val is None:
                raise SnakemoltError(f"File removed in virtual plan: {self.project.rel(p)}")
            return val.decode("utf-8") if isinstance(val, bytes) else val
        return p.read_text()

    def read_bytes(self, path: Path) -> bytes:
        p = Path(path)
        if p in self.overlay:
            val = self.overlay[p]
            if val is None:
                raise SnakemoltError(f"File removed in virtual plan: {self.project.rel(p)}")
            return val if isinstance(val, bytes) else val.encode("utf-8")
        return p.read_bytes()

    def write_text(self, path: Path, text: str) -> None:
        self.overlay[Path(path)] = text

    def write_bytes(self, path: Path, data: bytes, *, mode: int | None = None,
                    mtime_ns: int | None = None) -> None:
        p = Path(path)
        self.overlay[p] = data
        if mode is not None:
            self.modes[p] = mode
        if mtime_ns is not None:
            self.mtimes[p] = mtime_ns

    def delete(self, path: Path) -> None:
        self.overlay[Path(path)] = None

    def loader(self):
        def _load(proj: Project, name: str) -> AnalysisFile:
            f = proj.analysis_file(name)
            if f in self.overlay:
                val = self.overlay[f]
                if val is None:
                    raise SnakemoltError(f"Analysis {name!r} does not exist.")
                txt = val.decode("utf-8") if isinstance(val, bytes) else val
                return parse_analysis(name, yamlio.loads(txt, source=proj.rel(f)), proj.rel(f))
            return read_analysis(proj, name)

        return _load

    def rule_texts(self) -> dict[Path, str | None]:
        out: dict[Path, str | None] = {}
        for p, val in self.overlay.items():
            if p.suffix == ".smk":
                if val is None:
                    out[p] = None
                else:
                    out[p] = val.decode("utf-8") if isinstance(val, bytes) else val
        return out

    def writes(self) -> dict[Path, str | bytes]:
        return {p: v for p, v in self.overlay.items() if v is not None}

    def deletes(self) -> list[Path]:
        return sorted(p for p, v in self.overlay.items() if v is None)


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
        prev = lines[start - 2]
        if not prev.strip() or not prev.lstrip().startswith("#"):
            break
        if prev.startswith(overrides.FROZEN_BLOCK_START) or prev.startswith(overrides.FROZEN_BLOCK_END):
            break
        start -= 1

    end_excl, keep_through = overrides._statement_end(lines, decl_line)
    if end_excl is None:
        raise SnakemoltError(f"Cannot safely tokenize statement at line {decl_line}.")
    # Stop before any frozen block delimiter if encountered inside lines.
    stop = min(end_excl, len(lines))
    for i in range(decl_line, stop):
        if lines[i].startswith(overrides.FROZEN_BLOCK_START) or lines[i].startswith(overrides.FROZEN_BLOCK_END):
            stop = i
            break
    min_stop = max(decl_line, keep_through) if keep_through is not None else decl_line
    while stop > min_stop and (not lines[stop - 1].strip() or lines[stop - 1].lstrip().startswith("#")):
        stop -= 1

    def _join(a: int, b: int) -> str:
        chunk = "".join(lines_keep[a:b])
        return chunk if (not chunk or chunk.endswith("\n")) else chunk + "\n"

    htxt = _join(start - 1, decl_line - 1)
    btxt = _join(decl_line - 1, stop)
    return DeclSpan(
        start_line=start,
        decl_line=decl_line,
        end_line=stop + 1,  # 1-based exclusive
        header_text=htxt,
        body_text=btxt,
        text=htxt + btxt,
    )


def _remove_spans(text: str, spans: list[DeclSpan], analysis: str) -> str:
    """Remove non-overlapping ``DeclSpan`` ranges, keeping surviving lines byte-for-byte."""
    lines = text.splitlines(keepends=True)
    for sp in sorted(spans, key=lambda s: s.start_line, reverse=True):
        a = sp.start_line - 1
        b = sp.end_line - 1
        del lines[a:b]
        # Collapse extra blank lines immediately around the deleted span (leave at most one).
        while a < len(lines) and a > 0 and not lines[a].strip() and not lines[a - 1].strip():
            del lines[a]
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
    i = 1
    while i < len(lines):
        raw = lines[i]
        s = raw.strip()
        if not s or s.startswith("#"):
            i += 1
            continue
        ind = len(raw) - len(raw.lstrip())
        if ind == 0:
            return None
        if body_indent is None:
            body_indent = ind
        elif ind != body_indent:
            return None
        m = _DIRECTIVE_LINE_RE.match(raw)
        if not m:
            return None
        dname = m.group("name")
        rest = m.group("rest")
        if dname in _CONTROL_KEYWORDS or dname in seen:
            return None
        seen.add(dname)
        chunk = [raw]
        j = i + 1
        in_triple: str | None = None
        for q in ('"""', "'''"):
            if raw.count(q) % 2 == 1:
                in_triple = q
        while j < len(lines):
            nxt = lines[j]
            if in_triple:
                chunk.append(nxt)
                if in_triple in nxt:
                    in_triple = None
                j += 1
                continue
            ns = nxt.strip()
            if not ns:
                chunk.append(nxt)
                j += 1
                continue
            if ns.startswith("#"):
                if len(nxt) - len(nxt.lstrip()) > body_indent:
                    chunk.append(nxt)
                    j += 1
                    continue
                break
            if len(nxt) - len(nxt.lstrip()) <= body_indent:
                break
            for q in ('"""', "'''"):
                if nxt.count(q) % 2 == 1:
                    in_triple = q
            chunk.append(nxt)
            j += 1
        while len(chunk) > 1 and not chunk[-1].strip():
            chunk.pop()
        directives.append((dname, chunk, rest))
        i = j
    if body_indent is None or not directives:
        return None
    return header, body_indent, directives


def _directive_has_comments(dlines: list[str]) -> bool:
    src = "\n".join(dlines) + "\n"
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                return True
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return True
    return False


def _parse_params_keywords(dlines: list[str], rest: str) -> dict[str, str] | None:
    """Parse a ``params:`` directive if it consists solely of keyword ``name=expr`` entries."""
    if _directive_has_comments(dlines):
        return None
    parts = [rest.strip()] if rest.strip() else []
    # Raw lines: stripping them would change the text of multi-line strings.
    parts.extend(dlines[1:])
    joined = "\n".join(parts)
    wrapper = f"_f(\n{joined}\n)"
    try:
        tree = ast.parse(wrapper, mode="eval")
    except SyntaxError:
        return None
    call = tree.body
    if not isinstance(call, ast.Call) or call.args:
        return None
    out: dict[str, str] = {}
    for kw in call.keywords:
        if kw.arg is None:
            return None  # **kwargs not merged
        seg = ast.get_source_segment(wrapper, kw.value)
        if seg is None:
            return None
        out[kw.arg] = seg.strip()
    return out


def merge_with_blocks(base_block: str, over_block: str) -> str | None:
    """Merge a stacked child ``use rule ... with:`` block onto its parent's ``with:`` block.

    Supports disjoint directives, single-value scalar directives (``threads``, ``priority``,
    ``message``, ``retries``, ``group``, ``cache``, ``handover``), and pure-keyword ``params:``.
    Returns ``None`` whenever a merge would be ambiguous or drop comments/control flow.
    """
    bp = _parse_with_directives(base_block)
    op = _parse_with_directives(over_block)
    if bp is None or op is None:
        return None
    base_header, base_indent, base_dirs = bp
    _over_header, over_indent, over_dirs = op
    # The parser skips comment lines between directives; merging would silently drop them.
    # Only the override stub's own hints may go: they carry nothing of the user's.
    for block, indent in ((base_block, base_indent), (over_block, over_indent)):
        for line in block.splitlines()[1:]:
            if (line.strip().startswith("#") and len(line) - len(line.lstrip()) <= indent
                    and not overrides.is_stub_hint(line)):
                return None

    def _reindent(dlines: list[str], from_ind: int, to_ind: int) -> list[str]:
        if from_ind == to_ind:
            return list(dlines)
        out = []
        pad = " " * to_ind
        for l in dlines:
            if not l.strip():
                out.append("")
            elif len(l) - len(l.lstrip()) >= from_ind:
                out.append(pad + l[from_ind:])
            else:
                out.append(l)
        return out

    merged: dict[str, tuple[list[str], str]] = {name: (list(ls), rest) for name, ls, rest in base_dirs}
    order = [name for name, _, _ in base_dirs]
    for dname, ov_lines, ov_rest in over_dirs:
        if dname not in merged:
            merged[dname] = (_reindent(ov_lines, over_indent, base_indent), ov_rest)
            order.append(dname)
        elif dname == "params":
            b_lines, b_rest = merged[dname]
            bk = _parse_params_keywords(b_lines, b_rest)
            ok = _parse_params_keywords(ov_lines, ov_rest)
            if bk is None or ok is None:
                return None
            combined = {**bk, **ok}
            pad = " " * base_indent
            inner = " " * (base_indent + 4)
            rendered = [f"{pad}params:"] + [f"{inner}{k}={v}," for k, v in combined.items()]
            merged[dname] = (rendered, "")
        elif dname in _SINGLE_VALUE_DIRECTIVES:
            b_lines, _ = merged[dname]
            if _directive_has_comments(b_lines) or _directive_has_comments(ov_lines):
                return None
            merged[dname] = (_reindent(ov_lines, over_indent, base_indent), ov_rest)
        else:
            return None

    out_lines = [base_header]
    for dname in order:
        out_lines.extend(merged[dname][0])
    return "\n".join(out_lines) + "\n"


def _top_level_symbols(text: str) -> tuple[dict[str, int], list[int]]:
    """Return ``(symbol_name -> line, include_lines)`` for top-level Python statements in ``text``."""
    symbols: dict[str, int] = {}
    includes: list[int] = []
    source = text if text.endswith("\n") else text + "\n"
    level = 0
    depth = 0
    stmt: list[tokenize.TokenInfo] = []

    def flush():
        if not stmt:
            return
        first = stmt[0]
        if first.type != tokenize.NAME:
            return
        kw = first.string
        if kw == "include" and len(stmt) >= 2 and stmt[1].string == ":":
            includes.append(first.start[0])
            return
        if kw in ("def", "class") and len(stmt) >= 2 and stmt[1].type == tokenize.NAME:
            symbols.setdefault(stmt[1].string, stmt[1].start[0])
            return
        if kw == "async" and len(stmt) >= 3 and stmt[1].string == "def" and stmt[2].type == tokenize.NAME:
            symbols.setdefault(stmt[2].string, stmt[2].start[0])
            return
        if kw == "import":
            i = 1
            while i < len(stmt):
                if stmt[i].type == tokenize.NAME:
                    name = stmt[i].string
                    ln = stmt[i].start[0]
                    # Skip dotted tail
                    while i + 2 < len(stmt) and stmt[i + 1].string == ".":
                        i += 2
                    if i + 2 < len(stmt) and stmt[i + 1].string == "as" and stmt[i + 2].type == tokenize.NAME:
                        name = stmt[i + 2].string
                        i += 2
                    symbols.setdefault(name, ln)
                i += 1
            return
        if kw == "from":
            try:
                imp_idx = next(i for i, t in enumerate(stmt) if t.type == tokenize.NAME and t.string == "import")
            except StopIteration:
                return
            i = imp_idx + 1
            while i < len(stmt):
                if stmt[i].type == tokenize.NAME:
                    name = stmt[i].string
                    ln = stmt[i].start[0]
                    if i + 2 < len(stmt) and stmt[i + 1].string == "as" and stmt[i + 2].type == tokenize.NAME:
                        name = stmt[i + 2].string
                        i += 2
                    symbols.setdefault(name, ln)
                i += 1
            return
        if kw not in _SNAKEMAKE_KEYWORDS and kw not in _CONTROL_KEYWORDS:
            # Look for simple top-level assignment `x = ...` or `x: T = ...`
            for j, t in enumerate(stmt[1:], 1):
                if t.string == "=" and (j == 1 or stmt[1].string == ":"):
                    symbols.setdefault(kw, first.start[0])
                    break

    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.INDENT:
                if level == 0:
                    flush()
                    stmt = []
                level += 1
                continue
            if tok.type == tokenize.DEDENT:
                level = max(0, level - 1)
                continue
            if tok.type == tokenize.NEWLINE:
                if level == 0 and depth == 0:
                    flush()
                    stmt = []
                continue
            if tok.type in (tokenize.NL, tokenize.COMMENT, tokenize.ENCODING, tokenize.ENDMARKER):
                continue
            if tok.type == tokenize.OP:
                if tok.string in "([{":
                    depth += 1
                elif tok.string in ")]}":
                    depth = max(0, depth - 1)
            if level == 0:
                stmt.append(tok)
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
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.NEWLINE:
                opens_block = statement in (["ruleorder", ":"], ["localrules", ":"])
                statement.clear()
                continue
            if tok.type == tokenize.INDENT:
                in_block, opens_block = opens_block, False
                continue
            if tok.type == tokenize.DEDENT:
                in_block = False
                continue
            if tok.type == tokenize.COMMENT:
                m = _SUPERSEDES_RE.match(tok.string)
                if m and m.group(1) in names:
                    hits.append((m.group(1), tok.start[0] + line_offset))
                continue
            if tok.type in (tokenize.NL, tokenize.ENCODING, tokenize.ENDMARKER):
                continue
            opens_block = False
            if tok.type == tokenize.NAME and tok.string in names:
                if (in_block
                        or statement in (["rule"], ["checkpoint"], ["use", "rule"])
                        or (statement[:2] == ["use", "rule"] and statement[-1] == "as")
                        or statement[-2:] in (["rules", "."], ["checkpoints", "."])
                        or statement[:2] in (["ruleorder", ":"], ["localrules", ":"])):
                    hits.append((tok.string, tok.start[0] + line_offset))
            statement.append(tok.string)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return hits


def _scan_block_dependencies(body_text: str, base_line: int) -> dict:
    """Inspect a rule statement's tokens (outside strings/comments) for dependencies and constructs."""
    source = body_text if body_text.endswith("\n") else body_text + "\n"
    tokens: list[tokenize.TokenInfo] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type not in (tokenize.NL, tokenize.COMMENT, tokenize.ENCODING, tokenize.ENDMARKER,
                                tokenize.INDENT, tokenize.DEDENT, tokenize.NEWLINE):
                tokens.append(tok)
    except (tokenize.TokenError, IndentationError, SyntaxError) as e:
        return {"error": f"cannot tokenize rule body near line {base_line}: {e}"}

    dynamic: list[tuple[str, int]] = []
    rule_refs: list[tuple[str, int]] = []
    config_paths: list[tuple[tuple[str, ...], int]] = []
    used_names: list[tuple[str, int]] = []
    private_strings: list[tuple[str, int]] = []

    # Skip first line (the `rule foo:` or `use rule a as b with:` header).
    n = len(tokens)
    lambda_params: set[str] = set()
    i = 0
    while i < n:
        tok = tokens[i]
        ln = tok.start[0] + base_line - 1
        if tok.type == tokenize.STRING:
            private_strings.append((tok.string, ln))
            i += 1
            continue
        if tok.start[0] == 1:
            i += 1
            continue
        if tok.type == tokenize.NAME:
            prev = tokens[i - 1] if i > 0 else None
            nxt = tokens[i + 1] if i + 1 < n else None
            if tok.string == "lambda":
                j = i + 1
                while j < n and tokens[j].string != ":":
                    if tokens[j].type == tokenize.NAME and tokens[j].string != "lambda":
                        lambda_params.add(tokens[j].string)
                    j += 1
                i += 1
                continue
            if tok.string in _DYNAMIC_NAMES and nxt and nxt.string == "(":
                dynamic.append((tok.string, ln))
            if tok.string in ("getattr", "setattr", "hasattr") and i + 2 < n and nxt.string == "(" and tokens[i + 2].string in ("rules", "checkpoints"):
                dynamic.append((f"{tok.string}({tokens[i + 2].string}, ...)", ln))
            if tok.string in ("rules", "checkpoints"):
                if nxt and nxt.string == "." and i + 2 < n and tokens[i + 2].type == tokenize.NAME:
                    rule_refs.append((tokens[i + 2].string, ln))
                elif nxt and nxt.string == "[":
                    dynamic.append((f"{tok.string}[...]", ln))
            if tok.string == "config" and (prev is None or prev.string != "."):
                path: list[str] = []
                j = i + 1
                while j + 2 < n and tokens[j].string == "[" and tokens[j + 1].type == tokenize.STRING and tokens[j + 2].string == "]":
                    try:
                        key = ast.literal_eval(tokens[j + 1].string)
                    except (ValueError, SyntaxError):
                        break
                    if isinstance(key, str):
                        path.append(key)
                    j += 3
                if path:
                    config_paths.append((tuple(path), ln))
                elif (j + 3 < n and tokens[j].string == "." and tokens[j + 1].string == "get"
                      and tokens[j + 2].string == "(" and tokens[j + 3].type == tokenize.STRING):
                    # Only treat 1-arg config.get("k") without default as required.
                    if j + 4 < n and tokens[j + 4].string == ")":
                        try:
                            key = ast.literal_eval(tokens[j + 3].string)
                        except (ValueError, SyntaxError):
                            key = None
                        if isinstance(key, str):
                            config_paths.append(((key,), ln))
            is_attr = prev is not None and prev.string == "."
            is_kwarg = nxt is not None and nxt.string == "="
            is_directive = nxt is not None and nxt.string == ":"
            if (not is_attr and not is_kwarg and not is_directive
                    and tok.string not in _SNAKEMAKE_KEYWORDS and tok.string not in lambda_params):
                used_names.append((tok.string, ln))
        i += 1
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
        for k, v in data.items():
            out |= _empty_map_paths(v, path + (k,))
    return out


def _delete_and_prune(data: dict, path: tuple[str, ...], pre_existing_empty: set[tuple[str, ...]]) -> None:
    cur: dict = data
    stack: list[tuple[dict, str, tuple[str, ...]]] = []
    for i, k in enumerate(path[:-1]):
        stack.append((cur, k, path[: i + 1]))
        cur = cur[k]
    del cur[path[-1]]
    for parent, k, anc_path in reversed(stack):
        if anc_path[0] in RESERVED_KEYS:
            break
        if isinstance(parent.get(k), dict) and not parent[k] and anc_path not in pre_existing_empty:
            del parent[k]
        else:
            break


def _config_lookup_detail(data: dict, path: tuple[str, ...]) -> tuple[str, object, str | None]:
    """Walk ``path`` in ``data``.

    Returns ``("found", val, None)``, ``("list_index", None, parent_ptr)``,
    ``("scalar_parent", None, parent_ptr)``, or ``("missing", None, None)``.
    """
    cur: object = data
    for i, seg in enumerate(path):
        if isinstance(cur, list):
            return "list_index", None, pointer(path[:i])
        if not isinstance(cur, dict):
            return "scalar_parent", None, pointer(path[:i])
        if seg not in cur:
            return "missing", None, None
        cur = cur[seg]
    return "found", cur, None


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
        return bool(self.blocked) or any(u.status == "blocked" for u in self.units)

    @property
    def moves(self) -> list[UnitPlan]:
        return [u for u in self.units if u.status == "move"]

    @property
    def redundants(self) -> list[UnitPlan]:
        return [u for u in self.units if u.status == "redundant"]


# --- baseline resolution ------------------------------------------------------------------


class _BaselineResolver:
    def __init__(self, project: Project, source: str, target: str, edge_chain: list[str],
                 source_lin: dict, target_lin: dict):
        self.project = project
        self.source = source
        self.target = target
        self.edge_chain = edge_chain
        self.source_lin = source_lin
        self.target_lin = target_lin
        self.derived = source_lin.get("derived") or {}
        self.base_obj = self.derived.get("baseline") or {}
        self._legacy_cache: dict[bool, tuple[dict | None, str | None]] = {}

    def _from_paired_transfer(self, kind: SelectorKind, key: str) -> tuple[dict | None, str | None]:
        t_events = {
            ev.get("transfer_id"): ev
            for ev in (self.target_lin.get("events") or [])
            if isinstance(ev, dict) and ev.get("type") == "selective_promoted_into" and ev.get("transfer_id")
        }
        for ev in reversed(self.source_lin.get("events") or []):
            if not isinstance(ev, dict) or ev.get("type") != "selective_promote":
                continue
            if ev.get("into") != self.target:
                continue
            tid = ev.get("transfer_id")
            tev = t_events.get(tid)
            if not tid or tev is None:
                continue
            if tev.get("from") != self.source or tev.get("target") != self.target:
                continue
            if ev.get("chain") != self.edge_chain or tev.get("chain") != self.edge_chain:
                continue
            s_item = next(
                (it for it in (ev.get("items") or [])
                 if isinstance(it, dict) and it.get("kind") == kind and it.get("selector") == key),
                None,
            )
            t_item = next(
                (it for it in (tev.get("items") or [])
                 if isinstance(it, dict) and it.get("kind") == kind and it.get("selector") == key),
                None,
            )
            if s_item is None or t_item is None:
                continue
            sa, ta = s_item.get("after_target"), t_item.get("after_target")
            if isinstance(sa, dict) and isinstance(ta, dict) and yamlio.values_equal(sa, ta):
                return sa, f"transfer:{tid}"
        return None, None

    def _from_evidence(self) -> tuple[dict | None, dict | None]:
        if self.base_obj.get("evidence_version") != lineage.EVIDENCE_VERSION:
            return None, None
        ev = self.base_obj.get("evidence")
        if not isinstance(ev, dict):
            return None, None
        anc = (ev.get("ancestors") or {}).get(self.target)
        shared = ev.get("shared_rules")
        if isinstance(anc, dict) and isinstance(shared, dict):
            return anc, shared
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
                    self.base_obj.get("chain"),
                    self.base_obj.get("overrides"),
                    need_code=need_code,
                )
        return self._legacy_cache[need_code]

    def _commit12(self) -> str:
        return str(self.derived.get("project_commit"))[:12]

    def _settle(self, item: str, git_state: dict | None, ev_state: dict | None, same) -> tuple[dict | None, str | None, str | None]:
        """Prefer the derivation commit; stored evidence must agree with it, and is used alone only
        when the commit cannot be read (missing after a rewrite, no repository)."""
        if git_state is not None:
            if ev_state is not None:
                if not same(git_state, ev_state):
                    return None, None, (
                        f"the derivation evidence in {self.project.rel(self.project.lineage_file(self.source))} "
                        f"disagrees with commit {self._commit12()} for {item} "
                        f"(evidence {json.dumps(ev_state, default=str, sort_keys=True)}, "
                        f"commit {json.dumps(git_state, default=str, sort_keys=True)}); cannot verify the baseline"
                    )
                return git_state, "derived", None
            return git_state, f"legacy_git:{self._commit12()}", None
        if ev_state is not None:
            return ev_state, "derived", None
        return None, None, None

    def config_baseline(self, path: tuple[str, ...]) -> tuple[dict | None, str | None, str | None]:
        """Return ``(state, source_label, error)`` where state is ``{present, value, origin}``."""
        norm = pointer(path)
        tr, src = self._from_paired_transfer("config", norm)
        if tr is not None:
            return tr, src, None
        ev_state = None
        anc, _shared = self._from_evidence()
        if anc is not None:
            cfg = lineage.ancestor_config_from_evidence(self.base_obj, anc)
            if cfg is not None:
                val = get_path(cfg, path, MISSING)
                origins = anc.get("origins") or {}
                ev_state = {"present": val is not MISSING, "value": None if val is MISSING else copy.deepcopy(val),
                            "origin": origins.get(norm) if val is not MISSING else None}
        git_state = None
        rec, err = self._from_legacy(need_code=False)
        if rec is not None:
            rcfg = rec["ancestor"]["config"]
            rval = get_path(rcfg, path, MISSING)
            if self.target == self.derived.get("parent") and isinstance(self.base_obj.get("config"), dict):
                bval = get_path(self.base_obj["config"], path, MISSING)
                if not yamlio.values_equal(rval, bval):
                    return None, None, (
                        f"reconstructed value at commit {self._commit12()} "
                        "disagrees with recorded baseline.config"
                    )
            git_state = {"present": rval is not MISSING, "value": None if rval is MISSING else copy.deepcopy(rval),
                         "origin": (rec["ancestor"].get("origins") or {}).get(norm) if rval is not MISSING else None}
        state, label, mismatch = self._settle(
            f"config {norm}", git_state, ev_state,
            lambda a, b: a["present"] == b["present"] and yamlio.values_equal(a["value"], b["value"])
            and a["origin"] == b["origin"],
        )
        if state is not None or mismatch is not None:
            return state, label, mismatch
        if self.target == self.derived.get("parent") and isinstance(self.base_obj.get("config"), dict):
            bval = get_path(self.base_obj["config"], path, MISSING)
            return (
                {"present": bval is not MISSING, "value": None if bval is MISSING else copy.deepcopy(bval),
                 "origin": None},
                "legacy_derived_config",
                None,
            )
        return None, None, f"missing verified baseline for {self.target!r} ({err})"

    def rule_baseline(self, root: str, rule_kind: str, target_rule_name: str) -> tuple[dict | None, str | None, str | None]:
        tr, src = self._from_paired_transfer("rule", root)
        if tr is not None:
            return tr, src, None
        ev_state = None
        anc, shared = self._from_evidence()
        if anc is not None and shared is not None:
            if rule_kind == "override":
                ev_state = {"kind": "override",
                            "versions": copy.deepcopy((anc.get("rule_versions") or {}).get(root, [])),
                            "shared": copy.deepcopy(shared.get(root))}
            else:
                ev_state = {"kind": "added",
                            "added": copy.deepcopy((anc.get("added_rules") or {}).get(target_rule_name))}
        git_state = None
        rec, err = self._from_legacy(need_code=True)
        if rec is not None:
            r_anc = rec["ancestor"]
            r_shared = rec["shared_rules"]
            if rule_kind == "override":
                if root not in r_shared and rec.get("submodule_dirs"):
                    if ev_state is not None:
                        return ev_state, "derived", None  # the commit cannot show submodule rules
                    return None, None, (
                        f"shared rule {root!r} cannot be verified from legacy commit "
                        f"(submodules present: {', '.join(rec['submodule_dirs'])})"
                    )
                git_state = {"kind": "override",
                             "versions": copy.deepcopy((r_anc.get("rule_versions") or {}).get(root, [])),
                             "shared": copy.deepcopy(r_shared.get(root))}
            else:
                git_state = {"kind": "added",
                             "added": copy.deepcopy((r_anc.get("added_rules") or {}).get(target_rule_name))}

        def same(a: dict, b: dict) -> bool:
            if a["kind"] == "added":
                return yamlio.values_equal(a["added"], b["added"])
            sa, sb = a.get("shared") or {}, b.get("shared") or {}
            return (yamlio.values_equal(a["versions"], b["versions"])
                    and sa.get("file") == sb.get("file") and sa.get("fingerprint") == sb.get("fingerprint"))

        state, label, mismatch = self._settle(f"rule {root}", git_state, ev_state, same)
        if state is not None or mismatch is not None:
            return state, label, mismatch
        return None, None, f"missing verified rule baseline for {self.target!r} ({err})"

    @staticmethod
    def _script_state(anc: dict, shared: dict, root: str) -> dict | None:
        if root in (anc.get("scripts") or {}):
            return copy.deepcopy(anc["scripts"][root])
        sr = shared.get(root)
        if isinstance(sr, dict) and isinstance(sr.get("script"), dict):
            return {"owner": "shared", **copy.deepcopy(sr["script"])}
        return None

    def script_baseline(self, root: str) -> tuple[dict | None, str | None, str | None]:
        tr, src = self._from_paired_transfer("script", root)
        if tr is not None:
            return tr, src, None
        ev_state = None
        ev_present = False
        anc, shared = self._from_evidence()
        if anc is not None and shared is not None:
            ev_present = True
            ev_state = self._script_state(anc, shared, root)
        git_state = None
        rec, err = self._from_legacy(need_code=True)
        if rec is not None:
            git_state = self._script_state(rec["ancestor"], rec["shared_rules"], root)
            if git_state is None and ev_state is None:
                return None, None, (
                    f"cannot verify historical script identity for {root!r} from commit {self._commit12()}"
                )
            if git_state is None:
                return None, None, (
                    f"the derivation evidence records a script for {root!r} that commit {self._commit12()} "
                    "does not show; cannot verify the baseline"
                )
            if ev_present and ev_state is None:
                return None, None, (
                    f"commit {self._commit12()} shows a script for {root!r} that the derivation evidence "
                    "does not record; cannot verify the baseline"
                )
        state, label, mismatch = self._settle(
            f"script {root}", git_state, ev_state,
            lambda a, b: a.get("owner") == b.get("owner") and a.get("sha256") == b.get("sha256"),
        )
        if state is not None or mismatch is not None:
            return state, label, mismatch
        if ev_present:
            return None, None, f"derivation evidence for {self.target!r} has no verified script identity for {root!r}"
        return None, None, f"missing verified script baseline for {self.target!r} ({err})"


# --- target validation --------------------------------------------------------------------


def _validate_target_and_chain(project: Project, source: str, req_target: str | None) -> tuple[AnalysisFile, str, list[AnalysisFile], dict, dict]:
    if not project.exists(source):
        raise SnakemoltError(
            f"Source analysis {source!r} does not exist (no exact match for {project.rel(project.analysis_file(source))})."
        )
    own = read_analysis(project, source)
    if own.frozen:
        raise SnakemoltError(f"{source!r} is frozen; only live analyses can be selectively promoted.")
    if own.parent is None:
        raise SnakemoltError(
            f"{source!r} has no parent. Promoting into config/defaults.yaml is not supported."
        )
    target = req_target if req_target is not None else own.parent
    if target in RESERVED_NAMES:
        raise SnakemoltError(f"Cannot selectively promote into reserved target {target!r}.")
    if target == source:
        raise SnakemoltError(f"Cannot selectively promote {source!r} into itself.")
    if not project.exists(target):
        raise SnakemoltError(
            f"Target analysis {target!r} does not exist (check exact spelling for {project.rel(project.analysis_file(target))})."
        )
    tfile = read_analysis(project, target)
    if tfile.frozen:
        raise SnakemoltError(
            f"Target analysis {target!r} is frozen; selective promotion requires a live ancestor."
        )
    src_chain = chain(project, source)
    names = [f.name for f in src_chain]
    if target not in names:
        # Explain frozen boundary or descendant if applicable.
        if src_chain[0].frozen:
            cur = src_chain[0].frozen_from
            seen = {src_chain[0].name}
            while cur and cur not in seen:
                if cur == target:
                    raise SnakemoltError(
                        f"Cannot promote {source!r} to {target!r}: path crosses frozen boundary at {src_chain[0].name!r}."
                    )
                seen.add(cur)
                try:
                    cf = read_analysis(project, cur)
                    cur = cf.frozen_from if cf.frozen else cf.parent
                except SnakemoltError:
                    break
        try:
            t_chain = [f.name for f in chain(project, target)]
            if source in t_chain:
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
    t_idx = names.index(target)
    edge_chain = src_chain[t_idx:]
    if any(f.frozen for f in edge_chain):
        frozen_names = [f.name for f in edge_chain if f.frozen]
        raise SnakemoltError(
            f"Cannot traverse frozen analysis ({', '.join(frozen_names)}) between {source!r} and {target!r}."
        )
    # Verify every traversed live edge against recorded parentage.
    source_lin: dict | None = None
    for f in edge_chain[1:]:
        lf = project.lineage_file(f.name)
        if not project.exact_exists(lf):
            raise SnakemoltError(
                f"Cannot verify live edge {f.parent} -> {f.name}: missing {project.rel(lf)} "
                "(only analyses created with 'snakemolt derive' have recorded parentage)."
            )
        lin = lineage.load(project, f.name)
        if not isinstance(lin, dict) or lin.get("analysis") != f.name:
            raise SnakemoltError(
                f"Lineage file {project.rel(lf)} does not match analysis {f.name!r}."
            )
        der = lin.get("derived") or {}
        if der.get("parent") != f.parent:
            raise SnakemoltError(
                f"Cannot verify live edge {f.parent} -> {f.name}: {project.rel(project.analysis_file(f.name))} "
                f"sets parent {f.parent!r}, but {project.rel(lf)} records derived parent {der.get('parent')!r}."
            )
        if f.name == source:
            source_lin = lin
    target_lin = lineage.load(project, target) or {}
    return own, target, edge_chain, source_lin or {}, target_lin


# --- planning -----------------------------------------------------------------------------


def _record_hash(hashes: dict[Path, str | None], path: Path) -> None:
    p = Path(path)
    if p not in hashes:
        hashes[p] = file_digest(p)


def _check_exact_dest(project: Project, path: Path) -> str | None:
    if os.path.lexists(path) and not project.exact_exists(path):
        return f"Case-only filename mismatch at destination {project.rel(path)}; check exact spelling."
    return None


def _compute_unified_diff(project: Project, path: Path, new_val: str | bytes | None) -> str:
    rel = project.rel(path)
    existed = path.is_file()
    if new_val is None:
        if not existed:
            return ""
        raw = path.read_bytes()
        try:
            old_lines = raw.decode("utf-8").splitlines(keepends=True)
        except UnicodeDecodeError:
            return f"--- a/{rel}\n+++ /dev/null\n(binary file deleted, {len(raw)} bytes)\n"
        return "".join(difflib.unified_diff(old_lines, [], fromfile=f"a/{rel}", tofile="/dev/null"))
    if isinstance(new_val, bytes):
        try:
            new_text = new_val.decode("utf-8")
        except UnicodeDecodeError:
            old_len = path.stat().st_size if existed else 0
            return f"--- {'a/' + rel if existed else '/dev/null'}\n+++ b/{rel}\n(binary file, {old_len} -> {len(new_val)} bytes)\n"
    else:
        new_text = new_val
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


def make_selective_plan(project: Project, req: SelectiveRequest) -> SelectivePlan:
    """Build a complete, read-only selective promotion plan in memory."""
    own, target, edge_chain, source_lin, target_lin = _validate_target_and_chain(
        project, req.source, req.target,
    )
    source = req.source
    edge_names = [f.name for f in edge_chain]
    intermediates = edge_names[1:-1]  # strictly between target and source
    plan = SelectivePlan(
        request=req,
        source=source,
        target=target,
        source_parent=own.parent,
        edge_chain=edge_names,
    )
    vfs = VirtualFS(project)
    hashes = plan.input_hashes

    cres = resolve(project, source)
    tres = resolve(project, target)
    cplan = overrides.plan(project, cres)
    tplan = overrides.plan(project, tres)
    if cplan.problems:
        plan.blocked += [f"{source}'s rule overrides: {x}" for x in cplan.problems]
    if tplan.problems:
        plan.blocked += [f"{target}'s rule overrides: {x}" for x in tplan.problems]

    for p in (*files_read_by(project, cres), *files_read_by(project, tres),
              *(project.lineage_file(n) for n in edge_names),
              *schema.schema_files(project)):
        _record_hash(hashes, p)

    try:
        c_own_scripts = scripts.load_manifest(project, source)
        t_own_scripts = scripts.load_manifest(project, target)
        c_eff_scripts = scripts.resolve_bindings(project, cres)
        t_eff_scripts = scripts.resolve_bindings(project, tres)
    except SnakemoltError as e:
        plan.blocked.append(str(e))
        c_own_scripts, t_own_scripts, c_eff_scripts, t_eff_scripts = {}, {}, {}, {}

    plan.blocked += [f"{source}'s private scripts: {x}" for x in scripts.check_supersedes_compat(cplan, c_eff_scripts, cres)]
    plan.blocked += [f"{target}'s private scripts: {x}" for x in scripts.check_supersedes_compat(tplan, t_eff_scripts, tres)]

    shared_catalog, shared_ambiguous = scripts.shared_rules_catalog(project)
    shared_evidence_now = scripts.shared_rules_evidence(project)
    for info in shared_catalog.values():
        _record_hash(hashes, project.root / info.rel)
        if info.script_rel:
            _record_hash(hashes, project.root / info.script_rel)

    baselines = _BaselineResolver(project, source, target, edge_names, source_lin, target_lin)

    scfg_path = project.analysis_file(source)
    tcfg_path = project.analysis_file(target)
    sraw = yamlio.load(scfg_path)
    traw = yamlio.load(tcfg_path)
    pre_existing_empty = _empty_map_paths(sraw)

    srules_path = project.rules_file(source)
    trules_path = project.rules_file(target)
    srules_text = srules_path.read_text() if srules_path.is_file() else ""
    trules_text = trules_path.read_text() if trules_path.is_file() else ""
    s_copied = overrides.copied_ranges(srules_text) if srules_text else []

    from .lifecycle import known_rules

    all_known_shared = known_rules(project) | set(shared_catalog)
    target_defined = {v.name for vs in tplan.versions.values() for v in vs} | {r for r, _, _ in tplan.new_rules}

    # --- 1. Resolve each selector & run baseline 3-way check ------------------------------
    seen_canon_rules: dict[str, str] = {}
    seen_canon_scripts: dict[str, str] = {}

    for sel in req.selectors:
        if sel.kind == "config":
            assert sel.path is not None
            path = sel.path
            norm = sel.key
            kind_res, val, detail_ptr = _config_lookup_detail(own.data, path)
            if kind_res == "list_index":
                plan.units.append(UnitPlan(
                    sel, norm, "blocked",
                    f"Config pointer {norm!r} indexes into a list at {detail_ptr!r}; select the whole list instead.",
                ))
                continue
            if kind_res == "scalar_parent":
                plan.units.append(UnitPlan(
                    sel, norm, "blocked",
                    f"Config pointer {norm!r} cannot descend through non-mapping value at {detail_ptr!r} in {source}.",
                ))
                continue
            if kind_res == "missing":
                eff_kind, _ev, eff_ptr = _config_lookup_detail(cres.config, path)
                if eff_kind == "list_index":
                    msg = f"Config pointer {norm!r} indexes into a list at {eff_ptr!r}; select the whole list instead."
                elif eff_kind == "found":
                    origin = cres.origins.get(path, "an ancestor or defaults")
                    msg = f"Config pointer {norm!r} is inherited ({origin}), not explicitly owned by {source}."
                else:
                    msg = f"Config pointer {norm!r} is not set in {source}."
                plan.units.append(UnitPlan(sel, norm, "blocked", msg))
                continue
            if isinstance(val, dict):
                leaves = sorted(pointer(path + lp) for lp, _ in _leaves(val))
                if leaves:
                    msg = (
                        f"Config pointer {norm!r} addresses a mapping, not a leaf value. "
                        f"Select individual leaf pointers instead: {', '.join(leaves)}."
                    )
                else:
                    msg = f"Config pointer {norm!r} addresses an empty mapping with no eligible leaf pointers."
                plan.units.append(UnitPlan(sel, norm, "blocked", msg))
                continue

            # Shape-change checks on target delta and effective target config.
            shape_err = None
            for i in range(len(path) - 1):
                pref = path[: i + 1]
                rv = get_path(traw, pref, MISSING)
                ev = get_path(tres.config, pref, MISSING)
                if (rv is not MISSING and not isinstance(rv, dict)) or (ev is not MISSING and not isinstance(ev, dict)):
                    shape_err = (
                        f"Promoting {norm!r} would replace non-mapping value at {pointer(pref)!r} in {target}."
                    )
                    break
            if shape_err is None:
                cur_raw = get_path(traw, path, MISSING)
                cur_eff = get_path(tres.config, path, MISSING)
                if isinstance(cur_raw, dict) or isinstance(cur_eff, dict):
                    shape_err = (
                        f"Promoting {norm!r} would replace mapping at {norm!r} in {target} with a non-mapping value."
                    )
            if shape_err is not None:
                plan.units.append(UnitPlan(sel, norm, "blocked", shape_err, config_path=path))
                continue

            now_val = get_path(tres.config, path, MISSING)
            now_origin = tres.origins.get(path) if now_val is not MISSING else None
            now_state = {
                "present": now_val is not MISSING,
                "value": None if now_val is MISSING else copy.deepcopy(now_val),
                "origin": now_origin,
            }
            if now_val is not MISSING and yamlio.values_equal(val, now_val):
                plan.units.append(UnitPlan(
                    sel, norm, "redundant",
                    f"{target} already has {norm} = {_show(val)}; leaving {source}'s local pin untouched.",
                    config_path=path, source_value=val, target_before=now_val, target_before_origin=now_origin,
                ))
                continue

            bstate, bsrc, berr = baselines.config_baseline(path)
            if bstate is None:
                plan.units.append(UnitPlan(
                    sel, norm, "blocked", f"{norm}: {berr}", config_path=path,
                    source_value=val, target_before=now_val, target_before_origin=now_origin,
                ))
                continue
            b_val = bstate["value"] if bstate.get("present") else MISSING
            b_origin = bstate.get("origin")
            val_same = yamlio.values_equal(now_val, b_val)
            origin_same = (b_origin is None) or (now_origin == b_origin)
            if val_same and origin_same:
                plan.units.append(UnitPlan(
                    sel, norm, "move",
                    baseline_source=bsrc,
                    config_path=path,
                    source_value=copy.deepcopy(val),
                    target_before=now_val,
                    target_before_origin=now_origin,
                    base_value=b_val,
                    base_origin=b_origin,
                    before_target_state=now_state,
                    after_target_state={"present": True, "value": copy.deepcopy(val), "origin": f"analysis:{target}"},
                ))
            elif val_same and not origin_same:
                plan.units.append(UnitPlan(
                    sel, norm, "blocked",
                    f"Conflict at {norm}: ownership in {target} changed from {b_origin!r} to {now_origin!r} "
                    f"since baseline ({bsrc}) even though value stayed {_show(now_val)}.",
                    baseline_source=bsrc, config_path=path,
                    source_value=val, target_before=now_val, target_before_origin=now_origin,
                    base_value=b_val, base_origin=b_origin,
                ))
            elif yamlio.values_equal(val, b_val):
                plan.units.append(UnitPlan(
                    sel, norm, "blocked",
                    f"Stale reversal at {norm}: {source} has baseline value {_show(val)}, while {target} "
                    f"changed it to {_show(now_val)} (since {bsrc}).",
                    baseline_source=bsrc, config_path=path,
                    source_value=val, target_before=now_val, target_before_origin=now_origin,
                    base_value=b_val, base_origin=b_origin,
                ))
            else:
                plan.units.append(UnitPlan(
                    sel, norm, "blocked",
                    f"Conflict at {norm}: baseline {_show(b_val)} ({bsrc}), {target} now {_show(now_val)}, "
                    f"{source} proposes {_show(val)}.",
                    baseline_source=bsrc, config_path=path,
                    source_value=val, target_before=now_val, target_before_origin=now_origin,
                    base_value=b_val, base_origin=b_origin,
                ))

        elif sel.kind == "rule":
            raw = sel.raw
            # Match owned override versions first.
            matched_root = None
            matched_versions: list[overrides.Version] = []
            for root, vs in cplan.versions.items():
                if raw == root or any(v.name == raw for v in vs):
                    matched_root = root
                    matched_versions = list(vs)
                    break
            matched_added = [entry for entry in cplan.new_rules if entry[0] == raw]

            if matched_root is not None:
                if matched_root in seen_canon_rules:
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Duplicate rule selector {raw!r}: already selected as {seen_canon_rules[matched_root]!r}.",
                    ))
                    continue
                seen_canon_rules[matched_root] = raw
                own_vs = [v for v in matched_versions if v.analysis == source]
                if not own_vs:
                    owners = sorted({v.analysis for v in matched_versions})
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Rule {raw!r} is inherited from {', '.join(owners)}, not owned by {source}.",
                    ))
                    continue
                if len(own_vs) > 1:
                    locs = ", ".join(f"{project.rel(v.file)}:{v.line}" for v in own_vs)
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Ambiguous ownership of rule {matched_root!r} in {source}: multiple overrides ({locs}).",
                    ))
                    continue
                sv = own_vs[0]
                if sv.copied:
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Rule {sv.name!r} ({project.rel(sv.file)}:{sv.line}) is inside a copied frozen block, not owned by {source}.",
                    ))
                    continue
                if sv.file != srules_path or not srules_text:
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Rule {sv.name!r} is not defined in {project.rel(srules_path)}.",
                    ))
                    continue
                if not sv.name.endswith(f"_{source}"):
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Rule {sv.name!r} ({project.rel(sv.file)}:{sv.line}) does not end with '_{source}'.",
                    ))
                    continue
                new_name = sv.name[: -len(source)] + target
                s_lines = srules_text.splitlines()
                if len(s_lines[sv.line - 1]) - len(s_lines[sv.line - 1].lstrip()) != 0:
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Rule {sv.name!r} ({project.rel(sv.file)}:{sv.line}) is indented/conditional and cannot be safely extracted.",
                    ))
                    continue
                try:
                    span = extract_declaration(srules_text, sv.line)
                except SnakemoltError as e:
                    plan.units.append(UnitPlan(sel, matched_root, "blocked", f"{project.rel(sv.file)}:{sv.line}: {e}"))
                    continue
                if any(not (span.end_line - 1 < a or span.start_line > b) for a, b in s_copied):
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Rule {sv.name!r} ({project.rel(sv.file)}:{sv.line}) overlaps a copied frozen block.",
                    ))
                    continue

                # Check target-side ownership and visibility.
                t_own_vs = [v for v in tplan.versions.get(matched_root, []) if v.analysis == target and not v.copied]
                t_copied_vs = [v for v in tplan.versions.get(matched_root, []) if v.analysis == target and v.copied]
                t_visible = tplan.newest(matched_root)
                merged_body: str | None = None
                target_span: DeclSpan | None = None
                merged_into_target = False
                if new_name in all_known_shared or any(r == new_name for r, _, _ in tplan.new_rules):
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Renaming {sv.name!r} to {new_name!r} collides with an existing rule {new_name!r}.",
                    ))
                    continue
                if len(t_own_vs) > 1:
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Target {target!r} has multiple owned overrides of {matched_root!r}; cannot merge automatically.",
                    ))
                    continue
                if t_own_vs:
                    tv = t_own_vs[0]
                    if sv.extends != tv.name:
                        plan.units.append(UnitPlan(
                            sel, matched_root, "blocked",
                            f"{sv.name!r} extends {sv.extends!r}, not {target}'s owned {tv.name!r} "
                            f"({project.rel(tv.file)}:{tv.line}); reconcile and merge by hand.",
                        ))
                        continue
                    try:
                        target_span = extract_declaration(trules_text, tv.line)
                    except SnakemoltError as e:
                        plan.units.append(UnitPlan(sel, matched_root, "blocked", f"{project.rel(tv.file)}:{tv.line}: {e}"))
                        continue
                    merged_body = merge_with_blocks(target_span.body_text, span.body_text)
                    if merged_body is None:
                        plan.units.append(UnitPlan(
                            sel, matched_root, "blocked",
                            f"Cannot safely merge stacked 'with:' block {sv.name!r} ({project.rel(sv.file)}:{sv.line}) "
                            f"into {tv.name!r} ({project.rel(tv.file)}:{tv.line}). Copy the desired directive into "
                            f"{tv.name!r} manually, remove {sv.name!r}, commit, and retry.",
                        ))
                        continue
                    # Check if redundant (merged equals target's existing normalized directives).
                    if _parse_with_directives(merged_body) is not None and (
                        overrides.fingerprint(merged_body) == overrides.fingerprint(target_span.body_text)
                        or _normalize_with_for_eq(merged_body) == _normalize_with_for_eq(target_span.body_text)
                    ):
                        plan.units.append(UnitPlan(
                            sel, matched_root, "redundant",
                            f"{target}'s {tv.name!r} already has the same directives as {sv.name!r}; keeping local pin in {source}.",
                            rule_kind="override", old_name=sv.name, new_name=new_name,
                        ))
                        continue
                    merged_into_target = True
                else:
                    if new_name in target_defined or any(v.name == new_name for v in t_copied_vs):
                        plan.units.append(UnitPlan(
                            sel, matched_root, "blocked",
                            f"Renaming {sv.name!r} to {new_name!r} collides with an existing rule {new_name!r} in {target}'s chain.",
                        ))
                        continue
                    if sv.extends != t_visible:
                        if not (sv.extends in ([v.name for v in tplan.versions.get(matched_root, [])] + [matched_root])
                                and sv.supersedes == t_visible):
                            ext_owner = next(
                                (v.analysis for v in matched_versions if v.name == sv.extends), None,
                            )
                            if ext_owner in intermediates:
                                msg = (
                                    f"{sv.name!r} extends {ext_owner}-only version {sv.extends!r}, which is not "
                                    f"visible at {target!r} (visible: {t_visible!r}). Promote {ext_owner}'s version "
                                    f"first or rebase {sv.name!r} manually."
                                )
                            else:
                                msg = (
                                    f"{sv.name!r} extends {sv.extends!r}, which does not match the version visible "
                                    f"at {target!r} ({t_visible!r})."
                                )
                            plan.units.append(UnitPlan(sel, matched_root, "blocked", msg))
                            continue

                # Check target rule baseline.
                tvblocks = overrides.version_blocks(tplan)
                now_versions = [
                    [v.name, v.analysis, overrides.fingerprint(txt)]
                    for v, (_vn, txt) in zip(tplan.versions.get(matched_root, []), tvblocks.get(matched_root, []))
                ]
                now_shared = shared_evidence_now.get(matched_root)
                now_state = {"kind": "override", "versions": now_versions, "shared": now_shared}
                bstate, bsrc, berr = baselines.rule_baseline(matched_root, "override", new_name)
                if bstate is None:
                    plan.units.append(UnitPlan(sel, matched_root, "blocked", f"rule {matched_root}: {berr}"))
                    continue
                if matched_root in shared_ambiguous:
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Shared rule {matched_root!r} is defined ambiguously in multiple workflow files.",
                    ))
                    continue
                if bstate.get("shared") is None and now_shared is not None:
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Conflict on rule {matched_root!r}: no baseline identity recorded for shared rule {matched_root!r}.",
                    ))
                    continue
                if not yamlio.values_equal(bstate.get("versions"), now_versions):
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Conflict on rule {matched_root!r}: {target}'s override chain changed since baseline ({bsrc}) "
                        f"from {bstate.get('versions')} to {now_versions}.",
                    ))
                    continue
                if not yamlio.values_equal(
                    (bstate.get("shared") or {}).get("fingerprint"),
                    (now_shared or {}).get("fingerprint"),
                ):
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Conflict on rule {matched_root!r}: shared rule {matched_root!r} changed since baseline ({bsrc}).",
                    ))
                    continue
                if (bstate.get("shared") or {}).get("file") != (now_shared or {}).get("file"):
                    plan.units.append(UnitPlan(
                        sel, matched_root, "blocked",
                        f"Conflict on rule {matched_root!r}: shared rule file moved from "
                        f"{(bstate.get('shared') or {}).get('file')!r} to {(now_shared or {}).get('file')!r} since baseline ({bsrc}).",
                    ))
                    continue

                if matched_root in shared_catalog:
                    plan.clean_extra.append(project.root / shared_catalog[matched_root].rel)
                plan.renames[sv.name] = new_name
                plan.units.append(UnitPlan(
                    sel, matched_root, "move",
                    baseline_source=bsrc,
                    rule_kind="override",
                    old_name=sv.name,
                    new_name=new_name,
                    merged_into_target=merged_into_target,
                    span=span,
                    target_span=target_span,
                    merged_body=merged_body,
                    before_target_state=now_state,
                ))

            elif matched_added:
                if raw in seen_canon_rules:
                    plan.units.append(UnitPlan(sel, raw, "blocked", f"Duplicate rule selector {raw!r}."))
                    continue
                seen_canon_rules[raw] = raw
                if len(matched_added) > 1:
                    plan.units.append(UnitPlan(sel, raw, "blocked", f"Ambiguous added rule {raw!r}."))
                    continue
                rname, ranalysis, rfile = matched_added[0]
                if ranalysis != source:
                    plan.units.append(UnitPlan(
                        sel, raw, "blocked", f"Rule {rname!r} is inherited from {ranalysis}, not owned by {source}.",
                    ))
                    continue
                rline = cplan.lines[rname]
                if any(a <= rline <= b for a, b in s_copied):
                    plan.units.append(UnitPlan(
                        sel, raw, "blocked",
                        f"Rule {rname!r} ({project.rel(rfile)}:{rline}) is inside a copied frozen block, not owned by {source}.",
                    ))
                    continue
                if not rname.endswith(f"_{source}"):
                    plan.units.append(UnitPlan(
                        sel, raw, "blocked",
                        f"Rule {rname!r} ({project.rel(rfile)}:{rline}) does not end with '_{source}'.",
                    ))
                    continue
                s_lines = srules_text.splitlines()
                if len(s_lines[rline - 1]) - len(s_lines[rline - 1].lstrip()) != 0:
                    plan.units.append(UnitPlan(
                        sel, raw, "blocked",
                        f"Rule {rname!r} ({project.rel(rfile)}:{rline}) is indented/conditional and cannot be safely extracted.",
                    ))
                    continue
                try:
                    span = extract_declaration(srules_text, rline)
                except SnakemoltError as e:
                    plan.units.append(UnitPlan(sel, raw, "blocked", f"{project.rel(rfile)}:{rline}: {e}"))
                    continue
                if any(not (span.end_line - 1 < a or span.start_line > b) for a, b in s_copied):
                    plan.units.append(UnitPlan(
                        sel, raw, "blocked",
                        f"Rule {rname!r} ({project.rel(rfile)}:{rline}) overlaps a copied frozen block.",
                    ))
                    continue
                if rname in c_own_scripts:
                    plan.units.append(UnitPlan(
                        sel, raw, "blocked",
                        f"Added rule {rname!r} has a private script binding in {source}; renaming it on promotion "
                        "is not supported automatically.",
                    ))
                    continue
                new_name = rname[: -len(source)] + target
                # Check if target already owns an identical added rule.
                t_added = next((e for e in tplan.new_rules if e[0] == new_name), None)
                if t_added is not None:
                    if t_added[1] == target and trules_text:
                        t_blk = overrides.block_text(trules_text, tplan.lines[new_name])
                        if _rename(span.body_text, {rname: new_name}) == t_blk:
                            plan.units.append(UnitPlan(
                                sel, raw, "redundant",
                                f"{target} already defines identical rule {new_name!r}; keeping local pin in {source}.",
                                rule_kind="added", old_name=rname, new_name=new_name,
                            ))
                            continue
                    plan.units.append(UnitPlan(
                        sel, raw, "blocked",
                        f"Renaming {rname!r} to {new_name!r} collides with existing rule {new_name!r} (owned by {t_added[1]}).",
                    ))
                    continue
                if new_name in all_known_shared or new_name in target_defined:
                    plan.units.append(UnitPlan(
                        sel, raw, "blocked",
                        f"Renaming {rname!r} to {new_name!r} collides with existing rule {new_name!r}.",
                    ))
                    continue
                bstate, bsrc, berr = baselines.rule_baseline(raw, "added", new_name)
                if bstate is None:
                    plan.units.append(UnitPlan(sel, raw, "blocked", f"rule {raw}: {berr}"))
                    continue
                if bstate.get("added") is not None:
                    plan.units.append(UnitPlan(
                        sel, raw, "blocked",
                        f"Conflict on rule {raw!r}: {target} had {new_name!r} at baseline ({bsrc}) and removed it.",
                    ))
                    continue
                plan.renames[rname] = new_name
                plan.units.append(UnitPlan(
                    sel, raw, "move",
                    baseline_source=bsrc,
                    rule_kind="added",
                    old_name=rname,
                    new_name=new_name,
                    span=span,
                    before_target_state={"kind": "added", "added": None},
                ))
            else:
                plan.units.append(UnitPlan(
                    sel, raw, "blocked",
                    f"Unknown rule {raw!r}: not owned by {source}.",
                ))

        elif sel.kind == "script":
            root = cplan.root_of(sel.raw)
            if root in seen_canon_scripts:
                plan.units.append(UnitPlan(
                    sel, root, "blocked",
                    f"Duplicate script selector {sel.raw!r}: already selected as {seen_canon_scripts[root]!r}.",
                ))
                continue
            seen_canon_scripts[root] = sel.raw
            if root not in c_own_scripts:
                if root in c_eff_scripts:
                    msg = (
                        f"Private script for {root!r} is inherited from {c_eff_scripts[root].owner}, "
                        f"not owned by {source}."
                    )
                else:
                    msg = f"{source} has no private script binding for {root!r}."
                plan.units.append(UnitPlan(sel, root, "blocked", msg))
                continue
            cb = c_own_scripts[root]
            try:
                c_data = scripts.read_binding_bytes(project, cb)
                c_sha = scripts.sha256_bytes(c_data)
            except SnakemoltError as e:
                plan.units.append(UnitPlan(sel, root, "blocked", str(e)))
                continue
            if root in t_eff_scripts:
                tb = t_eff_scripts[root]
                t_now = {"owner": tb.owner, "path": project.rel(tb.abs_path), "sha256": tb.sha256}
            else:
                try:
                    sp = scripts.resolve_shared_script(project, root, override_plan=tplan)
                    _record_hash(hashes, sp)
                    t_now = {"owner": "shared", "path": project.rel(sp), "sha256": scripts.sha256_bytes(sp.read_bytes())}
                    plan.clean_extra.append(sp)
                except SnakemoltError as e:
                    plan.units.append(UnitPlan(sel, root, "blocked", f"script {root}: {e}"))
                    continue
            if t_now["sha256"] == c_sha:
                plan.units.append(UnitPlan(
                    sel, root, "redundant",
                    f"{target}'s effective script for {root!r} already matches {source}'s bytes ({c_sha[:12]}); "
                    f"keeping local pin in {source}.",
                    old_script_path=project.rel(cb.abs_path), old_sha256=c_sha, new_sha256=c_sha,
                    target_before_script=t_now,
                ))
                continue
            bstate, bsrc, berr = baselines.script_baseline(root)
            if bstate is None:
                plan.units.append(UnitPlan(sel, root, "blocked", f"script {root}: {berr}"))
                continue
            same_owner = bstate.get("owner") == t_now["owner"]
            same_sha = bstate.get("sha256") == t_now["sha256"]
            if not (same_owner and same_sha):
                if c_sha == bstate.get("sha256"):
                    msg = (
                        f"Stale reversal on script {root!r}: {source} matches baseline "
                        f"({str(bstate.get('sha256'))[:12]}), while {target} is now "
                        f"{t_now['owner']} ({t_now['sha256'][:12]})."
                    )
                else:
                    msg = (
                        f"Conflict on script {root!r}: baseline {bstate.get('owner')} "
                        f"({str(bstate.get('sha256'))[:12]}, {bsrc}), {target} now "
                        f"{t_now['owner']} ({t_now['sha256'][:12]}), {source} proposes {c_sha[:12]}."
                    )
                plan.units.append(UnitPlan(sel, root, "blocked", msg, old_sha256=c_sha, target_before_script=t_now))
                continue
            # Check for intervening binding that would mask the promoted script.
            masker = None
            for mid in intermediates:
                try:
                    mm = scripts.load_manifest(project, mid)
                except SnakemoltError as e:
                    plan.units.append(UnitPlan(sel, root, "blocked", str(e)))
                    masker = mid
                    break
                if root in mm:
                    plan.units.append(UnitPlan(
                        sel, root, "blocked",
                        f"Promoting script {root!r} to {target!r} would be masked by intervening private script "
                        f"binding in {mid!r} ({project.rel(mm[root].abs_path)}). Promote to {mid!r} first or reconcile manually.",
                    ))
                    masker = mid
                    break
            if masker is not None:
                continue
            fname = Path(cb.rel_path).name
            dst_rel_in_dir = f"{root}/{fname}"
            dst_abs = project.scripts_dir(target) / dst_rel_in_dir
            try:
                scripts._check_no_symlinks_under(project.analysis_scripts_dir, dst_abs, project.rel(dst_abs))
            except SnakemoltError as e:
                plan.units.append(UnitPlan(sel, root, "blocked", str(e)))
                continue
            if os.path.lexists(dst_abs):
                ce = _check_exact_dest(project, dst_abs)
                if ce:
                    plan.units.append(UnitPlan(sel, root, "blocked", ce))
                    continue
                if not (root in t_own_scripts and t_own_scripts[root].abs_path == dst_abs):
                    plan.units.append(UnitPlan(
                        sel, root, "blocked",
                        f"Destination {project.rel(dst_abs)} already exists and is not {target}'s binding for {root!r}.",
                    ))
                    continue
            # Check no other binding in source manifest shares the same script file path.
            if any(other_r != root and other_b.abs_path == cb.abs_path for other_r, other_b in c_own_scripts.items()):
                plan.units.append(UnitPlan(
                    sel, root, "blocked",
                    f"Source script {project.rel(cb.abs_path)} is referenced by multiple bindings in {source}'s manifest; refusing to delete.",
                ))
                continue
            plan.shared_touched_note = True
            plan.units.append(UnitPlan(
                sel, root, "move",
                baseline_source=bsrc,
                old_script_path=project.rel(cb.abs_path),
                new_script_path=project.rel(dst_abs),
                old_sha256=c_sha,
                new_sha256=c_sha,
                target_before_script=t_now,
                before_target_state=t_now,
                after_target_state={"owner": target, "path": project.rel(dst_abs), "sha256": c_sha},
            ))

    if not tres.frozen and tres.parent is None:
        plan.shared_touched_note = True

    # --- 2. Apply config moves to VirtualFS (first, so rule config-dep check sees them) ---
    cfg_moves = [u for u in plan.moves if u.selector.kind == "config"]
    if cfg_moves:
        new_traw = copy.deepcopy(traw)
        new_sraw = copy.deepcopy(sraw)
        for u in cfg_moves:
            assert u.config_path is not None
            _set_path(new_traw, u.config_path, u.source_value)
            _delete_and_prune(new_sraw, u.config_path, pre_existing_empty)
            plan.source_removals.append(f"config {u.canonical_key} from {project.rel(scfg_path)}")
        t_rendered = yamlio.render_preserving(tcfg_path.read_text(), new_traw)
        s_rendered = yamlio.render_preserving(scfg_path.read_text(), new_sraw)
        if not yamlio.values_equal(yamlio.loads(t_rendered), new_traw):
            plan.blocked.append(f"Internal check failed: rendered {project.rel(tcfg_path)} does not round-trip cleanly.")
        if not yamlio.values_equal(yamlio.loads(s_rendered), new_sraw):
            plan.blocked.append(f"Internal check failed: rendered {project.rel(scfg_path)} does not round-trip cleanly.")
        vfs.write_text(tcfg_path, t_rendered)
        vfs.write_text(scfg_path, s_rendered)

    after_tres_cfg = resolve(project, target, loader=vfs.loader())

    # --- 2b. Config keys a promoted script reads must exist at the target -----------------
    for u in [u for u in plan.moves if u.selector.kind == "script"]:
        cb = c_own_scripts[u.canonical_key]
        try:
            needed = scripts.script_config_paths(scripts.read_binding_bytes(project, cb), cb.abs_path.suffix)
        except SnakemoltError as e:
            u.status, u.reason = "blocked", str(e)
            continue
        absent = [(cp, ln) for cp, ln in needed if get_path(after_tres_cfg.config, cp, MISSING) is MISSING]
        if absent:
            u.status = "blocked"
            u.reason = (
                f"Script {project.rel(cb.abs_path)} reads config key(s) absent from {target!r}: "
                + ", ".join(f"{pointer(cp)} (line {ln})" for cp, ln in dict.fromkeys(absent))
                + ". Select those keys with --config as well."
            )

    # --- 3. Rule dependency checks & apply rule moves to VirtualFS ------------------------
    rule_moves = [u for u in plan.moves if u.selector.kind == "rule"]
    if rule_moves:
        src_syms, src_includes = _top_level_symbols(srules_text)
        mid_syms: dict[str, tuple[str, int]] = {}
        mid_includes: list[tuple[str, int]] = []
        for mid in intermediates:
            mf = project.rules_file(mid)
            if mf.is_file():
                ms, mi = _top_level_symbols(mf.read_text())
                for sym, ln in ms.items():
                    mid_syms.setdefault(sym, (project.rel(mf), ln))
                for ln in mi:
                    mid_includes.append((project.rel(mf), ln))
        if src_includes:
            plan.blocked.append(
                f"{project.rel(srules_path)} contains top-level 'include:' at line(s) "
                f"{', '.join(str(x) for x in src_includes)}; cannot verify self-contained rule extraction."
            )
        if mid_includes:
            plan.blocked.append(
                "Intermediate rule file(s) contain top-level 'include:' ("
                + ", ".join(f"{r}:{l}" for r, l in mid_includes)
                + "); cannot verify self-contained rule extraction."
            )
        selected_old_names = {u.old_name for u in rule_moves if u.old_name}
        target_avail_rules = set(all_known_shared) | target_defined | set(tplan.versions) | set(shared_catalog)
        for u in rule_moves:
            assert u.span is not None and u.old_name and u.new_name
            dep = _scan_block_dependencies(u.span.body_text, u.span.decl_line)
            if dep["error"]:
                u.status = "blocked"
                u.reason = dep["error"]
                continue
            if dep["dynamic"]:
                u.status = "blocked"
                u.reason = (
                    f"Rule {u.old_name!r} uses unsupported dynamic construct(s): "
                    + ", ".join(f"{what} (line {ln})" for what, ln in dep["dynamic"])
                )
                continue
            bad_refs = [
                (ref, ln) for ref, ln in dep["rule_refs"]
                if ref not in target_avail_rules and ref not in selected_old_names
            ]
            if bad_refs:
                u.status = "blocked"
                u.reason = (
                    f"Rule {u.old_name!r} references rule(s) not available at {target!r}: "
                    + ", ".join(f"{ref!r} (line {ln})" for ref, ln in bad_refs)
                    + ". Select them together or promote their dependencies first."
                )
                continue
            bad_syms = []
            for nm, ln in dep["used_names"]:
                if nm in src_syms:
                    bad_syms.append(f"{nm!r} ({project.rel(srules_path)}:{src_syms[nm]})")
                elif nm in mid_syms:
                    mr, ml = mid_syms[nm]
                    bad_syms.append(f"{nm!r} ({mr}:{ml})")
            if bad_syms:
                u.status = "blocked"
                u.reason = (
                    f"Rule {u.old_name!r} depends on local symbol(s)/helper(s) not included automatically: "
                    + ", ".join(dict.fromkeys(bad_syms))
                )
                continue
            bad_cfg = [
                (cp, ln) for cp, ln in dep["config_paths"]
                if get_path(after_tres_cfg.config, cp, MISSING) is MISSING
            ]
            if bad_cfg:
                u.status = "blocked"
                u.reason = (
                    f"Rule {u.old_name!r} references config key(s) absent from {target!r}: "
                    + ", ".join(f"{pointer(cp)} (line {ln})" for cp, ln in bad_cfg)
                    + ". Select those keys with --config as well."
                )
                continue
            priv_marker = f"analysis_scripts/{source}"
            bad_priv = [ln for s, ln in dep["strings"] if priv_marker in s]
            if bad_priv:
                u.status = "blocked"
                u.reason = (
                    f"Rule {u.old_name!r} references private script path under {priv_marker!r} "
                    f"(line {', '.join(str(x) for x in bad_priv)})."
                )
                continue

        # Check remaining source file and all other analyses for dangling references to retired names.
        active_rule_moves = [u for u in rule_moves if u.status == "move"]
        if active_rule_moves:
            spans_to_drop = [u.span for u in active_rule_moves if u.span is not None]
            new_srules = _remove_spans(srules_text, spans_to_drop, source)
            retired = {u.old_name for u in active_rule_moves if u.old_name}
            for ref_name, ln in _find_rule_refs(new_srules, retired):
                plan.blocked.append(
                    f"Retired rule name {ref_name!r} is still referenced in {project.rel(srules_path)}:{ln}."
                )
            for other in project.analyses():
                if other == source:
                    continue
                orf = project.rules_file(other)
                if orf.is_file():
                    _record_hash(hashes, orf)
                    plan.clean_extra.append(orf)
                    for ref_name, ln in _find_rule_refs(orf.read_text(), retired):
                        plan.blocked.append(
                            f"Retired rule name {ref_name!r} is referenced in {project.rel(orf)}:{ln}."
                        )

            # Build target's new rules file (replacing merged spans first, then appending new ones).
            cur_trules = trules_text
            merge_units = [u for u in active_rule_moves if u.merged_into_target and u.target_span and u.merged_body]
            if merge_units:
                tlines = cur_trules.splitlines(keepends=True)
                for u in sorted(merge_units, key=lambda x: x.target_span.decl_line, reverse=True):
                    assert u.target_span is not None and u.merged_body is not None
                    renamed_merged = _rename(u.merged_body, plan.renames, rename_supersedes=True)
                    a = u.target_span.decl_line - 1
                    b = u.target_span.end_line - 1
                    tlines[a:b] = renamed_merged.splitlines(keepends=True)
                cur_trules = "".join(tlines)
            append_units = [u for u in active_rule_moves if not u.merged_into_target]
            if append_units:
                if not cur_trules:
                    cur_trules = f"#: @module: Rule overrides of analysis {target}.\n"
                if not cur_trules.endswith("\n"):
                    cur_trules += "\n"
                parts = [cur_trules]
                for u in append_units:
                    assert u.span is not None
                    renamed = _rename(u.span.text, plan.renames, rename_supersedes=True).strip("\n")
                    parts.append(f"\n# Promoted from {source} on {lineage.today()[:10]}:\n{renamed}\n")
                cur_trules = "".join(parts)

            ce = _check_exact_dest(project, trules_path)
            if ce:
                plan.blocked.append(ce)
            _record_hash(hashes, trules_path)
            _record_hash(hashes, srules_path)
            vfs.write_text(trules_path, cur_trules)
            vfs.write_text(srules_path, new_srules)
            for u in active_rule_moves:
                plan.source_removals.append(f"rule {u.old_name} from {project.rel(srules_path)}")

    # --- 4. Apply script moves to VirtualFS -----------------------------------------------
    script_moves = [u for u in plan.moves if u.selector.kind == "script"]
    if script_moves:
        new_t_entries = {r: scripts.binding_to_entry(b) for r, b in t_own_scripts.items()}
        new_s_entries = {r: scripts.binding_to_entry(b) for r, b in c_own_scripts.items()}
        for u in script_moves:
            root = u.canonical_key
            cb = c_own_scripts[root]
            data = scripts.read_binding_bytes(project, cb)
            src_stat = scripts.file_stat(cb.abs_path)
            fname = Path(cb.rel_path).name
            dst_rel_in_dir = f"{root}/{fname}"
            dst_abs = project.scripts_dir(target) / dst_rel_in_dir
            _record_hash(hashes, dst_abs)
            _record_hash(hashes, cb.abs_path)
            if root in t_own_scripts and t_own_scripts[root].abs_path != dst_abs:
                old_t_abs = t_own_scripts[root].abs_path
                _record_hash(hashes, old_t_abs)
                vfs.delete(old_t_abs)
            vfs.write_bytes(dst_abs, data, **src_stat)
            new_t_entries[root] = {
                "path": dst_rel_in_dir,
                "source_owner": source,
                "source_path": project.rel(cb.abs_path),
                "base_sha256": u.new_sha256,
                **({"base_rule": cb.base_rule} if cb.base_rule else {}),
            }
            del new_s_entries[root]
            vfs.delete(cb.abs_path)
            plan.source_removals.append(f"script {project.rel(cb.abs_path)}")
        t_mf = project.scripts_manifest(target)
        s_mf = project.scripts_manifest(source)
        _record_hash(hashes, t_mf)
        _record_hash(hashes, s_mf)
        vfs.write_text(t_mf, scripts.dump_manifest(target, new_t_entries))
        if new_s_entries:
            vfs.write_text(s_mf, scripts.dump_manifest(source, new_s_entries))
        else:
            vfs.delete(s_mf)

    # --- 5. Enforce strict allowed write set ----------------------------------------------
    allowed_writes: set[Path] = {
        scfg_path, tcfg_path, srules_path, trules_path,
        project.scripts_manifest(source), project.scripts_manifest(target),
    }
    for u in plan.moves:
        if u.selector.kind == "script" and u.new_script_path and u.old_script_path:
            allowed_writes.add(project.root / u.new_script_path)
            allowed_writes.add(project.root / u.old_script_path)
            if u.canonical_key in t_own_scripts:
                allowed_writes.add(t_own_scripts[u.canonical_key].abs_path)
    for p in list(vfs.overlay):
        if p not in allowed_writes:
            plan.blocked.append(f"Internal guard: attempted to modify disallowed path {project.rel(p)}.")

    # --- 6. Verify after-state of source, target, intermediates, and all analyses ---------
    loader = vfs.loader()
    rtexts = vfs.rule_texts()
    soverlay = vfs.overlay

    after_cres = resolve(project, source, loader=loader)
    after_tres = resolve(project, target, loader=loader)
    after_cplan = overrides.plan(project, after_cres, texts=rtexts)
    after_tplan = overrides.plan(project, after_tres, texts=rtexts)
    try:
        after_cb = scripts.resolve_bindings(project, after_cres, overlay=soverlay)
        after_tb = scripts.resolve_bindings(project, after_tres, overlay=soverlay)
    except SnakemoltError as e:
        plan.blocked.append(f"Private scripts invalid after promotion: {e}")
        after_cb, after_tb = {}, {}

    # Intermediate config masking check.
    for u in [u for u in plan.moves if u.selector.kind == "config"]:
        assert u.config_path is not None
        got = get_path(after_cres.config, u.config_path, MISSING)
        got_origin = after_cres.origins.get(u.config_path)
        if not yamlio.values_equal(got, u.source_value) or got_origin != f"analysis:{target}":
            masker = None
            for mid in intermediates:
                m_own = loader(project, mid)
                if get_path(m_own.data, u.config_path, MISSING) is not MISSING:
                    masker = mid
            if masker:
                plan.blocked.append(
                    f"Promoting {u.canonical_key} to {target!r} is masked by intermediate analysis {masker!r} "
                    f"(so {source!r} resolves to {_show(got)} from {got_origin}). "
                    f"Promote to {masker!r} first or reconcile {masker!r} manually."
                )
            else:
                plan.blocked.append(
                    f"After removing {u.canonical_key} from {source!r}, it would resolve to {_show(got)} "
                    f"({got_origin}) instead of {_show(u.source_value)} from {target!r}."
                )

    # Check source retains all unselected config values.
    moved_cfg_paths = {u.config_path for u in plan.moves if u.selector.kind == "config" and u.config_path}
    for path, val in _leaf_map(cres.config).items():
        if path in moved_cfg_paths:
            continue
        if not yamlio.values_equal(get_path(after_cres.config, path, MISSING), val):
            plan.blocked.append(
                f"Source {source!r} would lose unselected setting {pointer(path)} "
                f"({_show(val)} -> {_show(get_path(after_cres.config, path, MISSING))})."
            )

    # Verify target rule landing & no new problems & no masking on source.
    plan.blocked += [f"{target}'s rule file after promotion: {x}" for x in after_tplan.problems if x not in tplan.problems]
    plan.blocked += [f"{source}'s rule file after promotion: {x}" for x in after_cplan.problems if x not in cplan.problems]
    plan.blocked += [f"{target}'s private scripts after promotion: {x}"
                     for x in scripts.check_supersedes_compat(after_tplan, after_tb, after_tres)]
    plan.blocked += [f"{source}'s private scripts after promotion: {x}"
                     for x in scripts.check_supersedes_compat(after_cplan, after_cb, after_cres)]

    t_landed = {v.name for vs in after_tplan.versions.values() for v in vs} | {r for r, _, _ in after_tplan.new_rules}
    after_tvblocks = overrides.version_blocks(after_tplan, texts=rtexts)
    after_tablocks = overrides.added_blocks(after_tplan, texts=rtexts)
    for u in [u for u in plan.moves if u.selector.kind == "rule"]:
        assert u.new_name is not None
        if u.new_name not in t_landed:
            plan.blocked.append(f"Rule {u.old_name!r} -> {u.new_name!r} would not land in {target}'s rule plan.")
            continue
        if u.rule_kind == "override":
            if after_cplan.newest(u.canonical_key) != u.new_name:
                plan.blocked.append(
                    f"After removing {u.old_name!r}, {source!r} would resolve rule {u.canonical_key!r} to "
                    f"{after_cplan.newest(u.canonical_key)!r} instead of {u.new_name!r} (masked by an intermediate rule)."
                )
            u.after_target_state = {
                "kind": "override",
                "versions": [
                    [v.name, v.analysis, overrides.fingerprint(txt)]
                    for v, (_vn, txt) in zip(
                        after_tplan.versions.get(u.canonical_key, []),
                        after_tvblocks.get(u.canonical_key, []),
                    )
                ],
                "shared": shared_evidence_now.get(u.canonical_key),
            }
        else:
            if not any(r == u.new_name for r, _, _ in after_cplan.new_rules):
                plan.blocked.append(f"After promotion, {source!r} would no longer inherit added rule {u.new_name!r}.")
            u.after_target_state = {
                "kind": "added",
                "added": {
                    "analysis": target,
                    "fingerprint": overrides.fingerprint(after_tablocks[u.new_name]),
                },
            }

    # Schema validation across all analyses & impact classification.
    defaults = yamlio.load(project.defaults_file) if project.defaults_file.is_file() else {}
    composed = None
    try:
        composed = schema.compose(project)
    except SnakemoltError as e:
        plan.blocked.append(str(e))

    moved_roots_rule = {u.canonical_key for u in plan.moves if u.selector.kind == "rule"}
    moved_roots_script = {u.canonical_key for u in plan.moves if u.selector.kind == "script"}
    all_analyses = project.analyses()

    for name in all_analyses:
        try:
            before_res = resolve(project, name)
            after_res = resolve(project, name, loader=loader)
        except SnakemoltError as e:
            plan.blocked.append(f"Cannot inspect analysis {name!r}: {e}")
            plan.impacts.append(AnalysisImpact(name, "blocked", problems=[str(e)]))
            continue

        in_target = target in before_res.chain
        in_source = source in before_res.chain
        if in_target or in_source:
            if name not in (source, target):
                plan.live_affected.append(name)

        before_p = overrides.plan(project, before_res)
        after_p = overrides.plan(project, after_res, texts=rtexts)
        try:
            before_s = scripts.effective_summary(project, before_res, before_p, catalog=shared_catalog)
            after_s = scripts.effective_summary(project, after_res, after_p, overlay=soverlay, catalog=shared_catalog)
            after_sb = scripts.resolve_bindings(project, after_res, overlay=soverlay)
            s_compat = scripts.check_supersedes_compat(after_p, after_sb, after_res)
        except SnakemoltError as e:
            if in_target or in_source:
                plan.blocked.append(f"{name}'s private scripts: {e}")
            plan.impacts.append(AnalysisImpact(name, "blocked" if (in_target or in_source) else "unaffected", problems=[str(e)]))
            continue

        probs = [x for x in after_p.problems if x not in before_p.problems]
        probs += [x for x in s_compat if x not in probs]
        if composed is not None and (in_target or in_source):
            try:
                if name in (source, target):
                    after_bad = schema.problems(after_res.config, composed, defaults)
                else:
                    before_bad = set(schema.problems(before_res.config, composed, defaults))
                    after_bad = [x for x in schema.problems(after_res.config, composed, defaults) if x not in before_bad]
            except SnakemoltError as e:
                plan.blocked.append(str(e))
                after_bad = []
            if after_bad:
                probs.append("schema: " + "; ".join(after_bad))
                plan.blocked.append(f"{name}'s configuration would not validate: " + "; ".join(after_bad))

        if probs and name not in (source, target):
            for x in probs:
                if not x.startswith("schema: "):
                    plan.blocked.append(f"{name}: {x}")

        # Detailed before/after diffs (values, ordered version chains + fingerprints, added rules, scripts).
        b_cfg, a_cfg = _leaf_map(before_res.config), _leaf_map(after_res.config)
        key_diffs = []
        for path in sorted(set(b_cfg) | set(a_cfg), key=lambda p: [str(x) for x in p]):
            vb, va = b_cfg.get(path, MISSING), a_cfg.get(path, MISSING)
            if not yamlio.values_equal(vb, va):
                key_diffs.append((pointer(path), vb, va))

        b_vb = overrides.version_blocks(before_p)
        a_vb = overrides.version_blocks(after_p, texts=rtexts)
        rule_diffs = []
        for root in sorted(set(b_vb) | set(a_vb)):
            bv = b_vb.get(root, [])
            av = a_vb.get(root, [])
            b_sig = [(n, overrides.fingerprint(t)) for n, t in bv]
            a_sig = [(n, overrides.fingerprint(t)) for n, t in av]
            if b_sig != a_sig:
                # Rename-only check when source/descendant moved from old_name to new_name.
                rename_only = False
                if in_source and root in moved_roots_rule:
                    if len(bv) == len(av) and all(
                        (plan.renames.get(bn, bn) == an and _rename(bt, plan.renames, rename_supersedes=True) == at)
                        for (bn, bt), (an, at) in zip(bv, av)
                    ):
                        rename_only = True
                    elif len(bv) == len(av) + 1 and any(u.merged_into_target and u.canonical_key == root for u in plan.moves):
                        rename_only = True
                fmt = lambda vs: " > ".join(n for n, _ in vs) if vs else f"{root} (shared)"  # noqa: E731
                rule_diffs.append((root, fmt(bv), fmt(av), rename_only))

        b_ab = overrides.added_blocks(before_p)
        a_ab = overrides.added_blocks(after_p, texts=rtexts)
        added_diffs = []
        if in_source:
            # Pair renamed added rules so they display as rename-only.
            handled_a: set[str] = set()
            for r in sorted(b_ab):
                nr = plan.renames.get(r, r)
                if nr != r and nr in a_ab:
                    same = _rename(b_ab[r], plan.renames, rename_supersedes=True) == a_ab[nr]
                    added_diffs.append((nr, r, nr, same))
                    handled_a.add(nr)
                elif r not in a_ab:
                    added_diffs.append((r, r, "(none)", False))
                elif b_ab[r] != a_ab[r]:
                    added_diffs.append((r, "added", "added (changed)", False))
            for r in sorted(a_ab):
                if r not in b_ab and r not in handled_a:
                    added_diffs.append((r, "(none)", r, False))
        else:
            for r in sorted(set(b_ab) | set(a_ab)):
                if r not in a_ab:
                    added_diffs.append((r, r, "(none)", False))
                elif r not in b_ab:
                    added_diffs.append((r, "(none)", r, False))
                elif b_ab[r] != a_ab[r]:
                    added_diffs.append((r, "added", "added (changed)", False))

        script_diffs = []
        for root in sorted(set(before_s) | set(after_s)):
            bs, as_ = before_s.get(root), after_s.get(root)
            if bs != as_:
                owner_only = (
                    isinstance(bs, dict) and isinstance(as_, dict)
                    and bs.get("sha256") == as_.get("sha256")
                )
                fb = f"{bs['owner']}:{bs['sha256'][:12]}" if bs else "(none)"
                fa = f"{as_['owner']}:{as_['sha256'][:12]}" if as_ else "(none)"
                script_diffs.append((root, fb, fa, owner_only))

        has_behavior_change = (
            bool(key_diffs)
            or any(not ro for *_, ro in rule_diffs)
            or any(not ro for *_, ro in added_diffs)
            or any(not oo for *_, oo in script_diffs)
        )
        overridden_items: list[str] = []
        if in_target and not in_source and name != target:
            for u in plan.moves:
                if u.selector.kind == "config" and u.config_path:
                    orig = after_res.origins.get(u.config_path)
                    if orig and orig != f"analysis:{target}":
                        overridden_items.append(u.canonical_key)
                elif u.selector.kind == "rule" and u.rule_kind == "override":
                    if after_p.newest(u.canonical_key) != u.new_name:
                        overridden_items.append(u.canonical_key)
                elif u.selector.kind == "script":
                    if root := u.canonical_key:
                        if after_s.get(root, {}).get("owner") != target:
                            overridden_items.append(root)

        if probs:
            cat = "blocked"
        elif in_source:
            cat = "keep"
        elif in_target:
            if has_behavior_change or (name == target and bool(plan.moves)):
                cat = "adopt"
            elif overridden_items:
                cat = "locally_overridden"
            else:
                cat = "unaffected"
        elif before_res.frozen or before_res.base.startswith("frozen:"):
            cat = "frozen"
        else:
            cat = "unaffected"

        plan.impacts.append(AnalysisImpact(
            name=name, category=cat, keys=key_diffs, rules=rule_diffs,
            added_rules=added_diffs, scripts=script_diffs,
            overridden_items=overridden_items, problems=probs,
        ))

    # --- 7. Retained private items in source & diffs --------------------------------------
    after_own_cfg = loader(project, source)
    for lp, _v in _leaves(after_own_cfg.data):
        plan.retained_private.append(pointer(lp))
    for root, vs in sorted(after_cplan.versions.items()):
        for v in vs:
            if v.analysis == source and not v.copied:
                plan.retained_private.append(v.name)
    for r, a, _f in sorted(after_cplan.new_rules):
        if a == source:
            plan.retained_private.append(r)
    for r, b in sorted(after_cb.items()):
        if b.owner == source:
            plan.retained_private.append(f"script:{r}")

    # Deduplicate blockers while preserving order.
    plan.blocked = list(dict.fromkeys(plan.blocked))
    if not plan.is_blocked:
        plan.writes = vfs.writes()
        plan.modes = dict(vfs.modes)
        plan.mtimes = {p: t for p, t in vfs.mtimes.items() if p in plan.writes}
        plan.deletes = vfs.deletes()
        for p, val in sorted(vfs.overlay.items()):
            d = _compute_unified_diff(project, p, val)
            if d:
                plan.diffs[project.rel(p)] = d
    return plan


def _normalize_with_for_eq(block: str) -> list[tuple[str, object]] | None:
    parsed = _parse_with_directives(block)
    if parsed is None:
        return None
    out: list[tuple[str, object]] = []
    for dname, dlines, rest in parsed[2]:
        if dname == "params":
            pk = _parse_params_keywords(dlines, rest)
            out.append((dname, sorted(pk.items()) if pk is not None else dlines))
        else:
            out.append((dname, [l.strip() for l in dlines]))
    return sorted(out, key=lambda x: x[0])


# --- rendering ----------------------------------------------------------------------------


def render_selective(project: Project, plan: SelectivePlan, *, preview: bool = True) -> str:
    S, T = plan.source, plan.target
    out = [f"Selective promotion  {S} -> {T}"]
    if plan.moves:
        move_labels = []
        for u in plan.moves:
            if u.selector.kind == "config":
                move_labels.append(f"{u.canonical_key}: {_show(u.target_before)} -> {_show(u.source_value)}")
            elif u.selector.kind == "rule":
                tag = " (merged)" if u.merged_into_target else ""
                move_labels.append(f"{u.old_name} -> {u.new_name}{tag}")
            elif u.selector.kind == "script":
                move_labels.append(f"script {u.canonical_key}: {u.old_script_path} -> {u.new_script_path}")
        out.append(f"Move                 {', '.join(move_labels)}")
    else:
        out.append("Move                 (none)")

    adopt = [i.name for i in plan.impacts if i.category == "adopt"]
    if adopt:
        out.append(f"Adopt correction     {', '.join(adopt)}")
    keep = [i for i in plan.impacts if i.category == "keep"]
    if keep and plan.moves:
        via = plan.edge_chain[1] if len(plan.edge_chain) > 2 else T
        keep_parts = []
        for i in keep:
            if i.name == S:
                keep_parts.append(f"{S} (now inherits through {via})" if via != T else f"{S} (now inherits from {T})")
            else:
                keep_parts.append(i.name)
        out.append(f"Keep correction      {', '.join(keep_parts)}")
    loc_ov = [i for i in plan.impacts if i.overridden_items]
    if loc_ov:
        out.append("Locally overridden   " + ", ".join(f"{i.name} ({', '.join(i.overridden_items)})" for i in loc_ov))
    if plan.retained_private:
        out.append(f"Keep private in {S}    {', '.join(plan.retained_private)}")
    else:
        out.append(f"Keep private in {S}    (none)")
    if plan.redundants:
        out.append("Redundant (kept)     " + ", ".join(u.canonical_key for u in plan.redundants))
    outside = [i.name for i in plan.impacts if i.category in ("frozen", "unaffected")]
    if outside:
        out.append(f"Outside live chain   {', '.join(outside)}")
    out.append(f"Source after apply   {S} remains live, parent {plan.source_parent}")

    if plan.renames:
        out.append("Renames              " + ", ".join(f"{a} -> {b}" for a, b in plan.renames.items()))
    if plan.source_removals:
        out.append("Remove from source   " + ", ".join(plan.source_removals))

    # Detailed per-unit summary (values, ownership, digests).
    out.append("")
    out.append("Selected units:")
    for u in plan.units:
        if u.selector.kind == "config":
            if u.status == "move":
                out.append(
                    f"  [move] {u.canonical_key}: {T} {_show(u.target_before)} ({u.target_before_origin or 'unset'}) "
                    f"-> {_show(u.source_value)} (analysis:{T}); baseline {_show(u.base_value)} ({u.baseline_source})"
                )
            elif u.status == "redundant":
                out.append(f"  [redundant] {u.canonical_key}: {u.reason}")
            else:
                out.append(f"  [blocked] {u.canonical_key}: {u.reason}")
        elif u.selector.kind == "rule":
            if u.status == "move":
                action = "merge into" if u.merged_into_target else "move to"
                out.append(
                    f"  [move] rule {u.canonical_key}: {u.old_name} ({action} {u.new_name}, baseline {u.baseline_source})"
                )
            elif u.status == "redundant":
                out.append(f"  [redundant] rule {u.canonical_key}: {u.reason}")
            else:
                out.append(f"  [blocked] rule {u.canonical_key}: {u.reason}")
        elif u.selector.kind == "script":
            if u.status == "move":
                tb = u.target_before_script or {}
                out.append(
                    f"  [move] script {u.canonical_key}: {tb.get('owner', '?')} "
                    f"({(tb.get('sha256') or '?')[:12]}) -> {T} ({(u.new_sha256 or '?')[:12]}); "
                    f"baseline {u.baseline_source}"
                )
            elif u.status == "redundant":
                out.append(f"  [redundant] script {u.canonical_key}: {u.reason}")
            else:
                out.append(f"  [blocked] script {u.canonical_key}: {u.reason}")

    # Per-analysis diffs (distinguishing renames from behavior changes).
    detail_impacts = [i for i in plan.impacts if i.keys or i.rules or i.added_rules or i.scripts]
    if detail_impacts:
        out.append("")
        out.append("Effective impacts:")
        for i in detail_impacts:
            parts = [f"{ptr}: {_show(b)} -> {_show(a)}" for ptr, b, a in i.keys]
            for root, b, a, ro in i.rules:
                parts.append(f"rule {root}: {b} -> {a}" + (" (rename only)" if ro else ""))
            for root, b, a, ro in i.added_rules:
                parts.append(f"added rule {root}: {b} -> {a}" + (" (rename only)" if ro else ""))
            for root, b, a, oo in i.scripts:
                parts.append(f"script {root}: {b} -> {a}" + (" (same bytes, ownership moved)" if oo else ""))
            out.append(f"  {i.name} [{i.category}]: " + "; ".join(parts))

    if plan.is_blocked:
        out.append("")
        out.append("Conflicts / blockers:")
        for u in plan.units:
            if u.status == "blocked":
                out.append(f"  {u.selector.spec}: {u.reason}")
        for b in plan.blocked:
            out.append(f"  {b}")
        out.append("Status               BLOCKED (no files changed)")
    else:
        out.append("")
        out.append("Conflicts            none")
        if plan.shared_touched_note:
            out.append(
                "Note                 shared workflow files and config/defaults.yaml are NOT modified "
                "(direct edits there remain project-wide)."
            )
        if plan.diffs:
            out.append("")
            out.append("File diffs:")
            for _rel, diff_text in sorted(plan.diffs.items()):
                out.append(diff_text.rstrip("\n"))
        if preview:
            out.append("Preview only         no files changed")
    return "\n".join(out)


# --- apply --------------------------------------------------------------------------------


def _item_record(u: UnitPlan, source: str, target: str) -> dict:
    rec: dict = {
        "kind": u.selector.kind,
        "selector": u.canonical_key,
        "old_owner": source,
        "new_owner": target,
        "baseline_source": u.baseline_source,
        "before_target": copy.deepcopy(u.before_target_state),
        "after_target": copy.deepcopy(u.after_target_state),
    }
    if u.selector.kind == "config":
        rec["source_value"] = copy.deepcopy(u.source_value)
    elif u.selector.kind == "rule":
        rec["rule_kind"] = u.rule_kind
        rec["old_name"] = u.old_name
        rec["new_name"] = u.new_name
        rec["merged"] = u.merged_into_target
    elif u.selector.kind == "script":
        rec["old_path"] = u.old_script_path
        rec["new_path"] = u.new_script_path
        rec["old_sha256"] = u.old_sha256
        rec["new_sha256"] = u.new_sha256
    return rec


def promote_selective(project: Project, req: SelectiveRequest, *, apply: bool = True) -> tuple[Outcome, int]:
    """Preview or atomically apply a selective promotion. Returns ``(Outcome, exit_code)``."""
    if not apply:
        plan = make_selective_plan(project, req)
        text = render_selective(project, plan, preview=True)
        return Outcome(text), (2 if plan.is_blocked else 0)

    op_label = f"promote {req.source} --to {req.target or 'parent'} (selective)"
    with Transaction(project, op_label) as tx:
        plan = make_selective_plan(project, req)
        text = render_selective(project, plan, preview=False)
        if plan.is_blocked:
            raise SnakemoltError(text)
        if not plan.moves:
            return Outcome(
                text + "\n\nAll selected items already match the target (local pins preserved); no files changed."
            ), 0

        S, T = plan.source, plan.target
        cres = resolve(project, S)
        tres = resolve(project, T)
        # Every analysis whose state the plan checked: an uncommitted edit there could hide a
        # conflict that the committed file brings back.
        affected_inputs = [f for n in plan.live_affected for f in files_read_by(project, resolve(project, n))]
        clean_paths = (
            files_read_by(project, cres)
            + files_read_by(project, tres)
            + affected_inputs
            + schema.schema_files(project)
            + [project.lineage_file(n) for n in plan.edge_chain]
            + list(plan.clean_extra)
            + list(plan.writes)
            + list(plan.deletes)
        )
        tx.require_clean(clean_paths, why="selective promotion requires clean tracked inputs and destinations")
        if plan.deletes:
            tx.require_committed(plan.deletes, why="removed managed files must be recoverable from Git")
        tx.require_not_running([S, T, *plan.live_affected])
        tx.expected_digests = dict(plan.input_hashes)

        for path, data in plan.writes.items():
            tx.write(path, data, mode=plan.modes.get(path), mtime_ns=plan.mtimes.get(path))
        for path in plan.deletes:
            tx.delete(path)
            if project.analysis_scripts_dir in path.parents:
                tx.prune_empty_dirs(path.parent, project.analysis_scripts_dir)

        transfer_id = secrets.token_hex(8)
        items = [_item_record(u, S, T) for u in plan.moves]
        selectors_list = [u.selector.spec for u in plan.moves]
        file_hashes: dict[str, str | None] = {}
        for p, data in sorted(plan.writes.items()):
            raw = data if isinstance(data, bytes) else data.encode("utf-8")
            file_hashes[project.rel(p)] = scripts.sha256_bytes(raw)
        for p in sorted(plan.deletes):
            file_hashes[project.rel(p)] = None

        common = dict(
            transfer_id=transfer_id,
            chain=list(plan.edge_chain),
            selectors=selectors_list,
            renames=dict(plan.renames),
            items=items,
            file_hashes=file_hashes,
        )
        sl = lineage.load(project, S) or lineage.empty(S)
        sl.setdefault("events", []).append(
            lineage.event(project, "selective_promote", source=S, into=T,
                          removed_from_source=list(plan.source_removals), **common)
        )
        tx.write(project.lineage_file(S), lineage.dumps(sl))

        tl = lineage.load(project, T) or lineage.empty(T)
        tl.setdefault("events", []).append(
            lineage.event(project, "selective_promoted_into", **{"from": S}, target=T, **common)
        )
        tx.write(project.lineage_file(T), lineage.dumps(tl))

    link_notes = [n for who in (T, S) if (n := ensure_link(project, who))]
    changed = sorted(set([*plan.writes, *plan.deletes, project.lineage_file(S), project.lineage_file(T)]))
    notes = [text, *link_notes]
    rerun = [i.name for i in plan.impacts if i.category == "adopt"]
    if rerun:
        notes.append(
            "Promotion updated definitions only (no jobs ran and no past results were modified). "
            "To inspect reruns: 'snakemake -n' in " + ", ".join(f"results/{n}" for n in rerun) + "."
        )
    notes.append("Changed paths:\n" + "\n".join(f"  {project.rel(p)}" for p in changed))
    return Outcome(
        f"Selectively promoted {len(plan.moves)} item(s) from {S} into {T}; {S} remains live (parent {plan.source_parent}).",
        changed=changed,
        commit_message=f"Selectively promote {S} -> {T}: {', '.join(u.canonical_key for u in plan.moves)}",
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
