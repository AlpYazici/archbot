"""HTTP client of the archbot API — the CLI's client commands (`status`,
`jobs`, `job`, `approve`, `changes`, `stop`, `say`, `prs`, `attach`, `ask`,
`assistant …`, `harness …`, `project …`).

Talks to `ARCHBOT_URL` (default http://127.0.0.1:8787) with the token from
`ARCHBOT_API_TOKEN` as a bearer header: environment only (e.g. sops exec-env),
never argv, never printed. The global `--project` (`ARCHBOT_PROJECT`) goes
along with every call as `?project=`. Each read returns `(data, text)` — the raw JSON
for `--json` and a plain-text rendering. Failures are one-line `ApiError`s.
A job's conversation (or an Assistant thread) is followed on the server's
event stream (SSE `/api/events`), caught up from the messages endpoint on
every (re)connect.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Self
from urllib.parse import quote

import httpx

from .models import TERMINAL_PHASES
from .textfmt import ago, cut, pct

DEFAULT_URL = "http://127.0.0.1:8787"
JOB_FILTERS = ("active", "queued", "waiting", "finished", "all")
PR_STATES = ("open", "merged", "closed", "all")
# Wait before reconnecting a lost event stream (the server's `retry:` hint).
RECONNECT_SECONDS = 3.0

_LIVE = ("planning", "implementing")
_STEPS = 10   # last steps `job` prints
# The event stream: the server sends a keepalive every 15 s, so a minute of
# silence is a dead connection.
_STREAM_TIMEOUT = httpx.Timeout(30, read=60)
_PAGE = 2000         # the messages endpoint's largest page
_RESULT_LINES = 3    # lines of a tool result `attach` shows
_LINE = 160          # a tool call / result line is cut to this width

# The project the calls address (the CLI's `--project`); None = the server's only one.
project: str | None = None


class ApiError(Exception):
    """A one-line, user-facing failure; never carries the token."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class Client:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        self.url = (os.environ.get("ARCHBOT_URL") or DEFAULT_URL).rstrip("/")
        token = os.environ.get("ARCHBOT_API_TOKEN")
        self._has_token = bool(token)
        headers = {"X-Archbot-Client": "cli"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.project = project
        self._http = httpx.Client(base_url=self.url, headers=headers, timeout=30,
                                  transport=transport,
                                  params={"project": project} if project else None)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self._http.close()

    def get(self, path: str, /, **params) -> Any:
        params = {k: v for k, v in params.items() if v is not None}
        return self._call("GET", path, params=params or None)

    def post(self, path: str, body: dict | None = None) -> Any:
        return self._call("POST", path, json=body)

    def put(self, path: str, body: dict) -> Any:
        return self._call("PUT", path, json=body)

    def events(self) -> Iterator[dict]:
        """The server's event stream (SSE `/api/events`) as parsed events,
        until the server ends it. The first item is `{"type": "open"}`: the
        server sends its first frame once this stream is subscribed, so
        nothing published after that point is missed."""
        with self._reaching(), self._http.stream("GET", "/api/events", timeout=_STREAM_TIMEOUT) as r:
            if r.status_code >= 400:
                r.read()
                self._check(r)
            data: list[str] = []
            for i, line in enumerate(r.iter_lines()):
                if i == 0:
                    yield {"type": "open"}
                if line.startswith("data:"):
                    data.append(line[5:].removeprefix(" "))
                elif not line and data:
                    yield json.loads("\n".join(data))
                    data = []

    def _call(self, method: str, path: str, **kw) -> Any:
        with self._reaching():
            r = self._http.request(method, path, **kw)
        self._check(r)
        return r.json()

    @contextmanager
    def _reaching(self):
        """Network failures (no HTTP status) as one-line ApiErrors."""
        hint = "check ARCHBOT_URL and that the VPN is up"
        try:
            yield
        except httpx.TimeoutException:
            raise ApiError(f"{self.url} did not answer in time — {hint}") from None
        except httpx.HTTPError as exc:   # connection refused, DNS, bad scheme, …
            raise ApiError(f"cannot reach {self.url} ({type(exc).__name__}) — {hint}") from None

    def _check(self, r: httpx.Response) -> None:
        if r.status_code == 401:
            raise ApiError("401 unauthorized — " + (
                "the server rejected ARCHBOT_API_TOKEN" if self._has_token else
                "set ARCHBOT_API_TOKEN in the environment (e.g. sops exec-env), never on the command line"),
                401)
        if r.status_code >= 400:
            raise ApiError(f"{r.status_code} {_detail(r)}", r.status_code)


def _detail(r: httpx.Response) -> str:
    try:
        d = r.json().get("detail")
    except (ValueError, AttributeError):
        d = None
    text = d if isinstance(d, str) else json.dumps(d) if d else (r.text or r.reason_phrase)
    return " ".join(text.split())[:300]


# ---------------- formatting ----------------

def _table(header: list[str], rows: list[list[str]]) -> str:
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(len(header))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip()
                     for r in [header, *rows])


