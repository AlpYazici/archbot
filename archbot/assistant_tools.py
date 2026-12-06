"""The Assistant's live tools — Jira search and issues, Confluence pages, and
issue proposals — as one run's MCP server on a Unix socket.

The Assistant's container holds no tracker or wiki credential: the bot calls
Jira and Confluence on its behalf, with its own clients, and returns the
text. Per run, `ToolServer` listens on a fresh socket under `run_dir`;
agent_command mounts that one directory (read-only) into the Assistant's
container and points the CLI at `archbot-tools` (tools_relay.py), which
relays the CLI's stdio JSON-RPC to it. No other role gets the mount, so the
socket is the whole grant and it ends with the run.

The job roles that only read — the technical analyst, the planner, the
plan critic, the reviewer (engine `live_tools`) — get the same server
with the reads alone (`read_only`).

Tools (MCP `tools/list`): `jira_search` (JQL), `jira_issue` (fields,
analysis links, sub-tasks, the latest comments), `confluence_page` (by id
or URL) — read-only — and `propose_issue`, which only records a proposal: a
`create_issue` action a person confirms in the dashboard (assistant.py's
actions); `create_issue` below runs it then, through the tracker (never an
assignee, dry-run gated). Each call's text is capped at `MAX_TEXT`."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Self

from . import project_scope
from .confluence_storage import storage_to_text

log = logging.getLogger(__name__)

MAX_TEXT = 30_000        # characters of one tool answer
SEARCH_MAX = 50          # issues of one search
COMMENTS = 10            # the latest comments of an issue
PROPOSALS_MAX = 5        # issue proposals of one run
_LINE_MAX = 1 << 20      # bytes of one JSON-RPC request line (asyncio's default: 64 KiB)
SOCKET = "tools.sock"    # the socket's name in its run directory
_BASE_MAX = 70           # a longer base would break the AF_UNIX path limit (104-108 bytes)

_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]+-\d+$")


class ToolError(Exception):
    """A tool call the Assistant should correct (the text says how)."""


def run_dir(settings) -> Path:
    """Where the per-run socket directories live: next to the database, on
    the data volume container mode mounts from."""
    return Path(settings.db_path).resolve().parent / "run"


TOOLS = [
    {"name": "jira_search",
     "description": ("Search Jira with JQL (read-only, live). Returns key, type, status, assignee, "
                     "parent, last update and summary per issue; open one with jira_issue."),
     "inputSchema": {"type": "object", "properties": {
         "jql": {"type": "string", "description": "e.g. project = ACME AND statusCategory != Done"},
         "limit": {"type": "integer", "minimum": 1, "maximum": SEARCH_MAX, "default": 20}},
         "required": ["jql"]}},
    {"name": "jira_issue",
     "description": ("One Jira issue (read-only, live): type, status, assignee, parent, components, "
                     "description, the business / technical analysis links, sub-tasks and the "
                     "latest comments."),
     "inputSchema": {"type": "object", "properties": {
         "key": {"type": "string", "description": "the issue key, e.g. ACME-1052"}},
         "required": ["key"]}},
    {"name": "confluence_page",
     "description": ("One Confluence page as text (read-only, live) — e.g. an analysis an issue "
                     "links. Give its id or its URL."),
     "inputSchema": {"type": "object", "properties": {
         "page": {"type": "string", "description": "the page id or URL"}},
         "required": ["page"]}},
    {"name": "propose_issue",
     "description": ("Propose a new Jira issue. Nothing is created: a person confirms the proposal "
                     "in the dashboard, then the bot creates it, unassigned. Never say it was "
                     "created. A sub-task needs its parent."),
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string", "description": "the Jira project key, e.g. ACME"},
         "issue_type": {"type": "string", "description": "e.g. Task, Bug, Story, Sub-task"},
         "summary": {"type": "string"},
         "description": {"type": "string", "description": "markdown"},
         "parent": {"type": "string", "description": "the parent's key (a sub-task's)"}},
         "required": ["project", "issue_type", "summary", "description"]}},
]


def _key(value) -> str:
    key = str(value or "").strip().upper()
    if not _KEY_RE.match(key):
        raise ToolError(f"not an issue key: {value!r} (e.g. ACME-1052)")
    return key


def _project_keys(engine) -> set[str]:
    """Every project's Jira project keys."""
    reg = engine.projects
    return {k for p in reg for k in reg.get(p).active().profile.tracker.project_keys}


