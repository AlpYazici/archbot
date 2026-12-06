"""The analysis gates and agent roles of the code-production flow: gate 0
(business analysis; a closed gate asks the parent's reporter and re-checks
on the next comment), the in-flow technical analyst (related repos, extra
repos on request, escalation), implementer escalation, per-role harness and
per-role models."""

from pathlib import Path

from test_verify import ScriptedVerifier

from archbot.agent_runner import AgentRunner
from archbot.confluence_client import Page
from archbot.confluence_storage import markdown_to_storage
from archbot.factory_demo import business_doc, technical_doc
from archbot.models import IssueContext, Person, TriggerEvent, TriggerKind
from archbot.repos import RepoRegistry
from archbot.simulation import build_demo_repo, build_engine

ACME = str(Path(__file__).resolve().parents[1] / "examples" / "acme" / "projects" / "acme")


async def _engine(tmp_path, ba=True, open_question=False, flow="agent", agents=None):
    engine, state = await build_engine(tmp_path)
    if agents:   # a new revision: written before the in-memory settings below
        engine.projects.current().write("agents.toml", agents, author="t", reason="test roles")
    fmt = engine.profile.analysis
    fmt.root_page_id = "1"
    engine.profile.tracker.fields.update(business_analysis="cf_ba", technical_analysis="cf_ta")
    engine.policy.flow.require_business_analysis = True
    engine.policy.flow.technical_analysis = flow
    engine.policy.flow.technical_analysis_template = "full"
    doc = business_doc(fmt, "DEMO-100")
    if open_question:
        b = fmt.business
        doc = doc.replace(f"| {b.none_row_value} | - | {b.decided_status_value} |",
                          f"| Who decides? | PO | {b.open_status_value} |")
    state["pages"] = [Page(id="1", title="Analyses", version=1, space_id="S")]
    if ba:
        state["pages"].append(Page(id="2", title=fmt.business_title("DEMO-100"), version=4,
                                   space_id="S", storage=markdown_to_storage(doc),
                                   url="https://wiki.example/pages/2"))
    parent = IssueContext(id="p", identifier="DEMO-100", title="Beta", issue_type="Story",
                          business_analysis_url="https://wiki.example/pages/2" if ba else None)
    state["issue"].parent = {"id": "p", "identifier": "DEMO-100", "title": "Beta", "issue_type": "Story"}
    state["issues"] = {"p": parent}
    return engine, state


def _ta(engine, key="DEMO-42"):
    fmt = engine.profile.analysis
    ids = ["AC-1", "AC-2"]
    return f"<document>\n{technical_doc(fmt, key, ids)}\n</document>"


async def _assign(engine, state):
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    return (await engine.store.get_for_issue(state["issue"].id))


async def test_gate0_without_business_analysis(tmp_path):
    engine, state = await _engine(tmp_path, ba=False)
    jobs = await _assign(engine, state)
    assert jobs[0].phase.value == "error" and "no business analysis" in jobs[0].error
    assert not getattr(engine.runner, "analysis_calls", []) and not engine.github.calls
    assert (await engine.events.outcomes())[0]["outcome"] == "blocked"


async def test_gate0_open_question_blocks(tmp_path):
    engine, state = await _engine(tmp_path, open_question=True)
    jobs = await _assign(engine, state)
    assert "open questions" in jobs[0].error


REPORTER = Person(account_id="acc-parent-rep", name="Parent Rep")


def _comment(state, body, cid):
    return TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                        comment_id=cid, comment_body=body, mentioned=False)


async def test_gate0_asks_the_parent_reporter_and_lists_the_open_questions(tmp_path):
    engine, state = await _engine(tmp_path, open_question=True)
    state["issues"]["p"].reporter = REPORTER
    state["issue"].reporter = Person(account_id="acc-sub-rep")
    jobs = await _assign(engine, state)
    assert jobs[0].analysis_gate_closed
    body = state["comments"][-1]
    assert body.startswith("⚠️ Not starting:") and "still has open questions" in body
    assert "@Parent Rep please fix the following, then comment on this sub-task" in body
    assert "- Who decides? (owner: PO)" in body
    assert state["mentions"] == [{"issue": state["issue"].id, "to": "acc-parent-rep"}]
    assert not state.get("fields")                                # never an assignee