# ---------------- reads ----------------

def status(c: Client) -> tuple[dict, str]:
    st, health = c.get("/api/status"), c.get("/api/factory/health")
    phases = [j["phase"] for j in c.get("/api/jobs")]
    accounts = c.get("/api/accounts")["accounts"]
    counts = {"live": sum(p in _LIVE for p in phases), "waiting": phases.count("awaiting_approval"),
              "queued": phases.count("queued"), "pr_open": phases.count("pr_open")}
    yes = {True: "yes", False: "no"}
    lines = [
        f"archbot at {c.url}",
        f"  paused     {yes[bool(health['paused'])]}",
        f"  dry run    {yes[bool(st['dry_run'])]}",
        f"  live runs  {counts['live']}",
        f"  waiting    {counts['waiting']} at the approval gate",
        f"  queued     {counts['queued']}",
        f"  open PRs   {counts['pr_open']}",
        f"  repos      {st['repos']}, jobs {st['jobs']}",
    ]
    usage = st["usage_today"]
    lines.append(f"  today      ${usage['cost_usd']:.2f} in {usage['runs']} run(s)")
    if health.get("observer_stale"):
        lines.append(f"  observer   stale (last run {ago(health.get('last_observer'))})")
    for name, p in (health.get("poll") or {}).items():
        if p.get("last_error"):
            lines.append(f"  poll {name:<5} {cut(p['last_error'], 80)} "
                         f"({ago(p.get('last_error_at'))})")
    lines.append("accounts" if accounts else "accounts   none configured")
    for a in accounts:
        lines.append(f"  {a['label']:<3} {'active' if a['active'] else '':<6}  {a['state']:<14}  "
                     f"5h {pct(a['five_hour']):>4}  7d {pct(a['seven_day']):>4}"
                     + (f"  until {a['until']}" if a.get("until") else ""))
    data = {"url": c.url, "status": st, "health": health, "counts": counts, "accounts": accounts}
    return data, "\n".join(lines)


def _matches(job: dict, flt: str) -> bool:
    p = job["phase"]
    return {"active": p in _LIVE, "queued": p == "queued", "waiting": p == "awaiting_approval",
            "finished": p in TERMINAL_PHASES}.get(flt, True)


def jobs(c: Client, flt: str = "all", repo: str | None = None) -> tuple[list, str]:
    if flt not in JOB_FILTERS:
        raise ApiError(f"unknown filter {flt!r}; one of {', '.join(JOB_FILTERS)}")
    rows = [j for j in c.get("/api/jobs")
            if _matches(j, flt) and (repo is None or j["repo_key"] == repo)]
    if not rows:
        return rows, "no jobs"
    return rows, _table(["ID", "ISSUE", "PHASE", "REPO", "UPDATED", "TITLE"], [
        [j["id"], j["issue_identifier"], j["phase"], j["repo_key"] or "-", ago(j["updated_at"]),
         cut(j["title"], 60)] for j in rows])


