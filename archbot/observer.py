"""Night observer (O) — the learning loop, read-only phase.

Runs over the event store (and the job store for review findings), all in
code, no agent:

- classifies every failed / blocked job outcome, CI fix and unresolved
  review finding of the window into a failure class;
- a class seen at least twice becomes a LEARNING (proposed), at most once per
  class per week, with the job ids as evidence and the project most of
  them belong to — the input for rule / skill changes, which humans make in
  this phase;
- every failed job a replay can re-run (an issue snapshot and a base
  commit) goes into the REPLAY SET, the newest per class and in all as the
  instance's `[replay]` bounds it — what a learned rule is replayed against
  before it is applied (replay.py);
- error-tracker and support events become WORK CANDIDATES (one per
  fingerprint per week, at most the instance's `max_auto_issues_per_day`);
  events the factory itself produced never do (no runaway loops);
- writes a markdown report and an `archbot.observer` heartbeat event, which
  /api/factory/health checks for staleness.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import timedelta

from pydantic import BaseModel, Field

from .models import has_tracker_issue, utcnow

# (class, substrings of the outcome reason that put it there) — first match wins.
FAILURE_CLASSES: list[tuple[str, tuple[str, ...]]] = [
    # A run or fix loop stopped for making no progress (agent_stream.STUCK).
    ("stuck", ("stuck:",)),
    ("verify_failed", ("verification failed",)),
    ("verify_timeout", ("verification timed out",)),
    ("diff_too_large", ("changed lines (limit", "files (limit", "test writer's tests (limit")),
    ("forbidden_path", ("may not modify",)),
    ("high_risk_unapproved", ("high-risk change awaiting approval",)),
    ("token_ceiling", ("token ceiling",)),
    ("analysis_invalid", ("analysis rejected", "did not pass validation")),
    ("repo_unresolved", ("repo could not be resolved",)),
    ("agent_run_failed", ("implementation failed", "planning failed", "review failed",
                          "analysis failed")),
]


def classify(reason: str | None) -> str:
    text = (reason or "").lower()
    for name, needles in FAILURE_CLASSES:
        if any(n in text for n in needles):
            return name
    return "other"


def outcome_classes(o: dict) -> list[str]:
    """The failure classes of a job outcome (none for a success)."""
    # A gate waiting for a person (`blocked`) and the agent's own <blocked>
    # (a contradiction it reported) are no failures to learn from.
    out = [classify(o.get("reason"))] if o["outcome"] == "failed" else []
    if o.get("criteria_verdict") == "fail":
        out.append("criteria_not_met")
    return out


def review_findings(text: str | None) -> list[tuple[str, str, str | None]]:
    """Each unresolved review finding line (`lens | severity | …`) as
    (lens, severity, failure class) — the class `review_<lens>_high` for a
    high one, None otherwise."""
    out = []
    for line in (text or "").splitlines():
        parts = [p.strip().lower() for p in line.split("|")]
        if len(parts) >= 2 and parts[0]:
            lens, severity = parts[0], parts[1]
            out.append((lens, severity, f"review_{lens}_high" if severity == "high" else None))
    return out


def job_classes(o: dict, job) -> set[str]:
    """Every failure class a finished job shows: its outcome's and its
    unresolved high review findings' (`job`: its stored Job, or None)."""
    review = review_findings(job.review_findings) if job is not None else []
    return {*outcome_classes(o), *(cls for _, _, cls in review if cls)}


class ObserverReport(BaseModel):
    window_days: int
    generated_at: str
    classes: dict[str, list[str]] = Field(default_factory=dict)       # class -> job ids
    review_lenses: dict[str, int] = Field(default_factory=dict)       # "lens/severity" -> n
    ci_fixes: dict[str, int] = Field(default_factory=dict)            # ok / failed
    learnings_added: list[str] = Field(default_factory=list)
    candidates_added: list[str] = Field(default_factory=list)
    outcomes: dict[str, int] = Field(default_factory=dict)
    replay_set: int = 0                                               # jobs kept for the replay

    def to_markdown(self) -> str:
        lines = [f"# Factory observer — last {self.window_days} day(s)", "",
                 f"Generated {self.generated_at}", "", "## Outcomes", ""]
        lines += [f"- {k}: {v}" for k, v in sorted(self.outcomes.items())] or ["- none"]
        lines += ["", "## Failure classes", ""]
        lines += [f"- **{k}** × {len(v)}: {', '.join(v[:8])}" for k, v in
                  sorted(self.classes.items(), key=lambda kv: -len(kv[1]))] or ["- none"]
        lines += ["", "## Unresolved review findings (lens/severity)", ""]
        lines += [f"- {k}: {v}" for k, v in sorted(self.review_lenses.items())] or ["- none"]
        lines += ["", "## CI fixes", ""]
        lines += [f"- {k}: {v}" for k, v in sorted(self.ci_fixes.items())] or ["- none"]
        lines += ["", "## New learnings (proposed)", ""]
        lines += [f"- {x}" for x in self.learnings_added] or ["- none"]
        lines += ["", "## New work candidates", ""]
        lines += [f"- {x}" for x in self.candidates_added] or ["- none"]
        lines += ["", "## Replay set", "", f"- {self.replay_set} failed job(s) kept for the regression replay"]
        return "\n".join(lines) + "\n"


