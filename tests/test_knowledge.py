"""The knowledge layer: the incremental Confluence copy (new / changed /
moved / deleted pages, macros skipped), repo maps regenerated only when the
default-branch HEAD moves, the rendered folder (INDEX, no stale files), the
read-only /knowledge mount and prompt line for every role, the API, the scheduler step and the profile config."""

import asyncio
import os
import subprocess
from datetime import UTC
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from archbot import cli, knowledge, project_scope
from archbot.agent_roles import INSTANCE_ROLES, PROJECT_ROLES, parse_agents
from archbot.agent_runner import AgentRunner
from archbot.config import Settings
from archbot.confluence_client import ConfluenceError, Page
from archbot.instance import ScheduleConfig, parse_instance
from archbot.models import IssueContext, Phase
from archbot.profile import KnowledgeProfile
from archbot.project_scope import INSTANCE
from archbot.projects import Projects
from archbot.server import create_app
from archbot.simulation import build_engine
from archbot.system_prompts import knowledge_index, knowledge_line
from tests.profile_dirs import load_profile

ROOT = Path(__file__).resolve().parents[1]

GATEWAY = (
    '<ac:structured-macro ac:name="details"><ac:rich-text-body><table><tr><th>Owner</th>'
    "<td>someone</td></tr></table></ac:rich-text-body></ac:structured-macro>"
    "<h2>Flow</h2><p>The gateway calls the ledger.</p>"
    '<ac:structured-macro ac:name="expand"><ac:parameter ac:name="title">How to fill</ac:parameter>'
    "<ac:rich-text-body><p>Write the flow here.</p></ac:rich-text-body></ac:structured-macro>"
    "<table><tr><th>Step</th><th>Service</th></tr><tr><td>1</td><td>ledger</td></tr></table>"
)


class FakeConfluence:
    """Spaces, a page tree and bodies; records every body fetch."""

    def __init__(self):
        self.spaces = {"ACME": {"id": "10", "key": "ACME", "name": "Architecture", "type": "global"},
                       "MINE": {"id": "11", "key": "MINE", "name": "Me", "type": "personal"}}
        self.pages: dict[str, dict] = {}
        self.fetched: list[str] = []
        self.broken: set[str] = set()      # space ids whose listing fails

    def add(self, pid, title, parent=None, version=1, body="<p>text</p>", space="10"):
        self.pages[pid] = {"title": title, "parent": parent, "version": version, "body": body,
                           "space": space}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def space(self, key):
        return self.spaces.get(key)

    def _page(self, pid, body=""):
        p = self.pages[pid]
        return Page(id=pid, title=p["title"], version=p["version"], space_id=p["space"],
                    parent_id=p["parent"], storage=body, url=f"https://wiki.example/pages/{pid}",
                    updated=f"2026-10-0{p['version']}T00:00:00Z")

    async def space_pages(self, space_id):
        if space_id in self.broken:
            raise ConfluenceError("GET … -> HTTP 500")
        return [self._page(pid) for pid, p in self.pages.items() if p["space"] == space_id]

    async def get_page(self, pid):
        self.fetched.append(pid)
        return self._page(pid, self.pages[pid]["body"])


async def _engine(tmp_path, spaces=("ACME",)):
    engine, state = await build_engine(tmp_path / "e")
    engine.settings.knowledge_dir = str(tmp_path / "knowledge")
    engine.profile.knowledge = KnowledgeProfile(confluence_spaces=list(spaces))
    cf = FakeConfluence()
    engine.confluence_factory = lambda: cf
    return engine, state, cf


async def _rows(engine, source):
    return {r["key"]: r for r in await engine.events.knowledge_items(source, content=True)}


# ---------------- Confluence copy ----------------

