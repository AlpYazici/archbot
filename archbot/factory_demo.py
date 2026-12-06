"""`archbot simulate --factory`: the whole factory, offline, in one run.

Real engine, real git (throwaway repos), real policy / event store /
observer / metrics; scripted stand-ins for the agent, the tracker, the wiki and
GitHub. The analysis documents are generated from the active profile's
analysis format, so the demo is valid for any profile. Nothing leaves the
machine.

    sub-task assigned, its parent has no business analysis ─ gate 0 stops it
    and asks the parent's reporter ─ analysis written (human), a comment
    re-checks ─ technical analyst (main + related repos) ─ plan with a
    question for the reporter ─ the answer re-plans ─ human approval
    ─ implementer (+ focused tests) ─ verify ─ review (verdict per criterion)
    ─ draft PR
    ─ human PR gets the mandatory review ─ CI red ─ fix ─ CI green
    ─ merge proposal ─ a question to the Assistant (its proposal stays
    pending) ─ night observer ─ metrics
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import git_ops
from .confluence_client import Page
from .confluence_storage import markdown_to_storage
from .metrics import compute
from .models import GitHubEvent, IssueContext, Person, TriggerEvent, TriggerKind
from .observer import observe
from .simulation import build_engine


def _table(cols: list[str], rows: list[list[str]]) -> str:
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out)


def business_doc(fmt, key: str) -> str:
    b = fmt.business
    ids = [b.criteria_id_pattern.split("-")[0].replace("\\", "") + f"-{i}" for i in (1, 2)]
    parts = [f"# {fmt.business_title(key)}", "", "Summary."]
    for h in b.required_headings_full:
        parts.append(f"## {h}")
        if h == b.criteria_heading:
            parts.append("As a beta user I want to see the beta flag.")
            parts.append(_table(b.criteria_columns, [
                [ids[0], "Visible", "Beta user", "Opens the page", "Flag shown", b.evidence_types[0]],
                [ids[1], "Hidden", "Regular user", "Opens the page", "Flag hidden", b.evidence_types[0]],
            ]))
        elif h == b.open_questions_heading:
            parts.append(_table(b.open_questions_columns,
                                [[b.none_row_value, "-", b.decided_status_value]]))
        else:
            parts.append("Text.")
    return "\n\n".join(parts)


def technical_doc(fmt, key: str, ids: list[str]) -> str:
    t = fmt.technical
    parts = [f"# {fmt.technical_title(key)}", "", "Summary."]
    for h in t.required_headings_full:
        parts.append(f"## {h}")
        if h == t.test_map_heading:
            parts.append(_table(t.test_map_columns, [
                [i, f"tests/test_feature.py {i}", fmt.business.evidence_types[0], "check the page"]
                for i in ids]))
        elif h == t.subtasks_heading:
            parts.append(_table(t.subtasks_columns, [["Add the flag", ", ".join(ids), "4", "#PR1-Flag"]]))
        else:
            parts.append("Text.")
    return "\n\n".join(parts)


@dataclass
class _Demo:
    """What the acts of the demo share: the engine with its stand-ins and the
    lines `steps` the run reports."""

    base: Path
    engine: Any
    state: dict
    runner: Any
    gh: Any
    repo: Any
    sub: IssueContext
    parent: IssueContext
    ids: list[str]
    steps: list[str]


async def _trigger(engine, kind, issue_id, **kw) -> None:
    await engine.handle(TriggerEvent(kind=kind, issue_id=issue_id, **kw))


def _asked(state: dict) -> str:
    """Who the last question went to."""
    return f"@{state['mentions'][-1]['to']}" if state.get("mentions") else "nobody"


async def _set_up(base: Path) -> _Demo:
    """The engine on a throwaway repo, the flow switched to what the demo plays,
    the sub-task and its parent (without a business analysis)."""
    engine, state = await build_engine(base)
    profile, runner, gh = engine.profile, engine.runner, engine.github
    fmt = profile.analysis
    t = profile.tracker
    t.fields.update(business_analysis="cf_business", technical_analysis="cf_technical")
    fmt.root_page_id = "1"
    flow = engine.policy.flow
    flow.require_business_analysis, flow.technical_analysis = True, "agent"
    flow.technical_analysis_template = "full"
    engine.settings.require_approval = True
    repo = engine.registry.repos[0]
    repo.verify = ["test -f feature.txt"]       # red until the implementer adds it
    engine.repo_by_slug = lambda slug: repo if slug == "example/demo" else None

    prefix = fmt.business.criteria_id_pattern.split("-")[0].replace("\\", "")
    ids = [prefix + f"-{i}" for i in (1, 2)]
    state["pages"] = [Page(id="1", title="Analyses", version=1, space_id="S")]
    parent = IssueContext(id="p100", identifier="DEMO-100", title="Beta flag", issue_type="Story",
                          url="local://DEMO-100", components=[repo.key],
                          reporter=Person(account_id="acc-reporter", name="Parent reporter"))
    sub = state["issue"]
    sub.parent = {"id": parent.id, "identifier": parent.identifier, "title": parent.title,
                  "issue_type": "Story"}
    state["issues"] = {parent.id: parent}
    return _Demo(base, engine, state, runner, gh, repo, sub, parent, ids, [])


async def _gate_zero(d: _Demo) -> None:
    """Act 1: the parent has no business analysis yet — the sub-task does not
    start, and the parent's reporter is asked for it."""
    await _trigger(d.engine, TriggerKind.ASSIGNED, d.sub.id)
    d.steps.append("gate 0 → " + d.state["comments"][-1].splitlines()[0][:90]
                   + f" (asked {_asked(d.state)})")


