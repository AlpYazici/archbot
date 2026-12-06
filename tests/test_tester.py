"""The separate test writer (policy `[flow] test_writer`, engine._test_writer),
with the scripted runner: when it runs, the deterministic hidden split, what
the implementer sees (the visible tests only — never the hidden dir nor the
test writer's agent home), a visible-vs-hidden gap and a changed test
writer's file as high findings that are never refuted, the final branch with
every test, and low-risk jobs untouched."""

from pathlib import Path

import pytest

from archbot import git_ops
from archbot.container import container_run_argv
from archbot.job_worktrees import job_cache_dir
from archbot.models import AgentResult, IntegrityFlag, TriggerEvent, TriggerKind
from archbot.policy import Policy, needs_test_writer
from archbot.profile import DEFAULT_PROFILE_DIR
from archbot.prompts import build_implement_prompt, build_tester_prompt, plan_interfaces
from archbot.simulation import build_engine, demo_issue
from archbot.verifier import (
    VerifyResult,
    copy_files,
    heldback_path,
    hidden_split,
    integrity_findings,
)
from tests.profile_dirs import load_policy

TESTS = ["tests/test_ac1.py", "tests/test_ac2.py", "tests/test_ac3.py"]
HIGH_PLAN = (
    "#### Approach\nCheck the role at login.\n"
    "#### Files to touch\n- `src/auth/login.py` — reject unknown roles\n"
    "#### Interfaces and behaviour\n- `login(user)` raises `Forbidden` for an unknown role\n"
    "#### Acceptance criteria -> tests\n- AC-1: `tests/test_ac1.py`\n"
    "#### Risks\nNone.\n#### Non-goals\nNone.\n<questions></questions>"
)
GAP = "FAILED tests/test_ac2.py::test_ac2 - AssertionError: role not checked"


# ---------------- pure functions ----------------

def test_the_policy_decides_when_the_test_writer_runs():
    assert Policy().flow.test_writer == "high"
    p = load_policy(DEFAULT_PROFILE_DIR)
    assert p.flow.test_writer == "high"
    assert needs_test_writer(HIGH_PLAN, p)                                  # names a high-risk path
    assert not needs_test_writer("1. Add `feature.txt`.", p)                # medium
    p.flow.test_writer = "all"
    assert needs_test_writer("1. Add `feature.txt`.", p) and needs_test_writer(None, p)
    p.flow.test_writer = "off"
    assert not needs_test_writer(HIGH_PLAN, p)


def test_hidden_split_is_deterministic():
    files = [f"tests/test_ac{i}.py" for i in range(1, 7)]
    one = hidden_split("issue:demo", files, 1 / 3)
    assert one == hidden_split("issue:demo", list(reversed(files)), 1 / 3)  # order-free
    assert len(one) == 2 and set(one) < set(files)
    # A third, rounded; at least one once there are two; one always visible.
    sizes = {n: len(hidden_split("k", files[:n], 1 / 3)) for n in range(7)}
    assert sizes == {0: 0, 1: 0, 2: 1, 3: 1, 4: 1, 5: 2, 6: 2}
    assert len(hidden_split("k", files[:2], 0.99)) == 1
    assert hidden_split("k", files, 0) == []
    # Another job holds back other files (here: not always the same ones).
    assert len({tuple(hidden_split(f"job{i}", files, 1 / 3)) for i in range(20)}) > 1


def test_the_test_writer_sees_the_criteria_and_the_interfaces_only():
    assert plan_interfaces(HIGH_PLAN) == "- `login(user)` raises `Forbidden` for an unknown role"
    assert plan_interfaces("1. Just do it.") is None
    issue = demo_issue()
    issue.acceptance_criteria = "| AC-1 | an unknown role is rejected |"
    prompt = build_tester_prompt(issue, plan_interfaces(HIGH_PLAN))
    assert "<interfaces>\n- `login(user)` raises" in prompt and "AC-1 | an unknown role" in prompt
    assert "Check the role at login" not in prompt and "src/auth/login.py" not in prompt
    # The implementer is told its tests are read-only and that more are held back.
    told = build_implement_prompt(issue, HIGH_PLAN, "English", ["tests/test_ac1.py"])
    assert "READ-ONLY" in told and "held back" in told and "- tests/test_ac1.py" in told
    assert "test_writer_files" not in build_implement_prompt(issue, HIGH_PLAN, "English")


