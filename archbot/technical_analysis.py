"""Analysis gates and the technical analyst — steps of the code-production
flow, before planning (policy `[flow]`).

1. Gate 0 — business analysis (`require_business_analysis`): the work item's
   owner (the sub-task's parent, or the item itself) must link a business
   analysis page that parses with the profile's analysis format, has
   acceptance criteria and no open question. Writing it is human work; the
   factory only checks it.
2. Technical analysis (`technical_analysis` = agent | human | off): an
   existing page (the item's own link, else its parent's) is used as is.
   Missing: `human` stops the flow, `agent` runs the technical analyst —
   read-only on a base snapshot of the main repository plus snapshots of its
   related repositories (`RepoConfig.related`; the analyst may ask for up to
   `max_extra_repos` more) — validates the document in code (two correction
   turns, the second with the role's escalation model) and publishes it
   under the owner's work page, linked on the item itself. No human gate:
   the flow continues.

The analyst never writes to the wiki or the tracker; every write honors
dry_run.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from .analysis import (
    own_criteria,
    parse_business,
    parse_technical,
    still_open,
    validate_business,
    validate_technical,
)
from .confluence_storage import markdown_to_storage, storage_to_text
from .models import IssueContext, Job, Phase
from .profile_messages import MessagesProfile, english
from .system_prompts import ESCALATE_RE
from .workpackage import GivenPage

log = logging.getLogger(__name__)

_DOC_RE = re.compile(r"<document>\s*(.*?)\s*</document>", re.DOTALL | re.IGNORECASE)
_NEED_RE = re.compile(r"<need_repos>\s*(.*?)\s*</need_repos>", re.DOTALL | re.IGNORECASE)
MAX_CORRECTIONS = 2


@dataclass
class Analyses:
    """What the gates found (or produced) for one work item."""

    business_page: object | None = None        # confluence_client.Page or workpackage.GivenPage
    technical_page: object | None = None
    written: bool = False                      # the technical analyst wrote it now


class GateClosed(Exception):
    """A gate refused the work item. The reason — `[messages]` `key` with
    `fields`; the message is its English default, the job's error — and the
    concrete `problems` — what is missing, which open questions block — go
    to the tracker, addressed to whoever can fix them."""

    def __init__(self, key: str, problems: list[str] | None = None, **fields):
        super().__init__(english(key, **fields))
        self.key, self.fields = key, fields
        self.problems = problems or []

    def said(self, messages: MessagesProfile) -> str:
        """The reason in the project's `[messages]`."""
        return getattr(messages, self.key).format(**self.fields)


async def _read(engine, url: str | None, title: str | None):
    fmt = engine.profile.analysis
    async with engine.confluence_factory() as cf:
        pid = cf.page_id_from_url(url) if url else None
        if pid:
            return await cf.get_page(pid)
        if fmt and title:
            return await cf.find_page(fmt.space_key, title)
    return None


