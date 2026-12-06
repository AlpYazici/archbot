"""PR shepherd (S) on the bot's own PRs: red CI -> capped fix turns through
the revision path; a human review -> revision; green CI with a clean review
and every acceptance criterion met -> a merge PROPOSAL (never a merge)."""

from archbot.models import GitHubEvent, TriggerEvent, TriggerKind
from archbot.simulation import build_engine


async def _pr_engine(tmp_path):
    engine, state = await build_engine(tmp_path)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.pr_url
    return engine, state, job


def _ci(job, conclusion, sha="s1"):
    return GitHubEvent(delivery_id="d", kind="check_suite.completed", repo="org/demo",
                       origin="agent", pr_number=1, pr_url=job.pr_url, head_ref=job.branch,
                       head_sha=sha, conclusion=conclusion)


async def test_red_ci_gets_a_fix_turn_then_gives_up(tmp_path):
    engine, state, job = await _pr_engine(tmp_path)
    revisions = []
    orig = engine.runner.revise

    async def revise(issue, body, workdir, **kw):
        revisions.append(body)
        return await orig(issue, body, workdir, **kw)
    engine.runner.revise = revise

    await engine.handle_github(_ci(job, "failure", "s1"))
    await engine.handle_github(_ci(job, "failure", "s1"))   # same head: handled once
    await engine.handle_github(_ci(job, "failure", "s2"))
    await engine.handle_github(_ci(job, "failure", "s3"))   # cap (2) reached

    assert len(revisions) == 2 and "assert 1 == 2" in revisions[0]
    assert "must NOT weaken" in revisions[0]
    job = await engine.store.get(job.id)
    assert job.ci_fix_attempts == 2
    assert any("still red" in c for c in state["comments"])
    assert any("still red" in c["body"] for c in engine.github.pr_comments)
    fixes = [e for e in await engine.events.events() if e["kind"] == "archbot.ci_fix"]
    assert len(fixes) == 2


async def test_green_ci_proposes_merge_once(tmp_path):
    engine, _state, job = await _pr_engine(tmp_path)
    await engine.handle_github(_ci(job, "success"))
    await engine.handle_github(_ci(job, "success"))
    assert len(engine.github.pr_comments) == 1
    assert "Proposed for merge" in engine.github.pr_comments[0]["body"]


async def test_no_merge_proposal_with_open_findings(tmp_path):
    engine, _state, job = await _pr_engine(tmp_path)
    job.review_findings = "security | high | a.py:1 | x"
    await engine.store.save(job)
    await engine.handle_github(_ci(job, "success"))
    assert not getattr(engine.github, "pr_comments", [])


async def test_no_merge_proposal_for_a_change_that_was_not_reviewed(tmp_path):
    # No review (the reviewer run failed) is no clean review.
    engine, _state, job = await _pr_engine(tmp_path)
    job.review_verdict, job.not_reviewed = None, "token ceiling per job reached (1000)"
    await engine.store.save(job)
    await engine.handle_github(_ci(job, "success"))
    assert not getattr(engine.github, "pr_comments", [])


async def test_human_review_becomes_revision(tmp_path):
    engine, _state, job = await _pr_engine(tmp_path)
    engine.github.inline_comments = [{"path": "feature.txt", "line": 1, "body": "rename this"}]
    seen = []
    orig = engine.runner.revise

    async def revise(issue, body, workdir, **kw):
        seen.append(body)
        return await orig(issue, body, workdir, **kw)
    engine.runner.revise = revise
    ev = GitHubEvent(delivery_id="d", kind="pull_request_review.submitted", repo="org/demo",
                     origin="agent", pr_number=1, pr_url=job.pr_url, head_ref=job.branch,
                     review_id=5, review_state="changes_requested", review_body="please fix",
                     actor="alice", actor_association="MEMBER")
    await engine.handle_github(ev)
    assert seen and "please fix" in seen[0] and "feature.txt:1: rename this" in seen[0]
    ev.review_state = "approved"
    await engine.handle_github(ev)
    ev.review_state, ev.actor_association = "changes_requested", "NONE"   # outsider
    await engine.handle_github(ev)
    assert len(seen) == 1


async def test_unknown_branch_is_ignored(tmp_path):
    engine, _state, job = await _pr_engine(tmp_path)
    ev = _ci(job, "failure")
    ev.head_ref, ev.pr_url = "arch-bot/OTHER-1-x", "https://github.com/example/demo/pull/99"
    await engine.handle_github(ev)
    assert (await engine.store.get(job.id)).ci_fix_attempts == 0


async def test_ci_event_without_pr_url_needs_branch_and_repo(tmp_path):
    engine, _state, job = await _pr_engine(tmp_path)
    repo = engine.registry.repos[0]
    engine.repo_by_slug = lambda slug: repo if slug == "org/demo" else None
    ev = _ci(job, "failure")
    ev.pr_url = None
    ev.repo = "org/other"                     # same branch name, different repo
    await engine.handle_github(ev)
    assert (await engine.store.get(job.id)).ci_fix_attempts == 0
    ev.repo = "org/demo"
    await engine.handle_github(ev)
    assert (await engine.store.get(job.id)).ci_fix_attempts == 1


async def test_no_merge_proposal_while_other_checks_pending(tmp_path):
    engine, _state, job = await _pr_engine(tmp_path)
    engine.github.combined_checks = "pending"
    await engine.handle_github(_ci(job, "success"))
    assert not getattr(engine.github, "pr_comments", [])


async def test_paused_factory_skips_ci_fix(tmp_path):
    engine, _state, job = await _pr_engine(tmp_path)
    await engine.store.set_setting("paused", True)
    await engine.handle_github(_ci(job, "failure"))
    assert (await engine.store.get(job.id)).ci_fix_attempts == 0
