"""Factory review of human / tool PRs (R): every non-bot PR on a registered
repo whose `review` is on is reviewed when opened, reopened, made ready and
on every push; the project's policy `[review]` decides in code which bases it
takes on, which PRs go to a person without an agent run (size, important
paths) and whom it asks. Otherwise the fresh-session three-lens review on a
detached checkout of the head: an APPROVE when it is clean (low findings
only, a security score under the threshold), else a COMMENT review — and the
bot's own earlier approval is withdrawn. Bot PRs and drafts are skipped; a
linked tracker issue gets the high-severity findings."""

from archbot import git_ops
from archbot.models import GitHubEvent, IssueContext
from archbot.policy import RepoReview, ReviewRules
from archbot.simulation import build_engine

FIX = (
    "<verdict>FIX</verdict><findings>\n"
    "security | high | feature.py:1 | user input reaches eval\n"
    "consistency | low | README | duplicated helper\n"
    "</findings>"
)
LOW = "<verdict>FIX</verdict><findings>\nconsistency | low | feature.py:1 | a helper exists\n</findings>"
MEDIUM = "<verdict>FIX</verdict><findings>\ncorrectness | medium | feature.py:1 | an edge case\n</findings>"


async def _open_pr(tmp_path, number=7, files=None):
    """Push a feature commit to origin as refs/pull/<n>/head (what GitHub does)."""
    work = tmp_path / f"contrib-{number}"
    await git_ops.run_git(["clone", str(tmp_path / "origin.git"), str(work)], cwd=str(tmp_path))
    await git_ops.run_git(["checkout", "-b", "feature", "origin/test"], cwd=str(work))
    for name, body in (files or {"feature.py": "eval(input())\n"}).items():
        (work / name).write_text(body)
    g = ["-c", "user.name=h", "-c", "user.email=h@h"]
    await git_ops.run_git([*g, "add", "-A"], cwd=str(work))
    await git_ops.run_git([*g, "commit", "-m", "human change"], cwd=str(work))
    await git_ops.run_git(["push", "origin", f"feature:refs/pull/{number}/head"], cwd=str(work))


def _event(number=7, origin="human", kind="pull_request.opened", draft=False, base="test", head="feature"):
    return GitHubEvent(
        delivery_id="d", kind=kind, repo="org/demo", origin=origin, pr_number=number,
        pr_url=f"https://github.com/org/demo/pull/{number}", head_ref=head,
        base_ref=base, draft=draft, author="alice",
    )


async def _engine(tmp_path):
    engine, state = await build_engine(tmp_path)
    repo = engine.registry.repos[0]
    engine.repo_by_slug = lambda slug: repo if slug == "org/demo" else None
    return engine, state


def _rules(engine, reviewers=("alice", "bob", "carol"), **kw):
    """`[review]` for the demo repo; the PR's author is alice."""
    repo = kw.pop("repo", {})
    engine.policy.review = ReviewRules(
        **kw, repo={"demo": RepoReview(reviewers=list(reviewers), **repo)})


def _notes(engine):
    return [c["body"] for c in getattr(engine.github, "pr_comments", [])]


def _asked(engine):
    return [r["reviewers"] for r in engine.github.review_requests]


async def test_human_pr_gets_factory_review(tmp_path):
    engine, _state = await _engine(tmp_path)
    await _open_pr(tmp_path)
    engine.runner.review_outputs = [FIX]
    await engine.handle_github(_event())

    call = engine.runner.review_calls[0]
    assert "eval(input())" in call["diff"] and call["plan"] is None
    # The repo's conventions come from the PR's base, never its own CLAUDE.md.
    assert call["guidance_ref"] == "origin/test" and call["previous"] is None
    review = engine.github.posted_reviews[0]
    assert review["number"] == 7 and "user input reaches eval" in review["body"]
    assert review["event"] == "COMMENT"                         # a high finding: no approval
    # Only findings with a numeric line become inline comments.
    assert review["comments"] == [{
        "path": "feature.py", "line": 1,
        "body": "**security · high** — user input reaches eval",
    }]
    job = await engine.store.get("pr:org/demo#7")
    assert job.phase.value == "done" and job.review_verdict == "FIX"
    out = {o["job_id"]: o for o in await engine.events.outcomes()}
    assert out["pr:org/demo#7"]["outcome"] == "reviewed"
    ev = [e for e in await engine.events.events() if e["kind"] == "archbot.pr_review"]
    assert len(ev) == 1
    # The detached review worktree is gone, and no branch was created.
    _, branches, _ = await git_ops.run_git(["branch", "--list"], cwd=engine.registry.repos[0].local_path)
    assert "feature" not in branches


