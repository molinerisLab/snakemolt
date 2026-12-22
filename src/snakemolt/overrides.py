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
from .scan import defined_names, scan_file, scan_text


def stub_hint(root: str) -> list[str]:
    """Comment lines of the stub that ``snakemolt override`` appends (without indentation)."""
    return [
        "# Change only what this analysis needs, for example:",
        "# params:",
        "#     threshold=0.01,",
        f"# Relative paths resolve like those of {root}; for a file of",
        '# your own use SM.path("scripts/..."), a path under workflow/.',
    ]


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
        return [
            [version.name for version in reversed(versions)] + [root]
            for root, versions in self.versions.items()
            if versions
        ]

    def newest(self, rule: str) -> str:
        root = self.root_of(rule)
        versions = self.versions.get(root)
        return versions[-1].name if versions else root

    def pass_on_settings(self, settings: dict, merge=lambda inherited, own: own) -> None:
        """Give each override the per-rule setting (threads, group, ...) of the rule it extends.

        ``settings`` maps rule names to values. An override's own value wins, unless ``merge``
        combines the two.
        """
        for versions in self.versions.values():
            for version in versions:  # oldest first, so a setting travels down the whole chain
                if version.extends in settings:
                    inherited = settings[version.extends]
                    own = settings.get(version.name)
                    settings[version.name] = inherited if own is None else merge(inherited, own)

    def root_of(self, rule: str) -> str:
        for root, versions in self.versions.items():
            if rule == root or any(version.name == rule for version in versions):
                return root
        return rule


def candidate_files(project: Project, resolved: Resolved) -> list[tuple[str, Path]]:
    """Every rule file the analysis would include, whether it exists or not.

    Clean checks need the missing ones too: an uncommitted deletion changes what runs.
    """
    names = [resolved.name] if resolved.frozen else resolved.chain
    return [(analysis_name, project.rules_file(analysis_name)) for analysis_name in names]


def chain_files(project: Project, resolved: Resolved,
                texts: dict[Path, str | None] | None = None) -> list[tuple[str, Path]]:
    """The rule files the analysis includes, ancestors first.

    A ``None`` entry in ``texts`` denotes a file removed in a virtual overlay.
    """
    texts = texts or {}
    rule_files: list[tuple[str, Path]] = []
    for analysis_name, rules_path in candidate_files(project, resolved):
        if rules_path in texts:
            if texts[rules_path] is not None:
                rule_files.append((analysis_name, rules_path))
        elif rules_path.is_file():
            rule_files.append((analysis_name, rules_path))
    return rule_files


def redefined_names(project: Project, resolved: Resolved,
                    texts: dict[Path, str | None] | None = None) -> dict[str, str]:
    """Python names that the analysis's own rule file defines differently than a file included before it.

    Returns the last such file for each name. Rule files share one namespace: a rule that reads a
    name only when it runs, as in a lambda or a shell command, gets the definition included last.
    """
    rule_files = chain_files(project, resolved, texts)
    if resolved.frozen or not rule_files or rule_files[-1][0] != resolved.name:
        return {}
    texts = texts or {}

    def names_in(rules_path: Path) -> dict[str, set[str]]:
        text = texts[rules_path] if rules_path in texts else rules_path.read_text()
        return defined_names(text, project.rel(rules_path))

    modules = project.workflow_dir / "modules"  # each module has its own namespace
    included_before = [path for path in project.shared_rule_files() if modules not in path.parents]
    included_before += [rules_path for _analysis, rules_path in rule_files[:-1]]
    effective = {
        name: (definitions, project.rel(rules_path))
        for rules_path in included_before
        for name, definitions in names_in(rules_path).items()
    }
    return {
        name: effective[name][1]
        for name, definitions in names_in(rule_files[-1][1]).items()
        if name in effective and definitions != effective[name][0]
    }


def plan(project: Project, resolved: Resolved, texts: dict[Path, str | None] | None = None) -> OverridePlan:
    override_plan = analyze(chain_files(project, resolved, texts), project=project, texts=texts)
    texts = texts or {}
    for _analysis, rules_path in candidate_files(project, resolved):
        if rules_path not in texts and rules_path.is_symlink() and not rules_path.exists():
            override_plan.problems.append(
                f"{project.rel(rules_path)}: broken symlink (points to {os.readlink(rules_path)!r}, which does not exist)."
            )
    return override_plan


def copied_ranges(text: str) -> list[tuple[int, int]]:
    """Line ranges (1-based, inclusive) of blocks that freeze copied from ancestors."""
    ranges, start = [], None
    for line_number, line in enumerate(text.splitlines(), start=1):
        if line.startswith(FROZEN_BLOCK_START):
            start = line_number
        elif line.startswith(FROZEN_BLOCK_END) and start is not None:
            ranges.append((start, line_number))
            start = None
    return ranges


