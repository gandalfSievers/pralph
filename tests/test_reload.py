"""Tests for reading the stories again while ``pralph implement`` runs.

The loop keeps its queue in memory. A reload — asked for from the interrupt
menu or with SIGHUP — makes it read the backlog again before the next story.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

from pralph import runner
from pralph.loop import run_implement_loop
from pralph.models import Story
from pralph.runner import ClaudeResult, _handle_interrupt, story_reload_requests
from pralph.state import StateManager

needs_sighup = pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="no SIGHUP on this platform")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)


@pytest.fixture
def state(tmp_path) -> StateManager:
    root = tmp_path / "shop"
    root.mkdir()
    st = StateManager(str(root))
    st.append_stories([
        Story(id="API-001", title="List products", content="A list.", category="API"),
        Story(id="API-002", title="Product detail", content="Details.", category="API"),
    ])
    return st


URGENT = Story(id="FIX-001", title="Fix the printer", content="It hangs.", category="FIX", priority=1)


class Claude:
    """run_with_retry stand-in. While the first story is implemented somebody adds an urgent one."""

    def __init__(self, state: StateManager, during_first=lambda: None) -> None:
        self.state = state
        self.during_first = during_first
        self.implemented: list[str] = []

    def __call__(self, prompt: str, **kwargs) -> ClaudeResult:
        story_id = re.search(r'"id": "([A-Z]+-\d+)"', prompt).group(1)
        if not self.implemented:
            self.state.append_stories([URGENT])
            self.during_first()
        self.implemented.append(story_id)
        return ClaudeResult(success=True, result=json.dumps({"status": "implemented", "summary": "Built it"}))


def run(state: StateManager, claude: Claude):
    with patch("pralph.loop.run_with_retry", side_effect=claude):
        return run_implement_loop(state, cooldown=0, phase1=False, review=False)


def test_story_added_during_a_run_waits_for_the_queue(state) -> None:
    claude = Claude(state)
    run(state, claude)
    assert claude.implemented == ["API-001", "API-002", "FIX-001"]


def test_reload_request_puts_the_new_story_next(state, capsys) -> None:
    claude = Claude(state, during_first=runner.request_reload_stories)
    run(state, claude)
    assert claude.implemented == ["API-001", "FIX-001", "API-002"]
    assert "Reading the stories again" in capsys.readouterr().out
    assert not runner.is_reload_requested(), "the request does not outlive the run"


@needs_sighup
def test_sighup_asks_for_the_reload(state) -> None:
    before = signal.getsignal(signal.SIGHUP)
    claude = Claude(state, during_first=lambda: os.kill(os.getpid(), signal.SIGHUP))
    run(state, claude)
    assert claude.implemented == ["API-001", "FIX-001", "API-002"]
    assert signal.getsignal(signal.SIGHUP) == before, "the handler is only there while the loop runs"


def test_request_from_before_the_run_is_forgotten(state) -> None:
    runner.request_reload_stories()
    with story_reload_requests():
        assert not runner.consume_reload_request()


# ── the interrupt menu ────────────────────────────────────────────────


def menu(answer: str) -> tuple[tuple[str, bool], list[str]]:
    """Answer the interrupt menu; returns what it decided and the choices it offered."""
    offered: list[str] = []

    def prompt(text, type=None, default=None, **kwargs):
        offered.extend(type.choices)
        return answer

    with patch("click.prompt", side_effect=prompt):
        return _handle_interrupt("session", None), offered


def test_menu_offers_the_reload_while_the_implement_loop_runs(capsys) -> None:
    with story_reload_requests():
        decision, offered = menu("7")
        assert decision == ("continue", False), "the session goes on"
        assert "7" in offered and runner.is_reload_requested()
        assert "[7] Reload stories" in capsys.readouterr().out

        menu("1")
        assert "Pending: the stories are read again" in capsys.readouterr().out


def test_menu_has_no_reload_outside_the_implement_loop(capsys) -> None:
    decision, offered = menu("5")
    assert decision == ("abort", False)
    assert offered == ["1", "2", "3", "4", "5", "6"]
    assert "Reload stories" not in capsys.readouterr().out


# ── SIGHUP from a terminal that went away ─────────────────────────────

# pralph, as far as SIGHUP goes: it notes every reload request it sees.
CHILD = textwrap.dedent("""
    import sys, time
    from pralph.runner import consume_reload_request, story_reload_requests

    def note(word):
        with open(sys.argv[1], "a") as f:
            f.write(word + "\\n")

    with story_reload_requests():
        note("ready")
        for _ in range(300):
            time.sleep(0.05)
            if consume_reload_request():
                note("reload")
""")

# Its terminal: starts CHILD on a pseudo-terminal of its own, asks for a
# reload, then goes away. Prints what became of the child. (A process of its
# own, so that the fork does not happen in the multi-threaded test runner.)
TERMINAL = textwrap.dedent("""
    import os, pty, signal, sys, time
    from pathlib import Path

    script, notes = sys.argv[1], Path(sys.argv[2])

    def wait_for(word):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if notes.exists() and word in notes.read_text().split():
                return True
            time.sleep(0.05)
        return False

    pid, master = pty.fork()  # the child is the session leader of the new terminal
    if pid == 0:
        os.execv(sys.executable, [sys.executable, script, str(notes)])
    try:
        assert wait_for("ready"), "the child did not start"
        os.kill(pid, signal.SIGHUP)  # somebody asks for a reload: the terminal is still there
        print("reload noted" if wait_for("reload") else "reload lost")
        print("survived" if os.waitpid(pid, os.WNOHANG) == (0, 0) else "ended by the request")

        os.close(master)  # the terminal goes away: the kernel sends SIGHUP
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                pid = 0
                hup = os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGHUP
                print("ended by SIGHUP" if hup else f"ended with status {status}")
                break
            time.sleep(0.05)
        else:
            print("outlived its terminal")
    finally:
        if pid:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
""")


@needs_sighup
def test_sighup_reloads_but_a_lost_terminal_still_ends_pralph(tmp_path) -> None:
    pytest.importorskip("pty")
    (tmp_path / "child.py").write_text(CHILD)
    (tmp_path / "terminal.py").write_text(TERMINAL)
    env = dict(os.environ, PYTHONPATH=str(Path(runner.__file__).resolve().parents[1]))
    proc = subprocess.run(
        [sys.executable, str(tmp_path / "terminal.py"), str(tmp_path / "child.py"), str(tmp_path / "notes.txt")],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split("\n")[:3] == ["reload noted", "survived", "ended by SIGHUP"]