async def test_confluence_sync_is_incremental(tmp_path):
    engine, _, cf = await _engine(tmp_path)
    cf.add("1", "Architecture")
    cf.add("2", "Payments", parent="1")
    cf.add("3", "Gateway", parent="2", body=GATEWAY)
    cf.add("5", "Old notes", parent="1")
    stats = await knowledge.sync_confluence(engine)
    assert sorted(cf.fetched) == ["1", "2", "3", "5"] and stats["fetched"] == 4
    rows = await _rows(engine, "confluence")
    gw = rows["3"]
    assert gw["version"] == "1" and gw["url"] == "https://wiki.example/pages/3"
    assert [a["title"] for a in gw["meta"]["ancestors"]] == ["Architecture", "Payments"]
    assert gw["meta"]["space"] == "ACME" and gw["meta"]["space_name"] == "Architecture"
    # storage → text: headings and table rows kept, metadata macros skipped,
    # expand macros kept under their title
    assert "## Flow" in gw["content"] and "| 1 | ledger |" in gw["content"]
    assert "someone" not in gw["content"]
    assert "#### How to fill\nWrite the flow here." in gw["content"]

    cf.fetched.clear()
    cf.pages["2"].update(title="Payments v2", version=2)   # renamed: a new version
    cf.add("4", "Ledger", parent="1")                       # new
    del cf.pages["5"]                                       # deleted upstream
    stats = await knowledge.sync_confluence(engine)
    assert sorted(cf.fetched) == ["2", "4"]                 # only new / changed bodies
    assert (stats["fetched"], stats["unchanged"], stats["deleted"]) == (2, 2, 1)
    rows = await _rows(engine, "confluence")
    assert set(rows) == {"1", "2", "3", "4"} and rows["2"]["title"] == "Payments v2"
    # the child moved in the tree without a new version: its path follows, no refetch
    assert [a["title"] for a in rows["3"]["meta"]["ancestors"]] == ["Architecture", "Payments v2"]
    assert "## Flow" in rows["3"]["content"]


async def test_failed_listing_keeps_rows_and_unconfigured_space_goes(tmp_path):
    engine, _, cf = await _engine(tmp_path)
    cf.add("1", "Architecture")
    await knowledge.sync_confluence(engine)
    cf.broken.add("10")
    stats = await knowledge.sync_confluence(engine)
    assert stats["errors"] and stats["deleted"] == 0
    assert set(await _rows(engine, "confluence")) == {"1"}
    engine.profile.knowledge = KnowledgeProfile()           # Confluence copy off
    stats = await knowledge.sync_confluence(engine)
    assert stats["deleted"] == 1 and await _rows(engine, "confluence") == {}


async def test_personal_spaces_are_never_synced(tmp_path):
    with pytest.raises(ValueError, match="personal"):
        KnowledgeProfile(confluence_spaces=["~557058abc"])
    engine, _, cf = await _engine(tmp_path, spaces=("MINE",))
    cf.add("9", "Diary", space="11")
    stats = await knowledge.sync_confluence(engine)
    assert "MINE: a personal space" in stats["errors"] and cf.fetched == []


# ---------------- the folder ----------------

async def test_render_index_tree_and_no_stale_files(tmp_path):
    engine, _, cf = await _engine(tmp_path)
    cf.add("1", "Architecture")
    cf.add("2", "Payments", parent="1")
    cf.add("3", "Gateway", parent="2", body=GATEWAY)
    cf.add("8", "Retries", parent="3")                      # level 4: a file, not in INDEX
    cf.add("6", "Notes", parent="1")
    cf.add("7", "Notes", parent="1")                        # same slug as a sibling
    await engine.events.put_knowledge("repo", "demo", title="demo", url="", version="a" * 40,
                                      content="## Purpose\nDemo service. More.", meta={
                                          "purpose": "Demo service.", "base": "test"})
    top = Path(engine.settings.knowledge_dir)
    root = top / engine.project_key()                       # the project's folder
    (root / "jobs").mkdir(parents=True)                      # a later source's tree
    (root / "jobs" / "keep.md").write_text("x")
    out = await knowledge.sync(engine, repos=False)
    assert out["render"]["removed"] == 0
    assert "- **default** · default — `default/INDEX.md` — 1 repository, 1 Confluence space" in (
        top / "INDEX.md").read_text()                        # the root: the projects
    index = (root / "INDEX.md").read_text()
    assert "- **demo** — `repos/demo.md` — Demo service." in index
    # a table of contents: two levels per space, subtree sizes, the folder of the rest
    assert ("### ACME · Architecture (6 pages)\n\n"
            "- Architecture — `confluence/ACME/architecture.md` · 5 pages below\n"
            "  - Notes — `confluence/ACME/architecture/notes.md`\n"
            "  - Notes — `confluence/ACME/architecture/notes-7.md`\n"
            "  - Payments — `confluence/ACME/architecture/payments.md` · 2 pages below in "
            "`confluence/ACME/architecture/payments/`\n") in index
    assert "Gateway" not in index and "Retries" not in index
    page = (root / "confluence/ACME/architecture/payments/gateway.md").read_text()
    assert page.startswith("# Gateway\n\n> Confluence ACME · version 1")
    assert "> Path: Architecture / Payments / Gateway" in page and "## Flow" in page
    assert (root / "confluence/ACME/architecture/payments/gateway/retries.md").is_file()
    assert "Demo service." in (root / "repos/demo.md").read_text()

    del cf.pages["8"], cf.pages["3"], cf.pages["2"]
    out = await knowledge.sync(engine, repos=False)
    assert out["render"]["removed"] == 3
    assert not (root / "confluence/ACME/architecture/payments").exists()   # empty folder gone
    assert (root / "jobs/keep.md").exists()                                # not ours: untouched
    assert not [p for p in root.rglob("*") if p.name.endswith(".tmp")]
    assert "Payments" not in (root / "INDEX.md").read_text()
    ev = await engine.events.events(kind_prefix="archbot.knowledge")
    assert len(ev) == 2


