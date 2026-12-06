"""Regression replay — the gate a learned rule passes before it becomes a
harness revision (learned_rules.apply_learning).

The night observer keeps the replay set (observer.py, bounded by the
instance's `[replay]`): failed jobs with what re-running one needs — the
issue and its parent as the plan read them, the repo, the base commit, the
failure class. Applying a learning's rule first replays a sample against the
CANDIDATE revision (the active files plus the rule): the newest jobs of the
learning's class, those that still fail first, and a few others of the
project at random, the regression guards (jobs a replay saw pass) first.

Each job runs through the real engine the way `archbot local-run` drives
one: plan → implement → verify → review, in dry-run with a recording tracker
— nothing is pushed, nothing reaches the tracker, Slack or the wiki — on a
scratch copy of everything it writes: a database whose only file sets are
the candidate and the instance's, a clone of the pool repo whose
`origin/<base>` is the job's base commit, its own worktrees and agent
homes, all under `<workspaces_root>/_replay/` and removed afterwards. A plan
held at the gate is approved once, as a person approved the original's. Jobs
run one at a time. The scratch database keeps their runs, so each finished
job's tokens are also recorded in the live event store (`scratch_spend`),
where they count against the daily token ceiling and nothing else.

The verdict per job is code's, never the agent's: it passes when its change
reached finalize (verify green, policy gate passed) and the reviewer's
per-criterion verdict, parsed in code, is not `fail`. The gate passes when
the replay is regression-free (no job that passed under the active harness
fails now) AND catches at least one past failure of the class (a job of it
that failed passes now).
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import random
import shutil
from pathlib import Path

from . import git_ops
from .engine import Engine
from .harness import Harness
from .models import IssueContext, Phase, TriggerEvent, TriggerKind, utcnow
from .project_scope import INSTANCE
from .projects import Projects
from .repos import RepoRegistry
from .simulation import RecordingTracker
from .tracker import Tracker

log = logging.getLogger(__name__)


async def sample(engine, finding_class: str) -> tuple[list[dict], list[dict]]:
    """The jobs to replay for a rule against `finding_class`, from the replay
    set of the project in scope: the newest `class_sample` of the class
    (those that still fail first) and `other_sample` others at random (the
    regression guards first)."""
    cfg = engine.instance.replay
    rows = await engine.events.replay_set(project=engine.project_key())   # newest first
    mine = sorted((r for r in rows if r["finding_class"] == finding_class), key=lambda r: r["passed"])
    others = [r for r in rows if r["finding_class"] != finding_class]
    random.shuffle(others)
    others.sort(key=lambda r: -r["passed"])
    return mine[:cfg.class_sample], others[:cfg.other_sample]


def runs_per_job(settings) -> tuple[int, int]:
    """The agent runs one replayed job takes: plan, implement and review at
    least; at most also the implement escalation, every fix turn the verify
    and review loops allow and the refute checks of every review pass."""
    fixes, rounds = settings.verify_max_attempts - 1, settings.review_max_rounds
    return 3, 3 + rounds * (1 + settings.review_refute_max) + (rounds - 1) + fixes * rounds


async def plan(engine, finding_class: str) -> dict:
    """What a replay for `finding_class` would run: the jobs of the class,
    the others and the agent runs that costs."""
    mine, others = await sample(engine, finding_class)
    others = others if mine else []          # nothing of the class: nothing is run
    lo, hi = runs_per_job(engine.settings)
    n = len(mine) + len(others)
    return {"class": finding_class, "class_jobs": len(mine), "other_jobs": len(others),
            "runs_min": n * lo, "runs_max": n * hi}


async def replay(engine, finding_class: str, files: dict[str, str]) -> dict:
    """Replay the sample against `files` (the candidate snapshot of the
    project in scope) and judge it. The result: per job its class and its
    `before` / `after` verdicts with the outcome; the `caught` and the
    `regressions` (job ids); `passed`, `state` (passed | refused) and `why`;
    the runs, tokens and cost the replay took."""
    mine, others = await sample(engine, finding_class)
    jobs: list[dict] = []
    if mine:                     # nothing of the class: nothing to catch, nothing is run
        root = Path(engine.settings.workspaces_root) / "_replay" / f"{utcnow():%Y%m%d%H%M%S%f}"
        try:
            settings = await asyncio.to_thread(scratch_settings, engine, files, root)
            for i, row in enumerate(mine + others, 1):
                jobs.append(await _replay_one(engine, settings, row, root / str(i)))
                await engine.events.record_scratch_spend("replay", jobs[-1])
        finally:
            await asyncio.to_thread(shutil.rmtree, root, True)
    caught = [j["job"] for j in jobs if j["class"] == finding_class and not j["before"] and j["after"]]
    regressions = [j["job"] for j in jobs if j["before"] and not j["after"]]
    if not mine:
        why = f"no replayable job of class {finding_class}"
    elif regressions:
        why = f"{len(regressions)} regression(s): {', '.join(regressions)}"
    elif not caught:
        why = f"none of the {len(mine)} {finding_class} job(s) passes with the rule"
    else:
        why = (f"caught {len(caught)} of {len(mine)} {finding_class} job(s), "
               f"no regression in {len(jobs)}")
    passed = bool(caught) and not regressions
    return {"state": "passed" if passed else "refused", "passed": passed, "why": why,
            "class": finding_class, "ts": utcnow().isoformat(), "jobs": jobs, "caught": caught,
            "regressions": regressions, **totals(jobs)}


def usage(runs: list[dict]) -> dict:
    """The agent runs, tokens and cost of `runs` (rows of the runs table)."""
    return {"runs": len(runs),
            "tokens": sum(r["input_tokens"] + r["output_tokens"] + r["cache_creation"] for r in runs),
            "cost_usd": round(sum(r["cost_usd"] or 0 for r in runs), 4)}


def totals(items: list[dict]) -> dict:
    """The `usage` of several scratch jobs, summed."""
    return {"runs": sum(i["runs"] for i in items), "tokens": sum(i["tokens"] for i in items),
            "cost_usd": round(sum(i["cost_usd"] for i in items), 4)}


def scratch_settings(engine, files: dict[str, str], root: Path):
    """Settings for scratch jobs (a replay): dry-run, no
    approval gate, every path they write under `root` — a database whose
    only file sets are `files` (the snapshot under test, under the project's
    key) and the instance's. Worktrees and agent homes persist like a live
    job's (the implementer resumes the planner's session, which in container
    mode lives in the job's agent home); `root` is removed afterwards."""
    live = engine.settings
    s = type(live)(**{**live.model_dump(), "db_path": str(root / "scratch.db"),
                      "workspaces_root": str(root / "ws"),
                      "agent_home_root": str(root / "agent-home"),
                      "dry_run": True, "push_in_dry_run": False, "require_approval": False,
                      "persist_issue_context": True})
    root.mkdir(parents=True, exist_ok=True)
    Harness(s.db_path, engine.project_key()).replace(files, author="replay", reason="candidate")
    Harness(s.db_path, INSTANCE).replace(engine.projects.instance().active().files,
                                         author="replay", reason="instance")
    return s