def test_guard_flags_are_high_findings_whatever_the_plan_says():
    flags = [IntegrityFlag(kind="tester", path="tests/test_ac1.py", detail="modified by the implementer"),
             IntegrityFlag(kind="hidden", path="pytest -q")]
    found = integrity_findings(flags, sanctioned="tests/test_ac1.py may change")
    assert found == [
        ("integrity | high | tests/test_ac1.py | test writer's file modified by the implementer "
        "(computed in code)"),
        ("integrity | high | pytest -q | held-back tests fail while the visible ones pass "
        "(computed in code)"),
    ]


# ---------------- through the engine ----------------

class Verifier:
    """Passes in the worktree and at base; in the hidden run's scratch copy it
    fails when `gap`. Records the test files every run saw."""

    def __init__(self, gap: bool = False):
        self.gap = gap
        self.runs: list[dict] = []

    async def __call__(self, settings, repo, workdir, known_failing=(), keep_going=False,
                       shared_cache=False, cache_dir=None, changed=None):
        tests = Path(workdir) / "tests"
        self.runs.append({"dir": workdir, "cache_dir": cache_dir, "shared_cache": shared_cache,
                          "tests": sorted(f"tests/{p.name}" for p in tests.glob("*.py"))
                          if tests.is_dir() else []})
        if self.gap and "snapshot-hidden-" in workdir:
            return [VerifyResult(c, 1, GAP) for c in repo.verify]
        return [VerifyResult(c, 0, "ok") for c in repo.verify]


async def _engine(tmp_path, gap: bool = False, plan: str = HIGH_PLAN):
    engine, state = await build_engine(tmp_path)
    engine.registry.get("demo").verify = ["t"]
    engine.verify_runner = Verifier(gap)
    engine.runner.plan_outputs = [plan]
    return engine, state


async def _approve(engine, state, word: str = "approve"):
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                                     comment_id=f"c-{word}", comment_body=word, mentioned=False))


async def _run(engine, state, approve: bool = True):
    """Assign; a high-risk plan waits at the gate whatever the tier — approve it."""
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    if approve and job.phase.value == "awaiting_approval":
        await _approve(engine, state)
    return (await engine.store.get_for_issue(state["issue"].id))[0]


async def _branch(tmp_path, branch: str) -> tuple[list[str], list[str]]:
    """The pushed branch's files and commit subjects (newest first, base excluded)."""
    origin = str(tmp_path / "origin.git")
    _, files, _ = await git_ops.run_git(["ls-tree", "-r", "--name-only", branch], cwd=origin)
    _, log, _ = await git_ops.run_git(["log", "--format=%s", f"test..{branch}"], cwd=origin)
    return files.splitlines(), log.splitlines()


