"""VERIFY loop: the orchestrator runs the repo's checks after implement/revise
and owns the pass/fail verdict; the agent only fixes. Covers the scripted loop
(pass / fail→fix→pass / cap / no-progress), the baseline on the base commit
(pre-existing vs new failures, cache, timeouts), the real command runner
(fail-fast, flake retry, tail processing, timeout), the test-edit guard,
steering during a fix run, and the empty-config regression path."""

import asyncio
from pathlib import Path

from test_steering import SESSION, SteerableFakeRunner

from archbot.agent_runner import AgentRunner
from archbot.config import RepoConfig, Settings
from archbot.models import AgentResult, IssueContext, Job, Phase, TriggerEvent, TriggerKind
from archbot.observer import classify
from archbot.simulation import build_engine
from archbot.verifier import VerifyResult, _tail, join_failures, run_verify


class ScriptedVerifier:
    """run_verify stand-in: each call pops one scripted round of
    (cmd, rc, tail[, timed_out]) tuples; exhausted rounds pass. The base-commit run
    (`keep_going`) is answered by `base` — every command passes unless
    scripted — and counted apart (`base_calls`)."""

    def __init__(self, rounds, base=None):
        self.rounds = list(rounds)
        self.base = base
        self.calls = 0
        self.base_calls = 0
        self.known: list = []  # known_failing per (non-base) call
        self.shared: list = []  # (keep_going, shared_cache) per call
        self.changed: list = []  # the change's paths per call

    async def __call__(self, settings, repo, workdir, known_failing=(), keep_going=False,
                       shared_cache=False, cache_dir=None, changed=None):
        self.shared.append((keep_going, shared_cache))
        self.changed.append(changed)
        if keep_going:
            self.base_calls += 1
            spec = self.base or [(c, 0, "ok") for c in repo.verify]
        else:
            self.calls += 1
            self.known.append(set(known_failing))
            spec = self.rounds.pop(0) if self.rounds else [("check", 0, "ok")]
        return [VerifyResult(*s) for s in spec]


async def _verified_engine(tmp_path, rounds, verify=("./check.sh",), base=None):
    engine, state = await build_engine(tmp_path)
    engine.registry.get("demo").verify = list(verify)
    scripted = ScriptedVerifier(rounds, base=base)
    engine.verify_runner = scripted
    return engine, state, scripted


def _trigger(state):
    return TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id)


async def _job(engine, state):
    return (await engine.store.get_for_issue(state["issue"].id))[0]


# ---------------- scripted end-to-end loop ----------------


async def test_no_verify_config_is_todays_behavior(tmp_path):
    # Empty RepoConfig.verify ⇒ the stage does not exist: the verifier is
    # never invoked and the flow matches pre-verify behavior exactly.
    engine, state = await build_engine(tmp_path)

    async def never(*a, **k):
        raise AssertionError("verifier must not run without repo.verify")

    engine.verify_runner = never
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert job.verify_attempts == 0 and job.verify_failed is None
    assert engine.runner.fix_calls == []


async def test_pass_first_attempt_opens_pr_without_fix(tmp_path):
    engine, state, scripted = await _verified_engine(tmp_path, [[("./check.sh", 0, "all ok")]])
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert job.verify_attempts == 0 and job.verify_failed is None
    assert scripted.calls == 1 and engine.runner.fix_calls == []
    # The verify step reached the live step pipeline with the 🧪-kind marker.
    assert any(s.get("kind") == "verify" and "✓" in s["text"] for s in job.steps)


async def test_a_verify_step_says_when_how_long_and_how_often(tmp_path):
    # `t` passed on its re-run (the flake check): the step says it ran twice.
    engine, state, _ = await _verified_engine(
        tmp_path, [[("lint", 0, "ok", False, 1.234), ("t", 0, "ok", False, 9.0, 2)]],
        verify=("lint", "t"))
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    lint, t = [s for s in job.steps if s.get("kind") == "verify"]
    assert lint["seconds"] == 1.2 and "runs" not in lint and lint["ts"]
    assert t["seconds"] == 9.0 and t["runs"] == 2 and t["text"] == "1/3 · t ✓"