def resolve(c: Client, ref: str) -> dict:
    """A job by id (an issue id: the issue's first job), else by its issue
    key (PROJ-12 style); a key with several jobs (multi-repo) asks for one id."""
    try:
        return c.get(f"/api/jobs/{quote(ref, safe='')}")
    except ApiError as exc:
        if exc.status != 404:
            raise
    found = [j for j in c.get("/api/jobs") if (j["issue_identifier"] or "").lower() == ref.lower()]
    if len(found) == 1:
        # The list carries a job's last step only; its own view has them all.
        return c.get(f"/api/jobs/{quote(found[0]['id'], safe='')}")
    if not found:
        raise ApiError(f"no job {ref!r}", 404)
    raise ApiError(f"{ref} has {len(found)} jobs ({', '.join(j['id'] for j in found)}); pass one id")


def job(c: Client, ref: str) -> tuple[dict, str]:
    j = resolve(c, ref)
    phase = j["phase"]
    if phase == "awaiting_approval" and j.get("gate_since"):
        phase += f" (gate opened {ago(j['gate_since'])})"
    elif phase == "queued" and j.get("queue_reason"):
        phase += f" ({j['queue_reason']})"
    branch = f"{j['base_branch']} -> {j['branch']}" if j.get("branch") else j["base_branch"]
    rows = [("id", j["id"]), ("phase", phase), ("repo", f"{j['repo_key'] or '-'}  ({branch})"),
            ("issue", j.get("issue_url")), ("PR", j.get("pr_url")), ("error", j.get("error")),
            ("verify", f"{j['verify_attempts']} failed round(s)" if j.get("verify_attempts") else None),
            ("review", j.get("review_verdict")), ("risk", j.get("risk_class")),
            ("usage", f"${j['usage_total']['cost_usd']:.2f} in {j['usage_total']['runs']} run(s)"),
            ("updated", ago(j["updated_at"]))]
    out = [f"{j['issue_identifier']}  {j['title']}"]
    out += [f"  {k:<8} {v}" for k, v in rows if v]
    if j.get("summary"):
        out += ["", "Summary", j["summary"].strip()]
    if j.get("questions"):
        out += ["", "Open questions", *(f"  - {q}" for q in j["questions"])]
    if j.get("plan_text"):
        out += ["", "Plan", j["plan_text"].strip()]
    if j.get("steps"):
        out += ["", f"Last steps ({min(_STEPS, len(j['steps']))} of {len(j['steps'])})"]
        out += [f"  [{s['phase']}] {s.get('tool') or s['kind']}: "
                f"{cut(s.get('text'), 100)}" for s in j["steps"][-_STEPS:]]
    return j, "\n".join(out)


def _pr_state(g: dict | None) -> list[str]:
    """The STATE, CI and REVIEW cells; `?` when GitHub could not be read."""
    if not g:
        return ["?", "-", "-"]
    return [g["state"] + (" draft" if g.get("draft") else ""), g.get("ci") or "-",
            g.get("review") or "-"]


def prs(c: Client, state: str = "open") -> tuple[dict, str]:
    if state not in PR_STATES:
        raise ApiError(f"unknown state {state!r}; one of {', '.join(PR_STATES)}")
    doc = c.get("/api/prs")
    rows = [p for p in doc["prs"] if state == "all" or (p.get("github") or {}).get("state") == state]
    data = {"prs": rows, "errors": doc.get("errors", [])}
    lines = [_table(["REPO", "PR", "STATE", "CI", "REVIEW", "ISSUE", "TITLE", "URL"], [
        [p["repo_key"] or "-", f"#{p['number']}" if p.get("number") else "-",
         *_pr_state(p.get("github")), p["issue_identifier"], cut(p["title"], 50), p["pr_url"]]
        for p in rows]) if rows else f"no {'' if state == 'all' else state + ' '}PRs"]
    lines += [f"note: {e}" for e in data["errors"]]
    return data, "\n".join(lines)


# ---------------- actions (the dashboard's job controls) ----------------

def _label(j: dict) -> str:
    return f"{j['issue_identifier']} ({j['id']})"


def _path(j: dict, action: str) -> str:
    return f"/api/jobs/{quote(j['id'], safe='')}/{action}"


def approve(c: Client, ref: str) -> str:
    j = resolve(c, ref)
    c.post(_path(j, "approve"))
    return f"approval queued for {_label(j)}"