def scratch_engine(engine, settings, repo, state: dict) -> Engine:
    """An engine on scratch `settings` over `repo` alone: the live engine's
    kind of runner, its GitHub client, wiki and verify runner, and a
    recording tracker over `state` (the issue and what is written to it).
    The GitHub and wiki clients gate their writes on their own settings: the
    scratch engine's copies read the scratch (dry-run) ones, so a replayed
    job never comments on a PR or writes a technical-analysis page."""
    github = copy.copy(engine.github)
    github.settings = settings

    def confluence():
        client = engine.confluence_factory()
        client.settings = settings
        return client

    def tracker() -> Tracker:
        return RecordingTracker(state)

    projects = Projects.open(settings)
    scratch = Engine(settings, registry=RepoRegistry([repo]), projects=projects,
                     runner=type(engine.runner)(settings, projects=projects),
                     github=github, tracker_factory=tracker, confluence_factory=confluence)
    scratch.verify_runner = engine.verify_runner
    # Account state (cool-downs, utilization) is the installation's: the
    # scratch runs draw from the live pool and feed it, never a pool over the
    # scratch database that knows no cooled-down account.
    scratch.accounts = scratch.runner.accounts = engine.accounts
    return scratch


async def _clone_at(source: str, clone: Path, base: str, sha: str) -> None:
    """A clone of the pool clone `source` (objects shared, nothing in the
    source changes) whose `origin` is itself with `<base>` at `sha`: the
    engine's `origin/<base>` is the job's base commit, and nothing it does
    can reach a real remote."""
    clone.parent.mkdir(parents=True, exist_ok=True)
    await git_ops.run_git(["clone", "--quiet", "--shared", "--no-checkout", source, str(clone)],
                          cwd=str(clone.parent))
    await git_ops.run_git(["update-ref", f"refs/heads/{base}", sha], cwd=str(clone))
    await git_ops.run_git(["remote", "set-url", "origin", str(clone)], cwd=str(clone))