async def test_high_risk_job_runs_the_test_writer_first_and_hides_a_share(tmp_path):
    engine, state = await _engine(tmp_path)
    job = await _run(engine, state)
    runner, verifier = engine.runner, engine.verify_runner
    assert job.phase.value == "done" and job.pr_url

    # The test writer ran once, before the implementer, in a fresh session: it
    # never saw the implementation, and got the plan's interfaces section only.
    (call,) = runner.tester_calls
    assert call["saw_feature"] is False
    assert call["interfaces"] == plan_interfaces(HIGH_PLAN)
    assert runner.implement_calls[0]["session"] == "sess-stub"      # the plan's, not "sess-tester"

    # A deterministic third of its new files is held back; the rest is visible.
    hidden = hidden_split(job.id, TESTS, 1 / 3)
    assert job.hidden_tests == hidden and len(hidden) == 1
    assert sorted(job.tester_files + job.hidden_tests) == TESTS
    impl = runner.implement_calls[0]
    assert impl["tests"] == job.tester_files
    assert set(job.tester_files) <= set(impl["files"]) and hidden[0] not in impl["files"]

    # Verify in the worktree ran the visible tests; the hidden run all of them.
    worktree_runs = [r for r in verifier.runs if "snapshot-" not in r["dir"]]
    hidden_runs = [r for r in verifier.runs if "snapshot-hidden-" in r["dir"]]
    assert worktree_runs and all(r["tests"] == job.tester_files for r in worktree_runs)
    assert hidden_runs and all(r["tests"] == TESTS for r in hidden_runs)
    assert job.hidden_tests_failed is None and job.test_integrity == []
    # The hidden run executes the job's code: on the job's own warm cache,
    # never a cold one of its snapshot, never the shared one.
    worktree = worktree_runs[-1]["dir"]
    assert all(r["cache_dir"] == job_cache_dir(worktree) and not r["shared_cache"]
               for r in hidden_runs)

    # The final branch holds every test: the test writer's commit, then the change.
    files, subjects = await _branch(tmp_path, job.branch)
    assert set(TESTS) <= set(files) and "feature.txt" in files
    assert subjects == [f"DEMO-42: {state['issue'].title}",
                        "DEMO-42: tests for the acceptance criteria (test writer)"]
    body = engine.github.calls[0]["body"]
    assert "## 🧪 Test writer" in body and f"run only by the checks: `{hidden[0]}`" in body
    assert "They were read-only for the implementer" in body
    assert "Held-back tests that fail" not in body
    # The hidden dir lives as long as the worktree.
    assert not engine.hidden_dir(job).exists()
    kinds = [e["kind"] for e in await engine.events.events()]
    assert "archbot.tests_written" in kinds


