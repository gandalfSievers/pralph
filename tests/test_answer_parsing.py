"""Tests for finding a session's structured answer when it is not the last thing the session wrote.

The case that started this: an implementation reported its result, a
background test run it had started finished a second later, and the session
replied to that notification. The reply was the session's final message, it
held no status, and a story that was implemented and committed ended in ``error``.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

from pralph.loop import run_implement_loop
from pralph.models import Story, StoryStatus
from pralph.parser import (
    find_last_json_object,
    parse_compound_output,
    parse_implement_output,
    parse_review_output,
)
from pralph.runner import ClaudeResult, run_claude
from pralph.state import StateManager

ANSWER = {"status": "implemented", "summary": "sort_key reuses its keys", "files_changed": ["a.rs"],
          "tests_passed": True, "reason": None}
REPORT = (
    "PRINT-009 is fixed and committed.\n\n"
    "```rust\nfn key(e: &Expr) -> Key { Key { args: vec![] } }\n```\n\n"
    "Tests were added in `printing/str_printer/test.rs`.\n\n"
    "```json\n" + json.dumps(ANSWER) + "\n```"
)
REMARK = ("That notification is from the main-tree test run I already reported: "
          "14721 passed, 0 failed, 1540 ignored. Nothing further is needed for PRINT-009.")


def has(key: str):
    return lambda d: key in d


# ── one text, searched backwards ──────────────────────────────────────


def test_answer_is_found_behind_a_code_block_and_before_trailing_text() -> None:
    assert find_last_json_object(REPORT + "\n\nThat is all.\n", has("status")) == ANSWER


def test_the_last_of_several_is_the_answer() -> None:
    text = (
        'I will answer with {"status": "implemented", "summary": "..."} when I am done.\n\n'
        '```json\n{"status": "error", "reason": "first attempt"}\n```\n\nAfter the fix:\n\n'
        '```json\n{"status": "implemented", "summary": "second attempt"}\n```\nDone.'
    )
    assert find_last_json_object(text, has("status"))["summary"] == "second attempt"


def test_of_nested_objects_the_outer_one_is_the_answer() -> None:
    answer = {"status": "implemented", "checks": {"status": "green"}, "summary": "ok"}
    assert find_last_json_object("Result: " + json.dumps(answer) + " (end)", has("status")) == answer


def test_objects_that_do_not_fit_are_passed_over() -> None:
    text = json.dumps(ANSWER) + '\n\nFor the record: {"passed": 14721, "failed": 0}'
    assert find_last_json_object(text, has("status")) == ANSWER


def test_fences_and_braces_inside_the_answers_own_strings() -> None:
    answer = {"captured": True, "reason": "", "solutions": [
        {"title": "Keys", "content": "## Fix\n\n```rust\nlet k = Key { a: 1 };\n```\n\nUse `{}` sparingly."}]}
    text = "Captured:\n\n```json\n" + json.dumps(answer, indent=2) + "\n```\n\nNothing else."
    assert find_last_json_object(text, has("captured")) == answer


def test_nothing_that_fits() -> None:
    assert find_last_json_object("no braces at all", has("status")) is None
    assert find_last_json_object('{broken "status": } and {"other": 1}', has("status")) is None
    assert find_last_json_object("", has("status")) is None


# ── a session that went on after its answer ───────────────────────────


def test_implementation_that_replied_to_a_late_notification() -> None:
    assert parse_implement_output(REMARK)["status"] == "error", "the final message alone says nothing"
    assert parse_implement_output(REMARK, ["Starting.", REPORT, REMARK]) == ANSWER


def test_the_latest_answer_of_the_session_counts() -> None:
    first = '```json\n{"status": "error", "reason": "tests fail"}\n```'
    assert parse_implement_output(REMARK, [first, "Fixing it.", REPORT, REMARK]) == ANSWER


def test_answer_in_the_final_message_is_not_overruled_by_an_earlier_one() -> None:
    earlier = '```json\n{"status": "implemented", "summary": "premature"}\n```'
    final = '```json\n{"status": "needs_human", "summary": "the migration needs a decision"}\n```'
    assert parse_implement_output(final, [earlier, final])["status"] == "needs_human"


def test_earlier_answer_counts_for_more_than_a_loose_marker_in_the_remark() -> None:
    remark = "Status: nothing changed since my report."
    assert parse_implement_output(remark)["status"] == "nothing"
    assert parse_implement_output(remark, [REPORT, remark]) == ANSWER


def test_session_without_any_answer_is_still_an_error() -> None:
    parsed = parse_implement_output(REMARK, ["Looking at the code.", "Running the tests.", REMARK])
    assert parsed == {"status": "error", "reason": "Could not parse implementation output"}


def test_review_verdict_before_a_late_remark() -> None:
    verdict = {"approved": True, "feedback": "Meets the criteria.", "issues": []}
    report = "Reviewed.\n\n```json\n" + json.dumps(verdict) + "\n```"
    remark = "The background test run finished as expected."
    assert parse_review_output(remark)["approved"] is False, "unreadable: rejected for re-review"
    assert parse_review_output(remark, [report, remark]) == verdict

    rejected = dict(verdict, approved=False, issues=[{"severity": "major", "description": "No tests"}])
    report = "```json\n" + json.dumps(rejected) + "\n```"
    assert parse_review_output("APPROVED: true, as far as that run goes", [report])["approved"] is False


def test_compound_capture_before_a_late_remark() -> None:
    captured = {"captured": True, "reason": "", "solutions": [{"title": "Keys", "content": "Reuse them."}]}
    report = "```json\n" + json.dumps(captured) + "\n```"
    assert parse_compound_output("Done.", [report, "Done."]) == captured
    assert parse_compound_output("Done.")["captured"] is False


# ── through the runner and the loop ───────────────────────────────────

# What `claude -p --output-format stream-json` prints for such a session.
FAKE_CLAUDE = textwrap.dedent("""\
    #!{python}
    import json, sys
    sys.stdin.read()
    def say(event):
        print(json.dumps(event), flush=True)
    def assistant(text):
        say({{"type": "assistant", "message": {{"role": "assistant", "content": [{{"type": "text", "text": text}}]}}}})
    def result(text):
        say({{"type": "result", "subtype": "success", "result": text, "session_id": "s-1",
              "total_cost_usd": 0.5, "usage": {{"input_tokens": 1, "output_tokens": 2}}}})
    say({{"type": "system", "subtype": "init"}})
    assistant("Reading the code.")
    assistant({report!r})
    result({report!r})
    say({{"type": "system", "subtype": "init"}})
    assistant({remark!r})
    result({remark!r})
