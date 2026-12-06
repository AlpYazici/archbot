"""End-to-end control-flow tests using the offline simulation harness.

Real git + real engine + real sandbox; only Claude and the tracker are
stubbed. Proves: trigger -> plan -> branch-from-latest-base -> commit -> push
-> draft PR -> attach to issue -> In Review, with no approval gate; plus
comment-driven revision of an open PR on the same branch/session.
"""

import subprocess
from pathlib import Path

from archbot import git_ops
from archbot.models import IssueContext, TriggerEvent, TriggerKind
from archbot.simulation import build_engine, run_demo


async def _branches(origin) -> str:
    _, out, _ = await git_ops.run_git(
        ["for-each-ref", "--format=%(refname:short)", "refs/heads"], cwd=str(origin)
    )
    return out


async def test_full_flow_on_assign(tmp_path):
    r = await run_demo(tmp_path)

    assert r["final_phase"] == "done"

    # PR linked back to the issue, issue moved to In Review.
    assert len(r["attachments"]) == 1
    assert r["attachments"][0]["url"].endswith("/pull/1")
    assert r["state_changes"] == [
        {"issue": "issue_demo", "state": "Start"},
        {"issue": "issue_demo", "state": "Review"},
    ]
    # The sub-task workflow's Review transition requires time spent > 0: the
    # agent runs' summed wall-clock (plan + implement + review at 1.5 s each
    # in the stub) is logged for the issue before the transition.
    assert r["worklogs"] == [{"issue": "issue_demo", "seconds": 4}]

    joined = "\n".join(r["comments"])
    assert "📋 **Plan**" in joined
    assert "PR opened" in joined

    # The task branch was cut from base and pushed to origin.
    branches = await _branches(tmp_path / "origin.git")
    assert "arch-bot/DEMO-42" in branches
    # main and test remain; nothing pushed onto them beyond their seed.
    assert "test" in branches and "main" in branches


async def test_comment_revises_open_pr(tmp_path):
    engine, state = await build_engine(tmp_path)
    issue_id = state["issue"].id

    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.pr_url  # PR is open
    posted = len(state["comments"])

    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION,
            issue_id=issue_id,
            comment_body="@arch-bot also handle the null case",
        )
    )
    # Revision pushed to the SAME branch — the existing PR updates, no new PR.
    assert len(state["attachments"]) == 1
    assert len(engine.github.calls) == 1
    # The issue gets the result only; the progress line is the dashboard's.
    (updated,) = state["comments"][posted:]
    assert "PR updated" in updated
    status = [m["text"] for m in await engine.events.messages(job.id) if m["kind"] == "status"]
    assert status[-1] == "Applying the comment to the PR…"


async def test_comment_question_is_readonly_reply(tmp_path):
    # With no PR yet (no change made), a comment is a read-only reply.
    engine, state = await build_engine(tmp_path, make_change=False)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    assert (await engine.store.get_for_issue(issue_id))[0].pr_url is None
    before = len(state["attachments"])

    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION,
            issue_id=issue_id,
            comment_body="@arch-bot why is this needed? can you explain",
        )
    )
    # A question does not change code: no new attachment.
    assert len(state["attachments"]) == before
    assert any("looks fine" in c for c in state["comments"])


async def test_no_change_path(tmp_path):
    engine, state = await build_engine(tmp_path, make_change=False)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))

    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "done"
    assert state["attachments"] == []
    assert any("No changes were needed" in c for c in state["comments"])


async def test_plan_failure_sets_error(tmp_path):
    engine, state = await build_engine(tmp_path, fail=True)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "error"
    assert any("planning failed" in c for c in state["comments"])


async def test_a_failure_is_reported_in_the_projects_words(tmp_path):
    """The failure comment is the profile's `[messages]` template; the job's
    error keeps the English default, which the observer classifies."""
    engine, state = await build_engine(tmp_path, fail=True)
    engine.profile.messages.planning_failed = "Plan could not be made{repo}: {error}"
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.error == "planning failed: stub failure"
    assert state["comments"][-1] == "⚠️ Plan could not be made: stub failure"


async def test_reassign_does_not_duplicate_pr(tmp_path):
    engine, state = await build_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    assert len(state["attachments"]) == 1

    # Re-assigning (or a redelivered webhook) must NOT re-run or open a second PR.
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    assert len(state["attachments"]) == 1
    assert any("already opened a PR" in c for c in state["comments"])


async def test_repo_pr_base_targets_pr_only(tmp_path):
    # pr_base different from base_branch: the task branch is cut FROM
    # base_branch (test) while the PR is opened INTO pr_base (main).
    engine, state = await build_engine(tmp_path)
    engine.registry.get("demo").pr_base = "main"
    issue_id = state["issue"].id

    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "done"
    assert job.base_branch == "test" and job.pr_base == "main"
    assert engine.github.calls and engine.github.calls[0]["base"] == "main"
    # Only the task branch was pushed; both bases keep their seed tips.
    branches = await _branches(tmp_path / "origin.git")
    assert "arch-bot/DEMO-42" in branches
    assert "test" in branches and "main" in branches


async def test_default_pr_base_unchanged(tmp_path):
    # Without pr_base configured, the PR still targets the branch-from base.
    engine, state = await build_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.base_branch == "test" and job.pr_base == "test"
    assert engine.github.calls[0]["base"] == "test"


