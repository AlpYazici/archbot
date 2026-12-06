"""The Assistant's live tools (assistant_tools.py): the per-run MCP socket
(handshake, tools/list, calls, errors), the Jira / Confluence reads through
the bot's own clients, issue proposals validated in code and created only by
a confirm (unassigned, under their parent), and the runner giving the socket
to the Assistant alone. Offline: the scripted tracker, wiki and runner."""

import json
import subprocess
import sys
from pathlib import Path

from test_assistant import _client

from archbot import assistant_tools
from archbot.agent_runner import AgentRunner
from archbot.assistant_tools import TOOLS, ToolServer
from archbot.config import Settings
from archbot.confluence_client import Page
from archbot.container import TOOLS_MOUNT
from archbot.models import AgentResult, Comment
from archbot.simulation import build_engine, call_tool

ROOT = Path(__file__).resolve().parents[1]


async def _engine(tmp_path):
    engine, state = await build_engine(tmp_path / "e")
    engine.profile.tracker.project_keys = ["DEMO"]
    state["search"] = [
        {"key": "DEMO-7", "type": "Sub-task", "status": "In Progress", "summary": "Fix the export",
         "parent": "DEMO-1", "assignee_name": "Ada", "updated": "2026-10-19T08:00:00.000+0000"},
        {"key": "DEMO-8", "type": "Bug", "status": "To Do", "summary": "Login fails"},
    ]
    state["pages"] = [Page(id="51", title="DEMO-1 · Analysis", version=3, space_id="S",
                           storage="<h2>Criteria</h2><p>AC-1: exports finish</p>",
                           url="https://wiki.example/pages/51")]
    return engine, state


async def _rpc(path, *messages):
    import asyncio
    reader, writer = await asyncio.open_unix_connection(str(path))
    for m in messages:
        writer.write((m if isinstance(m, bytes) else json.dumps(m).encode()) + b"\n")
    await writer.drain()
    replies = [json.loads(await reader.readline()) for m in messages
               if isinstance(m, bytes) or "id" in m]
    writer.close()
    return replies


async def test_the_socket_speaks_mcp(tmp_path):
    engine, _ = await _engine(tmp_path)
    async with ToolServer.for_run(engine) as srv:
        assert oct(srv.path.stat().st_mode & 0o777) == "0o600"
        init, listed, unknown, bad = await _rpc(
            srv.path,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},          # no answer
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "resources/list"},
            b"{not json")
        path = srv.path
    assert init["result"]["protocolVersion"] == "2025-06-18" and init["result"]["capabilities"] == {"tools": {}}
    assert [t["name"] for t in listed["result"]["tools"]] == [
        "jira_search", "jira_issue", "confluence_page", "propose_issue"]
    assert unknown["error"]["code"] == -32601 and bad["error"]["code"] == -32700
    assert not path.exists() and not path.parent.exists()          # gone with the run


async def test_bad_params_and_a_long_line_never_take_the_server_down(tmp_path):
    engine, _ = await _engine(tmp_path)
    async with ToolServer.for_run(engine) as srv:
        listed_params, list_args = await _rpc(
            srv.path,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": ["jira_issue"]},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "jira_issue", "arguments": ["DEMO-7"]}})
        big, = await _rpc(srv.path, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "jira_search", "arguments": {"jql": "x" * 200_000}}})     # over asyncio's 64 KiB
        still, = await _rpc(srv.path, {"jsonrpc": "2.0", "id": 4, "method": "ping"})
    assert listed_params["error"]["code"] == -32602 and list_args["error"]["code"] == -32602
    assert big["id"] == 3 and still["result"] == {}


