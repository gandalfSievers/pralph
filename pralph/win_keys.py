"""The keyboard and the pause of a session on Windows, for the ESC menu.

Elsewhere the runner reads the terminal with termios and stops the session
with SIGSTOP. Windows has neither, and it has two kinds of terminal that a
program has to treat differently:

- a console (Windows Terminal, cmd, PowerShell, the window of Git Bash when
  it was installed with the console of Windows, winpty, the terminal of an
  editor): single keys are read from the console itself, whatever stdin is.
- a pty of MSYS or Cygwin (mintty: the other window of Git Bash, MSYS2,
  Cygwin): a Windows program sees it as a pipe, and the console that it gets
  besides is hidden and never has a key. The keys come through stdin, one at a
  time once ``stty`` has taken the pty out of line mode.

``detect()`` says which one it is, or None when no key can be read (no
terminal, or a pty whose stdin went to something else).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys

CONSOLE = "console"
PTY = "pty"

ESC = "\x1b"
_PTY_PIPE = re.compile(r"\\(msys|cygwin)-[0-9a-f]+-pty\d+-(from|to)-master", re.IGNORECASE)

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _k32.GetConsoleMode.restype = wintypes.BOOL
    _k32.GetFileType.argtypes = [wintypes.HANDLE]
    _k32.GetFileType.restype = wintypes.DWORD
    _k32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _k32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    _k32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
    ]
    _k32.PeekNamedPipe.restype = wintypes.BOOL
    _ntdll = ctypes.WinDLL("ntdll")
    _ntdll.NtSuspendProcess.argtypes = [wintypes.HANDLE]
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]

_FILE_TYPE_PIPE = 3
_FILE_NAME_INFO = 2


# ── which terminal ────────────────────────────────────────────────────


def is_pty_pipe(name: str) -> bool:
    """Is this the name of a pipe that MSYS or Cygwin uses for a pty?"""
    return bool(_PTY_PIPE.search(name))


def _handle(fd: int) -> int | None:
    try:
        return msvcrt.get_osfhandle(fd)
    except (OSError, ValueError):
        return None


def _pipe_name(fd: int) -> str:
    """The name of the pipe behind *fd*, or '' when it is not a pipe."""
    handle = _handle(fd)
    if handle is None or _k32.GetFileType(handle) != _FILE_TYPE_PIPE:
        return ""
    buffer = ctypes.create_string_buffer(4 + 2 * 1024)
    if not _k32.GetFileInformationByHandleEx(handle, _FILE_NAME_INFO, buffer, len(buffer)):
        return ""
    length = int.from_bytes(buffer.raw[:4], "little")
    return buffer.raw[4:4 + length].decode("utf-16-le", errors="replace")


def _is_console(fd: int) -> bool:
    handle = _handle(fd)
    return handle is not None and bool(_k32.GetConsoleMode(handle, ctypes.byref(wintypes.DWORD())))


def _has_console() -> bool:
    """Does this process have a console that keys can be read from?"""
    try:
        fd = os.open("CONIN$", os.O_RDONLY)
    except OSError:
        return False
    os.close(fd)
    return True


def kind_of(stdin_pipe: str, output_pipes: list[str], has_console: bool, has_stty: bool) -> str | None:
    """Which terminal it is, from what is known about the standard streams."""
    if is_pty_pipe(stdin_pipe):
        return PTY if has_stty else None
    if any(is_pty_pipe(name) for name in output_pipes):
        return None  # a pty whose stdin is something else: its keys cannot be reached, and its console is hidden
    return CONSOLE if has_console else None


def detect() -> str | None:
    """CONSOLE, PTY, or None when no key can be read."""
    if os.name != "nt":
        return None
    try:
        return kind_of(
            _pipe_name(0), [_pipe_name(1), _pipe_name(2)], _has_console(), shutil.which("stty") is not None,
        )
    except OSError:
        return None


def keyboard_file() -> str | None:
    """What to open to read lines from the keyboard when stdin is not it, or None."""
    if detect() == CONSOLE and not _is_console(0):
        return "CONIN$"
    return None


# ── keys ──────────────────────────────────────────────────────────────


class ConsoleKeys:
    """Single keys from the console."""

    def start(self) -> bool:
        return True

    def pressed(self) -> str | None:
        """A key that was pressed, or None. An arrow or a function key is no key."""
        if not msvcrt.kbhit():
            return None
        key = msvcrt.getwch()
        if key in ("\x00", "\xe0"):  # the first half of a key without a character
            if msvcrt.kbhit():
                msvcrt.getwch()
            return None
        return key

    def drain(self) -> None:
        while msvcrt.kbhit():
            msvcrt.getwch()

    def restore(self) -> None:
        pass


class PtyKeys:
    """Single keys from a pty of MSYS or Cygwin, which arrive through stdin."""

    def __init__(self, fd: int = 0) -> None:
        self._fd = fd
        self._saved = ""

    def _stty(self, *args: str) -> str:
        done = subprocess.run(
            ["stty", *args], stdin=sys.stdin, capture_output=True, text=True, timeout=10,
        )
        if done.returncode != 0:
            raise OSError(done.stderr.strip() or "stty failed")
        return done.stdout.strip()

    def start(self) -> bool:
        """Take the pty out of line mode. False when that cannot be done."""
        try:
            self._saved = self._stty("-g")
            self._stty("-icanon", "-echo", "min", "1", "time", "0")
        except (OSError, ValueError, subprocess.SubprocessError):
            self._saved = ""
            return False
        return True

    def _waiting(self) -> int:
        handle = _handle(self._fd)
        count = wintypes.DWORD()
        if handle is None or not _k32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(count), None):
            raise OSError("stdin cannot be read")
        return count.value

    def pressed(self) -> str | None:
        """A key that was pressed, or None. The sequence of an arrow or a function key is no key."""
        waiting = self._waiting()
        if not waiting:
            return None
        data = os.read(self._fd, waiting).decode("utf-8", errors="replace")
        return data if len(data) == 1 else None

    def drain(self) -> None:
        try:
            waiting = self._waiting()
            if waiting:
                os.read(self._fd, waiting)
        except OSError:
            pass

    def restore(self) -> None:
        if self._saved:
            try:
                self._stty(self._saved)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            self._saved = ""


def keys() -> ConsoleKeys | PtyKeys | None:
    """What reads single keys in this terminal, or None."""
    kind = detect()
    if kind == CONSOLE:
        return ConsoleKeys()
    if kind == PTY:
        return PtyKeys()
    return None


# ── pausing a process ─────────────────────────────────────────────────


def suspend(proc: subprocess.Popen) -> None:
    """Stop every thread of the process until resume(). Its own children go on."""
    _ntdll.NtSuspendProcess(int(proc._handle))  # type: ignore[attr-defined]


def resume(proc: subprocess.Popen) -> None:
    _ntdll.NtResumeProcess(int(proc._handle))  # type: ignore[attr-defined]
