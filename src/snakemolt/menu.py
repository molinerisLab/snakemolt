"""The screen that ``snakemolt`` alone opens: a logo, every command and a guide to the selected one."""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
import textwrap
from typing import NamedTuple

from . import __version__
from .command_form import ANALYSIS_ARGUMENTS
from .guide import GROUPS, GUIDES, options, positionals, usage
from .project import Project

LOGO = r"""
                 _                        _ _
 ___ _ __   __ _| | _____ _ __ ___   ___ | | |_
/ __| '_ \ / _` | |/ / _ \ '_ ` _ \ / _ \| | __|
\__ \ | | | (_| |   <  __/ | | | | | (_) | | |_
|___/_| |_|\__,_|_|\_\___|_| |_| |_|\___/|_|\__|
""".strip("\n")

_LIST_ROWS = sum(1 + len(group) for group in GROUPS.values())  # a heading, then its commands
MIN_WIDTH = 70
MIN_HEIGHT = 1 + _LIST_ROWS + 1  # a one-line title, the list, the footer
LOGO_HEIGHT = len(LOGO.splitlines()) + _LIST_ROWS + 1
LIST_WIDTH = 22
_SEPARATOR_COLUMN = LIST_WIDTH + 1
_GUIDE_COLUMN = _SEPARATOR_COLUMN + 2
_FOOTER = "up/down move   enter choose   q quit"
_ESCAPE = 27
_ESCAPE_DELAY_MILLISECONDS = 25
_SIZE_CHECK_MILLISECONDS = 200


class Segment(NamedTuple):
    row: int
    column: int
    text: str
    style: str  # "logo", "heading", "command", "selected", "unavailable", "guide" or "footer"


def can_show_menu() -> bool:
    """Whether stdin and stdout are a terminal that can position the cursor."""
    # Python sets a stream that was closed before it started to None.
    if not all(stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout)):
        return False
    try:
        import curses
    except ImportError:
        return False
    try:
        curses.setupterm()
    except curses.error:
        return False
    return curses.tigetstr("cup") is not None


def unavailable_commands(
    commands: dict[str, argparse.ArgumentParser], project: Project | None
) -> dict[str, str]:
    """Why each command that cannot be used here cannot, by command name."""
    if project is None:
        return {name: "Needs a project: start with init." for name in commands if name != "init"}
    if project.analyses():
        return {}
    return {
        name: "Needs an analysis: start with new."
        for name, command_parser in commands.items()
        if any(
            argument.dest in ANALYSIS_ARGUMENTS and argument.nargs != "*"
            for argument in positionals(command_parser)
        )
    }


def _fits(width: int, height: int) -> bool:
    return width >= MIN_WIDTH and height >= MIN_HEIGHT


def layout(
    commands: dict[str, argparse.ArgumentParser],
    selected: str,
    unavailable: dict[str, str],
    width: int,
    height: int,
) -> list[Segment]:
    """What the menu shows in a window of this size."""
    if not _fits(width, height):
        message = f"Needs {MIN_WIDTH}x{MIN_HEIGHT}: enlarge the window (q quits)."
        return [Segment(0, 0, message[:width], "guide")]

    if height >= LOGO_HEIGHT:
        header = LOGO.splitlines()
    else:
        header = [f"snakemolt {__version__}"]
    segments = [Segment(row, 0, line, "logo") for row, line in enumerate(header)]

    command_list = _command_list(selected, unavailable)
    spare_rows = height - len(header) - len(command_list) - 1  # 1 for the footer
    first_row = len(header) + (1 if spare_rows >= 1 else 0)
    for row, (column, text, style) in enumerate(command_list, start=first_row):
        segments.append(Segment(row, column, text, style))
        segments.append(Segment(row, _SEPARATOR_COLUMN, "|", "guide"))

    guide_lines = _guide_lines(selected, commands[selected], unavailable.get(selected), width - _GUIDE_COLUMN)
    if len(guide_lines) > len(command_list):
        full_guide = (f"Full guide: snakemolt {selected} --help", "guide")
        guide_lines = [*guide_lines[: len(command_list) - 1], full_guide]
    for row, (text, style) in enumerate(guide_lines, start=first_row):
        if text:
            segments.append(Segment(row, _GUIDE_COLUMN, text, style))

    footer_row = first_row + len(command_list) + (1 if spare_rows >= 2 else 0)
    segments.append(Segment(footer_row, 0, _FOOTER, "footer"))
    return segments