""")


@pytest.fixture
def late_notification_claude(tmp_path, monkeypatch) -> None:
    """A `claude` on PATH whose session answers and then replies to a late notification."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "claude"
    exe.write_text(FAKE_CLAUDE.format(python=sys.executable, report=REPORT, remark=REMARK))
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    # No ESC monitor: it would put the terminal the tests run in into cbreak mode.
    monkeypatch.setattr("pralph.runner._start_esc_monitor", lambda proc: None)


def test_runner_keeps_every_message_of_the_session(late_notification_claude, tmp_path) -> None:
    result = run_claude("Implement PRINT-009.", project_dir=str(tmp_path))
    assert result.success and result.result == REMARK
    assert result.messages == ["Reading the code.", REPORT, REMARK]
    assert parse_implement_output(result.result, result.messages) == ANSWER


def test_story_whose_session_went_on_after_its_answer_is_implemented(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    root = tmp_path / "shop"
    root.mkdir()
    state = StateManager(str(root))
    state.append_stories([Story(id="PRINT-009", title="Fix sort_key", content="It never returns.", category="PRINT")])

    def claude(prompt: str, **kwargs) -> ClaudeResult:
        return ClaudeResult(success=True, result=REMARK, messages=["Reading the code.", REPORT, REMARK])

    with patch("pralph.loop.run_with_retry", side_effect=claude):
        run_implement_loop(state, cooldown=0, phase1=False, review=False)
    story = state.load_stories()[0]
    assert story.status == StoryStatus.implemented and "error_reason" not in story.metadata
