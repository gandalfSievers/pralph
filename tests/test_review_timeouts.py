"""Tests for the time limits of a review: the whole of it, and one silence."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from pralph.loop import DEFAULT_REVIEW_IDLE_TIMEOUT, DEFAULT_REVIEW_TIMEOUT, run_implement_loop
from pralph.models import Story, StoryStatus
from pralph.prompts.review import REVIEW_PROMPT
from pralph.runner import IDLE_TIMEOUT_ERROR, ClaudeResult, run_claude, run_with_retry
from pralph.state import StateManager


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
    st.append_stories([Story(id="API-001", title="List products", content="List them.", category="API")])
    return st


class Claude:
    """run_with_retry stand-in that keeps what the review was called with."""

    def __init__(self, review_error: str = "") -> None:
        self.review_error = review_error
        self.review_prompt = ""
        self.review_kwargs: dict = {}

    def __call__(self, prompt: str, **kwargs) -> ClaudeResult:
        if "# Code Review Mode" in prompt:
            self.review_prompt, self.review_kwargs = prompt, kwargs
            if self.review_error:
                return ClaudeResult(success=False, error=self.review_error)
            return ClaudeResult(success=True, result='{"approved": true, "feedback": "ok", "issues": []}')
        if "# Compound Learning" in prompt:
            return ClaudeResult(success=True, result='{"learnings": []}')
        return ClaudeResult(success=True, result=json.dumps({"status": "implemented", "summary": "Built it"}))


def implement(state: StateManager, claude: Claude):
    with patch("pralph.loop.run_with_retry", side_effect=claude):
        return run_implement_loop(state, story_id="API-001", cooldown=0, phase1=False)


# ── the loop ──────────────────────────────────────────────────────────


def test_review_gets_the_default_limits(state) -> None:
    claude = Claude()
    implement(state, claude)
    assert claude.review_kwargs["timeout"] == DEFAULT_REVIEW_TIMEOUT
    assert claude.review_kwargs["idle_timeout"] == DEFAULT_REVIEW_IDLE_TIMEOUT


def test_review_limits_come_from_the_config(state) -> None:
    (state.state_dir / "config.json").write_text(json.dumps({"review_timeout": 5400, "review_idle_timeout": 1200}))
    claude = Claude()
    implement(state, claude)
    assert claude.review_kwargs["timeout"] == 5400 and claude.review_kwargs["idle_timeout"] == 1200
    assert "after 90 minutes in all" in claude.review_prompt and "for 20 minutes" in claude.review_prompt


def test_limits_that_are_no_numbers_fall_back_to_the_defaults(state) -> None:
    (state.state_dir / "config.json").write_text(json.dumps({"review_timeout": "long", "review_idle_timeout": 0}))
    claude = Claude()
    implement(state, claude)
    assert claude.review_kwargs["timeout"] == DEFAULT_REVIEW_TIMEOUT
    assert claude.review_kwargs["idle_timeout"] == DEFAULT_REVIEW_IDLE_TIMEOUT


def test_reviewer_is_told_not_to_repeat_the_whole_test_suite() -> None:
    assert "Do not run the whole test suite" in REVIEW_PROMPT


def test_review_that_ran_out_of_time_is_no_approval_in_words(state, capsys) -> None:
    ps = implement(state, Claude(review_error="timeout"))
    out = capsys.readouterr().out
    assert "No verdict: API-001 goes on without a review" in out and "Auto-approving" not in out
    assert "review_timeout" in out and "pralph review -s API-001" in out
    # The story is not held back by its reviewer: that has not changed.
    assert ps.completion_reason == "single_story_done"
    assert next(s.status for s in state.load_stories()) == StoryStatus.implemented


def test_another_review_error_does_not_point_at_the_limits(state, capsys) -> None:
    implement(state, Claude(review_error="reviewer crashed"))
    out = capsys.readouterr().out
    assert "No verdict" in out and "review_timeout" not in out


# ── the runner ────────────────────────────────────────────────────────

# A session that says something every 0.2 seconds, ``steps`` times, then hangs or ends.
SESSION = textwrap.dedent("""\
    import json, sys, time
    sys.stdin.read()
    steps, hang = int(sys.argv[1]), sys.argv[2] == "hang"
    for n in range(steps):
        print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": f"step {n}"}]}}), flush=True)
        time.sleep(0.2)
    if hang:
        time.sleep(60)
    print(json.dumps({"type": "result", "subtype": "success", "result": "done", "session_id": "s-1"}), flush=True)
""")


@pytest.fixture
def session(tmp_path, monkeypatch):
    """Make run_claude start SESSION instead of claude; returns how to set what it does."""
    script = tmp_path / "session.py"
    script.write_text(SESSION)
    behaviour = {"args": ["0", "end"], "started": 0}
    real_popen = subprocess.Popen

    def popen(cmd, **kwargs):
        behaviour["started"] += 1
        return real_popen([sys.executable, str(script), *behaviour["args"]], **kwargs)

    monkeypatch.setattr("pralph.runner.subprocess.Popen", popen)
    # No ESC monitor: it would put the terminal the tests run in into cbreak mode.
    monkeypatch.setattr("pralph.runner._start_esc_monitor", lambda proc: None)
    return behaviour


def test_session_that_goes_silent_is_stopped(session, tmp_path) -> None:
    session["args"] = ["2", "hang"]
    started = time.monotonic()
    result = run_claude("Review it.", timeout=60, idle_timeout=2, project_dir=str(tmp_path))
    assert not result.success and result.error == f"{IDLE_TIMEOUT_ERROR} for 2s"
    assert time.monotonic() - started < 20


def test_session_that_keeps_talking_may_take_longer_than_one_silence(session, tmp_path) -> None:
    # 15 steps of 0.2 seconds: three seconds in all, and never silent for one.
    session["args"] = ["15", "end"]
    result = run_claude("Review it.", timeout=60, idle_timeout=1, project_dir=str(tmp_path))
    assert result.success and result.result == "done"


def test_without_an_idle_limit_only_the_whole_counts(session, tmp_path) -> None:
    session["args"] = ["1", "hang"]
    result = run_claude("Review it.", timeout=2, project_dir=str(tmp_path))
    assert not result.success and result.error == "timeout"


def test_silent_session_is_run_once_more_with_the_same_limits(session, tmp_path) -> None:
    session["args"] = ["1", "hang"]
    result = run_with_retry("Review it.", timeout=60, idle_timeout=1, project_dir=str(tmp_path))
    assert result.error.startswith(IDLE_TIMEOUT_ERROR) and session["started"] == 2