async def test_a_refuted_high_finding_is_not_posted_on_a_human_pr(tmp_path):
    """The reviewer's prompt promises a second check of each high finding:
    on a human's PR too, a refuted one never reaches the PR."""
    engine, _ = await _engine(tmp_path)
    await _open_pr(tmp_path)
    engine.runner.review_outputs = [FIX]
    engine.runner.refute_outputs = ["<verdict>refuted</verdict><reason>the input is a test fixture</reason>"]
    await engine.handle_github(_event())

    assert engine.runner.refute_calls == ["security | high | feature.py:1 | user input reaches eval"]
    review = engine.github.posted_reviews[0]
    assert "user input reaches eval" not in review["body"] and review["comments"] == []
    assert "duplicated helper" in review["body"] and review["event"] == "APPROVE"   # a low one left
    job = await engine.store.get("pr:org/demo#7")
    assert job.review_found == 2 and job.review_refuted[0][1] == "the input is a test fixture"


async def test_a_clean_review_approves(tmp_path):
    engine, _ = await _engine(tmp_path)
    await _open_pr(tmp_path)
    await engine.handle_github(_event())
    review = engine.github.posted_reviews[0]
    assert review["event"] == "APPROVE" and "approved" in review["body"]
    job = await engine.store.get("pr:org/demo#7")
    assert job.pr_review.approval_id == review["id"] and review["commit_id"] == job.review_sha
    out = {o["job_id"]: o for o in await engine.events.outcomes()}
    assert out["pr:org/demo#7"]["outcome"] == "approved"


async def test_no_approval_lands_on_a_push_made_during_the_review(tmp_path):
    """A push while the reviewer runs: the review stays on the commit it saw
    and approves nothing; the new head's own review decides."""
    engine, _ = await _engine(tmp_path)
    await _open_pr(tmp_path)
    run = engine.runner.review_diff

    async def push_meanwhile(*a, **kw):
        work, g = str(tmp_path / "contrib-7"), ["-c", "user.name=h", "-c", "user.email=h@h"]
        (tmp_path / "contrib-7" / "feature.py").write_text("print('later')\n")
        await git_ops.run_git([*g, "commit", "-am", "later"], cwd=work)
        await git_ops.run_git(["push", "origin", "feature:refs/pull/7/head"], cwd=work)
        return await run(*a, **kw)

    engine.runner.review_diff = push_meanwhile
    await engine.handle_github(_event())
    review = engine.github.posted_reviews[0]
    job = await engine.store.get("pr:org/demo#7")
    assert review["event"] == "COMMENT" and review["commit_id"] == job.review_sha
    assert job.pr_review.approval_id is None


async def test_low_findings_approve_and_a_medium_one_comments(tmp_path):
    engine, _ = await _engine(tmp_path)
    await _open_pr(tmp_path)
    engine.runner.review_outputs = [LOW, MEDIUM]
    await engine.handle_github(_event())
    await engine.handle_github(_event(kind="pull_request.synchronize"))
    low, medium = engine.github.posted_reviews
    assert low["event"] == "APPROVE" and "| consistency | low | feature.py:1 | a helper exists |" in low["body"]
    assert medium["event"] == "COMMENT" and "an edge case" in medium["body"]


async def test_a_failed_reviewer_run_posts_no_review_and_asks_a_person(tmp_path):
    engine, _ = await _engine(tmp_path)
    _rules(engine)
    await _open_pr(tmp_path)
    engine.runner.review_outputs = [""]                      # the run returned nothing
    await engine.handle_github(_event())
    assert engine.github.posted_reviews == []                # never a "no findings" review
    job = await engine.store.get("pr:org/demo#7")
    assert job.phase.value == "error" and job.review_verdict is None
    assert job.not_reviewed == "the reviewer returned no output"
    out = {o["job_id"]: o for o in await engine.events.outcomes()}
    assert out["pr:org/demo#7"]["outcome"] == "failed"
    assert _asked(engine) == [["bob"]]                       # the author alice is skipped
    [note] = _notes(engine)
    assert "the automatic review failed (the reviewer returned no output)" in note and "`bob`" in note

    # A reviewer requested already: nobody else is added; an answer without a
    # valid verdict is no review either.
    engine.github.prs = {7: {"title": "t", "body": "", "headRefName": "feature", "baseRefName": "test",
                             "isDraft": False, "author": {"login": "alice"}, "url": "u",
                             "reviewRequests": [{"login": "dave"}]}}
    engine.runner.review_outputs = ["looks fine to me"]
    await engine.handle_github(_event(kind="pull_request.synchronize"))
    job = await engine.store.get("pr:org/demo#7")
    assert job.not_reviewed == "the reviewer's answer had no valid verdict"
    assert _asked(engine) == [["bob"]] and engine.github.posted_reviews == []