async def test_fail_fix_pass_records_attempt_and_truncates_payload(tmp_path):
    long_tail = "\n".join(f"error line {i}" for i in range(200))
    engine, state, scripted = await _verified_engine(
        tmp_path, [[("npm test", 1, long_tail)], [("npm test", 0, "ok")]]
    )
    engine.settings.verify_payload_max_bytes = 300
    await engine.handle(_trigger(state))

    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert job.verify_attempts == 1
    assert job.verify_failed is None  # cleared once verify passed
    assert scripted.calls == 2
    # Exactly one fix turn, fed the CAPPED payload (never the raw output).
    assert len(engine.runner.fix_calls) == 1
    payload = engine.runner.fix_calls[0]
    assert "truncated" in payload
    assert len(payload.encode()) <= 300 + len("… (truncated)\n".encode())
    assert payload.rstrip().endswith("error line 199")
    # Steps carry both the failing and the passing round.
    verify_steps = [s["text"] for s in job.steps if s.get("kind") == "verify"]
    assert any("✗" in t for t in verify_steps) and any("✓" in t for t in verify_steps)


async def test_cap_exhausted_fails_job_and_retry_works(tmp_path):
    engine, state, _scripted = await _verified_engine(
        tmp_path,
        [[("t", 1, "err one")], [("t", 1, "err two")], [("t", 1, "err three")]],
    )
    await engine.handle(_trigger(state))

    job = await _job(engine, state)
    assert job.phase.value == "error" and job.pr_url is None
    assert engine.github.calls == []  # NO PR
    assert job.verify_attempts == 3
    assert "err three" in (job.verify_failed or "")
    assert len(engine.runner.fix_calls) == 2  # cap 3 rounds ⇒ 2 fix turns
    # Jira sees the REAL failing output, not a summary.
    failure = next(c for c in state["comments"] if "verification failed" in c)
    assert "3 attempts" in failure and "err three" in failure and "`t`" in failure

    # Retry (re-trigger) starts a fresh loop; the verifier now passes.
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert job.verify_attempts == 0 and job.verify_failed is None


async def test_no_progress_stops_before_cap(tmp_path):
    # Identical failure output twice in a row ⇒ the fix turn changed nothing
    # observable — stop at attempt 2 even though the cap is 3.
    engine, state, _scripted = await _verified_engine(
        tmp_path, [[("t", 1, "same failure")], [("t", 1, "same failure")]]
    )
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "error" and job.pr_url is None
    assert job.verify_attempts == 2
    assert len(engine.runner.fix_calls) == 1
    assert any("stuck: the fix turn left the verify output unchanged; verification failed (2 attempts)"
               in c for c in state["comments"])
    assert classify(job.error) == "stuck"


async def test_a_fix_turn_that_changes_no_file_stops_the_loop(tmp_path):
    # The failure output differs, but the fix turn changed no file: no
    # progress — the loop stops before verifying again, a stuck job.
    engine, state, scripted = await _verified_engine(
        tmp_path, [[("t", 1, "err one")], [("t", 1, "err two")], [("t", 0, "ok")]]
    )
    engine.runner.fix_progress = False
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "error" and job.pr_url is None
    assert len(engine.runner.fix_calls) == 1 and scripted.calls == 1
    assert any("stuck: the fix turn changed no file; verification failed (1 attempts)" in c
               for c in state["comments"])
    assert classify(job.error) == "stuck"


async def test_a_fix_turn_that_edits_a_new_untracked_file_is_progress(tmp_path):
    # A file inside a new directory counts: the snapshot lists every
    # untracked file, not the directory.
    engine, state, _scripted = await _verified_engine(tmp_path, [[("t", 1, "err")], [("t", 1, "err 2")]])
    engine.runner.fix_progress = False
    engine.runner.implement_writes = {"newpkg/mod.py": "x = 1\n"}
    engine.runner.fix_writes = ["newpkg/mod.py"]
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and len(engine.runner.fix_calls) == 2


