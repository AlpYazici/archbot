"""The drop-in agent runtime (agent_cli.py) against a scripted
chat-completions endpoint: the stream the bot's own readers parse
(AgentExecution._exec, StuckDetector, the account pool's limit patterns), the
tool surface and its refusals (read-only runs, path confinement, the Bash
deny patterns, the environment), sessions (resume, interrupt, reuse), the
API failures, MCP tools and the command line build_command makes. Offline:
the endpoint is a local thread, the executable a subprocess."""

import ast
import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_assistant_tools import _engine

from archbot import accounts, agent_cli
from archbot.agent_process import RunHandle
from archbot.agent_runner import AgentRunner
from archbot.agent_stream import StuckDetector, parse_result
from archbot.assistant_tools import ToolServer
from archbot.config import Settings

AGENT = str(Path(agent_cli.__file__).resolve())
KEY = "fake-test-key-0123456789"
WRITE_TOOLS = Settings.model_fields["agent_allowed_tools"].default
DENY = Settings.model_fields["agent_disallowed_tools"].default


class FakeApi:
    """A chat-completions endpoint on 127.0.0.1: answers with `script`
    (status, body - JSON, or bytes sent as they are -, headers), in order,
    and records every request."""

    def __init__(self) -> None:
        self.script, self.requests = [], []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                api.requests.append({"path": self.path, "auth": self.headers.get("Authorization"),
                                     "body": body})
                status, payload, headers = (api.script.pop(0) if api.script else
                                            (400, {"error": {"message": "the script is done"}}, {}))
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                for k, v in {"Content-Type": "application/json", **headers}.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def tools(self, n: int = 0) -> list:
        return [t["function"]["name"] for t in self.requests[n]["body"].get("tools", [])]


@pytest.fixture
def api():
    fake = FakeApi()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def reply(text=None, *calls, usage=None):
    """A chat completion: `text` and tool calls (name, arguments)."""
    message = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = [{"id": f"call_{uuid.uuid4().hex[:8]}", "type": "function",
                                  "function": {"name": name, "arguments": json.dumps(args)}}
                                 for name, args in calls]
    return 200, {"id": "chatcmpl-1", "object": "chat.completion", "model": "test-model",
                 "choices": [{"index": 0, "message": message,
                              "finish_reason": "tool_calls" if calls else "stop"}],
                 "usage": usage or {"prompt_tokens": 10, "completion_tokens": 2}}, {}


def _env(api, home, **extra) -> dict:
    return {"PATH": os.environ["PATH"], "HOME": str(home), "OPENAI_BASE_URL": api.url,
            "OPENAI_API_KEY": KEY, "OPENAI_MODEL": "test-model",
            "ARCHBOT_AGENT_HOME": str(home / "agent-home"), "NO_PROXY": "127.0.0.1,localhost",
            **extra}


def _flags(cwd, *extra, tools=None, allowed=None) -> list:
    out = ["-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "dontAsk",
           "--add-dir", str(cwd)]
    if tools is not None:
        out += ["--tools", tools]
    if allowed is not None:
        out += ["--allowedTools", allowed]
    return out + list(extra)


def _events(out: bytes) -> list:
    return [json.loads(line) for line in out.decode().splitlines() if line.strip()]


def _run(api, cwd, args, prompt="Do the task.", env=None):
    proc = subprocess.run([sys.executable, "-I", AGENT, *args], input=prompt.encode(),
                          capture_output=True, cwd=cwd, env=_env(api, cwd, **(env or {})),
                          timeout=60, check=False)
    return proc.returncode, _events(proc.stdout), proc.stderr.decode()


def _results(events) -> list:
    return [b for e in events if e["type"] == "user" for b in e["message"]["content"]]


def _final(events) -> dict:
    return next(e for e in events if e["type"] == "result")


def _session(cwd, sid) -> Path:
    return cwd / "agent-home" / "agent-sessions" / f"{sid}.jsonl"


async def test_runner_parses_the_drop_in_stream(api, tmp_path):
    # The real _exec reads the stream as it reads the claude CLI's: the
    # outcome, the text, the session, the usage (cached prompt tokens as
    # cache reads, no cost), the model, the live steps and the conversation.
    (tmp_path / "notes.txt").write_text("alpha\nbeta\n")
    api.script = [
        reply("Looking.", ("Read", {"file_path": "notes.txt"}), usage={
            "prompt_tokens": 100, "completion_tokens": 20,
            "prompt_tokens_details": {"cached_tokens": 40}}),
        reply("All done.", usage={
            "prompt_tokens": 150, "completion_tokens": 10,
            "prompt_tokens_details": {"cached_tokens": 100}}),
    ]
    sid = str(uuid.uuid4())
    env = [f"{k}={v}" for k, v in _env(api, tmp_path).items()]
    cmd = ["/usr/bin/env", *env, sys.executable, "-I", AGENT,
           *_flags(tmp_path, "--effort", "low", "--session-id", sid, tools="Read,Glob,Grep")]
    steps, messages, handle = [], [], RunHandle()

    async def sink(msg):
        messages.append(msg)
    handle.on_message = sink
    res = await AgentRunner(Settings())._exec(cmd, cwd=str(tmp_path), container_name=None,
                                              prompt="Read the notes.", on_step=steps.append,
                                              handle=handle)
    assert res.ok and res.text == "All done." and res.session_id == sid
    assert res.model == "test-model"
    u = res.usage
    assert (u.input_tokens, u.cache_read_tokens, u.output_tokens, u.cache_creation_tokens) == (
        110, 140, 30, 0)
    assert u.cost_usd is None and u.num_turns == 2 and u.duration_ms is not None
    assert steps == [{"kind": "text", "text": "Looking."},
                     {"kind": "tool", "tool": "Read", "text": "notes.txt"},
                     {"kind": "text", "text": "All done."}]
    assert [(m["role"], m["kind"]) for m in messages] == [
        ("agent", "text"), ("agent", "tool_use"), ("tool", "tool_result"), ("agent", "text")]
    assert "alpha" in messages[2]["text"] and messages[2]["data"]["is_error"] is False
    first = api.requests[0]
    assert first["path"] == "/v1/chat/completions" and first["auth"] == f"Bearer {KEY}"
    assert first["body"]["model"] == "test-model"
    assert [m["role"] for m in first["body"]["messages"]] == ["system", "user"]
    assert first["body"]["messages"][1]["content"] == "Read the notes."
    assert _session(tmp_path, sid).is_file()          # the transcript the bot looks for