async def test_bot_and_draft_prs_and_other_events_are_skipped(tmp_path):
    engine, _ = await _engine(tmp_path)
    await _open_pr(tmp_path)
    await engine.handle_github(_event(origin="agent"))
    await engine.handle_github(_event(draft=True))
    await engine.handle_github(_event(kind="pull_request.closed"))
    assert engine.runner.review_calls == []


async def test_every_push_is_reviewed_again_with_the_previous_findings(tmp_path):
    engine, _ = await _engine(tmp_path)
    await _open_pr(tmp_path)
    engine.runner.review_outputs = [MEDIUM]
    await engine.handle_github(_event())
    await engine.handle_github(_event(kind="pull_request.synchronize"))
    first, second = engine.runner.review_calls
    assert first["previous"] is None
    assert second["previous"] == "correctness | medium | feature.py:1 | an edge case"


async def test_only_listed_bases_are_reviewed_and_sync_prs_never(tmp_path):
    engine, _ = await _engine(tmp_path)
    _rules(engine, bases=["main"])
    await _open_pr(tmp_path)
    await engine.handle_github(_event())                     # into test: not a listed base
    _rules(engine, bases=["test"])
    await engine.handle_github(_event(head="main"))          # main -> test: a sync PR
    engine.github.prs = {7: {"title": "t", "body": "", "headRefName": "staging", "baseRefName": "test",
                             "isDraft": False, "author": {"login": "alice"}, "url": "u"}}
    await engine.handle_github(_event())                     # the PR's own refs decide too
    assert engine.runner.review_calls == [] and engine.github.posted_reviews == []
    assert _notes(engine) == [] and _asked(engine) == []


async def test_the_size_gate_counts_like_the_limits_and_runs_no_agent(tmp_path):
    engine, _ = await _engine(tmp_path)
    _rules(engine, max_lines=10)
    engine.policy.limits.size_ignore = ["**/*.md"]
    await _open_pr(tmp_path)
    engine.github.pr_file_map = {7: [("README.md", 500), ("feature.py", 5)]}
    await engine.handle_github(_event())                     # the documentation is not counted
    assert len(engine.runner.review_calls) == 1

    engine.github.pr_file_map = {7: [("feature.py", 11)]}
    await engine.handle_github(_event(kind="pull_request.synchronize"))
    assert len(engine.runner.review_calls) == 1              # no agent run
    assert _asked(engine) == [["bob"]]
    assert "11 changed lines (limit 10)" in _notes(engine)[0]
    job = await engine.store.get("pr:org/demo#7")
    assert job.phase.value == "done" and job.review_verdict is None
    out = [o["outcome"] for o in await engine.events.outcomes()]
    assert out[-1] == "human_review"


async def test_the_size_gate_asks_only_while_nobody_is_on_the_pr(tmp_path):
    engine, _ = await _engine(tmp_path)
    _rules(engine, max_lines=10)
    await _open_pr(tmp_path)
    engine.github.pr_file_map = {7: [("feature.py", 11)]}
    engine.github.pr_reviews[7] = [{"id": 1, "state": "COMMENTED", "user": {"login": "erin", "type": "User"}}]
    await engine.handle_github(_event())                     # a person reviewed already
    assert _asked(engine) == [] and "A person has reviewed it already." in _notes(engine)[0]


async def test_an_important_path_goes_to_the_reviewers(tmp_path):
    engine, _ = await _engine(tmp_path)
    _rules(engine, important=[".github/**"], repo={"important": ["src/auth/**"]})
    await _open_pr(tmp_path)
    engine.github.pr_file_map = {7: ["src/auth/login.py", "src/app.py"]}
    await engine.handle_github(_event())
    assert engine.runner.review_calls == [] and engine.github.posted_reviews == []
    assert _asked(engine) == [["bob"]]
    assert "important files (`src/auth/login.py`)" in _notes(engine)[0]
    assert "`src/app.py`" not in _notes(engine)[0]

    engine.github.pr_file_map = {7: [".github/workflows/ci.yml"]}       # the common globs too
    await engine.handle_github(_event(kind="pull_request.synchronize"))
    assert engine.runner.review_calls == []
    assert len(_notes(engine)) == 1                          # the same reason: no second note


