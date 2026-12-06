"""The repositories: the registered ones (/api/repos: list, register,
change, remove, clone, their jobs and branches) and the GitHub
organizations' repositories and branches to register from (/api/github).
Every filesystem operation is confined to settings.repo_clones_root."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .. import git_ops, github_auth
from ..config import RepoConfig, Settings
from ..event_bus import bus
from ..github import gh_run
from .jobs import job_list
from .request_context import engine_of, known_project, projects_of, reload_registry, settings_of

router = APIRouter(prefix="/api")


_KEY_RE = re.compile(r"^[A-Za-z0-9._-]+$")
# Only github.com https/ssh remotes — blocks `ext::`/`file:`/leading-dash remote
# helpers that would turn `git clone <remote>` into code execution.
_REMOTE_RE = re.compile(r"^(https://github\.com/|git@github\.com:)[A-Za-z0-9._~/-]+$")
_CLONE_TIMEOUT = 1800   # seconds: a first clone of a large repository
_LIST_TIMEOUT = 30      # seconds: a remote's branch list


def _validate_remote(remote: str) -> None:
    if "::" in (remote or "") or not _REMOTE_RE.match(remote or ""):
        raise HTTPException(400, detail="remote must be a github.com https:// or git@ URL")


def _confined_path(settings: Settings, key: str) -> Path:
    """Resolve repo_clones_root/<key>, rejecting anything that escapes the root."""
    if not _KEY_RE.match(key or "") or ".." in key:
        raise HTTPException(400, detail="invalid repo key")
    root = Path(settings.repo_clones_root).resolve()
    target = (root / key).resolve()
    if target != root and root not in target.parents:
        raise HTTPException(400, detail="path escapes repo_clones_root")
    return target


async def _git(args: list[str], remote: str, timeout: float) -> tuple[int, str, str]:
    """A git command that talks to `remote`, with its owner's App token; a
    timeout reads as a failure."""
    try:
        return await git_ops.run_git(args, cwd=".", check=False, timeout=timeout,
                                     owner=github_auth.owner_of(remote))
    except git_ops.GitTimeout as exc:
        return 1, "", str(exc)


async def _clone(remote: str, local: Path) -> None:
    rc, _, err = await _git(["clone", remote, str(local)], remote, _CLONE_TIMEOUT)
    if rc != 0:
        raise HTTPException(400, detail=f"clone failed: {err[:300]}")


# ---------------- request models ----------------

class RepoIn(BaseModel):
    key: str
    remote: str
    base_branch: str = "test"
    pr_base: str | None = None
    teams: list[str] = Field(default_factory=list)
    verify: list[str] = Field(default_factory=list)
    review: bool = False
    clone: bool = True
    # Required when the installation runs several projects.
    project: str | None = None


class RepoPatch(BaseModel):
    remote: str | None = None       # e.g. after the repository moved to another owner
    base_branch: str | None = None
    pr_base: str | None = None
    teams: list[str] | None = None
    verify: list[str] | None = None
    review: bool | None = None
    project: str | None = None      # move the repo to another project


def _repo_view(repo: RepoConfig) -> dict:
    cloned = (Path(repo.local_path) / ".git").exists()
    return {
        "key": repo.key,
        "project": repo.project,
        "remote": repo.remote,
        "local_path": repo.local_path,
        "base_branch": repo.base_branch,
        "pr_base": repo.effective_pr_base,
        "teams": repo.teams,
        "verify": repo.verify,
        "review": repo.review,
        "related": repo.related,
        "cloned": cloned,
    }


def repos_in_view(request: Request, project: str | None) -> list[RepoConfig]:
    reg = engine_of(request).registry
    return reg.repos if project is None else reg.for_project(project)


# ---------------- repos ----------------

@router.get("/repos")
async def list_repos(request: Request, project: str | None = None) -> list[dict]:
    return [_repo_view(r) for r in repos_in_view(request, known_project(request, project))]


@router.post("/repos")
async def add_repo(body: RepoIn, request: Request) -> dict:
    """Register (or replace) a repo of `project` — required with several
    projects; repo keys are unique across the installation (409 for another
    project's key)."""
    s = settings_of(request)
    _validate_remote(body.remote)
    local = _confined_path(s, body.key)
    project = known_project(request, body.project) or projects_of(request).project().project
    known = engine_of(request).registry.get(body.key)
    if known is not None and known.project != project:
        raise HTTPException(409, detail=f"repo {body.key!r} is registered in project "
                                        f"{known.project!r}")
    repo = RepoConfig(
        key=body.key,
        remote=body.remote,
        local_path=str(local),
        base_branch=body.base_branch,
        pr_base=body.pr_base,
        teams=body.teams,
        verify=body.verify,
        review=body.review,
        project=project,
    )
    engine_of(request).registry.upsert(repo, s)
    reload_registry(request)
    if body.clone and not (local / ".git").exists():
        await _clone(body.remote, local)
    bus.publish({"type": "repos"})
    return _repo_view(engine_of(request).registry.get(body.key))


@router.patch("/repos/{key}")
async def patch_repo(key: str, body: RepoPatch, request: Request) -> dict:
    reg = engine_of(request).registry
    repo = reg.get(key)
    if not repo:
        raise HTTPException(404, detail="repo not found")
    data = repo.model_dump()
    if body.remote is not None:
        _validate_remote(body.remote)
        data["remote"] = body.remote
        if (Path(repo.local_path) / ".git").exists():
            # Fetch and push talk to the clone's origin (git_ops.remote_owner).
            rc, _, err = await git_ops.run_git(["remote", "set-url", "origin", body.remote],
                                               cwd=repo.local_path, check=False)
            if rc != 0:
                raise HTTPException(400, detail=f"set-url failed: {err[:300]}")
    if body.base_branch is not None:
        data["base_branch"] = body.base_branch
    if body.pr_base is not None:
        data["pr_base"] = body.pr_base
    if body.teams is not None:
        data["teams"] = body.teams
    if body.verify is not None:
        data["verify"] = body.verify
    if body.review is not None:
        data["review"] = body.review
    if body.project is not None:
        data["project"] = known_project(request, body.project)
    reg.upsert(RepoConfig(**data), settings_of(request))
    reload_registry(request)
    bus.publish({"type": "repos"})
    return _repo_view(engine_of(request).registry.get(key))


@router.delete("/repos/{key}")
async def delete_repo(key: str, request: Request, delete_clone: bool = False) -> dict:
    s = settings_of(request)
    reg = engine_of(request).registry
    repo = reg.get(key)
    if not repo:
        raise HTTPException(404, detail="repo not found")
    if delete_clone:
        target = _confined_path(s, key)  # guard even the delete path
        if target.exists():
            await asyncio.to_thread(shutil.rmtree, target, ignore_errors=True)
    reg.remove(key, s)
    reload_registry(request)
    bus.publish({"type": "repos"})
    return {"ok": True, "deleted": key, "clone_removed": delete_clone}


@router.post("/repos/{key}/clone")
async def clone_repo(key: str, request: Request) -> dict:
    reg = engine_of(request).registry
    repo = reg.get(key)
    if not repo:
        raise HTTPException(404, detail="repo not found")
    local = _confined_path(settings_of(request), key)
    if (local / ".git").exists():
        return {"ok": True, "already_cloned": True}
    await _clone(repo.remote, local)
    bus.publish({"type": "repos"})
    return {"ok": True, "cloned": key}


@router.get("/repos/{key}/jobs")
async def repo_jobs(key: str, request: Request) -> dict:
    """All agent tasks for a repo + aggregate stats (for the repo detail screen)."""
    if not engine_of(request).registry.get(key):
        raise HTTPException(404, detail="repo not found")
    jobs = await engine_of(request).store.list_all(repo=key)
    by_phase: dict[str, int] = {}
    prs = 0
    files_changed = 0
    for j in jobs:
        by_phase[j.phase.value] = by_phase.get(j.phase.value, 0) + 1
        if j.pr_url:
            prs += 1
        files_changed += len(j.changed_files)
    return {
        "key": key,
        "stats": {
            "total": len(jobs),
            "prs_opened": prs,
            "files_changed": files_changed,
            "by_phase": by_phase,
        },
        "jobs": job_list(request, jobs),
    }


@router.get("/repos/{key}/branches")
async def repo_branches(key: str, request: Request) -> list[str]:
    repo = engine_of(request).registry.get(key)
    if not repo:
        raise HTTPException(404, detail="repo not found")
    rc, out, err = await _git(["ls-remote", "--heads", repo.remote], repo.remote, _LIST_TIMEOUT)
    if rc != 0:
        raise HTTPException(400, detail=f"ls-remote failed: {err[:200]}")
    return [ln.split("refs/heads/")[-1] for ln in out.splitlines() if "refs/heads/" in ln]


# ---------------- GitHub discovery ----------------

def github_orgs(s: Settings) -> list[str]:
    """`github_org` holds one org or a comma-separated list."""
    return [o.strip() for o in s.github_org.split(",") if o.strip()]


@router.get("/github/repos")
async def github_repos(request: Request) -> list[dict]:
    s = settings_of(request)
    found: list[dict] = []
    for org in github_orgs(s):
        rc, out, err = await gh_run([
            s.gh_bin, "repo", "list", org,
            "--limit", "100", "--json", "name,defaultBranchRef,sshUrl,url",
        ], cwd=".", check=False, slug=org)
        if rc != 0:
            raise HTTPException(400, detail=f"gh repo list {org} failed: {err[:200]}")
        found += [
            {
                "name": it["name"],
                "owner": org,
                "default_branch": (it.get("defaultBranchRef") or {}).get("name"),
                "url": it.get("url"),
                "clone_url": (it.get("url") or "") + ".git",
            }
            for it in json.loads(out or "[]")
        ]
    return found


@router.get("/github/repos/{name}/branches")
async def github_branches(name: str, request: Request, owner: str | None = None) -> list[str]:
    s = settings_of(request)
    orgs = github_orgs(s)
    owner = owner or (orgs[0] if orgs else "")
    if not _KEY_RE.match(name) or owner not in orgs:
        raise HTTPException(400, detail="invalid repo name or owner")
    rc, out, err = await gh_run([
        s.gh_bin, "api", f"repos/{owner}/{name}/branches",
        "--paginate", "--jq", ".[].name",
    ], cwd=".", check=False, slug=f"{owner}/{name}")
    if rc != 0:
        raise HTTPException(400, detail=f"gh api failed: {err[:200]}")
    return [ln for ln in out.splitlines() if ln.strip()]
