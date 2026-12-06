"""Multi-repo fan-out: an issue with several Jira COMPONENTS becomes one
sub-job per repo — parallel planning, ONE approval gate, parallel
implementation, one draft PR per repo."""

from archbot import git_ops
from archbot.models import Phase, TriggerEvent, TriggerKind
from archbot.simulation import build_engine


async def _multi_engine(tmp_path, require_approval=True, **kw):
    engine, state = await build_engine(tmp_path, extra_repos=("demo2",), **kw)
    engine.settings.require_approval = require_approval
    state["issue"].components = ["demo", "demo2"]
    return engine, state


async def _branches(origin) -> str:
    _, out, _ = await git_ops.run_git(
        ["for-each-ref", "--format=%(refname:short)", "refs/heads"], cwd=str(origin)
    )
    return out


async def test_fanout_plans_all_repos_one_gate(tmp_path):
    engine, state = await _multi_engine(tmp_path)
    issue_id = state["issue"].id

    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))

    # One sub-job per repo, both awaiting the shared gate.
    jobs = await engine.store.get_for_issue(issue_id)
    assert [j.id for j in jobs] == [f"{issue_id}:demo", f"{issue_id}:demo2"]
    assert all(j.phase.value == "awaiting_approval" for j in jobs)
    assert {j.repo_key for j in jobs} == {"demo", "demo2"}

    # Two plan comments (repo-tagged, without the approval hint), then ONE
    # approval-wait comment.
    plans = [c for c in state["comments"] if "📋 **Plan**" in c]
    assert len(plans) == 2
    assert {c.split(" · ")[0] for c in plans} == {"**demo**", "**demo2**"}
    gate = [c for c in state["comments"] if "Waiting for your approval" in c]
    assert len(gate) == 1 and gate[0].startswith("⏸️ ") and state["comments"][-1] == gate[0]


async def test_single_approval_implements_all(tmp_path):
    engine, state = await _multi_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION,
            issue_id=issue_id,
            comment_body="approved, continue",
            mentioned=False,
        )
    )

    jobs = await engine.store.get_for_issue(issue_id)
    assert all(j.phase.value == "done" for j in jobs)
    # One draft PR per repo, each attached to the issue.
    assert len(engine.github.calls) == 2
    urls = {j.pr_url for j in jobs}
    assert len(urls) == 2 and all(u for u in urls)
    assert len(state["attachments"]) == 2
    # Task branch pushed in BOTH origins; bases untouched.
    for origin in (tmp_path / "origin.git", tmp_path / "demo2-origin.git"):
        branches = await _branches(origin)
        assert "arch-bot/DEMO-42" in branches
        assert "test" in branches and "main" in branches
    # "Start" and "Review" each move the issue ONCE, however many repo jobs
    # ran; each repo announces its own PR, tagged.
    assert state["state_changes"] == [
        {"issue": issue_id, "state": "Start"},
        {"issue": issue_id, "state": "Review"},
    ]
    done = [c for c in state["comments"] if "Draft PR opened" in c]
    assert len(done) == 2
    assert any("**demo**" in c for c in done) and any("**demo2**" in c for c in done)


async def test_partial_failure_keeps_other_pr(tmp_path):
    # demo2's implement fails: demo still gets its PR, demo2 reports the error.
    # "Start" fired once for the issue (implementation was genuinely
    # attempted), but the issue-level finish ("Review" / final response)
    # does NOT happen.
    engine, state = await _multi_engine(
        tmp_path, require_approval=False, fail_impl_keys=("demo2",)
    )
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))

    by_key = {j.repo_key: j for j in await engine.store.get_for_issue(issue_id)}
    assert by_key["demo"].phase.value == "done" and by_key["demo"].pr_url
    assert by_key["demo2"].phase.value == "error" and by_key["demo2"].pr_url is None
    assert "implementation failed (demo2)" in (by_key["demo2"].error or "")
    assert len(state["attachments"]) == 1
    assert any("implementation failed (demo2)" in c for c in state["comments"])
    assert state["state_changes"] == [{"issue": issue_id, "state": "Start"}]


async def test_repo_wait_placeholder_replaced_by_fanout(tmp_path):
    # No repo resolvable -> single waiting placeholder (id == issue_id). Once
    # the components arrive, an approval comment re-plans: the placeholder is
    # deleted and replaced by the per-repo sub-jobs.
    from archbot.repos import RepoRegistry

    engine, state = await _multi_engine(tmp_path)
    real_registry = engine.registry
    engine.registry = RepoRegistry([])
    state["issue"].components = []
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    assert [j.id for j in await engine.store.get_for_issue(issue_id)] == [issue_id]

    engine.registry = real_registry
    state["issue"].components = ["demo", "demo2"]
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION,
            issue_id=issue_id,
            comment_body="I added the repos, you can start",
            mentioned=False,
        )
    )
    jobs = await engine.store.get_for_issue(issue_id)
    assert [j.id for j in jobs] == [f"{issue_id}:demo", f"{issue_id}:demo2"]
    assert all(j.phase.value == "awaiting_approval" for j in jobs)


