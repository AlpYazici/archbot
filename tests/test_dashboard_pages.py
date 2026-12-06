"""Dashboard pages backed by GitHub and the profile: the PRs list (live
state through one GraphQL query per owner), the job diff with per-file
patches, the job's questions / runs / events, the queue's wait times and
the agent roles."""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from test_api import FakeEngine as _StoreEngine
from test_github_webhook import FakeEngine as _EventsEngine

from archbot import github as gh_mod
from archbot import limits
from archbot.agent_roles import INSTANCE_ROLES, PROJECT_ROLES
from archbot.config import Settings
from archbot.github import GitHubClient, pr_ref
from archbot.models import DependencyChange, IntegrityFlag, Job, Phase
from archbot.projects import Projects
from archbot.repos import RepoRegistry
from archbot.server import create_app
from archbot.store import JobStore

ACME = str(Path(__file__).resolve().parents[1] / "examples" / "acme" / "projects" / "acme")
INSTANCE = str(Path(__file__).resolve().parents[1] / "examples" / "acme" / "instance")


class FakeGitHub:
    def __init__(self, files=None, states=None, errors=None):
        self.files = files or []
        self.states = states or {}
        self.errors = errors or []
        self.asked: list[str] = []
        self.state_calls = 0

    async def pull(self, slug, number):
        return {"html_url": f"https://github.com/{slug}/pull/{number}", "title": "T",
                "body": "## Summary\n\nDone.", "state": "closed", "merged": True, "draft": False,
                "additions": 7, "deletions": 2, "changed_files": len(self.files)}

    async def pr_files(self, slug, number):
        return self.files

    async def pr_states(self, urls):
        self.asked = list(urls)
        self.state_calls += 1
        return {u: s for u, s in self.states.items() if u in urls}, self.errors


def _client(tmp_path, jobs, github):
    store = JobStore(str(tmp_path / "s.db"))
    for j in jobs:
        asyncio.run(store.save(j))
    engine = _StoreEngine(store, RepoRegistry([]))
    engine.github = github
    settings = Settings(repo_clones_root=str(tmp_path / "projects"), db_path=str(tmp_path / "s.db"))
    engine.projects = Projects.open(settings)
    (tmp_path / "projects").mkdir(exist_ok=True)
    return TestClient(create_app(settings, engine=engine))


def _job(jid, pr_url=None, phase=Phase.PR_OPEN, **kw):
    return Job(id=jid, issue_id=jid.split(":")[0], issue_identifier=kw.pop("key", "ACME-1"),
               repo_key="demo", phase=phase, pr_url=pr_url, **kw)


def test_pr_ref():
    assert pr_ref("https://github.com/org/app/pull/12") == ("org/app", 12)
    assert pr_ref("https://github.com/org/app/issues/12") is None
    assert pr_ref(None) is None


def test_prs_lists_bot_prs_with_live_state(tmp_path):
    a = "https://github.com/org/app/pull/1"
    b = "https://github.com/org/app/pull/2"
    human = "https://github.com/org/app/pull/3"
    state = {"state": "merged", "draft": False, "ci": "success", "review": "approved",
             "additions": 3, "deletions": 1, "changed_files": 1}
    github = FakeGitHub(states={a: state}, errors=["org: rate limited"])
    jobs = [_job("i1:demo", a), _job("i2:demo", b, key="ACME-2"),
            _job("pr:org/app#3", human), _job("i4:demo", None, phase=Phase.PLANNING)]
    with _client(tmp_path, jobs, github) as c:
        body = c.get("/api/prs").json()
    rows = {r["job_id"]: r for r in body["prs"]}
    assert set(rows) == {"i1:demo", "i2:demo"}            # review of a human PR and no-PR job left out
    assert set(github.asked) == {a, b}
    assert rows["i1:demo"]["github"] == state and rows["i1:demo"]["number"] == 1
    assert rows["i2:demo"]["github"] is None and rows["i2:demo"]["issue_identifier"] == "ACME-2"
    assert body["errors"] == ["org: rate limited"]


