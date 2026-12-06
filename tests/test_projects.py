"""A project's configuration in the database (projects.py, harness.py): the
seed from the profile directory, live edits of profile.toml / policy.toml
without a restart, invalid configuration rejected, export → import
identical, an import registering only the missing repos, revisions of
another project refused, and the API / `archbot project` commands."""

import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from archbot import cli, client
from archbot.config import RepoConfig, Settings
from archbot.harness import HarnessError, read_dir, write_dir
from archbot.profile import DEFAULT_PROFILE_DIR
from archbot.project_scope import ProjectScopeError
from archbot.projects import Projects
from archbot.repos import RepoRegistry, parse_pool, pool_toml
from archbot.simulation import build_engine

ACME = Path(__file__).resolve().parents[1] / "examples" / "acme" / "projects" / "acme"
CONFIG = ["analysis-format.toml", "policy.toml", "profile.toml"]


def _copy(tmp_path, src=DEFAULT_PROFILE_DIR) -> Path:
    prof = tmp_path / "prof"
    shutil.copytree(src, prof)
    return prof


def test_seed_holds_the_config_and_the_database_wins_after_it(tmp_path):
    prof = _copy(tmp_path)
    p = Projects.open(Settings(profile_dir=str(prof), db_path=str(tmp_path / "a.db")))
    assert p.keys() == ["default"]
    first = p.current().active()
    assert first.rev == 1 and set(CONFIG) <= set(first.files)
    assert p.profile.language == "English" and p.policy.limits.max_diff_lines == 400
    # A restart reads the database: an edit on disk is not seen.
    toml = prof / "profile.toml"
    toml.write_text(toml.read_text().replace('language = "English"', 'language = "German"'))
    again = Projects.open(Settings(profile_dir=str(prof), db_path=str(tmp_path / "a.db")))
    assert again.profile.language == "English" and again.current().active().rev == 1


async def test_profile_and_policy_edits_apply_without_a_restart(tmp_path):
    engine, _ = await build_engine(tmp_path)
    assert engine.profile.language == "English" and not engine._approve_re.search("ship it")
    other = Projects(engine.settings.db_path, DEFAULT_PROFILE_DIR).current()   # the API, the CLI
    toml = other.active().files["profile.toml"]
    other.write("profile.toml", toml.replace('language = "English"', 'language = "German"')
                .replace('approval_words = ["go",', 'approval_words = ["ship", "go",'),
                author="t", reason="German replies")
    other.write("policy.toml", "[limits]\nmax_diff_lines = 7\n", author="t", reason="small diffs")
    assert engine.profile.language == "German" and engine._approve_re.search("ship it")
    assert engine.policy.limits.max_diff_lines == 7
    assert engine.projects.policy.flow.technical_analysis == "off"
    assert engine.projects.current().active().rev == 4        # rev 2: the instance's seed
    engine.close()


@pytest.mark.parametrize("path, change, match", [
    ("profile.toml", lambda t: t.replace('approval_words = ["go",', 'approval_words = [] #'),
     "approval_words"),
    ("profile.toml", lambda t: t + "\n[tracker\n", "profile.toml"),
    ("profile.toml", lambda t: t.replace('name = "default"', 'name = ""'), "name"),
    ("profile.toml", lambda t: t.replace('template = "pr-template.md"', 'template = "pr.md"'),
     "pr-template.md: not a harness file"),
    ("policy.toml", lambda t: t + "\n[limits\n", "policy.toml"),
    ("policy.toml", lambda t: t.replace("max_diff_lines = 400", 'max_diff_lines = "x"'),
     "limits.max_diff_lines"),
    ("analysis-format.toml", lambda t: t.replace("space_key", "space"), "AnalysisFormat"),
])
def test_invalid_configuration_is_rejected(tmp_path, path, change, match):
    h = Projects(str(tmp_path / "a.db"), DEFAULT_PROFILE_DIR).current()
    with pytest.raises(HarnessError, match=match):
        h.write(path, change(h.active().files[path]), author="t", reason="r")
    with pytest.raises(HarnessError, match="profile.toml is required"):
        h.delete("profile.toml", author="t", reason="r")
    assert h.active().rev == 1


def test_export_then_import_is_identical(tmp_path):
    db = str(tmp_path / "a.db")
    projects = Projects(db, ACME)
    RepoRegistry([]).upsert(RepoConfig(key="web", remote="https://example.com/web.git",
                                       local_path="/custom/web", base_branch="test", pr_base="main",
                                       verify=['npm test -- --grep "a \\"b\\""'], review=True,
                                       related=["api"]), Settings(db_path=db))
    rev, files = projects.export("acme")
    out = tmp_path / "out"
    write_dir(out, files)
    (out / "pool.toml").write_text(pool_toml(RepoRegistry.load(Settings(db_path=db)).repos))
    assert (out / "profile.toml").is_file() and (out / "harness" / "rules" / "migrations.md").is_file()
    assert read_dir(out) == files
    (web,) = parse_pool((out / "pool.toml").read_text(), tmp_path / "pool")
    assert web.model_dump(exclude={"local_path"}) == RepoRegistry.load(
        Settings(db_path=db)).get("web").model_dump(exclude={"local_path"})
    assert projects.import_files("acme", read_dir(out), [web], "t", "same") == (None, [])
    assert projects.get("acme").active().rev == rev
    with pytest.raises(HarnessError, match="not empty"):
        write_dir(out, files)


def test_a_repo_is_not_reviewed_until_turned_on():
    assert RepoConfig(key="r", remote="x", local_path="/x").review is False
    (r,) = parse_pool('[[repo]]\nkey = "r"\nremote = "x"\n', "/pool")
    assert r.review is False and "review" not in pool_toml([r])