async def test_gate0_lists_what_the_analysis_is_missing(tmp_path):
    engine, state = await _engine(tmp_path)
    fmt = engine.profile.analysis
    state["pages"][1].storage = markdown_to_storage(
        f"# t\n\n## {fmt.business.criteria_heading}\n\nNot written yet.")
    await _assign(engine, state)
    body = state["comments"][-1]
    assert "has no acceptance criteria" in body
    assert f"- no acceptance criteria under '{fmt.business.criteria_heading}'" in body
    assert "- missing section:" in body
    # Nobody to address (no reporter anywhere): the same request, no mention.
    assert "Please fix the following" in body and not state.get("mentions")


async def test_comment_after_gate0_rechecks_until_the_gate_opens(tmp_path):
    engine, state = await _engine(tmp_path, ba=False, flow="human")
    state["issues"]["p"].reporter = REPORTER
    jobs = await _assign(engine, state)
    assert jobs[0].analysis_gate_closed and "no business analysis" in jobs[0].error

    # Still missing: the comment re-checks, the gate stays closed.
    await engine.handle(_comment(state, "is it fine now?", "c1"))
    jobs = await engine.store.get_for_issue(state["issue"].id)
    assert jobs[0].analysis_gate_closed and not engine.runner.efforts
    assert sum("Not starting" in c for c in state["comments"]) == 2
    # A redelivered webhook of that comment is no second re-check.
    await engine.handle(_comment(state, "is it fine now?", "c1"))
    assert sum("Not starting" in c for c in state["comments"]) == 2

    # The analyses are written and linked: the next comment starts the work.
    fmt = engine.profile.analysis
    state["pages"] += [
        Page(id="2", title=fmt.business_title("DEMO-100"), version=1, space_id="S",
             storage=markdown_to_storage(business_doc(fmt, "DEMO-100"))),
        Page(id="3", title=fmt.technical_title("DEMO-42"), version=1, space_id="S",
             storage=markdown_to_storage(technical_doc(fmt, "DEMO-42", ["AC-1", "AC-2"]))),
    ]
    await engine.handle(_comment(state, "analysis updated", "c2"))
    jobs = await engine.store.get_for_issue(state["issue"].id)
    assert jobs[0].pr_url and not jobs[0].analysis_gate_closed
    assert jobs[0].criteria_ids == ["AC-1", "AC-2"]


async def test_comment_on_a_failed_or_finished_job_does_not_restart_work(tmp_path):
    # The technical analyst failed (no document): an error, but no closed gate.
    engine, state = await _engine(tmp_path)
    jobs = await _assign(engine, state)
    assert jobs[0].phase.value == "error" and not jobs[0].analysis_gate_closed
    analyst_runs = len(engine.runner.analysis_calls)
    await engine.handle(_comment(state, "please try again", "c1"))
    assert len(engine.runner.analysis_calls) == analyst_runs and not engine.runner.efforts
    assert (await engine.store.get_for_issue(state["issue"].id))[0].phase.value == "error"

    # A finished job (nothing to change, no PR): a comment gets an answer.
    engine, state = await build_engine(tmp_path / "done", make_change=False)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    await engine.handle(_comment(state, "and now?", "c1"))
    assert [p for p, _ in engine.runner.efforts].count("plan") == 1
    assert (await engine.store.get_for_issue(state["issue"].id))[0].phase.value == "done"


async def test_human_technical_analysis_required(tmp_path):
    engine, state = await _engine(tmp_path, flow="human")
    jobs = await _assign(engine, state)
    assert "no technical analysis" in jobs[0].error


