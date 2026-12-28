"""Tests for the time limits of a review: the whole of it, one silence, and asking for more."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from pralph import session_time
from pralph.loop import (
    DEFAULT_REVIEW_IDLE_TIMEOUT,
    DEFAULT_REVIEW_MAX_TIMEOUT,
    DEFAULT_REVIEW_TIMEOUT,
    IMPLEMENT_RESUMES,
    IMPLEMENT_TIMEOUT,
    run_implement_loop,
)
from pralph.models import Story, StoryStatus
from pralph.prompts.review import REVIEW_PROMPT
from pralph.runner import IDLE_TIMEOUT_ERROR, ClaudeResult, _note_commands, run_claude, run_with_retry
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
    st.append_stories([
        Story(id="API-001", title="List products", content="List them.", category="API"),
        Story(id="API-002", title="Product detail", content="Show one.", category="API"),
    ])
    return st


class Claude:
    """run_with_retry stand-in that keeps what the review was called with."""

    def __init__(self, review_error: str = "") -> None:
        self.review_error = review_error
        self.review_prompt = ""
        self.review_kwargs: dict = {}
        self.calls: list[str] = []

    def __call__(self, prompt: str, **kwargs) -> ClaudeResult:
        self.calls.append("review" if "# Code Review Mode" in prompt
                          else "compound" if "# Compound Learning" in prompt else "implement")
        if "# Code Review Mode" in prompt:
            self.review_prompt, self.review_kwargs = prompt, kwargs
            if self.review_error:
                return ClaudeResult(success=False, error=self.review_error)
            return ClaudeResult(success=True, result='{"approved": true, "feedback": "ok", "issues": []}')
        if "# Compound Learning" in prompt:
            return ClaudeResult(success=True, result='{"learnings": []}')
        return ClaudeResult(success=True, result=json.dumps({"status": "implemented", "summary": "Built it"}))


def implement(state: StateManager, claude: Claude, story_id: str | None = "API-001"):
    with patch("pralph.loop.run_with_retry", side_effect=claude):
        return run_implement_loop(state, story_id=story_id, cooldown=0, phase1=False, compound=True)


def story_of(state: StateManager, story_id: str = "API-001") -> Story:
    return next(s for s in state.load_stories() if s.id == story_id)


# ── the loop ──────────────────────────────────────────────────────────


def test_review_gets_the_default_limits(state) -> None:
    claude = Claude()
    implement(state, claude)
    assert claude.review_kwargs["timeout"] == DEFAULT_REVIEW_TIMEOUT
    assert claude.review_kwargs["idle_timeout"] == DEFAULT_REVIEW_IDLE_TIMEOUT
    assert claude.review_kwargs["max_timeout"] == DEFAULT_REVIEW_MAX_TIMEOUT


def test_review_limits_come_from_the_config(state) -> None:
    (state.state_dir / "config.json").write_text(json.dumps(
        {"review_timeout": 5400, "review_idle_timeout": 1200, "review_max_timeout": 7200}))
    claude = Claude()
    implement(state, claude)
    assert claude.review_kwargs["timeout"] == 5400 and claude.review_kwargs["idle_timeout"] == 1200
    assert claude.review_kwargs["max_timeout"] == 7200
    assert "after 90 minutes in all" in claude.review_prompt and "for 20 minutes" in claude.review_prompt
    assert "-m pralph more-time <minutes>" in claude.review_prompt and "is 120 minutes" in claude.review_prompt


def test_ceiling_below_the_limit_means_no_more_time(state) -> None:
    (state.state_dir / "config.json").write_text(json.dumps({"review_timeout": 5400, "review_max_timeout": 600}))
    claude = Claude()
    implement(state, claude)
    assert claude.review_kwargs["timeout"] == 5400 and claude.review_kwargs["max_timeout"] == 5400
    assert "more-time" not in claude.review_prompt


def test_limits_that_are_no_numbers_fall_back_to_the_defaults(state) -> None:
    (state.state_dir / "config.json").write_text(json.dumps({"review_timeout": "long", "review_idle_timeout": 0}))
    claude = Claude()
    implement(state, claude)
    assert claude.review_kwargs["timeout"] == DEFAULT_REVIEW_TIMEOUT
    assert claude.review_kwargs["idle_timeout"] == DEFAULT_REVIEW_IDLE_TIMEOUT


def test_reviewer_is_told_not_to_repeat_the_whole_test_suite() -> None:
    assert "Do not run the whole test suite" in REVIEW_PROMPT


@pytest.mark.parametrize("error", ["timeout", f"{IDLE_TIMEOUT_ERROR} for 900s"])
def test_review_that_ran_out_of_time_is_no_approval(state, capsys, error) -> None:
    claude = Claude(review_error=error)
    with patch.object(StateManager, "notify_review_passed") as passed:
        ps = implement(state, claude)
    assert claude.calls == ["implement", "review"], "no rework round, and nothing to learn from yet"
    assert ps.completion_reason == "review_timeout"
    passed.assert_not_called()
    story = story_of(state)
    assert story.status == StoryStatus.implemented and story.metadata["next_step"] == "review"
    out = capsys.readouterr().out
    assert "Review ran out of time" in out and "no verdict for API-001" in out
    assert "review_timeout" in out and "pralph review -s API-001" in out
    assert "goes on without a review" not in out


def test_review_that_ran_out_of_time_stops_the_backlog_run(state, capsys) -> None:
    claude = Claude(review_error="timeout")
    ps = implement(state, claude, story_id=None)
    assert claude.calls == ["implement", "review"], "no compound learning and no next story"
    assert ps.completion_reason == "review_timeout"
    assert story_of(state, "API-002").status == StoryStatus.pending
    assert "a review ran out of time" in capsys.readouterr().out


def test_next_run_starts_with_the_review_that_ran_out_of_time(state) -> None:
    implement(state, Claude(review_error="timeout"), story_id=None)
    claude = Claude()
    with patch.object(StateManager, "notify_review_passed") as passed:
        implement(state, claude, story_id=None)
    assert claude.calls[0] == "review" and passed.call_args_list[0].args[0] == "API-001"
    assert not story_of(state).metadata.get("next_step")


def test_review_by_itself_that_ran_out_of_time_is_reported(state) -> None:
    from click.testing import CliRunner

    from pralph.cli import main

    state.mark_story_status("API-001", StoryStatus.rework)
    with patch("pralph.loop.run_with_retry", side_effect=Claude(review_error="timeout")):
        result = CliRunner().invoke(main, ["--project-dir", str(state.project_dir), "review", "-s", "API-001"])
    assert result.exit_code == 1 and "Review ran out of time" in result.output
    assert story_of(state).status == StoryStatus.rework


def test_reviewer_that_breaks_does_not_hold_the_story_back(state, capsys) -> None:
    ps = implement(state, Claude(review_error="reviewer crashed"))
    out = capsys.readouterr().out
    assert "No verdict: API-001 goes on without a review" in out and "review_timeout" not in out
    assert ps.completion_reason == "single_story_done" and story_of(state).status == StoryStatus.implemented


# ── asking for more time ──────────────────────────────────────────────


def test_more_time_is_granted_up_to_the_ceiling(tmp_path) -> None:
    control = session_time.open_control(600, 1800)
    try:
        start = session_time.read(control)
        granted, answer = session_time.request(control, 20, "run test_orders")
        assert granted and "Granted" in answer
        after = session_time.read(control)
        assert after["deadline"] == pytest.approx(time.time() + 1200, abs=5)
        assert after["requests"][-1]["reason"] == "run test_orders"

        granted, answer = session_time.request(control, 60, "run everything")
        assert not granted and "the most it can get" in answer
        assert session_time.read(control)["deadline"] == start["ceiling"]
    finally:
        os.unlink(control)


def test_asking_for_less_than_is_left_takes_nothing_away() -> None:
    control = session_time.open_control(600, 1800)
    try:
        before = session_time.read(control)["deadline"]
        granted, _ = session_time.request(control, 2, "a quick look")
        assert granted and session_time.read(control)["deadline"] == before
    finally:
        os.unlink(control)


def test_more_time_command(tmp_path, monkeypatch) -> None:
    from click.testing import CliRunner

    from pralph.cli import main

    monkeypatch.delenv(session_time.ENV, raising=False)
    result = CliRunner().invoke(main, ["more-time", "20", "run", "test_orders"])
    assert result.exit_code == 1 and "not a pralph session" in result.output

    control = session_time.open_control(600, 1800)
    try:
        monkeypatch.setenv(session_time.ENV, str(control))
        result = CliRunner().invoke(main, ["more-time", "15", "run", "test_orders"])
        assert result.exit_code == 0 and "Granted" in result.output
        assert session_time.read(control)["requests"][-1] == {
            "minutes": 15.0, "reason": "run test_orders", "at": pytest.approx(time.time(), abs=5)}
        result = CliRunner().invoke(main, ["more-time", "90", "run everything"])
        assert result.exit_code == 1 and "the most it can get" in result.output
    finally:
        os.unlink(control)


def test_command_that_states_its_time_may_be_silent_for_it() -> None:
    waiting: dict[str, float] = {}

    def assistant(*blocks):
        return {"type": "assistant", "message": {"content": list(blocks)}}

    def bash(call_id, **inp):
        return {"type": "tool_use", "id": call_id, "name": "Bash", "input": {"command": "make test", **inp}}

    _note_commands(assistant(bash("a", timeout=600000), bash("b"), bash("c", timeout=600000, run_in_background=True),
                             {"type": "tool_use", "id": "d", "name": "Read", "input": {"timeout": 900000}}), waiting)
    assert waiting == {"a": 660}, "only the command in the foreground that said how long it may take"
    _note_commands({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a"}]}}, waiting)
    assert waiting == {}


# ── the runner ────────────────────────────────────────────────────────

# A session that says something every 0.2 seconds, ``steps`` times, then hangs or ends.
# Before that it may ask for more time ("ask:<minutes>"), or run a command that
# states its own time and is silent for some seconds ("command:<seconds>").
SESSION = textwrap.dedent("""\
    import json, os, sys, time
    sys.stdin.read()
    steps, then = int(sys.argv[1]), sys.argv[2]
    hang = then == "hang"
    def say(*blocks, type="assistant"):
        print(json.dumps({"type": type, "message": {"content": list(blocks)}}), flush=True)
    for n in range(steps):
        say({"type": "text", "text": f"step {n}"})
        time.sleep(0.2)
    if then.startswith("ask:"):
        from pathlib import Path
        from pralph import session_time
        session_time.request(Path(os.environ[session_time.ENV]), float(then[4:]), "one long check")
        say({"type": "text", "text": "asked"})
        hang = len(sys.argv) > 3
        for n in range(0 if hang else 20):
            say({"type": "text", "text": f"working {n}"})
            time.sleep(0.2)
    if then.startswith("command:"):
        say({"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "make test", "timeout": 5000}})
        time.sleep(float(then[8:]))
        say({"type": "tool_result", "tool_use_id": "t1", "content": "ok"}, type="user")
    if hang:
        time.sleep(60)
    print(json.dumps({"type": "result", "subtype": "success", "result": "done", "session_id": "s-1"}), flush=True)
""")


@pytest.fixture
def session(tmp_path, monkeypatch):
    """Make run_claude start SESSION instead of claude; returns how to set what it does."""
    script = tmp_path / "session.py"
    script.write_text(SESSION)
    behaviour = {"args": ["0", "end"], "started": 0, "env": None}
    real_popen = subprocess.Popen
    repo = str(Path(__file__).resolve().parent.parent)

    def popen(cmd, **kwargs):
        behaviour["started"] += 1
        behaviour["env"] = kwargs.get("env")
        if kwargs.get("env") is not None:  # the session imports pralph, as `pralph more-time` does
            kwargs["env"] = {**kwargs["env"], "PYTHONPATH": repo}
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


def test_session_that_asks_for_more_time_gets_it(session, tmp_path, capsys) -> None:
    # It asks for a minute and then works for four seconds: twice what it had.
    session["args"] = ["1", "ask:1"]
    result = run_claude("Review it.", timeout=2, max_timeout=120, project_dir=str(tmp_path))
    assert result.success and result.result == "done"
    assert "more time" in capsys.readouterr().err
    assert not Path(session["env"][session_time.ENV]).exists(), "the file of the session is gone with it"


def test_more_time_ends_at_the_ceiling(session, tmp_path) -> None:
    session["args"] = ["1", "ask:10", "hang"]
    started = time.monotonic()
    result = run_claude("Review it.", timeout=2, max_timeout=4, project_dir=str(tmp_path))
    assert not result.success and result.error == "timeout"
    assert 3 < time.monotonic() - started < 20


def test_without_a_ceiling_the_session_cannot_ask(session, tmp_path) -> None:
    session["args"] = ["1", "end"]
    assert run_claude("Review it.", timeout=30, project_dir=str(tmp_path)).success
    assert session["env"] is None


def test_command_with_a_time_of_its_own_outlasts_the_silence_limit(session, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pralph.runner._COMMAND_MARGIN", 0)
    session["args"] = ["1", "command:3"]  # silent for three seconds, and it said five
    result = run_claude("Review it.", timeout=60, idle_timeout=1, project_dir=str(tmp_path))
    assert result.success and result.result == "done"


def test_command_that_overruns_its_own_time_is_stopped(session, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pralph.runner._COMMAND_MARGIN", 0)
    session["args"] = ["1", "command:30"]
    result = run_claude("Review it.", timeout=60, idle_timeout=1, project_dir=str(tmp_path))
    assert not result.success and result.error == f"{IDLE_TIMEOUT_ERROR} for 5s"


def test_retry_after_a_timeout_stays_below_the_ceiling() -> None:
    seen: list[int] = []

    def claude(prompt, **kwargs):
        seen.append(kwargs["timeout"])
        return ClaudeResult(success=False, error="timeout")

    with patch("pralph.runner.run_claude", side_effect=claude):
        run_with_retry("Review it.", timeout=1800, max_timeout=3000)
    assert seen == [1800, 3000]


# ── implementing: only a silence ends it, and the story is picked up again ──


class Silent(Claude):
    """An implementation that goes silent every time, also when it is resumed."""

    def __init__(self) -> None:
        super().__init__()
        self.implement_kwargs: dict = {}
        self.silent = True

    def __call__(self, prompt: str, **kwargs) -> ClaudeResult:
        if "# Code Review Mode" in prompt or "# Compound Learning" in prompt or not self.silent:
            return super().__call__(prompt, **kwargs)
        self.calls.append("implement")
        self.implement_kwargs = kwargs
        return ClaudeResult(success=False, error=f"{IDLE_TIMEOUT_ERROR} for 900s", session_id="s-1")


def test_implementing_has_no_limit_for_the_whole(state) -> None:
    (state.state_dir / "config.json").write_text(json.dumps({"implement_idle_timeout": 1200}))
    claude = Silent()
    implement(state, claude)
    assert claude.implement_kwargs["timeout"] is None
    assert claude.implement_kwargs["idle_timeout"] == 1200
    assert claude.implement_kwargs["resume_after_silence"] == IMPLEMENT_RESUMES


@pytest.mark.parametrize("story_id", ["API-001", None])
def test_story_whose_session_went_silent_is_picked_up_again(state, story_id) -> None:
    claude = Silent()
    ps = implement(state, claude, story_id)
    assert ps.completion_reason == IMPLEMENT_TIMEOUT
    assert story_of(state).status == StoryStatus.pending
    assert claude.calls == ["implement"]  # no review of it, and no other story after it
    assert story_of(state, "API-002").status == StoryStatus.pending

    claude.silent = False
    implement(state, claude, story_id)
    assert story_of(state).status == StoryStatus.implemented


def test_silent_session_is_resumed_with_what_it_was_started_with(session, tmp_path, monkeypatch) -> None:
    commands: list[list[str]] = []
    popen = subprocess.Popen  # the one of the fixture

    def keeping(cmd, **kwargs):
        commands.append(cmd)
        return popen(cmd, **kwargs)

    monkeypatch.setattr("pralph.runner.subprocess.Popen", keeping)
    session["args"] = ["1", "hang"]
    result = run_with_retry(
        "Build it.", timeout=None, idle_timeout=1, resume_after_silence=2, model="opus",
        allowed_tools="Bash", system_prompt="rules", project_dir=str(tmp_path), session_id="abc",
    )
    assert result.error.startswith(IDLE_TIMEOUT_ERROR)
    assert len(commands) == 3  # the session and two resumes, then it is given up
    assert "--session-id" in commands[0] and "--resume" not in commands[0]
    for cmd in commands[1:]:
        assert cmd[cmd.index("--resume") + 1] == "abc"
        assert cmd[cmd.index("--model") + 1] == "opus"
        assert "--allowedTools" in cmd and "--append-system-prompt" in cmd


def test_session_without_a_limit_for_the_whole_ends_by_itself(session, tmp_path) -> None:
    session["args"] = ["15", "end"]
    result = run_claude("Build it.", timeout=None, idle_timeout=1, project_dir=str(tmp_path))
    assert result.success and result.result == "done"