def test_prs_reuse_githubs_answer_for_a_minute_unless_it_failed(tmp_path):
    from archbot.api import jobs

    jobs._external.clear()
    a = "https://github.com/org/app/pull/7"
    ok = FakeGitHub(states={a: {"state": "open"}}, errors=[])
    with _client(tmp_path / "ok", [_job("i7:demo", a)], ok) as c:
        c.get("/api/prs")
        assert c.get("/api/prs").json()["prs"][0]["github"] == {"state": "open"}
    assert ok.state_calls == 1                          # the second list came from the cache
    failing = FakeGitHub(states={}, errors=["org: rate limited"])
    with _client(tmp_path / "failing", [_job("i8:demo", "https://github.com/org/app/pull/8")], failing) as c:
        c.get("/api/prs")
        c.get("/api/prs")
    assert failing.state_calls == 2                     # never cached


def test_diff_returns_patches_and_truncates_past_the_budget(tmp_path, monkeypatch):
    from archbot.api import jobs

    monkeypatch.setattr(jobs, "_PATCH_BUDGET", 50)
    files = [
        {"filename": "a.py", "status": "modified", "additions": 2, "deletions": 1,
         "patch": "@@ -1,2 +1,3 @@\n x\n-y\n+z\n+w"},
        {"filename": "big.py", "status": "added", "additions": 90, "deletions": 0, "patch": "+" * 80},
        {"filename": "logo.png", "status": "added", "additions": 0, "deletions": 0},
        {"filename": "new.py", "previous_filename": "old.py", "status": "renamed",
         "additions": 0, "deletions": 0, "patch": ""},
    ]
    url = "https://github.com/org/app/pull/5"
    with _client(tmp_path, [_job("i1:demo", url)], FakeGitHub(files=files)) as c:
        body = c.get("/api/jobs/i1:demo/diff").json()
        assert c.get("/api/jobs/nope/diff").status_code == 404
    assert body["state"] == "merged" and body["number"] == 5 and body["body"].startswith("## Summary")
    by = {f["path"]: f for f in body["files"]}
    assert by["a.py"]["patch"].startswith("@@") and not by["a.py"]["truncated"]
    assert by["big.py"]["patch"] is None and by["big.py"]["truncated"]
    assert by["logo.png"]["patch"] is None and not by["logo.png"]["truncated"]
    assert by["new.py"]["previous_path"] == "old.py"
    assert body["truncated"] is True


def test_diff_without_a_pr_is_empty(tmp_path):
    job = _job("i1:demo", None, phase=Phase.IMPLEMENTING, changed_files=["a.py"])
    with _client(tmp_path, [job], FakeGitHub()) as c:
        body = c.get("/api/jobs/i1:demo/diff").json()
    assert body["pr_url"] is None and body["files"] == [] and body["changed_files"] == 1


def test_job_view_carries_the_planner_questions(tmp_path):
    job = _job("i1:demo", None, phase=Phase.AWAITING_APPROVAL, questions=["Which tenant?"])
    with _client(tmp_path, [job], FakeGitHub()) as c:
        assert c.get("/api/jobs/i1:demo").json()["questions"] == ["Which tenant?"]


