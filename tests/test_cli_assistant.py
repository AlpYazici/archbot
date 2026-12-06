"""The Assistant from the CLI (client.py → /api/assistant): `archbot ask "…"`
opens a thread, shows the run's steps dimmed, prints the answer and each
proposed action — confirmed with y/N on a terminal, otherwise left pending;
`archbot assistant chat` goes on in one thread; `archbot assistant threads`
lists them. Against a canned API with a scripted event stream."""

import json

import httpx
import pytest
from test_cli_attach import _sse
from test_cli_client import TOKEN, URL
from typer.testing import CliRunner

from archbot import cli, client
from archbot.config import Settings

TID = "t1"
runner = CliRunner()


def _m(i: int, role: str, kind: str, text: str, thread: str = TID, **data) -> dict:
    return {"id": i, "ts": f"2026-10-18T08:00:{i:02d}+00:00", "job_id": None, "thread_id": thread,
            "run_id": None if role == "human" else "r1", "seq": i, "role": role, "kind": kind,
            "text": text, "data": data}


def _event(m: dict) -> dict:
    return {"type": "message", "thread_id": m["thread_id"], "job_id": None, "message": m}


def _action(i: int, action_id: str, words: str) -> dict:
    m = _m(i, "agent", "action", f"Proposed: {words}")
    m["data"] = {"action_id": action_id, "kind": "approve", "job_id": "10001:api", "text": "",
                 "status": "pending"}
    return m


class Api:
    """A canned API: each /api/events connection takes the next of
    `connects` — (messages recorded meanwhile, the stream body); once they
    run out the stream raises Ctrl-C."""

    def __init__(self, conversation=()):
        self.conversation = list(conversation)
        self.connects: list = []
        self.routes: dict = {"POST /api/assistant/threads": {"id": TID}}
        self.seen: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.seen.append(req)
        if req.url.path == "/api/events":
            if not self.connects:
                raise KeyboardInterrupt()
            recorded, body = self.connects.pop(0)
            self.conversation += recorded
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)
        if req.method == "GET" and req.url.path == f"/api/assistant/threads/{TID}/messages":
            after = int(req.url.params["after"])
            return httpx.Response(200, json=[m for m in self.conversation if m["id"] > after])
        out = self.routes.get(f"{req.method} {req.url.path}", (404, {"detail": "not found"}))
        status, body = out if isinstance(out, tuple) else (200, out)
        return httpx.Response(status, json=body)

    def posted(self) -> list:
        return [(r.url.path, json.loads(r.content) if r.content else None) for r in self.seen
                if r.method == "POST"]


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("ARCHBOT_API_TOKEN", TOKEN)
    monkeypatch.setenv("ARCHBOT_URL", URL)
    monkeypatch.setattr(client, "RECONNECT_SECONDS", 0.01)

    def make(conversation=()) -> Api:
        srv = Api(conversation)
        real = client.Client
        monkeypatch.setattr(client, "Client", lambda: real(transport=httpx.MockTransport(srv)))
        return srv
    return make


def _run(*args, input=None):
    r = runner.invoke(cli.app, list(args), input=input)
    assert TOKEN not in r.output and TOKEN not in (r.stderr or "")
    return r


def _answered(n: int = 1, actions=()) -> tuple[list, str]:
    """The run of question `n`: recorded before the stream opens, the
    proposals arriving live (with another thread's message in between)."""
    recorded = [_m(n, "human", "ask", "what waits?", origin="cli"),
                _m(n + 1, "agent", "tool_use", "Read /factory/FACTORY.md", phase="assistant"),
                _m(n + 2, "system", "status", "Proposed action dropped: merge K-1: unknown action"),
                _m(n + 3, "agent", "answer", "K-1 waits at the gate.", phase="assistant", ask=n,
                   actions=[a["data"]["action_id"] for a in actions])]
    other = _m(99, "agent", "answer", "another thread", thread="t2", ask=1)
    return recorded, _sse(_event(other), *(_event(a) for a in actions))


def test_ask_prints_the_answer_and_leaves_proposals_pending(api):
    srv = api()
    action = _action(5, "a1", "approve the plan of DEMO-1 (api)")
    srv.connects = [_answered(1, [action])]
    r = _run("ask", "what waits?")
    assert r.exit_code == 0, r.output
    assert r.stdout.splitlines() == [
        "K-1 waits at the gate.", "Proposed: approve the plan of DEMO-1 (api)",
        "  pending — confirm or dismiss it in the dashboard (action a1)"]
    for part in ("(→ Read /factory/FACTORY.md)", "(Proposed action dropped: merge K-1: unknown action)",
                 "(thread t1 · go on with `archbot assistant chat --thread t1`)"):
        assert part in r.stderr, part
    assert srv.posted() == [("/api/assistant/threads", {"text": "what waits?"})]   # nothing confirmed
    assert srv.seen[0].headers["x-archbot-client"] == "cli"


def test_ask_confirms_on_a_terminal(api, monkeypatch):
    monkeypatch.setattr(cli.assistant, "_interactive", lambda: True)
    srv = api()
    actions = [_action(5, "a1", "approve the plan of DEMO-1 (api)"),
               _action(6, "a2", "stop DEMO-2 (api)")]
    srv.connects = [_answered(1, actions)]
    srv.routes["POST /api/assistant/actions/a1/confirm"] = {"ok": True,
                                                           "result": "approval queued for DEMO-1"}
    r = _run("ask", "what waits?", input="y\nn\n")
    assert r.exit_code == 0, r.output
    assert "  done: approval queued for DEMO-1" in r.stdout
    assert "  pending — confirm or dismiss it in the dashboard (action a2)" in r.stdout
    assert [p for p, _ in srv.posted()] == ["/api/assistant/threads",
                                            "/api/assistant/actions/a1/confirm"]