async def test_session_resumed_across_phases(tmp_path):
    # One agent session per issue: plan starts fresh, a follow-up comment on the
    # open PR resumes the captured session (same context).
    engine, state = await build_engine(tmp_path)
    issue_id = state["issue"].id

    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.agent_session_id == "sess-stub"  # captured from the plan run

    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id, comment_body="@arch-bot also add this"
        )
    )
    # plan got no session (fresh); the revision resumed the issue's session.
    assert engine.runner.sessions[0] is None
    assert engine.runner.sessions[-1] == "sess-stub"


async def test_terminal_jobs_evict_engine_state(tmp_path):
    # Once every job of an issue is terminal, the engine's per-issue dicts
    # must not keep its keys (process-lifetime growth).
    engine, state = await build_engine(tmp_path)
    issue_id = state["issue"].id
    # Seed the dicts as a live run would.
    engine._recent_comment[issue_id] = ("hello", 0.0)

    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    jobs = await engine.store.get_for_issue(issue_id)
    assert jobs and all(j.phase.value == "done" for j in jobs)

    assert issue_id not in engine._locks
    assert issue_id not in engine._recent_comment
    assert not any(k.startswith(issue_id) for k in engine._steer)


async def test_recover_stuck_resets_implementing(tmp_path):
    from archbot.models import Job, Phase

    engine, state = await build_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.store.save(
        Job(id=issue_id, issue_id=issue_id, issue_identifier="DEMO-42", phase=Phase.IMPLEMENTING)
    )
    await engine.recover_stuck()
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "error"
    assert any("was interrupted by a restart" in c for c in state["comments"])


async def test_a_pr_a_restart_interrupted_is_reported_and_the_issue_moves(tmp_path):
    from archbot.models import Job, Phase

    engine, state = await build_engine(tmp_path)
    issue_id = state["issue"].id
    url = "https://github.com/example/demo/pull/9"
    await engine.store.save(Job(id=issue_id, issue_id=issue_id, issue_identifier="DEMO-42",
                                phase=Phase.PR_OPEN, pr_url=url))
    await engine.recover_stuck()
    (job,) = await engine.store.get_for_issue(issue_id)
    assert job.phase.value == "done"
    assert any(url in c and "A restart interrupted" in c for c in state["comments"])
    assert [c["state"] for c in state["state_changes"]] == ["Review"] and len(state["worklogs"]) == 1


async def test_parent_gets_pointer_comment_never_a_state_change(tmp_path):
    # The bot's unit of work is the sub-task; the parent only ever gets a
    # one-line pointer comment when the PR opens — never a transition, field
    # write, or attach of its own. The PR body carries both keys and the
    # parent's Technical Analysis link.
    engine, state = await build_engine(tmp_path)
    issue = state["issue"]
    issue.parent = {
        "id": "parent_1", "identifier": "ACME-1", "title": "Parent issue",
        "url": "https://example.atlassian.net/browse/ACME-1", "issue_type": "Story",
    }
    state["issues"] = {
        "parent_1": IssueContext(
            id="parent_1", identifier="ACME-1", title="Parent issue",
            technical_analysis_url="https://confluence.example/ta",
        )
    }
    issue_id = issue.id

    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))

    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "done" and job.pr_url

    parent_comments = [c for c in state["comments"] if c.startswith("🔗")]
    assert len(parent_comments) == 1
    assert job.pr_url in parent_comments[0] and issue.identifier in parent_comments[0]
    assert all(sc["issue"] != "parent_1" for sc in state["state_changes"])
    assert all(a["issue"] != "parent_1" for a in state["attachments"])

    body = engine.github.calls[0]["body"]
    assert issue.identifier in body and "ACME-1" in body
    assert "https://confluence.example/ta" in body


async def test_forged_git_fails_the_job_without_a_push(tmp_path):
    """The agent replaces its worktree's `.git` by a repository of its own
    with a pre-commit and a pre-push hook: the job ends in an error — no
    commit, no push, no PR, and no hook ran on the host."""
    engine, state = await build_engine(tmp_path)
    marker = tmp_path / "hook-ran"
    implement = engine.runner.implement

    def git(*args):
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout

    async def forging_implement(issue, plan_text, workdir, **kw):
        result = await implement(issue, plan_text, workdir, **kw)
        # A repository of its own on the task branch, pushing to the same origin.
        branch = git("-C", workdir, "rev-parse", "--abbrev-ref", "HEAD").strip()
        (Path(workdir) / ".git").unlink()
        git("init", "-q", "-b", branch, workdir)
        git("-C", workdir, "-c", "user.name=a", "-c", "user.email=a@a",
            "commit", "-q", "--allow-empty", "-m", "a")
        git("-C", workdir, "remote", "add", "origin", str(tmp_path / "origin.git"))
        for hook in ("pre-commit", "pre-push"):
            path = Path(workdir) / ".git" / "hooks" / hook
            path.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
            path.chmod(0o755)
        return result

    engine.runner.implement = forging_implement
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))

    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.phase.value == "error"
    assert "refusing to run git" in job.error
    assert not marker.exists()
    assert "arch-bot/DEMO-42" not in await _branches(tmp_path / "origin.git")
    assert engine.github.calls == []
