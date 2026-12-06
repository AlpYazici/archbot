"""The engine's kernel: construction and shared state (settings, stores, clients, the
per-issue locks, background tasks), the project in scope (registry, profile, policy,
instance, its repos) and the installation's alerts. Every part builds on it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime

from .. import policy as pol
from .. import project_scope
from ..accounts import AccountPool
from ..agent_process import RunHandle
from ..agent_runner import AgentRunner
from ..assistant import Assistant
from ..config import RepoConfig, Settings
from ..confluence_client import ConfluenceClient
from ..eventstore import EventStore
from ..github import GitHubClient, repo_slug
from ..instance import InstanceConfig
from ..jira_client import JiraClient
from ..job_worktrees import WorktreeSandbox
from ..models import TriggerEvent
from ..profile import Profile
from ..profile_messages import MessagesProfile
from ..projects import Projects
from ..repos import RepoRegistry
from ..slack import SlackHub
from ..store import JobStore
from ..tracker import Tracker
from ..verifier import run_verify


class EngineCore:
    """Construction, shared state and the project in scope."""

    def __init__(
        self,
        settings: Settings,
        store: JobStore | None = None,
        registry: RepoRegistry | None = None,
        sandbox=None,
        runner: AgentRunner | None = None,
        github: GitHubClient | None = None,
        tracker_factory: Callable[[], Tracker] | None = None,
        events: EventStore | None = None,
        confluence_factory=None,
        projects: Projects | None = None,
    ):
        self.settings = settings
        self.projects = projects or Projects.open(settings)
        self.events = events or EventStore(settings.db_path)
        self.slack = SlackHub(self)
        self.assistant = Assistant(self)
        self.store = store or JobStore(settings.db_path)
        self.registry = registry or RepoRegistry.load(settings)
        self.sandbox = sandbox or WorktreeSandbox(settings, self.projects)
        self.runner = runner or AgentRunner(settings, self.projects)
        # The agent account pool: persisted cool-downs and utilization snapshots,
        # account events to the event store. The runner draws every run's account from it.
        self.accounts = AccountPool(lambda: self.projects.instance_config, self.settings.runtime,
                                    self.store, self.events)
        self.runner.accounts = self.accounts
        self.runner.session_cost = self.events.session_cost
        self.accounts.on_event = self._account_alert
        self.github = github or GitHubClient(settings)
        self.tracker_factory: Callable[[], Tracker] = (
            tracker_factory or (lambda: JiraClient(settings, projects=self.projects)))
        self.confluence_factory = confluence_factory or (lambda: ConfluenceClient(settings))
        self._locks: dict[str, asyncio.Lock] = {}
        # Dedup a comment redelivered within a short window (same text, no id
        # match yet) — see _seen_comment.
        self._recent_comment: dict[str, tuple[str, float]] = {}
        # Mid-run steering: live run registrations + comments waiting to be fed
        # into an interrupted run (both keyed by issue id).
        self._running: dict[str, RunHandle] = {}
        # Job ids inside a steerable phase (`steered_run`), live run or not:
        # a comment arriving BETWEEN two runs of the phase (e.g. while a
        # result is being recorded) must still be queued as steering, not
        # parked behind the phase's own lock until the phase ends.
        self._steerable: set[str] = set()
        # Jobs stopped (from the dashboard, or the bot taken off the sub-task)
        # → why: their live run is killed and no further run of the phase
        # starts (see steered_run / _steer_loop).
        self._stopped: dict[str, str] = {}
        # Events per issue holding or waiting for its lock (handle): the lock
        # is evicted only when none is left.
        self._lock_users: dict[str, int] = {}
        # Deliveries being handled now (`_handle`): a copy arriving meanwhile is skipped.
        self._inflight: set[str] = set()
        # One suggestion acceptance at a time (insights.accept): never filed twice.
        self.accepting = asyncio.Lock()
        # Queued steering per job: (masked body, TriggerEvent.origin).
        self._steer: dict[str, list[tuple[str, str]]] = {}
        # Verify gate (verifier.run_verify); attribute so tests can script it.
        self.verify_runner = run_verify
        # Worktrees a failed verify loop wants to survive their context manager
        # (persisted mode): a retry then resumes with the fix attempts in place.
        self._keep_worktree: set[str] = set()

        # Work queues (engine/queues.py). Admission + reservation is
        # atomic under `_admit_lock`; reviews run one at a time under
        # `_review_lock`. `submit` hands a dequeued start on (`start` /
        # `start_inline`); an engine with neither (CLI tools) never starts
        # queued work.
        self._admit_lock = asyncio.Lock()
        self._review_lock = asyncio.Lock()
        self._reviews_pending = False
        self.submit = None
        self._inline_starts: list[TriggerEvent] = []
        self._disk_alerted = False      # the disk brake's alert, once per shortage
        self._tasks: set[asyncio.Task] = set()

    @property
    def registry(self) -> RepoRegistry:
        return self._registry

    @registry.setter
    def registry(self, registry: RepoRegistry) -> None:
        """Repos registered in memory without a project belong to the first one."""
        registry.adopt(self.projects.keys()[0])
        self._registry = registry

    # The configuration of the project in scope (project_scope.scope), read off
    # its active revision on every access: an edit (dashboard, CLI, import)
    # applies without a restart.
    @property
    def profile(self) -> Profile:
        return self.projects.profile

    @property
    def policy(self) -> pol.Policy:
        return self.projects.policy

    @property
    def instance(self) -> InstanceConfig:
        """The installation's configuration (timezone, global caps, accounts,
        Slack recording), read the same way."""
        return self.projects.instance_config

    def project_key(self) -> str:
        """The key of the project in scope (the only one without a scope)."""
        return self.projects.project().project

    def project_repos(self) -> list[RepoConfig]:
        """The registered repos of the project in scope."""
        return self.registry.for_project(self.project_key())

    def _lock(self, issue_id: str) -> asyncio.Lock:
        return self._locks.setdefault(issue_id, asyncio.Lock())

    def issue_busy(self, issue_id: str) -> bool:
        """An event of the issue holds its lock or waits for it."""
        return bool(self._lock_users.get(issue_id))

    def repo_by_slug(self, slug: str) -> RepoConfig | None:
        return next((r for r in self.registry.repos if repo_slug(r.remote) == slug), None)

    def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        self.store.close()
        self.events.close()

    async def _account_alert(self, kind: str, payload: dict) -> None:
        """An agent account at its switch point or its limit: an `account_limit`
        alert in every project's channel (the pool is the installation's)."""
        if kind not in ("archbot.account_threshold", "archbot.account_cooling"):
            return
        until = datetime.fromisoformat(payload["until"]).astimezone(self.accounts.tz)
        blocked = await self.accounts.blocked()
        for key in self.projects:
            with project_scope.scope(key):
                m = self.profile.messages
                what = (m.account_threshold.format(window=payload.get("window"))
                        if kind == "archbot.account_threshold" else m.account_limit_hit)
                text = m.account_rests.format(account=payload["account"], what=what,
                                              until=f"{until:%Y-%m-%d %H:%M}",
                                              runtime=self.settings.runtime.title)
                await self.slack.alert("account_limit", f"{text} {m.account_none_left}" if blocked else text)

    async def installation_alert(self, kind: str, text: Callable[[MessagesProfile], str]) -> None:
        """An alert about the installation (the disk, the polling): in every
        project's channel that wants its kind, `text` of its `[messages]`."""
        for key in self.projects:
            with project_scope.scope(key):
                await self.slack.alert(kind, text(self.profile.messages))

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task
