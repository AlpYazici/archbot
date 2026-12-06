"""Work package compiler — the agent searches for nothing on its own.

For every job the orchestrator compiles, deterministically, what the agent
gets on top of the issue itself, and records a manifest of it on every run
(`runs.context`):

1. Fixed — the repo's CLAUDE.md and the harness (skills, rules of the active
   revision) are already in the worktree; the manifest only names them.
2. Job-specific — the parent's business and technical analysis pages (link
   fields from the profile, or found by title in the analysis space), parsed
   with the profile's analysis format: acceptance criteria with ids, open
   questions, the criterion-to-test map, the sub-task plan.
3. Dynamic — the repo's recent merged PRs and this repo's recent factory
   failures (event store).
4. System state — the latest deploy and open incidents (event store).
5. Related work — what else touches this work item's family and
   repositories: the parent's other sub-tasks, each repository's latest
   open PRs with the files they change, the open nightly-scan suggestions
   naming the issue, its parent or the repository, and the latest Slack
   channel messages naming the issue or its parent (masked). Picked in code,
   so the planner and the plan critic can see an overlap or a duplicate.

Every source is best-effort: a missing page or an unreachable API leaves a
note in the manifest, never fails the job.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import timedelta

from pydantic import BaseModel, Field

from .agent_roles import ROLE_FACTS
from .analysis import (
    criteria_block,
    own_criteria,
    parse_business,
    parse_technical,
    validate_business,
    validate_technical,
)
from .config import RepoConfig
from .confluence_storage import storage_to_sections, storage_to_text
from .github import repo_slug
from .models import IssueContext, utcnow

log = logging.getLogger(__name__)

_PAGE_CHARS = 12_000
# The dynamic and system-state sources: how much and how far back.
_RECENT_PRS = 5          # latest merged PRs per repository
_FAILURE_DAYS = 30       # recent factory failures per repository …
_FAILURES = 3            # … at most this many
_DEPLOY_DAYS = 14        # the latest deploy within
_INCIDENT_DAYS = 7       # open incidents within
_OPEN_PRS = 15           # latest updated open PRs per repository …
_PR_FILES = 10           # … each with at most this many of its files named
_REPO_SUGGESTIONS = 3    # open suggestions about a repository (those naming the issue: all)
_SLACK_DAYS = 30         # Slack messages naming the issue within …
_SLACK_MESSAGES = 5      # … at most this many
_RELATED_CHARS = 8_000


@dataclass
class GivenPage:
    """A page the analysis gates hold (read or just written — unpublished in
    dry_run): the work package uses it instead of fetching again."""

    title: str
    storage: str
    id: str | None = None
    version: int | None = None
    url: str | None = None


class WorkPackage(BaseModel):
    text: str = ""                      # prompt block (rendered in <work_package>)
    criteria: str | None = None         # compact criteria table (<acceptance_criteria>)
    criteria_ids: list[str] = Field(default_factory=list)
    user_story: str = ""                # the business analysis's (the PR body's)
    manifest: dict = Field(default_factory=dict)


def _clip(text: str, limit: int = _PAGE_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n… (truncated, {len(text)} chars)"


def _page_text(storage: str, keep: tuple[str, ...] = (), limit: int = _PAGE_CHARS) -> str:
    """A page's text within `limit`. Longer: the sections headed `keep` (the
    test map, the sub-task plan) stay whole and the others share what is
    left, each cut at its end — a head cut once dropped the test map."""
    text = storage_to_text(storage)
    if len(text) <= limit or not keep:
        return _clip(text, limit)
    wanted = {" ".join(h.split()).casefold() for h in keep}
    blocks = [(" ".join(sec.heading.split()).casefold() in wanted,
               (f"{'#' * sec.level} {sec.heading}\n{sec.text}" if sec.heading else sec.text).strip())
              for sec in storage_to_sections(storage)]
    blocks = [(kept, b) for kept, b in blocks if b]
    rest = [b for kept, b in blocks if not kept]
    share = max(0, limit - sum(len(b) for kept, b in blocks if kept)) // max(1, len(rest))
    out = [b if kept or len(b) <= share else b[:share] + "\n… (cut)" for kept, b in blocks]
    return "\n\n".join(out) + f"\n… (shortened from {len(text)} chars)"


async def _page(client, url: str | None, space_key: str | None, title: str | None):
    """A page by its link field, else by title in the analysis space."""
    page_id = client.page_id_from_url(url) if url else None
    if page_id:
        return await client.get_page(page_id)
    if space_key and title:
        return await client.find_page(space_key, title)
    return None


def _fixed_sources(projects, repos: list[RepoConfig], manifest: dict) -> None:
    """Section 1: name the harness entries and the repos' guidance injected into the worktree."""
    harness = projects.current().active()
    for kind in ("skills", "rules"):
        manifest["fixed"] += [f".claude/{kind}/{name}" for name in harness.entries(kind)]
    for repo in repos:
        if harness.repo_guidance(repo.key) is not None:
            manifest["fixed"].append(f"{repo.key}: CLAUDE.md (harness repos/{repo.key}.md)")