async def test_fix_run_failure_fails_job(tmp_path):
    engine, state, _scripted = await _verified_engine(tmp_path, [[("t", 1, "boom")]])

    async def failing_fix(issue, failures_text, workdir, session_id=None, agent_home=None, on_step=None, handle=None, model_override=None):
        return AgentResult(ok=False, error="stub fix failure")

    engine.runner.fix = failing_fix
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "error" and job.pr_url is None
    assert any("verification fix failed" in c for c in state["comments"])


async def test_verify_attempts_accumulate_across_review_fix_pass(tmp_path):
    # Implement's verify loop needs 2 fix rounds; the post-review-fix verify
    # pass (reset=False) needs 1 more — the drawer counter must show 3, not be
    # wiped back down by the later pass.
    engine, state, scripted = await _verified_engine(
        tmp_path,
        [
            [("t", 1, "err one")], [("t", 1, "err two")], [("t", 0, "ok")],
            [("t", 1, "err three")], [("t", 0, "ok")],
        ],
    )
    engine.runner.review_outputs = [
        "<verdict>FIX</verdict>\n<findings>\nx | low | f.txt:1 | y\n</findings>"
    ]  # round 2 defaults to OK
    await engine.handle(_trigger(state))

    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert scripted.calls == 5
    assert job.verify_attempts == 3  # 2 (implement) + 1 (post-review fix)
    assert job.verify_failed is None


# ---------------- baseline (the base commit) and timeouts ----------------


async def test_base_failure_is_preexisting_and_not_fed(tmp_path):
    # `lint` fails on the base commit too: failing before this change — no
    # fix turn, the run goes on past it, the PR opens and says so.
    old = ("lint", 1, "old lint error")
    engine, state, scripted = await _verified_engine(
        tmp_path, [[old, ("t", 0, "ok")]], verify=("lint", "t"), base=[old, ("t", 0, "ok")],
    )
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert engine.runner.fix_calls == [] and job.verify_attempts == 0
    assert scripted.base_calls == 1 and scripted.known == [{"lint"}]
    assert job.verify_failed is None and "old lint error" in job.verify_preexisting
    body = engine.github.calls[0]["body"]
    assert "failing before this change" in body and "old lint error" in body
    # The gate's own verdict per command, whatever the agent's summary says.
    assert "## ✅ Verify" in body
    assert "- `lint`: failing before this change (below)" in body and "- `t`: passed" in body
    assert any(s.get("preexisting") and "lint ✗" in s["text"] for s in job.steps)


async def test_new_failure_is_fed_without_the_preexisting_one(tmp_path):
    old = ("lint", 1, "old lint error")
    engine, state, _ = await _verified_engine(
        tmp_path, [[old, ("t", 1, "new boom")], [old, ("t", 0, "ok")]],
        verify=("lint", "t"), base=[old, ("t", 0, "ok")],
    )
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert len(engine.runner.fix_calls) == 1 and job.verify_attempts == 1
    assert "new boom" in engine.runner.fix_calls[0]
    assert "old lint error" not in engine.runner.fix_calls[0]
    assert "old lint error" in job.verify_preexisting


async def test_only_the_base_commit_run_writes_the_shared_cache(tmp_path):
    # The base commit's code (no agent) warms the shared package cache; every
    # run on the agent's code, the fix round's too, gets its worktree's own.
    engine, state, scripted = await _verified_engine(
        tmp_path, [[("t", 1, "boom")], [("t", 0, "ok")]], verify=("t",),
    )
    await engine.handle(_trigger(state))
    assert (await _job(engine, state)).pr_url
    assert scripted.shared == [(True, True), (False, False), (False, False)]


async def test_baseline_is_cached_per_base_sha(tmp_path):
    # The cap fails the first run; the retry is on the same base commit and
    # reads the cached baseline instead of running the base again.
    engine, state, scripted = await _verified_engine(
        tmp_path, [[("t", 1, "one")], [("t", 1, "two")], [("t", 1, "three")]], verify=("t",),
    )
    await engine.handle(_trigger(state))
    assert (await _job(engine, state)).phase.value == "error"
    await engine.handle(_trigger(state))
    assert (await _job(engine, state)).pr_url
    assert scripted.base_calls == 1
    cached = await engine.store.list_settings("verify.base:demo:")
    assert list(cached.values()) == [{"t": {"rc": 0, "ids": []}}]


