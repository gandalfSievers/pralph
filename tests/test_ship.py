"""Tests for stories on their own branch: worktrees, the ship step, waiting for the merge.

git is real (throwaway repositories with a bare "origin"); Claude and the
GitHub CLI are played by ``Claude`` and ``GitHub``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from pralph import ship as ship_lib
from pralph.cli import main
from pralph.loop import run_implement_loop, run_review, run_ship
from pralph.models import Story, StoryStatus
from pralph.runner import ClaudeResult
from pralph.state import StateManager


def sh(cwd: Path, *args: str) -> str:
    proc = subprocess.run(list(args), cwd=str(cwd), capture_output=True, text=True)
    assert proc.returncode == 0, f"{' '.join(args)}: {proc.stderr}"
    return proc.stdout.strip()


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    # git must not pick up the developer's own configuration (signing, hooks, default branch).
    (tmp_path / "gitconfig").write_text("[user]\n\tname = Test\n\temail = test@example.com\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def repo(tmp_path) -> Path:
    """A clone of a bare origin with one commit on main."""
    origin = tmp_path / "origin.git"
    sh(tmp_path, "git", "init", "--quiet", "--bare", "-b", "main", str(origin))
    root = tmp_path / "shop"
    sh(tmp_path, "git", "clone", "--quiet", str(origin), str(root))
    sh(root, "git", "checkout", "--quiet", "-b", "main")
    (root / ".gitignore").write_text(".pralph/\n")
    (root / "README.md").write_text("shop\n")
    sh(root, "git", "add", ".")
    sh(root, "git", "commit", "--quiet", "-m", "init")
    sh(root, "git", "push", "--quiet", "-u", "origin", "main")
    sh(root, "git", "remote", "set-head", "origin", "main")
    return root


def make_state(repo: Path, stories: list[Story], **config) -> StateManager:
    state = StateManager(str(repo))
    if config:
        (state.state_dir / "config.json").write_text(json.dumps(config))
    state.append_stories(stories)
    return state


def two_stories() -> list[Story]:
    return [
        Story(id="DB-001", title="Schema", content="Tables.", category="DB"),
        Story(id="API-001", title="List products", content="Endpoint.", category="API", dependencies=["DB-001"]),
    ]


class Killed(Exception):
    """The run died: nothing after this point happens, nothing is cleaned up."""


class Claude:
    """run_with_retry stand-in: an implementation commits a file named after the story."""

    def __init__(self) -> None:
        self.dies_in = ""                           # "review" / "ship": the run dies in that step, once
        self.aborts_review = False                  # the person aborts the next review from the interrupt menu
        self.verdicts: list[bool] = []              # reviews, in order (default: approved)
        self.calls: list[tuple[str, str]] = []      # (kind, story ID)
        self.cwds: dict[tuple[str, str], Path] = {}
        self.branches: dict[tuple[str, str], str] = {}  # what was checked out there at the time
        self.prompts: dict[tuple[str, str], str] = {}
        self.kwargs: dict[tuple[str, str], dict] = {}
        self.answers: dict[str, list[dict]] = {}    # story ID → implementation answers, in order
        self.ship_answer = "Opened https://github.com/acme/shop/pull/{n}"
        self.titles: dict[str, str] = {}
        self.pulls = 0

    def _note(self, kind: str, story_id: str, prompt: str, kwargs: dict) -> None:
        key = (kind, story_id)
        self.calls.append(key)
        self.cwds[key] = Path(kwargs["project_dir"])
        self.branches[key] = sh(self.cwds[key], "git", "branch", "--show-current")
        self.prompts[key] = prompt
        self.kwargs[key] = kwargs
        if kind == self.dies_in:
            self.dies_in = ""
            raise Killed(kind)

    def __call__(self, prompt: str, **kwargs) -> ClaudeResult:
        cwd = Path(kwargs["project_dir"])
        if "## What is being shipped" in prompt:
            story_id = re.search(r"- Story: (\S+)", prompt).group(1)
            self._note("ship", story_id, prompt, kwargs)
            if "already open" not in prompt:
                self.pulls += 1
            return ClaudeResult(success=True, result=self.ship_answer.format(n=self.pulls))
        if "# Code Review Mode" in prompt:
            title = re.search(r"\*\*Title:\*\* (.+)", prompt).group(1)
            self._note("review", self.titles[title], prompt, kwargs)
            if self.aborts_review:
                self.aborts_review = False
                return ClaudeResult(success=False, error="aborted", interrupted=True)
            approved = self.verdicts.pop(0) if self.verdicts else True
            return ClaudeResult(success=True, result=json.dumps({"approved": approved, "feedback": "ok", "issues": []}))
        story_id = re.search(r'"id": "([A-Z]+-\d+)"', prompt).group(1)
        self.titles[re.search(r"\*\*Title:\*\* (.+)", prompt).group(1)] = story_id
        self._note("implement", story_id, prompt, kwargs)
        answer = (self.answers.get(story_id) or [None]).pop(0) if self.answers.get(story_id) else None
        answer = answer or {"status": "implemented", "summary": f"Built {story_id}"}
        n = sum(1 for kind, sid in self.calls if (kind, sid) == ("implement", story_id))
        (cwd / f"{story_id}.txt").write_text(f"{story_id} round {n}\n")
        sh(cwd, "git", "add", f"{story_id}.txt")
        sh(cwd, "git", "commit", "--quiet", "-m", f"{story_id} round {n}")
        return ClaudeResult(success=True, result=json.dumps(answer))


class GitHub:
    """The `gh` CLI: pull requests by URL."""

    def __init__(self) -> None:
        self.pulls: dict[str, dict] = {}
        self.comments: dict[str, list[dict]] = {}
        self.calls: list[list[str]] = []
        self.merge_fails = False
        self.job_logs: dict[str, str] = {}
        self.reruns: list[str] = []

    def pull(self, url: str) -> dict:
        return self.pulls.setdefault(url, {"url": url, "state": "OPEN", "reviews": []})

    def run(self, cmd: list[str], cwd: Path, timeout: int = 120):
        if cmd[0] != "gh":
            return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
        self.calls.append(cmd)
        if cmd[1:3] == ["pr", "view"]:
            pr = self.pulls.get(cmd[3])
            if pr is None:
                return subprocess.CompletedProcess(cmd, 1, "", "no pull requests found")
            return subprocess.CompletedProcess(cmd, 0, json.dumps(pr), "")
        if cmd[1:3] == ["pr", "merge"]:
            pr = self.pulls[cmd[3]]
            if self.merge_fails:
                return subprocess.CompletedProcess(cmd, 1, "", "Pull request is not mergeable")
            pr.update(state="MERGED", merged_with=cmd[4])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[1:3] == ["run", "rerun"]:
            self.reruns.append(cmd[3])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[1:3] == ["run", "view"]:
            return subprocess.CompletedProcess(cmd, 0, self.job_logs.get(cmd[cmd.index("--job") + 1], ""), "")
        if cmd[1] == "api":
            number = cmd[2].split("/")[4]
            url = next(u for u in self.pulls if u.endswith(f"/pull/{number}"))
            return subprocess.CompletedProcess(cmd, 0, "\n".join(json.dumps(c) for c in self.comments.get(url, [])), "")
        raise AssertionError(f"unexpected gh call: {cmd}")


@pytest.fixture
def github(monkeypatch) -> GitHub:
    gh = GitHub()
    monkeypatch.setattr(ship_lib, "_run", gh.run)
    return gh


def run(state: StateManager, claude: Claude, **kwargs):
    kwargs.setdefault("wait", False)
    with patch("pralph.loop.run_with_retry", side_effect=claude):
        return run_implement_loop(state, cooldown=0, phase1=False, **kwargs)


def story(state: StateManager, story_id: str) -> Story:
    return next(s for s in state.load_stories() if s.id == story_id)


def status(state: StateManager, story_id: str) -> StoryStatus:
    return story(state, story_id).status


def merge_into_main(repo: Path, branch: str) -> None:
    """What merging the pull request does on the remote (fast-forward)."""
    sh(repo, "git", "push", "--quiet", "origin", f"{branch}:main")


# ── off by default ────────────────────────────────────────────────────


def test_without_configuration_everything_stays_on_the_checked_out_branch(repo) -> None:
    state = make_state(repo, two_stories())
    claude = Claude()
    ps = run(state, claude)
    assert ps.completion_reason == "all_stories_done"
    assert [c for c in claude.calls if c[0] == "implement"] == [("implement", "DB-001"), ("implement", "API-001")]
    assert sh(repo, "git", "branch", "--format=%(refname:short)") == "main"
    assert (repo / "DB-001.txt").exists() and (repo / "API-001.txt").exists()
    assert status(state, "API-001") == StoryStatus.implemented and "git" not in story(state, "API-001").metadata
    assert "## Branch" not in claude.prompts[("implement", "DB-001")]


# ── branches and worktrees ────────────────────────────────────────────


def test_every_story_gets_a_worktree_on_its_own_branch(repo, tmp_path) -> None:
    stories = [Story(id="DB-001", title="Schema", content="c", category="DB"),
               Story(id="UI-001", title="Start page!", content="c", category="UI")]
    state = make_state(repo, stories, worktree_dir="../trees")
    claude = Claude()
    ps = run(state, claude)

    db, ui = tmp_path / "trees" / "shop" / "db-001-schema", tmp_path / "trees" / "shop" / "ui-001-start-page"
    assert claude.cwds[("implement", "DB-001")] == db and claude.cwds[("review", "DB-001")] == db
    assert claude.cwds[("implement", "UI-001")] == ui
    assert (db / "DB-001.txt").exists() and not (db / "UI-001.txt").exists(), "each branch starts from main"
    assert sh(db, "git", "branch", "--show-current") == "db-001-schema"
    assert sh(repo, "git", "branch", "--show-current") == "main", "the checkout is left alone"
    assert not (repo / "DB-001.txt").exists()
    assert "branch.db-001-schema.merge" not in sh(repo, "git", "config", "--list"), "no upstream: a push cannot aim at main"

    info = story(state, "DB-001").metadata["git"]
    assert info == {"branch": "db-001-schema", "base": "main", "worktree": str(db),
                    "start": sh(repo, "git", "rev-parse", "origin/main")}
    assert status(state, "DB-001") == StoryStatus.implemented
    assert ps.completion_reason == "waiting", "implemented, but not merged: the run is not finished"
    assert not any(kind == "ship" for kind, _ in claude.calls), "without a ship step nothing is shipped"

    prompt = claude.prompts[("implement", "DB-001")]
    assert "its own branch, `db-001-schema`, started from `main`" in prompt and "Do not switch branches, push" in prompt
    assert "git diff main...HEAD" in claude.prompts[("review", "DB-001")]


def test_branch_is_named_after_the_linear_issue(repo, tmp_path) -> None:
    ticket = Story(id="COM-554", title="Guard", content="c", category="COM", metadata={"linear": {
        "id": "uuid-1", "identifier": "COM-554", "url": "https://linear.app/acme/issue/COM-554",
        "branch": "sam/com-554-guard-in-comply"}})
    state = make_state(repo, [ticket], worktree_dir=str(tmp_path / "trees"))
    run(state, Claude())
    assert story(state, "COM-554").metadata["git"]["branch"] == "sam/com-554-guard-in-comply"
    assert (tmp_path / "trees" / "shop" / "sam-com-554-guard-in-comply" / "COM-554.txt").exists()


def test_new_branch_starts_from_the_up_to_date_base(repo, tmp_path) -> None:
    other = tmp_path / "other"
    sh(tmp_path, "git", "clone", "--quiet", str(tmp_path / "origin.git"), str(other))
    (other / "colleague.txt").write_text("x\n")
    sh(other, "git", "add", "."), sh(other, "git", "commit", "--quiet", "-m", "colleague")
    sh(other, "git", "push", "--quiet", "origin", "main")

    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    claude = Claude()
    run(state, claude)
    assert (claude.cwds[("implement", "DB-001")] / "colleague.txt").exists(), "main was fetched first"
    assert not (repo / "colleague.txt").exists(), "the checkout itself is not pulled"


def test_branch_in_the_checkout_itself(repo) -> None:
    state = make_state(repo, two_stories()[:1], branch_per_story=True)
    claude = Claude()
    ps = run(state, claude)
    assert claude.cwds[("implement", "DB-001")] == repo
    assert sh(repo, "git", "log", "--format=%s", "db-001-schema", "-1") == "DB-001 round 1"
    assert sh(repo, "git", "branch", "--show-current") == "main", "the run puts the checkout back"
    assert not (repo / "DB-001.txt").exists() and ps.completion_reason == "waiting"
    assert "worktree" not in story(state, "DB-001").metadata["git"]


def test_review_by_itself_looks_at_the_storys_branch(repo) -> None:
    state = make_state(repo, two_stories()[:1], branch_per_story=True)
    claude = Claude()
    run(state, claude)
    assert claude.branches[("review", "DB-001")] == "db-001-schema"
    assert sh(repo, "git", "branch", "--show-current") == "main"

    with patch("pralph.loop.run_with_retry", side_effect=claude):
        ps = run_review(state, story_id="DB-001")
    assert ps.completion_reason == "review_approved"
    assert claude.calls[-1] == ("review", "DB-001") and claude.branches[("review", "DB-001")] == "db-001-schema"
    assert sh(repo, "git", "branch", "--show-current") == "main", "and the checkout is put back"


def test_uncommitted_changes_stop_the_run_without_touching_the_story(repo) -> None:
    (repo / "README.md").write_text("half-done edit\n")
    state = make_state(repo, two_stories(), branch_per_story=True)
    claude = Claude()
    ps = run(state, claude)
    assert claude.calls == [] and ps.completion_reason == "workspace_error"
    assert status(state, "DB-001") == StoryStatus.pending
    assert (repo / "README.md").read_text() == "half-done edit\n"


# ── dependencies wait for the merge ───────────────────────────────────


def test_dependent_story_waits_until_its_dependency_is_merged(repo, tmp_path) -> None:
    state = make_state(repo, two_stories(), worktree_dir="../trees")
    claude = Claude()
    ps = run(state, claude)
    assert [c for c in claude.calls if c[0] == "implement"] == [("implement", "DB-001")]
    assert status(state, "API-001") == StoryStatus.pending and ps.completion_reason == "waiting"

    ps = run(state, claude)
    assert [c for c in claude.calls if c[0] == "implement"] == [("implement", "DB-001")], "still not merged"

    merge_into_main(repo, "db-001-schema")
    ps = run(state, claude)
    assert status(state, "DB-001") == StoryStatus.merged
    assert not (tmp_path / "trees" / "shop" / "db-001-schema").exists(), "the worktree of a merged story is removed"
    api = claude.cwds[("implement", "API-001")]
    assert (api / "DB-001.txt").exists(), "the dependent story builds on the merged work"
    assert status(state, "API-001") == StoryStatus.implemented and ps.completion_reason == "waiting"

    merge_into_main(repo, "api-001-list-products")
    assert run(state, claude).completion_reason == "all_stories_done"


def test_squash_merge_counts_as_merged(repo, tmp_path) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    run(state, Claude())
    other = tmp_path / "other"
    sh(tmp_path, "git", "clone", "--quiet", str(tmp_path / "origin.git"), str(other))
    (other / "DB-001.txt").write_text("DB-001 round 1\n")  # the same change as one new commit
    sh(other, "git", "add", "."), sh(other, "git", "commit", "--quiet", "-m", "DB-001 (#1)")
    sh(other, "git", "push", "--quiet", "origin", "main")

    assert ship_lib.Flow(state).refresh() == [
        ("DB-001", "implemented", "merged", "Branch db-001-schema is merged into main")]
    assert status(state, "DB-001") == StoryStatus.merged


def test_uncommitted_work_is_not_taken_for_merged(repo, tmp_path) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    claude = Claude()
    run(state, claude)
    merge_into_main(repo, "db-001-schema")
    (claude.cwds[("implement", "DB-001")] / "README.md").write_text("forgot to commit\n")
    assert ship_lib.Flow(state).refresh() == []
    assert status(state, "DB-001") == StoryStatus.implemented


def test_branch_without_commits_is_not_taken_for_merged(repo, capsys) -> None:
    """An implementation that forgot to commit leaves a branch identical to main."""
    state = make_state(repo, two_stories(), worktree_dir="../trees")
    flow = ship_lib.Flow(state)
    workdir = flow.prepare(story(state, "DB-001"))
    (workdir / "new-file.txt").write_text("never committed\n")
    state.mark_story_status("DB-001", StoryStatus.implemented)
    assert flow.refresh() == [] and status(state, "DB-001") == StoryStatus.implemented
    assert "branch db-001-schema has no commits" in capsys.readouterr().out


def test_story_that_was_done_before_branches_does_not_hold_others_back(repo) -> None:
    state = make_state(repo, two_stories(), worktree_dir="../trees")
    state.mark_story_status("DB-001", StoryStatus.implemented)  # e.g. completed in Linear, or done on main
    claude = Claude()
    run(state, claude)
    assert ("implement", "API-001") in claude.calls


def test_nothing_workable_is_reported_as_blocked(repo) -> None:
    state = make_state(repo, two_stories(), worktree_dir="../trees")
    state.mark_story_status("DB-001", StoryStatus.error, error_reason="boom")
    claude = Claude()
    ps = run(state, claude)
    assert claude.calls == [] and ps.completion_reason == "blocked"
    assert status(state, "API-001") == StoryStatus.pending


# ── the ship step ─────────────────────────────────────────────────────


def with_ship_step(state: StateManager, text: str = "Run /team:open-pr for {{branch}} ({{story_id}}, {{linear_id}}).") -> None:
    (state.state_dir / "ship.md").write_text(text)
    (state.state_dir / "ship-tools.txt").write_text("Skill\nBash, Read\n")
    cfg = state.state_dir / "config.json"
    config = json.loads(cfg.read_text()) if cfg.exists() else {}
    cfg.write_text(json.dumps({**config, "ship_timeout": 5400}))


def test_ship_step_runs_after_the_review_and_the_story_is_shipped(repo, tmp_path, github) -> None:
    ticket = Story(id="COM-554", title="Guard", content="c", category="COM", metadata={"linear": {
        "id": "u", "identifier": "COM-554", "url": "https://linear.app/acme/issue/COM-554", "branch": "com-554-guard"}})
    state = make_state(repo, [ticket], worktree_dir="../trees")
    with_ship_step(state)
    claude = Claude()
    ps = run(state, claude)

    assert claude.calls == [("implement", "COM-554"), ("review", "COM-554"), ("ship", "COM-554")]
    key = ("ship", "COM-554")
    assert claude.cwds[key] == tmp_path / "trees" / "shop" / "com-554-guard"
    assert claude.kwargs[key]["allowed_tools"] == "Skill,Bash,Read" and claude.kwargs[key]["timeout"] == 5400
    prompt = claude.prompts[key]
    assert prompt.startswith("Run /team:open-pr for com-554-guard (COM-554, COM-554).")
    assert "Linear issue: COM-554 https://linear.app/acme/issue/COM-554" in prompt
    assert "Do not wait for reviewers or for the merge" in prompt

    shipped = story(state, "COM-554")
    assert shipped.status == StoryStatus.shipped
    assert shipped.metadata["git"]["pr_url"] == "https://github.com/acme/shop/pull/1"
    assert ps.completion_reason == "waiting"
    assert sh(repo, "git", "ls-remote", "--heads", "origin", "com-554-guard") == "", "pralph itself pushes nothing"


def test_ship_step_alone_switches_branches_on(repo, github) -> None:
    state = make_state(repo, two_stories()[:1])
    with_ship_step(state, "Open the pull request.")
    claude = Claude()
    run(state, claude)
    assert status(state, "DB-001") == StoryStatus.shipped and claude.cwds[("ship", "DB-001")] == repo
    assert sh(repo, "git", "branch", "--show-current") == "main"


def test_ship_step_that_opens_nothing_leaves_the_story_implemented(repo, github) -> None:
    state = make_state(repo, two_stories(), worktree_dir="../trees")
    with_ship_step(state)
    claude = Claude()
    claude.ship_answer = "I could not push: permission denied."
    ps = run(state, claude)
    assert status(state, "DB-001") == StoryStatus.implemented
    assert "did not report a pull request" in story(state, "DB-001").metadata["git"]["ship_error"]
    assert story(state, "DB-001").metadata["git"]["ship_error_at"]
    assert ("implement", "API-001") not in claude.calls and ps.completion_reason == "waiting"

    # The next run leaves it at that: a ship step that failed is tried again by hand.
    run(state, claude)
    assert claude.calls.count(("ship", "DB-001")) == 1 and "next_step" not in story(state, "DB-001").metadata

    # `pralph ship` tries again.
    claude.ship_answer = "Done: https://github.com/acme/shop/pull/7."
    with patch("pralph.loop.run_with_retry", side_effect=claude):
        assert run_ship(state, story_id="DB-001").completion_reason == "shipped"
    info = story(state, "DB-001").metadata["git"]
    assert info["pr_url"] == "https://github.com/acme/shop/pull/7"
    assert "ship_error" not in info and "ship_error_at" not in info



def test_run_that_dies_in_the_review_is_finished_by_the_next_one(repo, github) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    with_ship_step(state)
    claude = Claude()
    claude.dies_in = "review"
    with pytest.raises(Killed):
        run(state, claude)
    left = story(state, "DB-001")
    assert left.status == StoryStatus.implemented and left.metadata["next_step"] == "review"
    assert state.load_phase_state("implement").active_session_id == "", "the implementation's session had ended"

    ps = run(state, claude)
    assert claude.calls == [("implement", "DB-001"), ("review", "DB-001"), ("review", "DB-001"), ("ship", "DB-001")]
    assert claude.branches[("ship", "DB-001")] == "db-001-schema"
    done = story(state, "DB-001")
    assert done.status == StoryStatus.shipped and "next_step" not in done.metadata
    assert done.metadata["git"]["pr_url"] == "https://github.com/acme/shop/pull/1"
    assert ps.completion_reason == "waiting"


def test_run_that_dies_in_the_ship_step_ships_without_a_second_review(repo, github) -> None:
    state = make_state(repo, two_stories()[:1])  # branches in the checkout itself
    with_ship_step(state)
    claude = Claude()
    claude.dies_in = "ship"
    with pytest.raises(Killed):
        run(state, claude)
    assert story(state, "DB-001").metadata["next_step"] == "ship"
    assert sh(repo, "git", "branch", "--show-current") == "main"

    run(state, claude)
    assert claude.calls == [("implement", "DB-001"), ("review", "DB-001"), ("ship", "DB-001"), ("ship", "DB-001")]
    assert claude.branches[("ship", "DB-001")] == "db-001-schema"
    assert status(state, "DB-001") == StoryStatus.shipped


def test_review_that_was_still_owed_can_send_the_story_back(repo) -> None:
    state = make_state(repo, two_stories()[:1])  # no branches: a plain checkout owes the review too
    claude = Claude()
    claude.dies_in = "review"
    with pytest.raises(Killed):
        run(state, claude)

    claude.verdicts = [False]
    ps = run(state, claude)
    assert claude.calls == [("implement", "DB-001"), ("review", "DB-001"), ("review", "DB-001"),
                            ("implement", "DB-001"), ("review", "DB-001")]
    done = story(state, "DB-001")
    assert done.status == StoryStatus.implemented and "next_step" not in done.metadata
    assert ps.completion_reason == "all_stories_done"


def test_owed_review_is_skipped_by_a_run_without_reviews(repo, github) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    with_ship_step(state)
    claude = Claude()
    claude.dies_in = "review"
    with pytest.raises(Killed):
        run(state, claude)
    run(state, claude, review=False)
    assert claude.calls[2:] == [("ship", "DB-001")] and status(state, "DB-001") == StoryStatus.shipped


def test_review_by_hand_settles_the_owed_review(repo, github) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    with_ship_step(state)
    claude = Claude()
    claude.dies_in = "review"
    with pytest.raises(Killed):
        run(state, claude)
    with patch("pralph.loop.run_with_retry", side_effect=claude):
        assert run_review(state, story_id="DB-001").completion_reason == "review_approved"
    assert story(state, "DB-001").metadata["next_step"] == "ship"
    run(state, claude)
    assert claude.calls[3:] == [("ship", "DB-001")] and status(state, "DB-001") == StoryStatus.shipped


def test_aborted_review_is_no_approval_and_stops_the_run(repo, github) -> None:
    state = make_state(repo, two_stories(), worktree_dir="../trees")
    with_ship_step(state)
    passed: list[str] = []
    state.add_story_listener(lambda event, story, info: passed.append(story.id) if event == "reviewed" else None)
    claude = Claude()
    claude.aborts_review = True
    ps = run(state, claude)

    assert claude.calls == [("implement", "DB-001"), ("review", "DB-001")], "no ship step, no next story"
    assert ps.completion_reason == "user_aborted"
    left = story(state, "DB-001")
    assert left.status == StoryStatus.implemented and left.metadata["next_step"] == "review"
    assert "pr_url" not in left.metadata["git"] and passed == []
    assert status(state, "API-001") == StoryStatus.pending

    ps = run(state, claude)  # the next run starts with the review that is owed
    assert claude.calls[2:] == [("review", "DB-001"), ("ship", "DB-001")]
    assert status(state, "DB-001") == StoryStatus.shipped and passed == ["DB-001"]
    assert ps.completion_reason == "waiting"


def test_aborting_the_owed_review_leaves_it_owed(repo) -> None:
    state = make_state(repo, two_stories())
    claude = Claude()
    claude.dies_in = "review"
    with pytest.raises(Killed):
        run(state, claude)

    claude.aborts_review = True
    ps = run(state, claude)
    assert claude.calls == [("implement", "DB-001"), ("review", "DB-001"), ("review", "DB-001")]
    assert ps.completion_reason == "user_aborted"
    assert story(state, "DB-001").metadata["next_step"] == "review"

    claude.verdicts = [False]
    run(state, claude, max_iterations=1)
    assert status(state, "DB-001") == StoryStatus.rework, "the review that finally ran still decides"


def test_aborted_review_by_hand_changes_nothing(repo) -> None:
    state = make_state(repo, two_stories()[:1])
    claude = Claude()
    claude.dies_in = "review"
    with pytest.raises(Killed):
        run(state, claude)

    claude.aborts_review = True
    with patch("pralph.loop.run_with_retry", side_effect=claude):
        assert run_review(state, story_id="DB-001").completion_reason == "user_aborted"
    left = story(state, "DB-001")
    assert left.status == StoryStatus.implemented and left.metadata["next_step"] == "review"


def test_what_was_owed_does_not_outlive_the_implemented_status(repo) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    state.mark_story_status("DB-001", StoryStatus.implemented, next_step="ship")
    assert story(state, "DB-001").metadata["next_step"] == "ship"

    stories = state.load_stories()
    stories[0].status = StoryStatus.skipped  # as a pull from the tracker or an edit in the viewer does
    state.replace_stories(stories)
    assert "next_step" not in story(state, "DB-001").metadata

    state.mark_story_status("DB-001", StoryStatus.implemented, next_step="review")
    state.mark_story_status("DB-001", StoryStatus.implemented)
    assert "next_step" not in story(state, "DB-001").metadata


def test_pull_request_found_by_branch_when_the_step_does_not_print_it(repo, github) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    with_ship_step(state)
    github.pulls["db-001-schema"] = {"url": "https://github.com/acme/shop/pull/3", "state": "OPEN"}
    claude = Claude()
    claude.ship_answer = "Pushed and opened."
    run(state, claude)
    assert story(state, "DB-001").metadata["git"]["pr_url"] == "https://github.com/acme/shop/pull/3"


def test_find_pr_url() -> None:
    assert ship_lib.find_pr_url("see https://github.com/a/b/pull/1 and then\nhttps://github.com/a/b/pull/22.") == \
        "https://github.com/a/b/pull/22"
    assert ship_lib.find_pr_url("MR: https://gitlab.example.com/g/p/-/merge_requests/5") == \
        "https://gitlab.example.com/g/p/-/merge_requests/5"
    assert ship_lib.find_pr_url("https://github.com/a/b/issues/4") == ""


def test_cli_ship_needs_a_ship_step(repo) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    run(state, Claude())
    result = CliRunner().invoke(main, ["--project-dir", str(repo), "ship", "-s", "DB-001"])
    assert result.exit_code == 1 and "write the prompt for it to .pralph/ship.md" in result.output


# ── watching the pull request ─────────────────────────────────────────


def shipped(repo: Path, github: GitHub, stories: list[Story] | None = None) -> tuple[StateManager, Claude, str]:
    state = make_state(repo, stories or two_stories(), worktree_dir="../trees")
    with_ship_step(state)
    claude = Claude()
    run(state, claude)
    url = story(state, "DB-001").metadata["git"]["pr_url"]
    github.pull(url)
    return state, claude, url


def test_merged_pull_request_frees_the_dependent_story(repo, github) -> None:
    state, claude, url = shipped(repo, github)
    assert ("implement", "API-001") not in claude.calls, "a pull request that is open is not a dependency met"

    merge_into_main(repo, "db-001-schema")
    github.pull(url)["state"] = "MERGED"
    run(state, claude)
    assert status(state, "DB-001") == StoryStatus.merged
    assert ("implement", "API-001") in claude.calls and status(state, "API-001") == StoryStatus.shipped


def test_requested_changes_become_rework_on_the_same_branch(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    github.pull(url)["reviews"] = [
        {"author": {"login": "kim"}, "state": "COMMENTED", "body": "Looks close.", "submittedAt": "2026-01-02T10:00:00Z"},
        {"author": {"login": "kim"}, "state": "CHANGES_REQUESTED", "body": "Please add an index.",
         "submittedAt": "2026-01-02T10:05:00Z"},
    ]
    github.comments[url] = [{"path": "schema.sql", "line": 12, "body": "Wrong type here", "user": "kim",
                             "created_at": "2026-01-02T10:04:00Z"}]
    ps = run(state, claude)

    assert claude.calls[-3:] == [("implement", "DB-001"), ("review", "DB-001"), ("ship", "DB-001")]
    rework = claude.prompts[("implement", "DB-001")]
    assert "Please add an index." in rework and "`schema.sql:12` — kim: Wrong type here" in rework and "Looks close." in rework
    worktree = claude.cwds[("implement", "DB-001")]
    assert sh(worktree, "git", "log", "--format=%s", "db-001-schema", "-2").splitlines() == ["DB-001 round 2", "DB-001 round 1"]
    again = claude.prompts[("ship", "DB-001")]
    assert f"already open: {url}" in again and "do not open another" in again
    assert status(state, "DB-001") == StoryStatus.shipped and claude.pulls == 1
    assert ps.completion_reason == "waiting"

    # The same review is not acted on twice — only a newer one is.
    before = len(claude.calls)
    run(state, claude)
    assert len(claude.calls) == before and status(state, "DB-001") == StoryStatus.shipped
    github.pull(url)["reviews"].append(
        {"author": {"login": "kim"}, "state": "CHANGES_REQUESTED", "body": "One more thing.", "submittedAt": "2026-01-03T09:00:00Z"})
    run(state, claude)
    assert "One more thing." in claude.prompts[("implement", "DB-001")]
    assert "Please add an index." not in claude.prompts[("implement", "DB-001")]


def test_comments_alone_do_not_send_a_story_back(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    github.pull(url)["reviews"] = [
        {"author": {"login": "kim"}, "state": "COMMENTED", "body": "Nice.", "submittedAt": "2026-01-02T10:00:00Z"},
        {"author": {"login": "lee"}, "state": "APPROVED", "body": "", "submittedAt": "2026-01-02T11:00:00Z"},
    ]
    assert ship_lib.Flow(state).refresh() == [] and status(state, "DB-001") == StoryStatus.shipped


def with_review_bot(state: StateManager, **bot) -> None:
    cfg = state.state_dir / "config.json"
    review_bot = {"author": "review-bot", "passes_with": "Score: 10/10", **bot}
    cfg.write_text(json.dumps({**json.loads(cfg.read_text()), "review_bot": review_bot}))


def bot_says(github: GitHub, url: str, body: str, at: str) -> None:
    github.pull(url).setdefault("comments", []).append(
        {"author": {"login": "review-bot"}, "body": body, "createdAt": at})


def test_a_review_bot_below_its_pass_mark_sends_the_story_back(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_review_bot(state)
    bot_says(github, url, "Score: 8/10, stale", "2026-01-02T09:00:00Z")
    bot_says(github, url, "Minor: the echo swallows a failure.\n\n### Score: 9/10", "2026-01-02T10:00:00Z")
    github.pull(url)["comments"].append({"author": {"login": "kim"}, "body": "Score: 1/10", "createdAt": "2026-01-02T11:00:00Z"})
    run(state, claude)

    assert claude.calls[-3:] == [("implement", "DB-001"), ("review", "DB-001"), ("ship", "DB-001")]
    rework = claude.prompts[("implement", "DB-001")]
    assert "the echo swallows a failure" in rework and "stale" not in rework and "1/10" not in rework
    assert status(state, "DB-001") == StoryStatus.shipped

    before = len(claude.calls)
    run(state, claude)
    assert len(claude.calls) == before, "the same verdict is not acted on twice"

    bot_says(github, url, "### Score: 10/10", "2026-01-03T10:00:00Z")
    run(state, claude)
    assert len(claude.calls) == before and status(state, "DB-001") == StoryStatus.shipped


def test_a_review_bot_gets_at_most_its_rounds(repo, github, capsys) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_review_bot(state, max_rounds=1)
    bot_says(github, url, "Score: 9/10", "2026-01-02T10:00:00Z")
    run(state, claude)
    reworks = claude.calls.count(("implement", "DB-001"))

    bot_says(github, url, "Score: 9/10 again", "2026-01-03T10:00:00Z")
    run(state, claude)
    assert claude.calls.count(("implement", "DB-001")) == reworks
    assert status(state, "DB-001") == StoryStatus.shipped
    assert "still does not pass" in capsys.readouterr().out


def test_with_a_review_bot_the_ship_step_answers_it_before_it_returns(repo, github) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    with_ship_step(state)
    with_review_bot(state, max_rounds=2)
    claude = Claude()
    run(state, claude)
    prompt = claude.prompts[("ship", "DB-001")]
    assert "newest pull request comment by `review-bot`" in prompt and "contains `Score: 10/10`" in prompt
    assert "at most 2 rounds" in prompt and "Do not wait for reviewers" not in prompt


def test_without_a_review_bot_the_ship_step_does_not_wait(repo, github) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    with_ship_step(state)
    claude = Claude()
    run(state, claude)
    assert "Do not wait for reviewers or for the merge" in claude.prompts[("ship", "DB-001")]


def test_without_a_review_bot_its_comments_are_only_comments(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    bot_says(github, url, "Score: 2/10", "2026-01-02T10:00:00Z")
    assert ship_lib.Flow(state).refresh() == [] and status(state, "DB-001") == StoryStatus.shipped


def checks_ran(github: GitHub, url: str, head: str, *checks: dict) -> None:
    github.pull(url).update(headRefOid=head, statusCheckRollup=list(checks))


def check(name: str, conclusion: str, job: str = "") -> dict:
    details = f"https://github.com/acme/shop/actions/runs/7/job/{job}" if job else "https://ci.example/build/1"
    return {"__typename": "CheckRun", "name": name, "status": "COMPLETED" if conclusion else "IN_PROGRESS",
            "conclusion": conclusion, "detailsUrl": details}


def test_a_failing_check_sends_the_story_back_with_its_log(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    github.job_logs["42"] = "\n".join(f"line {n}" for n in range(200)) + "\n** (Mix) format check failed"
    checks_ran(github, url, "a" * 40, check("Lint", "FAILURE", job="42"), check("Test", "SUCCESS", job="43"))
    run(state, claude)

    assert claude.calls[-3:] == [("implement", "DB-001"), ("review", "DB-001"), ("ship", "DB-001")]
    rework = claude.prompts[("implement", "DB-001")]
    assert "**Lint** (failure)" in rework and "format check failed" in rework
    assert "line 199" in rework and "line 50\n" not in rework, "only the tail of the log"
    assert "**Test**" not in rework
    assert status(state, "DB-001") == StoryStatus.shipped

    before = len(claude.calls)
    run(state, claude)
    assert len(claude.calls) == before, "the same head is not sent back twice"

    checks_ran(github, url, "b" * 40, check("Lint", "FAILURE", job="44"))
    run(state, claude)
    assert len(claude.calls) == before + 3, "a new push that fails again is sent back again"


def test_checks_that_pass_or_still_run_change_nothing(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    checks_ran(github, url, "a" * 40, check("Lint", "SUCCESS"), check("Test", ""), check("Docs", "SKIPPED"),
               {"__typename": "StatusContext", "context": "deploy", "state": "PENDING"})
    assert ship_lib.Flow(state).refresh() == [] and status(state, "DB-001") == StoryStatus.shipped


def test_a_failed_commit_status_counts_as_a_failing_check(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    checks_ran(github, url, "a" * 40,
               {"__typename": "StatusContext", "context": "buildkite", "state": "ERROR", "targetUrl": "https://bk/1"})
    [(story_id, _, new, note)] = ship_lib.Flow(state).refresh()
    assert (story_id, new) == ("DB-001", StoryStatus.rework.value) and note == f"Checks failed on {url}"
    assert "**buildkite** (error) https://bk/1" in state.read_review_feedback("DB-001")


def test_failing_checks_get_at_most_their_rounds(repo, github, capsys) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    for n in range(ship_lib.DEFAULT_CHECK_ROUNDS):
        checks_ran(github, url, str(n) * 40, check("Lint", "FAILURE"))
        run(state, claude)
    reworks = claude.calls.count(("implement", "DB-001"))

    checks_ran(github, url, "f" * 40, check("Lint", "FAILURE"))
    run(state, claude)
    assert claude.calls.count(("implement", "DB-001")) == reworks
    assert status(state, "DB-001") == StoryStatus.shipped
    assert "checks still fail" in capsys.readouterr().out


def test_a_bot_verdict_and_failing_checks_go_back_together(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_review_bot(state)
    bot_says(github, url, "Minor: rename it.\n\nScore: 9/10", "2026-01-02T10:00:00Z")
    checks_ran(github, url, "a" * 40, check("Lint", "FAILURE"))
    run(state, claude)
    rework = claude.prompts[("implement", "DB-001")]
    assert "rename it" in rework and "**Lint** (failure)" in rework
    assert claude.calls.count(("implement", "DB-001")) == 2


def test_the_ship_step_fixes_failing_checks_before_it_returns(repo, github) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    with_ship_step(state)
    with_review_bot(state)
    claude = Claude()
    run(state, claude)
    assert "Until every check passes" in claude.prompts[("ship", "DB-001")]


def silent_bot(github: GitHub, url: str, finished_at: str = "2026-01-03T00:10:00Z") -> None:
    """The bot passed an earlier push; the last push (a rebase) got its check run but no comment."""
    bot_says(github, url, "Score: 10/10", "2026-01-02T10:00:00Z")
    github.pull(url).update(
        headRefOid="c" * 40, commits=[{"committedDate": "2026-01-03T00:00:00Z"}],
        statusCheckRollup=[{"__typename": "CheckRun", "name": "claude-pr", "status": "COMPLETED",
                            "conclusion": "SUCCESS", "completedAt": finished_at,
                            "detailsUrl": "https://github.com/acme/shop/actions/runs/77/job/5"}])


def test_a_review_bot_silent_on_the_last_push_is_run_again_once(repo, github, capsys) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_review_bot(state, check="claude-pr")
    silent_bot(github, url)
    assert ship_lib.Flow(state).refresh() == []
    assert github.reruns == ["77"]
    assert status(state, "DB-001") == StoryStatus.shipped

    ship_lib.Flow(state).refresh()
    assert github.reruns == ["77"], "one re-run per head"
    assert "even after a re-run — left to people" in capsys.readouterr().out


def test_a_review_bot_is_not_run_again_when_it_reviewed_the_last_push(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_review_bot(state, check="claude-pr")
    silent_bot(github, url)
    bot_says(github, url, "Score: 10/10", "2026-01-03T00:09:00Z")
    ship_lib.Flow(state).refresh()
    assert github.reruns == []


def test_a_review_bot_gets_time_to_post_after_its_check(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_review_bot(state, check="claude-pr")
    silent_bot(github, url, finished_at=datetime.now(timezone.utc).isoformat())
    ship_lib.Flow(state).refresh()
    assert github.reruns == []


def test_without_its_check_named_a_silent_review_bot_is_left_alone(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_review_bot(state)
    silent_bot(github, url)
    ship_lib.Flow(state).refresh()
    assert github.reruns == []


def with_auto_merge(state: StateManager, value) -> None:
    cfg = state.state_dir / "config.json"
    cfg.write_text(json.dumps({**json.loads(cfg.read_text()), "auto_merge": value}))


def ready_to_merge(github: GitHub, url: str, bot: str | None = "Score: 10/10") -> None:
    """Green, approved by kim, and (unless ``bot`` is None) the bot's review of the last push."""
    github.pull(url).update(mergeStateStatus="CLEAN", commits=[{"committedDate": "2026-01-02T09:00:00Z"}])
    github.pull(url)["reviews"] = [{"author": {"login": "kim"}, "state": "APPROVED", "submittedAt": "2026-01-02T09:30:00Z"}]
    if bot is not None:
        bot_says(github, url, f"Looks good.\n\n### {bot}", "2026-01-02T10:00:00Z")