def test_job_view_carries_the_verification_facts(tmp_path):
    flag = IntegrityFlag(kind="skip", path="tests/test_a.py", detail="`@pytest.mark.skip`")
    jobs = [
        _job("i1:demo", "https://github.com/o/r/pull/1", test_integrity=[flag],
             base_tests_failed="test_old ✗",
             dependency_changes=[DependencyChange(kind="added", path="package.json", name="zod", spec="3")],
             review_refuted=[["x | high | a.py:1 | y", "not reachable"]],
             review_found=3, review_fixed=1, tester_commit="abc123", tester_files=["tests/test_v.py"],
             hidden_tests=["tests/test_h.py"], hidden_tests_failed="pytest ✗"),
        _job("i2:demo", phase=Phase.AWAITING_APPROVAL, key="ACME-2", blocked="AC-2 contradicts the test"),
        _job("i3:demo", phase=Phase.ERROR, key="ACME-3",
             error="stuck: the fix turn changed no file; verification failed (2 attempts): x\n\n```\nboom\n```"),
        _job("i4:demo", phase=Phase.ERROR, key="ACME-4",
             error="implementation failed: stuck: the same tool call failed 3 times: `Bash a; b`"),
        # A stopped job no longer waits on its block; a plain failure is not stuck.
        _job("i5:demo", phase=Phase.ERROR, key="ACME-5", blocked="old", error="planning failed: boom"),
        # The verify output is the agent's: a "stuck: " in it is no signal.
        _job("i6:demo", phase=Phase.ERROR, key="ACME-6",
             error="verification failed (3 attempts): x\n\n```\nFAILED test_q - stuck: queue full\n```"),
    ]
    with _client(tmp_path, jobs, FakeGitHub()) as c:
        v = {j: c.get(f"/api/jobs/{j}:demo").json() for j in ("i1", "i2", "i3", "i4", "i5", "i6")}
    assert v["i6"]["stuck"] is None
    assert v["i1"]["test_integrity"] == [{"kind": "skip", "path": "tests/test_a.py", "detail": "`@pytest.mark.skip`"}]
    assert v["i1"]["base_tests_failed"] == "test_old ✗"
    assert v["i1"]["dependency_changes"] == [
        {"kind": "added", "path": "package.json", "name": "zod", "spec": "3", "old": ""}]
    assert v["i1"]["review_refuted"] == [["x | high | a.py:1 | y", "not reachable"]]
    assert (v["i1"]["review_found"], v["i1"]["review_fixed"]) == (3, 1)
    assert v["i1"]["tester_commit"] == "abc123" and v["i1"]["tester_files"] == ["tests/test_v.py"]
    assert v["i1"]["hidden_tests"] == ["tests/test_h.py"] and v["i1"]["hidden_tests_failed"] == "pytest ✗"
    assert v["i1"]["blocked"] is None and v["i1"]["stuck"] is None
    assert v["i2"]["blocked"] == "AC-2 contradicts the test"
    assert v["i3"]["stuck"] == "the fix turn changed no file"
    assert v["i4"]["stuck"] == "the same tool call failed 3 times: `Bash a; b`"
    assert v["i5"]["blocked"] is None and v["i5"]["stuck"] is None


def test_job_view_carries_why_the_change_is_not_reviewed(tmp_path):
    jobs = [_job("i1:demo", "https://github.com/o/r/pull/1", not_reviewed="token ceiling per job reached (9)"),
            _job("i2:demo", "https://github.com/o/r/pull/2", key="ACME-2", review_verdict="OK")]
    with _client(tmp_path, jobs, FakeGitHub()) as c:
        v = {j: c.get(f"/api/jobs/{j}:demo").json() for j in ("i1", "i2")}
    assert v["i1"]["not_reviewed"] == "token ceiling per job reached (9)" and v["i1"]["review_verdict"] is None
    assert v["i2"]["not_reviewed"] is None


def test_job_view_carries_the_renamed_held_back_tests(tmp_path):
    jobs = [_job("i1:demo", "https://github.com/o/r/pull/1", hidden_tests=["tests/test_h.py"],
                 hidden_renamed={"tests/test_h.py": "tests/test_h_heldback.py"})]
    with _client(tmp_path, jobs, FakeGitHub()) as c:
        v = c.get("/api/jobs/i1:demo").json()
    assert v["hidden_renamed"] == {"tests/test_h.py": "tests/test_h_heldback.py"}