def test_ask_without_an_answer_exits_1(api):
    srv = api()
    srv.connects = [([_m(1, "human", "ask", "q", origin="cli"),
                      _m(2, "system", "status", "Not answering now: the factory is paused.", ask=1)],
                     _sse())]
    r = _run("ask", "q")
    assert r.exit_code == 1 and "error: Not answering now: the factory is paused." in r.stderr
    srv.routes["POST /api/assistant/threads"] = (401, {"detail": "API token required"})
    r = _run("ask", "q")
    assert r.exit_code == 1 and "401 unauthorized" in r.stderr


def test_chat_goes_on_in_one_thread(api):
    history = [_m(1, "human", "ask", "what waits?", origin="web"),
               _m(2, "agent", "tool_use", "Read FACTORY.md", phase="assistant", agent="assistant"),
               _m(3, "agent", "answer", "K-1 waits.", phase="assistant", agent="assistant", ask=1,
                  actions=[])]
    srv = api(history)
    srv.routes[f"POST /api/assistant/threads/{TID}/messages"] = {"ok": True}
    srv.connects = [([_m(4, "human", "ask", "and then?", origin="cli"),
                      _m(5, "agent", "answer", "Then K-2.", phase="assistant", ask=4, actions=[])],
                     _sse())]
    r = _run("assistant", "chat", "--thread", TID, input="and then?\n\n")
    assert r.exit_code == 0, r.output
    assert "human/web" in r.stdout and "answer: K-1 waits." in r.stdout
    assert "Read FACTORY.md" not in r.stdout                         # steps of the past left out
    assert r.stdout.rstrip().endswith("Then K-2.")
    assert srv.posted() == [(f"/api/assistant/threads/{TID}/messages", {"text": "and then?"})]
    # The answer was awaited from the last message seen, not from the start.
    assert [q.url.params.get("after") for q in srv.seen if q.url.path.endswith("/messages")
            and q.method == "GET"][-1] == "3"


def test_ask_picks_the_model(api):
    srv = api()
    srv.connects = [_answered(1)]
    r = _run("ask", "--model", "opus", "what waits?")
    assert r.exit_code == 0, r.output
    assert srv.posted() == [("/api/assistant/threads", {"text": "what waits?", "model": "opus"})]


def test_chat_picks_the_model(api):
    srv = api()
    srv.routes[f"POST /api/assistant/threads/{TID}/messages"] = {"ok": True}
    srv.connects = [([_m(1, "human", "ask", "and then?", origin="cli"),
                      _m(2, "agent", "answer", "Then K-2.", phase="assistant", ask=1, actions=[])],
                     _sse())]
    r = _run("assistant", "chat", "--thread", TID, "-m", "fable", input="and then?\n")
    assert r.exit_code == 0, r.output
    assert srv.posted() == [(f"/api/assistant/threads/{TID}/messages",
                             {"text": "and then?", "model": "fable"})]


def test_a_model_outside_the_list_or_for_a_job_is_a_usage_error(api):
    srv = api()
    for args in (["ask", "--model", "gpt-5", "q"], ["ask", "--job", "K-1", "--model", "opus", "q"],
                 ["assistant", "chat", "--model", "haiku"]):
        r = _run(*args, input="")
        assert r.exit_code == 2, args                                   # a usage error, nothing sent
    assert srv.seen == []


def test_the_servers_runtime_decides_the_model_not_the_clients_settings(api, monkeypatch):
    # The CLI is a client of the server's runtime: a model the client's own
    # runtime setting would not offer still goes to a server that takes it,
    # and the server's refusal is shown.
    monkeypatch.setenv("ARCHBOT_AGENT_RUNTIME", "openai")
    monkeypatch.setattr(cli, "get_settings", lambda: Settings())
    srv = api()
    srv.connects = [_answered(1)]
    r = _run("ask", "--model", "opus", "what waits?")
    assert r.exit_code == 0, r.output
    assert srv.posted() == [("/api/assistant/threads", {"text": "what waits?", "model": "opus"})]
    srv.routes["POST /api/assistant/threads"] = (
        422, {"detail": "the openai runtime has no model choice"})
    r = _run("ask", "--model", "opus", "q", input="")
    assert r.exit_code == 1 and "the openai runtime has no model choice" in r.stderr


def test_chat_reports_a_busy_thread_and_goes_on(api):
    srv = api()
    srv.routes[f"POST /api/assistant/threads/{TID}/messages"] = (
        409, {"detail": "the Assistant is still answering in this thread"})
    r = _run("assistant", "chat", "--thread", TID, input="q\n")
    assert r.exit_code == 0
    assert "error: 409 the Assistant is still answering in this thread" in r.stderr
    assert _run("assistant", "chat", "--thread", "nope", input="").exit_code == 1


def test_threads(api):
    srv = api()
    srv.routes["GET /api/assistant/threads"] = [
        {"id": TID, "title": "what waits?", "origin": "cli", "created_at": "2026-10-18T08:00:00+00:00",
         "updated_at": "2026-10-18T08:00:00+00:00", "running": True}]
    r = _run("assistant", "threads")
    assert r.exit_code == 0 and r.stdout.splitlines()[0].split() == ["ID", "ORIGIN", "UPDATED", "TITLE"]
    assert "t1" in r.stdout and "cli (answering)" in r.stdout and "what waits?" in r.stdout
    assert json.loads(_run("assistant", "threads", "--json").stdout)[0]["id"] == TID
    srv.routes["GET /api/assistant/threads"] = []
    assert _run("assistant", "threads").stdout.strip() == "no threads"