# ---------------- repo maps ----------------

MAP = "<map>\n## Purpose\nDemo service for the tests. It does little.\n## Stack\nnone\n</map>"


def _git(cwd, *args, env=None):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True, env={**os.environ, **(env or {})})


def _sha(cwd, ref):
    return subprocess.run(["git", "rev-parse", ref], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


async def test_repo_map_regenerated_only_when_head_moves(tmp_path):
    engine, _, _ = await _engine(tmp_path, spaces=())
    repo = engine.registry.repos[0]
    base = Path(repo.local_path).parent
    _git(base, "clone", repo.remote, repo.local_path)
    runner = engine.runner
    runner.analyst_outputs = {"mapper": [MAP, "no map here", MAP]}

    stats = await knowledge.sync_repo_maps(engine)
    assert stats["generated"] == ["demo"]
    call = runner.analyst_calls[-1]
    assert call["role"] == "mapper" and call["knowledge"] is False
    snapshot = call["related"]["demo"]
    assert f"mounted read-only at {snapshot}" in call["prompt"]
    assert not Path(snapshot).exists()                       # snapshot cleaned up
    row = (await _rows(engine, "repo"))["demo"]
    assert row["version"] == _sha(repo.remote, "test")
    assert row["meta"] == {"purpose": "Demo service for the tests.", "base": "test"}
    assert row["content"].startswith("## Purpose")

    assert (await knowledge.sync_repo_maps(engine))["unchanged"] == ["demo"]
    assert len(runner.analyst_calls) == 1                    # same HEAD: no agent run

    seed = base / "seed"                                     # push a new commit to the base
    (seed / "new.txt").write_text("x")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "more")
    _git(seed, "push", "origin", "test")
    stats = await knowledge.sync_repo_maps(engine)
    assert "no <map>" in stats["failed"]["demo"]             # a bad answer is not stored …
    assert (await _rows(engine, "repo"))["demo"]["version"] == row["version"]
    assert (await knowledge.sync_repo_maps(engine))["generated"] == ["demo"]   # … retried
    assert (await _rows(engine, "repo"))["demo"]["version"] == _sha(repo.remote, "test")
    runs = await engine.events.runs()
    assert {r["phase"] for r in runs} == {"repo_map"}


async def test_unregistered_and_unclonable_repos(tmp_path):
    engine, _, _ = await _engine(tmp_path, spaces=())
    await engine.events.put_knowledge("repo", "ghost", title="ghost", url="", version="x",
                                      content="old", meta={})
    stats = await knowledge.sync_repo_maps(engine)
    assert stats["removed"] == ["ghost"] and "no clone" in stats["failed"]["demo"]
    assert await _rows(engine, "repo") == {}


