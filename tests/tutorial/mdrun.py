"""Run the tutorial's Markdown pages as tests.

What a page may contain:

- A ```` ```bash ```` block: commands the reader copies and runs, one per line, with no prompt.
  Empty lines and ``#`` comments are ignored; a line ending in ``\\`` continues on the next.
  ``cd DIR`` on a line of its own changes the directory for the commands that follow.
- An ```` ```output ```` block after a bash block: what that block prints. A line that is
  just ``...`` matches any number of lines; ``...`` inside a line matches any text. A bash
  block with no output block is only run, and its output is not checked.
- A fenced block with ``title="path"`` (any other language): the reader puts that content in
  the file, so the runner writes it there, relative to the current directory.
- Other fenced blocks are only shown.
- ``<!-- tutorial: fails -->`` before a bash block: its commands must exit non-zero.
- ``<!-- tutorial: skip -->`` before a block: not run (for example, installation steps).
- ``<!-- tutorial: not-tested -->`` anywhere in a page: the whole page is skipped.
"""

from __future__ import annotations

import difflib
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

ELLIPSIS = "..."
SHELL_LANGUAGES = ("bash", "sh", "shell")
_CODE_FENCE_PATTERN = re.compile(r"^(?P<indent>[ \t]*)(?P<fence>`{3,})(?P<info>.*)$")
_TUTORIAL_DIRECTIVE_PATTERN = re.compile(r"^\s*<!--\s*tutorial:\s*(?P<name>[\w-]+)\s*-->\s*$")
_FILE_TITLE_PATTERN = re.compile(r'title="(?P<title>[^"]+)"')


@dataclass
class CommandBlock:
    commands: list[str]
    line: int  # 1-based line of the block's first command in the page
    fails: bool = False
    expected: list[str] | None = None  # None: output not checked
    output_start: int = 0  # 0-based index of the first line of the output block's body
    output_end: int = 0  # 0-based index one past its last line
    indent: str = ""


@dataclass
class WriteFile:
    path: str
    content: str
    line: int


@dataclass
class TutorialPage:
    path: Path
    steps: list = field(default_factory=list)
    tested: bool = True


def tutorial_pages(directory: Path) -> list[Path]:
    """A directory's pages in reading order: index.md first, then by file name."""
    return sorted(
        Path(directory).glob("*.md"), key=lambda page_path: (page_path.name != "index.md", page_path.name)
    )


def parse_page(path: Path) -> TutorialPage:
    lines = Path(path).read_text().splitlines()
    page = TutorialPage(Path(path))
    directive = None
    preceding_commands: CommandBlock | None = None  # the bash block an output block would belong to
    line_index = 0
    while line_index < len(lines):
        match = _TUTORIAL_DIRECTIVE_PATTERN.match(lines[line_index])
        if match:
            name = match["name"]
            if name == "not-tested":
                page.tested = False
            elif name in ("fails", "skip"):
                directive = name
            else:
                raise ValueError(f"{path}:{line_index + 1}: unknown tutorial directive {name!r}")
            line_index += 1
            continue
        match = _CODE_FENCE_PATTERN.match(lines[line_index])
        if not match:
            line_index += 1
            continue
        indent, fence, fence_info = match["indent"], match["fence"], match["info"].strip()
        start = line_index + 1
        end = start
        while end < len(lines) and not (lines[end].strip() == fence and lines[end].startswith(indent)):
            end += 1
        if end == len(lines):
            raise ValueError(f"{path}:{line_index + 1}: code block is never closed")
        body = [_dedent(line, indent) for line in lines[start:end]]
        language = fence_info.split()[0] if fence_info else ""
        if language == "output":
            if directive != "skip":
                if preceding_commands is None:
                    raise ValueError(f"{path}:{line_index + 1}: output block without a bash block before it")
                (
                    preceding_commands.expected,
                    preceding_commands.output_start,
                    preceding_commands.output_end,
                    preceding_commands.indent,
                ) = body, start, end, indent
            preceding_commands = None
        elif directive == "skip":
            preceding_commands = None
        elif language in SHELL_LANGUAGES:
            preceding_commands = CommandBlock(_command_lines(body), start + 1, fails=directive == "fails")
            page.steps.append(preceding_commands)
        else:
            title_match = _FILE_TITLE_PATTERN.search(fence_info)
            if title_match:
                page.steps.append(WriteFile(title_match["title"], "\n".join(body) + "\n", line_index + 1))
            preceding_commands = None
        directive = None
        line_index = end + 1
    return page


def _dedent(line: str, indent: str) -> str:
    return line[len(indent):] if line.startswith(indent) else line.lstrip()