async def gates(engine, issue: IssueContext, parent: IssueContext | None,
                jobs: list[Job], repos: list) -> Analyses:
    """Run the analysis gates for a work item about to be planned. Raises
    GateClosed with the reason when the flow must stop."""
    flow, fmt, m = engine.policy.flow, engine.profile.analysis, engine.profile.messages
    owner = parent or issue
    out = Analyses()
    if not (flow.require_business_analysis or flow.technical_analysis != "off"):
        return out
    if fmt is None:
        raise GateClosed("gate_no_format")

    ba = None
    if flow.require_business_analysis or owner.business_analysis_url:
        page = await _read(engine, owner.business_analysis_url, fmt.business_title(owner.identifier))
        if page is None:
            if flow.require_business_analysis:
                raise GateClosed(
                    "gate_no_business",
                    [m.gate_link_business.format(issue=owner.identifier, space=fmt.space_key,
                                                 title=fmt.business_title(owner.identifier))],
                    issue=owner.identifier)
        else:
            ba = parse_business(page.storage, fmt)
            out.business_page = page
            if flow.require_business_analysis and not ba.criteria:
                short = (owner.issue_type or "") not in fmt.full_template_issue_types
                raise GateClosed("gate_no_criteria", validate_business(ba, fmt, short=short),
                                 issue=owner.identifier)
            if flow.require_business_analysis and ba.has_open_questions:
                raise GateClosed(
                    "gate_open_questions",
                    [m.gate_question_owner.format(question=q.text, owner=q.owner) if q.owner else q.text
                     for q in still_open(ba.open_questions, fmt)],
                    issue=owner.identifier)

    if flow.technical_analysis == "off":
        return out
    if ba is not None and parent is not None:
        ba = own_criteria(ba, f"{issue.title}\n{issue.description or ''}", fmt)
    url = issue.technical_analysis_url or (parent.technical_analysis_url if parent else None)
    page = await _read(engine, url, fmt.technical_title(issue.identifier))
    if page is None and parent is not None and not url:
        page = await _read(engine, None, fmt.technical_title(parent.identifier))
    if page is not None:
        out.technical_page = page
        return out
    if flow.technical_analysis == "human":
        title = fmt.technical_title(issue.identifier)
        link = (m.gate_link_technical_parent.format(issue=issue.identifier, parent=parent.identifier,
                                                    title=title) if parent
                else m.gate_link_technical.format(issue=issue.identifier, title=title))
        raise GateClosed("gate_no_technical", [link], issue=issue.identifier)
    storage, url = await write(engine, issue, owner, jobs[0], repos, ba,
                               out.business_page.storage if out.business_page else None)
    out.technical_page = GivenPage(fmt.technical_title(issue.identifier), storage, url=url)
    out.written = True
    return out


def _layout(fmt, full: bool) -> tuple[list[str], list[str]]:
    t = fmt.technical
    headings = t.required_headings_full if full else t.required_headings_short
    tables = [f"under '{t.test_map_heading}': | " + " | ".join(t.test_map_columns)
              + " | (one row per acceptance criterion id)"]
    if full:
        tables.append(f"under '{t.subtasks_heading}': | " + " | ".join(t.subtasks_columns)
                      + f" | (each ≤ {t.subtask_max_hours} h, ≥ 1 criterion id)")
    return headings, tables