_ORDER_RE = re.compile(r"\bORDER\s+BY\b.*$", re.IGNORECASE | re.DOTALL)


def _balanced(jql: str) -> bool:
    """Parentheses that never close more than they opened, quotes closed: a
    clause that cannot step out of the project scope around it."""
    depth, quote, escaped = 0, None, False
    for ch in jql:
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch in "()":
            depth += 1 if ch == "(" else -1
            if depth < 0:
                return False
    return depth == 0 and quote is None


def _scoped_jql(engine, jql: str) -> str:
    """`jql` within the configured projects' Jira keys — the bot's account
    may see more of the site than the factory works on."""
    keys = sorted(_project_keys(engine))
    if not keys:
        raise ToolError("no Jira project is configured")
    m = _ORDER_RE.search(jql)
    where, order = (jql[:m.start()].strip(), m.group(0)) if m else (jql, "")
    if not _balanced(where):
        raise ToolError("unbalanced parentheses or quotes in the JQL")
    scoped = "project in (" + ", ".join(f'"{k}"' for k in keys) + ")"
    return " ".join(filter(None, [scoped, f"AND ({where})" if where else "", order]))


def _in_projects(engine, key: str) -> str:
    if key.rpartition("-")[0] not in _project_keys(engine):
        raise ToolError(f"{key} is not in the configured Jira projects")
    return key


def _scope(engine, key: str | None):
    """The archbot project of an issue (its fields, its tracker names)."""
    return project_scope.scope(engine.projects.for_issue(key))


async def jira_search(engine, args: dict) -> str:
    jql = str(args.get("jql") or "").strip()
    if not jql:
        raise ToolError("jql is empty")
    limit = max(1, min(int(args.get("limit") or 20), SEARCH_MAX))
    keys = _project_keys(engine)
    with _scope(engine, None):
        async with engine.tracker_factory() as tr:
            found = await tr.search(_scoped_jql(engine, jql), limit=limit)
    found = [it for it in found if str(it.get("key") or "").rpartition("-")[0] in keys]
    lines = [f"{len(found)} issue(s) for: {jql}"]
    for it in found:
        lines.append(" · ".join(filter(None, [
            it.get("key"), it.get("type"), it.get("status"),
            it.get("assignee_name") or "unassigned",
            f"parent {it['parent']}" if it.get("parent") else None,
            f"updated {(it.get('updated') or '')[:10]}" if it.get("updated") else None,
        ])) + f" — {it.get('summary', '')}")
    return "\n".join(lines)


