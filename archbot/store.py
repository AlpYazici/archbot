"""The live state in the one database file (`settings.db_path`): jobs, the
review queue, runtime settings and the repo registry. Restart-safe.

One job per (issue, repo): job ids are `"{issue_id}:{repo_key}"` for
repo-bound jobs and plain `issue_id` for the repo-less placeholder (see
engine.phases.REPO_WAIT), so a multi-repo issue holds several rows sharing one
issue_id. The Job JSON in `data` is the source of truth; the columns next to
it (`project` among them) are copies for queries, written on every save.

`settings` holds the runtime state that is not a job, as JSON values: the
pause switch `paused`, the poller's `poll.jira` / `poll.github.<owner/name>`,
the Slack backfill progress `slack.backfill` (slack_socket.py), the
work-cap overrides `limit:<scope>:<key>` (limits.py), the agent
accounts' `account:<label>:cooling` / `account:<label>:limits` (accounts.py)
and the baseline verify results `verify.base:<repo>:<sha>:<digest>` (engine/baseline.py;
pruned by housekeeping.py by their `updated_at`).
`repos` is the repo registry (repos.py).

The same file holds the factory's history (eventstore/); every user opens
its own connection with `connect()` — WAL and a busy timeout, so concurrent
connections and processes (the scheduler) wait instead of failing.

sqlite3 is synchronous, so calls are dispatched to a thread. Access is
serialized with an asyncio lock — job volume here is tiny (a handful of issues),
so simplicity beats a full async driver.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import GitHubEvent, Job, Phase, utcnow
from .project_scope import INSTANCE, scoped

# Seconds a connection waits for another one's write lock before failing.
_BUSY_TIMEOUT = 30

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id         TEXT PRIMARY KEY,
    issue_id   TEXT NOT NULL,
    repo       TEXT,
    phase      TEXT NOT NULL,
    tier       TEXT,
    pr_url     TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    data       TEXT NOT NULL,           -- the Job (JSON), the source of truth
    project    TEXT NOT NULL DEFAULT '' -- the job's project ('' = the installation's own)
);
CREATE INDEX IF NOT EXISTS idx_jobs_issue_id ON jobs (issue_id);
CREATE INDEX IF NOT EXISTS idx_jobs_phase ON jobs (phase);
CREATE INDEX IF NOT EXISTS idx_jobs_updated_at ON jobs (updated_at);
CREATE INDEX IF NOT EXISTS idx_jobs_project ON jobs (project);

-- Mandatory reviews waiting for their turn: one entry per PR, the latest
-- event wins; processed one at a time (engine.process_reviews).
CREATE TABLE IF NOT EXISTS review_queue (
    pr        TEXT PRIMARY KEY,     -- owner/name#number
    repo_key  TEXT NOT NULL,
    event     TEXT NOT NULL,        -- the latest GitHubEvent of the PR (JSON)
    reason    TEXT,                 -- what it waits for; NULL = its turn is next
    queued_at TEXT NOT NULL
);

-- Runtime state that is not a job (see the module docstring for the keys).
CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,       -- JSON
    updated_at TEXT NOT NULL
);

-- The repo registry (repos.py): one RepoConfig per key.
CREATE TABLE IF NOT EXISTS repos (
    key        TEXT PRIMARY KEY,
    data       TEXT NOT NULL,       -- RepoConfig (JSON)
    updated_at TEXT NOT NULL
);
"""


def connect(path: str) -> sqlite3.Connection:
    """A connection to the database file with the live-state tables: WAL
    (readers never block the writer), a busy timeout (writers wait for each
    other), rows by column name."""
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=_BUSY_TIMEOUT, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    return conn