def _write_business_analysis(d: _Demo) -> None:
    """Act 2: the business analysis is written (human work) and linked; the
    technical analyst's document is scripted."""
    fmt = d.engine.profile.analysis
    d.state["pages"].append(Page(id="2", title=fmt.business_title("DEMO-100"), version=1,
                                 space_id="S",
                                 storage=markdown_to_storage(business_doc(fmt, "DEMO-100")),
                                 url="https://wiki.example/pages/2"))
    d.parent.business_analysis_url = "https://wiki.example/pages/2"
    d.runner.analysis_outputs = [
        f"<document>\n{technical_doc(fmt, d.sub.identifier, d.ids)}\n</document>"]


def _script_agents(d: _Demo) -> str:
    """Script the plan with a question for the reporter, the re-plan, the
    implementer's tests named after the criteria and the review; returns the
    review that finds every criterion met."""
    ids, runner = d.ids, d.runner
    plan = f"1. Add `feature.txt` for {d.sub.identifier}.\n2. Tag the tests with the criterion ids."
    runner.plan_outputs = [(f"{plan}\n<questions>\nShould regular users see a disabled flag, "
                           "or no flag at all?\n</questions>")]
    runner.replan_outputs = [(f"<plan>\n{plan}\n3. Regular users get no flag.\n</plan>\n"
                             "<questions></questions>")]
    runner.implement_writes = {
        "tests/test_feature.py": f"def test_{ids[0].lower().replace('-', '')}(): ...\n"
                                 f"def test_{ids[1].lower().replace('-', '')}(): ...\n"}
    all_met = ("<verdict>OK</verdict>\n<criteria>\n"
               + "\n".join(f"{i} | met | tests/test_feature.py" for i in ids) + "\n</criteria>")
    runner.review_outputs = [all_met]
    return all_met


async def _job_of(d: _Demo):
    return (await d.engine.store.get_for_issue(d.sub.id))[0]


async def _technical_analysis_and_plan(d: _Demo):
    """Act 3: a comment re-checks the gates; the technical analyst writes its
    analysis and the plan waits at the approval gate with its question."""
    await _trigger(d.engine, TriggerKind.COMMENT_MENTION, d.sub.id, comment_id="c-ba",
                   comment_body="The business analysis is linked now.", mentioned=False)
    ta_url = next((f["value"] for f in d.state.get("fields", []) if f["field"] == "cf_technical"),
                  None)
    d.steps.append(f"analysis linked, a comment re-checks the gates → technical analysis written "
                   f"by the analyst → {ta_url}")
    job = await _job_of(d)
    d.steps.append(f"sub-task planned with {len(job.questions)} question(s) for {_asked(d.state)}, "
                   "waiting at the approval gate")
    return job


async def _ask_from_dashboard(d: _Demo, job) -> None:
    """Act 4: ask mode — a question from the dashboard resumes the plan session
    read-only; the answer stays in the conversation, the gate stays."""
    posted = len(d.state["comments"])
    _, task = await d.engine.ui_ask(
        job, "dashboard", "Why a separate feature.txt and not a setting?")
    await task
    job = await _job_of(d)
    d.steps.append(
        f"asked from the dashboard → answered in the conversation (still {job.phase.value}, "
        f"{len(d.state['comments']) - posted} Jira comment(s))")


async def _answer_and_approve(d: _Demo):
    """Act 5: the reporter answers, the plan is updated, a human approves and the
    implementer opens the PR."""
    await _trigger(d.engine, TriggerKind.COMMENT_MENTION, d.sub.id, comment_id="c-answer",
                   comment_body="No flag at all for regular users.", mentioned=False)
    job = await _job_of(d)
    d.steps.append(
        f"answered → plan updated on the same session ({len(job.questions)} open question(s))")
    await _trigger(d.engine, TriggerKind.COMMENT_MENTION, d.sub.id,
                   comment_body=d.engine.profile.tracker.approval_words[0], mentioned=False)
    job = await _job_of(d)
    d.steps.append(f"approved → implemented with tests → PR {job.pr_url} "
                   f"(risk {job.risk_class}, criteria {job.criteria_verdict}, "
                   f"criteria tagged {len(job.criteria_covered)}/{len(job.criteria_ids)})")
    return job