async def test_the_implementer_container_never_mounts_the_hidden_dir(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.settings.run_agent_in_container = True          # per-job agent homes
    held: list[list[str]] = []
    orig = engine.runner.implement

    async def implement(issue, plan_text, workdir, **kw):
        root = Path(engine.settings.workspaces_root) / "_hidden-tests"
        held.append(sorted(p.name for p in root.rglob("*.py")))   # held back right now
        return await orig(issue, plan_text, workdir, **kw)
    engine.runner.implement = implement
    job = await _run(engine, state)
    assert job.pr_url and held == [[Path(job.hidden_tests[0]).name]]

    impl, tester = engine.runner.implement_calls[0], engine.runner.tester_calls[0]
    assert impl["agent_home"] and tester["agent_home"] and impl["agent_home"] != tester["agent_home"]
    # The reviewer's home is its own too: nothing the implementer wrote in
    # its Claude config (settings, hooks, CLAUDE.md) reaches the review.
    review = engine.runner.review_calls[0]["agent_home"]
    assert review and review not in (impl["agent_home"], tester["agent_home"])
    argv = container_run_argv(engine.settings, ["claude"], impl["workdir"], "n", impl["agent_home"],
                              knowledge_dir=str(tmp_path / "knowledge"))
    mounts = [Path(argv[i + 1].split(":")[0]).resolve() for i, a in enumerate(argv) if a == "-v"]
    private = [engine.hidden_dir(job).resolve(), Path(tester["agent_home"]).resolve()]
    for src in mounts:
        for path in private:
            assert not path.is_relative_to(src) and not src.is_relative_to(path), (src, path)


async def test_a_visible_hidden_gap_is_a_high_finding_never_refuted(tmp_path):
    engine, state = await _engine(tmp_path, gap=True)
    own = "correctness | high | feature.txt:1 | the flag is empty"
    engine.runner.review_outputs = [f"<verdict>FIX</verdict>\n<findings>\n{own}\n</findings>"]
    engine.runner.refute_outputs = ["<verdict>refuted</verdict><reason>handled</reason>"] * 3
    job = await _run(engine, state)
    assert job.phase.value == "done" and job.pr_url                  # a finding, never a block
    gap = "integrity | high | t | held-back tests fail while the visible ones pass"
    assert engine.runner.refute_calls == [own]                       # only the reviewer's own
    fed = engine.runner.fix_calls[0]
    assert gap in fed and own not in fed
    assert GAP not in fed                     # the held-back test's output stays hidden
    facts = engine.runner.review_calls[0]["integrity"]
    assert "fail with the change" in facts and "`t`" in facts      # the reviewer knows where
    assert GAP not in facts                   # never what: its findings feed the fix turn
    assert gap in (job.review_findings or "")                         # still failing: unresolved
    assert job.hidden_tests_failed and GAP in job.hidden_tests_failed
    body = engine.github.calls[0]["body"]
    assert "## ⚠️ Held-back tests that fail" in body and GAP in body
    assert "held-back tests fail while the visible ones pass: `t`" in body


async def test_a_modified_test_writer_file_is_flagged(tmp_path):
    engine, state = await _engine(tmp_path)
    orig = engine.runner.implement
    changed: list[str] = []

    async def implement(issue, plan_text, workdir, **kw):
        result = await orig(issue, plan_text, workdir, **kw)
        visible = min((Path(workdir) / "tests").glob("test_ac*.py"))
        visible.write_text("def test_ok():\n    assert True\n")       # weakened
        changed.append(f"tests/{visible.name}")
        return result
    engine.runner.implement = implement
    job = await _run(engine, state)
    assert job.pr_url                                                 # a stamp, never a block
    assert [(f.kind, f.path, f.detail) for f in job.test_integrity] == [
        ("tester", changed[0], "modified by the implementer")]
    finding = f"integrity | high | {changed[0]} | test writer's file modified by the implementer"
    assert finding in engine.runner.fix_calls[0]
    assert engine.runner.refute_calls == []
    assert f"test writer's file: `{changed[0]}` — modified by the implementer" in (
        engine.github.calls[0]["body"])


async def test_a_retry_keeps_the_tests_and_never_shows_the_hidden_ones(tmp_path):
    # "all": the test writer runs for this low-risk plan; the diff turns out
    # high-risk, so the change parks at the gate with its worktree kept.
    engine, state = await _engine(tmp_path, plan="Add the flag.\n<questions></questions>")
    engine.policy.flow.test_writer = "all"
    engine.policy.risk.high = ["feature.txt"]
    job = await _run(engine, state, approve=False)
    assert job.phase.value == "awaiting_approval" and job.risk_class == "high"
    workdir = Path(engine.sandbox.worktree(engine.registry.get("demo"), job.branch))
    hidden = job.hidden_tests[0]
    assert not (workdir / hidden).exists()                            # out again
    assert (engine.hidden_dir(job) / hidden).is_file()               # still held back

    await _approve(engine, state, "go")
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.phase.value == "done" and job.pr_url
    assert len(engine.runner.tester_calls) == 1                       # its tests are reused
    assert all(hidden not in c["files"] for c in engine.runner.implement_calls)
    files, _ = await _branch(tmp_path, job.branch)
    assert set(TESTS) <= set(files)


async def test_a_retry_after_a_restart_keeps_the_tests(tmp_path):
    # A restart mid-implement leaves the job in ERROR (recover_stuck) with its
    # worktree - the test writer's commit on it - and its hidden dir on disk.
    engine, state = await _engine(tmp_path)
    engine.runner.plan_outputs = [HIGH_PLAN, HIGH_PLAN]
    orig = engine.runner.implement
    crash = [True]

    async def implement(issue, plan_text, workdir, **kw):
        if crash:
            crash.pop()
            engine._keep_worktree.add(workdir)          # a crash leaves the worktree behind
            return AgentResult(ok=False, error="interrupted by restart")
        return await orig(issue, plan_text, workdir, **kw)
    engine.runner.implement = implement
    job = await _run(engine, state)
    assert job.phase.value == "error" and job.tester_commit and job.hidden_tests
    repo = engine.registry.get("demo")
    assert engine.sandbox.worktree(repo, job.branch) and engine.hidden_dir(job).exists()

    # Re-assigned: the retry reuses the worktree and the test writer's tests
    # (no second test writer), the held-back ones run and join the PR.
    await _run(engine, state, approve=False)
    await _approve(engine, state, "go")
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.phase.value == "done" and job.pr_url, job.error
    assert len(engine.runner.tester_calls) == 1
    hidden = hidden_split(job.id, TESTS, 1 / 3)
    assert job.hidden_tests == hidden and sorted(job.tester_files + hidden) == TESTS
    assert all(hidden[0] not in c["files"] for c in engine.runner.implement_calls)
    assert [r for r in engine.verify_runner.runs if "snapshot-hidden-" in r["dir"]]
    files, _ = await _branch(tmp_path, job.branch)
    assert set(TESTS) <= set(files)
    assert not engine.hidden_dir(job).exists()


@pytest.mark.parametrize("mode", ["high", "off"])
async def test_low_risk_jobs_and_policy_off_run_no_test_writer(tmp_path, mode):
    plan = HIGH_PLAN if mode == "off" else None
    engine, state = await _engine(tmp_path, plan=plan) if plan else await _engine(
        tmp_path, plan="1. Add `feature.txt`.\n<questions></questions>")
    engine.policy.flow.test_writer = mode
    job = await _run(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert not getattr(engine.runner, "tester_calls", [])
    assert (job.tester_commit, job.tester_files, job.hidden_tests) == (None, [], [])
    assert engine.runner.implement_calls[0]["tests"] == []
    assert not any("snapshot-hidden-" in r["dir"] for r in engine.verify_runner.runs)
    _, subjects = await _branch(tmp_path, job.branch)
    assert len(subjects) == 1 and "Test writer" not in engine.github.calls[0]["body"]


async def test_a_repo_without_verify_commands_gets_no_test_writer(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.registry.get("demo").verify = []
    job = await _run(engine, state)
    assert job.pr_url and not getattr(engine.runner, "tester_calls", [])


async def test_the_test_writer_may_write_test_files_only(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.runner.tester_writes = {"tests/test_ac1.py": "def test_ac1(): ...\n",
                                   "src/auth/login.py": "def login(user): ...\n"}
    job = await _run(engine, state)
    assert job.phase.value == "error" and "outside the test paths: `src/auth/login.py`" in job.error
    assert not getattr(engine.runner, "implement_calls", []) and not engine.github.calls


async def test_a_credential_in_the_test_writers_tests_stops_the_job_before_its_commit(tmp_path):
    # The test writer's commit is pushed with the branch whatever happens to
    # its files later, so a token in one of them (a fixture, never held back)
    # stops the job before that commit: no implementer run, nothing pushed.
    token = "ghp_" + "A1b2C3d4" * 4                   # token-shaped, built at run time
    fixture = "tests/fixtures/data.json"
    engine, state = await _engine(tmp_path)
    engine.runner.tester_writes = {**{t: _module(Path(t).stem, 1) for t in TESTS},
                                   fixture: f'{{"token": "{token}"}}\n'}
    job = await _run(engine, state)
    assert job.tester_commit is None and not job.tester_files and not job.hidden_tests
    assert not getattr(engine.runner, "implement_calls", [])
    assert job.phase.value == "error" and "contains a credential" in job.error
    assert f"{fixture}: a token-shaped string" in job.error
    assert not engine.github.calls
    rc, _, _ = await git_ops.run_git(["rev-parse", "--verify", job.branch],
                                     cwd=str(tmp_path / "origin.git"), check=False)
    assert rc != 0                                                  # nothing pushed
    assert not any(token in c for c in state["comments"]) and token not in job.error


async def test_no_test_writer_on_a_worktree_that_already_holds_work(tmp_path):
    # e.g. a re-plan on a kept worktree: the test writer must never see an
    # implementer's work, so it does not run there.
    engine, state = await _engine(tmp_path)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    repo = engine.registry.get("demo")
    async with engine._worktree(repo, job.branch, job.base_branch, reuse=True) as workdir:
        job.base_sha = await engine._merge_base(job, repo, workdir)
        Path(workdir, "feature.txt").write_text("an earlier attempt\n")
        assert await engine._test_writer(state["issue"], job, repo, workdir, False)
    assert not getattr(engine.runner, "tester_calls", []) and job.tester_commit is None


def test_copy_files_never_writes_through_a_symlink(tmp_path):
    src, dst, outside = tmp_path / "src", tmp_path / "dst", tmp_path / "outside"
    (src / "tests").mkdir(parents=True)
    (src / "tests" / "test_ac1.py").write_text("x\n")
    (src / "tests" / "test_ac2.py").write_text("y\n")
    dst.mkdir()
    outside.mkdir()
    (dst / "tests").symlink_to(outside, target_is_directory=True)
    assert copy_files(["tests/test_ac1.py", "../x.py", "/etc/x.py"], str(src), str(dst)) == {}
    assert list(outside.iterdir()) == []
    (dst / "tests").unlink()
    assert copy_files(["tests/test_ac2.py"], str(src), str(dst), move=True) == {
        "tests/test_ac2.py": "tests/test_ac2.py"}
    assert (dst / "tests" / "test_ac2.py").read_text() == "y\n" and not (src / "tests" / "test_ac2.py").exists()


def test_only_test_modules_are_ever_held_back():
    files = ["tests/conftest.py", "tests/__init__.py", "tests/helpers.py", "tests/fixtures/data.json",
             "tests/test_ac1.py", "tests/test_ac2.py", "src/cart.spec.ts", "pkg/cart_test.go"]
    modules = {"tests/test_ac1.py", "tests/test_ac2.py", "src/cart.spec.ts", "pkg/cart_test.go"}
    for i in range(30):
        held = hidden_split(f"job{i}", files, 1 / 3)
        assert len(held) == 1 and set(held) <= modules
    assert hidden_split("k", ["tests/conftest.py", "tests/test_ac1.py"], 1 / 3) == []


def test_a_colliding_held_back_test_gets_a_name_runners_still_discover(tmp_path):
    for path, renamed in (("tests/test_ac3_key.py", "tests/test_ac3_key_heldback.py"),
                          ("pkg/cart_test.go", "pkg/cart_heldback_test.go"),
                          ("src/cart.test.ts", "src/cart_heldback.test.ts"),
                          ("src/cart.spec.js", "src/cart_heldback.spec.js")):
        assert heldback_path(path, str(tmp_path)) == renamed
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_ac3_key_heldback.py").write_text("x\n")
    assert heldback_path("tests/test_ac3_key.py", str(tmp_path)) == "tests/test_ac3_key_heldback2.py"


async def test_a_held_back_path_the_implementer_wrote_is_flagged_and_kept(tmp_path):
    engine, state = await _engine(tmp_path)
    orig, verify = engine.runner.implement, engine.verify_runner
    held: list[str] = []
    tester: list[str] = []          # the held-back test's content
    hidden_run: list[str] = []      # what the hidden run had at its path

    async def implement(issue, plan_text, workdir, **kw):
        result = await orig(issue, plan_text, workdir, **kw)
        root = Path(engine.settings.workspaces_root) / "_hidden-tests"
        job_dir = next(root.iterdir())
        held.extend(str(p.relative_to(job_dir)) for p in job_dir.rglob("*.py"))
        tester.append((job_dir / held[0]).read_text())
        Path(workdir, held[0]).write_text("def test_mine():\n    assert True\n")
        return result

    async def verifier(settings, repo, workdir, **kw):
        if "snapshot-hidden-" in workdir:
            hidden_run.append(Path(workdir, held[0]).read_text())
        return await verify(settings, repo, workdir, **kw)
    engine.runner.implement, engine.verify_runner = implement, verifier
    job = await _run(engine, state)
    renamed = held[0].replace(".py", "_heldback.py")
    assert job.pr_url and job.hidden_tests == held
    assert job.hidden_renamed == {held[0]: renamed}
    assert [(f.kind, f.path) for f in job.test_integrity] == [("tester", held[0])]
    assert f"integrity | high | {held[0]} | test writer's file held back" in engine.runner.fix_calls[0]
    # The hidden run ran the test writer's version, never the implementer's.
    assert hidden_run and set(hidden_run) == {tester[0]}
    # Restoring never overwrites the implementer's file: the test writer's
    # version joins the PR under a name next to it.
    origin = str(tmp_path / "origin.git")
    _, body, _ = await git_ops.run_git(["show", f"{job.branch}:{held[0]}"], cwd=origin)
    assert "test_mine" in body
    _, body, _ = await git_ops.run_git(["show", f"{job.branch}:{renamed}"], cwd=origin)
    assert body + "\n" == tester[0]
    pr = engine.github.calls[0]["body"]
    assert f"`{held[0]}` (restored as `{renamed}`: the implementer wrote its own file at that path)" in pr
    assert f"the test writer's version is restored as `{renamed}`" in pr


def _module(name: str, n: int = 10) -> str:
    """A test module of 2n lines."""
    return "".join(f"def test_{name}_{i}():\n    assert open('feature.txt').read()\n" for i in range(n))


async def test_the_diff_caps_count_the_implementers_changes_only(tmp_path):
    # The test writer's 60 lines in 3 files (committed and held back) are not
    # the implementer's: a one-line change passes caps of 10 lines / 2 files.
    engine, state = await _engine(tmp_path)
    engine.runner.tester_writes = {t: _module(Path(t).stem) for t in TESTS}
    engine.policy.limits.max_diff_lines, engine.policy.limits.max_files = 10, 2
    job = await _run(engine, state)
    assert job.phase.value == "done" and job.pr_url, job.error
    assert job.diff_lines == 61                                # the PR's whole size
    files, _ = await _branch(tmp_path, job.branch)
    assert set(TESTS) <= set(files)
    # A revision's gate counts the same way (the held-back tests committed now).
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                                     comment_id="c-rev", comment_body="Please also log the flag.",
                                     mentioned=False))
    assert any("PR updated" in c for c in state["comments"]), state["comments"][-1]


async def test_the_implementers_edits_to_tester_files_count(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.runner.tester_writes = {t: _module(Path(t).stem, 1) for t in TESTS}
    engine.policy.limits.max_diff_lines = 10
    orig = engine.runner.implement

    async def implement(issue, plan_text, workdir, **kw):
        result = await orig(issue, plan_text, workdir, **kw)
        visible = min((Path(workdir) / "tests").glob("test_ac*.py"))
        visible.write_text(visible.read_text() + _module("mine"))   # +20 lines of its own
        return result
    engine.runner.implement = implement
    job = await _run(engine, state)
    assert job.phase.value == "error" and not job.pr_url
    assert "changed lines outside the test writer's tests (limit 10)" in job.error


async def test_the_test_writer_is_never_steered(tmp_path):
    engine, state = await _engine(tmp_path)
    steerable: list[bool] = []
    orig_tests, orig_impl = engine.runner.write_tests, engine.runner.implement

    async def write_tests(issue, interfaces, workdir, **kw):
        steerable.append(engine.steerable(f"{issue.id}:demo"))
        return await orig_tests(issue, interfaces, workdir, **kw)

    async def implement(issue, plan_text, workdir, **kw):
        steerable.append(engine.steerable(f"{issue.id}:demo"))
        return await orig_impl(issue, plan_text, workdir, **kw)
    engine.runner.write_tests, engine.runner.implement = write_tests, implement
    job = await _run(engine, state)
    assert job.pr_url and steerable == [False, True]


async def test_what_the_test_writer_leaves_ignored_is_removed(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.runner.tester_writes = {
        **{t: f"def test_{Path(t).stem}():\n    assert True\n" for t in TESTS},
        ".pytest_cache/.gitignore": "*\n",                      # what pytest leaves
        ".pytest_cache/v/cache/nodeids": "\n".join(TESTS) + "\n",
    }
    job = await _run(engine, state)
    assert job.pr_url
    assert not any(f.startswith(".pytest_cache") for f in engine.runner.implement_calls[0]["files"])


async def test_a_blocked_answer_drops_the_tests_for_a_fresh_test_writer(tmp_path):
    engine, state = await _engine(tmp_path)
    orig = engine.runner.implement
    answers = ["<blocked>tests/test_ac2.py expects a 404, AC-2 says 403</blocked>"]

    async def implement(issue, plan_text, workdir, **kw):
        result = await orig(issue, plan_text, workdir, **kw)
        if answers:
            result.text = answers.pop()
        return result
    engine.runner.implement = implement
    job = await _run(engine, state)
    assert job.phase.value == "awaiting_approval" and not job.pr_url
    assert engine.sandbox.worktree(engine.registry.get("demo"), job.branch) is None
    assert not engine.hidden_dir(job).exists()

    await _approve(engine, state, "go")
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.phase.value == "done" and job.pr_url
    assert len(engine.runner.tester_calls) == 2                       # written afresh
    files, subjects = await _branch(tmp_path, job.branch)
    assert set(TESTS) <= set(files) and len(subjects) == 2