def changes(c: Client, ref: str, text: str) -> str:
    """Request changes at the approval gate: the plan is revised, never approved."""
    j = resolve(c, ref)
    if j["phase"] != "awaiting_approval":
        raise ApiError(f"{_label(j)} is {j['phase']}, not awaiting approval — use `archbot say`")
    c.post(_path(j, "message"), {"message": text})
    return f"change request sent to {_label(j)}"


def stop(c: Client, ref: str) -> str:
    j = resolve(c, ref)
    return f"{_label(j)}: {c.post(_path(j, 'stop'))['result']}"


def say(c: Client, ref: str, text: str) -> str:
    j = resolve(c, ref)
    c.post(_path(j, "message"), {"message": text})
    return f"message queued for {_label(j)}"


# ---------------- conversations (attach, ask) ----------------

def messages(c: Client, job_id: str | None, after: int = 0, *,
             thread_id: str | None = None) -> Iterator[dict]:
    """A job's conversation — or, with `thread_id`, an Assistant thread —
    after message id `after`, page by page."""
    path = (f"{_ASSISTANT}/threads/{quote(thread_id, safe='')}/messages" if thread_id
            else f"/api/jobs/{quote(job_id or '', safe='')}/messages")
    while True:
        page = c.get(path, after=after, limit=_PAGE)
        yield from page
        if len(page) < _PAGE:
            return
        after = page[-1]["id"]


def follow(c: Client, job_id: str | None, after: int, stop: threading.Event,
           notice: Callable[[str], None], *, thread_id: str | None = None) -> Iterator[dict]:
    """A job's conversation — or, with `thread_id`, an Assistant thread —
    after message id `after`, live and without gaps: on every (re)connect of
    the event stream the messages recorded meanwhile come first
    (`GET …/messages?after=`), then the stream's `message` events of the job
    / thread. A lost stream is reconnected after RECONNECT_SECONDS (`notice`
    says so); an HTTP error ends it (ApiError). Returns once `stop` is set."""
    last = after
    while not stop.is_set():
        try:
            for ev in c.events():
                if ev.get("type") == "open":
                    fresh = list(messages(c, job_id, last, thread_id=thread_id))
                elif ev.get("type") == "message" and (
                        ev.get("thread_id") == thread_id if thread_id else ev.get("job") == job_id):
                    fresh = [ev["message"]]
                else:
                    continue
                for m in fresh:
                    if m["id"] <= last:
                        continue
                    last = m["id"]
                    yield m
                if stop.is_set():
                    return
            notice("the event stream ended — reconnecting")
        except ApiError as exc:
            if exc.status is not None:
                raise
            notice(f"{exc} — reconnecting")
        stop.wait(RECONNECT_SECONDS)


def send(c: Client, j: dict, text: str) -> None:
    """A line typed in `attach`, to the job's agent: the ask endpoint steers
    a live run with it, otherwise asks the job (read-only); either way it
    shows up in the conversation."""
    c.post(_path(j, "ask"), {"text": text})


def ask(c: Client, ref: str, question: str, notice: Callable[[str], None]) -> tuple[bool, str]:
    """One question to a job's agent → (answered, the answer or why there
    is none), waiting on the event stream for the answer to exactly this
    question (`data.ask` = the question's message id). A running job gets
    the question as a message to its live run instead; its reply follows in
    the conversation."""
    j = resolve(c, ref)
    r = c.post(_path(j, "ask"), {"text": question})
    later = f"`archbot attach {j['id']}`"
    if r["mode"] == "steer":
        return True, f"{_label(j)} is running: the question went to its live run, the reply follows in {later}"
    asked = r.get("message_id")
    if asked is None:      # the server could not record the question
        return True, f"question queued for {_label(j)}; the answer follows in {later}"
    notice(f"asked {_label(j)} — waiting for the answer")
    for m in follow(c, j["id"], asked, threading.Event(), notice):
        if m["data"].get("ask") == asked:
            return m["kind"] == "answer", m["text"]


# ---------------- the Assistant ----------------

_ASSISTANT = "/api/assistant"


def assistant_threads(c: Client) -> tuple[list, str]:
    rows = c.get(f"{_ASSISTANT}/threads")
    if not rows:
        return rows, "no threads"
    return rows, _table(["ID", "ORIGIN", "UPDATED", "TITLE"], [
        [t["id"], t["origin"] + (" (answering)" if t["running"] else ""), ago(t["updated_at"]),
         cut(t["title"], 70)] for t in rows])


