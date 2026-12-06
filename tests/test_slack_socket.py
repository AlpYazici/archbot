"""Slack over Socket Mode (slack_socket.py) against a local websocket server
and a mocked Web API — offline: envelope acks (never behind processing),
reconnects, dispatch; channel joins; recording with edits and deletes; the
resumable, rate-limit aware backfill; mentions and DMs answered by the
Assistant in their Slack thread (masked, proposals listed, never acting);
the nightly notes, their suggestions and the notes API by day."""

import asyncio
import json
import time
from datetime import date, datetime, timedelta

import httpx
import pytest
from websockets.asyncio.server import serve

from archbot import redact, slack, slack_socket
from archbot.models import Job, Phase, TriggerKind
from archbot.slack import SlackClient
from archbot.slack_socket import SlackSocket
from tests.test_slack import _engine


def _ts(n: int) -> str:
    """A message ts inside every backfill window (n seconds after an hour ago)."""
    return f"{int(time.time()) - 3600 + n}.000100"


ME = {"ok": True, "user_id": "UBOT", "bot_id": "BBOT"}


class WebApi:
    """slack.com/api stand-in: an answer (dict, callable or Response) per
    method; every call recorded as (method, form params, auth header)."""

    def __init__(self, routes: dict):
        self.routes, self.calls = routes, []

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        params = dict(httpx.QueryParams(request.content.decode()))
        self.calls.append((method, params, request.headers["authorization"]))
        answer = self.routes[method]
        answer = answer(params) if callable(answer) else answer
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    def called(self, method: str) -> list[dict]:
        return [p for m, p, _ in self.calls if m == method]


def _web(engine, routes: dict) -> WebApi:
    api = WebApi(routes)
    engine.slack.client = SlackClient(
        engine.settings, client=httpx.AsyncClient(transport=httpx.MockTransport(api.handler)))
    return api


def _socket(engine, queued: list | None = None) -> SlackSocket:
    sock = SlackSocket(engine, (queued if queued is not None else []).append, engine.settings,
                       engine.projects)
    sock._me = ME
    return sock


def _envelope(n: int, text: str) -> str:
    return json.dumps({"envelope_id": f"e{n}", "type": "events_api", "payload": {
        "type": "event_callback", "event_id": f"Ev{n}", "event": {
            "type": "message", "channel": "C9", "channel_type": "channel", "user": "U1",
            "text": text, "ts": f"170000000{n}.000100"}}})


async def _until(check, tries: int = 500):
    for _ in range(tries):
        result = await check()
        if result:
            return result
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


# ---------------- the connection ----------------


