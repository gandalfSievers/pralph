"""Stories on their own branch: branches, worktrees, the ship step, waiting for the merge.

Off by default — pralph then commits to whatever branch is checked out, as it
always did. Any of these switches it on:

- ``.pralph/ship.md``         a prompt pralph runs once a story passed its review,
                              to push the branch and open a pull request
- ``worktree_dir`` (config)   every story's branch gets its own worktree there
- ``branch_per_story`` (config)  just the branch, in the checkout itself

A story then starts on a new branch from the up-to-date base branch, named
after the Linear issue (``gitBranchName``) so that Linear's GitHub integration
follows the pull request. After the review the ship step opens the pull
request and the story is ``shipped``; pralph itself never pushes. A story
counts as done for its dependents once it is ``merged`` — pralph watches the
pull request (``gh``) for that, turns requested changes into rework on the
same branch, and gives up on a pull request that was closed.

What a story's ``metadata["git"]`` holds: ``branch``, ``base``, ``start`` (the
commit a new branch started from), ``worktree`` (if it has one), ``pr_url``,
``pr_feedback_at`` (the newest review comment already turned into rework) and
``ship_error`` / ``ship_error_at`` (why the last ship step opened no pull request),
``rebase_onto`` (the base the ship step is to rebase a conflicting pull request onto)
and ``rebased_onto`` (the base head of the last rebase, so it is not tried twice),
``stacked_on`` (the story whose open pull request this branch is stacked on) and
``restack`` (once that story merged: ``onto``, ``upstream`` and ``parent`` for the
ship step's ``git rebase --onto``).

With ``stack`` (``--stack``, or ``"stack": true`` in the config), a story whose
only unmerged dependency is ``shipped`` does not wait for its merge: it starts
from that pull request's branch and its own pull request targets it. pralph
never merges a stacked pull request; once the one below is merged, the ship
step rebases it onto that base and points it there. One level only: a story
is not stacked on a pull request that is itself stacked.

With ``auto_merge`` configured, pralph merges a clean pull request itself once
enough people approved it and, if a review bot is part of the deal, the bot
passed (or scored high enough) its last push.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

import click

from pralph.models import Story, StoryStatus
from pralph.state import StateManager

DEFAULT_SHIP_TOOLS = "Read,Glob,Grep,Bash"
DEFAULT_SHIP_TIMEOUT = 3600   # a ship step may run its own review rounds
DEFAULT_POLL_INTERVAL = 300   # seconds between looks at the open pull requests
DEFAULT_REVIEW_BOT_ROUNDS = 3  # reworks for the review bot per story, before it is left to people
DEFAULT_MERGE_METHOD = "squash"
DEFAULT_CHECK_ROUNDS = 3       # reworks for failing checks per story, before it is left to people
_FAILED_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED"}
_FAILED_STATES = {"FAILURE", "ERROR"}
_ACTIONS_JOB_RE = re.compile(r"/actions/runs/\d+/job/(\d+)")
_CHECK_LOG_LINES = 80
_ACTIONS_RUN_RE = re.compile(r"/actions/runs/(\d+)")
BOT_SILENCE_GRACE = 600        # seconds after its check finished before a silent review bot is run again
MERGE_METHODS = ("squash", "merge", "rebase")

# Dependencies that will never bring code: nothing to wait for.
_NO_CODE = (StoryStatus.skipped, StoryStatus.duplicate, StoryStatus.external)
_UNFINISHED = (StoryStatus.pending, StoryStatus.in_progress, StoryStatus.rework, StoryStatus.error)

PR_URL_RE = re.compile(r"https?://[^\s<>()\[\]\"'`]+/(?:pull|merge_requests)/\d+")
_GITHUB_PR_RE = re.compile(r"^https?://([^/]+)/([^/]+)/([^/]+)/pull/(\d+)")
# A score in a review: "Score: 9.5/10", "score 9 / 10", or else the first "N/M" at all.
_LABELLED_SCORE_RE = re.compile(r"score\W{0,5}(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_SCORE_RE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)(?![\d.])")


class GitError(Exception):
    """A git command pralph needed failed; the message says what to do about it."""


# ── settings ─────────────────────────────────────────────────────────


@dataclass
class Settings:
    branches: bool = False
    base: str = ""                    # "" = the remote's default branch
    worktree_dir: Path | None = None
    ship_prompt: str = ""             # "" = no ship step: pralph never pushes
    ship_tools: str = DEFAULT_SHIP_TOOLS
    ship_timeout: int = DEFAULT_SHIP_TIMEOUT
    poll_interval: int = DEFAULT_POLL_INTERVAL
    review_bot: ReviewBot | None = None
    auto_merge: AutoMerge | None = None
    stack: bool = False


@dataclass
class AutoMerge:
    """When pralph merges a pull request itself.

    Always: GitHub reports it clean (no draft, no conflict, checks green),
    nobody's last review asks for changes, and at least ``min_approvals``
    people approved it. With ``require_bot`` also the review bot's newest
    comment on the last push: its ``passes_with`` mark, or — with
    ``min_score`` — a score of at least that, read with ``score_pattern``.
    """

    method: str = DEFAULT_MERGE_METHOD
    min_approvals: int = 1
    require_bot: bool = False
    min_score: float | None = None
    score_pattern: re.Pattern | None = None   # None = "Score: 9/10", else any N/M


@dataclass
class ReviewBot:
    """A bot that comments a verdict on every push: below ``passes_with`` the story goes back to rework."""

    author: str
    passes_with: str
    max_rounds: int = DEFAULT_REVIEW_BOT_ROUNDS
    check: str = ""


def ship_prompt_path(state: StateManager) -> Path:
    return state.state_dir / "ship.md"


def ship_tools_path(state: StateManager) -> Path:
    return state.state_dir / "ship-tools.txt"


def load_settings(state: StateManager) -> Settings:
    prompt = ""
    if ship_prompt_path(state).exists():
        prompt = ship_prompt_path(state).read_text().strip()
    tools = DEFAULT_SHIP_TOOLS
    if ship_tools_path(state).exists():
        raw = ship_tools_path(state).read_text()
        listed = [t.strip() for t in raw.replace("\n", ",").split(",") if t.strip() and not t.strip().startswith("#")]
        tools = ",".join(listed) or DEFAULT_SHIP_TOOLS

    worktree_dir = None
    configured = str(state.get_config("worktree_dir", "") or "").strip()
    if configured:
        worktree_dir = Path(configured).expanduser()
        if not worktree_dir.is_absolute():
            worktree_dir = state.project_dir / worktree_dir
        worktree_dir = worktree_dir.resolve()

    bot = _review_bot(state.get_config("review_bot", None))
    return Settings(
        branches=bool(prompt or worktree_dir or state.get_config("branch_per_story", False)),
        base=str(state.get_config("base_branch", "") or "").strip(),
        worktree_dir=worktree_dir,
        ship_prompt=prompt,
        ship_tools=tools,
        ship_timeout=_positive(state.get_config("ship_timeout", None), DEFAULT_SHIP_TIMEOUT),
        poll_interval=_positive(state.get_config("merge_poll_interval", None), DEFAULT_POLL_INTERVAL),
        review_bot=bot,
        auto_merge=_auto_merge(state.get_config("auto_merge", None), bot),
        stack=state.get_config("stack", False) is True,
    )


def _last_push(pr: dict) -> str:
    """When the newest commit on the pull request was made (a rebase makes it new)."""
    return max((str(c.get("committedDate") or "") for c in pr.get("commits") or [] if isinstance(c, dict)), default="")


def _seconds_since(stamp) -> float:
    try:
        then = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if then.tzinfo is None:
        return 0.0
    return (datetime.now(then.tzinfo) - then).total_seconds()


def _check_failed(check: dict) -> bool:
    """A check run that finished badly, or a commit status that says so."""
    if "conclusion" in check or "status" in check:
        return str(check.get("conclusion") or "").upper() in _FAILED_CONCLUSIONS
    return str(check.get("state") or "").upper() in _FAILED_STATES


def _auto_merge(raw, bot: ReviewBot | None) -> AutoMerge | None:
    """``true`` or an object (see ``AutoMerge``); anything else is off."""
    if raw is True:
        raw = {}
    if not isinstance(raw, dict) or raw.get("enabled") is False:
        return None
    method = str(raw.get("method") or DEFAULT_MERGE_METHOD).strip().lower()
    try:
        approvals = max(0, int(raw.get("min_approvals", 1)))
    except (TypeError, ValueError):
        approvals = 1
    try:
        min_score = float(raw["min_score"]) if raw.get("min_score") is not None else None
    except (TypeError, ValueError):
        min_score = None
    try:
        pattern = re.compile(raw["score_pattern"], re.IGNORECASE) if raw.get("score_pattern") else None
    except (re.error, TypeError):
        pattern = None
    require_bot = raw.get("require_bot")
    return AutoMerge(
        method=method if method in MERGE_METHODS else DEFAULT_MERGE_METHOD,
        min_approvals=approvals,
        require_bot=bool(bot is not None if require_bot is None else require_bot),
        min_score=min_score,
        score_pattern=pattern,
    )


def review_score(text: str, pattern: re.Pattern | None = None) -> float | None:
    """The score a review gives.

    By default out of 10: the first labelled one ("Score: 9/10"), else the
    first N/M. With ``pattern``: its first match, group 1 the score and, if
    the pattern has a second group, group 2 the maximum (scaled to 10).
    """
    if pattern is not None:
        match = pattern.search(text or "")
        if not match or not match.groups():
            return None
        try:
            got = float(match.group(1))
            out_of = float(match.group(2)) if pattern.groups >= 2 and match.group(2) else None
        except (TypeError, ValueError):
            return None
        return got * 10 / out_of if out_of else got
    for default in (_LABELLED_SCORE_RE, _SCORE_RE):
        for got, out_of in default.findall(text or ""):
            if float(out_of) > 0 and float(got) <= float(out_of):
                return float(got) * 10 / float(out_of)
    return None


def merge_condition(merge: AutoMerge, bot: ReviewBot | None) -> str:
    """When auto_merge merges, in words: "approved by 1 person and passed by review-bot"."""
    parts = []
    if merge.min_approvals:
        parts.append(f"approved by {merge.min_approvals} {'person' if merge.min_approvals == 1 else 'people'}")
    if merge.require_bot and bot is not None:
        mark = f"a score of {merge.min_score:g} or more" if merge.min_score is not None else f"`{bot.passes_with}`"
        parts.append(f"given {mark} by {bot.author}")
    return " and ".join(parts) or "never"


def _review_bot(raw) -> ReviewBot | None:
    if not isinstance(raw, dict):
        return None
    author = str(raw.get("author") or "").strip()
    passes_with = str(raw.get("passes_with") or "").strip()
    if not author or not passes_with:
        return None
    return ReviewBot(author, passes_with, _positive(raw.get("max_rounds"), DEFAULT_REVIEW_BOT_ROUNDS),
                     str(raw.get("check") or "").strip())


def _positive(value, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


# ── stories ──────────────────────────────────────────────────────────


def git_info(story: Story) -> dict:
    info = story.metadata.get("git")
    return info if isinstance(info, dict) else {}


def on_branch(story: Story) -> bool:
    """The story's work lives on a branch of its own (and is not in the base branch yet)."""
    return bool(git_info(story).get("branch"))