def assistant_post(c: Client, text: str, thread_id: str | None = None,
                   model: str | None = None) -> str:
    """A question to the Assistant: a new thread, or the next one of
    `thread_id` (409 while it still answers), answered with `model` (None:
    the role's); returns the thread's id."""
    body = {"text": text, **({"model": model} if model else {})}
    if thread_id is None:
        return c.post(f"{_ASSISTANT}/threads", body)["id"]
    c.post(f"{_ASSISTANT}/threads/{quote(thread_id, safe='')}/messages", body)
    return thread_id


def assistant_answer(c: Client, thread_id: str, after: int, notice: Callable[[str], None],
                     step: Callable[[dict], None]) -> tuple[dict, list[dict]]:
    """The answer to the thread's first question after message id `after`
    (or the `status` saying why there is none: `data.ask` names the
    question) and the proposals it lists (`data.actions`), from the event
    stream; `step` gets the run's other messages as they come."""
    asked, answer, want, actions = None, None, set(), []
    for m in follow(c, None, after, threading.Event(), notice, thread_id=thread_id):
        d = m["data"] or {}
        if asked is None:
            if m["role"] == "human" and m["kind"] == "ask":
                asked = m["id"]
        elif answer is None and d.get("ask") == asked:
            answer, want = m, set(d.get("actions") or [])
        elif answer is None:
            step(m)
        elif m["kind"] == "action" and d.get("action_id") in want:
            actions.append(m)
            want.discard(d["action_id"])
        if answer is not None and not want:
            return answer, actions


def assistant_confirm(c: Client, action_id: str) -> dict:
    """Confirm a proposed action: the job control runs → {ok, result}."""
    return c.post(f"{_ASSISTANT}/actions/{quote(action_id, safe='')}/confirm")


def _local_time(iso: str) -> str:
    t = datetime.fromisoformat(iso)
    return (t if t.tzinfo else t.replace(tzinfo=UTC)).astimezone().strftime("%H:%M:%S")


def _shorten(text: str) -> str:
    rows = text.splitlines() or [""]
    kept = "\n".join(cut(r, _LINE) for r in rows[:_RESULT_LINES])
    more = len(rows) - _RESULT_LINES
    return kept + (f"\n… {more} more line(s)" if more > 0 else "")


def format_message(m: dict) -> str:
    """One conversation message as compact text: local time, phase, who
    (the agent role, `human/<origin>`, tool, system), then a tool call on one
    line, a tool result shortened, any other text whole with its kind
    (`thinking:`, `ask:`, `answer:`, …) — a plain agent / human text without."""
    d = m.get("data") or {}
    who = {"agent": d.get("agent") or "agent",
           "human": f"human/{d.get('origin') or '?'}"}.get(m["role"], m["role"])
    head = f"{_local_time(m['ts'])}  {d.get('phase') or '-':<18} {who:<15} "
    kind, text = m["kind"], m["text"]
    if kind == "tool_use":
        body = "→ " + cut(text, _LINE)
    elif kind == "tool_result":
        body = ("← error: " if d.get("is_error") else "← ") + _shorten(text)
    else:
        body = text if kind == "text" else f"{kind}: {text}"
    return head + body.replace("\n", "\n" + " " * len(head))


# ---------------- the harness (versioned in the database) ----------------

_HARNESS = "/api/factory/harness"


def _bare(path: str) -> str:
    """A path as the CLI names it (the API lists harness files as `harness/<path>`)."""
    return path.removeprefix("harness/")


def harness_ls(c: Client, rev: int | None = None) -> tuple[dict, str]:
    doc = c.get(_HARNESS, rev=rev)
    files = sorted(({"path": _bare(f["path"]), "kind": f["kind"], "size": f["size"]}
                    for f in doc["files"]), key=lambda f: f["path"])
    data = {"rev": doc["rev"], "files": files}
    return data, f"harness rev {doc['rev']}\n" + _table(
        ["PATH", "KIND", "SIZE"], [[f["path"], f["kind"], str(f["size"])] for f in files])


