"""Intake: a first look at new work another system filed into the tracker.

A project's `[intake] jql` names the issues to look at — e.g. the support
tickets a platform transfers into Jira, by the field it fills. Every such
issue created in the last `since_days` gets ONE read-only look, at most
`per_day` a day, by the deep-analyst role: the similar issues and open
work (its live tools), where in the code the problem likely lives and why
(the repositories of the issue's components mounted read-only — without
any, the project's clones —, plus the knowledge folder's repo maps), the questions it leaves open, acceptance
criteria to start the analysis from and whether one small sub-task could
deliver it. The look is posted once on the issue — the bot's comment,
mentioning nobody — and nothing is assigned, created or changed: a person
decides. Organization-free: which issues, and in what language, is the
profile's.

The repo picker (`pick_repos`) is the same kind of look at a sub-task
assigned to the bot that no component places and whose text names no repo
key: the same role, low effort, over the project's clones and the maps,
answering which repos and why; code keeps only the project's keys.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from . import analyst_run
from .config import RepoConfig
from .models import IssueContext, Phase, utcnow

log = logging.getLogger(__name__)

# The issue text a look gets at most, and the repo picker's reason kept.
_TEXT_CHARS = 6000
_WHY_CHARS = 500

INTAKE_SYSTEM = (
    "You are the software factory's INTAKE analyst. A new issue was filed — often a "
    "user's support request — and gets your first look before a person works on it. "
    "Investigate, never modify anything: search the tracker for similar issues and "
    "open work (your live tools), read the code of the repositories mounted "
    "read-only (paths in the prompt) and the knowledge folder's repository maps to "
    "find where the problem likely lives. Be concrete and brief; say what you could "
    "not verify. Answer with an <intake> block in markdown, these sections:\n"
    "## Summary (one or two sentences: what is asked or broken)\n"
    "## Similar work (issue keys / PRs with one line each, or none)\n"
    "## Where it likely lives (repository, files or modules, and why)\n"
    "## Open questions (what the reporter must still say; none if clear)\n"
    "## Acceptance criteria (a draft: Given / When / Then rows)\n"
    "## Size (S, M or L, and whether one small sub-task could deliver it)"
)

_INTAKE_RE = re.compile(r"<intake>\s*(.*?)\s*</intake>", re.DOTALL | re.IGNORECASE)
_ORDER_BY_RE = re.compile(r"\s+order\s+by\s+.*$", re.DOTALL | re.IGNORECASE)

PICK_SYSTEM = (
    "You pick the repository a sub-task's change belongs in: the sub-task names no "
    "component. Read the task, the code of the repositories mounted read-only (paths in "
    "the prompt) and the knowledge folder's repository maps; never modify anything. "
    "Answer with <repos>key</repos> — keys from the prompt's list only, comma-separated, "
    "the fewest that deliver the task; empty when none clearly fits — and "
    "<why>one or two sentences: what in the code makes it the place</why>."
)
_REPOS_RE = re.compile(r"<repos>(.*?)</repos>", re.DOTALL | re.IGNORECASE)
_WHY_RE = re.compile(r"<why>\s*(.*?)\s*</why>", re.DOTALL | re.IGNORECASE)


async def run(engine) -> list[str]:
    """One intake pass in the project in scope: the new issues its `jql`
    matches, each looked at once. Returns the keys looked at."""
    cfg = engine.profile.intake
    if not cfg.jql or not cfg.per_day or await engine.brakes():
        return []
    # The looks STARTED today count against per_day, the failed ones too.
    today, counter = utcnow().date().isoformat(), f"intake.day:{engine.project_key()}"
    day = await engine.store.get_setting(counter) or {}
    started = day.get("n", 0) if day.get("date") == today else 0
    if started >= cfg.per_day:
        return []
    # A query copied from a Jira filter ends in its own ORDER BY.
    jql = _ORDER_BY_RE.sub("", cfg.jql)
    async with engine.tracker_factory() as tr:
        found = await tr.search(f"({jql}) AND created >= -{cfg.since_days}d ORDER BY created ASC",
                                limit=50)
    done = []
    for it in found:
        key = it.get("key")
        if not key or await engine.store.get_setting(f"intake:{key}") is not None:
            continue
        # Once, whatever happens next: a failing look is logged, never retried in a loop.
        await engine.store.set_setting(f"intake:{key}", {"at": utcnow().isoformat()})
        started += 1
        await engine.store.set_setting(counter, {"date": today, "n": started})
        try:
            await look(engine, key)
        except Exception:
            log.exception("intake look at %s failed", key)
        done.append(key)
        if started >= cfg.per_day:
            break
    return done


async def look(engine, key: str, post: bool = True) -> str | None:
    """The first look at issue `key`, posted on it unless `post` is off (a
    preview: nothing written, not counted against `per_day`); its text."""
    async with engine.tracker_factory() as tr:
        issue = engine.mask_issue(await tr.get_issue(key))
    own = {r.key for r in engine.project_repos()}
    repos = [r for r in engine.registry.resolve_all(issue.components, engine.project_key())
             if r.key in own][:3]
    job = analyst_run.loop_job(f"intake-{key}", issue.title)
    await engine.store.save(job)
    snapshots: dict[str, str] = {}
    workdir = analyst_run.workdir(engine, f"intake-{key}")
    try:
        for repo in repos:
            try:
                snapshots[repo.key] = await engine.sandbox.prepare_snapshot(repo, f"intake-{key}")
            except Exception as exc:  # noqa: BLE001 — the look goes on without that repo
                log.warning("intake %s: repo %s not mounted: %s", key, repo.key, exc)
        # No component names a repository (a support ticket rarely does): the
        # project's clones, read-only, as the Assistant reads them.
        related = snapshots or _clones(engine)
        mounted = _mounted(engine, related) or "none (find the repository in the maps)"
        if related and not snapshots:
            mounted += " (the issue names no component: find the right one with the maps)"
        text = (issue.description or "")[:_TEXT_CHARS]
        prompt = (f"Issue {issue.identifier} ({issue.issue_type or 'issue'}): {issue.title}\n\n{text}\n\n"
                  f"Components: {', '.join(issue.components) or 'none'}\n"
                  f"Repositories mounted read-only: {mounted}")
        system = f"{INTAKE_SYSTEM}\n\nWrite in {engine.profile.language}."
        async with engine.live_tools() as tools:
            result = await analyst_run.run(engine, job, "deep_analyst", system, prompt, workdir,
                                           related=related, phase="intake", tools=tools)
        job.phase = Phase.DONE if result.ok else Phase.ERROR
        await engine.store.save(job)
        if not result.ok:
            log.warning("intake look at %s: %s", key, result.error)
            return None
        m = _INTAKE_RE.search(result.text or "")
        body = (m.group(1) if m else (result.text or "")).strip()
        if not body or not post:
            return body or None
        msgs = engine.profile.messages
        await engine.comment(issue.id,
                             f"🔎 **{msgs.intake_title}**\n\n{body}\n\n_{msgs.intake_note}_",
                             mirror=False)
        await engine.record(engine.events.record_event(
            "archbot", "archbot.intake", origin="agent", issue=issue.identifier,
            payload={"repos": list(related)}))
        return body
    finally:
        for path in snapshots.values():
            await engine.sandbox.cleanup(path)


def _clones(engine) -> dict[str, str]:
    """The project's repository clones on disk (key -> host path)."""
    return {r.key: r.local_path for r in engine.project_repos() if Path(r.local_path).is_dir()}