def branch_name(story: Story) -> str:
    """Linear's branch name for the issue, so its GitHub integration finds the pull request."""
    link = story.metadata.get("linear")
    if isinstance(link, dict) and str(link.get("branch") or "").strip():
        return str(link["branch"]).strip()
    slug = re.sub(r"[^a-z0-9]+", "-", f"{story.id} {story.title}".lower()).strip("-")
    return slug[:60].rstrip("-") or "story"


def story_workdir(state: StateManager, story_id: str) -> Path:
    """Where a story's code is: its worktree if it has one, else the checkout."""
    story = next((s for s in state.load_stories() if s.id == story_id), None)
    path = git_info(story).get("worktree") if story is not None else None
    if path and Path(path).is_dir():
        return Path(path)
    return state.project_dir


def is_waiting(story: Story) -> bool:
    """Nothing for pralph to do on it right now, but it is not finished either."""
    if story.status in (StoryStatus.shipped, StoryStatus.needs_human):
        return True
    return story.status == StoryStatus.implemented and on_branch(story)


def waiting_reason(story: Story) -> str:
    info = git_info(story)
    if story.status == StoryStatus.needs_human:
        reason = (story.metadata.get("needs_human") or {}).get("reason") or "see the story"
        return f"needs a person: {reason}"
    if story.status == StoryStatus.shipped:
        steps = for_people(story)
        return f"pull request open: {info.get('pr_url') or info.get('branch')}" + (f" — for people: {steps}" if steps else "")
    return f"on branch {info.get('branch')}, not merged yet"


