"""Target-repository registry and resolution.

Repos live in the database's `repos` table (settings.db_path), one
RepoConfig per key — the source of truth: the dashboard edits it, a
project import (`archbot project import`) only adds the keys of its
`pool.toml` the table lacks, as that project's (`parse_pool`; `pool_toml`
writes a project's repos as one for an export). Repo keys are unique across
the installation; every repo belongs to one project (`RepoConfig.project`).
An issue is mapped to a repo of its project by its
Jira COMPONENTS: each component name is matched against a RepoConfig.key,
in component order, deduped, so a
sub-task carrying several components fans out into one job per repo (the
caller resolves component inheritance from the parent — see
jira_client.resolve_components). Without any matching component, the sole
repo of the project (if it has exactly one) is used.

If none match, resolution returns None/[] and the engine asks (via comment)
for a component — it never guesses.
"""

from __future__ import annotations

import json
import logging
import tomllib
from contextlib import closing
from pathlib import Path

from .config import RepoConfig, Settings
from .github import repo_slug
from .models import utcnow
from .store import connect

log = logging.getLogger(__name__)


def _write(db: str, sql: str, args: tuple) -> int:
    """Run one statement on the database file and commit; returns the row count."""
    with closing(connect(db)) as conn:
        n = conn.execute(sql, args).rowcount
        conn.commit()
    return n


def register_missing(repos: list[RepoConfig], db: str) -> list[str]:
    """Register the repos whose key the database file `db` does not have yet
    — an existing row is never changed (a project import). Returns the keys
    added."""
    return [r.key for r in repos if _write(
        db, "INSERT INTO repos (key, data, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO NOTHING", (r.key, r.model_dump_json(), utcnow().isoformat()))]


def parse_pool(text: str, pool_dir: str | Path) -> list[RepoConfig]:
    """A `pool.toml`'s `[[repo]]` entries (key, remote, base_branch — default
    main —, pr_base, teams, verify, smoke, review, related), each cloned at
    `<pool_dir>/<key>`. Raises ValueError on a malformed file."""
    out = []
    for r in tomllib.loads(text).get("repo", []):
        try:
            out.append(RepoConfig(
                key=r["key"], remote=r["remote"], local_path=str(Path(pool_dir) / r["key"]),
                base_branch=r.get("base_branch", "main"), pr_base=r.get("pr_base"),
                teams=r.get("teams", []), verify=r.get("verify", []), smoke=r.get("smoke", []),
                review=r.get("review", False), related=r.get("related", [])))
        except KeyError as exc:
            raise ValueError(f"a [[repo]] without {exc.args[0]}") from None
    return out


def pool_toml(repos: list[RepoConfig]) -> str:
    """The repos as a `pool.toml` that parse_pool reads back (local paths
    left out: an import places each under the pool directory)."""
    def value(v) -> str:
        return json.dumps(v, ensure_ascii=False)   # JSON strings / arrays are TOML too

    blocks = []
    for r in sorted(repos, key=lambda r: r.key):
        lines = ["[[repo]]", f"key = {value(r.key)}", f"remote = {value(r.remote)}",
                 f"base_branch = {value(r.base_branch)}"]
        if r.pr_base:
            lines.append(f"pr_base = {value(r.pr_base)}")
        lines += [f"{name} = {value(getattr(r, name))}"
                  for name in ("teams", "verify", "smoke", "related") if getattr(r, name)]
        if r.review:
            lines.append("review = true")
        blocks.append("\n".join(lines) + "\n")
    return "\n".join(blocks)


class RepoRegistry:
    def __init__(self, repos: list[RepoConfig]):
        self.repos = repos
        self._by_key = {r.key: r for r in repos}

    @classmethod
    def load(cls, settings: Settings) -> RepoRegistry:
        with closing(connect(settings.db_path)) as conn:
            rows = conn.execute("SELECT data FROM repos ORDER BY key").fetchall()
        if not rows:
            log.warning("no target repos registered in %s", settings.db_path)
        return cls([RepoConfig.model_validate_json(r["data"]) for r in rows])

    def get(self, key: str) -> RepoConfig | None:
        return self._by_key.get(key)

    def adopt(self, project: str) -> None:
        """Repos without a project (registered in memory, not loaded) get
        `project`."""
        for r in self.repos:
            r.project = r.project or project

    def for_project(self, project: str) -> list[RepoConfig]:
        """The repos of `project`."""
        return [r for r in self.repos if r.project == project]

    def project_of(self, ref: str) -> str | None:
        """The project of the registered repo `ref` (its key or GitHub
        `owner/name`); None when no repo is."""
        repo = self._by_key.get(ref) or next((r for r in self.repos if repo_slug(r.remote) == ref),
                                             None)
        return repo.project if repo else None

    def upsert(self, repo: RepoConfig, settings: Settings) -> None:
        self.repos = [r for r in self.repos if r.key != repo.key] + [repo]
        self._by_key = {r.key: r for r in self.repos}
        _write(settings.db_path, "INSERT INTO repos (key, data, updated_at) VALUES (?, ?, ?) "
               "ON CONFLICT(key) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
               (repo.key, repo.model_dump_json(), utcnow().isoformat()))

    def remove(self, key: str, settings: Settings) -> bool:
        before = len(self.repos)
        self.repos = [r for r in self.repos if r.key != key]
        self._by_key = {r.key: r for r in self.repos}
        _write(settings.db_path, "DELETE FROM repos WHERE key = ?", (key,))
        return len(self.repos) < before

    def resolve_all(self, components: list[str], project: str | None = None) -> list[RepoConfig]:
        """All repos of `project` (None: of every project) a Jira component
        list maps to: each component name matching a RepoConfig.key, in
        order, deduped. No match -> the sole repo of the project, if it has
        exactly one."""
        repos = self.repos if project is None else self.for_project(project)
        by_key = {r.key: r for r in repos}
        found = [by_key[name] for name in dict.fromkeys(components) if name in by_key]
        if found:
            return found
        if len(repos) == 1:
            return [repos[0]]
        return []

    def resolve(self, components: list[str], project: str | None = None) -> RepoConfig | None:
        repos = self.resolve_all(components, project)
        return repos[0] if repos else None