async def test_concurrent_jobs_on_one_base_share_one_run(tmp_path):
    engine, _, scripted = await _verified_engine(tmp_path, [], verify=("t",), base=[("t", 1, "red")])
    repo = engine.registry.get("demo")
    dirs = [await engine.sandbox.prepare(repo, f"arch-bot/x-{n}", base_branch="test") for n in (1, 2)]
    jobs = [Job(id=f"i{n}:demo", issue_id=f"i{n}", issue_identifier=f"DEMO-{n}", phase=Phase.IMPLEMENTING)
            for n in (1, 2)]
    known = await asyncio.gather(*(engine._base_failures(j, repo, d) for j, d in zip(jobs, dirs)))
    assert [set(k) for k in known] == [{"t"}, {"t"}] and scripted.base_calls == 1
    # A verify command the cached entry lacks runs the base again.
    repo.verify = ["t", "lint"]
    scripted.base = [("t", 1, "red"), ("lint", 0, "ok")]
    assert set(await engine._base_failures(jobs[0], repo, dirs[0])) == {"t"}
    assert scripted.base_calls == 2


async def test_new_timeout_fails_the_job_without_a_fix_turn(tmp_path):
    # Infrastructure, not the agent's: no fix turn, no attempt counted, and
    # the observer files it apart from real verify failures.
    timeout = ("t", 124, "timeout: command did not finish in 600s", True)
    engine, state, _ = await _verified_engine(tmp_path, [[timeout]], verify=("t",))
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "error" and job.pr_url is None
    assert engine.runner.fix_calls == [] and job.verify_attempts == 0
    assert "timeout" in job.verify_failed
    assert classify(job.error) == "verify_timeout"
    assert any("verification timed out" in c for c in state["comments"])


async def test_timeout_on_the_base_too_is_preexisting(tmp_path):
    timeout = ("t", 124, "timeout: command did not finish in 600s", True)
    engine, state, _ = await _verified_engine(tmp_path, [[timeout]], verify=("t",), base=[timeout])
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert engine.runner.fix_calls == [] and "timeout" in job.verify_preexisting


async def test_a_baseline_timeout_is_not_cached_as_the_base_commits_failure(tmp_path):
    # A timeout is infrastructure, not a property of the base commit: it
    # counts for the job that saw it, but the next job on the same base runs
    # the baseline again instead of reading the timeout from the cache (which
    # would turn the command off for every later job on that base).
    timeout = ("t", 124, "timeout: command did not finish in 600s", True)
    engine, _, scripted = await _verified_engine(tmp_path, [], verify=("t",), base=[timeout])
    repo = engine.registry.get("demo")
    workdir = await engine.sandbox.prepare(repo, "arch-bot/x-1", base_branch="test")
    job = Job(id="i1:demo", issue_id="i1", issue_identifier="DEMO-1", phase=Phase.IMPLEMENTING)
    assert set(await engine._base_failures(job, repo, workdir)) == {"t"}
    scripted.base = [("t", 0, "ok")]
    assert await engine._base_failures(job, repo, workdir) == {}
    assert scripted.base_calls == 2
    assert list((await engine.store.list_settings("verify.base:demo:")).values()) == [
        {"t": {"rc": 0, "ids": []}}]