async def test_acks_dispatches_and_reconnects_when_slack_asks(tmp_path):
    engine, _ = await _engine(tmp_path)
    acks, conns = [], []

    async def server(ws):
        n = len(conns)
        conns.append(ws)
        await ws.send(json.dumps({"type": "hello"}))
        await ws.send(_envelope(n, f"hello {n}"))
        acks.append(json.loads(await ws.recv()))
        if n == 0:
            await ws.send(json.dumps({"type": "disconnect", "reason": "refresh_requested"}))
        await ws.wait_closed()

    async with serve(server, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        api = _web(engine, {"auth.test": ME, "conversations.list": {"ok": True, "channels": []},
                            "apps.connections.open": {"ok": True, "url": f"ws://127.0.0.1:{port}/?ticket=t"}})
        sock = SlackSocket(engine, lambda e: True, engine.settings, engine.projects)
        sock.start()
        try:
            rows = await _until(lambda: _rows(engine, "C9", 2))
            status = sock.status()
        finally:
            await sock.stop()
    assert acks == [{"envelope_id": "e0"}, {"envelope_id": "e1"}]
    assert [r["text"] for r in rows] == ["hello 0", "hello 1"]
    assert status["enabled"] and status["connected"] and status["reconnects"] == 1
    assert status["last_event"] and status["last_error"] is None
    opens = [c for c in api.calls if c[0] == "apps.connections.open"]
    assert len(opens) == 2 and {c[2] for c in opens} == {"Bearer xapp-test"}   # the app token
    assert len(api.called("auth.test")) == 1


async def _rows(engine, channel, n):
    rows = await engine.events.slack_messages(channel)
    return rows if len(rows) == n else None


async def test_acks_never_wait_for_processing(tmp_path):
    engine, _ = await _engine(tmp_path)
    acks, gate, started = [], asyncio.Event(), []

    async def server(ws):
        await ws.send(json.dumps({"type": "hello"}))
        for n in range(3):
            await ws.send(_envelope(n, "x"))
        for _ in range(3):
            acks.append(json.loads(await ws.recv())["envelope_id"])
        await ws.wait_closed()

    async def stuck(payload):
        started.append(payload)
        await gate.wait()

    async with serve(server, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        _web(engine, {"auth.test": ME, "conversations.list": {"ok": True, "channels": []},
                      "apps.connections.open": {"ok": True, "url": f"ws://127.0.0.1:{port}/"}})
        sock = SlackSocket(engine, lambda e: True, engine.settings, engine.projects)
        sock.dispatch = stuck
        sock.start()
        try:
            await _until(lambda: _done(len(acks) == 3))
            assert acks == ["e0", "e1", "e2"] and len(started) == 1   # the worker still hangs on the first
            gate.set()
            await _until(lambda: _done(len(started) == 3))
        finally:
            await sock.stop()


async def _done(flag):
    return flag


async def test_failed_connections_back_off_capped_without_leaking_the_ticket(tmp_path, monkeypatch):
    engine, _ = await _engine(tmp_path)
    _web(engine, {"auth.test": ME,
                  "apps.connections.open": {"ok": True, "url": "wss://slack.example/link?ticket=SECRET42"}})

    def refused(url):
        raise OSError(f"cannot reach {url}")

    monkeypatch.setattr(slack_socket, "_BACKOFF_MAX", 0.008)
    sock = SlackSocket(engine, lambda e: True, engine.settings, engine.projects, connect=refused)
    sock._delay = 0.001
    sock.start()
    try:
        await _until(lambda: _done(sock.status()["reconnects"] >= 6))
    finally:
        await sock.stop()
    status = sock.status()
    assert not status["connected"] and status["last_error_at"]
    assert "ticket=…" in status["last_error"] and "SECRET42" not in status["last_error"]
    assert sock._delay == 0.008                                  # doubled up to the cap


# ---------------- channels ----------------


async def test_join_all_pages_respects_ignore_list_and_dry_run(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.settings.dry_run = False
    engine.instance.slack.ignore_channels = ["#Random", "C4"]
    pages = {
        None: {"ok": True, "response_metadata": {"next_cursor": "p2"}, "channels": [
            {"id": "C1", "name": "archbot", "is_member": True},
            {"id": "C2", "name": "general", "is_member": False},
            {"id": "C3", "name": "random", "is_member": False}]},
        "p2": {"ok": True, "response_metadata": {"next_cursor": ""}, "channels": [
            {"id": "C4", "name": "hr", "is_member": False},
            {"id": "G5", "name": "secret", "is_member": True, "is_private": True},
            {"id": "C6", "name": "dev", "is_member": False}]},
    }
    api = _web(engine, {"conversations.list": lambda p: pages[p.get("cursor")],
                        "conversations.join": {"ok": True}})
    sock = _socket(engine)
    assert await sock.join_all() == ["C1", "C2", "G5", "C6"]
    assert [p["channel"] for p in api.called("conversations.join")] == ["C2", "C6"]
    listed = api.called("conversations.list")
    assert [p.get("cursor") for p in listed] == [None, "p2"]
    assert listed[0]["types"] == "public_channel,private_channel" and listed[0]["exclude_archived"] == "true"
    assert (await engine.events.slack_name("C3"))["name"] == "random"
    assert not api.called("conversations.info")                 # names came with the listing

    await sock.dispatch({"event": {"type": "channel_created", "channel": {"id": "C7", "name": "new"}}})
    await sock.dispatch({"event": {"type": "channel_created", "channel": {"id": "C8", "name": "random"}}})
    assert [p["channel"] for p in api.called("conversations.join")] == ["C2", "C6", "C7"]

    engine.settings.dry_run = True                              # a join shows in the channel
    api.calls.clear()
    assert await sock.join_all() == ["C1", "G5"]
    assert not api.called("conversations.join")
    # Nor does a post or an upload reach Slack in dry_run.
    assert await engine.slack.client.post("C1", "x") is None
    assert not await engine.slack.client.upload("C1", "f", b"x", "t")
    assert not api.called("chat.postMessage") and not api.called("files.getUploadURLExternal")


# ---------------- recording ----------------


async def test_record_edit_delete_and_what_is_left_out(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.instance.slack.ignore_channels = ["C8"]
    sock = _socket(engine)

    def ev(channel="C2", **kw):
        return {"event": {"type": "message", "channel": channel, **kw}}

    first = ev(user="U1", text="first", ts="1700000001.000100",
               files=[{"id": "F1", "name": "a.png", "mimetype": "image/png", "size": 3, "url_private": "u"}])
    await sock.dispatch(first)
    await sock.dispatch(ev(user="U2", text="reply", ts="1700000002.000100", thread_ts="1700000001.000100"))
    await sock.dispatch(ev(user="UBOT", bot_id="BBOT", text="mine", ts="1700000003.000100"))
    await sock.dispatch(ev(channel="C8", user="U1", text="ignored", ts="1700000004.000100"))
    await sock.dispatch(ev(subtype="message_changed", hidden=True, ts="1700000005.000000", message={
        "user": "U1", "text": "first (edited)", "ts": "1700000001.000100", "files": first["event"]["files"],
        "edited": {"user": "U1", "ts": "1700000005.000000"}}))
    await sock.dispatch(ev(subtype="message_deleted", hidden=True, ts="1700000006.000000",
                           deleted_ts="1700000002.000100"))
    await sock.dispatch(first)                                  # an older copy never overwrites
    rows = await engine.events._read("SELECT * FROM slack_messages ORDER BY channel, ts")
    assert [(r["channel"], r["ts"], r["text"], r["edited_ts"], r["deleted"]) for r in rows] == [
        ("C2", "1700000001.000100", "first (edited)", "1700000005.000000", 0),
        ("C2", "1700000002.000100", "", None, 1),                # deleted: its text gone
    ]
    assert json.loads(rows[0]["files"]) == [{"id": "F1", "name": "a.png", "mimetype": "image/png", "size": 3}]
    assert [m["text"] for m in await engine.events.slack_messages("C2")] == ["first (edited)"]


async def test_backfill_resumes_and_honours_retry_after(tmp_path):
    engine, _ = await _engine(tmp_path)
    root = {"user": "U1", "text": "root", "ts": _ts(10), "thread_ts": _ts(10),
            "reply_count": 1}
    fail, limited = ["once"], ["once"]

    def history(p):
        if p["channel"] == "C2":
            return {"ok": True, "messages": [{"user": "U4", "text": "c2", "ts": _ts(20)}]}
        if p.get("cursor") is None:
            return {"ok": True, "response_metadata": {"next_cursor": "p2"}, "messages": [
                root, {"user": "U2", "text": "plain", "ts": _ts(11)},
                {"user": "UBOT", "bot_id": "BBOT", "text": "mine", "ts": _ts(12)}]}
        if fail and fail.pop():
            return {"ok": False, "error": "internal_error"}
        return {"ok": True, "messages": [{"user": "U3", "text": "older", "ts": _ts(1)}]}

    def replies(p):
        if limited and limited.pop():
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"ok": False, "error": "ratelimited"})
        return {"ok": True, "messages": [
            root, {"user": "U5", "text": "in thread", "ts": _ts(13), "thread_ts": root["ts"]}]}

    api = _web(engine, {"conversations.history": history, "conversations.replies": replies})
    sock = _socket(engine)
    await sock.backfill(["C1", "C2"])
    state = await engine.store.get_setting("slack.backfill")
    assert state["done"] == ["C2"] and state["partial"]["C1"]["cursor"] == "p2"
    assert [m["text"] for m in await engine.events.slack_messages("C1")] == ["root", "plain", "in thread"]
    assert len(api.called("conversations.replies")) == 2        # a 429, then the answer

    api.calls.clear()
    await sock.backfill(["C1", "C2"])                           # continues at C1's saved page
    assert [(p["channel"], p.get("cursor")) for p in api.called("conversations.history")] == [
        ("C1", "p2")]
    state = await engine.store.get_setting("slack.backfill")
    assert state == {"done": ["C2", "C1"], "partial": {}}
    assert [m["text"] for m in await engine.events.slack_messages("C1")] == [
        "older", "root", "plain", "in thread"]
    api.calls.clear()
    await sock.backfill(["C1", "C2"])
    assert api.calls == []


async def test_an_invite_backfills_that_channel_at_once(tmp_path):
    # The bot's own join message (an invite to a private channel) backfills
    # the channel now, not at the next connection; someone else's join does not.
    engine, _ = await _engine(tmp_path)
    api = _web(engine, {"conversations.history": {"ok": True, "messages": [
        {"user": "U1", "text": "before the invite", "ts": _ts(5)}]}})
    sock = _socket(engine)
    await sock.dispatch({"event": {"type": "message", "subtype": "channel_join", "channel": "G7",
                                   "user": "U2", "ts": _ts(30)}})
    assert not api.called("conversations.history")
    await sock.dispatch({"event": {"type": "message", "subtype": "channel_join", "channel": "G7",
                                   "user": "UBOT", "ts": _ts(31)}})
    await _until(lambda: engine.events.slack_messages("G7"))
    assert [m["text"] for m in await engine.events.slack_messages("G7")] == ["before the invite"]
    assert (await engine.store.get_setting("slack.backfill"))["done"] == ["G7"]


async def test_backfill_keeps_in_window_replies_of_an_older_thread(tmp_path):
    engine, _ = await _engine(tmp_path)
    window = time.time() - 30 * 86400
    old, quiet = f"{window - 86400:.6f}", f"{window - 2 * 86400:.6f}"
    recent_reply = f"{window + 3600:.6f}"
    roots = [
        {"user": "U1", "text": "old root", "ts": old, "thread_ts": old, "reply_count": 2,
         "latest_reply": recent_reply},
        {"user": "U1", "text": "quiet root", "ts": quiet, "thread_ts": quiet, "reply_count": 1,
         "latest_reply": f"{window - 86400:.6f}"},
    ]

    def replies(p):
        assert p["ts"] == old and float(p["oldest"]) == pytest.approx(window, abs=60)
        return {"ok": True, "messages": [
            roots[0],
            {"user": "U2", "text": "before the window", "ts": f"{window - 60:.6f}", "thread_ts": old},
            {"user": "U3", "text": "in the window", "ts": recent_reply, "thread_ts": old}]}

    api = _web(engine, {"conversations.history": {"ok": True, "messages": roots},
                        "conversations.replies": replies})
    await _socket(engine).backfill(["C1"])
    assert [m["text"] for m in await engine.events.slack_messages("C1")] == ["in the window"]
    assert len(api.called("conversations.replies")) == 1       # the quiet thread is not read


# ---------------- talking ----------------


async def test_mentions_and_dms_are_answered_by_the_assistant(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.profile.privacy = redact.PrivacyRules(mask=[])      # the issue texts' mask: off
    engine.instance.slack.mask = ["email"]                           # Slack's own
    await engine.store.save(Job(id="i9:demo", issue_id="i9", issue_identifier="K-9", title="t",
                                repo_key="demo", phase=Phase.AWAITING_APPROVAL))
    engine.runner.assistant_outputs = [
        'It was the api deploy.\n<action kind="approve" job="i9:demo"></action>', "All green."]
    queued = []
    sock = _socket(engine, queued)

    def msg(ts, text, channel="C5", user="U1", **kw):
        return {"event_id": f"Ev{ts}{channel}", "event": {
            "type": "message", "channel": channel, "channel_type": "channel", "user": user,
            "text": text, "ts": ts, **kw}}

    def mention(ts, text, thread_ts, eid):
        return {"event_id": eid, "event": {"type": "app_mention", "channel": "C5", "user": "U2",
                                           "text": text, "ts": ts, "thread_ts": thread_ts}}

    root = "1700000002.000100"
    await sock.dispatch(msg("1700000001.000100", "unrelated chatter"))
    await sock.dispatch(msg(root, "root of thread"))
    await sock.dispatch(msg("1700000003.000100", "in the thread, ping ada@example.com", thread_ts=root))
    question = "<@UBOT> what broke? approve — bob@example.com"
    await sock.dispatch(msg("1700000004.000100", question, user="U2", thread_ts=root))
    await sock.dispatch(mention("1700000004.000100", question, root, "EvM"))
    await sock.dispatch(mention("1700000004.000100", question, root, "EvM"))   # redelivered: once
    await asyncio.gather(*sock._background)

    [call] = engine.runner.assistant_calls
    assert call["model"] is None                                    # Slack: the role's model
    prompt = call["prompt"]
    assert "<status>" in prompt and "Waiting at the approval gate (1)" in prompt
    context = prompt.split("<context>")[1].split("</context>")[0]
    assert "Asked in Slack, in #chan-c5." in context and "root of thread" in context
    assert "[email masked]" in context and "ada@" not in prompt and "unrelated" not in context
    assert ("Name of U2: @Name of UBOT what broke? approve — [email masked]"
            in prompt.split("<question>")[1])
    assert "bob@" not in json.dumps(await engine.events.thread_messages(
        (await engine.events.threads())[0]["id"]))                  # nor in the thread
    [thread] = await engine.events.threads()
    assert (thread["origin"], thread["slack_channel"], thread["slack_ts"]) == ("slack", "C5", root)
    post = engine.slack.client.posts[-1]
    assert (post["channel"], post["thread_ts"]) == ("C5", root)
    assert post["text"] == ("It was the api deploy.\n\n"
                            "• proposed: approve the plan of K-9 (demo) — confirm in the dashboard")
    # The proposal waits for the dashboard; Slack text never acts.
    [action] = [m for m in await engine.events.thread_messages(thread["id"]) if m["kind"] == "action"]
    assert action["data"]["status"] == "pending" and action["data"]["job_id"] == "i9:demo"
    assert queued == [] and (await engine.store.get("i9:demo")).phase == Phase.AWAITING_APPROVAL

    # A later mention in the same Slack thread: the same Assistant thread and
    # session, given only what was said since the last question.
    await sock.dispatch(msg("1700000005.000100", "after the answer", thread_ts=root))
    await sock.dispatch(mention("1700000006.000100", "<@UBOT> and now?", root, "EvM2"))
    await asyncio.gather(*sock._background)
    second = engine.runner.assistant_calls[1]
    assert second["session"] == "sess-assistant-1"
    context = second["prompt"].split("<context>")[1].split("</context>")[0]
    assert "after the answer" in context and "root of thread" not in context
    assert len(await engine.events.threads()) == 1
    assert engine.slack.client.posts[-1]["text"] == "All green."

    dm = msg("1700000010.000100", "status?", channel="D7", user="U3", channel_type="im")
    await sock.dispatch(dm)
    await sock.dispatch({"event_id": "EvDM", "event": {"type": "app_mention", "channel": "D7", "user": "U3",
                                                       "text": "<@UBOT> status?", "ts": "1700000010.000100"}})
    await asyncio.gather(*sock._background)
    assert len(engine.runner.assistant_calls) == 3
    assert "Asked in Slack, in a direct message." in engine.runner.assistant_calls[2]["prompt"]
    assert engine.slack.client.posts[-1]["channel"] == "D7"
    assert engine.slack.client.posts[-1]["thread_ts"] == "1700000010.000100"

    # In a work item's thread a mention is that item's comment, not a question.
    await engine.events.add_slack_thread("1700000020.000100", "C1", "i1", "decision", "approve?")
    reply = msg("1700000021.000100", "<@UBOT> go", channel="C1", thread_ts="1700000020.000100")
    await sock.dispatch(reply)
    await sock.dispatch({"event_id": "EvRM", "event": {**reply["event"], "type": "app_mention"}})
    await asyncio.gather(*sock._background)
    assert [(t.kind, t.issue_id) for t in queued] == [(TriggerKind.COMMENT_MENTION, "i1")]
    assert len(engine.runner.assistant_calls) == 3

    await engine.store.set_setting("paused", True)              # the brakes answer instead
    await sock.dispatch(msg("1700000030.000100", "still there?", channel="D7", user="U3",
                            channel_type="im"))
    await asyncio.gather(*sock._background)
    assert engine.slack.client.posts[-1]["text"] == "(Not answering now: the factory is paused.)"
    assert len(engine.runner.assistant_calls) == 3


async def test_a_dm_answer_sees_the_bots_own_message_before_it(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.runner.assistant_outputs = ["Yes, those four are yours."]
    fake, api = engine.slack.client, engine.slack.client.api

    async def history(method, token=None, **params):
        if method != "conversations.history":
            return await api(method, token, **params)
        fake.calls.append((method, params))
        return {"ok": True, "messages": [   # newest first, as Slack gives them
            {"user": "UBOT", "bot_id": "BBOT", "text": "Your approved PRs: #1402", "ts": "1700000008.000100"},
            {"user": "UBOT", "text": "joined", "subtype": "channel_join", "ts": "1700000007.000100"}]}
    fake.api = history
    sock = _socket(engine)
    await sock.dispatch({"event_id": "EvD", "event": {
        "type": "message", "channel": "D7", "channel_type": "im", "user": "U3",
        "text": "are these mine?", "ts": "1700000010.000100"}})
    await asyncio.gather(*sock._background)
    [(_, params)] = [c for c in fake.calls if c[0] == "conversations.history"]
    assert (params["channel"], params["latest"]) == ("D7", "1700000010.000100")
    context = engine.runner.assistant_calls[0]["prompt"].split("<context>")[1].split("</context>")[0]
    assert "The direct messages before it" in context
    assert "Name of UBOT: Your approved PRs: #1402" in context and "joined" not in context


# ---------------- nightly notes ----------------


async def test_nightly_notes_and_their_suggestions(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.profile.privacy = redact.PrivacyRules(mask=[])      # the issue texts' mask: off
    engine.instance.slack.mask = ["email"]                           # Slack's own
    engine.instance.slack.ignore_channels = ["C3"]
    es, day = engine.events, date(2026, 10, 17)
    base = datetime(2026, 10, 17, 9, 0, tzinfo=engine.instance.tz).timestamp()

    async def put(channel, minute, text, **kw):
        await es.record_slack_message({"channel": channel, "ts": f"{base + minute * 60:.6f}",
                                       "user": "U1", "text": text, **kw})

    for i, text in enumerate(["login page 500s since the deploy", "mail me at ada@example.com",
                              "repro on staging", "who owns auth?"]):
        await put("C1", i, text)
    await put("C1", 9, "has joined the channel", subtype="channel_join")
    await put("C1", 24 * 60, "the next day")
    for i in range(2):
        await put("C2", i, f"quiet {i}")                         # too quiet
    for i in range(5):
        await put("D9", i, f"dm {i}")                            # a DM with the bot
        await put("C3", i, f"hr {i}")                            # ignored
    draft = {"title": "Login returns 500 after the deploy", "description": "## Problem\nLogin 500s."}
    finding = {"kind": "bug", "severity": "high", "title": "Login returns 500 after the deploy",
               "issues": [], "repos": ["demo", "ghost"], "why": "U1 reported it, no issue yet",
               "draft": draft}
    out = ("<note>- login 500s after the deploy\n- open: who owns auth</note><findings>"
           + json.dumps([finding]) + "</findings>")
    engine.runner.analyst_outputs = {"slack": [out, out]}

    assert await slack.write_notes(engine, day) == "slack notes 2026-10-17: 1 note(s), 1 new suggestion(s)"
    calls = [c for c in engine.runner.analyst_calls if c["role"] == "slack"]
    assert len(calls) == 1
    prompt = calls[0]["prompt"]
    assert "#chan-c1, 2026-10-17 — 4 messages" in prompt and "[email masked]" in prompt
    assert "the next day" not in prompt and "has joined" not in prompt and "demo" in prompt
    assert [(n["channel"], n["text"]) for n in await es.slack_notes("2026-10-17")] == [
        ("C1", "- login 500s after the deploy\n- open: who owns auth")]
    s = (await es.suggestions())[0]
    assert (s["source"], s["kind"], s["severity"]) == ("slack", "slack", "high")
    assert s["evidence"] == {"channel": "C1", "day": "2026-10-17", "type": "bug", "issues": [],
                             "repos": ["demo"], "draft": draft}           # filed in one click
    assert '"draft"' in calls[0]["system"]
    runs = await es.runs(job_id="insight:slacknotes-20261017-C1")
    assert runs and runs[0]["phase"] == "slack_notes"

    assert (await slack.write_notes(engine, day)).endswith("0 note(s), 0 new suggestion(s)")
    for i in range(1, 3):
        await put("C1", 24 * 60 + i, f"still 500 {i}")
    assert (await slack.write_notes(engine, day + timedelta(days=1))).endswith(
        "1 note(s), 0 new suggestion(s)")                       # same finding: deduped
    assert len(await es.suggestions()) == 1


def test_notes_api_by_day(tmp_path):
    from fastapi.testclient import TestClient

    from archbot.config import Settings
    from archbot.server import create_app
    from tests.test_github_webhook import FakeEngine

    eng = FakeEngine(str(tmp_path / "e.db"))
    es, url = eng.events, "/api/factory/slack/notes"

    async def setup():
        await es.set_slack_name("C1", "channel", "general")
        for channel, day, text in (("C1", "2026-10-16", "older"), ("C2", "2026-10-17", "b"),
                                   ("C1", "2026-10-17", "a")):
            await es.set_slack_note(channel, day, text)

    with TestClient(create_app(Settings(db_path=str(tmp_path / "s.db")), engine=eng)) as c:
        assert c.get(url).json() == {"day": None, "days": [], "notes": []}
        asyncio.run(setup())
        newest = c.get(url).json()
        assert (newest["day"], newest["days"]) == ("2026-10-17", ["2026-10-17", "2026-10-16"])
        assert [(n["channel"], n["name"], n["text"]) for n in newest["notes"]] == [
            ("C1", "general", "a"), ("C2", None, "b")]          # names from the directory only
        assert all(datetime.fromisoformat(n["ts"]) for n in newest["notes"])
        assert [n["text"] for n in c.get(url, params={"day": "2026-10-16"}).json()["notes"]] == ["older"]
        assert c.get(url, params={"day": "2026-10-01"}).json() == {
            "day": "2026-10-01", "days": ["2026-10-17", "2026-10-16"], "notes": []}
        for bad in ("2026-13-01", "20261017", "2026-1-5", "yesterday", ""):
            assert c.get(url, params={"day": bad}).status_code == 400

        async def many():
            for i in range(70):
                await es.set_slack_note("C1", (date(2026, 7, 1) + timedelta(days=i)).isoformat(), "x")
        asyncio.run(many())
        days = c.get(url).json()["days"]
        assert len(days) == 60 and days[0] == "2026-10-17"


async def test_with_assistant_in_public_off_a_public_mention_gets_a_pointer(tmp_path):
    """`[slack] assistant_in_public = false`: the Assistant (Jira through its
    tools, private channels in its records) answers in private channels and
    DMs only; a public mention gets one line, no run."""
    engine, _ = await _engine(tmp_path)
    engine.settings.dry_run = False
    engine.instance.slack.assistant_in_public = False
    _web(engine, {
        "conversations.info": lambda p: {"ok": True, "channel": {"id": p["channel"],
                                                                 "is_private": p["channel"] == "G1"}}})
    posts = []

    async def post(channel, text, thread_ts=None):
        posts.append({"channel": channel, "text": text})
        return "1700000009.000100"
    engine.slack.client.post = post
    engine.runner.assistant_outputs = ["Private answer."]
    sock = _socket(engine)

    def mention(channel, ts, eid):
        return {"event_id": eid, "event": {"type": "app_mention", "channel": channel, "user": "U2",
                                           "text": "<@UBOT> status?", "ts": ts}}
    await sock.dispatch(mention("C1", "1700000001.000100", "Ev1"))
    await sock.dispatch(mention("G1", "1700000002.000100", "Ev2"))
    await asyncio.gather(*sock._background)

    assert posts[0]["channel"] == "C1" and "private channels and direct messages only" in posts[0]["text"]
    assert len(engine.runner.assistant_calls) == 1                     # the private channel's


async def test_a_reply_word_in_a_findings_thread_files_or_dismisses_it(tmp_path):
    """`[slack] finding_file_words` / `finding_dismiss_words`: a reply that is
    one of them, from one of `[slack] people`, files the finding as a tracker
    issue or dismisses it, and the thread says so; anyone else is told no;
    without the words a reply stays a question to the Slack role."""
    engine, state = await _engine(tmp_path)
    es = engine.events
    sock = _socket(engine)
    sids = [await es.add_suggestion("overseer", "missing_issue", f"Uploads fail {n}",
                                    summary="seen in Slack", project=engine.project_key())
            for n in (1, 2, 3)]
    for n, sid in enumerate(sids):
        await es.add_slack_thread(f"17000001{n}0.000100", "C1", f"suggestion:{sid}", "insight_high", "root")

    def reply(n, text, user="UREP"):
        return {"event_id": f"EvF{n}{text}{user}", "event": {
            "type": "message", "channel": "C1", "channel_type": "channel", "user": user, "text": text,
            "ts": f"17000001{n}1.000100", "thread_ts": f"17000001{n}0.000100"}}

    await sock.dispatch(reply(0, "open"))                                  # off: a question
    await asyncio.gather(*sock._background)
    [asked] = engine.runner.analyst_calls
    assert asked["role"] == "slack"
    engine.profile.slack.finding_file_words = ["open", "jira"]
    engine.profile.slack.finding_dismiss_words = ["drop"]
    engine.profile.slack.people = {"acc-rep": "UREP"}
    await sock.dispatch(reply(0, "Open!", user="UREP"))
    await sock.dispatch(reply(1, "drop", user="UREP"))
    await sock.dispatch(reply(2, "jira", user="USTRANGER"))
    await asyncio.gather(*sock._background)

    statuses = [(await es.suggestion(sid))["status"] for sid in sids]
    assert statuses == ["accepted", "dismissed", "new"]
    assert [c["summary"] for c in state.get("created", [])] == ["Uploads fail 1"]
    texts = [p["text"] for p in engine.slack.client.posts[-3:]]
    assert texts[0].startswith("📌 Filed: ") and texts[1] == "🗑️ Dismissed."
    assert texts[2].startswith("Only the team members")


def test_a_reply_word_reads_through_case_emoji_mentions_and_the_dotted_capital_i():
    from archbot.slack_socket import _reply_word as word

    for reply in ("ta\u00e7", "TA\u00c7", "ta\u00e7.", "ta\u00e7 \U0001F44D", "ta\u00e7 :+1:", "<@U12AB> ta\u00e7",
                  "*ta\u00e7*", "tac\u0327"):
        assert word(reply) == "ta\u00e7", reply
    for reply in ("\u0130lkiti", "ILK\u0130T\u0130", "ILKITI", "ilkiti!"):
        assert word(reply) == word("ilkiti"), reply
    assert word("ta\u00e7 later") != word("ta\u00e7")          # a sentence never acts


async def test_a_filed_finding_is_never_dismissed_and_filed_again(tmp_path, monkeypatch):
    """A finding filed from Slack stays filed: a later dismiss word is
    refused (the issue stands), so a second file word cannot create a
    second issue; a failing tracker says so in the thread."""
    engine, state = await _engine(tmp_path)
    es = engine.events
    sock = _socket(engine)
    sid = await es.add_suggestion("overseer", "missing_issue", "Uploads fail",
                                  summary="seen in Slack", project=engine.project_key())
    await es.add_slack_thread("1700000100.000100", "C1", f"suggestion:{sid}", "insight_high", "root")
    engine.profile.slack.finding_file_words = ["open"]
    engine.profile.slack.finding_dismiss_words = ["drop"]
    engine.profile.slack.people = {"acc-rep": "UREP"}

    def reply(n, text):
        return {"event_id": f"EvG{n}", "event": {
            "type": "message", "channel": "C1", "channel_type": "channel", "user": "UREP", "text": text,
            "ts": f"170000010{n}.000200", "thread_ts": "1700000100.000100"}}

    for n, text in enumerate(("open", "drop", "open")):
        await sock.dispatch(reply(n, text))
        await asyncio.gather(*sock._background)
    assert (await es.suggestion(sid))["status"] == "accepted" and len(state.get("created", [])) == 1
    texts = [p["text"] for p in engine.slack.client.posts[-3:]]
    assert texts[1].startswith("Not dismissed: it is already filed") and texts[2].startswith("📌 Filed: already")

    other = await es.add_suggestion("overseer", "missing_issue", "Exports fail",
                                    summary="seen in Slack", project=engine.project_key())
    await es.add_slack_thread("1700000200.000100", "C1", f"suggestion:{other}", "insight_high", "root")

    async def down(*a, **kw):
        raise RuntimeError("tracker down")
    monkeypatch.setattr(type(engine.tracker_factory()), "create_issue", down)
    await sock.dispatch({"event_id": "EvG9", "event": {
        "type": "message", "channel": "C1", "channel_type": "channel", "user": "UREP", "text": "open",
        "ts": "1700000201.000200", "thread_ts": "1700000200.000100"}})
    await asyncio.gather(*sock._background)
    assert engine.slack.client.posts[-1]["text"] == "⚠️ Could not do it: tracker down."
    assert (await es.suggestion(other))["status"] == "new"