class JobStore:
    def __init__(self, path: str):
        self._conn = connect(path)
        self._lock = asyncio.Lock()

    async def get(self, job_id: str) -> Job | None:
        async with self._lock:
            row = await asyncio.to_thread(
                lambda: self._conn.execute(
                    "SELECT data FROM jobs WHERE id = ?", (job_id,)
                ).fetchone()
            )
        return Job.model_validate_json(row["data"]) if row else None

    async def get_for_issue(self, issue_id: str) -> list[Job]:
        """All jobs of an issue (one per repo), ordered by id for determinism."""
        async with self._lock:
            rows = await asyncio.to_thread(
                lambda: self._conn.execute(
                    "SELECT data FROM jobs WHERE issue_id = ? ORDER BY id", (issue_id,)
                ).fetchall()
            )
        return [Job.model_validate_json(r["data"]) for r in rows]

    async def save(self, job: Job) -> None:
        """Insert or update the job; one without a project gets the project
        in scope (project_scope.scope)."""
        if not job.project and scoped() not in (None, INSTANCE):
            job.project = scoped()
        job.updated_at = utcnow()
        await self._exec(
            "INSERT INTO jobs (id, issue_id, repo, phase, tier, pr_url, created_at, "
            "updated_at, data, project) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET issue_id=excluded.issue_id, "
            "repo=excluded.repo, phase=excluded.phase, tier=excluded.tier, "
            "pr_url=excluded.pr_url, created_at=excluded.created_at, "
            "updated_at=excluded.updated_at, data=excluded.data, project=excluded.project",
            (job.id, job.issue_id, job.repo_key, job.phase.value, job.tier, job.pr_url,
             job.created_at.isoformat(), job.updated_at.isoformat(), job.model_dump_json(),
             job.project),
        )

    async def list_active(self) -> list[Job]:
        terminal = (Phase.DONE.value, Phase.ERROR.value)
        async with self._lock:
            rows = await asyncio.to_thread(
                lambda: self._conn.execute(
                    "SELECT data FROM jobs WHERE phase NOT IN (?, ?)", terminal
                ).fetchall()
            )
        return [Job.model_validate_json(r["data"]) for r in rows]

    async def list_all(self, phase: Phase | None = None, repo: str | None = None,
                       project: str | None = None) -> list[Job]:
        """Jobs, newest first — all of them, or those in `phase` / of `repo` /
        of `project`."""
        sql, args = "SELECT data FROM jobs WHERE 1=1", []
        if phase:
            sql += " AND phase = ?"
            args.append(phase.value)
        if repo:
            sql += " AND repo = ?"
            args.append(repo)
        if project:
            sql += " AND project = ?"
            args.append(project)
        rows = await self._rows(sql + " ORDER BY updated_at DESC", tuple(args))
        return [Job.model_validate_json(r["data"]) for r in rows]

    async def delete(self, job_id: str) -> None:
        await self._exec("DELETE FROM jobs WHERE id = ?", (job_id,))

    async def delete_for_issue(self, issue_id: str) -> None:
        await self._exec("DELETE FROM jobs WHERE issue_id = ?", (issue_id,))

    async def _exec(self, sql: str, args: tuple = ()) -> int:
        async with self._lock:
            def go() -> int:
                # Commit, or roll back on an error: an open transaction would
                # lock the shared file for every other connection.
                with self._conn:
                    return self._conn.execute(sql, args).rowcount
            return await asyncio.to_thread(go)

    async def _rows(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        async with self._lock:
            return await asyncio.to_thread(lambda: self._conn.execute(sql, args).fetchall())

    # ---------------- review queue ----------------

    async def queue_review(self, pr: str, repo_key: str, event: GitHubEvent) -> None:
        """Queue a PR's review, or replace its queued event (the entry keeps
        its place in the queue)."""
        await self._exec(
            "INSERT INTO review_queue (pr, repo_key, event, reason, queued_at) "
            "VALUES (?, ?, ?, NULL, ?) ON CONFLICT(pr) DO UPDATE SET "
            "repo_key=excluded.repo_key, event=excluded.event",
            (pr, repo_key, event.model_dump_json(), utcnow().isoformat()),
        )

    async def review_queue(self) -> list[dict]:
        """Queued reviews, oldest first: {pr, repo_key, event, reason, queued_at}."""
        rows = await self._rows("SELECT * FROM review_queue ORDER BY queued_at, rowid")
        return [{**dict(r), "event": GitHubEvent.model_validate_json(r["event"])} for r in rows]

    async def drop_review(self, pr: str) -> bool:
        return await self._exec("DELETE FROM review_queue WHERE pr = ?", (pr,)) > 0

    async def set_review_reason(self, pr: str, reason: str | None) -> None:
        await self._exec("UPDATE review_queue SET reason = ? WHERE pr = ?", (reason, pr))

    # ---------------- settings ----------------

    async def get_setting(self, key: str) -> Any:
        """The setting's value, or None when it is not set."""
        rows = await self._rows("SELECT value FROM settings WHERE key = ?", (key,))
        return json.loads(rows[0]["value"]) if rows else None

    async def set_setting(self, key: str, value: Any) -> None:
        await self._exec(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(value), utcnow().isoformat()),
        )

    async def delete_setting(self, key: str) -> None:
        await self._exec("DELETE FROM settings WHERE key = ?", (key,))

    async def list_settings(self, prefix: str) -> dict[str, Any]:
        """{key: value} of every setting whose key starts with `prefix`."""
        rows = await self._rows(
            "SELECT key, value FROM settings WHERE substr(key, 1, ?) = ? ORDER BY key",
            (len(prefix), prefix),
        )
        return {r["key"]: json.loads(r["value"]) for r in rows}

    async def settings_before(self, prefix: str, before: datetime) -> list[str]:
        """The keys starting with `prefix` last written before `before`."""
        rows = await self._rows(
            "SELECT key FROM settings WHERE substr(key, 1, ?) = ? AND updated_at < ? ORDER BY key",
            (len(prefix), prefix, before.isoformat()),
        )
        return [r["key"] for r in rows]

    def close(self) -> None:
        self._conn.close()
