"""More time for a session that asks for it.

A session has a limit for the whole of it (see runner.run_claude). The limit
is there to end a session that never ends, and it is a guess: a session that
knows it is about to run something long can say so. It runs
``pralph more-time <minutes> "<reason>"``, which moves the deadline in a file
that the runner made for the session and reads again when it changes. The
file is named in the environment of the session (ENV). There is a ceiling,
counted from the start of the session, which no request moves.

Times in the file are wall-clock seconds (``time.time()``): two processes
share them.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

ENV = "PRALPH_SESSION_TIME"


def open_control(timeout: int, max_timeout: int) -> Path:
    """Make the file of a session that starts now; the caller removes it."""
    now = time.time()
    fd, name = tempfile.mkstemp(prefix="pralph-session-", suffix=".json")
    os.close(fd)
    path = Path(name)
    _write(path, {"deadline": now + timeout, "ceiling": now + max(timeout, max_timeout), "requests": []})
    return path


def read(path: Path) -> dict | None:
    """What the file says, or None while it is being written or when it is gone."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and "deadline" in data and "ceiling" in data else None


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    for _ in range(20):  # on Windows the runner may be reading it this instant
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05)
    os.replace(tmp, path)


def request(path: Path, minutes: float, reason: str) -> tuple[bool, str]:
    """Make sure the session has ``minutes`` from now on, as far as the ceiling allows.

    Returns whether it has them, and what to tell the session.
    """
    data = read(path)
    if data is None:
        return False, "The time of this session cannot be changed: its file is gone."
    now = time.time()
    wanted = now + minutes * 60
    deadline = max(data["deadline"], min(wanted, data["ceiling"]))
    data["deadline"] = deadline
    data.setdefault("requests", []).append({"minutes": minutes, "reason": reason, "at": now})
    _write(path, data)
    left = _minutes(deadline - now)
    if deadline >= wanted:
        return True, f"Granted: this session now has {left} minutes left."
    return False, (
        f"Not all of it: this session has {left} minutes left, and that is the most it can get. "
        "Plan with that: do not start what cannot end in time, and give your answer before it runs out."
    )


def _minutes(seconds: float) -> int:
    return max(0, int(seconds // 60))