async def _analysis_pages(confluence_factory, parent: IssueContext | None, fmt, key: str,
                          manifest: dict):
    """The parent's business and technical analysis pages (None for each one not
    found); an unreachable wiki leaves a note in the manifest."""
    try:
        async with confluence_factory() as client:
            business = await _page(
                client, parent.business_analysis_url if parent else None,
                fmt.space_key if fmt else None, fmt.business_title(key) if fmt else None,
            )
            technical = await _page(
                client, parent.technical_analysis_url if parent else None,
                fmt.space_key if fmt else None, fmt.technical_title(key) if fmt else None,
            )
    except Exception as exc:  # noqa: BLE001 — pages enrich, never block
        log.info("analysis pages for %s unavailable: %s", key, exc)
        manifest["notes"].append(f"analysis pages unavailable: {exc}")
        business = technical = None
    return business, technical


def _business_section(business, issue: IssueContext, parent: IssueContext | None, fmt,
                      pkg: WorkPackage, manifest: dict):
    """The business analysis page's manifest entry, its criteria and user story
    into `pkg`; returns (the analysis this work item delivers, the whole one,
    all its criterion ids) or None without a format, and the prompt text."""
    manifest["pages"]["business"] = {"id": business.id, "version": business.version,
                                     "title": business.title}
    analysis = None
    if fmt is not None:
        ba = parse_business(business.storage, fmt)
        problems = validate_business(ba, fmt, short=False)
        whole, every = ba, [c.id for c in ba.criteria]
        if parent is not None:
            # A sub-task naming some of its parent's criteria delivers those.
            ba = own_criteria(ba, f"{issue.title}\n{issue.description or ''}", fmt)
        pkg.user_story = ba.user_story
        if ba.criteria:
            pkg.criteria = criteria_block(ba)
            pkg.criteria_ids = [c.id for c in ba.criteria]
            if others := [cid for cid in every if cid not in pkg.criteria_ids]:
                pkg.criteria += (f"\n\nOnly these criteria are this work item's; the business "
                                 f"analysis's others ({', '.join(others)}) belong to other "
                                 "work items.")
        manifest["pages"]["business"].update(
            criteria=len(ba.criteria), open_questions=ba.has_open_questions,
            problems=problems[:10],
        )
        analysis = (ba, whole, every)
    return analysis, (f"### Business analysis — {business.title}\n\n"
                      + _clip(storage_to_text(business.storage)))


def _technical_section(technical, issue: IssueContext, fmt, analysis, manifest: dict) -> str:
    """The technical analysis page's manifest entry (validated against the
    business analysis `analysis` of `_business_section`) and its prompt text."""
    manifest["pages"]["technical"] = {"id": technical.id, "version": technical.version,
                                      "title": technical.title}
    if fmt is not None and analysis is not None:
        ba, whole, every = analysis
        ta = parse_technical(technical.storage, fmt)
        # The sub-task's own analysis covers its criteria, the parent's all of them.
        mine = technical.title == fmt.technical_title(issue.identifier)
        manifest["pages"]["technical"]["problems"] = validate_technical(
            ta, ba if mine else whole, fmt, short=False, others=every)[:10]
    keep = (fmt.technical.test_map_heading, fmt.technical.subtasks_heading) if fmt else ()
    return f"### Technical analysis — {technical.title}\n\n" + _page_text(technical.storage, keep)


