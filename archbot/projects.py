"""The projects: each one's configuration is a versioned file set in
`harness_revisions` (harness.py) — profile.toml, policy.toml,
analysis-format.toml and its harness — under its key; next to them the
installation's own file set under the reserved key `instance`
(instance.toml, guidance.md, agents.toml). An installation runs one project
or several; `create(key, name)` adds one from the package's default profile.

`Projects(db, seed_dir, instance_dir)` prepares the table once per process:
an empty one is seeded from the profile directory (`ARCHBOT_PROFILE_DIR`;
the project is keyed by its profile's `name`, rev 1, author `seed`), a
missing instance file set from `instance_dir` (`ARCHBOT_INSTANCE_DIR`, else
the package's `default_instance/`). After that the directories are never
read again: the database is the source of truth, edited through the API
(dashboard, `archbot harness`, `archbot project import`).
`Projects.open(settings)` is the registry of a Settings' database and
directories: the server, the engine and the CLI build one and hand it to
what reads the configuration.

Which file set a reader works in is the scope (project_scope.py:
`with scope(key):` at the entry points, the Assistant and the Slack runs
under INSTANCE); readers ask `current()` (the file set in scope — the
harness, guidance and roles) or `project()` (the project in scope —
profile and policy; `profile` / `policy` read its active revision's).
Without a scope both answer with the only project — with several projects
that is ambiguous and fails closed (`ProjectScopeError`); under the
instance's, `current()` is the instance's file set and `project()` the only
project. `instance_config` is the installation's
`instance.toml`, `tracker_keys()` every project's tracker keys. Every read
asks the database for the active revision: an edit applies without a
restart, and several registries over one database agree.

A tracker issue belongs to the project whose `[tracker] project_keys` holds
its key's prefix (`for_issue`); the keys are unique across the projects (a
write that breaks it is refused, harness.py).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from pathlib import Path

from .config import RepoConfig, Settings
from .harness import PROFILE, Harness, HarnessError, open_db, read_dir
from .instance import DEFAULT_INSTANCE_DIR, InstanceConfig
from .policy import Policy
from .profile import DEFAULT_PROFILE_DIR, Profile, parse_profile
from .project_scope import INSTANCE, ProjectScopeError, scoped
from .repos import register_missing

log = logging.getLogger(__name__)

# A new project's key: what `create` accepts (INSTANCE is reserved).
KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


class Projects:
    """The projects in the database file `db`; thread-safe."""

    def __init__(self, db: str, seed_dir: str | Path,
                 instance_dir: str | Path = DEFAULT_INSTANCE_DIR):
        self._db = db
        self._seed_dir = Path(seed_dir)
        self._instance_dir = Path(instance_dir)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._harness: dict[str, Harness] = {}
        self._seed: dict[str, str] | None = None

    @classmethod
    def open(cls, settings: Settings) -> Projects:
        """The registry of `settings`' database, seeded from its profile and
        instance directories (else the package's defaults)."""
        return cls(settings.db_path, settings.profile_dir or DEFAULT_PROFILE_DIR,
                   settings.instance_dir or DEFAULT_INSTANCE_DIR)

    def keys(self) -> list[str]:
        """The project keys (the instance's aside)."""
        with self._lock:
            return [r[0] for r in self._open().execute(
                "SELECT DISTINCT project FROM harness_revisions WHERE project != ? "
                "ORDER BY project", (INSTANCE,))]

    def __iter__(self):
        """Iterating the registry gives its project keys."""
        return iter(self.keys())

    def get(self, key: str) -> Harness:
        """A project's revisions, or the instance's (KeyError for an unknown key)."""
        if key != INSTANCE and key not in self.keys():
            raise KeyError(f"unknown project {key!r}")
        self._open()
        return self._get(key)

    def instance(self) -> Harness:
        """The installation's file set."""
        return self.get(INSTANCE)

    def current(self) -> Harness:
        """The file set in scope (a project's or the instance's); none in
        scope: the only project (ProjectScopeError with several)."""
        key = scoped()
        return self.get(key) if key else self.project()

    def project(self) -> Harness:
        """The project in scope; with none — or the instance's — in scope,
        the only project. Several projects and none in scope:
        ProjectScopeError."""
        key = scoped()
        if key and key != INSTANCE:
            return self.get(key)
        keys = self.keys()
        if len(keys) != 1:
            raise ProjectScopeError(f"{len(keys)} projects ({', '.join(keys)}) and none named: "
                                    "`project` is required")
        return self._get(keys[0])

    @property
    def profile(self) -> Profile:
        """The `profile.toml` (+ `analysis-format.toml`) of the project in scope."""
        return self.project().active().profile

    @property
    def policy(self) -> Policy:
        """The `policy.toml` of the project in scope (risk classes, limits, forbidden paths)."""
        return self.project().active().policy

    @property
    def instance_config(self) -> InstanceConfig:
        """The installation's `instance.toml` (timezone, Slack recording,
        schedule, global limits, accounts)."""
        return self.instance().active().instance

    def tracker_keys(self) -> list[str]:
        """The tracker project keys every project lists (`[tracker]
        project_keys`), each once: the poller watches them, `doctor` checks access."""
        keys = (k for p in self.keys() for k in self._get(p).active().profile.tracker.project_keys)
        return list(dict.fromkeys(keys))

    def for_issue(self, issue_key: str | None) -> str | None:
        """The project of a tracker issue (`PROJ-12`): the one whose
        `[tracker] project_keys` holds its prefix. No project lists it (or
        the key is unknown): the only project when there is exactly one,
        else None (the issue is not routed)."""
        prefix = (issue_key or "").rpartition("-")[0]
        keys = self.keys()
        for key in keys:
            if prefix and prefix in self._get(key).active().profile.tracker.project_keys:
                return key
        return keys[0] if len(keys) == 1 else None

    def create(self, key: str, name: str, author: str) -> int:
        """A new project from the package's default profile, its
        profile.toml named `name`: revision 1 of `key`. HarnessError for an
        invalid, reserved or existing key."""
        if not KEY_RE.match(key or "") or key == INSTANCE:
            raise HarnessError(f"invalid project key {key!r} ({KEY_RE.pattern}; "
                               f"{INSTANCE!r} is reserved)")
        files = read_dir(DEFAULT_PROFILE_DIR)
        files[PROFILE] = re.sub(r"^name\s*=.*$", lambda _: f"name = {json.dumps(name)}",
                                files[PROFILE], count=1, flags=re.MULTILINE)
        self._open()
        rev = self._get(key).commit(lambda current: current or files, author, f"new project {name}")
        if rev is None:
            raise HarnessError(f"project {key!r} exists")
        return rev

    def import_files(self, key: str, files: dict[str, str], pool: list[RepoConfig],
                     author: str, reason: str) -> tuple[int | None, list[str]]:
        """A project's whole file set (or the instance's) as one new revision
        (validated like every write; None when identical), then the `pool`
        repos the database does not have registered, as this project's — a
        registered repo is never changed. Returns (the new rev, the
        registered keys)."""
        if key == INSTANCE and pool:
            raise HarnessError("the instance has no repos: a pool.toml belongs to a project")
        rev = self.get(key).replace(files, author=author, reason=reason)
        return rev, register_missing([r.model_copy(update={"project": key}) for r in pool], self._db)

    def export(self, key: str, rev: int | None = None) -> tuple[int, dict[str, str]]:
        """A project's (or the instance's) revision `rev` (default: the
        active one): (rev, files)."""
        h = self.get(key)
        rev = rev or h.active().rev
        return rev, h.files(rev)

    def _get(self, key: str) -> Harness:
        with self._lock:
            if key not in self._harness:
                self._harness[key] = Harness(self._db, key)
            return self._harness[key]

    def _open(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is None:
                conn = open_db(self._db)
                self._prepare(conn)
                self._conn = conn
            return self._conn

    def _seed_files(self) -> dict[str, str]:
        if self._seed is None:
            self._seed = read_dir(self._seed_dir)
        return self._seed

    def _seed_key(self) -> str:
        try:
            key = parse_profile(self._seed_files()).name
        except ValueError as exc:
            raise HarnessError(f"the profile in {self._seed_dir}: {exc}") from exc
        if key == INSTANCE:
            raise HarnessError(f"the profile in {self._seed_dir}: the name {INSTANCE!r} is reserved")
        return key

    def _prepare(self, conn: sqlite3.Connection) -> None:
        """Seed an empty table and a missing instance."""
        if conn.execute("SELECT 1 FROM harness_revisions WHERE project != ? LIMIT 1",
                        (INSTANCE,)).fetchone() is None:
            key = self._seed_key()
            rev = self._get(key).commit(lambda current: current or self._seed_files(),
                                        "seed", f"profile {key}")
            log.info("project %s seeded from %s (rev %s)", key, self._seed_dir, rev)
        if conn.execute("SELECT 1 FROM harness_revisions WHERE project = ? LIMIT 1",
                        (INSTANCE,)).fetchone() is None:
            rev = self._get(INSTANCE).commit(lambda current: current or read_dir(self._instance_dir),
                                             "seed", INSTANCE)
            log.info("instance seeded from %s (rev %s)", self._instance_dir, rev)
