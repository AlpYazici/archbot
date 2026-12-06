"""The plan contract: fixed sections a human approves in a minute (files,
interfaces, acceptance criterion -> test map, risks, non-goals) and a
length cap — a plan over it is asked once, on the same session, to tighten.
The questions block and the split rule stay. The plan comment and the
completion comment are KPI-first, every value computed in code."""

from archbot.engine.plan_comment import _plan_excerpt, _plan_kpis
from archbot.models import (
    DependencyChange,
    IntegrityFlag,
    Job,
    JobUsage,
    Phase,
    TriggerEvent,
    TriggerKind,
)
from archbot.policy import Policy
from archbot.profile_messages import MessagesProfile
from archbot.prompts import build_tighten_prompt
from archbot.simulation import build_engine
from archbot.system_prompts import PLAN_MAX_LINES, system_plan, system_replan

SECTIONS = ("#### Approach", "#### Files to touch", "#### Interfaces and behaviour",
            "#### Acceptance criteria -> tests", "#### Risks", "#### Non-goals")


def test_plan_prompt_requires_the_sections_and_the_cap():
    text = system_plan(Policy().limits)
    positions = [text.index(s) for s in SECTIONS]
    assert positions == sorted(positions)                  # in this order
    assert f"at most {PLAN_MAX_LINES} lines" in text
    # The questions block and the split rule are still there.
    assert "<questions>...</questions>" in text and "propose a split" in text
    # A re-plan keeps the same contract.
    assert f"at most {PLAN_MAX_LINES} lines" in system_replan("English")
    assert f"the cap is {PLAN_MAX_LINES}" in build_tighten_prompt(80)
    # The plan is in the project's language; the headings code parses are not.
    turkish = system_plan(Policy().limits, "Turkish")
    assert "write the plan and the questions in Turkish" in turkish and "#### Files to touch" in turkish


async def _plan(tmp_path, plan_text):
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    engine.runner.plan_outputs = [plan_text]
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    return engine, state, (await engine.store.get_for_issue(state["issue"].id))[0]


async def test_a_plan_over_the_cap_is_asked_to_tighten(tmp_path):
    long = "\n".join(f"- step {i}" for i in range(PLAN_MAX_LINES + 5))
    engine, state, job = await _plan(tmp_path, f"{long}\n\n<questions></questions>")

    assert engine.runner.tighten_calls == [PLAN_MAX_LINES + 5]
    assert engine.runner.sessions[-1] == "sess-stub"      # the planner's own session
    assert job.phase.value == "awaiting_approval"
    assert job.plan_text == "#### Approach\nShorter."
    assert any("Shorter." in c for c in state["comments"])


async def test_a_plan_within_the_cap_is_kept(tmp_path):
    plan = "\n\n".join(f"- step {i}" for i in range(PLAN_MAX_LINES))   # blank lines not counted
    engine, _, job = await _plan(tmp_path, f"{plan}\n<questions>\n- Which name?\n</questions>")

    assert getattr(engine.runner, "tighten_calls", []) == []
    assert job.plan_text == plan and job.questions == ["Which name?"]


async def test_an_empty_tightened_answer_keeps_the_long_plan(tmp_path):
    long = "\n".join(f"- step {i}" for i in range(PLAN_MAX_LINES + 1))
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    engine.runner.plan_outputs = [long]
    engine.runner.tighten_outputs = ["<questions></questions>"]
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))

    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert engine.runner.tighten_calls == [PLAN_MAX_LINES + 1] and job.plan_text == long


# ---------------- the plan and completion comments (KPI-first) ----------------

KPI_PLAN = (
    "#### Approach\nAdd a role check at login. Unknown roles get a 403. It reuses the guard.\n"
    "#### Files to touch\n- `src/auth/login.py` - the check\n- `db/migrations/0042_roles.sql` - a column\n"
    "- `tests/test_login.py` - AC-1, AC-2\n"
    "#### Interfaces and behaviour\nnone\n"
    "#### Acceptance criteria -> tests\n- AC-1: `tests/test_login.py::test_ac1`\n- AC-3: checked by hand\n"
    "#### Risks\nAC-2 is left to the next sub-task.\n#### Non-goals\nNone."
)