def test_readonly_exposes_only_read_glob_grep(api, tmp_path):
    # --tools is the whole built-in set: an --allowedTools naming more cannot
    # widen it, and a call to a tool outside it runs nothing.
    for allowed in (None, WRITE_TOOLS):
        api.requests.clear()
        api.script = [reply(None, ("Write", {"file_path": "x.txt", "content": "hi"}),
                            ("Bash", {"command": "touch ran"}),
                            ("Edit", {"file_path": "notes", "old_string": "a", "new_string": "b"})),
                      reply("done")]
        rc, events, _ = _run(api, tmp_path, _flags(tmp_path, tools="Read,Glob,Grep", allowed=allowed))
        assert rc == 0 and api.tools() == ["Read", "Glob", "Grep"]
        results = _results(events)
        assert len(results) == 3 and all(r["is_error"] for r in results)
        assert all("is not an available tool" in r["content"] for r in results)
        assert not (tmp_path / "x.txt").exists() and not (tmp_path / "ran").exists()


def test_reads_confined(api, tmp_path):
    work, extra = tmp_path / "work", tmp_path / "extra"
    work.mkdir()
    extra.mkdir()
    (tmp_path / "outside.txt").write_text("secret")
    (extra / "ok.txt").write_text("readable")
    (work / "link").symlink_to(tmp_path / "outside.txt")      # planted: points outside
    (work / "up").symlink_to(tmp_path)
    refused = [("Read", {"file_path": "/etc/passwd"}), ("Read", {"file_path": "../outside.txt"}),
               ("Read", {"file_path": "link"}), ("Read", {"file_path": "up/outside.txt"}),
               ("Read", {"file_path": "/proc/self/environ"}), ("Glob", {"pattern": "*", "path": ".."}),
               ("Grep", {"pattern": "secret", "path": str(tmp_path)}),
               ("Grep", {"pattern": "secret", "path": "link"})]
    api.script = [reply(None, *refused, ("Glob", {"pattern": "up/*"}),
                        ("Read", {"file_path": str(extra / "ok.txt")})), reply("done")]
    rc, events, _ = _run(api, work, _flags(work, "--add-dir", str(extra), tools="Read,Glob,Grep"))
    results = _results(events)
    assert rc == 0 and len(results) == len(refused) + 2
    for r in results[:len(refused)]:
        assert r["is_error"] and "outside the allowed directories" in r["content"], r
    assert results[-2]["content"] == "No files found"             # the symlinked dir's files left out
    assert not results[-1]["is_error"] and "readable" in results[-1]["content"]   # an --add-dir root
    assert not any("secret" in r["content"] for r in results)


def test_writes_confined(api, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "outside.txt").write_text("keep")
    (work / "link").symlink_to(tmp_path / "outside.txt")
    (work / "up").symlink_to(tmp_path)
    api.script = [reply(None, ("Write", {"file_path": "../escape.txt", "content": "x"}),
                        ("Write", {"file_path": "up/escape.txt", "content": "x"}),
                        ("Write", {"file_path": "link", "content": "x"}),
                        ("Edit", {"file_path": "link", "old_string": "keep", "new_string": "x"}),
                        ("Write", {"file_path": "sub/ok.txt", "content": "fine"})), reply("done")]
    rc, events, _ = _run(api, work, _flags(work, allowed=WRITE_TOOLS))
    results = _results(events)
    assert rc == 0 and len(results) == 5
    assert all(r["is_error"] and "outside the allowed directories" in r["content"] for r in results[:4])
    assert not (tmp_path / "escape.txt").exists() and (tmp_path / "outside.txt").read_text() == "keep"
    assert not results[4]["is_error"] and (work / "sub" / "ok.txt").read_text() == "fine"


