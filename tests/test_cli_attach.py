"""`archbot attach` and `archbot ask` (client.py): the conversation so far,
then live from the event stream with a catch-up on every (re)connect; typed
lines go to the agent through the ask endpoint (a live run is steered,
otherwise the job is asked); a one-shot ask waits for the answer to exactly
its question. Against a canned API with a scripted SSE stream, and the
routing end to end against the real app."""

import json
import threading

import httpx
import pytest
from test_cli_client import TOKEN, URL, _bridge, _job
from typer.testing import CliRunner

from archbot import cli, client

JOB = "10001:api"
runner = CliRunner()


def _msg(i: int, role: str, kind: str, text: str, job: str = JOB, **data) -> dict:
    return {"id": i, "ts": f"2026-10-18T08:00:{i:02d}+00:00", "job_id": job, "thread_id": None,
            "run_id": None if role == "human" else "r1", "seq": i, "role": role, "kind": kind,
            "text": text, "data": data}


def _event(m: dict) -> dict:
    return {"type": "message", "issue": "10001", "job": m["job_id"], "message": m}


def _sse(*events: dict) -> str:
    """A stream as the server sends it: `retry:` once subscribed, the events,
    a keepalive comment; then the connection ends."""
    return "retry: 3000\n\n" + "".join(f"data: {json.dumps(e)}\n\n" for e in events) + ": keepalive\n\n"


class Server:
    """A canned API. Each /api/events connection takes the next of
    `connects`: (messages the server recorded meanwhile, the stream body),
    an httpx.Response, or an exception to raise; once they run out, `after`
    is raised (Ctrl-C by default) — or, None, empty streams follow forever."""

    def __init__(self, conversation=()):
        self.conversation = list(conversation)
        self.connects: list = []
        self.after: BaseException | None = KeyboardInterrupt()
        self.routes: dict = {f"GET /api/jobs/{JOB}": _job()}
        self.seen: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.seen.append(req)
        if req.url.path == "/api/events":
            if not self.connects:
                if self.after is None:
                    return httpx.Response(200, text="retry: 3000\n\n")
                raise self.after
            nxt = self.connects.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            if isinstance(nxt, httpx.Response):
                return nxt
            recorded, body = nxt
            self.conversation += recorded
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)
        if req.url.path == f"/api/jobs/{JOB}/messages":
            after = int(req.url.params["after"])
            return httpx.Response(200, json=[m for m in self.conversation if m["id"] > after])
        out = self.routes.get(f"{req.method} {req.url.path}", (404, {"detail": "not found"}))
        status, body = out if isinstance(out, tuple) else (200, out)
        return httpx.Response(status, json=body)

    def posted(self) -> list:
        return [(r.url.path, json.loads(r.content)) for r in self.seen if r.method == "POST"]


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("ARCHBOT_API_TOKEN", TOKEN)
    monkeypatch.setenv("ARCHBOT_URL", URL)
    monkeypatch.setattr(client, "RECONNECT_SECONDS", 0.01)

    def make(conversation=()) -> Server:
        srv = Server(conversation)
        real = client.Client
        monkeypatch.setattr(client, "Client", lambda: real(transport=httpx.MockTransport(srv)))
        return srv
    return make


def _run(*args, input=None):
    r = runner.invoke(cli.app, list(args), input=input)
    assert TOKEN not in r.output and TOKEN not in (r.stderr or "")
    return r


def _in_order(text: str, *parts: str) -> None:
    at = [text.index(p) for p in parts]
    assert at == sorted(at), parts


# ---------------- attach ----------------

def test_attach_history_then_live_with_catch_up_on_every_connect(server):
    srv = server([
        _msg(1, "human", "ask", "why a file?", origin="cli"),
        _msg(2, "agent", "thinking", "Where would a flag live?", phase="ask", agent="planner"),
        _msg(3, "agent", "tool_use", "Bash pytest -q", phase="ask", agent="planner", tool="Bash"),
    ])
    result = _msg(4, "tool", "tool_result", "\n".join(f"line {i}" for i in range(10)), phase="ask")
    answer = _msg(5, "agent", "answer", "Because the flag\nis read at startup.", phase="ask",
                  agent="planner", ask=1)
    elsewhere = _msg(6, "agent", "text", "another job", job="2:web", phase="planning")
    missed = _msg(7, "system", "status", "No answer: busy", phase="ask", ask=1)
    srv.connects = [
        # recorded between the history and the subscription → the catch-up
        # brings it, its live copy is not printed twice
        ([result], _sse(_event(result), _event(answer), _event(elsewhere), {"type": "jobs"})),
        httpx.ConnectError("connection refused"),           # dropped: reconnect
        ([answer, missed], _sse()),                         # missed while away → caught up
    ]
    r = _run("attach", JOB, "--no-input")
    assert r.exit_code == 0, r.output                       # Ctrl-C ends it cleanly
    out = r.stdout
    _in_order(out, "DEMO-1  Title of DEMO-1  (10001:api, awaiting_approval)",
              "human/cli       ask: why a file?", "planner         thinking: Where would a flag live?",
              "→ Bash pytest -q", "-- live · Ctrl-C exits --", "← line 0", "line 2", "… 7 more line(s)",
              "answer: Because the flag", "status: No answer: busy")
    assert "line 3" not in out and "another job" not in out
    assert out.count("← line 0") == 1 and out.count("answer: Because") == 1
    head = out.splitlines()[next(i for i, ln in enumerate(out.splitlines()) if "answer: Because" in ln)]
    assert out.splitlines()[out.splitlines().index(head) + 1] == " " * head.index("answer:") + "is read at startup."
    assert "(the event stream ended — reconnecting)" in r.stderr
    assert f"(cannot reach {URL} (ConnectError)" in r.stderr
    afters = [q.url.params["after"] for q in srv.seen if q.url.path.endswith("/messages")]
    assert afters == ["0", "3", "5"]