async def _dynamic_sections(repos: list[RepoConfig], events, github, manifest: dict) -> list[str]:
    """Section 3: per repository the recent merged PRs and the recent factory failures."""
    parts: list[str] = []
    outcomes = await events.outcomes(since=utcnow() - timedelta(days=_FAILURE_DAYS))
    for repo in repos:
        slug = repo_slug(repo.remote)
        if slug:
            try:
                merged = await github.recent_merged(slug, limit=_RECENT_PRS)
                manifest["dynamic"].setdefault("recent_prs", []).extend(m.get("url") for m in merged)
                if merged:
                    parts.append(f"### Recently merged PRs in {repo.key}\n\n" + "\n".join(
                        f"- {m.get('title')} ({m.get('url')})" for m in merged))
            except Exception as exc:  # noqa: BLE001
                manifest["notes"].append(f"recent PRs of {repo.key} unavailable: {exc}")
        failures = [o for o in outcomes
                    if o.get("repo") == repo.key and o.get("outcome") in ("failed", "blocked")
                    and o.get("reason")][-_FAILURES:]
        if failures:
            manifest["dynamic"].setdefault("past_failures", []).extend(o["job_id"] for o in failures)
            parts.append(f"### Recent factory failures in {repo.key} (avoid repeating them)\n\n"
                         + "\n".join(f"- {o['issue']}: {o['reason'][:300]}" for o in failures))
    return parts


async def _system_sections(events, manifest: dict) -> list[str]:
    """Section 4: the latest deploy and the open incidents."""
    parts: list[str] = []
    deploys = await events.events(since=utcnow() - timedelta(days=_DEPLOY_DAYS),
                                  kind_prefix="deploy.", limit=1)
    incidents = await events.events(since=utcnow() - timedelta(days=_INCIDENT_DAYS),
                                    kind_prefix="incident.", limit=5)
    if deploys:
        manifest["system"]["last_deploy"] = deploys[0]["ts"]
    if incidents:
        manifest["system"]["incidents"] = len(incidents)
        parts.append("### Open incidents (last 7 days)\n\n" + "\n".join(
            f"- {e['kind']} {e.get('repo') or ''} at {e['ts']}" for e in incidents))
    return parts


async def compile_package(
    *, projects, issue: IssueContext, parent: IssueContext | None, repos: list[RepoConfig],
    events, github, confluence_factory,
    business_page=None, technical_page=None, slack=None,
) -> WorkPackage:
    profile = projects.profile
    fmt = profile.analysis
    manifest: dict = {"fixed": [], "pages": {}, "dynamic": {}, "system": {}, "notes": []}
    parts: list[str] = []
    pkg = WorkPackage()

    # 1. fixed (injected into the worktree by job_worktrees.py; named here)
    _fixed_sources(projects, repos, manifest)

    # 2. job-specific: analysis pages of the parent
    key = (parent or issue).identifier
    if parent is not None or fmt is not None or business_page or technical_page:
        business, technical = await _analysis_pages(confluence_factory, parent, fmt, key, manifest)
        # Pages the analysis gates already read (or the analyst just wrote —
        # unpublished in dry_run) win over a second fetch.
        business = business_page or business
        technical = technical_page or technical
        analysis = None
        if business is not None:
            analysis, text = _business_section(business, issue, parent, fmt, pkg, manifest)
            parts.append(text)
        if technical is not None:
            parts.append(_technical_section(technical, issue, fmt, analysis, manifest))

    # 3. dynamic, per repository
    parts += await _dynamic_sections(repos, events, github, manifest)

    # 4. system state
    parts += await _system_sections(events, manifest)

    # 5. related work
    if related := await _related(issue, parent, repos, events, github, slack, manifest):
        parts.append("### Related work (check the plan against it: overlapping files, duplicates)\n\n"
                     + _clip(related, _RELATED_CHARS))

    pkg.text = "\n\n".join(parts)
    pkg.manifest = manifest
    return pkg