async def observe(es, store, instance, days: int = 1) -> ObserverReport:
    now = utcnow()
    since = now - timedelta(days=days)
    report = ObserverReport(window_days=days, generated_at=now.isoformat())

    # The factory's own work: the reviews of humans' PRs and the loops are
    # not failures of its flow to learn from.
    outcomes = [o for o in await es.outcomes(since=since) if has_tracker_issue(o["job_id"])]
    report.outcomes = dict(Counter(o["outcome"] for o in outcomes))
    classes: dict[str, list[str]] = defaultdict(list)
    for o in outcomes:
        for name in outcome_classes(o):
            classes[name].append(o["job_id"])

    for e in await es.events(since=since, kind_prefix="archbot.ci_fix", limit=1000):
        ok = json.loads(e["payload"] or "{}").get("ok")
        report.ci_fixes["ok" if ok else "failed"] = report.ci_fixes.get("ok" if ok else "failed", 0) + 1
        if not ok:
            classes["ci_red_unfixed"].append(e["job_id"] or "?")

    project_of: dict[str, str] = {}
    by_id = {}
    if store is not None:
        for job in await store.list_all():
            by_id[job.id] = job
            if job.project:
                project_of[job.id] = job.project
            if job.updated_at < since or not job.review_findings:
                continue
            for lens, severity, cls in review_findings(job.review_findings):
                key = f"{lens}/{severity}"
                report.review_lenses[key] = report.review_lenses.get(key, 0) + 1
                if cls:
                    classes[cls].append(job.id)
    report.classes = dict(classes)

    # Learnings: a class seen twice in the window, once per class per week.
    recent = {lr["finding_class"] for lr in await es.learnings(since=now - timedelta(days=7))}
    for name, jobs in report.classes.items():
        if len(jobs) < 2 or name in recent or name == "other":
            continue
        common = Counter(project_of[j] for j in jobs if j in project_of).most_common(1)
        await es.add_learning(name, f"{name}: {len(jobs)} occurrence(s) in {days} day(s)", jobs,
                              project=common[0][0] if common else None)
        report.learnings_added.append(name)

    # The replay set: failed jobs with what re-running them needs, bounded.
    bounds = instance.replay
    if bounds.per_class and bounds.max_jobs:
        for o in outcomes:
            job, names = by_id.get(o["job_id"]), outcome_classes(o)
            if names and job and job.snapshot and job.base_sha and job.repo_key:
                await es.mark_replayable(
                    job.id, ts=o["ts"], project=job.project or None, repo=job.repo_key,
                    base_branch=job.base_branch, base_sha=job.base_sha, finding_class=names[0],
                    issue=job.snapshot)
    await es.prune_replay_set(bounds.per_class, bounds.max_jobs)
    report.replay_set = len(await es.replay_set())

    # Work candidates from production signals; never from the factory's own events.
    budget = instance.limits.max_auto_issues_per_day - len(
        await es.candidates(since=now - timedelta(days=1)))
    for e in reversed(await es.events(since=since, limit=1000)):
        if budget <= 0:
            break
        if not e["kind"].startswith(("sentry.", "support.")) or e["origin"] == "agent":
            continue
        payload = json.loads(e["payload"] or "{}")
        fp = payload.get("fingerprint") or payload.get("id") or e["kind"]
        title = payload.get("title") or e["kind"]
        if await es.add_candidate(e["source"], str(fp), str(title)[:200], json.dumps(payload)[:2000]):
            report.candidates_added.append(str(title)[:120])
            budget -= 1
    return report