def analyze(files: list[tuple[str, Path]], project: Project | None = None,
            texts: dict[Path, str] | None = None) -> OverridePlan:
    """``texts`` replaces the content of some files (to check a change before writing it)."""
    override_plan = OverridePlan(files=list(files))
    defined: dict[str, Path] = {}
    rel = (lambda rules_path: project.rel(rules_path)) if project else str

    def define(name: str, rules_path: Path, line: int) -> bool:
        if name in defined:
            override_plan.problems.append(
                f"{rel(rules_path)}:{line}: rule {name!r} is already defined in {rel(defined[name])}."
            )
            return False
        defined[name] = rules_path
        override_plan.lines[name] = line
        return True

    texts = texts or {}
    for analysis, rules_path in files:
        text = texts[rules_path] if rules_path in texts else rules_path.read_text()
        scan_result = scan_text(text, rules_path)
        copied = copied_ranges(text)

        def is_own_line(line: int) -> bool:  # written by this analysis, not copied by freeze
            return not any(start_line <= line <= end_line for start_line, end_line in copied)

        override_plan.problems.extend(scan_result.errors)
        for line_number, line in scan_result.handlers:
            override_plan.problems.append(
                f"{rel(rules_path)}:{line}: '{line_number}:' is not allowed in analysis rule files; "
                "define it in workflow/Snakefile, for all analyses."
            )
        for rule in scan_result.rules:
            if is_own_line(rule.line) and not rule.name.endswith(f"_{analysis}"):
                override_plan.problems.append(
                    f"{rel(rules_path)}:{rule.line}: new rule {rule.name!r} must end with '_{analysis}'."
                )
            if define(rule.name, rules_path, rule.line):
                override_plan.new_rules.append((rule.name, analysis, rules_path))
        for use_rule in scan_result.use_rules:
            if use_rule.module:
                override_plan.problems.append(
                    f"{rel(rules_path)}:{use_rule.line}: module imports belong in workflow/Snakefile, not in an analysis rule file."
                )
                continue
            if not use_rule.new or not use_rule.with_:
                override_plan.problems.append(
                    f"{rel(rules_path)}:{use_rule.line}: write overrides as 'use rule {use_rule.base} as <name> with:'."
                )
                continue
            if is_own_line(use_rule.line) and not use_rule.new.endswith(f"_{analysis}"):
                override_plan.problems.append(
                    f"{rel(rules_path)}:{use_rule.line}: override {use_rule.new!r} must end with '_{analysis}'."
                )
            root = override_plan.root_of(use_rule.base)
            versions = override_plan.versions.setdefault(root, [])
            if versions and use_rule.base != versions[-1].name:
                newest = versions[-1]
                if use_rule.doc.get("supersedes") != newest.name:
                    override_plan.problems.append(
                        f"Competing overrides of rule {root!r}: {use_rule.new!r} ({rel(rules_path)}:{use_rule.line}) extends "
                        f"{use_rule.base!r}, but the newest version in the chain is {newest.name!r} "
                        f"({rel(newest.file)}:{newest.line}). Either write "
                        f"'use rule {newest.name} as {use_rule.new} with:', or keep yours and mark it with "
                        f"'#: @supersedes: {newest.name}' on the line above."
                    )
            if define(use_rule.new, rules_path, use_rule.line):
                versions.append(
                    Version(
                        use_rule.new,
                        analysis,
                        rules_path,
                        use_rule.line,
                        use_rule.base,
                        copied=not is_own_line(use_rule.line),
                        supersedes=use_rule.doc.get("supersedes"),
                    )
                )
    return override_plan


def require_clean(override_plan: OverridePlan) -> None:
    if override_plan.problems:
        raise SnakemoltError(
            "\n".join(["Rule overrides cannot be used:", *("  " + problem for problem in override_plan.problems)])
        )


def _segments(text: str, origin: str) -> list[tuple[str, list[str]]]:
    """Split a file into (origin, lines): blocks copied earlier keep their recorded origin."""
    segments: list[tuple[str, list[str]]] = []
    current_origin, current_lines = origin, []
    inside = False
    for line in text.splitlines():
        if line.startswith(FROZEN_BLOCK_START):
            if current_lines:
                segments.append((current_origin, current_lines))
            words = line[len(FROZEN_BLOCK_START):].split()
            current_origin, current_lines, inside = (words[0] if words else origin), [], True
        elif line.startswith(FROZEN_BLOCK_END) and inside:
            segments.append((current_origin, current_lines))
            current_origin, current_lines, inside = origin, [], False
        else:
            current_lines.append(line)
    if current_lines:
        segments.append((current_origin, current_lines))
    return [
        (segment_origin, segment_lines)
        for segment_origin, segment_lines in segments
        if any(line.strip() for line in segment_lines)
    ]