async def test_a_base_tests_run_that_times_out_reports_nothing(tmp_path):
    # The base commit's tests against the change: a timed-out command is a
    # broken run, not "existing tests that now fail" (it would mislead the
    # reviewer and the PR body).
    class Verifier:
        def __init__(self):
            self.dirs = []

        async def __call__(self, settings, repo, workdir, known_failing=(), keep_going=False,
                           shared_cache=False, cache_dir=None, changed=None):
            self.dirs.append(workdir)
            if "snapshot-tests-" in workdir:
                return [VerifyResult("t", 124, "timeout: command did not finish in 600s", True)]
            return [VerifyResult("t", 0, "ok")]

    engine, state = await build_engine(tmp_path)
    engine.registry.get("demo").verify = ["t"]
    engine.verify_runner = verifier = Verifier()
    engine.runner.implement_writes = {"on_test.txt": "edited\n"}   # a test file at base
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert any("snapshot-tests-" in d for d in verifier.dirs)
    assert job.base_tests_failed is None
    assert "Existing tests that now fail" not in engine.github.calls[0]["body"]


# ---------------- test-edit guard ----------------


async def test_fix_editing_test_files_flags_pr_and_notify(tmp_path):
    engine, state, _scripted = await _verified_engine(
        tmp_path, [[("t", 1, "boom")], [("t", 0, "ok")]]
    )
    engine.runner.fix_writes = ["feature.test.js"]
    await engine.handle(_trigger(state))

    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    body = engine.github.calls[0]["body"]
    assert "Test files were modified during the verification loop" in body
    assert "feature.test.js" in body
    # Same ⚠️ line in the completion message (comment path — no session).
    done = next(c for c in state["comments"] if "PR opened" in c)
    assert "Test files were modified during the verification loop" in done


async def test_implementer_writing_tests_is_legitimate(tmp_path):
    # The implementer itself adds tests: no ⚠️ stamp (only FIX turns are
    # stamped), and the change's test files are recorded from the diff.
    engine, state, _ = await _verified_engine(tmp_path, [[("t", 0, "ok")]])
    engine.runner.implement_writes = {"tests/test_feature.py": "def test_ac1(): assert True\n"}
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert job.test_files == ["tests/test_feature.py"]
    assert "Test files were modified" not in engine.github.calls[0]["body"]


async def test_fix_without_test_edits_has_no_flag(tmp_path):
    engine, state, _scripted = await _verified_engine(
        tmp_path, [[("t", 1, "boom")], [("t", 0, "ok")]]
    )
    engine.runner.fix_writes = ["helper.js"]  # not a test-pattern file
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert "test files" not in engine.github.calls[0]["body"]
    assert not any("test files" in c for c in state["comments"])


# ---------------- steering during a fix run ----------------


class SteerableWithFix(SteerableFakeRunner):
    async def fix(self, issue, failures_text, workdir, session_id=None, agent_home=None, on_step=None, handle=None, model_override=None):
        if await self._live(handle):
            return AgentResult(ok=False, error="steered", session_id=SESSION)
        return AgentResult(ok=True, session_id=SESSION, text="fixed")


async def test_comment_during_fix_run_steers(tmp_path):
    engine, state = await build_engine(tmp_path)
    runner = SteerableWithFix()
    engine.runner = runner
    engine.registry.get("demo").verify = ["t"]
    engine.verify_runner = ScriptedVerifier([[("t", 1, "boom")]])  # then pass
    issue_id = state["issue"].id

    task = asyncio.create_task(engine.handle(_trigger(state)))
    await runner.release(0)   # plan completes (no approval gate)
    await runner.release(1)   # implement completes → verify fails → fix is live
    await runner.wait_for(2)  # the fix run is live
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id,
            comment_id="c1", comment_body="also take this into account", mentioned=False,
        )
    )
    await runner.release(3)   # the steering run completes
    await asyncio.wait_for(task, timeout=10)

    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert runner.steer_calls and runner.steer_calls[0][0] == Phase.IMPLEMENTING
    assert any("Got your comment" in c for c in state["comments"])


# ---------------- revise path ----------------


async def test_revise_path_verifies_and_fixes(tmp_path):
    engine, state = await build_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(_trigger(state))  # verify not configured yet → PR opens
    assert (await _job(engine, state)).pr_url

    engine.registry.get("demo").verify = ["t"]
    scripted = ScriptedVerifier([[("t", 1, "revise boom")]])  # then pass
    engine.verify_runner = scripted
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id,
            comment_body="@arch-bot also fix this",
        )
    )
    job = await _job(engine, state)
    assert scripted.calls == 2
    assert len(engine.runner.fix_calls) == 1
    assert "revise boom" in engine.runner.fix_calls[0]
    assert job.verify_attempts == 1 and job.verify_failed is None
    assert any("PR updated" in c for c in state["comments"])
    assert len(engine.github.calls) == 1  # same PR, no new one