def refresh(state: StateManager) -> list:
    return ship_lib.Flow(state, echo=lambda _: None).refresh()


def merged(github: GitHub, url: str) -> bool:
    return github.pull(url)["state"] == "MERGED"


def test_an_approved_pull_request_is_merged_without_a_review_bot(repo, github, capsys) -> None:
    state, claude, url = shipped(repo, github)
    with_auto_merge(state, True)
    ready_to_merge(github, url, bot=None)
    run(state, claude)

    assert github.pull(url)["merged_with"] == "--squash"
    assert status(state, "DB-001") == StoryStatus.merged
    assert ("implement", "API-001") in claude.calls, "the merge frees the dependent story at once"
    out = capsys.readouterr().out
    assert f"DB-001: approved by 1 person — merging {url}" in out
    assert f"DB-001: shipped → merged (Pull request merged by pralph: {url})" in out


def test_with_a_review_bot_its_pass_mark_is_needed_too(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_review_bot(state)
    with_auto_merge(state, True)
    ready_to_merge(github, url, bot=None)
    assert refresh(state) == [] and not merged(github, url), "the bot has not reviewed it yet"

    bot_says(github, url, "### Score: 10/10", "2026-01-02T10:00:00Z")
    refresh(state)
    assert merged(github, url)


def test_the_review_bot_can_be_left_out_of_it(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_review_bot(state)
    with_auto_merge(state, {"require_bot": False})
    ready_to_merge(github, url, bot=None)
    refresh(state)
    assert merged(github, url)


@pytest.mark.parametrize("config, verdict, merges", [
    ({"min_score": 9}, "Score: 9/10", True),                 # 9 or more
    ({"min_score": 9}, "Score: 8.5/10", False),
    ({"min_score": 9.5}, "Score: 9/10", False),
    ({"min_score": 9}, "Score: 19/20", True),                # 9.5 out of 10
    ({"min_score": 9, "score_pattern": r"rating: (\d)/(\d)"}, "Overall rating: 4/5", False),  # scaled: 8/10
    ({"min_score": 4, "score_pattern": r"(\d) stars"}, "4 stars", True),                 # no maximum: as is
    ({"min_score": 9}, "LGTM", False),                       # no score at all
    ({"min_score": 9, "enabled": False}, "Score: 10/10", False),
])
def test_a_score_can_stand_in_for_the_pass_mark(repo, github, config, verdict, merges) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_review_bot(state)
    with_auto_merge(state, config)
    ready_to_merge(github, url, verdict)
    refresh(state)
    assert merged(github, url) is merges


def test_a_score_below_the_pass_mark_but_good_enough_is_merged_not_reworked(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_review_bot(state)
    with_auto_merge(state, {"min_score": 9})
    ready_to_merge(github, url, "Score: 9/10")
    run(state, claude)
    assert status(state, "DB-001") == StoryStatus.merged and claude.calls.count(("implement", "DB-001")) == 1


@pytest.mark.parametrize("approvals, merges", [(1, True), (2, False), (0, True)])
def test_the_number_of_approvals_is_configurable(repo, github, approvals, merges) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_review_bot(state)
    with_auto_merge(state, {"min_approvals": approvals})
    ready_to_merge(github, url)
    if approvals == 0:
        github.pull(url)["reviews"] = []
    refresh(state)
    assert merged(github, url) is merges


def test_the_merge_method_is_configurable(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_auto_merge(state, {"method": "rebase"})
    ready_to_merge(github, url, bot=None)
    refresh(state)
    assert github.pull(url)["merged_with"] == "--rebase"


@pytest.mark.parametrize("change", [
    {"reviewDecision": "REVIEW_REQUIRED"},
    {"reviewDecision": "CHANGES_REQUESTED"},
    {"mergeStateStatus": "BLOCKED"},
    {"mergeStateStatus": "UNSTABLE"},                          # checks not green
    {"mergeStateStatus": "DRAFT"},
    {"commits": [{"committedDate": "2026-01-02T11:00:00Z"}]},  # pushed after the bot's review
    {"reviews": [{"author": {"login": "kim"}, "state": "APPROVED", "submittedAt": "2026-01-02T09:30:00Z"},
                 {"author": {"login": "lee"}, "state": "CHANGES_REQUESTED", "submittedAt": "2026-01-02T08:00:00Z"}]},
    {"reviews": [{"author": {"login": "kim"}, "state": "APPROVED", "submittedAt": "2026-01-02T09:30:00Z"},
                 {"author": {"login": "kim"}, "state": "DISMISSED", "submittedAt": "2026-01-02T09:40:00Z"}]},
    {"reviews": [{"author": {"login": "review-bot"}, "state": "APPROVED", "submittedAt": "2026-01-02T09:30:00Z"}]},
])
def test_only_a_clean_approved_and_passed_pull_request_is_merged(repo, github, change) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_review_bot(state)
    with_auto_merge(state, True)
    ready_to_merge(github, url)
    github.pull(url).update(change)
    refresh(state)
    assert not merged(github, url) and not any(c[1:3] == ["pr", "merge"] for c in github.calls)


def test_a_reviewer_who_approves_after_asking_for_changes_counts(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_auto_merge(state, True)
    ready_to_merge(github, url, bot=None)
    github.pull(url)["reviews"].insert(0, {"author": {"login": "kim"}, "state": "CHANGES_REQUESTED",
                                           "submittedAt": "2026-01-02T08:00:00Z"})
    # That request was turned into rework already.
    state.update_story("DB-001", lambda s: s.metadata["git"].update(pr_feedback_at="2026-01-02T08:00:00Z"))
    refresh(state)
    assert merged(github, url)


def test_without_auto_merge_an_approved_pull_request_is_left_to_people(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_review_bot(state)
    ready_to_merge(github, url)
    assert refresh(state) == [] and not merged(github, url)


@pytest.mark.parametrize("config, bot, warning", [
    ({"require_bot": True}, False, "no review_bot is configured"),
    ({"min_approvals": 0, "require_bot": False}, True, "would merge anything"),
])
def test_auto_merge_that_cannot_work_says_so(repo, github, capsys, config, bot, warning) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    if bot:
        with_review_bot(state)
    with_auto_merge(state, config)
    ready_to_merge(github, url)
    assert ship_lib.Flow(state).refresh() == [] and not merged(github, url)
    assert warning in capsys.readouterr().out


def test_a_failed_merge_leaves_the_story_shipped(repo, github, capsys) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    with_auto_merge(state, True)
    ready_to_merge(github, url, bot=None)
    github.merge_fails = True
    assert ship_lib.Flow(state).refresh() == [] and status(state, "DB-001") == StoryStatus.shipped
    assert "gh pr merge failed: Pull request is not mergeable" in capsys.readouterr().out


def test_review_score() -> None:
    assert ship_lib.review_score("### Score: 9.5/10") == 9.5
    assert ship_lib.review_score("Tests 3/4 pass. Overall score - 8 / 10") == 8
    assert ship_lib.review_score("Fixed 3/4 findings") == 7.5
    assert ship_lib.review_score("No numbers here") is None
    assert ship_lib.review_score("Score: 12/10, then 9/10") == 9
    assert ship_lib.review_score("Grade: B, 87%", re.compile(r"(\d+)%")) == 87
    assert ship_lib.review_score("3 of 4", re.compile(r"(\d) of (\d)")) == 7.5


def test_a_conflicting_pull_request_is_rebased_by_the_ship_step(repo, github, capsys) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    github.pull(url).update(mergeable="CONFLICTING", baseRefName="main", baseRefOid="aaa111")
    ps = run(state, claude)

    assert claude.calls[-1] == ("ship", "DB-001") and claude.calls.count(("implement", "DB-001")) == 1
    prompt = claude.prompts[("ship", "DB-001")]
    assert f"already open: {url} — it conflicts with `main`" in prompt and "onto `origin/main`" in prompt and "--force-with-lease" in prompt
    assert status(state, "DB-001") == StoryStatus.shipped and claude.pulls == 1
    assert "rebase_onto" not in story(state, "DB-001").metadata["git"]
    assert f"DB-001: shipped → implemented ({url} conflicts with main: rebasing)" in capsys.readouterr().out
    assert ps.completion_reason == "waiting"

    before = len(claude.calls)
    run(state, claude)
    assert len(claude.calls) == before, "a rebase onto the same base head is not tried twice"

    github.pull(url)["baseRefOid"] = "bbb222"
    run(state, claude)
    assert claude.calls[before:] == [("ship", "DB-001")]


def test_a_mergeable_pull_request_is_left_alone(repo, github) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    for mergeable in ("MERGEABLE", "UNKNOWN"):
        github.pull(url).update(mergeable=mergeable, baseRefName="main", baseRefOid="aaa111")
        assert ship_lib.Flow(state).refresh() == [] and status(state, "DB-001") == StoryStatus.shipped


def test_the_waiting_loop_rebases_a_pull_request_that_starts_to_conflict(repo, github, monkeypatch) -> None:
    state, claude, url = shipped(repo, github, two_stories()[:1])
    naps: list[int] = []

    def nap(flow: ship_lib.Flow) -> None:
        naps.append(1)
        if len(naps) == 1:
            github.pull(url).update(mergeable="CONFLICTING", baseRefName="main", baseRefOid="ccc333")
        if len(naps) == 3:
            github.pull(url)["state"] = "MERGED"
        assert len(naps) < 6, "the loop never came out of waiting"

    monkeypatch.setattr(ship_lib.Flow, "sleep", nap)
    run(state, claude, wait=True)
    assert claude.calls.count(("ship", "DB-001")) == 2 and "conflicts with `main`" in claude.prompts[("ship", "DB-001")]
    assert status(state, "DB-001") == StoryStatus.merged


def test_closed_pull_request_skips_the_story_and_says_so(repo, github, capsys) -> None:
    state, claude, url = shipped(repo, github)
    github.pull(url)["state"] = "CLOSED"
    ps = run(state, claude)
    assert status(state, "DB-001") == StoryStatus.skipped
    assert f"DB-001: shipped → skipped (Pull request closed without a merge: {url})" in capsys.readouterr().out
    assert ("implement", "API-001") in claude.calls, "a skipped dependency brings no code: nothing to wait for"
    assert ps.completion_reason == "waiting"


def test_without_gh_the_branch_tells_when_it_is_merged(repo, monkeypatch) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    with_ship_step(state)
    claude = Claude()

    def no_gh(cmd, cwd, timeout=120):
        if cmd[0] == "gh":
            raise FileNotFoundError("gh")
        return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)

    monkeypatch.setattr(ship_lib, "_run", no_gh)
    run(state, claude)
    assert status(state, "DB-001") == StoryStatus.shipped
    assert ship_lib.Flow(state).refresh() == []
    merge_into_main(repo, "db-001-schema")
    run(state, claude)
    assert status(state, "DB-001") == StoryStatus.merged


def test_the_loop_waits_for_the_merge(repo, github, monkeypatch) -> None:
    state, claude, url = shipped(repo, github)
    naps: list[int] = []

    def nap(flow: ship_lib.Flow) -> None:
        naps.append(flow.settings.poll_interval)
        if len(naps) == 2:  # merged while pralph slept the second time
            merge_into_main(repo, "db-001-schema")
            github.pull(url)["state"] = "MERGED"
        if len(naps) == 4:
            merge_into_main(repo, "api-001-list-products")
            github.pull(story(state, "API-001").metadata["git"]["pr_url"])["state"] = "MERGED"
        assert len(naps) < 10, "the loop never came out of waiting"

    monkeypatch.setattr(ship_lib.Flow, "sleep", nap)
    cfg = state.state_dir / "config.json"
    cfg.write_text(json.dumps({**json.loads(cfg.read_text()), "merge_poll_interval": 900}))
    github.pull("https://github.com/acme/shop/pull/2")
    ps = run(state, claude, wait=True)

    assert naps == [900] * 4
    assert status(state, "DB-001") == StoryStatus.merged and status(state, "API-001") == StoryStatus.merged
    assert ps.completion_reason == "all_stories_done"


# ── a story that needs a person ───────────────────────────────────────


def test_story_that_needs_a_person_pauses_and_holds_its_dependents(repo) -> None:
    stories = two_stories() + [Story(id="UI-001", title="Start page", content="c", category="UI")]
    state = make_state(repo, stories)  # no branches: this works in a plain checkout too
    claude = Claude()
    claude.answers["DB-001"] = [{"status": "needs_human", "summary": "Migration written",
                                 "reason": "Apply the migration to staging and check the deploy"}]
    ps = run(state, claude)

    assert [sid for kind, sid in claude.calls if kind == "implement"] == ["DB-001", "UI-001"]
    assert ("review", "DB-001") not in claude.calls
    paused = story(state, "DB-001")
    assert paused.status == StoryStatus.needs_human
    assert paused.metadata["needs_human"]["reason"] == "Apply the migration to staging and check the deploy"
    assert status(state, "API-001") == StoryStatus.pending and ps.completion_reason == "waiting"
    assert "needs_human" in claude.prompts[("implement", "UI-001")], "the implementation is told how to pause"

    cli = ["--project-dir", str(repo)]
    wrong = CliRunner().invoke(main, [*cli, "unblock", "UI-001"])
    assert wrong.exit_code == 1 and "UI-001 is implemented — nothing to unblock" in wrong.output
    assert "DB-001: Apply the migration to staging" in wrong.output
    done = CliRunner().invoke(main, [*cli, "unblock", "DB-001", "-m", "Applied, deploy is green"])
    assert done.exit_code == 0 and status(state, "DB-001") == StoryStatus.pending

    ps = run(state, claude)
    prompt = claude.prompts[("implement", "DB-001")]
    assert "## Continuing after a pause" in prompt
    assert "> Apply the migration to staging and check the deploy" in prompt
    assert "They report: Applied, deploy is green" in prompt
    finished = story(state, "DB-001")
    assert finished.status == StoryStatus.implemented
    assert "needs_human" not in finished.metadata and "human_note" not in finished.metadata
    assert ("implement", "API-001") in claude.calls and ps.completion_reason == "all_stories_done"


def test_a_paused_story_says_where_its_work_is(repo, capsys) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    claude = Claude()
    claude.answers["DB-001"] = [{"status": "needs_human", "summary": "Built",
                                 "reason": "Approve the infra plan in Buildkite " + "and check it " * 30}]
    run(state, claude)

    worktree = story(state, "DB-001").metadata["git"]["worktree"]
    out = capsys.readouterr().out
    where = f"→ no pull request yet — branch db-001-schema in {worktree}"
    assert f"    {where}\n" in out, "said when it pauses"
    assert f"      {where}\n" in out, "and in the waiting list, whatever the length of the reason"

    def opened(s: Story) -> None:
        s.metadata["git"]["pr_url"] = "https://github.com/acme/shop/pull/7"

    state.update_story("DB-001", opened)
    assert ship_lib.work_location(story(state, "DB-001")) == "https://github.com/acme/shop/pull/7"


def test_steps_for_people_at_the_merge_ship_the_story_and_leave_the_merge_to_them(repo, github, capsys) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    with_ship_step(state)
    with_auto_merge(state, {"min_approvals": 1})
    claude = Claude()
    steps = "Before merge: approve the infra plan in Buildkite. After merge: create the service key."
    claude.answers["DB-001"] = [{"status": "implemented", "summary": "Built", "for_people": steps}]
    run(state, claude)

    assert "`for_people`" in claude.prompts[("implement", "DB-001")], "the implementation is told how"
    assert steps in claude.prompts[("ship", "DB-001")] and '"For people"' in claude.prompts[("ship", "DB-001")]
    shipped_story = story(state, "DB-001")
    assert shipped_story.status == StoryStatus.shipped
    url = shipped_story.metadata["git"]["pr_url"]
    assert ship_lib.waiting_reason(shipped_story) == f"pull request open: {url} — for people: {steps}"

    ready_to_merge(github, url, bot=None)
    ship_lib.Flow(state).refresh()
    assert not merged(github, url) and status(state, "DB-001") == StoryStatus.shipped
    assert f"DB-001: {url} has steps for people — merging is up to you" in capsys.readouterr().out

    claude.answers["DB-001"] = [{"status": "implemented", "summary": "Reworked"}]
    state.mark_story_status("DB-001", StoryStatus.rework)
    run(state, claude)
    assert "for_people" not in story(state, "DB-001").metadata, "each implementation says it anew"


def test_implementation_cannot_claim_to_have_shipped(repo) -> None:
    state = make_state(repo, two_stories()[:1])
    claude = Claude()
    claude.answers["DB-001"] = [{"status": "merged", "summary": "all done, trust me"}]
    run(state, claude)
    assert status(state, "DB-001") == StoryStatus.implemented


# ── CLI ───────────────────────────────────────────────────────────────


def test_cli_implement_says_how_stories_are_branched(repo) -> None:
    state = make_state(repo, two_stories()[:1], worktree_dir="../trees")
    claude = Claude()
    with patch("pralph.loop.run_with_retry", side_effect=claude):
        result = CliRunner().invoke(main, ["--project-dir", str(repo), "--cooldown", "0", "implement", "--no-wait", "--no-phase1"])
    assert result.exit_code == 0, result.output
    assert "git: a branch per story, worktrees in" in result.output and "no ship step" in result.output
    assert "Waiting for 1 story:" in result.output and "on branch db-001-schema, not merged yet" in result.output
    assert status(state, "DB-001") == StoryStatus.implemented


# ── stacking on an open pull request ──────────────────────────────────


def stacked(repo: Path, github: GitHub, stories: list[Story] | None = None, **kwargs) -> tuple[StateManager, Claude, str]:
    """DB-001 shipped and pushed; API-001 stacked on it in a run with --stack."""
    state = make_state(repo, stories or two_stories(), worktree_dir="../trees")
    with_ship_step(state)
    claude = Claude()
    run(state, claude)
    url = story(state, "DB-001").metadata["git"]["pr_url"]
    github.pull(url)
    sh(repo, "git", "push", "--quiet", "origin", "db-001-schema")
    run(state, claude, stack=True, **kwargs)
    return state, claude, url


def test_without_stacking_a_story_waits_for_its_dependencys_merge(repo, github) -> None:
    state, claude, _ = shipped(repo, github)
    run(state, claude, stack=False)
    assert ("implement", "API-001") not in claude.calls


def test_a_stacked_story_starts_from_its_dependencys_open_pull_request(repo, github, capsys) -> None:
    state, claude, url = stacked(repo, github)

    api = claude.cwds[("implement", "API-001")]
    assert (api / "DB-001.txt").exists(), "it builds on the work in the open pull request"
    info = story(state, "API-001").metadata["git"]
    assert info["base"] == "db-001-schema" and info["stacked_on"] == "DB-001"
    prompt = claude.prompts[("ship", "API-001")]
    assert "stacked on `db-001-schema`, the branch of DB-001's open pull request " + url in prompt
    assert "Open the pull request against `db-001-schema`, not `main`" in prompt
    assert status(state, "API-001") == StoryStatus.shipped
    assert f"API-001: stacked on DB-001's open pull request {url}" in capsys.readouterr().out


def test_the_config_switches_stacking_on(repo, github) -> None:
    state, claude, _ = shipped(repo, github)
    cfg = state.state_dir / "config.json"
    cfg.write_text(json.dumps({**json.loads(cfg.read_text()), "stack": True}))
    run(state, claude)
    assert story(state, "API-001").metadata["git"]["stacked_on"] == "DB-001"


def test_a_story_with_two_open_dependencies_is_not_stacked(repo, github) -> None:
    stories = [*two_stories()[:1], Story(id="DB-002", title="Index", content="c", category="DB"),
               Story(id="API-001", title="List products", content="c", category="API", dependencies=["DB-001", "DB-002"])]
    state, claude, _ = shipped(repo, github, stories)
    run(state, claude, stack=True)
    assert ("implement", "API-001") not in claude.calls


def test_a_story_is_not_stacked_on_a_stacked_pull_request(repo, github) -> None:
    stories = [*two_stories(), Story(id="UI-001", title="Product list", content="c", category="UI", dependencies=["API-001"])]
    state, claude, _ = stacked(repo, github, stories)
    github.pull(story(state, "API-001").metadata["git"]["pr_url"])
    run(state, claude, stack=True)
    assert ("implement", "UI-001") not in claude.calls


def test_a_stacked_pull_request_is_never_merged_by_pralph(repo, github, capsys) -> None:
    state, claude, _ = stacked(repo, github)
    with_auto_merge(state, {"min_approvals": 1})
    api_url = story(state, "API-001").metadata["git"]["pr_url"]
    ready_to_merge(github, api_url, bot=None)
    ship_lib.Flow(state).refresh()
    assert github.pull(api_url)["state"] == "OPEN" and status(state, "API-001") == StoryStatus.shipped
    assert "is stacked on DB-001's pull request" in capsys.readouterr().out


def test_once_the_pull_request_below_is_merged_the_stacked_one_moves_onto_the_base(repo, github, capsys) -> None:
    state, claude, url = stacked(repo, github)
    below_head = sh(repo, "git", "rev-parse", "db-001-schema")
    merge_into_main(repo, "db-001-schema")
    github.pull(url)["state"] = "MERGED"
    before = len(claude.calls)
    run(state, claude, stack=True)

    assert status(state, "DB-001") == StoryStatus.merged
    assert claude.calls[before:] == [("ship", "API-001")]
    prompt = claude.prompts[("ship", "API-001")]
    api_url = story(state, "API-001").metadata["git"]["pr_url"]
    assert f"git rebase --onto origin/main {below_head}" in prompt
    assert f"gh pr edit {api_url} --base main" in prompt and "--force-with-lease" in prompt
    info = story(state, "API-001").metadata["git"]
    assert info["base"] == "main" and "stacked_on" not in info and "restack" not in info
    assert status(state, "API-001") == StoryStatus.shipped and claude.pulls == 2
    assert "API-001: shipped → implemented (DB-001 is merged: moving api-001-list-products onto main)" in capsys.readouterr().out

    before = len(claude.calls)
    run(state, claude, stack=True)
    assert len(claude.calls) == before, "moved once"


def test_stacking_outlives_the_flag(repo, github) -> None:
    state, claude, url = stacked(repo, github)
    merge_into_main(repo, "db-001-schema")
    github.pull(url)["state"] = "MERGED"
    before = len(claude.calls)
    run(state, claude)
    assert claude.calls[before:] == [("ship", "API-001")], "a story stacked earlier is moved without --stack too"


def test_a_closed_pull_request_below_leaves_the_stacked_story_to_a_person(repo, github) -> None:
    state, claude, url = stacked(repo, github)
    github.pull(url)["state"] = "CLOSED"
    ship_lib.Flow(state).refresh()
    api = story(state, "API-001")
    assert api.status == StoryStatus.needs_human
    assert "whose pull request was closed without a merge" in api.metadata["needs_human"]["reason"]
    assert "stacked_on" not in api.metadata["git"]
    assert ship_lib.Flow(state).refresh() == [], "said once"