def _command_lines(body: list[str]) -> list[str]:
    commands, pending = [], ""
    for line in body:
        if line.rstrip().endswith("\\"):
            pending += line.rstrip()[:-1] + " "
            continue
        line = pending + line.lstrip() if pending else line
        pending = ""
        if line.strip() and not line.lstrip().startswith("#"):
            commands.append(line.strip())
    return commands


# --- matching ---------------------------------------------------------------------------


def normalize_output(text: str) -> list[str]:
    """Lines without trailing spaces, with runs of inner blanks collapsed, minus blank ends."""
    normalized_lines = []
    for line in text.splitlines():
        line = line.rstrip()
        indentation = line[: len(line) - len(line.lstrip())]
        normalized_lines.append(indentation + re.sub(r"[ \t]+", " ", line.lstrip()))
    while normalized_lines and not normalized_lines[0]:
        normalized_lines.pop(0)
    while normalized_lines and not normalized_lines[-1]:
        normalized_lines.pop()
    return normalized_lines


def _line_matches(pattern: str, line: str) -> bool:
    if ELLIPSIS not in pattern:
        return pattern == line
    line_pattern = ".*".join(re.escape(literal_part) for literal_part in pattern.split(ELLIPSIS))
    return re.fullmatch(line_pattern, line, flags=re.S) is not None


def output_matches(expected: list[str], actual: list[str]) -> bool:
    """True if every expected line matches, where a line of just '...' matches any lines."""
    match_cache: dict[tuple[int, int], bool] = {}

    def matches_from(expected_index: int, actual_index: int) -> bool:
        key = (expected_index, actual_index)
        if key in match_cache:
            return match_cache[key]
        if expected_index == len(expected):
            is_match = actual_index == len(actual)
        elif expected[expected_index] == ELLIPSIS:
            is_match = matches_from(expected_index + 1, actual_index) or (
                actual_index < len(actual) and matches_from(expected_index, actual_index + 1)
            )
        else:
            is_match = (
                actual_index < len(actual)
                and _line_matches(expected[expected_index], actual[actual_index])
                and matches_from(expected_index + 1, actual_index + 1)
            )
        match_cache[key] = is_match
        return is_match

    return matches_from(0, 0)


# --- running ----------------------------------------------------------------------------


class StepFailed(AssertionError):
    pass


@dataclass
class TutorialSession:
    """The reader's terminal: a directory that persists across commands and pages."""

    cwd: Path
    env: dict
    root: Path  # replaced by '...' in output written back to the page
    update: bool = False
    updates: dict = field(default_factory=dict)  # page path -> [(start, end, indent, lines)]

    def run_page(self, page: TutorialPage) -> None:
        for step in page.steps:
            if isinstance(step, WriteFile):
                target = self.cwd / step.path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(step.content)
            else:
                self._run_command_block(page, step)

    def _run_command_block(self, page: TutorialPage, block: CommandBlock) -> None:
        source_location = f"{page.path.name}:{block.line}"
        output = ""
        for command in block.commands:
            words = shlex.split(command)
            if words and words[0] == "cd":
                if len(words) != 2:
                    raise StepFailed(f"{source_location}: write 'cd DIR' on a line of its own")
                destination_dir = (self.cwd / words[1]).resolve()
                if not destination_dir.is_dir():
                    raise StepFailed(f"{source_location}: cd: no such directory {words[1]}")
                self.cwd = destination_dir
                continue
            command_result = subprocess.run(
                ["bash", "-c", command],
                cwd=self.cwd,
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            command_output = command_result.stdout.replace(str(self.root), ELLIPSIS)
            if block.fails and command_result.returncode == 0:
                raise StepFailed(f"{source_location}: `{command}` should fail but exited 0:\n{command_output}")
            if not block.fails and command_result.returncode != 0:
                raise StepFailed(
                    f"{source_location}: `{command}` exited {command_result.returncode}:\n{command_output}"
                )
            output += command_output
        if block.expected is None:
            return
        expected = normalize_output("\n".join(block.expected))
        actual = normalize_output(output)
        if output_matches(expected, actual):
            return
        if self.update:
            body = output.rstrip("\n").splitlines()
            self.updates.setdefault(page.path, []).append(
                (block.output_start, block.output_end, block.indent, body)
            )
            return
        displayed_commands = "; ".join(block.commands)
        diff = "\n".join(difflib.unified_diff(expected, actual, "page", "actual", lineterm=""))
        raise StepFailed(f"{source_location}: output of `{displayed_commands}` differs from the page:\n{diff}")

    def write_updates(self) -> list[Path]:
        """Put the real output of every mismatched block back into its page."""
        for path, edits in self.updates.items():
            lines = path.read_text().splitlines()
            for start, end, indent, body in sorted(edits, reverse=True):
                lines[start:end] = [(indent + output_line).rstrip() if output_line else "" for output_line in body]
            path.write_text("\n".join(lines) + "\n")
        return sorted(self.updates)