# ---------------- real command runner ----------------


def _settings(**kw) -> Settings:
    base = {}
    base.update(kw)
    return Settings(**base)


def _repo(tmp_path, verify) -> RepoConfig:
    return RepoConfig(key="r", remote="x", local_path=str(tmp_path), verify=verify)


async def test_run_verify_fail_fast(tmp_path):
    repo = _repo(tmp_path, ["echo hello", "false", "echo never"])
    results = await run_verify(_settings(), repo, str(tmp_path))
    assert [(r.rc == 0) for r in results] == [True, False]  # third never ran
    assert results[0].tail == "hello"


async def test_run_verify_combines_stdout_stderr(tmp_path):
    repo = _repo(tmp_path, ["echo out; echo err 1>&2; exit 3"])
    results = await run_verify(_settings(), repo, str(tmp_path))
    assert results[0].rc == 3
    assert "out" in results[0].tail and "err" in results[0].tail


async def test_verify_commands_get_no_claude_token_and_empty_stdin(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_2", "tok2")
    repo = _repo(tmp_path, ['test -z "$CLAUDE_CODE_OAUTH_TOKEN$CLAUDE_CODE_OAUTH_TOKEN_2" && cat && echo eof'])
    results = await run_verify(_settings(verify_cmd_timeout_seconds=5), repo, str(tmp_path))
    assert results[0].rc == 0 and results[0].tail == "eof"


async def test_timeout_counts_as_failure(tmp_path):
    repo = _repo(tmp_path, ["sleep 5"])
    results = await run_verify(_settings(verify_cmd_timeout_seconds=1), repo, str(tmp_path))
    assert len(results) == 1
    assert results[0].rc != 0 and "timeout" in results[0].tail
    assert results[0].timed_out


async def test_flaky_command_passes_on_retry(tmp_path):
    # Fails the first time only: the retry passes, so it never counts.
    repo = _repo(tmp_path, ["test -f ran || { touch ran; exit 1; }"])
    results = await run_verify(_settings(), repo, str(tmp_path))
    assert results[0].rc == 0 and results[0].runs == 2 and results[0].seconds > 0
    (tmp_path / "ran").unlink()
    results = await run_verify(_settings(verify_flake_retries=0), repo, str(tmp_path))
    assert results[0].rc == 1 and results[0].runs == 1


async def test_known_failing_neither_stops_the_run_nor_is_retried(tmp_path):
    failing = "echo x >> runs; exit 1"
    repo = _repo(tmp_path, [failing, "echo after"])
    results = await run_verify(_settings(), repo, str(tmp_path), known_failing={failing})
    assert [r.rc for r in results] == [1, 0]
    assert (tmp_path / "runs").read_text() == "x\n"
    # The base-commit run (`keep_going`) runs every command and retries failures.
    (tmp_path / "runs").unlink()
    results = await run_verify(_settings(), repo, str(tmp_path), keep_going=True)
    assert [r.rc for r in results] == [1, 0]
    assert (tmp_path / "runs").read_text() == "x\nx\n"


async def test_container_verify_gets_the_worktree_cache_unless_shared(tmp_path, monkeypatch):
    argvs = []

    class Proc:
        returncode = 0

        async def communicate(self):
            return b"ok", None

    async def fake_exec(*argv, **kw):
        argvs.append(argv)
        return Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    shared, wd = tmp_path / "shared", tmp_path / "wt"
    s = _settings(verify_in_container=True, sandbox_cache_dir=str(shared))
    await run_verify(s, _repo(tmp_path, ["t"]), str(wd))
    await run_verify(s, _repo(tmp_path, ["t"]), str(wd), keep_going=True, shared_cache=True)
    # A scratch snapshot of the job's code runs on the job's own cache.
    snap = tmp_path / "snapshot-hidden-wt"
    await run_verify(s, _repo(tmp_path, ["t"]), str(snap), keep_going=True, cache_dir=f"{wd}.cache")
    on_change, on_base, on_snapshot = argvs
    assert f"{wd}.cache:/sandbox-cache:rw" in on_change
    assert not any(str(shared) in a for a in on_change)
    assert f"{shared}:/sandbox-cache:rw" in on_base
    assert f"{snap}:/workspace:rw" in on_snapshot and f"{wd}.cache:/sandbox-cache:rw" in on_snapshot
    assert not any(str(shared) in a or f"{snap}.cache" in a for a in on_snapshot)
    assert not Path(f"{snap}.cache").exists()


def test_tail_keeps_last_lines_and_collapses_duplicates():
    text = "\n".join(["dup"] * 5 + [f"line{i}" for i in range(100)])
    assert _tail(text, 10).splitlines() == [f"line{i}" for i in range(90, 100)]
    assert _tail("a\na\nb\na", 10) == "a\nb\na"


def test_join_failures_caps_payload():
    settings = _settings(verify_payload_max_bytes=100)
    result = VerifyResult(cmd="c", rc=1, tail="x" * 500)
    passed = VerifyResult(cmd="ok", rc=0, tail="fine")
    joined = join_failures([passed, result], settings)
    assert "fine" not in joined  # only failing commands are included
    assert "truncated" in joined
    assert len(joined.encode()) <= 100 + len("… (truncated)\n".encode())


# ---------------- fix command shape ----------------


def test_fix_command_shape(monkeypatch):
    runner = AgentRunner(_settings())
    captured = {}

    async def fake_run(cmd, workdir, prompt=None, agent_home=None, on_step=None, handle=None,
                       require_container=False, role=None, tools_dir=None):
        captured["cmd"] = cmd
        captured["prompt"] = prompt
        captured["require_container"] = require_container
        return AgentResult(ok=True, text="x")

    monkeypatch.setattr(runner, "_run", fake_run)
    issue = IssueContext(id="i", identifier="ACME-1", title="t")
    asyncio.run(runner.fix(issue, "the failure output", "/wd", session_id="sess"))
    cmd = captured["cmd"]
    assert cmd[cmd.index("--effort") + 1] == "low"          # fixed, never adaptive
    assert cmd[cmd.index("--max-turns") + 1] == "40"
    assert cmd[cmd.index("--resume") + 1] == "sess"          # same build session
    tools = cmd[cmd.index("--allowedTools") + 1]
    assert "Edit" in tools and "Write" in tools              # write-capable
    deny = cmd[cmd.index("--disallowedTools") + 1]
    assert "git" in deny and "gh" in deny                    # orchestrator owns VCS
    assert captured["require_container"] is True            # write phase, container-only
    prompt = captured["prompt"]                              # sent via stdin, not argv
    assert "the failure output" in prompt and "<verify_failures>" in prompt
    assert "NOT weaken" in prompt


def test_verify_in_docker_follows_claude_and_never_leaves_the_sandbox():
    import pytest
    from pydantic import ValidationError

    from archbot.config import Settings

    assert Settings().verify_in_docker is False
    assert Settings(run_agent_in_container=True).verify_in_docker is True
    assert Settings(verify_in_container=True).verify_in_docker is True
    # The agent sandboxed, its code never on the host.
    assert Settings(run_agent_in_container=True, verify_in_container=False).verify_in_docker is True
    for network in ("host", "container:archbot"):
        with pytest.raises(ValidationError):
            Settings(agent_container_network=network)


async def test_every_verify_run_gets_the_changes_paths(tmp_path):
    # The commands may test only what changed (ARCHBOT_CHANGED_FILES): the
    # check on the change and the base commit's run see the same paths, and
    # the base commit's result is cached per set of paths.
    engine, state, scripted = await _verified_engine(tmp_path, [[("check", 0, "ok")]])
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    assert scripted.changed and all(c and "feature.txt" in c for c in scripted.changed)
    assert len({tuple(c) for c in scripted.changed}) == 1
    from datetime import timedelta

    from archbot.models import utcnow
    keys = await engine.store.settings_before("verify.base:demo:", utcnow() + timedelta(days=1))
    assert len(keys) == 1 and len(keys[0].split(":")) == 4


def test_run_verify_hands_the_paths_to_the_commands(tmp_path):
    from archbot.config import RepoConfig
    from archbot.verifier import run_verify

    settings = Settings(verify_in_docker=False, verify_flake_retries=0)
    repo = RepoConfig(key="r", remote="x", local_path=str(tmp_path), verify=[
        'test "$ARCHBOT_CHANGED_FILES" = "$(printf \'a.py\\nb/c.ts\')"'])
    (ok,) = asyncio.run(run_verify(settings, repo, str(tmp_path), changed=["a.py", "b/c.ts"]))
    assert ok.rc == 0, ok.tail
    unset = repo.model_copy(update={"verify": ['test -z "${ARCHBOT_CHANGED_FILES+x}"']})
    assert asyncio.run(run_verify(settings, unset, str(tmp_path)))[0].rc == 0


async def test_a_new_failure_inside_a_command_failing_at_base_is_fed(tmp_path):
    # The command fails at base already (one known test). Failing now with
    # another test too is the change's failure: fed to a fix turn, never
    # hidden as "failing before this change"; the known one stays that.
    old = ("t", 1, "FAILED tests/test_a.py::test_old - assert 1 == 2")
    new = ("t", 1, "FAILED tests/test_a.py::test_old - assert 1 == 2\nFAILED tests/test_b.py::test_new - boom")
    engine, state, _ = await _verified_engine(tmp_path, [[new], [old]], verify=("t",), base=[old])
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert len(engine.runner.fix_calls) == 1 and "test_new" in engine.runner.fix_calls[0]
    assert job.pr_url and "test_old" in job.verify_preexisting
    cached = await engine.store.list_settings("verify.base:demo:")
    assert list(cached.values()) == [{"t": {"rc": 1, "ids": ["tests/test_a.py::test_old"]}}]


def test_failure_ids_from_common_runners():
    from archbot.verifier import failure_ids
    out = "FAILED tests/test_cart.py::test_total - AssertionError\nERROR tests/test_db.py::test_conn\nFAIL src/cart.test.ts\n  ● Cart › adds an item\nsrc/api.ts(12,5): error TS2339: Property 'x' does not exist on type 'Y'.\n--- FAIL: TestTotal (0.00s)\napp/views.py:10:1: F401 'os' imported but unused\ncollected 12 items"
    assert failure_ids(out) == {
        "tests/test_cart.py::test_total", "tests/test_db.py::test_conn", "src/cart.test.ts",
        "Cart › adds an item", "src/api.ts: TS2339", "TestTotal", "app/views.py: F401"}
    assert failure_ids("Error: Cannot find module 'x'") == set()


def test_the_overlay_never_reads_through_a_symlinked_directory(tmp_path):
    """The agent replaced a tracked directory with a link to a host one: a
    file of the change under it is not copied into the scratch snapshot."""
    from archbot.verifier import DiffFile, overlay_source

    host, work, scratch = tmp_path / "host", tmp_path / "work", tmp_path / "scratch"
    for d in (host, work, scratch):
        d.mkdir()
    (host / "b.txt").write_text("host secret\n")
    (work / "a").symlink_to(host)
    (work / "c.txt").write_text("own\n")
    overlay_source([DiffFile(old="a/b.txt", new="a/b.txt"), DiffFile(old=None, new="c.txt")],
                   str(work), str(scratch))
    assert not (scratch / "a").exists() and (scratch / "c.txt").read_text() == "own\n"
    # With the link itself in the change: copied as a link, the host file untouched.
    overlay_source([DiffFile(old=None, new="a"), DiffFile(old="a/b.txt", new="a/b.txt")],
                   str(work), str(scratch))
    assert (scratch / "a").is_symlink() and (host / "b.txt").read_text() == "host secret\n"