async def test_the_reviewers_are_taken_in_order_without_the_author(tmp_path):
    engine, _ = await _engine(tmp_path)
    _rules(engine, reviewers=["bob", "carol"], important=["**"])
    await _open_pr(tmp_path)
    engine.github.pr_file_map = {7: ["feature.py"]}
    await engine.handle_github(_event())
    assert _asked(engine) == [["bob"]]                       # the first one, alone

    engine2, _ = await _engine(tmp_path / "b")
    _rules(engine2, reviewers=["alice"], important=["**"])   # only the author
    engine2.github.pr_file_map = {7: ["feature.py"]}
    await engine2.handle_github(_event())
    assert _asked(engine2) == []
    assert "No eligible reviewer is configured for this repository." in _notes(engine2)[0]


async def test_the_security_score_decides_with_the_threshold(tmp_path):
    def scored(n):
        return f"<verdict>OK</verdict>\n<security>{n} | it reads a token</security>"

    engine, _ = await _engine(tmp_path)
    _rules(engine, security_threshold=8)
    await _open_pr(tmp_path)
    engine.runner.review_outputs = [scored(7), scored(8), scored(9), "<verdict>OK</verdict>",
                                    "<verdict>OK</verdict><security>eleven</security>"]
    for _ in range(5):
        await engine.handle_github(_event(kind="pull_request.synchronize"))
    events = [r["event"] for r in engine.github.posted_reviews]
    assert events == ["APPROVE", "COMMENT", "COMMENT", "COMMENT", "COMMENT"]
    notes = _notes(engine)
    assert "security risk 8/10 (threshold 8): it reads a token" in notes[0]
    assert "the review gave no security score" in notes[1] and len(notes) == 2   # same reason, once
    job = await engine.store.get("pr:org/demo#7")
    assert job.pr_review.security is None

    engine2, _ = await _engine(tmp_path / "b")                # threshold off: no score needed
    await _open_pr(tmp_path / "b")
    await engine2.handle_github(_event())
    assert [r["event"] for r in engine2.github.posted_reviews] == ["APPROVE"]


async def test_an_earlier_approval_is_withdrawn_when_a_push_is_not_approvable(tmp_path):
    engine, _ = await _engine(tmp_path)
    _rules(engine, important=["src/auth/**"])
    await _open_pr(tmp_path)
    engine.runner.review_outputs = ["<verdict>OK</verdict>", MEDIUM, "<verdict>OK</verdict>"]
    await engine.handle_github(_event())
    first = engine.github.posted_reviews[0]["id"]
    await engine.handle_github(_event(kind="pull_request.synchronize"))
    assert [d["id"] for d in engine.github.dismissed] == [first]
    assert "approval withdrawn" in engine.github.dismissed[0]["message"]
    assert (await engine.store.get("pr:org/demo#7")).pr_review.approval_id is None

    # Approved again; GitHub dismissed it on the next push itself: nothing to dismiss.
    await engine.handle_github(_event(kind="pull_request.synchronize"))
    again = engine.github.posted_reviews[-1]["id"]
    engine.github.pr_reviews[7][-1]["state"] = "DISMISSED"
    engine.github.pr_file_map = {7: ["src/auth/x.py"]}       # a gated push
    await engine.handle_github(_event(kind="pull_request.synchronize"))
    assert [d["id"] for d in engine.github.dismissed] == [first] and again != first
    assert (await engine.store.get("pr:org/demo#7")).pr_review.approval_id is None


async def test_unregistered_repo_is_skipped(tmp_path):
    engine, _ = await _engine(tmp_path)
    ev = _event()
    ev.repo = "other/repo"
    await engine.handle_github(ev)
    assert engine.runner.review_calls == []


async def test_linked_issue_gets_high_findings(tmp_path):
    engine, state = await _engine(tmp_path)
    await _open_pr(tmp_path)
    engine.github.prs = {7: {
        "title": "PROJ-5: add eval", "body": "", "headRefName": "feature",
        "baseRefName": "test", "isDraft": False, "author": {"login": "alice"},
        "url": "https://github.com/org/demo/pull/7",
    }}
    state["issues"] = {"PROJ-5": IssueContext(
        id="proj5", identifier="PROJ-5", title="t", description="AC-1 must not eval",
    )}
    engine.runner.review_outputs = [FIX]
    await engine.handle_github(_event())
    assert any("High-severity findings" in c and "eval" in c for c in state["comments"])
    issue_block = engine.runner.review_calls[0]
    assert issue_block["diff"]


async def test_review_off_for_the_repo(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.registry.repos[0].review = False
    await _open_pr(tmp_path)
    await engine.handle_github(_event())
    assert engine.runner.review_calls == []