async def _ask_after_pr(d: _Demo, job) -> None:
    """Act 6: ask after the PR — the worktree is gone, the pushed branch is
    checked out again (detached) for the read-only answer, then removed."""
    engine = d.engine
    _, task = await engine.ui_ask(job, "cli", "Which test covers the first criterion?")
    await task
    answered = (await engine.events.messages(job.id, limit=2000))[-1]["kind"] == "answer"
    d.steps.append(f"asked from the CLI after the PR → {'answered' if answered else 'no answer'} "
                   f"from the pushed branch (worktree removed again: "
                   f"{engine.sandbox.worktree(d.repo, job.branch) is None})")


async def _human_pr_review(d: _Demo) -> None:
    """Act 7: a human PR gets the mandatory factory review."""
    origin = d.base / "origin.git"
    contrib = d.base / "contrib"
    await git_ops.run_git(["clone", str(origin), str(contrib)], cwd=str(d.base))
    await git_ops.run_git(["checkout", "-b", "feature", "origin/test"], cwd=str(contrib))
    (contrib / "human.py").write_text("print('hello')\n")
    g = ["-c", "user.name=h", "-c", "user.email=h@h"]
    await git_ops.run_git([*g, "add", "-A"], cwd=str(contrib))
    await git_ops.run_git([*g, "commit", "-m", "human change"], cwd=str(contrib))
    await git_ops.run_git(["push", "origin", "feature:refs/pull/7/head"], cwd=str(contrib))
    await d.engine.handle_github(GitHubEvent(
        delivery_id="d7", kind="pull_request.opened", repo="example/demo", origin="human",
        pr_number=7, pr_url="https://github.com/example/demo/pull/7", head_ref="feature",
        base_ref="test"))
    d.steps.append(
        f"human PR #7 reviewed → {', '.join(r['event'] for r in d.gh.posted_reviews)} review posted")


async def _ci_red_then_green(d: _Demo, job, all_met: str) -> None:
    """Act 8: CI red on the bot PR → fix turn; CI green → merge proposal."""
    def ci(conclusion, sha):
        return GitHubEvent(delivery_id=f"ci-{sha}", kind="check_suite.completed",
                           repo="example/demo", origin="agent", pr_number=1, pr_url=job.pr_url,
                           head_ref=job.branch, head_sha=sha, conclusion=conclusion)
    d.runner.review_outputs = [all_met]         # the fix is re-reviewed, criteria included
    await d.engine.handle_github(ci("failure", "sha1"))
    await d.engine.handle_github(ci("success", "sha2"))
    d.steps.append("CI red → fix pushed; CI green → "
                   + ("merge proposed" if getattr(d.gh, "pr_comments", []) else "no proposal"))


async def _ask_assistant(d: _Demo, job) -> dict:
    """Act 9: the Assistant answers a question across the factory's records
    (rendered into its private folder first); the action it proposes waits for
    a person — nothing runs without a confirm."""
    engine = d.engine
    question = "Which job opened a PR, and is anything waiting for approval?"
    d.runner.assistant_outputs = [
        (f"{job.issue_identifier} opened {job.pr_url}; nothing waits at the approval gate "
        f"(FACTORY.md, jobs/).\n<action kind=\"say\" job=\"{job.id}\">Please add a changelog "
        "entry.</action>")]
    thread = await engine.assistant.create_thread(question, "cli")
    reply = await (await engine.assistant.start(thread, question, "cli"))
    root = Path(engine.settings.assistant_dir)
    files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*.md"))
    d.steps.append(f"asked the Assistant → answered from its folder ({len(files)} file(s)), "
                   f"{len(reply.actions)} action proposed, pending until a person confirms it")
    return {"question": question, "answer": reply.text, "files": files,
            "actions": [words for _, words in reply.actions]}


async def _learning_loop(d: _Demo, job, assistant: dict) -> dict:
    """Act 10: the night observer and the metrics; closes the engine and returns
    the demo's result."""
    engine = d.engine
    report = await observe(engine.events, engine.store, engine.instance, days=1)
    metrics = await compute(engine.events, days=1)
    events = list(reversed(await engine.events.events(limit=200)))
    conversation = await engine.events.messages(job.id, limit=2000)
    engine.close()
    return {"steps": d.steps, "comments": d.state["comments"], "events": events,
            "conversation": conversation, "assistant": assistant,
            "observer": report.to_markdown(), "metrics": metrics.to_markdown(), "job": job}


async def run_factory_demo(base: Path) -> dict:
    d = await _set_up(base)
    await _gate_zero(d)
    _write_business_analysis(d)
    all_met = _script_agents(d)
    job = await _technical_analysis_and_plan(d)
    await _ask_from_dashboard(d, job)
    job = await _answer_and_approve(d)
    await _ask_after_pr(d, job)
    await _human_pr_review(d)
    await _ci_red_then_green(d, job, all_met)
    assistant = await _ask_assistant(d, job)
    return await _learning_loop(d, job, assistant)
