"""The plan as a human sees it at the gate: the plan comment with its KPIs and excerpt,
and the questions section.
"""

from __future__ import annotations

import re

from .. import policy as pol
from ..adf import MENTION
from ..models import IssueContext, Job, Person
from ..profile_messages import MessagesProfile
from ..prompts import plan_section
from ..workpackage import criteria_covered
from .approvals import ApprovalsPart
from .contracts import LIST_MARK_RE
from .tiers import resolve_tier
from .tracker_io import address, repo_tag


def questions_section(questions: list[str], person: Person | None, m) -> str:
    """The questions part of a plan comment, addressed to `person`, in the
    profile's `[messages]` (`m`)."""
    ask = address(person, m.questions_ask)
    return (f"\n\n### ❓ {m.questions}\n\n{ask}\n" + "\n".join(f"- {q}" for q in questions)
            + f"\n\n{m.questions_after}")


def _plan_check_kpi(m: MessagesProfile, gaps: list[str] | None, revised: bool) -> str | None:
    """The plan critic's result in the plan comment's header; None when it
    did not run or its check failed (`gaps` None)."""
    if gaps is None:
        return None
    if not gaps:
        return m.plan_check_ok
    return (m.plan_check_revised if revised else m.plan_check_open).format(n=len(gaps))


# A token the plan's "Files to touch" names counts as a file when its last
# segment ends in a common file extension (not `Type.member` code).
_FILE_EXT_RE = re.compile(
    r"\.(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|go|rs|java|kt|kts|swift|dart|rb|php|cs|c|h|cc|cpp|hpp|"
    r"md|mdx|rst|txt|json|ya?ml|toml|ini|cfg|conf|env|example|sql|sh|bash|css|scss|less|html|"
    r"vue|svelte|xml|gradle|lock|proto|graphql|gql|tf|dockerfile)$", re.IGNORECASE)


def _plan_kpis(m: MessagesProfile, job: Job, policy: pol.Policy) -> list[str]:
    """The plan comment's KPIs, computed in code from the plan and the job:
    the files its "Files to touch" section names (the plan's, without one),
    the risk class the paths the plan names predict (and its high-risk
    ones, as the approval gate sees them), the job's criteria and how many
    of them its "Acceptance criteria" section maps, the open questions."""
    plan = job.plan_text or ""
    files = [p for p in pol.paths_in_text(plan_section(plan, "files") or plan)
             if _FILE_EXT_RE.search(p)]                          # no directory, no `Type.member`
    paths = pol.paths_in_text(plan)
    risk = m.plan_risk.format(risk=f"**{pol.risk_class(paths, policy)}**")
    if risky := pol.high_paths(paths, policy):
        more = ", …" if len(risky) > 3 else ""
        risk += " (" + ", ".join(f"`{p}`" for p in risky[:3]) + more + ")"
    kpis = [m.plan_files.format(n=len(files)), risk]
    if ids := job.criteria_ids:
        mapped = criteria_covered(ids, plan_section(plan, "acceptance criteria") or plan)
        kpis.append(m.plan_criteria.format(ids=", ".join(ids), mapped=len(mapped), total=len(ids)))
    if job.questions:
        kpis.append(m.plan_questions.format(n=len(job.questions)))
    return kpis


# The plan comment's excerpt of the plan's approach: at most this many
# sentences and characters.
_EXCERPT_SENTENCES = 2
_EXCERPT_CHARS = 300
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+")


def _plan_excerpt(plan: str) -> str:
    """The first sentences of the plan's Approach section (without one, of
    the plan itself) on one line, clipped."""
    body = plan_section(plan, "approach") or plan
    lines = [LIST_MARK_RE.sub("", ln.strip()) for ln in body.splitlines()
             if ln.strip() and not ln.lstrip().startswith("#")]
    text = " ".join(_SENTENCE_END_RE.split(" ".join(lines))[:_EXCERPT_SENTENCES])
    return text if len(text) <= _EXCERPT_CHARS else text[: _EXCERPT_CHARS - 1].rstrip() + "…"


class PlanCommentPart(ApprovalsPart):
    """The plan comment."""

    def _plan_comment(
        self, issue: IssueContext, job: Job, title: str, *, multi: bool, person: Person | None,
        gate: bool, note: str = "", gaps: list[str] | None = None, revised: bool = False,
        ta_url: str | None = None,
    ) -> str:
        """A plan (or re-plan) comment, short and in the profile's
        `[messages]`: a header of KPIs computed in code (`_plan_kpis`, the
        plan critic's result), the plan's approach in a sentence or two,
        `note` (a re-plan's summary of what changed), the technical analysis
        written for it, the open questions addressed to `person`, the
        approval hint when this comment is the gate, then the full plan (and
        the critic's gaps) collapsed."""
        m = self.profile.messages
        critic = _plan_check_kpi(m, gaps, revised)
        rush = "🚨 " if resolve_tier(issue, self.profile.tracker).urgent else ""
        kpis = [*_plan_kpis(m, job, self.policy), *([critic] if critic else [])]
        header = " · ".join([f"{rush}{repo_tag(job, multi)}📋 **{title}**", *kpis])
        link = f"📄 {self.profile.pr.technical_analysis_label}: {ta_url}" if ta_url else ""
        body = "\n\n".join(p for p in (header, _plan_excerpt(job.plan_text or ""), note, link) if p)
        if job.questions:
            body += questions_section(job.questions, person, m)
        if gate:
            body += "\n\n⏸️ " + address(person, self._approval_hint())
        details = job.plan_text or ""
        if gaps:
            details += f"\n\n#### 🧐 {critic}\n" + "\n".join(f"- {g}" for g in gaps)
        return f"{body}\n\n:::expand {m.plan_details}\n{details}\n:::"

    async def _post_plan(self, issue: IssueContext, job: Job, body: str, person: Person | None) -> None:
        """Post a plan (or re-plan) comment; one asking `person` — its open
        questions, or its approval at the gate — mentions them, and the
        questions are recorded so the wait for the answers is measurable."""
        await self.comment(issue.id, body, mention=person if MENTION in body else None)
        if not job.questions:
            return
        await self.record(self.events.record_event(
            "archbot", "archbot.question_asked", origin="agent", issue=issue.identifier,
            repo=job.repo_key, job_id=job.id,
            payload={"count": len(job.questions), "to": person.account_id if person else None},
        ))
