"""Tests for the worktrees sessions make for themselves: removed when done with, kept otherwise.

git is real (throwaway repositories); Claude is played by ``Claude``, whose
implementation works the way sessions do: in a worktree of its own, next to
the checkout, and brings the result over with a cherry-pick.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from pralph.loop import run_implement_loop
from pralph.models import Story, StoryStatus
from pralph.runner import ClaudeResult
from pralph.state import StateManager
from pralph.worktrees import SessionWorktrees, linked_worktrees, repositories


def sh(cwd: Path, *args: str) -> str:
    proc = subprocess.run(list(args), cwd=str(cwd), capture_output=True, text=True)
    assert proc.returncode == 0, f"{' '.join(args)}: {proc.stderr}"
    return proc.stdout.strip()


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    (tmp_path / "gitconfig").write_text("[user]\n\tname = Test\n\temail = test@example.com\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def make_repo(root: Path) -> Path:
    root.mkdir(parents=True)
    sh(root, "git", "init", "--quiet", "-b", "main")
    (root / ".gitignore").write_text(".pralph/\ntarget/\n")
    (root / "README.md").write_text("shop\n")
    sh(root, "git", "add", ".")
    sh(root, "git", "commit", "--quiet", "-m", "init")
    return root


@pytest.fixture
def repo(tmp_path) -> Path:
    return make_repo(tmp_path / "work" / "shop")


def make_state(project: Path, stories: list[Story], **config) -> StateManager:
    state = StateManager(str(project))
    if config:
        (state.state_dir / "config.json").write_text(json.dumps(config))
    state.append_stories(stories)
    return state


def stories(*ids: str) -> list[Story]:
    return [Story(id=i, title=f"Story {i}", content="Do it.", category=i.split("-")[0]) for i in ids]


class Claude:
    """run_with_retry stand-in. An implementation works in ``<repo>/../wt_<story>``.

    ``how`` says per story how it leaves that worktree:
    ``applied``    committed there, cherry-picked onto the checkout (the default)
    ``uncommitted`` work in it that was never committed; the session fails
    ``unmerged``   committed there, but never brought over
    ``untouched``  made, not used: the work was committed in the checkout
    ``removed``    as ``applied``, and the session removes the worktree itself
    ``reworked``   as ``applied``, and the checkout then changes the same file again
    ``none``       no worktree at all
    """

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.how: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []
        self.titles: dict[str, str] = {}

    def worktree(self, story_id: str) -> Path:
        return self.repo.parent / f"wt_{story_id.lower().replace('-', '')}"

    def __call__(self, prompt: str, **kwargs) -> ClaudeResult:
        if "# Code Review Mode" in prompt:
            story_id = self.titles[re.search(r"\*\*Title:\*\* (.+)", prompt).group(1)]
            self.calls.append(("review", story_id))
            return ClaudeResult(success=True, result=json.dumps({"approved": True, "feedback": "ok", "issues": []}))
        story_id = re.search(r'"id": "([A-Z]+-\d+)"', prompt).group(1)
        self.titles[re.search(r"\*\*Title:\*\* (.+)", prompt).group(1)] = story_id
        self.calls.append(("implement", story_id))
        how = self.how.get(story_id, "applied")
        wt = self.worktree(story_id)
        done = ClaudeResult(success=True, result=json.dumps({"status": "implemented", "summary": f"Built {story_id}"}))
        if how == "none":
            self._commit(self.repo, story_id)
            return done
        if not wt.exists():
            sh(self.repo, "git", "worktree", "add", "--quiet", "--detach", str(wt))
        (wt / "target").mkdir(exist_ok=True)
        (wt / "target" / "build.bin").write_text("build output\n")  # ignored
        if how == "untouched":
            self._commit(self.repo, story_id)
            return done
        if how == "uncommitted":
            (wt / f"{story_id}.txt").write_text("half done\n")
            return ClaudeResult(success=False, error="timeout")
        self._commit(wt, story_id)
        if how == "unmerged":
            return done
        # Another commit lands in the checkout first, so the cherry-pick is a new commit, not a fast-forward.
        self._commit(self.repo, f"other-{story_id}")
        sh(self.repo, "git", "cherry-pick", sh(wt, "git", "rev-parse", "HEAD"))
        if how == "removed":
            sh(self.repo, "git", "worktree", "remove", str(wt))
        if how == "reworked":
            (self.repo / f"{story_id}.txt").write_text(f"{story_id}, changed after the review\n")
            sh(self.repo, "git", "commit", "--quiet", "-am", f"{story_id} rework")
        return done

    @staticmethod
    def _commit(cwd: Path, name: str) -> None:
        (cwd / f"{name}.txt").write_text(f"{name}\n")
        sh(cwd, "git", "add", f"{name}.txt")
        sh(cwd, "git", "commit", "--quiet", "-m", name)


def run(state: StateManager, claude: Claude, **kwargs):
    kwargs.setdefault("wait", False)
    with patch("pralph.loop.run_with_retry", side_effect=claude):
        return run_implement_loop(state, cooldown=0, phase1=False, **kwargs)


def status(state: StateManager, story_id: str) -> StoryStatus:
    return next(s for s in state.load_stories() if s.id == story_id).status


def worktree_paths(repo: Path) -> set[Path]:
    return {w.path for w in linked_worktrees(repo)}


def noted(state: StateManager) -> list[str]:
    path = state.state_dir / "session-worktrees.json"
    return [Path(e["path"]).name for e in json.loads(path.read_text())] if path.exists() else []


# ── removed when done with ────────────────────────────────────────────


def test_worktree_of_a_finished_story_is_removed_with_its_build_output(repo, capsys) -> None:
    state = make_state(repo, stories("DB-001", "API-001"))
    claude = Claude(repo)
    ps = run(state, claude)
    assert ps.completion_reason == "all_stories_done"
    assert status(state, "DB-001") == status(state, "API-001") == StoryStatus.implemented
    assert (repo / "DB-001.txt").exists() and (repo / "API-001.txt").exists()
    assert not claude.worktree("DB-001").exists() and not claude.worktree("API-001").exists()
    assert worktree_paths(repo) == set()
    assert noted(state) == []
    out = capsys.readouterr().out
    assert f"removed the worktree {claude.worktree('DB-001').resolve()}" in out


def test_each_worktree_goes_before_the_next_story_starts(repo) -> None:
    state = make_state(repo, stories("DB-001", "API-001"))
    claude = Claude(repo)
    seen: dict[str, bool] = {}
    inner = claude.__call__

    def watching(prompt: str, **kwargs) -> ClaudeResult:
        if "# Code Review Mode" not in prompt and '"id": "API-001"' in prompt:
            seen["db_worktree_still_there"] = claude.worktree("DB-001").exists()
        return inner(prompt, **kwargs)

    with patch("pralph.loop.run_with_retry", side_effect=watching):
        run_implement_loop(state, cooldown=0, phase1=False, wait=False)
    assert seen == {"db_worktree_still_there": False}


def test_worktree_that_was_made_but_not_used_is_removed(repo) -> None:
    state = make_state(repo, stories("DB-001"))
    claude = Claude(repo)
    claude.how["DB-001"] = "untouched"
    run(state, claude)
    assert not claude.worktree("DB-001").exists()


def test_worktree_whose_change_was_changed_again_in_the_checkout_is_removed(repo) -> None:
    """Merging it would conflict by now, but its commit is in the checkout: the same change, applied."""
    state = make_state(repo, stories("DB-001"))
    claude = Claude(repo)
    claude.how["DB-001"] = "reworked"
    run(state, claude)
    wt = claude.worktree("DB-001")
    assert (repo / "DB-001.txt").read_text() == "DB-001, changed after the review\n"
    assert not wt.exists()
    assert noted(state) == []


def test_session_that_removes_its_worktree_itself_is_fine(repo, capsys) -> None:
    state = make_state(repo, stories("DB-001"))
    claude = Claude(repo)
    claude.how["DB-001"] = "removed"
    ps = run(state, claude)
    assert ps.completion_reason == "all_stories_done"
    assert noted(state) == []
    assert "[git]" not in capsys.readouterr().out


# ── kept while something would be lost ────────────────────────────────


def test_worktree_with_uncommitted_work_is_kept_and_said_once(repo, capsys) -> None:
    state = make_state(repo, stories("DB-001", "API-001", "UI-001"))
    claude = Claude(repo)
    claude.how["DB-001"] = "uncommitted"
    run(state, claude)
    wt = claude.worktree("DB-001")
    assert status(state, "DB-001") == StoryStatus.error
    assert (wt / "DB-001.txt").read_text() == "half done\n"
    assert noted(state) == [wt.name]
    assert not claude.worktree("API-001").exists() and not claude.worktree("UI-001").exists()
    out = capsys.readouterr().out
    assert out.count(f"kept the worktree {wt.resolve()}") == 1
    assert "uncommitted or untracked files" in out


def test_worktree_with_commits_that_were_not_brought_over_is_kept(repo, capsys) -> None:
    state = make_state(repo, stories("DB-001"))
    claude = Claude(repo)
    claude.how["DB-001"] = "unmerged"
    run(state, claude)
    wt = claude.worktree("DB-001")
    assert (wt / "DB-001.txt").exists() and not (repo / "DB-001.txt").exists()
    assert noted(state) == [wt.name]
    assert "commits that are not in shop" in capsys.readouterr().out


def test_kept_worktree_is_removed_by_a_later_run_once_its_work_is_in(repo) -> None:
    state = make_state(repo, stories("DB-001"))
    claude = Claude(repo)
    claude.how["DB-001"] = "uncommitted"
    run(state, claude)
    wt = claude.worktree("DB-001")
    assert wt.exists() and status(state, "DB-001") == StoryStatus.error

    # The story is tried again; this time the session finishes in the same worktree.
    state.reset_error_stories()
    claude.how["DB-001"] = "applied"
    ps = run(state, claude)
    assert ps.completion_reason == "all_stories_done"
    assert status(state, "DB-001") == StoryStatus.implemented
    assert not wt.exists()
    assert noted(state) == []


def test_locked_worktree_is_kept(repo, capsys) -> None:
    state = make_state(repo, stories("DB-001"))
    claude = Claude(repo)
    inner = claude.__call__

    def locking(prompt: str, **kwargs) -> ClaudeResult:
        result = inner(prompt, **kwargs)
        if "# Code Review Mode" not in prompt:
            sh(repo, "git", "worktree", "lock", str(claude.worktree("DB-001")))
        return result

    with patch("pralph.loop.run_with_retry", side_effect=locking):
        run_implement_loop(state, cooldown=0, phase1=False, wait=False)
    assert claude.worktree("DB-001").exists()
    assert "it is locked" in capsys.readouterr().out


# ── not the sessions' ─────────────────────────────────────────────────


def test_worktree_that_was_there_before_the_run_is_never_touched(repo) -> None:
    mine = repo.parent / "my-own"
    sh(repo, "git", "worktree", "add", "--quiet", "--detach", str(mine))  # clean, and at a commit of main
    state = make_state(repo, stories("DB-001"))
    claude = Claude(repo)
    run(state, claude)
    assert mine.exists()
    assert not claude.worktree("DB-001").exists()
    assert noted(state) == []


def test_pralphs_own_story_worktrees_are_left_to_the_branch_flow(repo, tmp_path) -> None:
    state = make_state(repo, stories("DB-001"), worktree_dir=str(tmp_path / "trees"))
    claude = Claude(repo)
    claude.how["DB-001"] = "none"
    cwds: list[Path] = []
    inner = claude.__call__

    def in_story_worktree(prompt: str, **kwargs) -> ClaudeResult:
        cwds.append(Path(kwargs["project_dir"]))
        claude.repo = Path(kwargs["project_dir"])  # the story's worktree is where the session works
        return inner(prompt, **kwargs)

    with patch("pralph.loop.run_with_retry", side_effect=in_story_worktree):
        run_implement_loop(state, cooldown=0, phase1=False, wait=False)
    story_worktree = cwds[0]
    assert (tmp_path / "trees").resolve() in story_worktree.resolve().parents
    assert story_worktree.exists()
    assert noted(state) == []


def test_switched_off_by_configuration(repo) -> None:
    state = make_state(repo, stories("DB-001"), keep_session_worktrees=True)
    claude = Claude(repo)
    run(state, claude)
    assert claude.worktree("DB-001").exists()
    assert noted(state) == []


# ── where the repositories are ────────────────────────────────────────


def test_repository_inside_a_project_that_is_not_one_itself(tmp_path) -> None:
    project = tmp_path / "math"
    engine = make_repo(project / "engine")
    make_repo(project / "reference")
    assert repositories(project) == sorted([engine.resolve(), (project / "reference").resolve()])

    state = make_state(project, stories("DB-001"))
    claude = Claude(engine)  # its worktrees are siblings of the repository: directly in the project
    ps = run(state, claude)
    assert ps.completion_reason == "all_stories_done"
    assert (engine / "DB-001.txt").exists()
    assert not (project / "wt_db001").exists()
    # A worktree in the project directory is not taken for a repository of its own.
    sh(engine, "git", "worktree", "add", "--quiet", "--detach", str(project / "wt_later"))
    assert len(repositories(project)) == 2


def test_project_without_any_repository_is_left_alone(tmp_path) -> None:
    project = tmp_path / "notes"
    project.mkdir()
    state = make_state(project, [])
    assert repositories(project) == []
    assert SessionWorktrees(state).tidy() == []


def test_tidying_never_fails_the_run(repo, capsys) -> None:
    state = make_state(repo, [])
    tracker = SessionWorktrees(state)
    with patch("pralph.worktrees.repositories", side_effect=OSError("disk gone")):
        assert tracker.tidy() == []
    assert "could not look after the sessions' worktrees (disk gone)" in capsys.readouterr().out