async def jira_issue(engine, args: dict) -> str:
    key = _in_projects(engine, _key(args.get("key")))
    with _scope(engine, key):
        async with engine.tracker_factory() as tr:
            issue = await tr.get_issue(key)                     # with its comments
            listed = await tr.search(f"key = {key}", limit=1)   # the assignee's name
    row, comments = (listed[0] if listed else {}), issue.comments
    parent = issue.parent or {}
    lines = [f"# {issue.identifier} — {issue.title}", issue.url,
             (f"type: {issue.issue_type or '?'} · status: {issue.state or row.get('status') or '?'}"
             f" · assignee: {row.get('assignee_name') or 'unassigned'}"),
             f"parent: {parent.get('identifier')} — {parent.get('title', '')}" if parent else "parent: none",
             f"components: {', '.join(issue.components) or 'none'} · labels: {', '.join(issue.labels) or 'none'}"]
    if issue.business_analysis_url:
        lines.append(f"business analysis: {issue.business_analysis_url}")
    if issue.technical_analysis_url:
        lines.append(f"technical analysis: {issue.technical_analysis_url}")
    lines += ["", "## Description", issue.description or "(none)"]
    if issue.sub_issues:
        lines += ["", "## Sub-tasks"] + [
            f"- {s.get('identifier')} · {s.get('state') or '?'} — {s.get('title', '')}"
            for s in issue.sub_issues]
    if comments:
        lines += ["", f"## Comments (latest {min(len(comments), COMMENTS)} of {len(comments)})"]
        for c in comments[-COMMENTS:]:
            when = c.created_at.isoformat()[:16] if c.created_at else "?"
            lines += [f"### {c.user_name or '?'} · {when}", c.body]
    return "\n".join(lines)


async def confluence_page(engine, args: dict) -> str:
    ref = str(args.get("page") or "").strip()
    with _scope(engine, None):
        async with engine.confluence_factory() as cf:
            page_id = ref if ref.isdigit() else cf.page_id_from_url(ref)
            if not page_id:
                raise ToolError(f"not a page id or Confluence page URL: {ref!r}")
            page = await cf.get_page(page_id)
    return f"# {page.title}\n{page.url}\nupdated: {page.updated or '?'}\n\n{storage_to_text(page.storage)}"


async def propose_issue(engine, args: dict) -> tuple[dict, str]:
    """A validated `create_issue` proposal: (the action's data, its
    description)."""
    project = str(args.get("project") or "").strip().upper()
    issue_type = str(args.get("issue_type") or "").strip()
    summary = " ".join(str(args.get("summary") or "").split())
    description = str(args.get("description") or "").strip()
    parent = _key(args["parent"]) if args.get("parent") else None
    known = _project_keys(engine)
    if project not in known:
        raise ToolError(f"unknown Jira project {project!r} (one of {', '.join(sorted(known)) or 'none'})")
    if not issue_type or len(issue_type) > 40:
        raise ToolError("issue_type is missing")
    if not 5 <= len(summary) <= 250:
        raise ToolError("the summary must be 5-250 characters")
    if not description:
        raise ToolError("the description is empty")
    if "sub" in issue_type.lower() and not parent:
        raise ToolError("a sub-task needs its parent")
    if parent:
        if parent.rpartition("-")[0] != project:
            raise ToolError(f"the parent {parent} is not in {project}")
        with _scope(engine, parent):
            async with engine.tracker_factory() as tr:
                await tr.get_issue(parent)          # raises when there is no such issue
    issue = {"project": project, "issue_type": issue_type, "summary": summary,
             "description": description, "parent": parent}
    where = f" under {parent}" if parent else ""
    action = {"action_id": uuid.uuid4().hex[:12], "kind": "create_issue", "job_id": "",
              "text": f"{project} {issue_type}{where}: {summary}\n\n{description}",
              "status": "pending", "issue": issue}
    return action, f"create a {project} {issue_type}{where}: {summary}"


async def create_issue(engine, issue: dict, actor: str) -> tuple[bool, str]:
    """A confirmed `create_issue` proposal → the new issue (unassigned)."""
    body = f"{issue['description']}\n\n---\nProposed by the archbot Assistant; confirmed by {actor}."
    with _scope(engine, f"{issue['project']}-1"):
        async with engine.tracker_factory() as tr:
            key = await tr.create_issue(issue["project"], issue["issue_type"], issue["summary"],
                                        body, parent=issue.get("parent"))
    return (True, f"created {key}") if key else (False, "not created (dry run)")


_READ = {"jira_search": jira_search, "jira_issue": jira_issue, "confluence_page": confluence_page}