async def test_paused_factory_writes_no_maps(tmp_path):
    engine, _, _ = await _engine(tmp_path, spaces=())
    repo = engine.registry.repos[0]
    _git(Path(repo.local_path).parent, "clone", repo.remote, repo.local_path)
    await engine.store.set_setting("paused", True)
    stats = await knowledge.sync_repo_maps(engine)
    assert stats["failed"]["demo"] and not getattr(engine.runner, "analyst_calls", [])


# ---------------- every agent sees it, read-only ----------------

def _issue():
    return IssueContext(id="i", identifier="X-1", title="t", description="")


def _cmds(runner, monkeypatch) -> dict[str, list[str]]:
    seen: dict[str, list[str]] = {}

    async def fake_run(cmd, *a, **kw):
        seen[name] = cmd
        from archbot.models import AgentResult
        return AgentResult(ok=True, text="")

    monkeypatch.setattr(runner, "_run", fake_run)
    calls = {
        "planner": lambda: runner.plan(_issue(), "/wd"),
        "replan": lambda: runner.replan(_issue(), "c", "/wd"),
        "reply": lambda: runner.reply(_issue(), "c", "/wd"),
        "ask": lambda: runner.ask(_issue(), "why?", "/wd", "s"),
        "technical_analyst": lambda: runner.technical_analysis(
            _issue(), "/wd", title="T", headings=[], tables=[], business_text=None, related={}),
        "tester": lambda: runner.write_tests(_issue(), "interfaces", "/wd"),
        "implementer": lambda: runner.implement(_issue(), "plan", "/wd"),
        "fix": lambda: runner.fix(_issue(), "boom", "/wd"),
        "revise": lambda: runner.revise(_issue(), "c", "/wd"),
        "steer": lambda: runner.steer(_issue(), Phase.IMPLEMENTING, ["c"], "/wd", "s"),
        "reviewer": lambda: runner.review_diff(_issue(), "plan", "diff", "/wd"),
        "screenshotter": lambda: runner.screenshots(_issue(), "plan", ["a.tsx"], "/wd", "/shots-host",
                                                    "/wd.cache"),
        "scanner": lambda: runner.analyst("scanner", "S", "p", "/wd"),
        "deep_analyst": lambda: runner.analyst("deep_analyst", "S", "p", "/wd"),
        "insight": lambda: runner.analyst("insight", "S", "p", "/wd"),
        "mapper": lambda: runner.analyst("mapper", "S", "p", "/wd", knowledge=False),
    }
    for name, call in calls.items():
        asyncio.run(call())
    return seen


def _system(cmd):
    return cmd[cmd.index("--append-system-prompt") + 1]


def _add_dirs(cmd):
    return [cmd[i + 1] for i, c in enumerate(cmd) if c == "--add-dir"]