def test_job_view_says_why_the_risk_is_high(tmp_path):
    # The default policy marks `**/migrations/**` high: the change's files
    # name the reason; before there is a change, the paths the plan names.
    jobs = [_job("i1:demo", "https://github.com/o/r/pull/1", project="default", risk_class="high",
                 changed_files=["src/migrations/0001_init.py", "src/app.py"], human_approved=True),
            _job("i2:demo", phase=Phase.AWAITING_APPROVAL, key="ACME-2", project="default",
                 plan_text="1. Add `db/migrations/0002_tenant.py`\n2. Edit `src/app.py`"),
            _job("i3:demo", key="ACME-3", changed_files=["src/migrations/0003.py"])]   # no project
    with _client(tmp_path, jobs, FakeGitHub()) as c:
        v = {j: c.get(f"/api/jobs/{j}:demo").json() for j in ("i1", "i2", "i3")}
        listed = {r["id"]: r for r in c.get("/api/jobs").json()}
    assert v["i1"]["risk_paths"] == ["src/migrations/0001_init.py"] and v["i1"]["human_approved"]
    assert v["i2"]["risk_paths"] == ["db/migrations/0002_tenant.py"]
    assert not v["i2"]["human_approved"]
    assert v["i3"]["risk_paths"] == []
    assert listed["i1:demo"]["risk_paths"] == ["src/migrations/0001_init.py"]


def test_the_job_list_carries_the_last_step_only(tmp_path):
    steps = [{"kind": "tool", "tool": "Edit", "text": f"src/{i}.py", "phase": "implementing"}
             for i in range(30)]
    job = _job("i1:demo", phase=Phase.IMPLEMENTING, steps=steps)
    with _client(tmp_path, [job], FakeGitHub()) as c:
        [listed] = c.get("/api/jobs").json()
        full = c.get("/api/jobs/i1:demo").json()
    assert listed["steps"] == steps[-1:] and full["steps"] == steps


def test_job_events_carry_their_kinds_detail_only(tmp_path):
    eng = _EventsEngine(str(tmp_path / "e.db"))

    async def seed():
        await eng.events.record_event(
            "archbot", "archbot.plan_critic", job_id="j1",
            payload={"verdict": "ok", "gaps": 0, "revised": False, "x": 1})
        await eng.events.record_event("archbot", "archbot.approved", job_id="j1", origin="human",
                                      payload={"origin": "jira", "comment_id": "c-7"})
        await eng.events.record_event("tracker", "tracker.assigned", job_id="j1", payload={"x": 1})
        await eng.events.record_event("archbot", "archbot.pr_opened", job_id="j1",
                                      pr="https://github.com/o/r/pull/3")
    asyncio.run(seed())

    async def paused():
        return False
    eng.paused = paused
    with TestClient(create_app(Settings(), engine=eng)) as c:
        rows = {e["kind"]: e for e in c.get("/api/factory/events", params={"job_id": "j1"}).json()}
    assert rows["archbot.plan_critic"]["detail"] == {"verdict": "ok", "gaps": 0, "revised": False}
    assert rows["archbot.approved"]["detail"] == {"origin": "jira", "comment_id": "c-7"}
    assert rows["tracker.assigned"]["detail"] == {}
    opened = rows["archbot.pr_opened"]
    assert opened["detail"] == {} and opened["pr"].endswith("/3")
    assert all("payload" not in e for e in rows.values())