def test_plan_kpis_are_computed_from_the_plan_and_the_job():
    policy = Policy(risk={"high": ["**/migrations/**"]})
    job = Job(id="i:demo", issue_id="i", issue_identifier="K-1", phase=Phase.AWAITING_APPROVAL,
              plan_text=KPI_PLAN, criteria_ids=["AC-1", "AC-2", "AC-3"], questions=["Which name?"])
    # Files from its "Files to touch" section; criteria mapped by its
    # "Acceptance criteria" section only (AC-2 is named elsewhere).
    assert _plan_kpis(MessagesProfile(), job, policy) == [
        "files: 3", "risk: **high** (`db/migrations/0042_roles.sql`)",
        "criteria AC-1, AC-2, AC-3: 2/3 mapped to tests", "open questions: 1"]
    plain = Job(id="i:demo", issue_id="i", issue_identifier="K-1", phase=Phase.AWAITING_APPROVAL,
                plan_text="1. Add `feature.txt`.")
    assert _plan_kpis(MessagesProfile(), plain, Policy()) == ["files: 1", "risk: **medium**"]
    # A new file given by its directory, a referenced template and
    # code identifiers (`Type.member`) in the file list; prose "a/b" no path.
    live = Job(id="i:demo", issue_id="i", issue_identifier="K-1", phase=Phase.AWAITING_APPROVAL, plan_text=(
        "#### Files to touch\n- `backend/src/migrations/<ts>-AddX.ts` (new), modelled on `17-AddY.ts`\n"
        "- `src/model.ts`: `TalepServisKodu.yakin` and the endpoint/permission note\n"
        "- `docs/a.md` and `backend/.env.example`\n#### Risks\nnone"))
    assert _plan_kpis(MessagesProfile(), live, policy)[:2] == [
        "files: 5", "risk: **high** (`backend/src/migrations/…`)"]


def test_plan_excerpt_is_the_approach_in_two_sentences_clipped():
    assert _plan_excerpt(KPI_PLAN) == "Add a role check at login. Unknown roles get a 403."
    # No Approach section: the plan's own first sentences, list marks dropped.
    assert _plan_excerpt("1. Add `feature.txt`.\n2. Verify it exists.") == "Add `feature.txt`. Verify it exists."
    clipped = _plan_excerpt("#### Approach\n" + "word " * 200)
    assert len(clipped) <= 300 and clipped.endswith("word…")


async def test_the_single_plan_comment_is_short_and_carries_the_gate(tmp_path):
    _, state, _ = await _plan(tmp_path, KPI_PLAN)
    (plan,) = state["comments"]                                  # no progress, no separate gate
    head, rest = plan.split("\n\n", 1)
    assert head == ("📋 **Plan** · files: 3 · risk: **high** (`src/auth/login.py`, "
                    "`db/migrations/0042_roles.sql`) · plan check: no gaps")
    assert rest.startswith("Add a role check at login. Unknown roles get a 403.\n\n⏸️ Waiting for your approval")
    assert plan.endswith(f":::expand Full plan\n{KPI_PLAN}\n:::")


async def test_the_completion_comment_is_kpi_first(tmp_path):
    engine, _ = await build_engine(tmp_path)
    repo = engine.registry.get("demo")
    repo.verify = ["npm test", "npm run lint", "npx tsc"]
    job = Job(
        id="i:demo", issue_id="i", issue_identifier="K-1", phase=Phase.PR_OPEN,
        verify_preexisting="$ npx tsc\n(exit 2)\nerror TS2304",
        criteria_verdicts={"AC-1": ["met", "t"], "AC-2": ["not_met", "no"], "AC-3": ["met", "t"]},
        review_verdict="FIX", review_found=4, review_fixed=2, review_refuted=[["x", "why"]],
        review_findings="correctness | medium | a.py:1 | x", diff_lines=120,
        changed_files=["a.py", "b.py"], test_integrity=[IntegrityFlag(kind="skip", path="t.py")],
        dependency_changes=[DependencyChange(kind="added", path="package.json", name="left-pad")],
        usage_total=JobUsage(duration_ms=11 * 60_000 + 40_000),
    )
    head = "✅ Draft PR opened: https://x/pull/1"
    assert engine._completion_comment(job, repo, head, "Summary.", ["t2.py"]) == (
        f"{head}\n"
        "- Verify: 2/3 passed · 1 failing before this change\n"
        "- Criteria: 2/3 met\n"
        "- Review: 4 findings, 2 fixed, 1 refuted, 1 open\n"
        "- Diff: ±120 lines, files: 2\n"
        "- ⚠️ Test integrity warnings: 2 (see the PR)\n"
        "- 📦 Dependency changes: 1 (see the PR)\n"
        "- Agent time: 12 min\n\n"
        ":::expand Details\nSummary.\n:::")
    job.not_reviewed = "stuck: the same failing call 3x"
    assert "\n- Not reviewed: stuck: the same failing call 3x\n" in engine._completion_comment(
        job, repo, head, "", [])
    job.not_reviewed = job.review_verdict = None
    repo.verify, job.usage_total = [], JobUsage()
    body = engine._completion_comment(job, repo, head, "", [])
    assert "\n- Verify: no commands configured\n" in body and "\n- Review: skipped\n" in body
    assert "Agent time" not in body and ":::expand" not in body
