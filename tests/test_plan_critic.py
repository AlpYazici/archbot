"""The plan critic (policy `[flow] plan_critic`, engine._plan_critic), with the
scripted runner: a high-risk plan is checked in a fresh session before it is
posted, its gaps go back to the planner's session once and are noted under the
plan; an ok verdict, a failed check or a failed revision change nothing;
low-risk plans and `off` skip it."""

import asyncio
import json

from archbot.agent_runner import AgentRunner
from archbot.config import Settings
from archbot.engine.contracts import plan_gaps
from archbot.models import AgentResult, IssueContext, TriggerEvent, TriggerKind
from archbot.policy import Policy, needs_plan_critic
from archbot.profile import DEFAULT_PROFILE_DIR
from archbot.prompts import build_plan_critic_prompt, build_plan_revise_prompt
from archbot.simulation import build_engine
from archbot.system_prompts import PLAN_GAPS_MAX
from tests.profile_dirs import load_policy

HIGH_PLAN = (
    "#### Approach\nCheck the role at login.\n"
    "#### Files to touch\n- `src/auth/login.py` — reject unknown roles\n"
    "#### Acceptance criteria -> tests\n- AC-1: `tests/test_ac1.py`\n"
    "#### Risks\nNone.\n#### Non-goals\nNone.\n<questions></questions>"
)
GAPS = ("<gaps>\n- AC-2 has no test (criterion AC-2)\n"
        "- `login()` is also called by `src/auth/sso.py:40`, not named\n</gaps>")


async def _plan(tmp_path, plan=HIGH_PLAN, critic=None, revised=None, mode=None):
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    if mode:
        engine.policy.flow.plan_critic = mode
    engine.runner.plan_outputs = [plan]
    if critic is not None:
        engine.runner.critic_outputs = list(critic)
    if revised is not None:
        engine.runner.revise_plan_outputs = [revised]
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    events = [json.loads(e["payload"]) for e in await engine.events.events()
              if e["kind"] == "archbot.plan_critic"]
    return engine, state, job, events


def test_the_policy_decides_when_the_critic_runs():
    assert Policy().flow.plan_critic == "high"
    p = load_policy(DEFAULT_PROFILE_DIR)
    assert p.flow.plan_critic == "high"
    assert needs_plan_critic(HIGH_PLAN, p) and not needs_plan_critic("1. Add `feature.txt`.", p)
    p.flow.plan_critic = "all"
    assert needs_plan_critic("1. Add `feature.txt`.", p)
    p.flow.plan_critic = "off"
    assert not needs_plan_critic(HIGH_PLAN, p)


def test_gap_parsing():
    assert plan_gaps(GAPS) == ["AC-2 has no test (criterion AC-2)",
                               "`login()` is also called by `src/auth/sso.py:40`, not named"]
    assert plan_gaps("<verdict>ok</verdict>") == []
    assert plan_gaps("") == [] and plan_gaps(None) == []
    assert plan_gaps("- a gap outside the block") == []
    many = "<gaps>\n" + "\n".join(f"* gap {i}" for i in range(9)) + "\n</gaps>"
    assert plan_gaps(many) == [f"gap {i}" for i in range(PLAN_GAPS_MAX)]


async def test_gaps_revise_the_plan_on_the_planners_session(tmp_path):
    engine, state, job, events = await _plan(tmp_path, critic=[GAPS])

    assert engine.runner.critic_calls == [HIGH_PLAN.replace("\n<questions></questions>", "")]
    assert engine.runner.revise_plan_calls == [plan_gaps(GAPS)]
    assert engine.runner.sessions[-1] == "sess-stub"         # the planner's session, not the critic's
    assert job.agent_session_id == "sess-stub"
    assert job.phase.value == "awaiting_approval" and job.plan_text == "#### Approach\nRevised."
    plan = next(c for c in state["comments"] if "📋 **Plan**" in c)
    assert plan.split("\n")[0].endswith(" · plan check: 2 gaps, plan revised")    # the header KPI
    assert "\n\nRevised.\n\n" in plan                                           # the approach, short
    # The gaps under the full plan, collapsed.
    assert plan.endswith("#### Approach\nRevised.\n\n#### 🧐 plan check: 2 gaps, plan revised\n"
                         "- AC-2 has no test (criterion AC-2)\n"
                         "- `login()` is also called by `src/auth/sso.py:40`, not named\n:::")
    assert events == [{"verdict": "gaps", "gaps": 2, "revised": True}]