async def test_technical_analyst_writes_then_flow_continues(tmp_path):
    engine, state = await _engine(tmp_path)
    _, other = await build_demo_repo(tmp_path, key="api")
    engine.registry = RepoRegistry([*engine.registry.repos, other])
    engine.registry.repos[0].related = ["api"]
    state["issue"].components = ["demo"]
    engine.runner.analysis_outputs = [_ta(engine)]
    jobs = await _assign(engine, state)

    call = engine.runner.analysis_calls[0]
    assert "api" in call["related"] and "AC-2" in call["business_text"]
    page = next(p for p in state["pages"] if p.title == engine.profile.analysis.technical_title("DEMO-42"))
    assert state["fields"][0] == {"issue": state["issue"].id, "field": "cf_ta", "value": page.url}
    assert jobs[0].pr_url                                         # no human gate on the analysis
    assert jobs[0].context_manifest["pages"]["technical"]
    runs = [r["phase"] for r in await engine.events.runs(job_id=jobs[0].id)]
    assert runs[0] == "technical_analysis" and "planning" in runs
    # The page written now is linked in the plan comment, never in a comment
    # of its own; the progress lines are the dashboard's.
    (plan,) = [c for c in state["comments"] if "📋 **Plan**" in c]
    assert f"\n\n📄 Technical analysis: {page.url}\n\n" in plan
    assert " · criteria AC-1, AC-2: 0/2 mapped to tests" in plan.split("\n")[0]
    assert sum(page.url in c for c in state["comments"]) == 1
    status = [m["text"] for m in await engine.events.messages(jobs[0].id) if m["kind"] == "status"]
    assert status[:2] == [f"Writing the technical analysis (`{page.title}`)…",
                          f"Technical analysis: {page.url}"]


async def test_the_analyst_session_never_carries_into_planning(tmp_path):
    # The analyst explores in a session of its own; the planner starts fresh
    # from the written document (the work package), not that exploration.
    engine, state = await _engine(tmp_path)
    engine.runner.analysis_outputs = ["<document>\nno headings\n</document>", _ta(engine)]
    jobs = await _assign(engine, state)

    calls = engine.runner.analysis_calls
    assert len(calls) == 2 and calls[1]["session"] == "sess-analysis"   # its correction resumes it
    assert engine.runner.sessions[0] is None                            # the plan run is fresh
    assert jobs[0].pr_url


async def test_a_subtask_naming_some_criteria_gets_an_analysis_of_those(tmp_path):
    # The analysis skill writes the sub-task's criterion ids into it: its
    # technical analysis maps those to tests, not its siblings' criteria.
    engine, state = await _engine(tmp_path)
    state["issue"].description = "Hide the flag for regular users.\n\nAcceptance criteria: AC-2"
    fmt = engine.profile.analysis
    engine.runner.analysis_outputs = [f"<document>\n{technical_doc(fmt, 'DEMO-42', ['AC-2'])}\n</document>"]
    jobs = await _assign(engine, state)

    assert len(engine.runner.analysis_calls) == 1               # valid at once, no correction turn
    assert jobs[0].criteria_ids == ["AC-2"] and jobs[0].pr_url
    assert "AC-1" not in jobs[0].criteria.split("\n\n")[0]


async def test_an_analysis_that_also_maps_a_siblings_criteria_needs_no_correction(tmp_path):
    # The analyst reads the whole business analysis: mapping a sibling's
    # criterion too once cost a paid correction turn per job.
    engine, state = await _engine(tmp_path)
    state["issue"].description = "Hide the flag for regular users.\n\nAcceptance criteria: AC-2"
    engine.runner.analysis_outputs = [_ta(engine)]               # maps AC-1 and AC-2
    jobs = await _assign(engine, state)

    assert len(engine.runner.analysis_calls) == 1 and jobs[0].pr_url
    assert jobs[0].criteria_ids == ["AC-2"]