def test_import_registers_missing_repos_only(tmp_path):
    db = str(tmp_path / "a.db")
    projects = Projects(db, DEFAULT_PROFILE_DIR)
    RepoRegistry([]).upsert(RepoConfig(key="kept", remote="r", local_path="/custom",
                                       base_branch="release"), Settings(db_path=db))
    pool = parse_pool('[[repo]]\nkey = "kept"\nremote = "r"\n'
                      '[[repo]]\nkey = "new"\nremote = "n"\nverify = ["true"]\n', tmp_path / "pool")
    files = {**projects.export("default")[1], "guidance.md": "Be brief.\n"}
    assert projects.import_files("default", files, pool, "alice", "brief") == (3, ["new"])
    repos = {r.key: r for r in RepoRegistry.load(Settings(db_path=db)).repos}
    assert (repos["kept"].base_branch, repos["kept"].local_path) == ("release", "/custom")
    assert repos["new"].verify == ["true"] and repos["new"].local_path == str(tmp_path / "pool" / "new")
    assert projects.import_files("default", files, pool, "alice", "again") == (None, [])
    with pytest.raises(KeyError):
        projects.import_files("other", files, [], "alice", "x")
    with pytest.raises(ValueError, match="remote"):
        parse_pool('[[repo]]\nkey = "x"\n', tmp_path)


def test_another_projects_revisions_are_refused(tmp_path):
    db = str(tmp_path / "a.db")
    projects = Projects(db, DEFAULT_PROFILE_DIR)
    h = projects.current()
    conn = sqlite3.connect(db)
    other = conn.execute("INSERT INTO harness_revisions (ts, author, reason, files, project) "
                         "VALUES ('t', 'x', 'r', ?, 'other')", (json.dumps(h.files(1)),)).lastrowid
    conn.commit()
    conn.close()
    for call in (lambda: h.diff(1, other), lambda: h.files(other),
                 lambda: h.rollback(other, author="t", reason="r"), lambda: projects.get("nope")):
        with pytest.raises(KeyError):
            call()
    assert [r["rev"] for r in h.history()] == [1] and h.active().rev == 1
    assert projects.keys() == ["default", "other"]
    with pytest.raises(ProjectScopeError, match="`project` is required"):
        projects.current()


# ---------------- API and CLI ----------------

@pytest.fixture
def api(tmp_path, monkeypatch):
    from test_cli_client import TOKEN, _bridge
    from test_harness import _app

    _, app = _app(tmp_path)
    monkeypatch.setenv("ARCHBOT_API_TOKEN", TOKEN)
    monkeypatch.setattr(client, "project", None)
    real = client.Client
    with TestClient(app) as tc:
        monkeypatch.setattr(client, "Client", lambda: real(transport=_bridge(tc)))
        yield tc


def _cli(*args):
    return CliRunner().invoke(cli.app, list(args))


def test_project_api(api):
    assert api.get("/api/projects").json() == [{"key": "acme", "name": "acme", "rev": 1}]
    doc = api.get("/api/projects/acme/files").json()
    assert doc["rev"] == 1 and "profile.toml" in doc["files"] and doc["pool"] == ""
    assert api.get("/api/projects/nope/files").status_code == 404
    url = "/api/factory/harness/file"
    assert api.get(url, params={"path": "policy.toml"}).json()["rev"] == 1
    assert api.get(url, params={"path": "guidance.md"}).status_code == 404     # harness/ needed
    assert api.get("/api/factory/harness", params={"project": "nope"}).status_code == 404
    bad = api.put(url, json={"path": "policy.toml", "content": "[limits]\nmax_diff_lines = []\n",
                             "reason": "r"})
    assert bad.status_code == 400 and "policy.toml" in bad.json()["detail"]
    put = api.put("/api/projects/acme/files", json={
        "files": doc["files"], "reason": "r",
        "pool": '[[repo]]\nkey = "web"\nremote = "https://example.com/web.git"\n'})
    assert put.json() == {"rev": 1, "changed": False, "registered": ["web"]}
    assert [r["key"] for r in api.get("/api/repos").json()] == ["web"]
    assert api.put("/api/projects/acme/files", json={**doc, "pool": "[[repo]\n", "reason": "r"}
                   ).status_code == 400


def test_project_commands(api, tmp_path):
    r = _cli("project", "ls")
    assert r.exit_code == 0 and r.stdout.split("\n")[1].split() == ["acme", "acme", "1"]
    out = tmp_path / "out"
    r = _cli("project", "export", str(out))
    assert r.exit_code == 0 and r.stdout.startswith("project acme rev 1:"), r.output
    assert (out / "harness" / "guidance.md").is_file() and not (out / "pool.toml").exists()
    assert _cli("project", "export", str(out)).exit_code == 1                  # not empty

    (out / "harness" / "guidance.md").write_text("Be brief.\n")
    (out / "pool.toml").write_text('[[repo]]\nkey = "web"\nremote = "https://example.com/w.git"\n')
    r = _cli("project", "import", str(out), "--reason", "brief")
    assert r.stdout.strip() == "project acme: rev 3; newly registered repos: web", r.output
    r = _cli("project", "import", str(out))
    assert r.stdout.strip() == "project acme: no change (rev 3); newly registered repos: none"
    assert _cli("harness", "show", "profile.toml").stdout.startswith("# Example project profile")
    assert json.loads(_cli("harness", "history", "--json").stdout)[0]["changed"] == ["guidance.md"]

    nope = _cli("--project", "nope", "harness", "ls")
    assert nope.exit_code == 1 and "404 unknown project 'nope'" in nope.stderr
    assert _cli("--project", "nope", "project", "import", str(out)).exit_code == 1