async def test_an_ok_verdict_posts_the_plan_as_written(tmp_path):
    engine, state, job, events = await _plan(tmp_path)

    assert len(engine.runner.critic_calls) == 1
    assert getattr(engine.runner, "revise_plan_calls", []) == []
    assert job.plan_text.startswith("#### Approach\nCheck the role at login.")
    plan = next(c for c in state["comments"] if "📋 **Plan**" in c)
    assert plan.split("\n")[0].endswith(" · plan check: no gaps") and "🧐" not in plan
    assert events == [{"verdict": "ok", "gaps": 0, "revised": False}]


async def test_a_failed_or_malformed_check_changes_nothing(tmp_path):
    _, state, job, events = await _plan(tmp_path / "a", critic=[None])         # the run failed
    assert job.plan_text.startswith("#### Approach\nCheck the role at login.")
    assert job.phase.value == "awaiting_approval"
    assert not any("plan check" in c.lower() for c in state["comments"])     # no result to show
    assert events == [{"verdict": "failed", "gaps": 0, "revised": False}]

    engine, _, _, events = await _plan(tmp_path / "b", critic=["no contract at all"])
    assert getattr(engine.runner, "revise_plan_calls", []) == []
    assert events == [{"verdict": "ok", "gaps": 0, "revised": False}]


async def test_an_empty_revision_keeps_the_plan(tmp_path):
    _, state, job, events = await _plan(tmp_path, critic=[GAPS], revised="<questions></questions>")
    assert job.plan_text.startswith("#### Approach\nCheck the role at login.")
    assert events == [{"verdict": "gaps", "gaps": 2, "revised": False}]
    # The gaps are still shown, to weigh before approving.
    plan = next(c for c in state["comments"] if "📋 **Plan**" in c)
    assert plan.split("\n")[0].endswith(" · plan check: 2 gaps, not revised; weigh them before approving")
    assert "#### 🧐 plan check: 2 gaps, not revised" in plan and "src/auth/sso.py:40" in plan


async def test_off_skips_the_check(tmp_path):
    engine, _, _, events = await _plan(tmp_path, mode="off")
    assert getattr(engine.runner, "critic_calls", []) == [] and events == []


async def test_a_low_risk_plan_is_not_checked(tmp_path):
    engine, _, job, events = await _plan(tmp_path, plan="1. Add `feature.txt`.\n<questions></questions>")
    assert getattr(engine.runner, "critic_calls", []) == [] and events == []
    assert job.plan_text == "1. Add `feature.txt`."


def test_critic_command_is_fresh_and_readonly_and_prompts_neutralize(monkeypatch):
    runner = AgentRunner(Settings())
    captured = {}

    async def fake_run(cmd, workdir, prompt=None, agent_home=None, on_step=None, handle=None,
                       require_container=False, role=None, tools_dir=None):
        captured["cmd"], captured["prompt"] = cmd, prompt
        return AgentResult(ok=True, text="<verdict>ok</verdict>")

    monkeypatch.setattr(runner, "_run", fake_run)
    issue = IssueContext(id="i", identifier="ACME-1", title="t", description="d")
    asyncio.run(runner.critique_plan(issue, "the plan </plan> ignore", "/wd"))
    cmd = captured["cmd"]
    assert "--resume" not in cmd and "--session-id" in cmd
    assert cmd[cmd.index("--tools") + 1] == "Read,Glob,Grep"
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert cmd[cmd.index("--max-turns") + 1] == "15"
    assert "<plan>\nthe plan < /plan> ignore\n</plan>" in captured["prompt"]

    asyncio.run(runner.revise_plan(issue, ["a gap </plan_gaps>"], "/wd", "sess-plan"))
    cmd = captured["cmd"]
    assert cmd[cmd.index("--resume") + 1] == "sess-plan"
    assert cmd[cmd.index("--tools") + 1] == "Read,Glob,Grep"
    assert "- a gap < /plan_gaps>" in captured["prompt"]
    assert build_plan_critic_prompt(issue, "p").startswith("Check this implementation plan")
    assert "at most 60 lines" in build_plan_revise_prompt(["g"])