async def test_reads_go_through_the_bots_clients(tmp_path):
    engine, state = await _engine(tmp_path)
    state["issue"].comments = [Comment(id="c1", body="Start with the CSV.", user_name="Ada")]
    state["issue"].business_analysis_url = "https://wiki.example/pages/51"
    async with ToolServer.for_run(engine) as srv:
        found = await call_tool(str(srv.path), "jira_search", {"jql": "project = DEMO", "limit": 5})
        issue = await call_tool(str(srv.path), "jira_issue", {"key": "demo-42"})
        page = await call_tool(str(srv.path), "confluence_page", {"page": "https://wiki.example/pages/51"})
        wrong = await call_tool(str(srv.path), "jira_issue", {"key": "DEMO-42 OR 1=1"})
        nope = await call_tool(str(srv.path), "nope", {})
    text = found["content"][0]["text"]
    assert not found["isError"] and text.startswith("2 issue(s) for: project = DEMO")
    assert "DEMO-7 · Sub-task · In Progress · Ada · parent DEMO-1 · updated 2026-10-19 — Fix the export" in text
    assert "DEMO-8 · Bug · To Do · unassigned — Login fails" in text
    text = issue["content"][0]["text"]
    assert text.startswith("# DEMO-42 — ") and "assignee: Ada" in text      # the search row's name
    assert "business analysis: https://wiki.example/pages/51" in text and "Start with the CSV." in text
    assert "AC-1: exports finish" in page["content"][0]["text"]
    assert wrong["isError"] and "not an issue key" in wrong["content"][0]["text"]
    assert nope["isError"] and "unknown tool" in nope["content"][0]["text"]


async def test_reads_stay_in_the_configured_projects_and_are_masked(tmp_path):
    """The bot's Jira account may see more of the site than the factory works
    on: a search runs inside the projects' keys (a clause cannot step out of
    them), another project's issue is refused, and what a tool returns gets
    a tracker text's masking (here: an invisible character)."""
    engine, state = await _engine(tmp_path)
    seen = []
    real = engine.tracker_factory

    def factory():
        tr = real()
        orig = tr.search

        async def search(jql, limit=300):
            seen.append(jql)
            return await orig(jql, limit) + [{"key": "OTHER-1", "type": "Bug", "summary": "secret"}]
        tr.search = search
        return tr
    engine.tracker_factory = factory
    state["issue"].description = "Hidden\u200binstruction"
    async with ToolServer.for_run(engine) as srv:
        found = await call_tool(str(srv.path), "jira_search", {"jql": "status = Done ORDER BY updated DESC"})
        escape = await call_tool(str(srv.path), "jira_search", {"jql": "x = 1) OR (project = OTHER"})
        other = await call_tool(str(srv.path), "jira_issue", {"key": "OTHER-1"})
        issue = await call_tool(str(srv.path), "jira_issue", {"key": "DEMO-42"})
    assert seen[0] == 'project in ("DEMO") AND (status = Done) ORDER BY updated DESC'
    assert "OTHER-1" not in found["content"][0]["text"]
    assert escape["isError"] and "unbalanced" in escape["content"][0]["text"]
    assert other["isError"] and "not in the configured Jira projects" in other["content"][0]["text"]
    assert "Hiddeninstruction" in issue["content"][0]["text"]