def _mounted(engine, related: dict[str, str]) -> str:
    """Where a run finds the repositories mounted for it, as its prompt says."""
    return ", ".join((f"{k} at /repos/{k}" if engine.settings.run_agent_in_container
                      else f"{k} at {p}") for k, p in related.items())


async def pick_repos(engine, issue: IssueContext) -> tuple[list[RepoConfig], str]:
    """The repo picker: one read-only, low-effort look by the deep-analyst
    role at a sub-task no component places (its and its parent's title and
    description, masked), the project's clones and the knowledge folder's
    maps. Its `<repos>` keys are kept only when they are the project's; the
    picked repos and its `<why>`, or ([], "") — nothing valid, a failed
    run, the brakes on."""
    repos = engine.project_repos()
    if not repos or await engine.brakes():
        return [], ""
    texts = [("Sub-task", issue)]
    if parent := await engine.parent_context(issue):
        texts.append(("Parent", engine.mask_issue(parent)))
    name = f"repo-pick-{issue.identifier}"
    job = analyst_run.loop_job(name, issue.title)
    await engine.store.save(job)
    clones = _clones(engine)
    prompt = "\n\n".join(f"{label} {it.identifier}: {it.title}\n\n{(it.description or '')[:_TEXT_CHARS]}"
                         for label, it in texts)
    prompt += (f"\n\nRepository keys: {', '.join(r.key for r in repos)}\n"
               f"Mounted read-only: {_mounted(engine, clones) or 'none (use the maps)'}")
    system = f"{PICK_SYSTEM}\n\nWrite the why in {engine.profile.language}."
    result = await analyst_run.run(engine, job, "deep_analyst", system, prompt,
                                   analyst_run.workdir(engine, name), related=clones, effort="low",
                                   phase="repo_pick")
    job.phase = Phase.DONE if result.ok else Phase.ERROR
    await engine.store.save(job)
    if not result.ok:
        log.warning("repo pick for %s: %s", issue.identifier, result.error)
        return [], ""
    text = result.text or ""
    keys, why = _REPOS_RE.search(text), _WHY_RE.search(text)
    by_key = {r.key: r for r in repos}
    picked = [by_key[k] for k in dict.fromkeys(re.split(r"[\s,`]+", keys.group(1) if keys else ""))
              if k in by_key]
    return (picked, why.group(1)[:_WHY_CHARS] if why else "") if picked else ([], "")


async def post_candidates(engine) -> list[str]:
    """The sub-tasks of the project in scope a person may hand to the bot,
    listed in its Slack channel (`[intake] candidates_jql`; nightly in
    `archbot sweep`): each query hit whose components resolve to a
    repository with verify commands and whose parent links a business
    analysis — what the bot's gates need. Assigns nothing. Returns the keys."""
    cfg, slack = engine.profile.intake, engine.profile.slack
    if not (cfg.candidates_jql and slack.channel and engine.slack.enabled()):
        return []
    async with engine.tracker_factory() as tr:
        found = await tr.search(cfg.candidates_jql, limit=30)
    lines, keys = [], []
    for it in found:
        async with engine.tracker_factory() as tr:
            issue = await tr.get_issue(it["key"])
        repos = engine.registry.resolve_all(await engine.issue_components(issue),
                                            engine.project_key())
        parent = await engine.parent_context(issue)
        if not (repos and all(r.verify for r in repos) and parent and parent.business_analysis_url):
            continue
        keys.append(issue.identifier)
        lines.append(f"• {issue.identifier} — {issue.title} ({', '.join(r.key for r in repos)}): {issue.url}")
    if lines:
        await engine.slack.client.post(
            slack.channel, engine.profile.messages.candidates + "\n" + "\n".join(lines[:15]))
    return keys
