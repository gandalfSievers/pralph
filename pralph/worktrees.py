"""Worktrees the sessions make for themselves, and removing them when they are done with.

A session may give itself a git worktree (``git worktree add``): a clean copy
to build and test in while the checkout holds other work. Nothing takes these
away again, so a long run leaves one per story — with whatever build output
piled up inside.

pralph notes which worktrees appear while its sessions run and removes one as
soon as nothing would be lost with it:

- nothing in it is uncommitted or untracked (ignored files, i.e. build
  output, do not count and go with it), and
- every commit in it is in the checkout it belongs to — as it is, or as a
  commit that makes the same change (the work was applied or cherry-picked).

Everything else stays: a worktree that was there before the run, one that
holds work in progress (a session that timed out), one that is locked
(``git worktree lock``), and the worktrees pralph makes itself for a branch
per story, which have their own end (see ``pralph.ship``).

The worktrees that were noted are kept in ``.pralph/session-worktrees.json``,
so that one a run could not remove yet is looked at again by the next.
``"keep_session_worktrees": true`` in the configuration switches all of it off.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import click

from pralph import ship as ship_lib
from pralph.ship import GitError, git, git_ok
from pralph.state import StateManager


@dataclass(frozen=True)
class Worktree:
    path: Path
    repo: Path          # the checkout it belongs to
    locked: bool = False


def repositories(project_dir: Path) -> list[Path]:
    """The checkouts the sessions work in: the project, or the repositories right inside it."""
    try:
        return [Path(git(project_dir, "rev-parse", "--show-toplevel")).resolve()]
    except GitError:
        pass
    try:
        # A directory with a ``.git`` directory is a checkout; a linked worktree has a ``.git`` file.
        return sorted(p.resolve() for p in project_dir.iterdir() if (p / ".git").is_dir())
    except OSError:
        return []


def linked_worktrees(repo: Path) -> list[Worktree]:
    """Every worktree of the repository except its main checkout."""
    try:
        listing = git(repo, "worktree", "list", "--porcelain")
    except GitError:
        return []
    found: list[Worktree] = []
    for block in listing.split("\n\n")[1:]:  # the first one is the main checkout
        lines = block.splitlines()
        path = next((line[len("worktree "):] for line in lines if line.startswith("worktree ")), "")
        if path:
            locked = any(line == "locked" or line.startswith("locked ") for line in lines)
            found.append(Worktree(Path(path).resolve(), repo, locked))
    return found


def why_kept(worktree: Worktree, also_in: tuple[Path, ...] = ()) -> str:
    """'' if nothing is lost by removing the worktree, else what it still holds.

    ``also_in``: other checkouts whose commits count as kept, besides the
    main one — a story's own worktree, when the story has a branch of its own.
    """
    if worktree.locked:
        return "it is locked"
    try:
        if git(worktree.path, "status", "--porcelain"):
            return "it holds uncommitted or untracked files"
        head = git(worktree.path, "rev-parse", "HEAD")
    except GitError as e:
        return str(e)
    for checkout in (worktree.repo, *also_in):
        try:
            if _contains(worktree.repo, git(checkout, "rev-parse", "HEAD"), head):
                return ""
        except GitError:
            continue
    return f"it holds commits that are not in {worktree.repo.name}"


def _contains(repo: Path, kept: str, head: str) -> bool:
    """Is everything that ``head`` brings already in ``kept``?"""
    if git_ok(repo, "merge-base", "--is-ancestor", head, kept):
        return True
    # Applied or cherry-picked: every commit has one in ``kept`` that makes the same change.
    try:
        if not any(line.startswith("+") for line in git(repo, "cherry", kept, head).splitlines()):
            return True
    except GitError:
        pass
    # Squashed, or changed further since: merging it would change nothing.
    try:
        merged = git(repo, "merge-tree", "--write-tree", kept, head).splitlines()[0]
        return merged == git(repo, "rev-parse", f"{kept}^{{tree}}")
    except (GitError, IndexError):
        return False


class SessionWorktrees:
    """Notes the worktrees that appear during a run and removes those that are done with."""

    def __init__(
        self,
        state: StateManager,
        *,
        own_dir: Path | None = None,
        echo: Callable[[str], None] = click.echo,
    ) -> None:
        self.state = state
        self.enabled = not state.get_config("keep_session_worktrees", False)
        self.record_path = state.state_dir / "session-worktrees.json"
        self._own_dir = own_dir.resolve() if own_dir is not None else None  # pralph's worktrees for story branches
        self._echo = echo
        self._said: set[tuple[str, str]] = set()
        self._before: set[Path] = set()
        if self.enabled:
            try:
                # What is there before the first session is not ours — unless an earlier run noted it.
                noted = {Path(entry["path"]) for entry in self._load()}
                self._before = {w.path for w in self._present()} - noted
            except (GitError, OSError):
                self.enabled = False

    # -- the record --

    def _load(self) -> list[dict]:
        try:
            data = json.loads(self.record_path.read_text())
        except (OSError, json.JSONDecodeError):
            return []
        return [e for e in data if isinstance(e, dict) and e.get("path") and e.get("repo")] if isinstance(data, list) else []

    def _save(self, entries: list[dict]) -> None:
        if entries:
            self.record_path.write_text(json.dumps(entries, indent=2) + "\n")
        elif self.record_path.exists():
            self.record_path.unlink()

    # -- looking --

    def _present(self) -> list[Worktree]:
        return [w for repo in repositories(self.state.project_dir) for w in linked_worktrees(repo)]

    def _story_worktrees(self) -> set[Path]:
        """The worktrees pralph made itself, for stories on their own branch."""
        found = set()
        for story in self.state.load_stories():
            path = ship_lib.git_info(story).get("worktree")
            if path:
                found.add(Path(path).resolve())
        return found

    def _is_own(self, path: Path, story_worktrees: set[Path]) -> bool:
        if path in story_worktrees:
            return True
        return self._own_dir is not None and (path == self._own_dir or self._own_dir in path.parents)

    # -- tidying --

    def tidy(self) -> list[Path]:
        """Note what the sessions made since the last look, remove what is done with. Never raises."""
        if not self.enabled:
            return []
        try:
            return self._tidy()
        except (GitError, OSError) as e:
            self._say("worktrees", f"could not look after the sessions' worktrees ({e})")
            return []

    def _tidy(self) -> list[Path]:
        story_worktrees = self._story_worktrees()
        present = {w.path: w for w in self._present()}
        entries = self._load()
        noted = {Path(e["path"]) for e in entries}
        for path, worktree in present.items():
            if path not in noted and path not in self._before and not self._is_own(path, story_worktrees):
                entries.append({"path": str(path), "repo": str(worktree.repo)})

        removed: list[Path] = []
        left: list[dict] = []
        also_in = tuple(sorted(p for p in story_worktrees if p.is_dir()))
        for entry in entries:
            path = Path(entry["path"])
            worktree = present.get(path)
            if worktree is None or self._is_own(path, story_worktrees):
                continue  # gone by itself (the session removed it), or it turned out to be a story's
            reason = why_kept(worktree, also_in)
            if not reason:
                try:
                    git(worktree.repo, "worktree", "remove", str(path))
                except GitError as e:
                    reason = str(e)
            if reason:
                left.append(entry)
                self._say(f"{path}: {reason}", f"kept the worktree {path} — {reason}")
            else:
                removed.append(path)
                self._echo(click.style(f"  [git] removed the worktree {path}", dim=True)
                           + click.style(" — clean, and its commits are in the checkout", dim=True))
        self._save(left)
        return removed

    def _say(self, key: str, message: str) -> None:
        """Once per run: a worktree that stays is looked at after every story."""
        if (key, message) not in self._said:
            self._said.add((key, message))
            self._echo(click.style(f"  [git] {message}", fg="yellow"))