async def test_analyst_asks_for_more_repos_then_escalates(tmp_path):
    engine, state = await _engine(
        tmp_path, agents='[agents.technical_analyst]\nmodel = "sonnet"\nescalate_model = "opus"\n')
    _, other = await build_demo_repo(tmp_path, key="billing")
    engine.registry = RepoRegistry([*engine.registry.repos, other])
    state["issue"].components = ["demo"]
    engine.runner.analysis_outputs = [
        "<need_repos>billing, nope</need_repos>",
        "<escalate>cross-service saga</escalate>",
        _ta(engine),
    ]
    jobs = await _assign(engine, state)
    calls = engine.runner.analysis_calls
    assert "billing" in calls[1]["related"] and calls[2]["model"] == "opus"
    assert jobs[0].pr_url
    assert any(e["kind"] == "archbot.escalated" for e in await engine.events.events())


async def test_existing_technical_analysis_is_used(tmp_path):
    engine, state = await _engine(tmp_path)
    fmt = engine.profile.analysis
    state["pages"].append(Page(id="3", title=fmt.technical_title("DEMO-42"), version=1, space_id="S",
                               storage=markdown_to_storage(technical_doc(fmt, "DEMO-42", ["AC-1", "AC-2"]))))
    jobs = await _assign(engine, state)
    assert not getattr(engine.runner, "analysis_calls", []) and jobs[0].pr_url
    assert not any("📄" in c for c in state["comments"])        # nothing written now to link


async def test_implementer_escalation(tmp_path):
    engine, state = await build_engine(tmp_path, profile_dir=ACME)
    engine.policy.flow.require_business_analysis = False
    engine.policy.flow.technical_analysis = "off"
    orig = engine.runner.implement
    calls = []

    async def implement(issue, plan, workdir, **kw):
        calls.append(kw.get("model_override"))
        r = await orig(issue, plan, workdir, **kw)
        if len(calls) == 1:
            r.text = "<escalate>needs a deep refactor</escalate>"
        return r
    engine.runner.implement = implement
    engine.registry.get("demo").verify = ["./check.sh"]
    engine.verify_runner = ScriptedVerifier([[("c", 1, "x")], [("c", 1, "y")], []])
    jobs = await _assign(engine, state)
    assert calls == [None, "opus"]
    assert engine.runner.fix_models == [None, "opus"]            # 2nd failed round escalates
    assert jobs[0].pr_url


async def test_role_harness_and_models(tmp_path):
    engine, state = await build_engine(tmp_path, profile_dir=ACME)
    engine.policy.flow.require_business_analysis = False
    engine.policy.flow.technical_analysis = "off"
    seen = {}
    orig_impl, orig_review = engine.runner.implement, engine.runner.review_diff

    async def implement(issue, plan, workdir, **kw):
        seen["impl"] = sorted(p.name for p in (Path(workdir) / ".claude" / "skills").glob("*"))
        seen["impl_rules"] = sorted(p.name for p in (Path(workdir) / ".claude" / "rules").glob("*"))
        return await orig_impl(issue, plan, workdir, **kw)

    async def review(issue, plan, diff, workdir, **kw):
        seen["review"] = sorted(p.name for p in (Path(workdir) / ".claude" / "skills").glob("*"))
        return await orig_review(issue, plan, diff, workdir, **kw)
    engine.runner.implement, engine.runner.review_diff = implement, review
    jobs = await _assign(engine, state)
    assert seen["impl"] == [] and "migrations.md" in seen["impl_rules"]
    assert seen["review"] == ["review"]
    assert jobs[0].context_manifest["role"]

    runner = AgentRunner(engine.settings)
    cmd = runner.build_command("s", "Read", "high", "/w", "dontAsk", model=runner._model("reviewer"))
    assert cmd[cmd.index("--model") + 1] == "sonnet"
    assert runner._model("implementer", "opus") == "opus"