async def _related(issue: IssueContext, parent: IssueContext | None, repos: list[RepoConfig],
                   events, github, slack, manifest: dict) -> str:
    """The work package's related-work block (section 5); each source
    best-effort, its ids in `manifest["related"]`."""
    found: dict = {}
    out: list[str] = []
    siblings = [s for s in (parent.sub_issues if parent else []) if s.get("identifier") != issue.identifier]
    if siblings:
        found["siblings"] = [s.get("identifier") for s in siblings]
        out += [f"Other sub-tasks of {parent.identifier}:"] + [
            f"- {s.get('identifier')} · {s.get('state') or '?'} — {s.get('title', '')}" for s in siblings]
    for repo in repos:
        slug = repo_slug(repo.remote)
        if not slug:
            continue
        try:
            prs = await github.pulls(slug, "open", 1, _OPEN_PRS)
            lines = []
            for pr in prs:
                files = [f.get("filename") for f in await github.pr_files(slug, pr["number"])]
                more = f" (+{len(files) - _PR_FILES} more)" if len(files) > _PR_FILES else ""
                lines.append(f"- #{pr['number']} {pr.get('title', '')} ({(pr.get('user') or {}).get('login', '?')})"
                             f" — {', '.join(files[:_PR_FILES]) or 'no files'}{more}")
            if lines:
                found.setdefault("open_prs", []).extend(pr.get("html_url") for pr in prs)
                out += [f"Open PRs in {repo.key} (latest updated first):", *lines]
        except Exception as exc:  # noqa: BLE001 — related work enriches, never blocks
            manifest["notes"].append(f"open PRs of {repo.key} unavailable: {exc}")
    keys = [k for k in (issue.identifier, parent.identifier if parent else None) if k]
    picked, per_repo = [], {r.key: 0 for r in repos}
    for s in await events.suggestions():
        if s.get("status") in ("accepted", "dismissed"):
            continue
        ev = s.get("evidence") or {}
        if set(keys) & set(ev.get("issues") or []):
            picked.append(s)
        elif hit := next((r for r in ev.get("repos") or [] if per_repo.get(r, _REPO_SUGGESTIONS) < _REPO_SUGGESTIONS), None):
            per_repo[hit] += 1
            picked.append(s)
    if picked:
        found["suggestions"] = [s["id"] for s in picked]
        out += ["Open findings of the nightly scan and insights:"] + [
            f"- #{s['id']} {s.get('kind')}/{s.get('severity')}: {s.get('title')} — {(s.get('summary') or '')[:300]}"
            for s in picked]
    if slack is not None and keys:
        since = f"{(utcnow() - timedelta(days=_SLACK_DAYS)).timestamp():.6f}"
        msgs = [m for m in await events.slack_mentions(keys, since, _SLACK_MESSAGES)
                if not await slack.ignored(m["channel"], lookup=False)]
        if msgs:
            found["slack"] = [f"{m['channel']}:{m['ts']}" for m in msgs]
            out.append(f"Slack messages naming {' or '.join(keys)} (latest first):")
            for m in msgs:
                out.append(f"- #{await slack.name(m['channel'], lookup=False)} "
                           + (await slack.render([m], lookup=False)).strip())
    if found:
        manifest["related"] = found
    return "\n".join(out)


# Stages a source feeds (`sources` used_in). The work package is rendered into
# every phase prompt of a job (fix and revise run as implementing).
_PACKAGE_USE = ["planning", "testing", "implementing", "review", "screenshots"]
# Agent roles that work in a checkout (and see the harness), by stage.
_ROLE_STAGES = {"planner": "planning", "technical_analyst": "technical_analysis",
                "tester": "testing", "implementer": "implementing", "reviewer": "review",
                "screenshotter": "screenshots"}


def _loc(**values) -> list[dict]:
    """A source's location as ordered key / value pairs (empty values dropped)."""
    return [{"key": k, "value": str(v)} for k, v in values.items() if v not in (None, "")]


