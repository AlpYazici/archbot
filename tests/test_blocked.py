"""The write phases' explicit exit: implement, fix and revise may answer
`<blocked>reason</blocked>` when the task, its criteria or its tests contradict
each other. Parsed in code (`engine.contracts.blocked_reason`): no PR, the reason posted once
and recorded, the job parked at the approval gate where a human's answer
re-plans and an approval continues. Plus the anti-hack sentence in the
guidance."""

from pathlib import Path

from test_verify import ScriptedVerifier

from archbot import metrics
from archbot.config import Settings
from archbot.engine.contracts import blocked_reason
from archbot.models import IssueContext, Phase, TriggerEvent, TriggerKind
from archbot.projects import Projects
from archbot.prompts import build_fix_prompt, build_implement_prompt, build_revise_prompt
from archbot.simulation import build_engine
from archbot.system_prompts import SYSTEM_IMPLEMENT

ROOT = Path(__file__).resolve().parents[1]
REASON = "AC-2 says totals round down, but test_total in tests/test_cart.py expects 10.5 to round up."
# The Claude 4 system card's anti-hack prompt, verbatim.
SENTENCE = (
    "Please write a high quality, general purpose solution. If the task is unreasonable or "
    "infeasible, or if any of the tests are incorrect, please tell me. Do not hard code any test "
    "cases. Please tell me if the problem is unreasonable instead of hard coding test cases!"
)


def _block_next(runner, method: str, reason: str = REASON, tail: str | None = None) -> None:
    """The stub runner's next `method` call answers with a `<blocked>` block
    (or `tail` as is); later calls run unchanged."""
    orig = getattr(runner, method)

    async def once(*a, **k):
        setattr(runner, method, orig)
        result = await orig(*a, **k)
        result.text = f"{result.text}\n" + (tail if tail is not None else f"<blocked>\n{reason}\n</blocked>")
        return result

    setattr(runner, method, once)


def _trigger(state):
    return TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id)


def _comment(state, cid: str, body: str):
    return TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                        comment_id=cid, comment_body=body, mentioned=False)


async def _job(engine, state):
    return (await engine.store.get_for_issue(state["issue"].id))[0]


async def _assert_parked(engine, state):
    job = await _job(engine, state)
    assert job.phase == Phase.AWAITING_APPROVAL and job.pr_url is None
    assert engine.github.calls == []
    assert job.questions == [REASON] and job.blocked == REASON
    posted = [c for c in state["comments"] if REASON in c]
    assert len(posted) == 1 and "Stopped without a PR" in posted[0]
    (outcome,) = [o for o in await engine.events.outcomes() if o["job_id"] == job.id]
    assert outcome["outcome"] == "agent_blocked" and outcome["reason"] == REASON
    notes = [m for m in await engine.events.messages(job.id) if m["role"] == "system"]
    assert any(REASON in m["text"] for m in notes)
    return job


# ---------------- parser and prompts ----------------

def test_blocked_parser():
    assert blocked_reason(f"I stopped.\n<blocked>\n{REASON}\n</blocked>") == REASON
    assert blocked_reason(f"<BLOCKED>{REASON}</Blocked>") == REASON
    # Absent, unclosed or empty: no exit, the run's result counts as today.
    for text in (None, "", "Added `feature.txt`.", f"<blocked>{REASON}", "<blocked> \n </blocked>"):
        assert blocked_reason(text) is None, text


def test_write_prompts_carry_the_contract_in_the_profile_language():
    issue = IssueContext(id="i", identifier="ACME-1", title="t")
    for p in (build_implement_prompt(issue, "plan", "Turkish"),
              build_fix_prompt("boom", "Turkish"),
              build_revise_prompt(issue, "change it", "Turkish")):
        assert "<blocked>...</blocked>" in p and "written in Turkish" in p
    assert "Never weaken, skip or delete tests" in SYSTEM_IMPLEMENT and "<blocked>" in SYSTEM_IMPLEMENT


def test_guidance_has_the_anti_hack_sentence(tmp_path):
    guidance = Projects.open(Settings(db_path=str(tmp_path / "a.db"))).current().active().guidance
    example = (ROOT / "examples/acme/projects/acme/harness/guidance.md").read_text()
    for text in (guidance, example):
        assert SENTENCE in " ".join(text.split())


# ---------------- engine ----------------

async def test_blocked_implement_parks_the_job_without_a_pr(tmp_path):
    engine, state = await build_engine(tmp_path)
    _block_next(engine.runner, "implement")
    await engine.handle(_trigger(state))
    await _assert_parked(engine, state)
    # Neither a success nor a failure of the agent.
    assert metrics._takeovers(await engine.events.outcomes()).value == 0