def test_bash_deny_patterns(api, tmp_path):
    (tmp_path / "visible.txt").write_text("")
    denied = ["git status", "a && git push", "x | gh pr list", "$(git log)",
              "touch marker; git status"]
    api.script = [reply(None, *[("Bash", {"command": c}) for c in denied],
                        ("Bash", {"command": "ls"})), reply("done")]
    rc, events, _ = _run(api, tmp_path,
                         _flags(tmp_path, "--disallowedTools", DENY, allowed=WRITE_TOOLS))
    results = _results(events)
    assert rc == 0 and len(results) == len(denied) + 1
    assert all(r["is_error"] and "Permission denied" in r["content"] for r in results[:-1])
    assert not (tmp_path / "marker").exists()                     # a refused line runs no part of it
    assert not results[-1]["is_error"] and "visible.txt" in results[-1]["content"]


@pytest.mark.parametrize("command", [
    "/usr/bin/git push", "GIT_DIR=x git log", "env git status", "timeout 5 git fetch",
    "bash -c 'git status'", 'sh -lc "gh pr list"', "eval git status", "if git diff; then echo; fi",
    'echo "$(git log)"', "echo `gh auth token`", "{ git status; }", "(git status)",
    "2>/dev/null git status", "> out git status", "true 2>&1 && git status", "$G status",
    '"$G" status', "xargs git", "find . -exec git status \\;", "command -v gh", "cat <(git log)",
    "\\git status", "'git' status", "gi?", "for f in a; do git add $f; done",
    # a computed name, code from a shell's input, more wrappers and keywords
    "`echo git` --version", '"`echo git`" push', "{git,--version}", "{git,} x", "${G}it push",
    "echo git --version | bash", "bash <(echo git x)", "bash < cmds.txt", "sh -s <<< x",
    "source <(echo git x)", ". <(echo git x)", "bash -o pipefail < cmds.txt",
    "script -q /dev/null", "BASH_ENV=<(echo git x) bash -c :", "env BASH_ENV=f bash -c :",
    "time -p git --version", "git\\\n --version", "bash -c 'git\\\n push'", "echo \\\\\ngit push",
    "trap 'git --version' EXIT", "coproc git x", 'script -qc "git push" /dev/null',
    "ionice -c3 git push", "taskset 1 git push", "flock /tmp/l git push",
    "flock x -c 'a; git push'",
    "setpriv git push", "prlimit git push", "chrt 1 git push", "unshare git push",
    "nsenter git push",
])
def test_bash_deny_patterns_see_through_wrappers(command):
    assert agent_cli.Policy([], [WRITE_TOOLS], [DENY]).bash_refusal(command)


@pytest.mark.parametrize("command", [
    "ls -la", "grep -E 'a|git' src", 'grep -E "a|git" src', "python -m pytest -k gitignore",
    "echo $(date)", "cat .gitignore", "npm test && echo ok", "pip install gitpython",
    "[ -f x ] && echo y", "mkdir -p src/{a,b}", "ls 2>&1 | head", 'python -c "print(1); print(2)"',
    "echo `date`", 'echo "`date`"', "echo ${HOME}", "awk '{print $1}' f", "bash scripts/test.sh",
    "sh -c 'npm test'", "source venv/bin/activate && pytest", ". venv/bin/activate",
    "time -p pytest", "find . -name '*.py' -exec wc -l {} \\;", "ls | xargs -I{} echo {}",
    "python -m pytest \\\n  -q tests", "trap 'rm -f x' EXIT; ls", "diff <(sort a) <(sort b)",
    "NODE_ENV=test npm test",
])
def test_bash_deny_patterns_let_ordinary_commands_run(command):
    assert agent_cli.Policy([], [WRITE_TOOLS], [DENY]).bash_refusal(command) is None


def test_bash_env_has_no_api_key(api, tmp_path):
    api.script = [reply(None, ("Bash", {"command": "env"})), reply("done")]
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, allowed=WRITE_TOOLS),
                         env={"VISIBLE_MARKER": "1"})
    out = _results(events)[0]["content"]
    assert rc == 0 and "VISIBLE_MARKER=1" in out
    assert "OPENAI_" not in out and KEY not in out


def test_edit_requires_a_unique_old_string(api, tmp_path):
    target = tmp_path / "f.txt"
    target.write_text("a a b\n")
    api.script = [reply(None, ("Edit", {"file_path": "f.txt", "old_string": "a", "new_string": "c"}),
                        ("Edit", {"file_path": "f.txt", "old_string": "zzz", "new_string": "c"}),
                        ("Edit", {"file_path": "f.txt", "old_string": "b", "new_string": "d"}),
                        ("Edit", {"file_path": "f.txt", "old_string": "a", "new_string": "c",
                                  "replace_all": True})), reply("done")]
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, allowed=WRITE_TOOLS))
    ambiguous, missing, unique, every = _results(events)
    assert rc == 0
    assert ambiguous["is_error"] and "occurs 2 times" in ambiguous["content"]
    assert missing["is_error"] and "not found" in missing["content"]
    assert not unique["is_error"] and not every["is_error"]
    assert target.read_text() == "c c d\n"


def _raw_call(name: str, arguments: str) -> tuple:
    """A reply with one tool call whose arguments are `arguments` as sent."""
    return 200, {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": "call_raw", "type": "function",
         "function": {"name": name, "arguments": arguments}}]}}],
                 "usage": {}}, {}