def sources(projects) -> list[dict]:
    """What the agents read, where it comes from and what it is used for,
    derived from the profile, the active harness revision and the policy
    (the agents' inputs in `roles`). Each row: `kind`, `location` (key /
    value pairs, shown as is), `used_in` (stages: all, analysis_gate,
    technical_analysis, planning, testing, implementing, review, screenshots, pr) and `access`
    (read | write)."""
    profile, flow = projects.profile, projects.policy.flow
    fmt, fields = profile.analysis, profile.tracker.fields
    rows = [{"kind": "issue", "location": _loc(projects=", ".join(profile.tracker.project_keys)),
             "used_in": ["all"], "access": "read"}]
    if fmt or fields.get("business_analysis"):
        rows.append({
            "kind": "business_analysis",
            "location": _loc(space=fmt and fmt.space_key, root_page=fmt and fmt.root_page_id,
                             title=fmt and fmt.business_title("<KEY>"),
                             field=fields.get("business_analysis")),
            # The technical analyst writes from it (technical_analysis.write).
            "used_in": (["analysis_gate"] if flow.require_business_analysis else [])
            + (["technical_analysis"] if flow.technical_analysis == "agent" else []) + _PACKAGE_USE,
            "access": "read",
        })
    if fmt or fields.get("technical_analysis"):
        rows.append({
            "kind": "technical_analysis",
            "location": _loc(space=fmt and fmt.space_key, title=fmt and fmt.technical_title("<KEY>"),
                             field=fields.get("technical_analysis"), mode=flow.technical_analysis),
            "used_in": (["technical_analysis"] if flow.technical_analysis != "off" else []) + _PACKAGE_USE,
            "access": "write" if flow.technical_analysis == "agent" else "read",
        })
    rows += [
        {"kind": "guidance", "location": _loc(file="harness/guidance.md"),
         "used_in": ["all"], "access": "read"},
        {"kind": "repo_claude_md", "location": _loc(file="CLAUDE.md"),
         "used_in": list(_ROLE_STAGES.values()), "access": "read"},
        {"kind": "repo_guidance", "location": _loc(file="harness/repos/<repo>.md"),
         "used_in": list(_ROLE_STAGES.values()), "access": "read"},
    ]
    harness = projects.current().active()
    for kind in ("rules", "skills"):
        for name in harness.entries(kind):
            rows.append({
                "kind": kind[:-1], "location": _loc(file=f"harness/{kind}/{name}"),
                "used_in": [s for r, s in _ROLE_STAGES.items() if harness.agent(r).sees(kind, name)],
                "access": "read",
            })
    rows += [
        {"kind": "pr_template", "location": _loc(file=f"harness/{profile.pr.template}"),
         "used_in": ["pr"], "access": "read"},
        {"kind": "recent_prs", "location": _loc(source="GitHub", limit=_RECENT_PRS),
         "used_in": _PACKAGE_USE, "access": "read"},
        {"kind": "past_failures", "location": _loc(source="event store", days=_FAILURE_DAYS, limit=_FAILURES),
         "used_in": _PACKAGE_USE, "access": "read"},
        {"kind": "system_state", "location": _loc(source="event store", deploy_days=_DEPLOY_DAYS,
                                                  incident_days=_INCIDENT_DAYS),
         "used_in": _PACKAGE_USE, "access": "read"},
    ]
    return rows


# The `sources` kinds a role's `inputs` list (its harness and docs are in `sees`).
_INPUT_KINDS = ("issue", "business_analysis", "technical_analysis", "recent_prs",
                "past_failures", "system_state")


def roles(settings, projects) -> dict:
    """Every agent role of the file set in scope (`GET /api/factory/agents`;
    a project's roles, or the instance's under `instance`), in order: its
    `[agents.<role>]` settings in the active revision, its facts
    (agent_roles.ROLE_FACTS), the rules / skills it gets (None outside a
    checkout: such a role never gets any; `all_*`: no list, so every entry,
    future ones too) and, in a checkout, the job inputs of its stage."""
    harness = projects.current().active()
    rows = [] if harness.instance else sources(projects)
    out = []
    for role in harness.roles:
        agent, facts, stage = harness.agent(role), ROLE_FACTS[role], _ROLE_STAGES.get(role)
        seen = {kind: [n.removesuffix(".md") for n in harness.entries(kind) if agent.sees(kind, n)]
                if facts.in_repo else None for kind in ("rules", "skills")}
        out.append({
            "role": role, "configured": role in harness.agents, "model": agent.model,
            "escalate_model": agent.escalate_model, "effort": agent.effort,
            "summary": facts.summary, "memory": facts.memory, "access": facts.access,
            "sees": list(facts.sees), **seen,
            "all_rules": facts.in_repo and agent.rules is None,
            "all_skills": facts.in_repo and agent.skills is None,
            # A source is written only at its own stage (the technical
            # analysis by the technical analyst); every other role reads it.
            "inputs": [{"kind": r["kind"], "location": r["location"],
                        "access": r["access"] if r["kind"] == stage else "read"} for r in rows
                       if facts.in_repo and r["kind"] in _INPUT_KINDS
                       and ("all" in r["used_in"] or stage in r["used_in"])],
        })
    # The model a role without one runs with: the runtime's default setting.
    return {"rev": harness.rev, "default_model": settings.agent_model, "roles": out}


def criteria_covered(ids: list[str], test_text: str) -> list[str]:
    """Criterion ids that appear in the test changes, tolerant of the forms
    test names take: `AC-2`, `AC_2`, `ac2`."""
    found = []
    for cid in ids:
        m = re.match(r"([A-Za-z]+)[-_ ]?(\d+)$", cid)
        pattern = (rf"(?<![A-Za-z0-9]){m.group(1)}[-_ ]?{m.group(2)}(?!\d)" if m else re.escape(cid))
        if re.search(pattern, test_text, re.IGNORECASE):
            found.append(cid)
    return found
