"""The ESC menu on Windows: which terminal it is, its keys, and pausing the session."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

import pytest

from pralph import runner, win_keys
from pralph.win_keys import CONSOLE, PTY, kind_of

windows = pytest.mark.skipif(os.name != "nt", reason="Windows only")

MINTTY_IN = r"\msys-1888ae32e00d56aa-pty0-from-master"
MINTTY_OUT = r"\msys-1888ae32e00d56aa-pty0-to-master"


@pytest.mark.parametrize("stdin, outputs, console, stty, expected", [
    ("", ["", ""], True, True, CONSOLE),                      # Windows Terminal, cmd, PowerShell, winpty
    (r"\some-pipe", ["", ""], True, False, CONSOLE),          # a prompt piped in, in a console
    (MINTTY_IN, [MINTTY_OUT, MINTTY_OUT], True, True, PTY),   # mintty: the console it has is hidden
    (r"\cygwin-e022582115c10879-pty3-from-master", ["", ""], True, True, PTY),
    (MINTTY_IN, [MINTTY_OUT, MINTTY_OUT], True, False, None),  # no stty: the pty stays in line mode
    (r"\some-pipe", [MINTTY_OUT, MINTTY_OUT], True, True, None),  # mintty, but stdin is not its keyboard
    ("", [MINTTY_OUT, ""], True, True, None),
    ("", ["", ""], False, True, None),                        # no terminal at all
])
def test_kind_of_terminal(stdin, outputs, console, stty, expected) -> None:
    assert kind_of(stdin, outputs, console, stty) == expected


def test_only_the_pipes_of_a_pty_count() -> None:
    assert win_keys.is_pty_pipe(MINTTY_IN) and win_keys.is_pty_pipe(MINTTY_OUT)
    assert not win_keys.is_pty_pipe(r"\msys-1888ae32e00d56aa-pty0-echoloop")
    assert not win_keys.is_pty_pipe(r"\pipe\claude") and not win_keys.is_pty_pipe("")


class Keys:
    """Stand-in for the keys of a terminal."""

    def __init__(self, *pressed: str | None) -> None:
        self.waiting = list(pressed)
        self.log: list[str] = []

    def start(self) -> bool:
        self.log.append("start")
        return True

    def pressed(self) -> str | None:
        return self.waiting.pop(0) if self.waiting else None

    def drain(self) -> None:
        self.log.append("drain")

    def restore(self) -> None:
        self.log.append("restore")


@pytest.fixture
def paused(monkeypatch) -> list[str]:
    done: list[str] = []
    monkeypatch.setattr(runner, "_pause_process", lambda proc: done.append("pause"))
    return done


def test_escape_pauses_the_session_and_the_terminal_is_given_back(monkeypatch, paused) -> None:
    keys = Keys(None, "x", win_keys.ESC)
    monkeypatch.setattr(win_keys, "keys", lambda: keys)
    state = runner._start_windows_esc_monitor(object())
    assert state is not None and state[0].wait(5)
    assert paused == ["pause"]
    runner._stop_esc_monitor(state)
    assert keys.log == ["start", "drain", "restore"]


def test_other_keys_do_nothing(monkeypatch, paused) -> None:
    keys = Keys("a", "\r", None, None)
    monkeypatch.setattr(win_keys, "keys", lambda: keys)
    state = runner._start_windows_esc_monitor(object())
    time.sleep(0.7)
    assert not state[0].is_set() and paused == []
    runner._stop_esc_monitor(state)
    assert not state[2].thread.is_alive() and keys.log[-1] == "restore"


def test_no_monitor_without_a_terminal(monkeypatch) -> None:
    monkeypatch.setattr(win_keys, "keys", lambda: None)
    assert runner._start_windows_esc_monitor(object()) is None


def test_no_monitor_when_the_terminal_cannot_be_set(monkeypatch) -> None:
    keys = Keys()
    keys.start = lambda: False
    monkeypatch.setattr(win_keys, "keys", lambda: keys)
    assert runner._start_windows_esc_monitor(object()) is None


@windows
def test_keys_of_a_pty_come_through_its_pipe(monkeypatch) -> None:
    read_fd, write_fd = os.pipe()
    stty: list[tuple[str, ...]] = []
    keys = win_keys.PtyKeys(read_fd)
    monkeypatch.setattr(keys, "_stty", lambda *args: stty.append(args) or "saved")
    try:
        assert keys.start() and stty == [("-g",), ("-icanon", "-echo", "min", "1", "time", "0")]
        assert keys.pressed() is None  # nothing there, and it does not wait
        os.write(write_fd, b"\x1b[A")
        assert keys.pressed() is None  # an arrow key is a sequence that starts like ESC
        os.write(write_fd, b"\x1b")
        assert keys.pressed() == win_keys.ESC
        os.write(write_fd, b"typed ahead")
        keys.drain()
        assert keys.pressed() is None
        keys.restore()
        assert stty[-1] == ("saved",)
    finally:
        os.close(read_fd)
        os.close(write_fd)


@windows
def test_paused_process_does_nothing_until_it_is_resumed(tmp_path) -> None:
    out = tmp_path / "count.txt"
    script = (
        "import sys, time\n"
        "for n in range(200):\n"
        "    open(sys.argv[1], 'a').write('x')\n"
        "    time.sleep(0.05)\n"
    )
    # Not sys.executable: in a venv that is a launcher, and the Python that runs is its child.
    python = getattr(sys, "_base_executable", None) or sys.executable
    proc = subprocess.Popen([python, "-c", script, str(out)])
    try:
        deadline = time.monotonic() + 20
        while not (out.exists() and out.stat().st_size >= 3):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        runner._pause_process(proc)
        time.sleep(0.3)
        size = out.stat().st_size
        time.sleep(1)
        assert out.stat().st_size == size  # twenty more by now, if it ran
        runner._resume_process(proc)
        time.sleep(1)
        assert out.stat().st_size > size
    finally:
        proc.kill()
        proc.wait()


@windows
def test_menu_reads_the_console_when_stdin_is_something_else(monkeypatch) -> None:
    monkeypatch.setattr(win_keys, "detect", lambda: CONSOLE)
    monkeypatch.setattr(win_keys, "_is_console", lambda fd: False)
    assert runner._keyboard_file() == "CONIN$"
    monkeypatch.setattr(win_keys, "detect", lambda: PTY)
    with pytest.raises(OSError):
        runner._keyboard_file()