def _error(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


class ToolServer:
    """One run's MCP server (newline-delimited JSON-RPC, the stdio framing the
    relay passes through) on `path`; `proposals` collects the run's validated
    `propose_issue` calls for assistant.py to keep. `read_only`: the job
    roles' set — the reads alone, no `propose_issue`."""

    def __init__(self, engine, path: Path, read_only: bool = False):
        self.engine, self.path, self.read_only = engine, path, read_only
        self.proposals: list[tuple[dict, str]] = []
        self._server: asyncio.AbstractServer | None = None

    @classmethod
    def for_run(cls, engine, read_only: bool = False) -> ToolServer:
        """A fresh socket under `run_dir` — under the temp dir when that path
        is too long for a socket (on the host only; the data volume's
        is short)."""
        base = run_dir(engine.settings)
        if len(str(base)) > _BASE_MAX:
            base = Path(tempfile.gettempdir()) / "archbot-run"
        return cls(engine, base / f"t{uuid.uuid4().hex[:12]}" / SOCKET, read_only)

    async def __aenter__(self) -> Self:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.unlink(missing_ok=True)
        self._server = await asyncio.start_unix_server(self._client, path=str(self.path), limit=_LINE_MAX)
        os.chmod(self.path, 0o600)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        self.path.unlink(missing_ok=True)
        try:
            self.path.parent.rmdir()
        except OSError:
            pass

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while line := await reader.readline():
                try:
                    msg = json.loads(line)
                except ValueError:
                    reply = _error(None, -32700, "parse error")
                else:
                    reply = await self.handle(msg) if isinstance(msg, dict) else _error(None, -32600, "not an object")
                if reply is not None:
                    writer.write(json.dumps(reply).encode() + b"\n")
                    await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except ValueError:   # a line over _LINE_MAX: the client is broken, not the server
            log.warning("assistant tools: a request line over %d bytes — connection closed", _LINE_MAX)
        finally:
            writer.close()

    async def handle(self, msg: dict) -> dict | None:
        """One JSON-RPC message → its response (None for a notification)."""
        mid, method = msg.get("id"), msg.get("method")
        if mid is None:
            return None
        params = msg.get("params") or {}
        if not isinstance(params, dict) or not isinstance(params.get("arguments") or {}, dict):
            return _error(mid, -32602, "params and their arguments must be objects")
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "archbot", "version": "1"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [t for t in TOOLS if t["name"] in _READ] if self.read_only else TOOLS}
        elif method == "tools/call":
            text, failed = await self.call(params.get("name"), params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}], "isError": failed}
        else:
            return _error(mid, -32601, f"unknown method {method}")
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    async def call(self, name: str | None, args: dict) -> tuple[str, bool]:
        """A tool's text and whether it failed (a failure says why)."""
        try:
            if name == "propose_issue" and not self.read_only:
                if len(self.proposals) >= PROPOSALS_MAX:
                    raise ToolError(f"at most {PROPOSALS_MAX} proposals per answer")
                action, words = await propose_issue(self.engine, args)
                self.proposals.append((action, words))
                return f"Proposed ({action['action_id']}): {words}. A person confirms it in the dashboard.", False
            fn = _READ.get(name or "")
            if fn is None:
                raise ToolError(f"unknown tool {name!r}")
            text = await fn(self.engine, args)
            # The privacy rules a job's tracker texts get (credentials, the
            # project's patterns, invisible characters).
            key = str(args.get("key") or "").strip().upper() or None
            with _scope(self.engine, key if key and _KEY_RE.match(key) else None):
                text, _ = self.engine.mask(text, key, f"tool {name}")
            return (text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "\n… (cut)"), False
        except ToolError as exc:
            return str(exc), True
        except Exception as exc:  # noqa: BLE001 — the Assistant reads the failure, the run goes on
            log.warning("assistant tool %s failed: %s", name, exc)
            return f"{name} failed: {type(exc).__name__}: {exc}"[:600], True
