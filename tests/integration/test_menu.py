"""``snakemolt`` alone, on a pseudo-terminal."""

import fcntl
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import termios
import time

import pytest

from snakemolt.guide import GUIDES
from snakemolt.menu import MIN_HEIGHT

from .conftest import command_environment

TIMEOUT_SECONDS = 10
DOWN, ENTER = b"\x1bOB", b"\r"
MENU_SHOWN = "up/down move"
TO_TREE = DOWN * (list(GUIDES).index("tree") - list(GUIDES).index("new"))  # the menu starts on "new"


def _set_size(descriptor, width, height):
    fcntl.ioctl(descriptor, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))


class Terminal:
    """``python -m snakemolt`` running on a pseudo-terminal of 80x24."""

    def __init__(self, cwd, *args, term="xterm-256color"):
        environment = command_environment()
        environment["TERM"] = term
        environment.pop("LINES", None)
        environment.pop("COLUMNS", None)
        self.controller, terminal = pty.openpty()
        _set_size(terminal, 80, 24)
        self.process = subprocess.Popen(
            [sys.executable, "-m", "snakemolt", *args],
            cwd=cwd,
            env=environment,
            stdin=terminal,
            stdout=terminal,
            stderr=terminal,
            start_new_session=True,
        )
        os.close(terminal)
        self.output = ""

    def _read(self, deadline):
        """Add what the program wrote to ``output``; False once it has closed the terminal."""
        ready, _, _ = select.select([self.controller], [], [], max(0, deadline - time.monotonic()))
        if not ready:
            raise AssertionError(f"Nothing more within {TIMEOUT_SECONDS} seconds:\n{self.output!r}")
        try:
            data = os.read(self.controller, 4096)
        except OSError:  # Linux reports the closed terminal as an error
            return False
        self.output += data.decode(errors="replace")
        return bool(data)

    def expect(self, text):
        deadline = time.monotonic() + TIMEOUT_SECONDS
        while text not in self.output:
            if not self._read(deadline):
                raise AssertionError(f"The program ended without {text!r}:\n{self.output!r}")

    def send(self, keys):
        os.write(self.controller, keys)

    def resize(self, width, height):
        self.output = ""
        _set_size(self.controller, width, height)
        os.killpg(self.process.pid, signal.SIGWINCH)

    def exit_status(self):
        deadline = time.monotonic() + TIMEOUT_SECONDS
        while self._read(deadline):
            pass
        return self.process.wait(timeout=TIMEOUT_SECONDS)

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        os.close(self.controller)


@pytest.fixture
def open_menu():
    terminals = []

    def _open(cwd, *args, **kwargs):
        terminals.append(Terminal(cwd, *args, **kwargs))
        return terminals[-1]

    yield _open
    for terminal in terminals:
        terminal.close()


def test_menu_runs_the_chosen_command(example, open_menu):
    terminal = open_menu(example.root)
    terminal.expect(MENU_SHOWN)
    terminal.send(TO_TREE + ENTER)
    terminal.expect("Run it? [y/N]")
    terminal.send(b"y\r")
    terminal.expect("No analyses yet: create one with 'snakemolt new <name>'.")
    assert terminal.exit_status() == 0


def test_project_option_reaches_the_command_and_declining_reopens_the_menu(example, tmp_path_factory, open_menu):
    terminal = open_menu(tmp_path_factory.mktemp("outside"), "-C", str(example.root))
    terminal.expect(MENU_SHOWN)
    terminal.output = ""
    terminal.send(TO_TREE + ENTER)
    terminal.expect("Run it? [y/N]")
    terminal.output = ""
    terminal.send(b"n\r")
    terminal.expect(MENU_SHOWN)
    terminal.output = ""
    terminal.send(ENTER)  # the menu reopens on "tree"
    terminal.expect("Run it? [y/N]")
    assert f"snakemolt -C {example.root} tree" in terminal.output
    terminal.output = ""
    terminal.send(b"y\r")
    terminal.expect("No analyses yet: create one with 'snakemolt new <name>'.")
    assert terminal.exit_status() == 0


def test_menu_ends_with_the_status_of_the_command(example, open_menu):
    terminal = open_menu(example.root)
    terminal.expect(MENU_SHOWN)
    terminal.send(ENTER)  # "new"
    terminal.expect("name> ")
    terminal.send(b"defaults\r")
    terminal.expect("Run it? [y/N]")
    terminal.send(b"y\r")
    terminal.expect("it is reserved")
    assert terminal.exit_status() == 2


def test_q_quits(example, open_menu):
    terminal = open_menu(example.root)
    terminal.expect(MENU_SHOWN)
    terminal.send(b"q")
    assert terminal.exit_status() == 0
    assert "Run it?" not in terminal.output


def test_menu_follows_the_window_size(example, open_menu):
    terminal = open_menu(example.root)
    terminal.expect(MENU_SHOWN)
    terminal.resize(60, 15)
    terminal.expect(f"Needs 70x{MIN_HEIGHT}")
    terminal.resize(80, 24)
    terminal.expect(MENU_SHOWN)
    terminal.send(b"q")
    assert terminal.exit_status() == 0


def test_outside_a_project_the_menu_starts_on_init(tmp_path, open_menu):
    terminal = open_menu(tmp_path)
    terminal.expect(MENU_SHOWN)
    assert "init DIRECTORY" in terminal.output and "> init" in terminal.output
    terminal.send(b"q")
    assert terminal.exit_status() == 0


def test_without_a_terminal_the_error_is_unchanged(example):
    result = example.snakemolt(check=False)
    assert result.returncode == 2 and result.stdout == ""
    assert result.stderr == (
        "usage: snakemolt [-h] [--version] [-C DIR] COMMAND ...\n"
        "snakemolt: error: the following arguments are required: COMMAND\n")


@pytest.mark.parametrize("closed_stream", ["<&-", ">&-"])
def test_closed_stream_gets_the_same_error(example, closed_stream):
    controller, terminal = pty.openpty()  # stdin is a terminal unless the shell closes it
    try:
        result = subprocess.run(
            ["sh", "-c", f'exec "$0" -m snakemolt {closed_stream}', sys.executable],
            cwd=example.root,
            env=command_environment(),
            stdin=terminal,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
        )
    finally:
        os.close(controller)
        os.close(terminal)
    assert result.returncode == 2, result.stderr
    assert result.stderr.endswith("snakemolt: error: the following arguments are required: COMMAND\n")
    assert "Traceback" not in result.stderr


def test_dumb_terminal_gets_the_same_error(example, open_menu):
    terminal = open_menu(example.root, term="dumb")
    terminal.expect("snakemolt: error: the following arguments are required: COMMAND")
    assert terminal.exit_status() == 2


def test_wrong_project_option_is_an_error(tmp_path, open_menu):
    terminal = open_menu(tmp_path, "-C", str(tmp_path))
    terminal.expect("No snakemolt.toml found")
    assert terminal.exit_status() == 2