def harness_show(c: Client, path: str, rev: int | None = None) -> tuple[dict, str]:
    doc = c.get(f"{_HARNESS}/file", path="harness/" + _bare(path), rev=rev)
    data = {"path": _bare(doc["path"]), "rev": doc["rev"], "content": doc["content"]}
    return data, doc["content"].removesuffix("\n")


def harness_history(c: Client, limit: int) -> tuple[list, str]:
    rows = [{**r, "changed": [_bare(p) for p in r["changed"]]}
            for r in c.get(f"{_HARNESS}/history", limit=limit)]
    return rows, _table(["REV", "WHEN", "AUTHOR", "REASON", "CHANGED"], [
        [str(r["rev"]), ago(r["ts"]), r["author"], cut(r["reason"], 50),
         ", ".join(r["changed"]) or "-"] for r in rows])


def harness_diff(c: Client, a: int, b: int | None = None) -> tuple[dict, str]:
    """Revision `a` → `b` (default: the active one), a unified diff per file."""
    b = c.get(_HARNESS)["rev"] if b is None else b
    files = [{**f, "path": _bare(f["path"])}
             for f in c.get(f"{_HARNESS}/diff", **{"from": a, "to": b})["files"]]
    data = {"from": a, "to": b, "files": files}
    if not files:
        return data, f"no differences between rev {a} and rev {b}"
    return data, "\n".join(f"== {f['path']} ({f['status']}) ==\n{f['diff']}" for f in files)


def harness_content(c: Client, path: str) -> tuple[str, int] | None:
    """A harness file of the active revision and that revision; None when
    there is none."""
    try:
        doc = c.get(f"{_HARNESS}/file", path="harness/" + _bare(path))
    except ApiError as exc:
        if exc.status != 404:
            raise
        return None
    return doc["content"], doc["rev"]


def harness_put(c: Client, path: str, content: str, reason: str, base_rev: int | None = None) -> str:
    r = c.put(f"{_HARNESS}/file", {"path": _bare(path), "content": content, "reason": reason,
                                   "base_rev": base_rev})
    return (f"harness rev {r['rev']}: {_bare(path)}" if r["changed"]
            else f"no change (harness rev {r['rev']})")


def harness_rollback(c: Client, rev: int, reason: str) -> str:
    r = c.post(f"{_HARNESS}/rollback", {"rev": rev, "reason": reason})
    return (f"harness rev {r['rev']}: rollback to rev {rev}" if r["changed"]
            else f"no change: rev {rev} matches the active harness (rev {r['rev']})")


# ---------------- projects ----------------

_PROJECTS = "/api/projects"


def projects(c: Client) -> tuple[list, str]:
    rows = c.get(_PROJECTS)
    return rows, _table(["KEY", "NAME", "REV"], [[p["key"], p["name"], str(p["rev"])] for p in rows])


def _project_key(c: Client, key: str | None) -> str:
    """`key`, else the client's project, else the server's only one."""
    if key or c.project:
        return key or c.project
    keys = [p["key"] for p in c.get(_PROJECTS)]
    if len(keys) != 1:
        raise ApiError(f"{len(keys)} projects ({', '.join(keys)}); pass --project")
    return keys[0]


def project_create(c: Client, key: str, name: str) -> str:
    """A new project from the package's default profile."""
    r = c.post(_PROJECTS, {"key": key, "name": name})
    return f"project {r['key']} ({r['name']}) created: rev {r['rev']}"


def project_files(c: Client, key: str | None, rev: int | None = None) -> dict:
    """A project's files at a revision and its registered repos as a pool.toml."""
    return c.get(f"{_PROJECTS}/{quote(_project_key(c, key), safe='')}/files", rev=rev)


def project_import(c: Client, key: str | None, files: dict[str, str], pool: str,
                   reason: str) -> str:
    key = _project_key(c, key)
    r = c.put(f"{_PROJECTS}/{quote(key, safe='')}/files",
              {"files": files, "pool": pool, "reason": reason})
    return (f"project {key}: " + (f"rev {r['rev']}" if r["changed"] else f"no change (rev {r['rev']})")
            + f"; newly registered repos: {', '.join(r['registered']) or 'none'}")