def for_people(story: Story) -> str:
    """Steps the implementation left to people on the pull request, at the merge or after it."""
    return str(story.metadata.get("for_people") or "").strip()


def work_location(story: Story) -> str:
    """Where a person finds a story's work: its pull request, else its branch and worktree."""
    info = git_info(story)
    if info.get("pr_url"):
        return str(info["pr_url"])
    if not info.get("branch"):
        return ""
    worktree = info.get("worktree")
    return f"no pull request yet — branch {info['branch']}" + (f" in {worktree}" if worktree else "")


# ── processes ────────────────────────────────────────────────────────


def _run(cmd: list[str], cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)


def git(cwd: Path, *args: str, timeout: int = 120) -> str:
    try:
        proc = _run(["git", *args], cwd, timeout)
    except FileNotFoundError as e:
        raise GitError("git is not installed") from e
    except subprocess.TimeoutExpired as e:
        raise GitError(f"git {args[0]} timed out") from e
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        raise GitError(f"git {' '.join(args[:2])} failed: {detail[-1] if detail else proc.returncode}")
    return proc.stdout.strip()


def git_ok(cwd: Path, *args: str) -> bool:
    try:
        git(cwd, *args)
    except GitError:
        return False
    return True


def find_pr_url(text: str) -> str:
    """The pull request a ship step reported: the last such URL in its answer."""
    found = PR_URL_RE.findall(text or "")
    return found[-1].rstrip(".,;:") if found else ""


# ── the flow ─────────────────────────────────────────────────────────