async def _replay_one(engine, settings, row: dict, root: Path) -> dict:
    """One job of the replay set through a scratch engine; its verdict."""
    out = {"job": row["job_id"], "class": row["finding_class"], "before": bool(row["passed"]),
           "after": False, "outcome": None, "reason": None, "runs": 0, "tokens": 0,
           "cost_usd": 0.0}
    live = engine.registry.get(row["repo"])
    if live is None:
        out["reason"] = f"repo {row['repo']} is no longer registered"
        return out
    snap = json.loads(row["issue"])
    issue = IssueContext(**snap["issue"])
    # Its own id in the shared scratch database, and this job's repo only.
    issue.id, issue.components = f"replay{root.name}-{issue.id}", [row["repo"]]
    state = {"issue": issue, "issues": {}, "comments": [], "attachments": [],
             "state_changes": [], "worklogs": []}
    if snap.get("parent"):
        parent = IssueContext(**snap["parent"])
        state["issues"][parent.id] = parent
    base = row["base_branch"] or live.base_branch
    try:
        await _clone_at(live.local_path, root / "clone", base, row["base_sha"])
    except git_ops.GitError as exc:
        out["reason"] = f"the pool clone or the base commit is missing: {exc}"
        return out
    repo = live.model_copy(update={"local_path": str(root / "clone"), "base_branch": base})
    project = engine.project_key()
    scratch = scratch_engine(engine, settings, repo, state)
    try:
        await scratch.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue.id), project=project)
        job = next(iter(await scratch.store.get_for_issue(issue.id)), None)
        if job is not None and job.phase == Phase.AWAITING_APPROVAL:
            # A person approved the original's plan; the replay approves once.
            await scratch.handle(scratch.ui_message_event(job, "", approve=True), project=project)
            job = await scratch.store.get(job.id)
        o = next((o for o in await scratch.events.outcomes() if job and o["job_id"] == job.id), None)
        runs = await scratch.events.runs(job_id=job.id) if job else []
    except Exception as exc:
        log.exception("replay of %s failed", row["job_id"])
        out["reason"] = f"replay failed: {exc}"
        return out
    finally:
        scratch.close()
    if o is not None:
        out["after"] = o["outcome"] == "dry_run" and o["criteria_verdict"] != "fail"
        out["outcome"] = o["outcome"]
        out["reason"] = o["reason"] or ("criteria not met" if o["criteria_verdict"] == "fail" else None)
    else:
        out["reason"] = (job.error or f"stopped in {job.phase.value}") if job else "no job started"
    out.update(usage(runs))
    return out