async def write(engine, issue: IssueContext, owner: IssueContext, job: Job, repos: list,
                ba, business_storage: str | None) -> tuple[str, str | None]:
    """Run the technical analyst; returns (storage, url — None in dry_run)."""
    fmt, flow = engine.profile.analysis, engine.policy.flow
    full = flow.technical_analysis_template == "full" or (
        flow.technical_analysis_template == "auto"
        and (issue.issue_type or "") in fmt.full_template_issue_types)
    headings, tables = _layout(fmt, full)
    title = fmt.technical_title(issue.identifier)
    business_text = storage_to_text(business_storage) if business_storage else None
    # The analyst reads the whole business analysis: the criteria a sibling
    # sub-task delivers may be in its test map too.
    siblings = [c.id for c in parse_business(business_storage, fmt).criteria] if business_storage else []
    main = repos[0]
    snapshots: dict[str, str] = {}
    # Progress is the dashboard's; the plan comment links the page.
    await engine.record_message(job, "system", "status",
                                f"Writing the technical analysis (`{title}`)…")
    workdir = await engine.sandbox.prepare_snapshot(main, issue.identifier)
    # The analyst's exploration stays in its own session: the planner gets
    # the written document through the work package, not that context.
    build_session = job.agent_session_id
    try:
        wanted = [k for r in repos for k in [r.key, *r.related] if k != main.key]
        await _mount(engine, issue, wanted, snapshots)
        problems: list[str] | None = None
        model = None
        session = None
        extra_asked = False
        for attempt in range(MAX_CORRECTIONS + 2):
            async with engine.live_tools() as tools:
                result = await engine.steered_run(
                    issue, job, Phase.PLANNING, "technical_analysis", workdir,
                    lambda h, on_step, home, fb=problems, s=session, m=model: engine.runner.technical_analysis(
                        issue, workdir, title=title, headings=headings, tables=tables,
                        business_text=business_text, related=dict(snapshots), feedback=fb,
                        session_id=s, agent_home=home, on_step=on_step, handle=h, model_override=m,
                        tools=tools,
                    ),
                )
            if not result.ok:
                raise RuntimeError(result.error or "technical analysis run failed")
            session = job.agent_session_id
            text = result.text or ""
            need = _NEED_RE.search(text)
            if need and not extra_asked:
                extra_asked = True
                keys = [k.strip() for k in re.split(r"[,\s]+", need.group(1)) if k.strip()]
                await _mount(engine, issue, keys[: flow.max_extra_repos], snapshots)
                problems = [f"repositories now mounted: {', '.join(snapshots) or 'none'}; write the document"]
                continue
            esc = ESCALATE_RE.search(text)
            escalate_to = (engine.projects.current().active()
                           .agent("technical_analyst").escalate_model)
            if esc and escalate_to and model is None:
                model, session, problems = escalate_to, None, None   # fresh, stronger run
                await engine.record(engine.events.record_event(
                    "archbot", "archbot.escalated", origin="agent", issue=issue.identifier,
                    job_id=job.id, payload={"role": "technical_analyst", "model": model,
                                            "reason": esc.group(1)[:300]}))
                continue
            m = _DOC_RE.search(text)
            doc = m.group(1) if m else ""
            storage = markdown_to_storage(doc)
            problems = validate_technical(parse_technical(storage, fmt), ba, fmt, short=not full,
                                          others=siblings) if ba is not None else []
            if not doc:
                problems = ["no <document>…</document> block in the answer"] + problems
            if not problems:
                break
            if attempt >= 1 and escalate_to and model is None:
                model = escalate_to       # the last correction runs on the stronger model
        if problems:
            raise RuntimeError("technical analysis rejected by the validator: " + "; ".join(problems)[:600])
        url = await _publish(engine, owner, fmt, title, storage)
        field = engine.profile.tracker.fields.get("technical_analysis")
        if field and url:
            try:
                async with engine.tracker_factory() as tr:
                    await tr.set_field(issue.id, field, url)
            except Exception as exc:  # noqa: BLE001 — the page exists; the link is a convenience
                log.warning("technical-analysis link on %s not set: %s", issue.identifier, exc)
        await engine.record_message(job, "system", "status",
                                    f"Technical analysis: {url or '[dry_run] page not written'}")
        await engine.record(engine.events.record_event(
            "archbot", "archbot.analysis.technical", origin="agent", issue=issue.identifier,
            job_id=job.id, payload={"url": url, "repos": [main.key, *snapshots], "model": model},
        ))
        return storage, url
    finally:
        job.agent_session_id = build_session
        await engine.sandbox.cleanup(workdir)
        for path in snapshots.values():
            await engine.sandbox.cleanup(path)


async def _mount(engine, issue: IssueContext, keys: list[str], snapshots: dict[str, str]) -> None:
    """Read-only snapshots of the repos `keys` names — the project's own only."""
    own = {r.key: r for r in engine.project_repos()}
    for key in keys:
        repo = own.get(key)
        if repo is None or key in snapshots:
            continue
        try:
            snapshots[key] = await engine.sandbox.prepare_snapshot(repo, f"{issue.identifier}-ro")
        except Exception as exc:  # noqa: BLE001 — a missing related repo only narrows the view
            log.warning("related repo %s not mounted: %s", key, exc)


async def _publish(engine, owner: IssueContext, fmt, title: str, storage: str) -> str | None:
    """Create or update the page under the owner's work page; URL or None (dry_run)."""
    async with engine.confluence_factory() as cf:
        page = await cf.find_page(fmt.space_key, title)
        if page is not None:
            updated = await cf.update_page(page, storage)
            return updated.url if updated else None
        work_title = f"{owner.identifier} · {owner.title}"
        work = await cf.find_page(fmt.space_key, work_title)
        if work is None:
            if not fmt.root_page_id:
                raise RuntimeError(f"no work page '{work_title}' and no root_page_id configured")
            root = await cf.get_page(fmt.root_page_id)
            work = await cf.create_page(root.space_id, root.id, work_title, "<p></p>")
            if work is None:  # dry_run
                return None
        created = await cf.create_page(work.space_id, work.id, title, storage)
        return created.url if created else None