def test_attach_stops_on_an_http_error_of_the_stream(server):
    srv = server()
    srv.connects = [httpx.Response(401, json={"detail": "API token required"})]
    r = _run("attach", JOB, "--no-input")
    assert r.exit_code == 1
    assert "error: 401 unauthorized — the server rejected ARCHBOT_API_TOKEN" in r.stderr


def test_attach_sends_typed_lines_and_shows_refusals(server):
    srv = server()
    srv.after = None                                        # the stream stays quiet
    srv.routes[f"POST /api/jobs/{JOB}/ask"] = (409, {"detail": "the job has no agent session to resume"})
    r = _run("attach", JOB, input="why a file?\n\n   \nand the docs?\n")
    assert r.exit_code == 0, r.output                       # Ctrl-D (end of input) exits
    assert "a typed line goes to the agent · Ctrl-D exits" in r.stdout
    assert srv.posted() == [(f"/api/jobs/{JOB}/ask", {"text": "why a file?"}),
                            (f"/api/jobs/{JOB}/ask", {"text": "and the docs?"})]
    assert r.stderr.count("error: 409 the job has no agent session to resume") == 2


@pytest.mark.parametrize("live, expected", [
    (False, [("ask", "why a file?", "cli")]),
    (True, [("announce", "cli", False), ("message", "why a file?", "cli")]),
])
def test_attach_input_steers_a_live_run_otherwise_asks(tmp_path, monkeypatch, live, expected):
    # End to end through the real app: the ask endpoint routes a steerable
    # job's line to the message path, any other to ask mode.
    from test_conversation import _api

    engine, app_client = _api(tmp_path, live=live)
    monkeypatch.setenv("ARCHBOT_URL", URL)
    monkeypatch.setattr(client, "RECONNECT_SECONDS", 0.01)
    real = client.Client
    # attach returns while its follow thread still runs (a daemon, only told
    # to stop); a request of that thread still in the app, or started, while
    # the TestClient exits can leave the app task blocked and the exit hanging.
    # So: nothing reaches the app once attach returned, and none is in it then.
    gate, closed = threading.Lock(), threading.Event()
    with app_client as tc:
        bridge = _bridge(tc)

        def handler(req):
            if req.url.path == "/api/events":      # the real stream never ends
                return httpx.Response(200, text="retry: 3000\n\n")
            with gate:
                if closed.is_set():
                    raise httpx.ConnectError("the test server is stopping")
                return bridge.handle_request(req)
        monkeypatch.setattr(client, "Client", lambda: real(transport=httpx.MockTransport(handler)))
        r = _run("attach", "i1:demo", input="why a file?\n")
        with gate:
            closed.set()
    assert r.exit_code == 0, r.output
    assert engine.calls == expected


# ---------------- ask ----------------

def test_ask_waits_for_the_answer_to_its_own_question(server):
    srv = server()
    srv.routes[f"POST /api/jobs/{JOB}/ask"] = {"queued": True, "mode": "ask", "message_id": 3}
    step = _msg(4, "agent", "tool_use", "Read a.py", phase="ask", agent="planner")
    theirs = _msg(5, "agent", "answer", "an answer to someone else", phase="ask", ask=2)
    mine = _msg(7, "agent", "answer", "Because of X.\nAnd Y.", phase="ask", ask=3)
    srv.connects = [([step], _sse(_event(step), _event(theirs))),
                    ([theirs, mine], _sse())]               # answered while reconnecting
    r = _run("ask", "--job", JOB, "why X?")
    assert r.exit_code == 0, r.output
    assert r.stdout == "Because of X.\nAnd Y.\n"
    assert srv.posted() == [(f"/api/jobs/{JOB}/ask", {"text": "why X?"})]
    assert "(asked DEMO-1 (10001:api) — waiting for the answer)" in r.stderr


def test_ask_without_an_answer_exits_1(server):
    srv = server()
    srv.routes[f"POST /api/jobs/{JOB}/ask"] = {"queued": True, "mode": "ask", "message_id": 3}
    status = _msg(4, "system", "status", "No answer: the job's worktree is gone and branch x could "
                  "not be checked out from the remote (was it pushed?): …", phase="ask", ask=3)
    srv.connects = [([], _sse(_event(status)))]
    r = _run("ask", "-j", JOB, "why?")
    assert r.exit_code == 1 and r.stdout == ""
    assert "error: No answer: the job's worktree is gone" in r.stderr


def test_ask_a_running_job_steers_it(server):
    srv = server()
    srv.routes[f"POST /api/jobs/{JOB}/ask"] = {"queued": True, "mode": "steer"}
    r = _run("ask", "-j", JOB, "stop and explain")
    assert r.exit_code == 0
    assert r.stdout.strip() == ("DEMO-1 (10001:api) is running: the question went to its live run, "
                                f"the reply follows in `archbot attach {JOB}`")
    assert not [q for q in srv.seen if q.url.path == "/api/events"]


def test_ask_exit_codes(server):
    srv = server()
    srv.routes[f"POST /api/jobs/{JOB}/ask"] = (409, {"detail": "the job has no agent session to resume"})
    r = _run("ask", "-j", JOB, "why?")
    assert r.exit_code == 1 and r.stderr.strip() == "error: 409 the job has no agent session to resume"
    srv.routes[f"POST /api/jobs/{JOB}/ask"] = {"queued": True, "mode": "ask", "message_id": 3}
    r = _run("ask", "-j", JOB, "why?")                      # Ctrl-C while waiting
    assert r.exit_code == 130 and "interrupted — the answer still lands" in r.stderr