async def test_pr_states_one_graphql_query_per_owner(monkeypatch):
    calls = []

    async def fake_run(args, cwd, check=True, slug=None):
        query = args[-1]
        calls.append((slug.split("/")[0], query))
        if slug.startswith("down/"):
            return 1, "", "HTTP 401"
        node = {"number": 1, "state": "OPEN", "isDraft": True, "additions": 4, "deletions": 2,
                "changedFiles": 1, "reviewDecision": "CHANGES_REQUESTED",
                "updatedAt": "2026-10-15T10:00:00Z", "mergedAt": None,
                "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]}}
        # p0 resolves, p1 does not exist (partial data with an error).
        return 1, json.dumps({"data": {"p0": {"pullRequest": node}, "p1": None},
                              "errors": [{"message": "not found"}]}), "gh: not found"

    monkeypatch.setattr(gh_mod, "gh_run", fake_run)
    states, errors = await GitHubClient(Settings()).pr_states([
        "https://github.com/org/app/pull/1", "https://github.com/org/lib/pull/9",
        "https://github.com/down/x/pull/2", "not a url",
    ])
    assert [c[0] for c in calls] == ["org", "down"]
    assert 'repository(owner: "org", name: "app") { pullRequest(number: 1)' in calls[0][1]
    assert states == {"https://github.com/org/app/pull/1": {
        "state": "open", "draft": True, "ci": "failure", "review": "changes_requested",
        "additions": 4, "deletions": 2, "changed_files": 1,
        "updated_at": "2026-10-15T10:00:00Z", "merged_at": None, "closed_at": None}}
    assert errors == ["down: HTTP 401"]


async def test_pr_files_paginates(monkeypatch):
    pages = {1: [{"filename": f"f{i}"} for i in range(100)], 2: [{"filename": "last"}]}
    asked = []

    async def fake_api(self, slug, path):
        page = int(path.rsplit("page=", 1)[1])
        asked.append(page)
        return pages[page]

    monkeypatch.setattr(GitHubClient, "_api", fake_api)
    files = await GitHubClient(Settings()).pr_files("org/app", 5)
    assert len(files) == 101 and asked == [1, 2]


def test_runs_carry_role_and_model_and_events_filter_by_job(tmp_path):
    eng = _EventsEngine(str(tmp_path / "e.db"))

    async def seed():
        await eng.events.record_run(phase="planning", ok=True, job_id="j1", account="a2",
                                    model="claude-sonnet-x", context={"role": "planner"})
        await eng.events.record_event("archbot", "archbot.ui_approve", job_id="j1")
        await eng.events.record_event("archbot", "archbot.ui_approve", job_id="j2")
    asyncio.run(seed())

    async def paused():
        return False
    eng.paused = paused
    with TestClient(create_app(Settings(), engine=eng)) as c:
        [run] = c.get("/api/factory/jobs/j1/runs").json()
        events = c.get("/api/factory/events", params={"job_id": "j1"}).json()
    assert (run["role"], run["model"], run["account"]) == ("planner", "claude-sonnet-x", "a2")
    assert "context" not in run
    assert [e["job_id"] for e in events] == ["j1"]


def test_queue_wait_says_why_and_when():
    tz = ZoneInfo("Africa/Nairobi")
    now = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)          # Thursday
    back = datetime(2026, 10, 15, 14, 0, tzinfo=UTC)

    def wait(reason):
        return limits.queue_wait(reason, tz, now, back, "all Claude accounts are at their limit")

    midnight = "2026-10-15T21:00:00+00:00"                            # 00:00 in Nairobi
    assert wait(None) == {"kind": None, "starts_at": None}
    assert wait(limits.PAUSED) == {"kind": "paused", "starts_at": None}
    assert wait(f"{limits.TOKEN_CEILING} (9 ≥ 5).") == {"kind": "token_ceiling", "starts_at": midnight}
    assert wait("all Claude accounts are at their limit.")["starts_at"] == back.isoformat()
    assert wait("agent PRs today: 5 (limit 5 per day).") == {
        "kind": "max_agent_prs_per_day", "starts_at": midnight}
    assert wait("factory reviews this week in demo: 9 (limit 9 per week).") == {
        "kind": "max_reviews_per_week", "starts_at": "2026-10-18T21:00:00+00:00"}   # Monday 00:00
    assert wait("agent PRs open or in progress: 5 (limit 5).") == {
        "kind": "max_pending_agent_prs", "starts_at": None}