class Flow:
    """Branch, worktree and pull request handling for one run."""

    def __init__(
        self,
        state: StateManager,
        *,
        echo: Callable[[str], None] = click.echo,
        sleep: Callable[[float], None] = time.sleep,
        stack: bool | None = None,
    ) -> None:
        self.state = state
        self.settings = load_settings(state)
        if stack is not None:
            self.settings.stack = stack
        self.root = state.project_dir
        self._echo = echo
        self._sleep = sleep
        self._base: str | None = None
        self._original_branch: str | None = None
        self._fetched_at = 0.0
        self._warned: set[str] = set()

    @property
    def enabled(self) -> bool:
        return self.settings.branches

    @property
    def ships(self) -> bool:
        return bool(self.settings.ship_prompt)

    def describe(self) -> str:
        if not self.enabled:
            return ""
        where = f", worktrees in {self.settings.worktree_dir}" if self.settings.worktree_dir else ""
        ship = "ship step: .pralph/ship.md" if self.ships else "no ship step — merging is up to you"
        merge = self.settings.auto_merge
        if self.ships and merge is not None:
            ship += f"; merges pull requests itself once {merge_condition(merge, self.settings.review_bot)}"
        if self.stacks:
            ship += "; stacks a story on its dependency's open pull request"
        return f"a branch per story{where}; {ship}"

    @property
    def stacks(self) -> bool:
        return self.enabled and self.ships and self.settings.stack

    def _warn(self, key: str, message: str) -> None:
        """Say it once per run: these come up on every look at every story."""
        if key not in self._warned:
            self._warned.add(key)
            self._echo(click.style(f"  [git] {message}", fg="yellow"))

    # -- base branch --

    def base_branch(self) -> str:
        if self._base is None:
            self._base = self.settings.base or self._default_branch()
        return self._base

    def _default_branch(self) -> str:
        try:
            head = git(self.root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
            if head.startswith("origin/"):
                return head[len("origin/"):]
        except GitError:
            pass
        for name in ("main", "master"):
            if git_ok(self.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}") or git_ok(
                self.root, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{name}",
            ):
                return name
        return git(self.root, "branch", "--show-current") or "main"

    def _fetch(self, base: str) -> None:
        """Bring origin's base branch up to date (at most every half minute)."""
        if time.time() - self._fetched_at < 30:
            return
        self._fetched_at = time.time()
        if "origin" not in git(self.root, "remote").split():
            return
        try:
            git(self.root, "fetch", "--quiet", "origin", base)
        except GitError as e:
            self._warn("fetch", f"could not fetch origin/{base} ({e}) — working from what is here")

    def _start_point(self, base: str) -> str:
        for ref in (f"refs/remotes/origin/{base}", f"refs/heads/{base}"):
            if git_ok(self.root, "rev-parse", "--verify", "--quiet", ref):
                return ref
        return "HEAD"

    # -- a story's branch and directory --

    def worktrees(self) -> dict[str, Path]:
        """Branch → directory of every worktree of the repository."""
        found: dict[str, Path] = {}
        path: Path | None = None
        for line in git(self.root, "worktree", "list", "--porcelain").splitlines():
            if line.startswith("worktree "):
                path = Path(line[len("worktree "):])
            elif line.startswith("branch refs/heads/") and path is not None:
                found[line[len("branch refs/heads/"):]] = path
        return found

    def worktree_path(self, branch: str) -> Path:
        assert self.settings.worktree_dir is not None
        # One directory per project, so a shared worktree_dir can serve several repositories.
        return self.settings.worktree_dir / self.root.resolve().name / branch.replace("/", "-")

    def _dirty(self, cwd: Path) -> bool:
        # pralph's own state changes all the time and is not the story's work.
        return bool(git(cwd, "status", "--porcelain", "--untracked-files=no", "--", ".", ":(exclude).pralph"))

    def prepare(self, story: Story) -> Path:
        """Put the story on its branch and return the directory to work in.

        A branch that exists is taken up again (rework, a second attempt); a
        new one starts from the freshly fetched base branch. Raises GitError.
        """
        if not self.enabled:
            return self.root
        if not git_ok(self.root, "rev-parse", "--git-dir"):
            raise GitError(f"{self.root} is not a git repository — a branch per story needs one")

        info = dict(git_info(story))
        branch = info.get("branch") or branch_name(story)
        parent = None if info.get("base") else self.stack_parent(story, {s.id: s for s in self.state.load_stories()})
        base = info.get("base") or (git_info(parent)["branch"] if parent else self.base_branch())
        if parent is not None:
            info["stacked_on"] = parent.id
            self._echo(click.style(f"  [git] {story.id}: stacked on {parent.id}'s open pull request "
                                   f"{git_info(parent)['pr_url']} — branching from {base}", fg="cyan"))
        self._fetch(base)
        start = self._start_point(base)

        exists = git_ok(self.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        if not exists and not git_ok(self.root, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}"):
            info["start"] = git(self.root, "rev-parse", start)
        if not exists and git_ok(self.root, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}"):
            git(self.root, "branch", "--track", branch, f"origin/{branch}")  # somebody pushed it already
            exists = True

        if self.settings.worktree_dir is not None:
            workdir = self.worktrees().get(branch)
            if workdir is None:
                workdir = self.worktree_path(branch)
                workdir.parent.mkdir(parents=True, exist_ok=True)
                if exists:
                    git(self.root, "worktree", "add", str(workdir), branch)
                else:
                    # --no-track: the branch must not get the base branch as its upstream,
                    # or a plain `git push` would aim at the base branch.
                    git(self.root, "worktree", "add", "--no-track", "-b", branch, str(workdir), start)
            info["worktree"] = str(workdir)
        else:
            workdir = self.root
            current = git(self.root, "branch", "--show-current")
            if current != branch:
                if self._dirty(self.root):
                    raise GitError(
                        "the checkout has uncommitted changes — commit or stash them, "
                        "or set worktree_dir so every story gets a directory of its own"
                    )
                if self._original_branch is None:
                    self._original_branch = current
                if exists:
                    git(self.root, "switch", branch)
                else:
                    git(self.root, "switch", "--no-track", "-c", branch, start)
            info.pop("worktree", None)

        info.update(branch=branch, base=base)
        self._save_info(story, info)
        return workdir

    def _save_info(self, story: Story, info: dict) -> None:
        story.metadata["git"] = info  # the caller's copy

        def mutate(s: Story) -> None:
            s.metadata["git"] = dict(info)

        self.state.update_story(story.id, mutate, notify=False)

    def restore(self) -> None:
        """Without worktrees: put the checkout back on the branch the run started from."""
        if self._original_branch is None:
            return
        try:
            if git(self.root, "branch", "--show-current") != self._original_branch and not self._dirty(self.root):
                git(self.root, "switch", self._original_branch)
        except GitError as e:
            self._warn("restore", f"left the checkout where it is ({e})")
        self._original_branch = None

    # -- dependencies --

    def unmet(self, story: Story, by_id: dict[str, Story]) -> list[str]:
        """Dependencies whose work is not available to this story yet (a stack parent's is)."""
        unmet = self._unmerged(story, by_id)
        parent = self.stack_parent(story, by_id)
        return [dep for dep in unmet if parent is None or dep != parent.id]

    def stack_parent(self, story: Story, by_id: dict[str, Story]) -> Story | None:
        """The dependency whose open pull request this story is, or can be, stacked on."""
        info = git_info(story)
        if info.get("stacked_on"):
            return by_id.get(info["stacked_on"])
        if info.get("base") or not self.stacks:
            return None
        unmet = self._unmerged(story, by_id)
        if len(unmet) != 1:
            return None
        parent = by_id[unmet[0]]
        below = git_info(parent)
        if parent.status != StoryStatus.shipped or not below.get("pr_url") or not below.get("branch"):
            return None
        return None if below.get("stacked_on") or below.get("restack") else parent

    def _unmerged(self, story: Story, by_id: dict[str, Story]) -> list[str]:
        unmet: list[str] = []
        for dep in story.dependencies:
            other = by_id.get(dep)
            if other is None or other is story:
                continue
            if other.status == StoryStatus.merged or other.status in _NO_CODE:
                continue
            if other.status == StoryStatus.implemented and not on_branch(other):
                continue  # done in the checkout itself (or in the tracker): it is there
            if not self.enabled and other.status in _UNFINISHED:
                continue  # one shared branch: a dependency only orders the work
            unmet.append(dep)
        return unmet

    def split(self, actionable: list[Story]) -> tuple[list[Story], dict[str, list[str]]]:
        """Stories that can be worked on now, and what holds the others back."""
        by_id = {s.id: s for s in self.state.load_stories()}
        ready: list[Story] = []
        blocked: dict[str, list[str]] = {}
        for story in actionable:
            unmet = self.unmet(story, by_id)
            if unmet:
                blocked[story.id] = unmet
            else:
                ready.append(story)
        return ready, blocked

    def waiting(self) -> list[Story]:
        return [s for s in self.state.load_stories() if is_waiting(s)]

    # -- the ship step --

    def ship_prompt(self, story: Story, workdir: Path) -> str:
        info = git_info(story)
        link = story.metadata.get("linear") if isinstance(story.metadata.get("linear"), dict) else {}
        values = {
            "story_id": story.id,
            "story_title": story.title,
            "branch": info.get("branch", ""),
            "base_branch": info.get("base", ""),
            "linear_id": link.get("identifier", ""),
            "linear_url": link.get("url", ""),
            "pr_url": info.get("pr_url", ""),
            "worktree": str(workdir),
        }
        prompt = self.settings.ship_prompt
        for key, value in values.items():
            prompt = prompt.replace("{{" + key + "}}", str(value))

        context = [
            f"- Story: {story.id} — {story.title}",
            f"- Branch: `{values['branch']}` (from `{values['base_branch']}`), checked out in `{workdir}`",
        ]
        if values["linear_id"]:
            context.append(f"- Linear issue: {values['linear_id']} {values['linear_url']}".rstrip())
        current = next((s for s in self.state.load_stories() if s.id == story.id), story)
        if for_people(current):
            context.append(
                f"- Steps left to people, which no commit can do: {for_people(current)} — list them in the pull "
                "request's description under a heading \"For people\", as a checklist, so whoever merges it sees them"
            )
        restack = info.get("restack") if isinstance(info.get("restack"), dict) else None
        if restack:
            target = (f"the pull request {values['pr_url']} — point it at `{restack['onto']}` with "
                      f"`gh pr edit {values['pr_url']} --base {restack['onto']}` and update it, do not open another"
                      if values["pr_url"] else f"the pull request, opened against `{restack['onto']}`")
            context.append(
                f"- This branch was stacked on {restack['parent']}'s branch, which is now merged into "
                f"`{restack['onto']}` (perhaps squashed), and it still carries {restack['parent']}'s commits. "
                f"Fetch, check that `git log {restack['upstream']}..HEAD` lists only this story's commits, then "
                f"run `git rebase --onto origin/{restack['onto']} {restack['upstream']}` and resolve any conflicts "
                "so that both sides' changes survive. Run the checks, review the rebased branch, and push it with "
                f"`--force-with-lease` pinned to the remote head you rebased from. Then {target}"
            )
        elif info.get("stacked_on"):
            below = next((s for s in self.state.load_stories() if s.id == info["stacked_on"]), None)
            below_pr = git_info(below).get("pr_url", "") if below is not None else ""
            context.append(
                f"- This branch is stacked on `{values['base_branch']}`, the branch of {info['stacked_on']}'s open "
                f"pull request {below_pr}. Open the pull request against `{values['base_branch']}`, not "
                f"`{self.base_branch()}`, so that it shows only this story's changes, and say at the top of its "
                f"description that it is stacked on {below_pr} and is merged after it"
            )
        if values["pr_url"] and info.get("rebase_onto"):
            context.append(
                f"- A pull request for this branch is already open: {values['pr_url']} — it conflicts with "
                f"`{info['rebase_onto']}`. Fetch, rebase the "
                f"branch onto `origin/{info['rebase_onto']}` and resolve the conflicts so that both sides' changes "
                "survive, run the checks, review the rebased branch, and push it with `--force-with-lease` "
                "pinned to the remote head you rebased from. Update that pull request, do not open another"
            )
        elif values["pr_url"]:
            context.append(
                f"- A pull request for this branch is already open: {values['pr_url']} — "
                "it was reworked after review comments; update that pull request, do not open another"
            )
        return (
            f"{prompt}\n\n## What is being shipped\n\n" + "\n".join(context) + "\n\n"
            "The story is implemented, committed on that branch and has passed pralph's review.\n"
            + self._waiting_instructions() +
            "\nEnd your answer with the URL of the pull request on a line of its own.\n"
        )

    def _waiting_instructions(self) -> str:
        bot = self.settings.review_bot
        if bot is None:
            return ("After each push, wait for the checks; fix every check that fails, run it again locally "
                    "and push again. Do not wait for reviewers or for the merge — pralph watches the pull request "
                    "itself.\n")
        return (
            f"After each push, wait for the checks and for the newest pull request comment by `{bot.author}`, "
            f"which reviews the pushed commit. Until every check passes and that comment contains "
            f"`{bot.passes_with}`, fix every failing check and every finding "
            "a change on this branch can fix, the minor ones too, review the fix locally and push again, "
            f"for at most {bot.max_rounds} rounds. A finding only a person can settle (a permission to confirm, "
            "a decision to make) is not fixed by code: name it in your answer.\n"
            "Do not wait for people's reviews or for the merge — pralph watches the pull request for those.\n"
        )

    def pr_for_branch(self, workdir: Path, branch: str) -> str:
        """The open pull request of a branch, if `gh` knows one."""
        pr = self._gh_json(["pr", "view", branch, "--json", "url,state"], workdir)
        return str(pr.get("url") or "") if isinstance(pr, dict) and pr.get("state") == "OPEN" else ""

    def record_shipped(self, story: Story, pr_url: str) -> None:
        info = dict(git_info(story))
        again = bool(info.get("pr_url"))
        info["pr_url"] = pr_url
        info.pop("rebase_onto", None)
        info.pop("restack", None)
        info.pop("ship_error", None)
        info.pop("ship_error_at", None)
        self._save_info(story, info)
        self.state.mark_story_status(
            story.id, StoryStatus.shipped, summary=f"Pull request: {pr_url}",
            extra={"pr_url": pr_url, "pr_updated": again},
        )

    def record_ship_failure(self, story: Story, error: str) -> None:
        info = dict(git_info(story))
        info["ship_error"] = error[:2000]
        info["ship_error_at"] = datetime.now().isoformat()
        self._save_info(story, info)
        self.state.notify_story_problem(story.id, "ship", info["ship_error"])

    # -- watching pull requests --

    def _gh(self, args: list[str], cwd: Path) -> str | None:
        if "gh-missing" in self._warned:
            return None
        try:
            proc = _run(["gh", *args], cwd, timeout=60)
        except FileNotFoundError:
            self._warn("gh-missing", "the GitHub CLI (gh) is not installed — pull requests cannot be watched")
            return None
        except subprocess.TimeoutExpired:
            return None
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip().splitlines()
            self._warn("gh:" + " ".join(args[:2]), f"gh {' '.join(args[:2])} failed: {detail[-1] if detail else '?'}")
            return None
        return proc.stdout

    def _gh_json(self, args: list[str], cwd: Path):
        out = self._gh(args, cwd)
        if out is None:
            return None
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return None

    def _inline_comments(self, pr_url: str, since: str) -> list[dict]:
        match = _GITHUB_PR_RE.match(pr_url)
        if not match:
            return []
        host, owner, repo, number = match.groups()
        args = ["api", f"repos/{owner}/{repo}/pulls/{number}/comments", "--paginate",
                "--jq", ".[] | {path, line, body, user: .user.login, created_at}"]
        if host != "github.com":
            args += ["--hostname", host]
        out = self._gh(args, self.root) or ""
        comments = []
        for line in out.splitlines():
            try:
                comment = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(comment, dict) and str(comment.get("created_at") or "") > since:
                comments.append(comment)
        return comments

    def _requested_changes(self, pr: dict, pr_url: str, since: str) -> tuple[str, str]:
        """Review feedback newer than ``since`` → (text for the rework, newest timestamp).

        Only a review that asks for changes sends a story back; comments that
        came with it are passed along.
        """
        reviews = [r for r in pr.get("reviews") or [] if isinstance(r, dict) and str(r.get("submittedAt") or "") > since]
        if not any(r.get("state") == "CHANGES_REQUESTED" for r in reviews):
            return "", since
        newest = max(str(r["submittedAt"]) for r in reviews)
        lines = ["# Changes requested on the pull request", "", pr_url, ""]
        for review in reviews:
            body = str(review.get("body") or "").strip()
            if body and review.get("state") in ("CHANGES_REQUESTED", "COMMENTED"):
                who = (review.get("author") or {}).get("login") or "reviewer"
                lines += [f"**{who}** ({str(review['state']).lower().replace('_', ' ')}):", "", body, ""]
        comments = self._inline_comments(pr_url, since)
        if comments:
            lines += ["## Comments on the code", ""]
            for c in comments:
                where = f"`{c.get('path')}:{c.get('line')}`" if c.get("line") else f"`{c.get('path')}`"
                lines.append(f"- {where} — {c.get('user') or 'reviewer'}: {str(c.get('body') or '').strip()}")
            newest = max(newest, max(str(c["created_at"]) for c in comments))
        return "\n".join(lines).strip() + "\n", newest

    @staticmethod
    def _needs_rebase(pr: dict, info: dict) -> bool:
        """The pull request conflicts with its base, and not with a base head it was already rebased onto."""
        return pr.get("mergeable") == "CONFLICTING" and bool(pr.get("baseRefOid")) \
            and pr["baseRefOid"] != info.get("rebased_onto")

    def _bot_verdict(self, story: Story, pr: dict, pr_url: str, since: str, info: dict) -> tuple[str, str, dict]:
        """The review bot's newest comment, if it is newer than ``since`` and does not pass the pull request.

        Returns (text for the rework, its timestamp, the git info with the round counted).
        """
        bot = self.settings.review_bot
        if bot is None:
            return "", since, info
        verdicts = [c for c in pr.get("comments") or [] if isinstance(c, dict)
                    and (c.get("author") or {}).get("login") == bot.author and str(c.get("createdAt") or "") > since]
        if not verdicts:
            return "", since, info
        newest = max(verdicts, key=lambda c: str(c["createdAt"]))
        body = str(newest.get("body") or "").strip()
        if bot.passes_with in body:
            return "", since, info
        rounds = int(info.get("review_bot_rounds") or 0)
        if rounds >= bot.max_rounds:
            self._warn(f"bot-rounds:{story.id}", f"{story.id}: {bot.author} still does not pass {pr_url} after "
                       f"{rounds} reworks — left to people")
            return "", since, info
        text = "\n".join([
            "# The review bot did not pass the pull request", "", pr_url, "",
            f"It passes a pull request with `{bot.passes_with}`. Its review of the last push:", "",
            body, "",
            "Fix every finding that a change on this branch can fix, the minor ones too. A finding only a person can "
            "settle (a permission to confirm, a decision to make) is not fixed by code: name it in your summary.",
        ])
        return text + "\n", str(newest["createdAt"]), {**info, "review_bot_rounds": rounds + 1}

    def _failed_checks(self, story: Story, pr: dict, pr_url: str, info: dict) -> tuple[str, dict]:
        """Checks that failed on the pushed head, if it was not sent back for them already.

        Returns (text for the rework, the git info with the head and the round recorded).
        """
        head = str(pr.get("headRefOid") or "")
        if not head or head == info.get("checks_failed_on"):
            return "", info
        failed = [c for c in pr.get("statusCheckRollup") or [] if isinstance(c, dict) and _check_failed(c)]
        if not failed:
            return "", info
        rounds = int(info.get("check_rounds") or 0)
        if rounds >= DEFAULT_CHECK_ROUNDS:
            self._warn(f"check-rounds:{story.id}", f"{story.id}: checks still fail on {pr_url} after "
                       f"{rounds} reworks — left to people")
            return "", info
        lines = ["# Checks failed on the pull request", "", pr_url, "",
                 f"These checks failed on the pushed commit `{head[:12]}`:", ""]
        for check in failed:
            name = check.get("name") or check.get("context") or "check"
            outcome = str(check.get("conclusion") or check.get("state") or "").lower()
            url = check.get("detailsUrl") or check.get("targetUrl") or ""
            lines.append(f"- **{name}** ({outcome}) {url}".rstrip())
            log = self._check_log(pr_url, url)
            if log:
                lines += ["", "```", log, "```", ""]
        lines += ["", "Find the cause of every failure and fix it on this branch, then run the same check locally. "
                  "A failure only a person can settle (a secret, a permission, a flaky service outside this "
                  "repository) is not fixed by code: name it in your summary."]
        return "\n".join(lines) + "\n", {**info, "checks_failed_on": head, "check_rounds": rounds + 1}

    def _check_log(self, pr_url: str, details_url: str) -> str:
        """The tail of a failed GitHub Actions job's log, if the check is one."""
        job = _ACTIONS_JOB_RE.search(details_url)
        match = _GITHUB_PR_RE.match(pr_url)
        if not job or not match:
            return ""
        host, owner, repo, _ = match.groups()
        repo_ref = f"{owner}/{repo}" if host == "github.com" else f"{host}/{owner}/{repo}"
        out = self._gh(["run", "view", "--job", job.group(1), "--log-failed", "-R", repo_ref], self.root) or ""
        return "\n".join(out.strip().splitlines()[-_CHECK_LOG_LINES:])

    def _rerun_silent_bot(self, story: Story, pr: dict, pr_url: str, info: dict) -> None:
        """Run the review bot's check again, once per head, when it finished on the last push without a verdict."""
        bot = self.settings.review_bot
        head = str(pr.get("headRefOid") or "")
        if bot is None or not bot.check or not head:
            return
        pushed = _last_push(pr)
        if any((c.get("author") or {}).get("login") == bot.author and str(c.get("createdAt") or "") > pushed
               for c in pr.get("comments") or [] if isinstance(c, dict)):
            return
        finished = [c for c in pr.get("statusCheckRollup") or [] if isinstance(c, dict)
                    and c.get("name") == bot.check and str(c.get("status") or "").upper() == "COMPLETED"]
        if not finished or not all(_seconds_since(c.get("completedAt")) >= BOT_SILENCE_GRACE for c in finished):
            return
        if info.get("bot_rerun_for") == head:
            self._warn(f"bot-silent:{story.id}", f"{story.id}: {bot.author} posted no review of {pr_url}'s last push, "
                       "even after a re-run — left to people")
            return
        run = _ACTIONS_RUN_RE.search(str(finished[-1].get("detailsUrl") or ""))
        match = _GITHUB_PR_RE.match(pr_url)
        if not run or not match:
            return
        host, owner, repo, _ = match.groups()
        repo_ref = f"{owner}/{repo}" if host == "github.com" else f"{host}/{owner}/{repo}"
        if self._gh(["run", "rerun", run.group(1), "-R", repo_ref], self.root) is None:
            return
        self._echo(click.style(f"  [git] {story.id}: {bot.author} posted no review of the last push — "
                               f"re-running {bot.check}", fg="cyan"))
        self._save_info(story, {**info, "bot_rerun_for": head})

    def _approvals(self, pr: dict) -> int | None:
        """How many people approved the pull request; None while someone's last word asks for changes."""
        if pr.get("reviewDecision") in ("CHANGES_REQUESTED", "REVIEW_REQUIRED"):
            return None
        bot = self.settings.review_bot.author if self.settings.review_bot else ""
        last: dict[str, str] = {}
        for review in sorted((r for r in pr.get("reviews") or [] if isinstance(r, dict)),
                             key=lambda r: str(r.get("submittedAt") or "")):
            who = (review.get("author") or {}).get("login") or ""
            if who != bot and review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                last[who] = review["state"]
        if "CHANGES_REQUESTED" in last.values():
            return None
        return sum(1 for state in last.values() if state == "APPROVED")

    def _bot_passed(self, story: Story, pr: dict, pr_url: str, merge: AutoMerge) -> bool:
        """The review bot's newest comment on the last push passes it: its mark, or a high enough score."""
        bot = self.settings.review_bot
        assert bot is not None
        pushed = _last_push(pr)
        verdicts = [c for c in pr.get("comments") or [] if isinstance(c, dict)
                    and (c.get("author") or {}).get("login") == bot.author and str(c.get("createdAt") or "") > pushed]
        if not verdicts:
            return False  # the bot has not reviewed the last push yet
        body = str(max(verdicts, key=lambda c: str(c["createdAt"])).get("body") or "")
        if merge.min_score is None:
            return bot.passes_with in body
        score = review_score(body, merge.score_pattern)
        if score is None:
            self._warn(f"merge-no-score:{story.id}", f"{story.id}: no score in {bot.author}'s review of {pr_url} — not merged")
            return False
        return score >= merge.min_score

    def _merge_ready(self, story: Story, pr: dict, pr_url: str) -> bool:
        """auto_merge is on and every condition of it holds (see ``AutoMerge``)."""
        merge = self.settings.auto_merge
        if merge is None:
            return False
        if for_people(story):
            self._warn(f"merge-for-people:{story.id}", f"{story.id}: {pr_url} has steps for people — merging is up to you")
            return False
        info = git_info(story)
        if info.get("stacked_on") or info.get("restack"):
            below = info.get("stacked_on") or info["restack"].get("parent")
            self._warn(f"merge-stacked:{story.id}", f"{story.id}: {pr_url} is stacked on {below}'s pull request — "
                       "not merged until it is rebased onto the base branch")
            return False
        if merge.require_bot and self.settings.review_bot is None:
            self._warn("merge-no-bot", "auto_merge requires the review bot, but no review_bot is configured — merging is up to you")
            return False
        if not merge.require_bot and merge.min_approvals == 0:
            self._warn("merge-no-check", "auto_merge with no approvals and no review bot would merge anything — merging is up to you")
            return False
        if pr.get("mergeStateStatus") != "CLEAN":
            return False  # draft, conflicting, behind, checks not green, or blocked by the branch rules
        approvals = self._approvals(pr)
        if approvals is None or approvals < merge.min_approvals:
            return False
        return not merge.require_bot or self._bot_passed(story, pr, pr_url, merge)

    def _merge(self, story: Story, pr_url: str) -> bool:
        """Merge the pull request; True once GitHub says it is merged."""
        merge = self.settings.auto_merge
        assert merge is not None
        self._echo(click.style(f"  [git] {story.id}: {merge_condition(merge, self.settings.review_bot)} — merging {pr_url}",
                               fg="cyan"))
        if self._gh(["pr", "merge", pr_url, f"--{merge.method}"], self.root) is None:
            return False
        pr = self._gh_json(["pr", "view", pr_url, "--json", "state"], self.root)
        return isinstance(pr, dict) and pr.get("state") == "MERGED"

    def _branch_merged(self, info: dict) -> bool:
        """Is everything on the story's branch in the base branch (also after a squash merge)?"""
        branch = info.get("branch") or ""
        if not branch or not git_ok(self.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
            return False
        worktree = info.get("worktree")
        try:
            if worktree and Path(worktree).is_dir():
                if self._dirty(Path(worktree)):
                    return False  # work that was never committed is not merged
            elif git(self.root, "branch", "--show-current") == branch and self._dirty(self.root):
                return False
            if info.get("start") and git(self.root, "rev-parse", branch) == info["start"]:
                # Nothing was ever committed on it: that is not a merge, it is missing work.
                self._warn(f"empty:{branch}", f"branch {branch} has no commits — its story was not committed")
                return False
            base = info.get("base") or self.base_branch()
            self._fetch(base)
            start = self._start_point(base)
            if git_ok(self.root, "merge-base", "--is-ancestor", branch, start):
                return True
            # Squash or rebase merge: merging the branch would change nothing.
            merged_tree = git(self.root, "merge-tree", "--write-tree", start, branch).splitlines()[0]
            return merged_tree == git(self.root, "rev-parse", f"{start}^{{tree}}")
        except (GitError, IndexError):
            return False

    def _retire(self, story: Story) -> None:
        """A merged story no longer needs its worktree."""
        worktree = git_info(story).get("worktree")
        if not worktree or not Path(worktree).is_dir():
            return
        try:
            git(self.root, "worktree", "remove", worktree)
        except GitError as e:
            self._echo(click.style(f"  [git] kept the worktree {worktree} ({e})", fg="yellow"))

    def refresh(self) -> list[tuple[str, str, str, str]]:
        """Look at every waiting story's pull request or branch and record what happened.

        Returns (story ID, old status, new status, note) for each change.
        """
        changes: list[tuple[str, str, str, str]] = []

        def mark(story: Story, status: StoryStatus, note: str, **extra) -> None:
            changes.append((story.id, story.status.value, status.value, note))
            self.state.mark_story_status(story.id, status, summary=note, extra=extra)

        for story in self.state.load_stories():
            info = git_info(story)
            pr_url = info.get("pr_url") or ""
            if story.status == StoryStatus.merged:
                self._retire(story)  # merged as far as the tracker knows: the worktree is done with
                continue
            if story.status == StoryStatus.shipped and pr_url:
                pr = self._gh_json(
                    ["pr", "view", pr_url, "--json", "state,reviews,comments,url,mergeable,baseRefName,baseRefOid,"
                     "headRefOid,statusCheckRollup,commits"
                     + (",reviewDecision,mergeStateStatus" if self.settings.auto_merge else "")], self.root)
                if isinstance(pr, dict):
                    if pr.get("state") == "MERGED":
                        mark(story, StoryStatus.merged, f"Pull request merged: {pr_url}", pr_url=pr_url)
                        self._retire(story)
                    elif pr.get("state") == "CLOSED":
                        mark(story, StoryStatus.skipped, f"Pull request closed without a merge: {pr_url}",
                             reason=f"The pull request {pr_url} was closed without being merged.")
                    else:
                        since = str(info.get("pr_feedback_at") or "")
                        feedback, newest = self._requested_changes(pr, pr_url, since)
                        note = f"Changes requested on {pr_url}"
                        if not feedback and self._merge_ready(story, pr, pr_url):
                            # Meets auto_merge (with min_score possibly below the bot's pass mark): merged, not reworked.
                            if self._merge(story, pr_url):
                                mark(story, StoryStatus.merged, f"Pull request merged by pralph: {pr_url}", pr_url=pr_url)
                                self._retire(story)
                            continue
                        if not feedback:
                            feedback, newest, info = self._bot_verdict(story, pr, pr_url, since, info)
                            note = f"The review bot did not pass {pr_url}"
                        failed, info = self._failed_checks(story, pr, pr_url, info)
                        if failed:
                            note = f"{note}; checks failed" if feedback else f"Checks failed on {pr_url}"
                            feedback = "\n".join(part for part in (feedback, failed) if part)
                        if feedback:
                            self.state.write_review_feedback(story.id, feedback)
                            self._save_info(story, {**info, "pr_feedback_at": newest})
                            mark(story, StoryStatus.rework, note, pr_url=pr_url)
                        elif self._needs_rebase(pr, info):
                            base = str(pr.get("baseRefName") or info.get("base") or self.base_branch())
                            self._save_info(story, {**info, "rebase_onto": base, "rebased_onto": pr["baseRefOid"]})
                            note = f"{pr_url} conflicts with {base}: rebasing"
                            changes.append((story.id, story.status.value, StoryStatus.implemented.value, note))
                            self.state.mark_story_status(story.id, StoryStatus.implemented, summary=note,
                                                         extra={"pr_url": pr_url}, next_step="ship")
                        else:
                            self._rerun_silent_bot(story, pr, pr_url, info)
                    continue
            # No pull request to ask (or no gh): the branch itself tells.
            if story.status in (StoryStatus.shipped, StoryStatus.implemented) and info.get("branch") \
                    and not info.get("stacked_on"):
                if self._branch_merged(info):
                    mark(story, StoryStatus.merged, f"Branch {info['branch']} is merged into {info.get('base') or self.base_branch()}")
                    self._retire(story)
        self._restack(changes)
        return changes

    def _restack(self, changes: list[tuple[str, str, str, str]]) -> None:
        """Stories stacked on a pull request that is merged now move onto its base; on a closed one, to a person."""
        by_id = {s.id: s for s in self.state.load_stories()}
        for story in by_id.values():
            info = git_info(story)
            below = by_id.get(info.get("stacked_on") or "")
            if below is None or story.status in (StoryStatus.merged, *_NO_CODE):
                continue
            if below.status == StoryStatus.merged:
                onto = git_info(below).get("base") or self.base_branch()
                upstream = self._stack_upstream(info, git_info(below))
                moved = {k: v for k, v in info.items() if k not in ("stacked_on", "rebase_onto")}
                self._save_info(story, {**moved, "base": onto,
                                        "restack": {"onto": onto, "upstream": upstream, "parent": below.id}})
                note = f"{below.id} is merged: moving {info.get('branch')} onto {onto}"
                if story.status == StoryStatus.shipped and info.get("pr_url"):
                    changes.append((story.id, story.status.value, StoryStatus.implemented.value, note))
                    self.state.mark_story_status(story.id, StoryStatus.implemented, summary=note,
                                                 extra={"pr_url": info["pr_url"]}, next_step="ship")
                else:
                    self._echo(click.style(f"  [git] {story.id}: {note} when it ships", fg="cyan"))
            elif below.status in _NO_CODE and story.status != StoryStatus.needs_human:
                reason = (f"It is stacked on {below.id}'s branch {git_info(below).get('branch')}, whose pull request "
                          f"was closed without a merge. Rebase {info.get('branch')} onto {self.base_branch()} "
                          "without that work, or close it.")

                def pause(s: Story) -> None:
                    s.metadata["needs_human"] = {"reason": reason, "at": datetime.now().isoformat()}
                    s.metadata["git"] = {k: v for k, v in info.items() if k != "stacked_on"}

                self.state.update_story(story.id, pause, notify=False)
                changes.append((story.id, story.status.value, StoryStatus.needs_human.value, reason))
                self.state.mark_story_status(story.id, StoryStatus.needs_human, summary=reason, extra={"reason": reason})

    def _stack_upstream(self, info: dict, below: dict) -> str:
        """The newest commit of the story below that this branch carries: where its own commits begin."""
        branch = info.get("branch") or ""
        found: list[str] = []
        for ref in (f"refs/heads/{below.get('branch')}", f"refs/remotes/origin/{below.get('branch')}"):
            if below.get("branch") and git_ok(self.root, "rev-parse", "--verify", "--quiet", ref):
                try:
                    found.append(git(self.root, "merge-base", branch, ref))
                except GitError:
                    pass
        if info.get("start") and git_ok(self.root, "merge-base", "--is-ancestor", info["start"], branch):
            found.append(info["start"])
        if not found:
            return str(info.get("start") or "")
        return max(found, key=lambda sha: int(git(self.root, "rev-list", "--count", sha)))

    def sleep(self) -> None:
        self._sleep(self.settings.poll_interval)