def test_every_role_gets_the_knowledge_folder_read_only(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")
    kdir = tmp_path / "knowledge" / "default"                # the project's folder
    kdir.mkdir(parents=True)
    (kdir / "INDEX.md").write_text("# Knowledge index\n")
    r = AgentRunner(Settings(run_agent_in_container=True, knowledge_dir=str(kdir.parent),
                             sandbox_cache_dir=str(tmp_path / "c"), db_path=str(tmp_path / "a.db")))
    wd = tmp_path / "wd"
    for role, cmd in _cmds(r, monkeypatch).items():
        argv = r._container_wrap(cmd, str(wd), "n")
        if role == "mapper":                    # the map describes the code alone
            assert "/knowledge" not in _add_dirs(cmd) and "knowledge" not in _system(cmd)
            assert not any(":/knowledge" in a for a in argv)
            continue
        assert "/knowledge" in _add_dirs(cmd), role
        assert knowledge_line("/knowledge") in _system(cmd), role
        mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
        assert f"{kdir.resolve()}:/knowledge:ro" in mounts, role
        # the only writable mounts are the worktree and its own package cache
        assert [m for m in mounts if m.endswith(":rw")] == [
            f"{wd}:/workspace:rw", f"{wd}.cache:/sandbox-cache:rw"], role


def test_host_backend_uses_the_absolute_path_and_nothing_before_a_sync(monkeypatch, tmp_path):
    kdir = tmp_path / "knowledge" / "default"                # the project's folder
    r = AgentRunner(Settings(knowledge_dir=str(kdir.parent), db_path=str(tmp_path / "a.db")))
    cmd = _cmds(r, monkeypatch)["planner"]
    assert _add_dirs(cmd) == ["/wd"] and "INDEX.md" not in _system(cmd)   # not rendered yet
    kdir.mkdir(parents=True)
    (kdir / "INDEX.md").write_text("x")
    cmd = _cmds(r, monkeypatch)["planner"]
    assert _add_dirs(cmd) == ["/wd", str(kdir.resolve())]
    assert f"start from {kdir.resolve()}/INDEX.md" in _system(cmd)


# ---------------- API, scheduler, profile ----------------

def test_api_shapes(tmp_path):
    async def setup():
        engine, _, cf = await _engine(tmp_path)
        cf.add("1", "Architecture", body="<h1>Hi</h1>")
        cf.add("2", "API", parent="1")
        await engine.events.put_knowledge(
            "repo", "demo", title="demo", url="https://github.com/o/demo", version="c" * 40,
            content="## Purpose\nDemo.", meta={"purpose": "Demo.", "base": "test"})
        await knowledge.sync(engine, repos=False)
        return engine

    engine = asyncio.run(setup())
    with TestClient(create_app(engine.settings, engine=engine)) as c:
        body = c.get("/api/factory/knowledge").json()
        assert body["rendered"] is True and body["dir"] == engine.settings.knowledge_dir
        assert body["sources"] == {"confluence": {"configured": ["ACME"], "items": 2,
                                                  "spaces": {"ACME": 2}},
                                   "repo": {"items": 1}}
        assert body["last_sync"]["result"]["confluence"]["fetched"] == 2
        (demo,) = body["repos"]
        assert demo["key"] == "demo" and demo["version"] == "c" * 40 and demo["purpose"] == "Demo."
        assert 0 <= demo["age_hours"] < 1
        pages = c.get("/api/factory/knowledge/items", params={"source": "confluence", "space": "ACME"}).json()
        assert [(p["key"], p["title"], p["path"]) for p in pages] == [
            ("1", "Architecture", []), ("2", "API", ["Architecture"])]
        assert "content" not in pages[0]
        assert c.get("/api/factory/knowledge/items",
                     params={"source": "confluence", "space": "OTHER"}).json() == []
        item = c.get("/api/factory/knowledge/item", params={"source": "confluence", "key": "1"}).json()
        assert item["title"] == "Architecture" and item["content"] == "# Hi"
        assert item["meta"]["space"] == "ACME"
        assert c.get("/api/factory/knowledge/item",
                     params={"source": "repo", "key": "nope"}).status_code == 404


def test_scheduler_runs_the_knowledge_step_before_the_scan(monkeypatch):
    steps = []

    class Done:
        returncode = 0

    monkeypatch.setattr(cli.service.subprocess, "run", lambda argv, **kw: steps.append(argv[-1]) or Done())
    result = CliRunner().invoke(cli.app, ["scheduler", "--once"])
    assert result.exit_code == 0, result.output
    assert steps.index("knowledge-sync") < steps.index("scan")


def test_profile_knowledge_config_and_mapper_role():
    acme = load_profile(ROOT / "examples" / "acme" / "projects" / "acme")
    assert acme.knowledge.confluence_spaces and not any(
        k.startswith("~") for k in acme.knowledge.confluence_spaces)
    mapper = parse_agents((ROOT / "examples/acme/projects/acme/harness/agents.toml").read_text(),
                          PROJECT_ROLES)["mapper"]
    assert (mapper.model, mapper.effort, mapper.skills, mapper.rules) == ("sonnet", "medium", [], [])
    default = Projects.open(Settings()).profile
    assert default.knowledge == KnowledgeProfile()       # default: Confluence copy off


# ---------------- the knowledge mode of a role ----------------

ACME_PLANNING = ("planner", "replan", "reply", "ask")
_INDEX = "# Knowledge index\n\n- **demo** — `repos/demo.md`\n"


def _acme_runner(tmp_path, index=_INDEX):
    kdir = tmp_path / "knowledge"
    if index is not None:          # the root (the Assistant's) and the project's folder
        (kdir / "acme").mkdir(parents=True)
        (kdir / "INDEX.md").write_text(index)
        (kdir / "acme" / "INDEX.md").write_text(index)
    return AgentRunner(Settings(knowledge_dir=str(kdir), profile_dir=str(ROOT / "examples/acme/projects/acme"),
                                instance_dir=str(ROOT / "examples/acme/instance"),
                                db_path=str(tmp_path / "a.db")))


def test_index_mode_puts_the_index_in_the_system_prompt(monkeypatch, tmp_path):
    r = _acme_runner(tmp_path)
    kdir = str((tmp_path / "knowledge" / "acme").resolve())
    block = knowledge_index(kdir, _INDEX)
    for role, cmd in _cmds(r, monkeypatch).items():
        system = _system(cmd)
        if role in (*ACME_PLANNING, "technical_analyst"):
            assert block in system and "<knowledge_index>" in system, role
            assert "A read-only map of all repositories" not in system, role
        elif role == "mapper":
            assert "knowledge" not in system
        else:                                              # the default: one pointer line
            assert "<knowledge_index>" not in system, role
            assert knowledge_line(kdir) in system, role
        assert (kdir in _add_dirs(cmd)) == (role != "mapper"), role
    for part in ("Read a file", "Grep", "Glob", "cite the paths"):
        assert part.lower() in block.lower(), part


def test_index_mode_reads_the_index_at_every_run(monkeypatch, tmp_path):
    r = _acme_runner(tmp_path)
    assert "demo.md" in _system(_cmds(r, monkeypatch)["planner"])
    (tmp_path / "knowledge" / "acme" / "INDEX.md").write_text("# Knowledge index\n\n- renewed\n")
    system = _system(_cmds(r, monkeypatch)["planner"])
    assert "renewed" in system and "demo.md" not in system


def test_index_mode_says_nothing_before_the_first_render(monkeypatch, tmp_path):
    r = _acme_runner(tmp_path, index=None)
    cmd = _cmds(r, monkeypatch)["planner"]
    assert "knowledge" not in _system(cmd) and _add_dirs(cmd) == ["/wd"]


def test_off_mode_mounts_and_says_nothing(monkeypatch, tmp_path):
    r = _acme_runner(tmp_path)
    agents = r.projects.current().active().files["agents.toml"].replace(
        '\nknowledge = "index"', '\nknowledge = "off"')
    r.projects.current().write("agents.toml", agents, author="t", reason="off")
    cmds = _cmds(r, monkeypatch)
    for role in (*ACME_PLANNING, "technical_analyst"):
        # Neither the pointer nor the index (a rule's text may say "knowledge").
        system = _system(cmds[role])
        assert "A read-only map" not in system and "INDEX.md" not in system, role
        assert _add_dirs(cmds[role]) == ["/wd"], role
    assert "A read-only map" in _system(cmds["implementer"])


def test_the_knowledge_mode_is_validated(tmp_path):
    from archbot.harness import HarnessError
    assert parse_agents("[agents.planner]\n", PROJECT_ROLES)["planner"].knowledge == "pointer"
    assert parse_agents('[agents.planner]\nknowledge = "index"\n',
                        PROJECT_ROLES)["planner"].knowledge == "index"
    with pytest.raises(ValueError, match="agents.planner.*knowledge"):
        parse_agents('[agents.planner]\nknowledge = "all"\n', PROJECT_ROLES)
    s = Settings(profile_dir=str(ROOT / "examples/acme/projects/acme"), db_path=str(tmp_path / "a.db"))
    harness = Projects.open(s).current()
    agents = harness.active().files["agents.toml"].replace(
        '[agents.planner]\nmodel = "sonnet"\nknowledge = "index"', '[agents.planner]\nknowledge = "all"')
    with pytest.raises(HarnessError, match="knowledge"):
        harness.write("agents.toml", agents, author="t", reason="bad")


def test_acme_gives_the_index_to_three_roles():
    agents = {**parse_agents((ROOT / "examples/acme/projects/acme/harness/agents.toml").read_text(), PROJECT_ROLES),
              **parse_agents((ROOT / "examples/acme/instance/agents.toml").read_text(), INSTANCE_ROLES)}
    index = {"assistant", "planner", "technical_analyst"}
    assert {r for r, a in agents.items() if a.knowledge == "index"} == index
    assert all(a.knowledge == "pointer" for r, a in agents.items() if r not in index)


def test_the_assistant_shares_the_index_block(monkeypatch, tmp_path):
    from archbot.models import AgentResult
    r = _acme_runner(tmp_path)
    seen = {}

    async def fake_run(cmd, *a, **kw):
        seen["cmd"] = cmd
        return AgentResult(ok=True, text="")
    monkeypatch.setattr(r, "_run", fake_run)
    kdir = str((tmp_path / "knowledge").resolve())

    def ask():   # the Assistant's runs work in the instance's file set
        with project_scope.scope(INSTANCE):
            asyncio.run(r.assistant("q", "/wd", repos={}))
        return _system(seen["cmd"])
    system = ask()
    assert f"{kdir} — the knowledge folder" in system and knowledge_index(kdir, _INDEX) in system
    assert system.startswith("You work for the people of")              # the instance's guidance

    def mode(old, new):
        h = r.projects.instance()
        files = h.active().files["agents.toml"]
        head = f'[agents.assistant]\nmodel = "sonnet"\nknowledge = "{old}"'
        assert head in files
        h.write("agents.toml", files.replace(head, head.replace(old, new)), author="t", reason=new)
    mode("index", "pointer")
    assert "<knowledge_index>" not in ask() and "the knowledge folder" in _system(seen["cmd"])
    mode("pointer", "off")
    assert "knowledge" not in ask() and kdir not in _add_dirs(seen["cmd"])


# ---------------- the Confluence refresh schedule ----------------

def test_next_scheduled_refreshes_between_nightly_runs():
    from datetime import datetime, timedelta

    def at(d, h, m=0):
        return datetime(2026, 10, d, h, m, tzinfo=UTC)
    assert cli.service.next_scheduled(at(10, 1), 0, 15, 4) == (at(10, 4, 15), "refresh")
    assert cli.service.next_scheduled(at(10, 4, 15), 0, 15, 4) == (at(10, 8, 15), "refresh")
    # A daily reminders time is a run of its own, the earliest one wins.
    assert cli.service.next_scheduled(at(10, 4, 15), 0, 15, 4, "06:00") == (at(10, 6, 0), "reminders")
    assert cli.service.next_scheduled(at(10, 6, 0), 0, 15, 4, "06:00") == (at(10, 8, 15), "refresh")
    assert cli.service.next_scheduled(at(10, 20, 15), 0, 15, 4) == (at(11, 0, 15), "nightly")
    assert cli.service.next_scheduled(at(10, 23), 0, 15, 4) == (at(11, 0, 15), "nightly")
    assert cli.service.next_scheduled(at(10, 1), 0, 15, 0) == (at(11, 0, 15), "nightly")      # 0 = nightly only
    # a step that does not divide the day: the last slot is the one before the nightly run
    assert cli.service.next_scheduled(at(10, 1), 0, 15, 7) == (at(10, 7, 15), "refresh")
    assert cli.service.next_scheduled(at(10, 21, 20), 0, 15, 7) == (at(11, 0, 15), "nightly")
    # walking one cycle: every 4 h, the nightly run at the end
    now, walk = at(10, 0, 15), []
    for _ in range(6):
        now, kind = cli.service.next_scheduled(now, 0, 15, 4)
        walk.append(((now - at(10, 0, 15)) // timedelta(hours=1), kind))
    assert walk == [(4, "refresh"), (8, "refresh"), (12, "refresh"), (16, "refresh"),
                    (20, "refresh"), (24, "nightly")]


def test_refresh_hours_in_the_instance():
    assert ScheduleConfig().refresh_hours == 0 and ScheduleConfig().nightly_at == "00:15"
    acme = parse_instance((ROOT / "examples/acme/instance/instance.toml").read_text())
    assert acme.schedule.refresh_hours == 4
    for bad in ({"refresh_hours": -1}, {"nightly_at": "24:00"}):
        with pytest.raises(ValueError):
            ScheduleConfig(**bad)