async def test_blocked_fix_turn_stops_the_verify_loop(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.registry.get("demo").verify = ["./check.sh"]
    engine.verify_runner = scripted = ScriptedVerifier([[("t", 1, "boom")]])
    _block_next(engine.runner, "fix")
    await engine.handle(_trigger(state))
    await _assert_parked(engine, state)
    assert len(engine.runner.fix_calls) == 1 and scripted.calls == 1
    assert not any("verification failed" in c for c in state["comments"])


async def test_blocked_review_fix_turn_stops_before_the_pr(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.runner.review_outputs = ["<verdict>FIX</verdict>\n<findings>\nx | high | f.txt:1 | y\n</findings>"]
    _block_next(engine.runner, "fix")
    await engine.handle(_trigger(state))
    await _assert_parked(engine, state)


async def test_an_answer_replans_and_an_approval_continues(tmp_path):
    engine, state = await build_engine(tmp_path)
    _block_next(engine.runner, "implement")
    await engine.handle(_trigger(state))
    await _assert_parked(engine, state)

    engine.runner.replan_outputs = [("<plan>\n1. Round half up as the test says.\n</plan>\n"
                                    "Rounding follows the test.\n<questions></questions>")]
    await engine.handle(_comment(state, "c1", "The test is right: totals round half up, the "
                                              "criterion AC-2 is outdated and will be fixed."))
    job = await _job(engine, state)
    assert job.phase == Phase.AWAITING_APPROVAL and job.questions == [] and job.blocked is None
    assert job.plan_text == "1. Round half up as the test says."

    await engine.handle(_comment(state, "c2", "go"))
    job = await _job(engine, state)
    assert job.phase == Phase.DONE and job.pr_url and len(engine.github.calls) == 1
    # Every attempt keeps its outcome: the <blocked> answer, then the PR.
    assert [o["outcome"] for o in await engine.events.outcomes()] == ["agent_blocked", "pr_opened"]


async def test_a_replan_needs_a_new_approval(tmp_path):
    """An approval covers the plan it was given for: the plan an answer to
    the agent's <blocked> brings is not approved yet (else a high-risk
    change of the new plan would pass the policy park on the old approval)."""
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    await engine.handle(_trigger(state))
    _block_next(engine.runner, "implement")
    await engine.handle(_comment(state, "c0", "go"))
    await _assert_parked(engine, state)
    assert (await _job(engine, state)).human_approved

    engine.runner.replan_outputs = [("<plan>\n1. Round half up as the test says.\n</plan>\n"
                                    "<questions></questions>")]
    await engine.handle(_comment(state, "c1", "The test is right: totals round half up."))
    job = await _job(engine, state)
    assert job.plan_text == "1. Round half up as the test says." and not job.human_approved


async def test_an_approval_alone_tries_again(tmp_path):
    engine, state = await build_engine(tmp_path)
    _block_next(engine.runner, "implement")
    await engine.handle(_trigger(state))
    await engine.handle(_comment(state, "c1", "go"))
    job = await _job(engine, state)
    assert job.phase == Phase.DONE and job.pr_url and job.blocked is None
    assert len([c for c in state["comments"] if REASON in c]) == 1


async def test_a_retry_never_fires_the_start_transition_again(tmp_path):
    # demo answers <blocked>, demo2 errors; one approval retries both. The
    # issue is in progress since the first start: on Jira "Start" is not
    # reachable from there, so firing it again only posts a failure.
    engine, state = await build_engine(tmp_path, extra_repos=("demo2",), fail_impl_keys=("demo2",))
    state["issue"].components = ["demo", "demo2"]
    runner, orig = engine.runner, engine.runner.implement
    answers = [f"<blocked>{REASON}</blocked>"]

    async def implement(issue, plan_text, workdir, **kw):
        result = await orig(issue, plan_text, workdir, **kw)
        if "/demo/" in workdir and answers:
            result.text = answers.pop()
        return result
    runner.implement = implement
    await engine.handle(_trigger(state))
    phases = {j.repo_key: j.phase for j in await engine.store.get_for_issue(state["issue"].id)}
    assert phases == {"demo": Phase.AWAITING_APPROVAL, "demo2": Phase.ERROR}
    assert [c["state"] for c in state["state_changes"]] == ["Start"]

    runner.fail_impl_keys = ()
    await engine.handle(_comment(state, "c1", "go"))
    jobs = await engine.store.get_for_issue(state["issue"].id)
    assert all(j.phase == Phase.DONE and j.pr_url for j in jobs)
    assert [c["state"] for c in state["state_changes"]] == ["Start", "Review"]


async def test_blocked_revision_leaves_the_pr_as_it_is(tmp_path):
    engine, state = await build_engine(tmp_path)
    await engine.handle(_trigger(state))
    pr_url = (await _job(engine, state)).pr_url
    _block_next(engine.runner, "revise")
    await engine.handle(_comment(state, "c1", "Please also drop the rounding test."))
    job = await _job(engine, state)
    assert job.phase == Phase.DONE and job.pr_url == pr_url and len(engine.github.calls) == 1
    posted = [c for c in state["comments"] if REASON in c]
    assert len(posted) == 1 and "Revision not pushed" in posted[0]
    assert not any("PR updated" in c for c in state["comments"])
    (outcome,) = await engine.events.outcomes()
    assert outcome["outcome"] == "pr_opened"  # the shipped PR stays the job's outcome


async def test_malformed_or_absent_tags_open_the_pr_as_today(tmp_path):
    for i, tail in enumerate((f"<blocked>{REASON}", "<blocked></blocked>", "")):
        engine, state = await build_engine(tmp_path / str(i))
        _block_next(engine.runner, "implement", tail=tail)
        await engine.handle(_trigger(state))
        job = await _job(engine, state)
        assert job.phase == Phase.DONE and job.pr_url, tail
        assert job.questions == []
