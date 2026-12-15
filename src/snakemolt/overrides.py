"""Analysis-specific rule overrides.

Analysis ``A`` overrides shared rule ``R`` with ``use rule R as R_A with:``; to extend its parent's
version it writes ``use rule R_P as R_A with:``. A live analysis includes the rule files of its
chain, ancestor first, stopping at the nearest frozen ancestor; a frozen analysis includes only its
own file. Each override of ``R`` must extend the newest version of ``R`` defined earlier in the
chain, unless its ``#:`` block says ``@supersedes: <that version>``. Ownership comes from the file
a rule is written in, never from parsing the name.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

from .errors import SnakemoltError
from .project import Project
from .resolve import Resolved
from .scan import scan_file, scan_text


def stub_hint(root: str) -> list[str]:
    """Comment lines of the stub that ``snakemolt override`` appends (without indentation)."""
    return [
        "# Change only what this analysis needs, for example:",
        "# params:",
        "#     threshold=0.01,",
        f"# Relative paths resolve like those of {root}; for a file of",
        '# your own use SM.path("scripts/..."), a path under workflow/.',
    ]


_STUB_HINT_FIXED = frozenset(stub_hint("\0")) - {stub_hint("\0")[3]}
_STUB_HINT_ROOT_RE = re.compile(r"# Relative paths resolve like those of \S+; for a file of")


def is_stub_hint(line: str) -> bool:
    """Whether ``line`` is one of the stub's own hint comments, which carry nothing of the user's."""
    s = line.strip()
    return s in _STUB_HINT_FIXED or bool(_STUB_HINT_ROOT_RE.fullmatch(s))


FROZEN_BLOCK_START = "# >>> snakemolt: copied from "
_TAGGED = re.compile(r"^\s*#:\s*@[\w-]+\s*:")
FROZEN_BLOCK_END = "# <<< snakemolt"
FINGERPRINT_VERSION = 2
_FSTRING_START = getattr(tokenize, "FSTRING_START", None)
_FSTRING_END = getattr(tokenize, "FSTRING_END", None)


@dataclass
class Version:
    name: str
    analysis: str
    file: Path
    line: int
    extends: str
    copied: bool = False  # in a block that freeze copied from an ancestor's file
    supersedes: str | None = None


@dataclass
class OverridePlan:
    files: list[tuple[str, Path]] = field(default_factory=list)  # (analysis, file), include order
    versions: dict[str, list[Version]] = field(default_factory=dict)  # shared rule -> oldest..newest
    new_rules: list[tuple[str, str, Path]] = field(default_factory=list)  # (rule, analysis, file)
    lines: dict[str, int] = field(default_factory=dict)  # rule or version -> line in its file
    problems: list[str] = field(default_factory=list)

    def ruleorder_groups(self) -> list[list[str]]:
        """For each overridden rule: its versions newest first, then the shared rule."""
        return [[v.name for v in reversed(vs)] + [root] for root, vs in self.versions.items() if vs]

    def newest(self, rule: str) -> str:
        root = self.root_of(rule)
        vs = self.versions.get(root)
        return vs[-1].name if vs else root

    def root_of(self, rule: str) -> str:
        for root, vs in self.versions.items():
            if rule == root or any(v.name == rule for v in vs):
                return root
        return rule


def candidate_files(project: Project, resolved: Resolved) -> list[tuple[str, Path]]:
    """Every rule file the analysis would include, whether it exists or not.

    Clean checks need the missing ones too: an uncommitted deletion changes what runs.
    """
    names = [resolved.name] if resolved.frozen else resolved.chain
    return [(n, project.rules_file(n)) for n in names]


def chain_files(project: Project, resolved: Resolved,
                texts: dict[Path, str | None] | None = None) -> list[tuple[str, Path]]:
    """The rule files the analysis includes, ancestors first.

    A ``None`` entry in ``texts`` denotes a file removed in a virtual overlay.
    """
    texts = texts or {}
    out: list[tuple[str, Path]] = []
    for n, f in candidate_files(project, resolved):
        if f in texts:
            if texts[f] is not None:
                out.append((n, f))
        elif f.is_file():
            out.append((n, f))
    return out


def plan(project: Project, resolved: Resolved, texts: dict[Path, str | None] | None = None) -> OverridePlan:
    p = analyze(chain_files(project, resolved, texts), project=project, texts=texts)
    texts = texts or {}
    for _a, f in candidate_files(project, resolved):
        if f not in texts and f.is_symlink() and not f.exists():
            p.problems.append(
                f"{project.rel(f)}: broken symlink (points to {os.readlink(f)!r}, which does not exist)."
            )
    return p


def copied_ranges(text: str) -> list[tuple[int, int]]:
    """Line ranges (1-based, inclusive) of blocks that freeze copied from ancestors."""
    ranges, start = [], None
    for i, line in enumerate(text.splitlines(), start=1):
        if line.startswith(FROZEN_BLOCK_START):
            start = i
        elif line.startswith(FROZEN_BLOCK_END) and start is not None:
            ranges.append((start, i))
            start = None
    return ranges


def analyze(files: list[tuple[str, Path]], project: Project | None = None,
            texts: dict[Path, str] | None = None) -> OverridePlan:
    """``texts`` replaces the content of some files (to check a change before writing it)."""
    p = OverridePlan(files=list(files))
    defined: dict[str, Path] = {}
    rel = (lambda f: project.rel(f)) if project else str

    def define(name: str, f: Path, line: int) -> bool:
        if name in defined:
            p.problems.append(
                f"{rel(f)}:{line}: rule {name!r} is already defined in {rel(defined[name])}."
            )
            return False
        defined[name] = f
        p.lines[name] = line
        return True

    texts = texts or {}
    for analysis, f in files:
        text = texts[f] if f in texts else f.read_text()
        res = scan_text(text, f)
        copied = copied_ranges(text)

        def own(line: int) -> bool:  # written by this analysis, not copied by freeze
            return not any(a <= line <= b for a, b in copied)

        p.problems.extend(res.errors)
        for h, line in res.handlers:
            p.problems.append(
                f"{rel(f)}:{line}: '{h}:' is not allowed in analysis rule files; "
                "Snakemolt registers the run handlers."
            )
        for r in res.rules:
            if own(r.line) and not r.name.endswith(f"_{analysis}"):
                p.problems.append(
                    f"{rel(f)}:{r.line}: new rule {r.name!r} must end with '_{analysis}'."
                )
            if define(r.name, f, r.line):
                p.new_rules.append((r.name, analysis, f))
        for u in res.use_rules:
            if u.module:
                p.problems.append(
                    f"{rel(f)}:{u.line}: module imports belong in workflow/Snakefile, not in an analysis rule file."
                )
                continue
            if not u.new or not u.with_:
                p.problems.append(
                    f"{rel(f)}:{u.line}: write overrides as 'use rule {u.base} as <name> with:'."
                )
                continue
            if own(u.line) and not u.new.endswith(f"_{analysis}"):
                p.problems.append(
                    f"{rel(f)}:{u.line}: override {u.new!r} must end with '_{analysis}'."
                )
            root = p.root_of(u.base)
            versions = p.versions.setdefault(root, [])
            if versions and u.base != versions[-1].name:
                newest = versions[-1]
                if u.doc.get("supersedes") != newest.name:
                    p.problems.append(
                        f"Competing overrides of rule {root!r}: {u.new!r} ({rel(f)}:{u.line}) extends "
                        f"{u.base!r}, but the newest version in the chain is {newest.name!r} "
                        f"({rel(newest.file)}:{newest.line}). Either write "
                        f"'use rule {newest.name} as {u.new} with:', or keep yours and mark it with "
                        f"'#: @supersedes: {newest.name}' on the line above."
                    )
            if define(u.new, f, u.line):
                versions.append(
                    Version(u.new, analysis, f, u.line, u.base, copied=not own(u.line),
                            supersedes=u.doc.get("supersedes"))
                )
    return p


def require_clean(p: OverridePlan) -> None:
    if p.problems:
        raise SnakemoltError("\n".join(["Rule overrides cannot be used:", *("  " + x for x in p.problems)]))


def _segments(text: str, origin: str) -> list[tuple[str, list[str]]]:
    """Split a file into (origin, lines): blocks copied earlier keep their recorded origin."""
    out: list[tuple[str, list[str]]] = []
    cur_origin, cur = origin, []
    inside = False
    for line in text.splitlines():
        if line.startswith(FROZEN_BLOCK_START):
            if cur:
                out.append((cur_origin, cur))
            words = line[len(FROZEN_BLOCK_START):].split()
            cur_origin, cur, inside = (words[0] if words else origin), [], True
        elif line.startswith(FROZEN_BLOCK_END) and inside:
            out.append((cur_origin, cur))
            cur_origin, cur, inside = origin, [], False
        else:
            cur.append(line)
    if cur:
        out.append((cur_origin, cur))
    return [(o, ls) for o, ls in out if any(l.strip() for l in ls)]


def _split_header(text: str) -> tuple[str, str]:
    """The leading ``#: @module:`` comment block of a rule file, and the rest.

    The block ends at the first blank line or the first line that is not a comment: a rule
    may follow it directly. Then the tagged ``#:`` lines after ``@module`` (``@summary``,
    ``@supersedes``...) annotate that rule, and stay with it.
    """
    lines = text.splitlines(keepends=True)
    if not lines or not lines[0].startswith("#: @module"):
        return "", text
    n = 0
    while n < len(lines) and lines[n].strip() and lines[n].lstrip().startswith("#"):
        n += 1
    if n < len(lines) and lines[n].strip():  # the comments run straight into a statement
        m = 1
        while m < n and not _TAGGED.match(lines[m]):
            m += 1
        n = m
    return "".join(lines[:n]), "".join(lines[n:])


def frozen_rules_text(project: Project, analysis: str, files: list[tuple[str, Path]],
                      frozen_from: str | None) -> str | None:
    """Content of ``workflow/rules/<analysis>.smk`` after freeze, or None if nothing changes.

    Ancestor files are copied verbatim, base first, each inside a marked block; the rules keep
    their names. The analysis's own content follows, since its overrides extend those versions.
    """
    own_file = project.rules_file(analysis)
    ancestors = [(a, f) for a, f in files if a != analysis]
    if not ancestors:
        return None
    own = own_file.read_text() if own_file.is_file() else ""
    header, rest = _split_header(own)
    if not header:
        header = f"#: @module: Rule overrides of analysis {analysis}.\n"
    note = (f"# Frozen from {frozen_from}: the blocks below are copies of its chain's overrides; "
            "their rules keep the names they had there.\n")
    parts = [header.rstrip("\n") + "\n", note]
    for _, f in ancestors:
        for origin, lines in _segments(f.read_text(), project.rel(f)):
            body = "\n".join(lines).strip("\n")
            parts.append(f"\n{FROZEN_BLOCK_START}{origin}\n{body}\n{FROZEN_BLOCK_END}\n")
    if rest.strip():
        parts.append("\n" + rest.lstrip("\n"))
    text = "".join(parts)
    return text if text.endswith("\n") else text + "\n"


def _statement_end(lines: list[str], line: int) -> tuple[int | None, int | None]:
    """``(end, keep_through)`` (0-based exclusive) for the statement at ``line`` (1-based).

    A multi-line string, f-string, bracketed expression, or backslash continuation may hold lines
    at or left of the statement's indentation; ``keep_through`` marks the last line of the last
    non-trivia token belonging to the statement so trailing comment stripping never drops a closing
    multiline-string line that begins with ``#``. Returns ``(None, None)`` if the text does not
    tokenize.
    """
    # Tokenize from line 1 so outer indentation levels remain on the tokenizer's stack; otherwise a
    # dedent to an enclosing block after a deeply nested rule raises IndentationError.
    source = "".join(l + "\n" for l in lines)
    level = 0
    base_level: int | None = None
    depth = 0
    fdepth = 0
    at_start = True
    last_tok_end: int | None = None
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.INDENT:
                level += 1
                continue
            if tok.type == tokenize.DEDENT:
                level = max(0, level - 1)
                continue
            if tok.type == tokenize.NEWLINE:
                at_start = True
                continue
            if tok.type in (tokenize.NL, tokenize.COMMENT, tokenize.ENDMARKER, tokenize.ENCODING):
                continue
            if tok.start[0] >= line:
                if base_level is None:
                    base_level = level
                    at_start = False
                elif at_start and depth == 0 and fdepth == 0 and level <= base_level and tok.start[0] > line:
                    return tok.start[0] - 1, last_tok_end
                else:
                    at_start = False
                last_tok_end = tok.end[0]
            else:
                at_start = False
            if tok.type == tokenize.OP:
                if tok.string in "([{":
                    depth += 1
                elif tok.string in ")]}":
                    depth = max(0, depth - 1)
            elif tok.type == _FSTRING_START:
                fdepth += 1
            elif tok.type == _FSTRING_END:
                fdepth = max(0, fdepth - 1)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None, None
    return len(lines), last_tok_end


def block_text(text: str, line: int) -> str:
    """The ``use rule``/``rule`` statement starting at ``line`` (1-based), up to the next sibling."""
    lines = text.splitlines()
    end, keep_through = _statement_end(lines, line)
    base_indent = len(lines[line - 1]) - len(lines[line - 1].lstrip())
    out = [lines[line - 1]]
    for i, l in enumerate(lines[line:], start=line):
        if end is not None and i >= end:
            break
        if end is None and l.strip() and (len(l) - len(l.lstrip())) <= base_indent and not l.lstrip().startswith("#"):
            break
        if l.startswith(FROZEN_BLOCK_END):
            break
        out.append(l)
    min_len = max(1, keep_through - (line - 1)) if keep_through is not None else 0
    while len(out) > min_len and (not out[-1].strip() or out[-1].lstrip().startswith("#")):
        out.pop()  # trailing blank lines and the next statement's comments
    return "\n".join(out) + "\n"


def version_blocks(p: OverridePlan, texts: dict[Path, str] | None = None) -> dict[str, list[tuple[str, str]]]:
    """For each overridden rule: (version name, statement text), oldest first."""
    texts = texts or {}
    cache: dict[Path, str] = {}

    def read(f: Path) -> str:
        if f not in cache:
            cache[f] = texts[f] if f in texts else f.read_text()
        return cache[f]

    return {root: [(v.name, block_text(read(v.file), v.line)) for v in vs] for root, vs in p.versions.items()}


def added_blocks(p: OverridePlan, texts: dict[Path, str] | None = None) -> dict[str, str]:
    """For each rule or checkpoint the chain adds (not an override): its statement text."""
    texts = texts or {}
    cache: dict[Path, str] = {}

    def read(f: Path) -> str:
        if f not in cache:
            cache[f] = texts[f] if f in texts else f.read_text()
        return cache[f]

    return {name: block_text(read(f), p.lines[name]) for name, _a, f in p.new_rules}


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]