def _command_list(selected: str, unavailable: dict[str, str]) -> list[tuple[int, str, str]]:
    """The column, text and style of each row of the list: group headings and their commands."""
    rows = []
    for heading, group in GROUPS.items():
        rows.append((0, heading, "heading"))
        for name in group:
            if name == selected:
                rows.append((2, f"> {name}", "selected"))
            elif name in unavailable:
                rows.append((2, f"- {name}", "unavailable"))
            else:
                rows.append((4, name, "command"))
    return rows


def _guide_lines(
    name: str, command_parser: argparse.ArgumentParser, reason: str | None, width: int
) -> list[tuple[str, str]]:
    """The text and style of each line of the guide to one command."""
    guide = GUIDES[name]

    def wrapped(text: str, style: str = "guide", **indent) -> list[tuple[str, str]]:
        return [(line, style) for line in textwrap.wrap(text, width, break_on_hyphens=False, **indent)]

    blank = ("", "guide")
    lines = [(usage(name, command_parser), "heading"), blank]
    if reason:
        lines += wrapped(reason, "unavailable")
    lines += wrapped(guide.purpose)
    lines.append(blank)
    lines += wrapped(f"Use it when: {guide.use_when}")
    lines += wrapped(f"Example: {guide.example}", subsequent_indent="  ")
    command_options = options(command_parser)
    if command_options:
        lines.append(blank)
        lines += [(_cut(_option_line(option), width), "guide") for option in command_options]
    lines.append(blank)
    lines += wrapped(f"Next: {guide.next_step}")
    return lines


def _option_line(option: argparse.Action) -> str:
    flag = option.option_strings[-1]
    if option.nargs != 0:
        flag += f" {option.metavar or option.dest.upper()}"
    return f"{flag}  {option.help}"


def _cut(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 3] + "..."


def pick_command(
    commands: dict[str, argparse.ArgumentParser], selected: str, unavailable: dict[str, str]
) -> str | None:
    """Show the menu until a command is chosen with Enter; None if the user quits."""
    import curses

    return curses.wrapper(_choose_command, commands, selected, unavailable)


def _choose_command(screen, commands, selected: str, unavailable: dict[str, str]) -> str | None:
    import curses

    curses.set_escdelay(_ESCAPE_DELAY_MILLISECONDS)
    if curses.tigetstr("civis") is not None:
        curses.curs_set(0)
    screen.timeout(_SIZE_CHECK_MILLISECONDS)
    attributes = _attributes()
    names = list(GUIDES)
    while True:
        _follow_terminal_size()
        height, width = screen.getmaxyx()
        screen.erase()
        for segment in layout(commands, selected, unavailable, width, height):
            # Writing the window's last cell raises, and the window may have shrunk since it was measured.
            with contextlib.suppress(curses.error):
                screen.addstr(segment.row, segment.column, segment.text, attributes[segment.style])
        screen.refresh()

        key = screen.getch()  # -1 when no key arrived in time: the next turn only checks the size
        if key in (ord("q"), _ESCAPE):
            return None
        if key in (curses.KEY_UP, curses.KEY_DOWN):
            step = 1 if key == curses.KEY_DOWN else -1
            selected = names[(names.index(selected) + step) % len(names)]
        elif key in (ord("\n"), ord("\r"), curses.KEY_ENTER):
            # In a window too small for the list the selection cannot be seen, so it is not chosen.
            if selected not in unavailable and _fits(width, height):
                return selected


def _follow_terminal_size() -> None:
    """Resize curses to the terminal.

    Curses cannot be left to notice by itself: readline, which the questions load, takes over the resize
    signal and sets LINES and COLUMNS, which curses then believes instead of the terminal.
    """
    import curses

    size = os.get_terminal_size()
    if curses.is_term_resized(size.lines, size.columns):
        curses.resizeterm(size.lines, size.columns)


def _attributes() -> dict[str, int]:
    """How each style is painted; the logo is green where the terminal has colours."""
    import curses

    logo = curses.A_BOLD
    if curses.has_colors() and curses.tigetstr("op") is not None:  # "op": the default colours can be restored
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)
        logo |= curses.color_pair(1)
    return {
        "logo": logo,
        "heading": curses.A_BOLD,
        "command": curses.A_NORMAL,
        "selected": curses.A_REVERSE,
        "unavailable": curses.A_DIM,
        "guide": curses.A_NORMAL,
        "footer": curses.A_DIM,
    }