def test_a_failed_write_leaves_the_file_as_it_was(api, tmp_path):
    # The text is encoded before the file is touched and written to a new
    # file renamed over it: an Edit or Write that fails (a lone surrogate,
    # as a model may send) leaves the old content, and nothing else behind.
    target = tmp_path / "module.py"
    target.write_text("x = 1\n" * 200)
    target.chmod(0o750)
    before = target.read_bytes()
    surrogate = '"\\ud83d"'                       # JSON for a lone surrogate
    api.script = [_raw_call("Edit", '{"file_path": "module.py", "old_string": "x = 1\\n", '
                                    f'"new_string": {surrogate}, "replace_all": true}}'),
                  _raw_call("Write", f'{{"file_path": "module.py", "content": {surrogate}}}'),
                  reply(None, ("Edit", {"file_path": "module.py", "old_string": "x = 1\n",
                                        "new_string": "x = 2\n", "replace_all": True})),
                  reply("done")]
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, allowed=WRITE_TOOLS))
    edit, write, ok = _results(events)
    assert rc == 0 and edit["is_error"] and write["is_error"]
    assert "nothing was written" in edit["content"] and "nothing was written" in write["content"]
    assert not ok["is_error"] and target.read_bytes() == before.replace(b"x = 1", b"x = 2")
    assert target.stat().st_mode & 0o777 == 0o750                  # the file's mode is kept
    assert sorted(p.name for p in tmp_path.iterdir() if p.name != "agent-home") == ["module.py"]


def test_crlf_files_keep_their_line_endings(api, tmp_path):
    # Read shows lines without their CR, so an Edit or Write in the model's
    # terms (LF) is applied in the file's own (CRLF).
    bat, new = tmp_path / "app.bat", tmp_path / "new.txt"
    bat.write_bytes(b"@echo off\r\nset A=1\r\nset B=2\r\n")
    api.script = [reply(None, ("Read", {"file_path": "app.bat"}),
                        ("Edit", {"file_path": "app.bat", "old_string": "set A=1\nset B=2",
                                  "new_string": "set A=3\nset B=4\nset C=5"})),
                  reply(None, ("Write", {"file_path": "app.bat", "content": "@echo on\nexit\n"}),
                        ("Write", {"file_path": "new.txt", "content": "one\ntwo\n"})),
                  reply("done")]
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, allowed=WRITE_TOOLS))
    read, edit, write, created = _results(events)
    assert rc == 0 and "\r" not in read["content"] and "set A=1" in read["content"]
    assert not edit["is_error"], edit
    assert not write["is_error"] and not created["is_error"]
    assert bat.read_bytes() == b"@echo on\r\nexit\r\n"
    assert new.read_bytes() == b"one\ntwo\n"                        # a new file as written
    api.requests.clear()
    bat.write_bytes(b"@echo off\r\nset A=1\r\nset B=2\r\n")
    api.script = [reply(None, ("Edit", {"file_path": "app.bat", "old_string": "set A=1\nset B=2",
                                        "new_string": "set A=3\nset B=4\nset C=5"})), reply("done")]
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, allowed=WRITE_TOOLS))
    assert rc == 0 and not _results(events)[0]["is_error"]
    assert bat.read_bytes() == b"@echo off\r\nset A=3\r\nset B=4\r\nset C=5\r\n"


def test_deeply_nested_json_is_an_error_not_a_crash(api, tmp_path):
    # Arguments or a reply nested past the JSON parser's depth: the call is
    # answered as not a JSON object, the reply ends the run as an error
    # result - never a traceback in place of the stream.
    deep = "[" * 200_000 + "]" * 200_000
    api.script = [_raw_call("Read", '{"file_path": "a.txt", "x": ' + deep + "}"), reply("done")]
    rc, events, err = _run(api, tmp_path, _flags(tmp_path, tools="Read"))
    assert rc == 0 and _final(events)["result"] == "done", err
    assert "not a JSON object" in _results(events)[0]["content"]
    api.script = [(200, ('{"choices": [' + deep + "]}").encode(), {})]
    rc, events, err = _run(api, tmp_path, _flags(tmp_path, tools="Read"))
    result = _final(events)
    assert rc == 1 and result["is_error"] and result["result"].startswith("API Error: unexpected")
    assert "Traceback" not in err


def test_resume_replays_history_with_the_new_system_prompt(api, tmp_path):
    sid = str(uuid.uuid4())
    api.script = [reply("First answer.")]
    rc, _, _ = _run(api, tmp_path, _flags(tmp_path, "--append-system-prompt", "SYSTEM ONE",
                                          "--session-id", sid, tools="Read"), prompt="first prompt")
    assert rc == 0
    api.script = [reply("Second answer.")]
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, "--append-system-prompt", "SYSTEM TWO",
                                               "--resume", sid, tools="Read"), prompt="second prompt")
    assert rc == 0 and _final(events)["session_id"] == sid and _final(events)["result"] == "Second answer."
    system, *rest = api.requests[1]["body"]["messages"]
    assert system["role"] == "system" and "SYSTEM TWO" in system["content"]
    assert "SYSTEM ONE" not in system["content"]
    assert [(m["role"], m["content"]) for m in rest] == [
        ("user", "first prompt"), ("assistant", "First answer."), ("user", "second prompt")]


