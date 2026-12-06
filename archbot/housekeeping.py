"""Nightly housekeeping (`archbot housekeeping [--dry-run]`, a scheduler
step): what a long-running installation leaves behind and never needs
again. Conservative — when in doubt, it keeps.

Removed:
- a finished job's kept worktree (in its pool clone, `git_ops.remove_worktree`
  — never a bare delete), its package cache (`<worktree>.cache`), its
  held-back tests (`_hidden-tests/<job>`), its screenshots (`_shots/<job>`)
  and its agent homes (`<job>`, `<job>.tester`). Finished: done or error, not updated for
  `housekeeping_keep_days`, and with a PR only once the event store saw that
  PR closed (merged or not, not reopened since) as long ago. A PR without a
  recorded close counts as open, but its live state is asked of GitHub first
  (`_reconcile`: a close the bot missed — it was down, the repo left the
  registry, the branch was deleted — is recorded as the event path would,
  stamped when GitHub closed it); GitHub unreachable or silent keeps the
  job. An issue's jobs wait for its last one (an
  approval at a sibling's gate retries its errored jobs);
- the `_replay/*` scratch dirs a crash left, a day old;
- `verify.base:<repo>:<sha>:<paths digest>` settings last written `housekeeping_keep_days`
  ago whose sha is no unfinished job's base (a miss re-runs the baseline);
- orphans under `<workspaces_root>/<registered repo>/` that no job
  references, as old: `<branch prefix>*` worktrees and `snapshot-*` (through
  the clone, as above) and `*.cache` dirs. Nothing else.

Never touched: any other job, the paths of a job that is kept, the pool
clones (nor anything inside or around one), a worktree whose clone is
missing. With `dry_run` nothing is removed: the result lists what would be."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from . import git_ops, github_webhook
from .engine import ROLE_HOMES
from .engine.capacity import disk_paths
from .github import pr_ref
from .job_worktrees import job_cache_dir, workdir_for
from .models import TERMINAL_PHASES, Job, utcnow

log = logging.getLogger(__name__)

SCRATCH_DAYS = 1      # `_replay/*`: a replay run takes hours at most


async def _closed_before(engine, pr_url: str, cutoff: datetime) -> bool:
    """Whether the event store saw the PR closed (merged or not) before
    `cutoff` and not reopened since."""
    for e in await engine.events.events(pr=pr_url, kind_prefix="github.pull_request."):
        if e["kind"] == "github.pull_request.reopened":
            return False
        if e["kind"] == "github.pull_request.closed":
            return datetime.fromisoformat(e["ts"]) < cutoff
    return False


async def _finished(engine, job: Job, cutoff: datetime, assumed: frozenset = frozenset()) -> bool:
    """Done with for good: done or error, not updated since `cutoff`, and its
    PR (if any) closed before it (`assumed`: PR urls a dry run found closed)."""
    if job.phase not in TERMINAL_PHASES or job.updated_at >= cutoff:
        return False
    return (not job.pr_url or job.pr_url in assumed
            or await _closed_before(engine, job.pr_url, cutoff))


async def _reconcile(engine, jobs: list[Job], cutoff: datetime,
                     dry_run: bool) -> tuple[set[str], list[str]]:
    """Ask GitHub about the PRs of old finished jobs the event store never saw
    closed. One merged / closed before `cutoff` gets the `closed` event the
    poller would have written (same parser, same payload fields and
    delivery id, stamped with GitHub's close time; a dry run only reports it). Returns the PR urls found
    closed and the reasons of PRs whose state is unknown (GitHub unreachable,
    not found) — those jobs are kept, as are open or recently touched PRs."""
    todo = {j.pr_url: j for j in jobs if j.pr_url and pr_ref(j.pr_url)
            and j.phase in TERMINAL_PHASES and j.updated_at < cutoff}
    for url in list(todo):
        if await _closed_before(engine, url, cutoff):
            del todo[url]
    if not todo:
        return set(), []
    try:
        states, errors = await engine.github.pr_states(list(todo))
    except Exception as exc:  # noqa: BLE001 — fail safe: every such job is kept
        return set(), [f"GitHub unreachable: {exc}"[:200]]
    skipped = list(errors)
    closed: set[str] = set()
    for url, job in todo.items():
        st = states.get(url)
        if st is None:
            skipped.append(f"{url}: no state from GitHub")
            continue
        if st["state"] not in ("merged", "closed"):
            continue
        if not st.get("closed_at"):    # no time, no poller-identical delivery id: do not invent one
            skipped.append(f"{url}: closed, but GitHub gave no close time")
            continue
        when = datetime.fromisoformat(st["closed_at"])
        if when >= cutoff:
            continue
        slug, number = pr_ref(url)
        if not dry_run:
            # The poller's own delivery id: the event store's UNIQUE key dedups both paths.
            ev = github_webhook.parse("pull_request", f"github:pr:{slug}#{number}:closed:{st['closed_at']}", {
                "action": "closed", "repository": {"full_name": slug},
                "pull_request": {
                    "number": number, "html_url": url, "head": {"ref": job.branch},
                    "merged": st["state"] == "merged", "draft": st["draft"],
                    "additions": st["additions"], "deletions": st["deletions"]},
            }, engine.projects.instance_config.origins, engine.settings.branch_prefix)
            await engine.events.record_event(
                "github", f"github.{ev.kind}", origin=ev.origin, delivery_id=ev.delivery_id,
                repo=ev.repo, pr=ev.pr_url, payload=ev.model_dump(), ts=when)
        closed.add(url)
    return closed, skipped


def _job_paths(engine, job: Job) -> list[tuple[str, Path, str | None]]:
    """(kind, path, the clone it is a worktree of) of what a job may leave."""
    out: list[tuple[str, Path, str | None]] = []
    repo = engine.registry.get(job.repo_key) if job.repo_key else None
    if repo and job.branch:
        tree = workdir_for(engine.settings, repo, job.branch)
        out += [("worktree", Path(tree), repo.local_path),
                ("cache", Path(job_cache_dir(tree)), None)]
    out.append(("hidden", engine.hidden_dir(job), None))
    out.append(("shots", engine.shots_dir(job), None))
    for suffix in ("", *ROLE_HOMES.values()):
        if home := engine.agent_home(job.id, create=False, suffix=suffix):
            out.append(("home", Path(home), None))
    return out


def _size(path: Path) -> int:
    total = 0
    for top, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(top, name)).st_size
            except OSError:
                pass
    return total


def _touches_clone(path: Path, clones: list[Path]) -> bool:
    """Whether `path` is a pool clone, lies inside one or holds one."""
    p = path.resolve()
    return any(p == c or c in p.parents or p in c.parents for c in clones)


# Below this share free on a disk after housekeeping: a `disk_low` alert.
DISK_LOW = 0.10


async def run(engine, dry_run: bool = False) -> dict:
    """One housekeeping pass; logs and records (`archbot.housekeeping`) its
    summary. Returns the summary plus `removed` ({kind, path, bytes} per
    directory) and `keys` (the settings keys)."""
    s = engine.settings
    now = utcnow()
    cutoff = now - timedelta(days=s.housekeeping_keep_days)
    ws = Path(s.workspaces_root)
    clones = [Path(r.local_path).resolve() for r in engine.registry.repos]
    jobs = await engine.store.list_all()
    closed, skipped = await _reconcile(engine, jobs, cutoff, dry_run)
    for reason in skipped:
        log.warning("housekeeping: kept a job, PR state unknown: %s", reason)
    assumed = frozenset(closed) if dry_run else frozenset()
    finished = {j.id for j in jobs if await _finished(engine, j, cutoff, assumed)}
    live_issues = {j.issue_id for j in jobs if j.id not in finished}
    stale = [j for j in jobs if j.id in finished and j.issue_id not in live_issues]
    stale_ids = {j.id for j in stale}
    paths = {j.id: _job_paths(engine, j) for j in jobs}
    keep = {p for jid, ps in paths.items() if jid not in stale_ids for _, p, _ in ps}
    referenced = {p for ps in paths.values() for _, p, _ in ps}
    removed: list[dict] = []

    async def drop(kind: str, path: Path, clone: str | None = None) -> None:
        if (not path.is_dir() or path.is_symlink() or path in keep
                or _touches_clone(path, clones) or (clone and not (Path(clone) / ".git").exists())):
            return
        size = await asyncio.to_thread(_size, path)
        if not dry_run:
            if clone:
                await git_ops.remove_worktree(clone, str(path))
            else:
                await asyncio.to_thread(shutil.rmtree, path, True)
            if path.exists():
                log.warning("housekeeping: could not remove %s", path)
                return
        removed.append({"kind": kind, "path": str(path), "bytes": size})

    for job in stale:
        fresh = await engine.store.get(job.id)     # it may have moved on meanwhile
        if fresh is None or not await _finished(engine, fresh, cutoff, assumed):
            continue
        for kind, path, clone in paths[job.id]:
            await drop(kind, path, clone)

    scratch_cutoff = (now - timedelta(days=SCRATCH_DAYS)).timestamp()
    root = ws / "_replay"
    for d in sorted(root.iterdir()) if root.is_dir() else []:
        if d.is_dir() and d.stat().st_mtime < scratch_cutoff:
            await drop("replay", d)

    prefix = s.branch_prefix.replace("/", "__")
    for repo in engine.registry.repos:
        root = ws / repo.key
        for d in sorted(root.iterdir()) if root.is_dir() else []:
            if d in referenced or not d.is_dir() or d.stat().st_mtime >= cutoff.timestamp():
                continue
            if d.name.endswith(".cache"):
                await drop("orphan", d)
            elif (prefix and d.name.startswith(prefix)) or d.name.startswith("snapshot-"):
                await drop("orphan", d, repo.local_path)

    bases = {j.base_sha for j in jobs if j.phase not in TERMINAL_PHASES and j.base_sha}
    # verify.base:<repo>:<sha>[:<paths digest>]
    keys = [k for k in await engine.store.settings_before("verify.base:", cutoff)
            if k.split(":")[2] not in bases]
    if not dry_run:
        for k in keys:
            await engine.store.delete_setting(k)

    kinds = dict(Counter(r["kind"] for r in removed))
    disks = {name: await asyncio.to_thread(shutil.disk_usage, path)
             for name, path in disk_paths(s).items()}
    summary = {"dry_run": dry_run, "keep_days": s.housekeeping_keep_days, "dirs": len(removed),
               "bytes": sum(r["bytes"] for r in removed), "by_kind": kinds, "settings": len(keys),
               "reconciled": len(closed), "unreconciled": skipped,
               "disk_free": {name: d.free for name, d in disks.items()}}
    low = {name: d for name, d in disks.items() if d.free < DISK_LOW * d.total}
    if low and not dry_run:
        # After the cleanup: what is left to free is a person's (images,
        # backups, the pool) — before a write or a deploy fails on it.
        def alert(m) -> str:
            items = [m.disk_low_item.format(disk=name, free=f"{d.free / 2**30:.1f}",
                                            total=f"{d.total / 2**30:.0f}",
                                            share=f"{d.free / d.total:.0%}")
                     for name, d in low.items()]
            return "💾 " + m.disk_low.format(disks="; ".join(items))
        await engine.installation_alert("disk_low", alert)
    log.info("housekeeping%s: %d dir(s) %s, %d bytes, %d verify.base key(s)",
             " (dry run)" if dry_run else "", len(removed), kinds, summary["bytes"], len(keys))
    await engine.events.record_event("archbot", "archbot.housekeeping", origin="agent",
                                     payload=summary)
    return {**summary, "removed": removed, "keys": keys}
