"""Run the tutorial's Markdown pages as tests.

What a page may contain:

- A ```` ```console ```` block: lines starting with ``$ `` are commands, and the lines after a
  command are its expected output. A line that is just ``...`` matches any number of lines;
  ``...`` inside a line matches any text. A command with no expected lines is only run, and
  its output is not checked. ``cd DIR`` on its own line changes the directory for the commands
  that follow.
- A fenced block with ``title="path"`` (any language but console): the reader puts that
  content in the file, so the runner writes it there, relative to the current directory.
- Other fenced blocks are only shown.
- ``<!-- tutorial: fails -->`` before a console block: its commands must exit non-zero.
- ``<!-- tutorial: skip -->`` before a block: not run.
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
_FENCE = re.compile(r"^(?P<indent>[ \t]*)(?P<fence>`{3,})(?P<info>.*)$")
_DIRECTIVE = re.compile(r"^\s*<!--\s*tutorial:\s*(?P<name>[\w-]+)\s*-->\s*$")
_TITLE = re.compile(r'title="(?P<title>[^"]+)"')


@dataclass
class Command:
    cmd: str
    expected: list[str]
    line: int  # 1-based line of the command in the page
    out_start: int  # 0-based index of the first expected-output line in the page
    out_end: int  # 0-based index one past the last expected-output line
    indent: str = ""
    fails: bool = False


@dataclass
class WriteFile:
    path: str
    content: str
    line: int


@dataclass
class Page:
    path: Path
    steps: list = field(default_factory=list)
    tested: bool = True


def pages(directory: Path) -> list[Path]:
    """A directory's pages in reading order: index.md first, then by file name."""
    return sorted(Path(directory).glob("*.md"), key=lambda p: (p.name != "index.md", p.name))


def parse(path: Path) -> Page:
    lines = Path(path).read_text().splitlines()
    page = Page(Path(path))
    directive = None
    i = 0
    while i < len(lines):
        m = _DIRECTIVE.match(lines[i])
        if m:
            name = m["name"]
            if name == "not-tested":
                page.tested = False
            elif name in ("fails", "skip"):
                directive = name
            else:
                raise ValueError(f"{path}:{i + 1}: unknown tutorial directive {name!r}")
            i += 1
            continue
        m = _FENCE.match(lines[i])
        if not m:
            i += 1
            continue
        indent, fence, info = m["indent"], m["fence"], m["info"].strip()
        start = i + 1
        end = start
        while end < len(lines) and not (lines[end].strip() == fence and lines[end].startswith(indent)):
            end += 1
        if end == len(lines):
            raise ValueError(f"{path}:{i + 1}: code block is never closed")
        body = [_dedent(line, indent) for line in lines[start:end]]
        lang = info.split()[0] if info else ""
        if directive != "skip":
            if lang == "console":
                page.steps.extend(_commands(body, start, indent, fails=directive == "fails", path=path))
            else:
                t = _TITLE.search(info)
                if t:
                    page.steps.append(WriteFile(t["title"], "\n".join(body) + "\n", i + 1))
        directive = None
        i = end + 1
    return page


def _dedent(line: str, indent: str) -> str:
    return line[len(indent):] if line.startswith(indent) else line.lstrip()


def _commands(body: list[str], first: int, indent: str, fails: bool, path) -> list[Command]:
    cmds: list[Command] = []
    for k, line in enumerate(body):
        if line.startswith("$ "):
            if cmds:
                cmds[-1].out_end = first + k
            cmds.append(Command(line[2:], [], first + k + 1, first + k + 1, first + k + 1, indent, fails))
        elif not cmds:
            raise ValueError(f"{path}:{first + k + 1}: console block must start with a '$ ' command")
        else:
            cmds[-1].expected.append(line)
            cmds[-1].out_end = first + k + 1
    return cmds


# --- matching ---------------------------------------------------------------------------


def normalize(text: str) -> list[str]:
    """Lines without trailing spaces, with runs of inner blanks collapsed, minus blank ends."""
    out = []
    for line in text.splitlines():
        line = line.rstrip()
        lead = line[: len(line) - len(line.lstrip())]
        out.append(lead + re.sub(r"[ \t]+", " ", line.lstrip()))
    while out and not out[0]:
        out.pop(0)
    while out and not out[-1]:
        out.pop()
    return out


def _line_matches(pattern: str, line: str) -> bool:
    if ELLIPSIS not in pattern:
        return pattern == line
    rx = ".*".join(re.escape(p) for p in pattern.split(ELLIPSIS))
    return re.fullmatch(rx, line, flags=re.S) is not None


def matches(expected: list[str], actual: list[str]) -> bool:
    """True if every expected line matches, where a line of just '...' matches any lines."""
    memo: dict[tuple[int, int], bool] = {}

    def m(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == len(expected):
            r = j == len(actual)
        elif expected[i] == ELLIPSIS:
            r = m(i + 1, j) or (j < len(actual) and m(i, j + 1))
        else:
            r = j < len(actual) and _line_matches(expected[i], actual[j]) and m(i + 1, j + 1)
        memo[key] = r
        return r

    return m(0, 0)


# --- running ----------------------------------------------------------------------------


class StepFailed(AssertionError):
    pass


@dataclass
class Session:
    """The reader's terminal: a directory that persists across commands and pages."""

    cwd: Path
    env: dict
    root: Path  # replaced by '...' in output written back to the page
    update: bool = False
    updates: dict = field(default_factory=dict)  # page path -> [(start, end, indent, lines)]

    def run_page(self, page: Page) -> None:
        for step in page.steps:
            if isinstance(step, WriteFile):
                target = self.cwd / step.path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(step.content)
            else:
                self._run(page, step)

    def _run(self, page: Page, c: Command) -> None:
        where = f"{page.path.name}:{c.line}"
        words = shlex.split(c.cmd)
        if words and words[0] == "cd":
            if len(words) != 2:
                raise StepFailed(f"{where}: write 'cd DIR' on a line of its own")
            new = (self.cwd / words[1]).resolve()
            if not new.is_dir():
                raise StepFailed(f"{where}: cd: no such directory {words[1]}")
            self.cwd = new
            return
        r = subprocess.run(["bash", "-c", c.cmd], cwd=self.cwd, env=self.env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        output = r.stdout.replace(str(self.root), ELLIPSIS)
        actual = normalize(output)
        if c.fails and r.returncode == 0:
            raise StepFailed(f"{where}: `{c.cmd}` should fail but exited 0:\n{output}")
        if not c.fails and r.returncode != 0:
            raise StepFailed(f"{where}: `{c.cmd}` exited {r.returncode}:\n{output}")
        if not c.expected:
            return
        expected = normalize("\n".join(c.expected))
        if matches(expected, actual):
            return
        if self.update:
            body = output.rstrip("\n").splitlines()
            self.updates.setdefault(page.path, []).append((c.out_start, c.out_end, c.indent, body))
            return
        diff = "\n".join(difflib.unified_diff(expected, actual, "page", "actual", lineterm=""))
        raise StepFailed(f"{where}: output of `{c.cmd}` differs from the page:\n{diff}")

    def write_updates(self) -> list[Path]:
        """Put the real output of every mismatched command back into its page."""
        for path, edits in self.updates.items():
            lines = path.read_text().splitlines()
            for start, end, indent, body in sorted(edits, reverse=True):
                lines[start:end] = [(indent + b).rstrip() if b else "" for b in body]
            path.write_text("\n".join(lines) + "\n")
        return sorted(self.updates)