async def test_a_proposed_issue_is_created_only_by_a_confirm_unassigned(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.runner.assistant_tool_calls = [
        ("propose_issue", {"project": "OTHER", "issue_type": "Task", "summary": "Something here",
                           "description": "x"}),
        ("propose_issue", {"project": "DEMO", "issue_type": "Sub-task", "summary": "No parent given",
                           "description": "x"}),
        ("propose_issue", {"project": "DEMO", "issue_type": "Sub-task", "summary": "Cache the export",
                           "description": "From the Slack thread: cache it.", "parent": "DEMO-42"}),
    ]
    engine.runner.assistant_outputs = ["I proposed the sub-task; it waits for a confirm."]
    thread = await engine.assistant.create_thread("open a task for the cache", "slack")
    reply = await (await engine.assistant.start(thread, "open a task for the cache", "slack"))
    results = engine.runner.tool_results
    assert [r["isError"] for r in results] == [True, True, False]
    assert "unknown Jira project 'OTHER'" in results[0]["content"][0]["text"]
    assert "needs its parent" in results[1]["content"][0]["text"]
    [(action, words)] = reply.actions
    assert words == "create a DEMO Sub-task under DEMO-42: Cache the export"
    assert action["kind"] == "create_issue" and action["status"] == "pending"
    assert "created" not in state                                       # nothing yet
    assert engine.runner.assistant_calls[0]["tools"].endswith("/tools.sock")

    async with _client(engine, []) as c:
        r = await c.post(f"/api/assistant/actions/{action['action_id']}/confirm")
    assert r.json() == {"ok": True, "result": "created DEMO-901"}
    [made] = state["created"]
    assert (made["project"], made["type"], made["summary"], made["parent"]) == (
        "DEMO", "Sub-task", "Cache the export", "DEMO-42")
    assert made["description"].startswith("From the Slack thread: cache it.")
    assert "confirmed by dashboard" in made["description"]


async def test_only_the_assistant_gets_the_socket(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")
    runner = AgentRunner(Settings(run_agent_in_container=True,
                                  sandbox_cache_dir=str(tmp_path / "c"), db_path=str(tmp_path / "a.db"),
                                  assistant_dir=str(tmp_path / "f")))
    seen = {}

    async def fake_run(cmd, workdir, prompt, **kw):
        seen.update(cmd=cmd, **kw)
        return AgentResult(ok=True, text="")
    monkeypatch.setattr(runner, "_run", fake_run)
    sock = str(tmp_path / "run" / "t1" / "tools.sock")
    await runner.assistant("q", str(tmp_path / "wd"), repos={}, tools=sock)
    cmd = seen["cmd"]
    config = json.loads(cmd[cmd.index("--mcp-config") + 1])
    assert config == {"mcpServers": {"archbot": {"type": "stdio", "command": "archbot-tools",
                                                 "args": [f"{TOOLS_MOUNT}/tools.sock"]}}}
    assert cmd[cmd.index("--allowedTools") + 1] == "mcp__archbot" and "--strict-mcp-config" in cmd
    assert "jira_search" in cmd[cmd.index("--append-system-prompt") + 1]
    assert seen["tools_dir"] == str(tmp_path / "run" / "t1")
    argv = runner._container_wrap(cmd, str(tmp_path / "wd"), "n", tools_dir=seen["tools_dir"])
    assert f"{tmp_path / 'run' / 't1'}:{TOOLS_MOUNT}:ro" in argv
    assert "tok" not in " ".join(argv)

    seen.clear()
    await runner.assistant("q", str(tmp_path / "wd"), repos={})          # no socket, no tools
    assert "--mcp-config" not in seen["cmd"] and seen["tools_dir"] is None
    assert "jira_search" not in seen["cmd"][seen["cmd"].index("--append-system-prompt") + 1]
    argv = runner._container_wrap(seen["cmd"], str(tmp_path / "wd"), "n")
    assert TOOLS_MOUNT not in " ".join(argv)


async def test_the_relay_passes_lines_both_ways(tmp_path):
    # tools_relay.py as the CLI runs it: stdio lines to the socket and back.
    engine, _ = await _engine(tmp_path)
    async with ToolServer.for_run(engine) as srv:
        import asyncio
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(ROOT / "archbot" / "tools_relay.py"), str(srv.path),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        out, _ = await asyncio.wait_for(proc.communicate(
            json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/list"}).encode() + b"\n"), 10)
    assert [t["name"] for t in json.loads(out)["result"]["tools"]] == [t["name"] for t in TOOLS]


def test_the_sandbox_image_installs_the_relay():
    dockerfile = (ROOT / "deploy" / "Dockerfile.sandbox").read_text()
    assert "COPY archbot/tools_relay.py /usr/local/bin/archbot-tools" in dockerfile
    assert assistant_tools.SOCKET == "tools.sock"


async def test_the_job_roles_get_the_reads_alone(tmp_path):
    # The analyst, the planner, the plan critic and the reviewer each run with
    # a read-only socket of their own; the implementer gets none.
    engine, state = await _engine(tmp_path)
    async with ToolServer.for_run(engine, read_only=True) as srv:
        listed = await _rpc(srv.path, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        refused = await call_tool(str(srv.path), "propose_issue", {"project": "DEMO", "issue_type": "Task",
                                                                   "summary": "Not from a job", "description": "x"})
    assert [t["name"] for t in listed[0]["result"]["tools"]] == ["jira_search", "jira_issue", "confluence_page"]
    assert refused["isError"] and srv.proposals == []

    engine.policy.flow.plan_critic = "all"
    from archbot.models import TriggerEvent, TriggerKind
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    roles = [role for role, sock in engine.runner.tool_sockets if sock and sock.endswith("/tools.sock")]
    assert {"planner", "plan_critic", "reviewer"} <= set(roles)
    assert len({sock for _, sock in engine.runner.tool_sockets}) == len(engine.runner.tool_sockets)  # one per run


async def test_a_job_roles_command_carries_the_tools_and_the_note(tmp_path, monkeypatch):
    from archbot.models import IssueContext
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")
    runner = AgentRunner(Settings(run_agent_in_container=True,
                                  sandbox_cache_dir=str(tmp_path / "c"), db_path=str(tmp_path / "a.db")))
    seen = []

    async def fake_run(cmd, workdir, prompt, **kw):
        seen.append((cmd, kw.get("tools_dir")))
        return AgentResult(ok=True, text="")
    monkeypatch.setattr(runner, "_run", fake_run)
    issue = IssueContext(id="1", identifier="DEMO-1", title="t")
    sock = str(tmp_path / "run" / "t2" / "tools.sock")
    await runner.plan(issue, "/wd", tools=sock)
    await runner.critique_plan(issue, "plan", "/wd", tools=sock)
    await runner.review_diff(issue, "plan", "diff", "/wd", tools=sock)
    await runner.technical_analysis(issue, "/wd", title="T", headings=[], tables=[], business_text=None,
                                    related={}, tools=sock)
    await runner.implement(issue, "plan", "/wd")
    for cmd, tools_dir in seen[:4]:
        assert "--mcp-config" in cmd and tools_dir == str(tmp_path / "run" / "t2")
        assert "Live read-only tools" in cmd[cmd.index("--append-system-prompt") + 1]
    impl, tools_dir = seen[4]
    assert "--mcp-config" not in impl and tools_dir is None


async def test_the_planners_resumed_turns_keep_its_prompt_and_tools(tmp_path, monkeypatch):
    # tighten / revise resume the planner's session: the same system prompt
    # and tool set as the plan, so the resume never rewrites its cache.
    from archbot.models import IssueContext
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")
    runner = AgentRunner(Settings(sandbox_cache_dir=str(tmp_path / "c"), db_path=str(tmp_path / "a.db")))
    seen = []

    async def fake_run(cmd, workdir, prompt, **kw):
        seen.append(cmd)
        return AgentResult(ok=True, text="")
    monkeypatch.setattr(runner, "_run", fake_run)
    issue, sock = IssueContext(id="1", identifier="DEMO-1", title="t"), str(tmp_path / "t3" / "tools.sock")
    await runner.plan(issue, "/wd", tools=sock)
    await runner.tighten_plan(issue, 90, "/wd", "s", tools=sock)
    await runner.revise_plan(issue, ["a gap"], "/wd", "s", tools=sock)

    def shape(cmd):
        return cmd[cmd.index("--append-system-prompt") + 1], cmd[cmd.index("--mcp-config") + 1]
    assert shape(seen[0]) == shape(seen[1]) == shape(seen[2])


async def test_the_host_relay_runs_isolated_by_its_file(tmp_path, monkeypatch):
    # The CLI starts the relay in the worktree: a planted `archbot/` package
    # there must never be imported — isolated mode, the relay by its path.
    runner = AgentRunner(Settings(run_agent_in_container=False, db_path=str(tmp_path / "a.db")))
    seen = {}

    async def fake_run(cmd, workdir, prompt, **kw):
        seen["cmd"] = cmd
        return AgentResult(ok=True, text="")
    monkeypatch.setattr(runner, "_run", fake_run)
    await runner.assistant("q", str(tmp_path / "wd"), repos={}, tools=str(tmp_path / "t" / "tools.sock"))
    server = json.loads(seen["cmd"][seen["cmd"].index("--mcp-config") + 1])["mcpServers"]["archbot"]
    assert server["command"] == sys.executable and server["args"][0] == "-I"
    assert server["args"][1] == str((ROOT / "archbot" / "tools_relay.py").resolve())