async def test_retrigger_with_open_prs_lists_all(tmp_path):
    engine, state = await _multi_engine(tmp_path, require_approval=False)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    assert len(state["attachments"]) == 2

    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    assert len(state["attachments"]) == 2  # no duplicate PRs
    dup = [c for c in state["comments"] if "already opened PRs" in c]
    assert len(dup) == 1 and dup[0].count("/pull/") == 2


async def test_comment_revises_all_open_prs(tmp_path):
    engine, state = await _multi_engine(tmp_path, require_approval=False)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    assert len(engine.github.calls) == 2

    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION,
            issue_id=issue_id,
            comment_body="@arch-bot handle the null case too",
        )
    )
    # Both PR branches got the revision; no new PRs, no new attachments.
    assert len(engine.github.calls) == 2 and len(state["attachments"]) == 2
    assert sum("PR updated" in c for c in state["comments"]) == 2


async def test_revision_without_changes_answers_once(tmp_path):
    engine, state = await _multi_engine(tmp_path, require_approval=False)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))

    engine.runner.make_change = False  # the revision needs no code change
    before = len(state["comments"])
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION,
            issue_id=issue_id,
            comment_body="@arch-bot why is it like this?",
        )
    )
    new = state["comments"][before:]
    # ONE combined answer (first job's text) — not one "no change" per repo.
    assert sum("Applied revision" in c for c in new) == 1
    assert not any("No changes were needed" in c for c in new)


async def test_single_repo_job_gets_composite_id(tmp_path):
    # The single-repo path is unchanged behaviorally, but the job id is now
    # issue_id:repo_key.
    engine, state = await build_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    jobs = await engine.store.get_for_issue(issue_id)
    assert [j.id for j in jobs] == [f"{issue_id}:demo"]
    assert jobs[0].phase.value == "done"


async def test_an_approval_implements_only_the_siblings_whose_plan_it_saw(tmp_path):
    # A sibling stopped from the dashboard, or one that failed before it had
    # a plan, is never implemented (nor marked human-approved) by the gate's
    # approval of the others.
    for case in ("stopped", "no plan"):
        engine, state = await _multi_engine(tmp_path / case.replace(" ", "_"))
        issue_id = state["issue"].id
        await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
        other = await engine.store.get(f"{issue_id}:demo2")
        if case == "stopped":
            assert await engine.ui_stop(other.id, "alice") == "stopped"
        else:
            other = other.model_copy(update={"phase": Phase.ERROR, "error": "planning failed",
                                             "plan_text": None})
            await engine.store.save(other)
        await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id,
                                         comment_body="approve", mentioned=False))
        demo, demo2 = [await engine.store.get(f"{issue_id}:{k}") for k in ("demo", "demo2")]
        assert demo.pr_url and demo.human_approved, case
        assert demo2.phase.value == "error" and not demo2.pr_url and not demo2.human_approved, case


async def test_a_repo_cut_short_is_retried_by_a_reassign_or_an_approval(tmp_path):
    """One repo opened its PR, the other failed after the shared approval: a
    re-assign or an approval retries the failed one with its approved plan
    (never a refusal, never a revision of the open PR), and the issue then
    moves to Review once, with the worklog first."""
    for case in ("reassign", "approval"):
        engine, state = await _multi_engine(tmp_path / case)
        issue_id = state["issue"].id
        orig = engine.runner.implement
        failed = []

        async def flaky(issue, plan, workdir, orig=orig, failed=failed, **kw):
            result = await orig(issue, plan, workdir, **kw)
            if "demo2" in workdir and not failed:
                failed.append(workdir)
                result.ok, result.error = False, "CLI crashed"
            return result
        engine.runner.implement = flaky
        await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
        await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id,
                                         comment_id="c1", comment_body="approve", mentioned=False))
        demo, demo2 = [await engine.store.get(f"{issue_id}:{k}") for k in ("demo", "demo2")]
        assert demo.pr_url and demo2.phase == Phase.ERROR and failed, case
        assert [c["state"] for c in state["state_changes"]] == ["Start"], case

        retry = (TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id) if case == "reassign"
                 else TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id,
                                   comment_id="c2", comment_body="go", mentioned=False))
        await engine.handle(retry)
        demo, demo2 = [await engine.store.get(f"{issue_id}:{k}") for k in ("demo", "demo2")]
        assert demo2.pr_url and demo2.phase == Phase.DONE, case
        assert len(engine.github.calls) == 2, case                    # no revision of demo's PR
        assert any("Retrying `demo2` with the approved plan." in c for c in state["comments"]), case
        assert [c["state"] for c in state["state_changes"]] == ["Start", "Review"], case
        assert len(state["worklogs"]) == 1, case