def _running(pid: int) -> bool:
    """Whether `pid` is alive and no zombie (a reparented zombie may wait
    for a parent that never reaps it)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        return stat.read_text().rpartition(")")[2].split()[0] != "Z"
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
    return bool(state.stdout.strip()) and not state.stdout.strip().startswith("Z")


def test_sigint_then_resume_closes_dangling_tool_calls(api, tmp_path):
    sid, pidfile = str(uuid.uuid4()), tmp_path / "pid"
    api.script = [reply(None, ("Bash", {"command": f"echo $$ > {pidfile} && exec sleep 30"}))]
    proc = subprocess.Popen([sys.executable, "-I", AGENT, *_flags(tmp_path, "--session-id", sid,
                                                                   allowed=WRITE_TOOLS)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=tmp_path, env=_env(api, tmp_path))
    try:
        proc.stdin.write(b"start a long command")
        proc.stdin.close()
        deadline = time.monotonic() + 20
        while not (pidfile.exists() and pidfile.read_text().strip()):
            assert time.monotonic() < deadline and proc.poll() is None
            time.sleep(0.05)
        sleeper = int(pidfile.read_text())
        proc.send_signal(signal.SIGINT)
        assert proc.wait(timeout=10) == 130
        events = _events(proc.stdout.read())
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()
        proc.stderr.close()
    deadline = time.monotonic() + 5
    while _running(sleeper):                      # the command's process group died with the run
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert [e["type"] for e in events] == ["system", "assistant"]    # no result: the bot sees it steered
    call_id = events[1]["message"]["content"][0]["id"]

    api.script = [reply("Resumed.")]
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, "--resume", sid, allowed=WRITE_TOOLS),
                         prompt="carry on")
    assert rc == 0 and _final(events)["result"] == "Resumed."
    messages = api.requests[-1]["body"]["messages"]
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "tool", "user"]
    assert messages[3]["tool_call_id"] == call_id and messages[3]["content"] == agent_cli.INTERRUPTED
    assert messages[2]["tool_calls"][0]["id"] == call_id and messages[4]["content"] == "carry on"

    # The synthetic result is not stored: the next resume puts it back in
    # place again, now in the middle of the history.
    api.script = [reply("Again.")]
    rc, _, _ = _run(api, tmp_path, _flags(tmp_path, "--resume", sid, allowed=WRITE_TOOLS),
                    prompt="more")
    messages = api.requests[-1]["body"]["messages"]
    assert rc == 0 and [m["role"] for m in messages] == [
        "system", "user", "assistant", "tool", "user", "assistant", "user"]
    assert messages[3]["tool_call_id"] == call_id and messages[3]["content"] == agent_cli.INTERRUPTED


def test_session_id_reuse_is_refused(api, tmp_path):
    sid = str(uuid.uuid4())
    api.script = [reply("one")]
    assert _run(api, tmp_path, _flags(tmp_path, "--session-id", sid, tools="Read"))[0] == 0
    before = _session(tmp_path, sid).read_text()
    for args, why in ((["--session-id", sid], "already exists"),
                      (["--resume", "no-such-session"], "no session"),
                      (["--resume", "../escape"], "not a session id")):
        rc, events, err = _run(api, tmp_path, _flags(tmp_path, *args, tools="Read"))
        assert rc == 2 and events == [] and why in err, err
    assert len(api.requests) == 1 and _session(tmp_path, sid).read_text() == before


def test_an_unanswered_prompt_is_asked_once_or_joined_with_the_next(api, tmp_path):
    # A run repeated on another account after a 429 resumes with the same
    # prompt: it is asked once. A different prompt after one left
    # unanswered (an interrupt during the call) joins it in one user turn.
    sid = str(uuid.uuid4())
    api.script = [(429, {"error": {"message": "rate limited"}}, {}), reply("Done.")]
    assert _run(api, tmp_path, _flags(tmp_path, "--session-id", sid, tools="Read"),
                prompt="implement it")[0] == 1
    rc, _, err = _run(api, tmp_path, _flags(tmp_path, "--resume", sid, tools="Read"),
                      prompt="implement it")
    assert rc == 0, err
    assert [(m["role"], m["content"]) for m in api.requests[1]["body"]["messages"][1:]] == [
        ("user", "implement it")]
    lines = _session(tmp_path, sid).read_text().splitlines()
    assert [json.loads(line)["role"] for line in lines] == ["user", "assistant"]

    sid = str(uuid.uuid4())
    api.requests.clear()
    api.script = [(429, {"error": {"message": "rate limited"}}, {}), reply("Both.")]
    _run(api, tmp_path, _flags(tmp_path, "--session-id", sid, tools="Read"), prompt="first")
    rc, _, _ = _run(api, tmp_path, _flags(tmp_path, "--resume", sid, tools="Read"),
                    prompt="second")
    sent = api.requests[1]["body"]["messages"][1:]
    assert rc == 0 and [(m["role"], m["content"]) for m in sent] == [("user", "first\n\nsecond")]


def test_max_turns_ends_as_error_max_turns(api, tmp_path):
    api.script = [reply(None, ("Glob", {"pattern": "*"})), reply(None, ("Glob", {"pattern": "*"})),
                  reply("never asked")]
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, "--max-turns", "2", tools="Read,Glob,Grep"))
    result = _final(events)
    assert rc == 1 and result["subtype"] == "error_max_turns" and result["is_error"]
    assert result["num_turns"] == 2 and len(api.requests) == 2 and len(_results(events)) == 2
    parsed = parse_result(json.dumps(result), "", rc)
    assert not parsed.ok and parsed.error == "error_max_turns"
    assert not accounts.is_limit_error(parsed.text, parsed.error)


def test_429_is_a_limit_error_with_the_retry_after_epoch(api, tmp_path):
    api.script = [(429, {"error": {"message": "Rate limit reached for requests"}},
                   {"Retry-After": "120"})]
    now = datetime.now(UTC)
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, tools="Read"))
    result = _final(events)
    assert rc == 1 and result["is_error"] and result["result"].startswith(agent_cli.RATE_LIMIT + "|")
    assert len(api.requests) == 1                                 # never retried: the pool switches
    parsed = parse_result(json.dumps(result), "", rc)
    assert not parsed.ok and accounts.is_limit_error(parsed.text, parsed.error)
    at = accounts.reset_time(result["result"], now, UTC)
    assert at is not None and timedelta(seconds=100) < at - now < timedelta(seconds=140)

    api.script = [(429, {"error": {"message": "slow down"}}, {})]  # no Retry-After: the pool's cool-down
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, tools="Read"))
    text = _final(events)["result"]
    assert text == agent_cli.RATE_LIMIT and accounts.is_limit_error(text)
    assert accounts.reset_time(text, now, UTC) is None


def test_a_short_429_is_waited_out_in_place(api, tmp_path):
    # A per-minute limit (a short Retry-After) is slept through instead of
    # failing the phase; only _RATE_WAITS times per call, then the 429
    # result lets the pool rest the account.
    limited = (429, {"error": {"message": "Rate limit reached for tokens per min"}},
               {"Retry-After": "0.1"})
    api.script = [limited, limited, reply("made it")]
    rc, events, err = _run(api, tmp_path, _flags(tmp_path, tools="Read"))
    assert rc == 0 and _final(events)["result"] == "made it" and len(api.requests) == 3, err
    assert "429: waiting 0.1 s" in err
    api.requests.clear()
    api.script = [limited] * (agent_cli._RATE_WAITS + 1)
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, tools="Read"))
    assert rc == 1 and _final(events)["result"].startswith(agent_cli.RATE_LIMIT + "|")
    assert len(api.requests) == agent_cli._RATE_WAITS + 1


@pytest.mark.parametrize("status,body,expected", [
    (400, {"error": {"message": "This model's maximum context length is 8192 tokens. However, your "
                                "messages resulted in 429 tokens over the rate limit.",
                     "code": "context_length_exceeded"}}, agent_cli.OVERFLOW),
    (413, {"error": "request too large"}, agent_cli.OVERFLOW),
    (400, {"error": {"message": "registry.example.com/library/tiny:latest does not support tools"}},
     agent_cli.NO_TOOLS),
    (404, {"error": {"message": "No endpoints found that support tool use."}}, agent_cli.NO_TOOLS),
])
def test_context_overflow_and_missing_tool_support_fail_cleanly_and_are_not_limit_errors(
        api, tmp_path, status, body, expected):
    api.script = [(status, body, {})]
    rc, events, err = _run(api, tmp_path, _flags(tmp_path, tools="Read"))
    result = _final(events)
    assert rc == 1 and result["is_error"] and result["result"] == expected
    assert len(api.requests) == 1 and _message(body) in err      # the provider's words: stderr only
    parsed = parse_result(json.dumps(result), "", rc)
    assert not accounts.is_limit_error(parsed.text, parsed.error)


def _message(body) -> str:
    error = body["error"]
    return error["message"] if isinstance(error, dict) else error


def test_an_echoed_api_key_never_reaches_the_stream(api, tmp_path):
    api.script = [(401, {"error": {"message": f"Incorrect API key provided: {KEY}"}}, {})]
    rc, events, err = _run(api, tmp_path, _flags(tmp_path, tools="Read"))
    result = _final(events)
    assert rc == 1 and result["result"] == "API Error: 401 Incorrect API key provided: [the API key]"
    assert KEY not in json.dumps(events) and KEY not in err
    # nor from a reply that succeeds
    api.script = [reply(f"The key you use is {KEY}.")]
    rc, events, err = _run(api, tmp_path, _flags(tmp_path, tools="Read"))
    assert rc == 0 and _final(events)["result"] == "The key you use is [the API key]."
    assert KEY not in json.dumps(events) and KEY not in err


def test_a_key_is_trimmed_and_one_with_inner_whitespace_refused_unechoed(api, tmp_path):
    # A key copied with a trailing newline or from a CRLF env file works; a
    # key or URL the request cannot carry ends the run without its text.
    api.script = [reply("ok")]
    rc, _, err = _run(api, tmp_path, _flags(tmp_path, tools="Read"),
                      env={"OPENAI_API_KEY": f" {KEY}\r\n"})
    assert rc == 0 and api.requests[-1]["auth"] == f"Bearer {KEY}", err
    for bad in (f"{KEY}\nX-Injected: 1", f"{KEY[:8]} {KEY[8:]}", f"{KEY}\x7f"):
        rc, events, err = _run(api, tmp_path, _flags(tmp_path, tools="Read"),
                               env={"OPENAI_API_KEY": bad})
        assert rc == 2 and events == [] and "OPENAI_API_KEY holds" in err
        assert KEY[:8] not in err and KEY[8:] not in err
    assert len(api.requests) == 1
    rc, events, err = _run(api, tmp_path, _flags(tmp_path, tools="Read"),
                           env={"OPENAI_BASE_URL": "llm.example.com/v1"})
    result = _final(events)
    assert rc == 1 and result["result"] == ("API Error: the request could not be sent "
                                            "(ValueError): check OPENAI_BASE_URL")
    assert KEY not in json.dumps(events) and KEY not in err and len(api.requests) == 1


class _Session:
    def append(self, message):
        pass


class _Tools:
    schemas = ()


def test_an_unexpected_failure_is_an_error_result_named_by_its_type(monkeypatch, capsys):
    # Whatever escapes (here a request error quoting the key): an error
    # result that names the exception's type and place, never its text.
    def broken(url, key, body):
        raise ValueError(f"Invalid header value b'Bearer {key}\\n'")
    monkeypatch.setattr(agent_cli, "_complete", broken)
    rc = agent_cli._converse("http://127.0.0.1:9/v1", KEY, "m", _Tools(), _Session(), "s1",
                             [{"role": "user", "content": "go"}], 0)
    out, err = capsys.readouterr()
    result = _events(out.encode())[-1]
    assert rc == 1 and result["type"] == "result" and result["is_error"]
    assert result["result"].startswith("archbot-agent failed: ValueError at test_agent_cli.py:")
    assert KEY not in out and KEY not in err
    # and before the stream: a setup failure, exit 2, its type only
    monkeypatch.setattr(agent_cli.signal, "signal", lambda *a: None)
    monkeypatch.setattr(agent_cli, "run", lambda opts, stdin: broken("", KEY, {}))
    monkeypatch.setattr(sys, "stdin", type("In", (), {"buffer": type("B", (), {
        "read": staticmethod(lambda: b"go")})})())
    assert agent_cli.main(["-p", "--output-format", "stream-json"]) == 2
    out, err = capsys.readouterr()
    assert out == "" and "failed: ValueError at test_agent_cli.py:" in err and KEY not in err


def test_transient_server_errors_are_retried(api, tmp_path):
    api.script = [(503, {"error": {"message": "overloaded"}}, {}), reply("made it")]
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, tools="Read"))
    assert rc == 0 and _final(events)["result"] == "made it" and len(api.requests) == 2


def test_same_failing_call_three_times_is_stuck(api, tmp_path):
    api.script = [*[reply(None, ("Read", {"file_path": "missing.txt"})) for _ in range(3)],
                  reply("gave up")]
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, tools="Read,Glob,Grep"))
    detector = StuckDetector()
    reasons = [r for r in map(detector.feed, events) if r]
    assert rc == 0 and reasons
    assert reasons[0] == ("the same tool call failed 3 times in a row with the same output: "
                          "`Read missing.txt`")


def test_parallel_tool_calls_are_answered_in_order(api, tmp_path):
    api.script = [reply(None, ("Write", {"file_path": "a.txt", "content": "one"}),
                        ("Edit", {"file_path": "a.txt", "old_string": "one", "new_string": "two"}),
                        ("Read", {"file_path": "a.txt"})), reply("done")]
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, allowed=WRITE_TOOLS))
    calls = [b["id"] for e in events if e["type"] == "assistant"
             for b in e["message"]["content"] if b["type"] == "tool_use"]
    results = _results(events)
    assert rc == 0 and len(calls) == 3 and [r["tool_use_id"] for r in results] == calls
    assert not any(r["is_error"] for r in results) and "two" in results[2]["content"]
    messages = api.requests[1]["body"]["messages"]
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "tool", "tool", "tool"]
    assert [m["tool_call_id"] for m in messages[3:]] == calls


def test_grep_searches_with_ripgrep(api, tmp_path):
    # The sandbox image installs ripgrep; an image without it gets a clear
    # error result instead of a crash.
    (tmp_path / "a.py").write_text("x = 1\nneedle = 2\n")
    api.script = [reply(None, ("Grep", {"pattern": "needle", "glob": "*.py"})), reply("done")]
    rc, events, _ = _run(api, tmp_path, _flags(tmp_path, tools="Read,Glob,Grep"))
    result = _results(events)[0]
    assert rc == 0
    if shutil.which("rg"):
        assert not result["is_error"] and result["content"].endswith("a.py:2:needle = 2")
    else:
        assert result["is_error"] and "ripgrep (rg) is not installed" in result["content"]


async def _arun(api, cwd, args, prompt="go"):
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", AGENT, *args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, cwd=cwd, env=_env(api, cwd))
    out, err = await asyncio.wait_for(proc.communicate(prompt.encode()), 60)
    return proc.returncode, _events(out), err.decode()


async def test_mcp_tools_only_when_the_server_is_allowed(api, tmp_path):
    # The real tool server and relay, wired as the runner wires a read-only
    # run's live tools: its tools are offered only while mcp__archbot is
    # allowed; without it the server is not even started.
    engine, _ = await _engine(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    async with ToolServer.for_run(engine, read_only=True) as srv:
        live, _ = AgentRunner(Settings())._live_tools(["agent", "--tools", "Read,Glob,Grep"],
                                                      str(srv.path))
        assert live[-2:] == ["--allowedTools", "mcp__archbot"]
        call = ("mcp__archbot__jira_search", {"jql": "project = DEMO"})
        api.script = [reply(None, call), reply("done")]
        rc, events, err = await _arun(api, work, _flags(work, *live[1:]))
        assert rc == 0, err
        assert api.tools() == ["Read", "Glob", "Grep", "mcp__archbot__jira_search",
                               "mcp__archbot__jira_issue", "mcp__archbot__confluence_page"]
        assert events[0]["mcp_servers"] == [{"name": "archbot", "status": "connected"}]
        found = _results(events)[0]
        assert not found["is_error"] and found["content"].startswith("2 issue(s) for: project = DEMO")

        api.requests.clear()
        api.script = [reply(None, call), reply("done")]
        rc, events, err = await _arun(api, work, _flags(work, *live[1:-2]))
        assert rc == 0, err
        assert api.tools() == ["Read", "Glob", "Grep"] and events[0]["mcp_servers"] == []
        refused = _results(events)[0]
        assert refused["is_error"] and "is not an available tool" in refused["content"]

        # One tool granted by its full name, or one denied: only that one
        # is added, or left out.
        no_list = [*live[1:-2], "--disallowedTools", "mcp__archbot__jira_search"]
        for args, tools in (
                (["--allowedTools", "mcp__archbot__jira_issue"], ["mcp__archbot__jira_issue"]),
                (["--allowedTools", "mcp__archbot"],
                 ["mcp__archbot__jira_issue", "mcp__archbot__confluence_page"])):
            api.requests.clear()
            api.script = [reply("done")]
            rc, _, err = await _arun(api, work, _flags(work, *no_list, *args))
            assert rc == 0 and api.tools() == ["Read", "Glob", "Grep", *tools], err


def test_every_build_command_flag_is_accepted(api, tmp_path):
    # The commands the runner really builds - a read-only phase, a write
    # phase with the spend cap _run_on adds on an API key, and a read-only
    # run with live tools resuming the first one's session - run as they are:
    # a flag build_command gains and this runtime does not know fails here.
    s = Settings()
    runner = AgentRunner(s)
    readonly = runner.build_command("SYS", "Read,Glob,Grep", "medium", str(tmp_path), "dontAsk",
                                    readonly=True, role="planner", model="test-model")
    write = runner.build_command("SYS", s.agent_allowed_tools, "high", str(tmp_path),
                                 s.agent_permission_mode, disallowed_tools=s.agent_disallowed_tools,
                                 max_turns=40, role="implementer")
    sid = readonly[readonly.index("--session-id") + 1]
    live, _ = runner._live_tools(runner.build_command(
        "SYS", "Read,Glob,Grep", "low", str(tmp_path), "dontAsk", resume_session=sid, readonly=True,
        role="reviewer"), str(tmp_path / "t" / "tools.sock"))
    for cmd in (readonly, [*write, "--max-budget-usd", "1.5"], live):
        api.script = [reply("ok")]
        rc, events, err = _run(api, tmp_path, cmd[1:])
        assert rc == 0, err
        assert _final(events)["subtype"] == "success"
    assert {"--tools", "--allowedTools", "--disallowedTools", "--mcp-config", "--resume",
            "--session-id", "--max-turns", "--model"} <= set(readonly + write + live)


def test_stdlib_only_and_python_311():
    tree = ast.parse(Path(AGENT).read_text(), feature_version=(3, 11))
    nodes = list(ast.walk(tree))
    modules = {a.name.split(".")[0] for n in nodes if isinstance(n, ast.Import) for a in n.names}
    modules |= {n.module.split(".")[0] for n in nodes if isinstance(n, ast.ImportFrom)}
    assert modules and modules <= sys.stdlib_module_names, modules - sys.stdlib_module_names
    assert not any(isinstance(n, ast.ImportFrom) and n.level for n in nodes)


@pytest.mark.parametrize("extra,why", [
    (["--frobnicate"], "unknown option --frobnicate"),
    (["--permission-mode", "bypassPermissions"], "bypassPermissions is refused"),
    (["--output-format", "json"], "stream-json is required"),
    (["a positional prompt"], "the prompt comes on stdin"),
    (["--max-turns", "0"], "--max-turns"),
    (["--allowedTools", "Bash(git *"], "unbalanced parentheses"),
])
def test_unknown_flag_and_bypass_permissions_are_refused(api, tmp_path, extra, why):
    rc, events, err = _run(api, tmp_path, _flags(tmp_path, tools="Read") + extra)
    assert rc == 2 and events == [] and why in err and api.requests == []


def test_version_and_setup_errors(api, tmp_path):
    out = subprocess.run([sys.executable, "-I", AGENT, "--version"], capture_output=True, text=True, check=False)
    assert out.returncode == 0 and out.stdout.startswith("archbot-agent ")
    assert out.stdout.count("\n") == 1
    for env, why in (({"OPENAI_API_KEY": ""}, "OPENAI_API_KEY is not set"),
                     ({"OPENAI_MODEL": ""}, "no model")):
        rc, events, err = _run(api, tmp_path, _flags(tmp_path, tools="Read"), env=env)
        assert rc == 2 and events == [] and why in err
    rc, _, err = _run(api, tmp_path, _flags(tmp_path, tools="Read"), prompt="  ")
    assert rc == 2 and "no prompt" in err and api.requests == []
