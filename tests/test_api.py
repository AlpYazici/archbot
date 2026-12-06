
import asyncio
import json

from fastapi.testclient import TestClient

from archbot import git_ops
from archbot.api import repos as api_repos
from archbot.config import Settings
from archbot.eventstore import EventStore
from archbot.models import Job, Phase
from archbot.projects import Projects
from archbot.repos import RepoRegistry
from archbot.server import create_app
from archbot.store import JobStore


class FakeEngine:
    def __init__(self, store, registry):
        self.store = store
        self.registry = registry
        self.events = EventStore(":memory:")

    async def recover_stuck(self):
        pass

    def start(self, submit):
        pass

    def kick(self):
        pass

    def close(self):
        pass

    async def handle(self, event):
        pass


def _app(tmp_path):
    settings = Settings(
        repo_clones_root=str(tmp_path / "projects"),
        db_path=str(tmp_path / "s.db"),
    )
    (tmp_path / "projects").mkdir()
    engine = FakeEngine(JobStore(str(tmp_path / "s.db")), RepoRegistry([]))
    engine.projects = Projects.open(settings)
    return create_app(settings, engine=engine)


def test_status(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        r = c.get("/api/status")
        assert r.status_code == 200
        body = r.json()
        assert body["dry_run"] is True and body["repos"] == 0 and body["jobs"] == 0
        assert body["runtime"] == "claude"
        assert body["assistant_models"] == ["fable", "opus", "sonnet"]


def test_repo_crud_without_clone(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        c.headers["Content-Type"] = "application/json"   # as the dashboard sends
        assert c.get("/api/repos").json() == []
        r = c.post("/api/repos", json={
            "key": "demo", "remote": "https://github.com/acme-org/demo.git",
            "base_branch": "test", "teams": ["ACME"], "clone": False,
        })
        assert r.status_code == 200
        assert r.json()["key"] == "demo" and r.json()["cloned"] is False

        repos = c.get("/api/repos").json()
        assert len(repos) == 1 and repos[0]["base_branch"] == "test"

        r = c.patch("/api/repos/demo", json={"base_branch": "main"})
        assert r.status_code == 200 and r.json()["base_branch"] == "main"

        r = c.delete("/api/repos/demo")
        assert r.status_code == 200
        assert c.get("/api/repos").json() == []


def test_repo_verify_roundtrip(tmp_path):
    # The dashboard can read and update a repo's verify commands.
    with TestClient(_app(tmp_path)) as c:
        r = c.post("/api/repos", json={
            "key": "demo", "remote": "https://github.com/acme-org/demo.git",
            "clone": False, "verify": ["npm test"],
        })
        assert r.status_code == 200 and r.json()["verify"] == ["npm test"]

        r = c.patch("/api/repos/demo", json={"verify": ["npm run lint", "npm test"]})
        assert r.status_code == 200 and r.json()["verify"] == ["npm run lint", "npm test"]
        # Untouched by an unrelated patch.
        r = c.patch("/api/repos/demo", json={"base_branch": "main"})
        assert r.json()["verify"] == ["npm run lint", "npm test"]


def test_repo_remote_patch_moves_the_clone_origin(tmp_path):
    # A repository moved to another owner: the registry and the existing
    # clone's origin (what fetch and push use) both follow.
    import subprocess

    with TestClient(_app(tmp_path)) as c:
        c.post("/api/repos", json={
            "key": "demo", "remote": "https://github.com/acme-org/demo.git", "clone": False,
        })
        clone = tmp_path / "projects" / "demo"
        subprocess.run(["git", "init", "-q", str(clone)], check=True)
        subprocess.run(["git", "-C", str(clone), "remote", "add", "origin",
                        "https://github.com/acme-org/demo.git"], check=True)

        assert c.patch("/api/repos/demo", json={"remote": "file:///etc"}).status_code == 400
        r = c.patch("/api/repos/demo", json={"remote": "https://github.com/new-org/demo.git"})
        assert r.status_code == 200 and r.json()["remote"] == "https://github.com/new-org/demo.git"
        origin = subprocess.run(["git", "-C", str(clone), "remote", "get-url", "origin"],
                                capture_output=True, text=True, check=True).stdout.strip()
        assert origin == "https://github.com/new-org/demo.git"


def test_repo_key_path_traversal_blocked(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        r = c.post("/api/repos", json={
            "key": "../evil", "remote": "https://github.com/acme-org/x", "clone": False,
        })
        assert r.status_code == 400


def test_add_repo_writes_confined_local_path(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        c.post("/api/repos", json={
            "key": "demo", "remote": "https://github.com/acme-org/demo", "clone": False,
        })
        repo = c.get("/api/repos").json()[0]
        assert repo["local_path"] == str((tmp_path / "projects" / "demo").resolve())


def test_malicious_remote_rejected(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        for bad in ["ext::sh -c id", "file:///etc/x", "--upload-pack=x",
                    "https://evil.com/x", "git@gitlab.com:x", "https://github.com.evil/x"]:
            r = c.post("/api/repos", json={"key": "k", "remote": bad, "clone": False})
            assert r.status_code == 400, f"should reject {bad!r}"
        r = c.post("/api/repos", json={
            "key": "ok", "remote": "https://github.com/acme-org/x", "clone": False,
        })
        assert r.status_code == 200


_CLIENT = {"X-Archbot-Client": "test"}   # a POST without a JSON body


def _registered(c) -> None:
    c.post("/api/repos", json={"key": "demo", "remote": "https://github.com/acme-org/demo.git",
                               "clone": False})


def test_clone_and_branches_run_through_the_shared_git_runner(tmp_path, monkeypatch):
    calls, answer = [], [(0, "aaa\trefs/heads/main\nbbb\trefs/heads/feat/x", "")]

    async def run_git(args, cwd, check=True, timeout=None, owner=None, errors="strict"):
        calls.append((args, check, timeout, owner))
        if isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0]

    monkeypatch.setattr(git_ops, "run_git", run_git)
    local = str((tmp_path / "projects" / "demo").resolve())
    with TestClient(_app(tmp_path)) as c:
        _registered(c)
        assert c.get("/api/repos/demo/branches").json() == ["main", "feat/x"]
        assert c.post("/api/repos/demo/clone", headers=_CLIENT).json() == {"ok": True, "cloned": "demo"}
        remote = "https://github.com/acme-org/demo.git"
        assert calls == [(["ls-remote", "--heads", remote], False, 30, "acme-org"),
                         (["clone", remote, local], False, 1800, "acme-org")]
        answer[0] = (128, "", "fatal: repository not found")
        r = c.post("/api/repos/demo/clone", headers=_CLIENT)
        assert r.status_code == 400 and r.json()["detail"] == "clone failed: fatal: repository not found"
        assert c.get("/api/repos/demo/branches").status_code == 400
        answer[0] = git_ops.GitTimeout("git clone timed out")
        r = c.post("/api/repos/demo/clone", headers=_CLIENT)
        assert r.status_code == 400 and "timed out" in r.json()["detail"]


def test_github_discovery_runs_gh_with_the_owners_credentials(tmp_path, monkeypatch):
    calls = []

    async def gh_run(args, cwd, check=True, slug=None):
        calls.append((args[1:3], check, slug))
        if args[1] == "repo":
            return 0, json.dumps([{"name": "web", "url": "https://github.com/acme-org/web",
                                   "sshUrl": "git@github.com:acme-org/web.git",
                                   "defaultBranchRef": {"name": "main"}}]), ""
        return 0, "main\ndev\n", ""

    monkeypatch.setattr(api_repos, "gh_run", gh_run)
    monkeypatch.setenv("ARCHBOT_GITHUB_ORG", "acme-org")
    with TestClient(_app(tmp_path)) as c:
        found = c.get("/api/github/repos").json()
        assert [r["name"] for r in found] == ["web"]
        assert c.get("/api/github/repos/web/branches").json() == ["main", "dev"]
        assert c.get("/api/github/repos/web/branches", params={"owner": "other"}).status_code == 400
    assert calls == [(["repo", "list"], False, "acme-org"), (["api", "repos/acme-org/web/branches"],
                                                             False, "acme-org/web")]


def test_api_refused_on_non_loopback_without_token(tmp_path):
    settings = Settings(
        host="0.0.0.0",
        repo_clones_root=str(tmp_path / "p"),
        db_path=str(tmp_path / "s.db"),
    )
    (tmp_path / "p").mkdir()
    engine = FakeEngine(JobStore(str(tmp_path / "s.db")), RepoRegistry([]))
    engine.projects = Projects.open(settings)
    with TestClient(create_app(settings, engine=engine)) as c:
        assert c.get("/api/status").status_code == 403


def _seed(tmp_path, *jobs):
    store = JobStore(str(tmp_path / "s.db"))
    for job in jobs:
        asyncio.run(store.save(job))
    store.close()


def test_repo_jobs_and_stats(tmp_path):
    _seed(tmp_path,
          Job(id="i1", issue_id="i1", issue_identifier="ACME-1", repo_key="demo",
              phase=Phase.PR_OPEN, pr_url="https://x/pull/1", changed_files=["a.py", "b.py"]),
          Job(id="i2:other", issue_id="i2", issue_identifier="ACME-2", repo_key="other",
              phase=Phase.DONE))

    with TestClient(_app(tmp_path)) as c:
        c.post("/api/repos", json={
            "key": "demo", "remote": "https://github.com/acme-org/demo", "clone": False,
        })
        r = c.get("/api/repos/demo/jobs").json()
        assert r["stats"]["total"] == 1 and r["stats"]["prs_opened"] == 1
        assert r["stats"]["files_changed"] == 2
        assert r["jobs"][0]["issue_identifier"] == "ACME-1"
        assert c.get("/api/repos/nope/jobs").status_code == 404


def test_jobs_list_and_delete(tmp_path):
    _seed(tmp_path, Job(id="i1", issue_id="i1", issue_identifier="ACME-1", phase=Phase.PLANNING))

    with TestClient(_app(tmp_path)) as c:
        c.headers["Content-Type"] = "application/json"   # as the dashboard sends
        jobs = c.get("/api/jobs").json()
        assert len(jobs) == 1 and jobs[0]["phase"] == "planning"
        assert c.get("/api/jobs/i1").status_code == 200
        assert c.delete("/api/jobs/i1").status_code == 200
        assert c.get("/api/jobs").json() == []


def test_a_job_id_with_a_slash_reaches_every_job_route(tmp_path):
    # A PR review's job id is pr:<owner>/<repo>#<n>: the dashboard could
    # neither open nor delete one (the slash ended the route).
    from urllib.parse import quote
    _seed(tmp_path, Job(id="pr:o/r#5", issue_id="pr:o/r#5", issue_identifier="o/r#5", phase=Phase.DONE),
          Job(id="i1", issue_id="i1", issue_identifier="ACME-1", phase=Phase.DONE))
    jid = quote("pr:o/r#5", safe="")
    with TestClient(_app(tmp_path)) as c:
        c.headers["Content-Type"] = "application/json"   # as the dashboard sends
        assert c.get(f"/api/jobs/{jid}").json()["id"] == "pr:o/r#5"
        assert c.get(f"/api/jobs/{jid}/issue").status_code == 404      # no tracker issue
        assert c.get("/api/jobs/i1").json()["id"] == "i1"
        assert c.delete(f"/api/jobs/{jid}").status_code == 200
        assert [j["id"] for j in c.get("/api/jobs").json()] == ["i1"]


def test_loop_job_has_no_tracker_issue(tmp_path):
    _seed(tmp_path, Job(id="insight:map-x", issue_id="insight:map-x", issue_identifier="map-x", phase=Phase.DONE),
          Job(id="i1", issue_id="i1", issue_identifier="ACME-1", phase=Phase.PLANNING))

    with TestClient(_app(tmp_path)) as c:
        flags = {j["id"]: j["has_issue"] for j in c.get("/api/jobs").json()}
        assert flags == {"insight:map-x": False, "i1": True}
        r = c.get("/api/jobs/insight:map-x/issue")
        assert r.status_code == 404 and "no tracker issue" in r.json()["detail"]


def test_job_issue_carries_parent_siblings_and_analysis_links(tmp_path):
    from archbot.models import IssueContext
    from archbot.simulation import RecordingTracker

    _seed(tmp_path, Job(id="s1", issue_id="s1", issue_identifier="ACME-2", phase=Phase.PR_OPEN))
    sub = IssueContext(id="s1", identifier="ACME-2", title="Sub", url="https://j/ACME-2",
                       parent={"id": "p1", "identifier": "ACME-1", "title": "Parent", "url": "https://j/ACME-1"})
    sibling = {"id": "s2", "identifier": "ACME-3", "title": "Other part", "url": "https://j/ACME-3", "state": "Done"}
    parent = IssueContext(id="p1", identifier="ACME-1", title="Parent",
                          business_analysis_url="https://wiki/ba", technical_analysis_url="https://wiki/ta-parent",
                          sub_issues=[{"id": "s1", "identifier": "ACME-2"}, sibling])
    state = {"issue": sub, "issues": {"p1": parent}}
    app = _app(tmp_path)
    with TestClient(app) as c:
        app.state.engine.tracker_factory = lambda: RecordingTracker(state)
        r = c.get("/api/jobs/s1/issue").json()
        assert r["parent"]["identifier"] == "ACME-1" and r["siblings"] == [sibling]
        assert (r["business_analysis_url"], r["technical_analysis_url"]) == ("https://wiki/ba", "https://wiki/ta-parent")
        # Asked again within a minute (the job unchanged): the tracker is not read again.
        sub.technical_analysis_url = "https://wiki/ta-own"
        assert c.get("/api/jobs/s1/issue").json()["technical_analysis_url"] == "https://wiki/ta-parent"
        # The sub-task's own technical analysis wins over the parent's.
        from archbot.api import jobs
        jobs._external.clear()
        assert c.get("/api/jobs/s1/issue").json()["technical_analysis_url"] == "https://wiki/ta-own"


def test_repo_map_job_counts_among_the_repos_jobs(tmp_path):
    from archbot import analyst_run
    _seed(tmp_path, analyst_run.loop_job("map-demo-20260101", "Repository map · demo", "demo"))

    with TestClient(_app(tmp_path)) as c:
        c.post("/api/repos", json={
            "key": "demo", "remote": "https://github.com/acme-org/demo", "clone": False,
        })
        r = c.get("/api/repos/demo/jobs").json()
        assert r["stats"]["total"] == 1 and r["jobs"][0]["has_issue"] is False