def _split_header(text: str) -> tuple[str, str]:
    """The leading ``#: @module:`` comment block of a rule file, and the rest.

    The block ends at the first blank line or the first line that is not a comment: a rule
    may follow it directly. Then the tagged ``#:`` lines after ``@module`` (``@summary``,
    ``@supersedes``...) annotate that rule, and stay with it.
    """
    lines = text.splitlines(keepends=True)
    if not lines or not lines[0].startswith("#: @module"):
        return "", text
    header_end = 0
    while header_end < len(lines) and lines[header_end].strip() and lines[header_end].lstrip().startswith("#"):
        header_end += 1
    if header_end < len(lines) and lines[header_end].strip():  # the comments run straight into a statement
        first_tag = 1
        while first_tag < header_end and not _TAGGED.match(lines[first_tag]):
            first_tag += 1
        header_end = first_tag
    return "".join(lines[:header_end]), "".join(lines[header_end:])


def frozen_rules_text(project: Project, analysis: str, files: list[tuple[str, Path]],
                      frozen_from: str | None) -> str | None:
    """Content of ``workflow/rules/<analysis>.smk`` after freeze, or None if nothing changes.

    Ancestor files are copied verbatim, base first, each inside a marked block; the rules keep
    their names. The analysis's own content follows, since its overrides extend those versions.
    """
    own_file = project.rules_file(analysis)
    ancestors = [(analysis_name, rules_path) for analysis_name, rules_path in files if analysis_name != analysis]
    if not ancestors:
        return None
    own = own_file.read_text() if own_file.is_file() else ""
    header, rest = _split_header(own)
    if not header:
        header = f"#: @module: Rule overrides of analysis {analysis}.\n"
    note = (f"# Frozen from {frozen_from}: the blocks below are copies of its chain's overrides; "
            "their rules keep the names they had there.\n")
    parts = [header.rstrip("\n") + "\n", note]
    for _, rules_path in ancestors:
        for origin, lines in _segments(rules_path.read_text(), project.rel(rules_path)):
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
    source = "".join(source_line + "\n" for source_line in lines)
    level = 0
    base_level: int | None = None
    depth = 0
    fdepth = 0
    at_start = True
    last_token_end: int | None = None
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.INDENT:
                level += 1
                continue
            if token.type == tokenize.DEDENT:
                level = max(0, level - 1)
                continue
            if token.type == tokenize.NEWLINE:
                at_start = True
                continue
            if token.type in (tokenize.NL, tokenize.COMMENT, tokenize.ENDMARKER, tokenize.ENCODING):
                continue
            if token.start[0] >= line:
                if base_level is None:
                    base_level = level
                    at_start = False
                elif at_start and depth == 0 and fdepth == 0 and level <= base_level and token.start[0] > line:
                    return token.start[0] - 1, last_token_end
                else:
                    at_start = False
                last_token_end = token.end[0]
            else:
                at_start = False
            if token.type == tokenize.OP:
                if token.string in "([{":
                    depth += 1
                elif token.string in ")]}":
                    depth = max(0, depth - 1)
            elif token.type == _FSTRING_START:
                fdepth += 1
            elif token.type == _FSTRING_END:
                fdepth = max(0, fdepth - 1)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None, None
    return len(lines), last_token_end


def block_text(text: str, line: int) -> str:
    """The ``use rule``/``rule`` statement starting at ``line`` (1-based), up to the next sibling."""
    lines = text.splitlines()
    end, keep_through = _statement_end(lines, line)
    base_indent = len(lines[line - 1]) - len(lines[line - 1].lstrip())
    out = [lines[line - 1]]
    for i, source_line in enumerate(lines[line:], start=line):
        if end is not None and i >= end:
            break
        if (
            end is None
            and source_line.strip()
            and (len(source_line) - len(source_line.lstrip())) <= base_indent
            and not source_line.lstrip().startswith("#")
        ):
            break
        if source_line.startswith(FROZEN_BLOCK_END):
            break
        out.append(source_line)
    minimum_length = max(1, keep_through - (line - 1)) if keep_through is not None else 0
    while len(out) > minimum_length and (not out[-1].strip() or out[-1].lstrip().startswith("#")):
        out.pop()  # trailing blank lines and the next statement's comments
    return "\n".join(out) + "\n"


def version_blocks(
    override_plan: OverridePlan, texts: dict[Path, str] | None = None
) -> dict[str, list[tuple[str, str]]]:
    """For each overridden rule: (version name, statement text), oldest first."""
    texts = texts or {}
    cache: dict[Path, str] = {}

    def read(rules_path: Path) -> str:
        if rules_path not in cache:
            cache[rules_path] = texts[rules_path] if rules_path in texts else rules_path.read_text()
        return cache[rules_path]

    return {
        root: [(version.name, block_text(read(version.file), version.line)) for version in versions]
        for root, versions in override_plan.versions.items()
    }


def added_blocks(override_plan: OverridePlan, texts: dict[Path, str] | None = None) -> dict[str, str]:
    """For each rule or checkpoint the chain adds (not an override): its statement text."""
    texts = texts or {}
    cache: dict[Path, str] = {}

    def read(rules_path: Path) -> str:
        if rules_path not in cache:
            cache[rules_path] = texts[rules_path] if rules_path in texts else rules_path.read_text()
        return cache[rules_path]

    return {
        name: block_text(read(rules_path), override_plan.lines[name])
        for name, _analysis, rules_path in override_plan.new_rules
    }


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]