def test_agents_follow_the_profile(tmp_path):
    eng = _EventsEngine(str(tmp_path / "e.db"))

    async def paused():
        return False
    eng.paused = paused
    settings = Settings(profile_dir=ACME, instance_dir=INSTANCE, claude_model="opus",
                        db_path=str(tmp_path / "h.db"))
    eng.projects = Projects.open(settings)
    with TestClient(create_app(settings, engine=eng)) as c:
        body = c.get("/api/factory/agents").json()
        own = c.get("/api/factory/agents", params={"project": "instance"}).json()
        assert c.get("/api/factory/agents", params={"project": "nope"}).status_code == 404
    assert (body["rev"], body["default_model"]) == (1, "opus")
    # on the openai runtime a role without a model runs with ARCHBOT_OPENAI_MODEL
    openai = settings.model_copy(update={"agent_runtime": "openai", "openai_model": "gpt-x"})
    with TestClient(create_app(openai, engine=eng)) as c:
        assert c.get("/api/factory/agents").json()["default_model"] == "gpt-x"
    by = {r["role"]: r for r in body["roles"]}
    assert list(by) == list(PROJECT_ROLES)
    assert all(set(r) == {"role", "configured", "model", "escalate_model", "effort", "summary",
                          "memory", "access", "sees", "rules", "skills", "all_rules", "all_skills",
                          "inputs"} for r in body["roles"])

    planner, analyst, reviewer = by["planner"], by["technical_analyst"], by["reviewer"]
    assert (planner["configured"], planner["model"], planner["escalate_model"], planner["effort"]) == (
        True, "sonnet", None, None)
    assert (planner["memory"], planner["access"], by["implementer"]["access"]) == ("new", "read", "write")
    assert analyst["escalate_model"] == "opus" and by["mapper"]["effort"] == "medium"
    # The installation's own roles: the instance's agents.toml, no job inputs.
    assert own["rev"] == 2 and [r["role"] for r in own["roles"]] == list(INSTANCE_ROLES)
    mine = {r["role"]: r for r in own["roles"]}
    assert (mine["assistant"]["configured"], mine["assistant"]["memory"], mine["assistant"]["access"],
            mine["assistant"]["model"], mine["slack"]["model"]) == (True, "thread", "read", "sonnet", "haiku")
    for r in own["roles"]:
        assert (r["rules"], r["skills"], r["inputs"]) == (None, None, [])
    # Rules / skills follow [agents.<role>]: the planner gets no documentation
    # rule, only the reviewer the review skill; no list = every entry.
    assert planner["rules"] == ["migrations", "pull-requests"] and planner["skills"] == []
    assert [r for r in PROJECT_ROLES if "documentation" in (by[r]["rules"] or [])] == [
        "technical_analyst", "implementer", "reviewer"]
    assert [r for r in PROJECT_ROLES if "review" in (by[r]["skills"] or [])] == ["reviewer"]
    assert (reviewer["all_rules"], reviewer["all_skills"], planner["all_rules"]) == (True, False, False)
    # Roles outside a checkout never get rules / skills, nor job inputs.
    for role in ("scanner", "deep_analyst", "insight", "mapper"):
        r = by[role]
        assert (r["rules"], r["skills"], r["all_rules"], r["all_skills"], r["inputs"]) == (
            None, None, False, False, [])

    def inputs(role):
        return {i["kind"]: i for i in by[role]["inputs"]}

    loc = {k: {x["key"]: x["value"] for x in i["location"]} for k, i in inputs("planner").items()}
    assert list(loc) == ["issue", "business_analysis", "technical_analysis", "recent_prs",
                         "past_failures", "system_state"]
    assert loc["issue"]["projects"] == "ACME"
    assert loc["business_analysis"] == {"space": "ENG", "root_page": "10001",
                                        "title": "<KEY> · Business analysis", "field": "customfield_10100"}
    assert loc["technical_analysis"]["field"] == "customfield_10101"
    assert loc["technical_analysis"]["title"] == "<KEY> · Technical analysis"
    assert inputs("planner")["technical_analysis"]["access"] == "read"
    # The technical analyst writes the technical analysis from the business one;
    # the work package's dynamic parts are not compiled for it yet.
    assert {k: i["access"] for k, i in inputs("technical_analyst").items()} == {
        "issue": "read", "business_analysis": "read", "technical_analysis": "write"}
    assert all(set(i) == {"kind", "location", "access"} for i in inputs("reviewer").values())
