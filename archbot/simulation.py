"""Offline end-to-end simulation harness.

Wires the real Engine, real WorktreeSandbox (against a throwaway local git
remote), and real git_ops — but replaces the two external services:

  - The agent is replaced by a StubRunner that writes a deterministic change
    and streams a few stream-json events (a tool call, its result, the final
    text) through the real message mapping, so every job has a conversation.
  - Jira is replaced by a RecordingTracker that captures every comment,
    attachment and state change instead of hitting the network.

This proves the full control flow — webhook trigger -> plan -> approval ->
branch-from-latest-test -> commit -> push -> draft PR -> link back — with no
network, no API spend, and no writes to any real system. Used by both the
`simulate` CLI command and the e2e test.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Self

from . import git_ops
from .adf import mention_text
from .config import RepoConfig, Settings
from .confluence_client import Page
from .engine import Engine
from .models import AgentResult, Comment, IssueContext, Person, RunUsage, TriggerEvent, TriggerKind
from .projects import Projects
from .repos import RepoRegistry

# Usage every successful stub run reports, so the engine's accumulation is
# exercised end-to-end offline. Failed runs report none (as the real CLI does
# when it never emits a `result` event).
STUB_USAGE = RunUsage(
    input_tokens=1000, output_tokens=200, cache_read_tokens=500,
    cache_creation_tokens=100, cost_usd=0.01, duration_ms=1500, num_turns=2,
)

# What the stub screenshotter writes by default: the PNG signature is all
# the engine checks of a file's content.
STUB_PNG = b"\x89PNG\r\n\x1a\n" + bytes(56)


def _assistant(*blocks: dict) -> dict:
    return {"type": "assistant", "message": {"content": list(blocks)}}


async def call_tool(socket_path: str, name: str, args: dict) -> dict:
    """One MCP `tools/call` on a tools socket (assistant_tools.ToolServer),
    after the `initialize` handshake, as the CLI's relay sends it; the
    call's `result`."""
    reader, writer = await asyncio.open_unix_connection(socket_path)
    try:
        for msg in ({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                     "params": {"protocolVersion": "2025-06-18"}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": name, "arguments": args}}):
            writer.write(json.dumps(msg).encode() + b"\n")
        await writer.drain()
        await reader.readline()                                  # the handshake's answer
        return json.loads(await reader.readline())["result"]
    finally:
        writer.close()


async def _stream(handle, text: str, tool: tuple[str, dict, str] | None = None,
                  thinking: str | None = None) -> None:
    """What a live run streams, through the runner's own mapping
    (`RunHandle.emit`): thinking, a tool call and its result, the final text."""
    if handle is None:
        return
    if thinking:
        await handle.emit(_assistant({"type": "thinking", "thinking": thinking}))
    if tool:
        name, inp, out = tool
        await handle.emit(_assistant({"type": "tool_use", "id": "toolu_stub", "name": name, "input": inp}))
        await handle.emit({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_stub", "content": out}]}})
    await handle.emit(_assistant({"type": "text", "text": text}))


class RecordingTracker:
    """Stand-in for JiraClient, implementing the `Tracker` protocol. Shares
    one state dict across factory calls."""

    def __init__(self, state: dict):
        self.state = state

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def get_issue(self, issue_id: str) -> IssueContext:
        # `issues` maps extra ids (e.g. child issues) to their own contexts;
        # anything else gets the main issue.
        extra = self.state.get("issues") or {}
        return extra.get(issue_id, self.state["issue"])

    async def comments(self, issue_id: str) -> list[Comment]:
        return list((await self.get_issue(issue_id)).comments)

    async def changelog(self, issue_id: str) -> list[dict]:
        # `changelogs` maps issue id -> its histories [{id, created, items}].
        return list((self.state.get("changelogs") or {}).get(issue_id, []))

    async def post_comment(self, issue_id: str, body: str, mention: Person | None = None) -> str:
        # The mention is recorded as "@name" in the text and by accountId in
        # `mentions` (what Jira would notify).
        self.state["comments"].append(mention_text(body, mention))
        if mention is not None:
            self.state.setdefault("mentions", []).append({"issue": issue_id, "to": mention.account_id})
        return f"comment_{len(self.state['comments'])}"

    async def attach(self, issue_id: str, url: str, title: str, subtitle=None) -> str:
        self.state["attachments"].append({"issue": issue_id, "url": url, "title": title})
        return "att_1"

    async def transition(self, issue: IssueContext, status_name: str) -> bool:
        self.state["state_changes"].append({"issue": issue.id, "state": status_name})
        return True

    async def log_work(self, issue_id: str, seconds: int, comment: str) -> bool:
        self.state["worklogs"].append({"issue": issue_id, "seconds": seconds})
        return True

    async def set_field(self, issue_id: str, field: str, value) -> bool:
        self.state.setdefault("fields", []).append({"issue": issue_id, "field": field, "value": value})
        return True

    async def search(self, jql: str, limit: int = 300) -> list[dict]:
        return list(self.state.get("search", []))[:limit]

    async def create_issue(self, project, issue_type, summary, description, labels=None, parent=None):
        self.state.setdefault("created", []).append(
            {"project": project, "type": issue_type, "summary": summary, "description": description,
             "labels": labels or [], "parent": parent})
        return f"{project}-{900 + len(self.state['created'])}"

    async def upload_attachment(self, issue_id: str, filename: str, data: bytes,
                                content_type: str) -> str:
        uploads = self.state.setdefault("uploads", [])
        uploads.append({"issue": issue_id, "filename": filename, "data": data,
                        "content_type": content_type})
        return f"upload_{len(uploads)}"

    async def delete_attachment(self, attachment_id: str) -> None:
        self.state.setdefault("deleted_attachments", []).append(attachment_id)

    async def download_file(self, url: str, max_bytes: int) -> bytes | None:
        # `files` maps url -> bytes for image-ingestion tests; unknown urls fail.
        return (self.state.get("files") or {}).get(url)

    async def me(self) -> str:
        return "bot_1"


class StubConfluence:
    """Stand-in for ConfluenceClient over `state["pages"]` (list of Page).
    Links look like `https://wiki.example/pages/<id>`; writes are recorded."""

    def __init__(self, state: dict):
        self.state = state

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def _pages(self) -> list:
        return self.state.setdefault("pages", [])

    def page_id_from_url(self, url: str) -> str | None:
        return url.rsplit("/", 1)[-1] if url.startswith("https://wiki.example/pages/") else None

    async def get_page(self, page_id: str):
        return next(p for p in self._pages() if p.id == page_id)

    async def find_page(self, space_key: str, title: str):
        return next((p for p in self._pages() if p.title == title), None)

    async def create_page(self, space_id: str, parent_id: str | None, title: str, storage: str):
        page = Page(id=str(9000 + len(self._pages())), title=title, version=1,
                    space_id=space_id, parent_id=parent_id, storage=storage,
                    url=f"https://wiki.example/pages/{9000 + len(self._pages())}")
        self._pages().append(page)
        self.state.setdefault("page_writes", []).append(("create", title))
        return page

    async def update_page(self, page, storage: str, title: str | None = None):
        page.storage, page.version = storage, page.version + 1
        self.state.setdefault("page_writes", []).append(("update", page.title))
        return page


class StubRunner:
    """Stand-in for AgentRunner. Deterministic, no subprocess.

    `fail_impl_keys` fails implement only for the repos whose key appears in
    the workdir path — exercises partial multi-repo failure."""

    def __init__(
        self,
        settings: Settings,
        projects: Projects | None = None,   # AgentRunner's; the stub reads no configuration
        make_change: bool = True,
        fail: bool = False,
        fail_impl_keys: tuple[str, ...] = (),
    ):
        self.settings = settings
        self.make_change = make_change
        self.fail = fail
        self.fail_impl_keys = fail_impl_keys
        self.sessions: list = []  # session_id received per call (to assert resume)
        self.fix_calls: list[str] = []   # failure payload per fix call (verify loop)
        self.fix_writes: list[str] = []  # files each fix turn writes (test-edit guard)
        # Each fix turn also edits feature.txt: one that changes no file is a
        # stuck fix loop the engine stops.
        self.fix_progress = True
        # Self-review scripting: outputs popped per review_diff call (exhausted
        # ⇒ OK verdict) and the (plan, diff) each call received.
        self.review_outputs: list[str] = []
        self.review_calls: list[dict] = []
        # Refute pass scripting: outputs popped per refute_finding call
        # (exhausted => confirmed) and the finding each call received.
        self.refute_outputs: list[str] = []
        self.refute_calls: list[str] = []
        # The check of a PR author's explanation: outputs popped per call
        # (exhausted => rejected) and what each call received.
        self.explanation_outputs: list[str] = []
        self.explanation_calls: list[dict] = []
        # Plan / gate re-plan scripting: outputs popped per call.
        self.plan_outputs: list[str] = []
        self.replan_outputs: list[str] = []
        # (phase, effort_override) per write-phase call — tier tests assert these.
        self.efforts: list[tuple[str, str | None]] = []

    async def plan(self, issue: IssueContext, workdir: str, session_id=None, agent_home=None, on_step=None, handle=None, effort_override=None, tools=None) -> AgentResult:
        self.sessions.append(session_id)
        self.tool_sockets = [*getattr(self, "tool_sockets", []), ("planner", tools)]
        self.efforts.append(("plan", effort_override))
        if on_step:
            on_step({"kind": "thinking", "text": "reviewing the code"})
        if self.fail:
            return AgentResult(ok=False, error="stub failure")
        text = (self.plan_outputs.pop(0) if self.plan_outputs else
                f"1. Read `on_test.txt`.\n2. Add `feature.txt` for {issue.identifier}.\n"
                "3. Verify file exists.\n<questions></questions>")
        await _stream(handle, text, ("Read", {"file_path": "on_test.txt"}, "base"),
                      thinking="Where would a feature flag live in this repo?")
        return AgentResult(ok=True, session_id="sess-stub", usage=STUB_USAGE, text=text)

    async def technical_analysis(self, issue: IssueContext, workdir: str, *, title, headings, tables,
                                 business_text=None, related=None, feedback=None, session_id=None,
                                 agent_home=None, on_step=None, handle=None, model_override=None,
                                 tools=None) -> AgentResult:
        # `analysis_outputs` scripts the answers (popped per call).
        self.analysis_calls = getattr(self, "analysis_calls", [])
        self.analysis_calls.append({"title": title, "headings": headings, "feedback": feedback,
                                    "session": session_id, "business_text": business_text,
                                    "related": dict(related or {}), "model": model_override,
                                    "tools": tools})
        outputs = getattr(self, "analysis_outputs", [])
        text = outputs.pop(0) if outputs else "<document></document>"
        await _stream(handle, text, ("Grep", {"pattern": "flag", "path": "."}, "No matches found"))
        return AgentResult(ok=True, session_id="sess-analysis", usage=STUB_USAGE, text=text)

    async def analyst(self, role, system, prompt, workdir, *, related=None, effort="medium",
                      agent_home=None, on_step=None, handle=None, knowledge=True, tools=None) -> AgentResult:
        # `analyst_outputs[role]` scripts the answers per role (popped per call).
        self.analyst_calls = getattr(self, "analyst_calls", [])
        self.analyst_calls.append({"role": role, "system": system, "prompt": prompt, "related": dict(related or {}),
                                   "effort": effort, "knowledge": knowledge, "tools": tools})
        outputs = getattr(self, "analyst_outputs", {}).get(role, [])
        text = outputs.pop(0) if outputs else "<findings>[]</findings>"
        return AgentResult(ok=True, session_id=f"sess-{role}", usage=STUB_USAGE, text=text)

    async def assistant(self, prompt, workdir, *, repos, session_id=None, agent_home=None,
                        handle=None, model=None, tools=None) -> AgentResult:
        # `assistant_outputs` scripts the answers (popped per call); the
        # session is the one resumed, else a new one per call; the model
        # that ran is the one picked, else the role's (sonnet).
        # `assistant_tool_calls` scripts (name, arguments) calls on the run's
        # tools socket, as the CLI makes them; their texts in `tool_results`.
        self.assistant_calls = getattr(self, "assistant_calls", [])
        self.assistant_calls.append({"prompt": prompt, "workdir": workdir, "repos": dict(repos),
                                     "session": session_id, "agent_home": agent_home,
                                     "model": model, "tools": tools})
        if self.fail:
            return AgentResult(ok=False, error="stub failure")
        self.tool_results = getattr(self, "tool_results", [])
        for name, args in getattr(self, "assistant_tool_calls", []):
            self.tool_results.append(await call_tool(tools, name, args))
        outputs = getattr(self, "assistant_outputs", [])
        text = outputs.pop(0) if outputs else "Nothing stands out (see `FACTORY.md`)."
        await _stream(handle, text, ("Read", {"file_path": "/factory/FACTORY.md"}, "# Factory index"))
        session = session_id or f"sess-assistant-{len(self.assistant_calls)}"
        return AgentResult(ok=True, session_id=session, usage=STUB_USAGE, text=text,
                           model=model or "sonnet")

    async def write_tests(self, issue: IssueContext, interfaces, workdir: str, agent_home=None, on_step=None, handle=None) -> AgentResult:
        # The separate test writer: `tester_writes` scripts the files it
        # writes (default: one test file per criterion of three); each call
        # records what it was given and saw.
        self.tester_calls = getattr(self, "tester_calls", [])
        self.tester_calls.append({"interfaces": interfaces, "workdir": workdir,
                                  "agent_home": agent_home,
                                  "criteria": issue.acceptance_criteria,
                                  "saw_feature": (Path(workdir) / "feature.txt").exists()})
        writes = getattr(self, "tester_writes", None)
        if writes is None:
            writes = {f"tests/test_ac{i}.py": f"def test_ac{i}():\n    assert open('feature.txt').read()\n"
                      for i in (1, 2, 3)}
        for name, body in writes.items():
            (Path(workdir) / name).parent.mkdir(parents=True, exist_ok=True)
            (Path(workdir) / name).write_text(body)
        text = "Wrote " + ", ".join(f"`{n}`" for n in writes) + "."
        await _stream(handle, text, ("Write", {"file_path": next(iter(writes), "tests")}, "ok"))
        return AgentResult(ok=True, session_id="sess-tester", usage=STUB_USAGE, text=text)

    async def screenshots(self, issue: IssueContext, plan_text, changed, workdir: str,
                          shots_dir: str, cache_dir: str, agent_home=None, on_step=None,
                          handle=None) -> AgentResult:
        # The screenshotter: `shot_writes` scripts the files it leaves in the
        # shots dir (default: a PNG per changed file, named by its stem),
        # `shot_text` its answer (default: a caption per file), `shot_error`
        # a failed run; each call records what it was given and saw.
        self.shot_calls = getattr(self, "shot_calls", [])
        self.shot_calls.append({"workdir": workdir, "shots_dir": shots_dir, "cache_dir": cache_dir,
                                "agent_home": agent_home, "changed": list(changed),
                                "plan": plan_text,
                                "files": sorted(str(p.relative_to(workdir)) for p in Path(workdir).rglob("*")
                                                if p.is_file() and ".git" not in p.parts)})
        if error := getattr(self, "shot_error", None):
            return AgentResult(ok=False, error=error)
        writes = getattr(self, "shot_writes", None)
        if writes is None:
            writes = {f"{Path(c).stem.lower()}.png": STUB_PNG for c in changed}
        for name, data in writes.items():
            (Path(shots_dir) / name).write_bytes(data)
        text = getattr(self, "shot_text", None) or (
            "<screenshots>\n" + "\n".join(f"{n} | {Path(n).stem} as changed" for n in writes)
            + "\n</screenshots>")
        await _stream(handle, text, ("Bash", {"command": "archbot-shot page.html shot.png"}, "ok"))
        return AgentResult(ok=True, session_id="sess-shots", usage=STUB_USAGE, text=text)

    async def implement(self, issue: IssueContext, plan_text, workdir: str, session_id=None, agent_home=None, on_step=None, handle=None, effort_override=None, model_override=None, tests=None) -> AgentResult:
        self.efforts.append(("implement", effort_override))
        self.implement_calls = getattr(self, "implement_calls", [])
        self.implement_calls.append({"session": session_id, "criteria": issue.acceptance_criteria,
                                     "model": model_override, "tests": tests,
                                     "workdir": workdir, "agent_home": agent_home,
                                     "files": sorted(str(p.relative_to(workdir)) for p in Path(workdir).rglob("*")
                                                     if p.is_file() and ".git" not in p.parts)})
        for name, body in getattr(self, "implement_writes", {}).items():
            (Path(workdir) / name).parent.mkdir(parents=True, exist_ok=True)
            (Path(workdir) / name).write_text(body)
        if on_step:
            on_step({"kind": "tool", "tool": "Write", "text": "feature.txt"})
        if self.fail or any(f"/{k}/" in workdir for k in self.fail_impl_keys):
            return AgentResult(ok=False, error="stub failure")
        if self.make_change:
            (Path(workdir) / "feature.txt").write_text(f"implemented {issue.identifier}\n")
        text = f"Added `feature.txt` implementing {issue.identifier}."
        await _stream(handle, text, ("Write", {"file_path": "feature.txt",
                                               "content": f"implemented {issue.identifier}\n"},
                                     "File created successfully at: feature.txt"))
        return AgentResult(ok=True, session_id="sess-stub", usage=STUB_USAGE, text=text)

    async def fix(self, issue: IssueContext, failures_text, workdir: str, session_id=None, agent_home=None, on_step=None, handle=None, model_override=None) -> AgentResult:
        self.fix_models = getattr(self, "fix_models", [])
        self.fix_models.append(model_override)
        self.sessions.append(session_id)
        self.fix_calls.append(failures_text)
        for name in self.fix_writes:
            (Path(workdir) / name).write_text(f"fix attempt {len(self.fix_calls)}\n")
        feature = Path(workdir) / "feature.txt"
        if self.fix_progress and feature.is_file():
            feature.write_text(feature.read_text() + f"fixed (attempt {len(self.fix_calls)})\n")
        await _stream(handle, "fix applied", ("Bash", {"command": "ls"}, "feature.txt\non_test.txt"))
        return AgentResult(ok=True, session_id="sess-stub", usage=STUB_USAGE, text="fix applied")

    async def review_diff(self, issue: IssueContext, plan_text, diff_text, workdir: str, agent_home=None, on_step=None, handle=None, effort_override=None, integrity=None, tools=None, model_override=None, previous=None, guidance_ref=None, closed=None) -> AgentResult:
        self.tool_sockets = [*getattr(self, "tool_sockets", []), ("reviewer", tools)]
        # Fresh session by contract: the engine passes NO session id here.
        self.review_calls.append({"plan": plan_text, "diff": diff_text, "effort": effort_override,
                                  "integrity": integrity, "agent_home": agent_home,
                                  "model": model_override, "previous": previous,
                                  "guidance_ref": guidance_ref, "closed": closed})
        text = self.review_outputs.pop(0) if self.review_outputs else "<verdict>OK</verdict>"
        await _stream(handle, text, ("Read", {"file_path": "feature.txt"}, "implemented"))
        return AgentResult(ok=True, session_id="sess-review", usage=STUB_USAGE, text=text)

    async def refute_finding(self, issue: IssueContext, finding, diff_text, workdir: str, agent_home=None, on_step=None, handle=None, guidance_ref=None) -> AgentResult:
        # Fresh session by contract, like review_diff.
        self.refute_calls.append(finding)
        text = (self.refute_outputs.pop(0) if self.refute_outputs
                else "<verdict>confirmed</verdict><reason>feature.txt:1 is as reported</reason>")
        await _stream(handle, text, ("Read", {"file_path": "feature.txt"}, "implemented"))
        return AgentResult(ok=True, session_id="sess-refute", usage=STUB_USAGE, text=text)

    async def check_explanation(self, issue: IssueContext, finding, explanation, diff_text, workdir: str, agent_home=None, on_step=None, handle=None, guidance_ref=None) -> AgentResult:
        # Fresh session by contract, like refute_finding.
        self.explanation_calls.append({"finding": finding, "explanation": explanation,
                                       "guidance_ref": guidance_ref})
        text = (self.explanation_outputs.pop(0) if self.explanation_outputs
                else "<verdict>rejected</verdict><reason>feature.txt:1 is as reported</reason>")
        await _stream(handle, text, ("Read", {"file_path": "feature.txt"}, "implemented"))
        return AgentResult(ok=True, session_id="sess-explanation", usage=STUB_USAGE, text=text)

    async def critique_plan(self, issue: IssueContext, plan_text, workdir: str, agent_home=None, on_step=None, handle=None, tools=None) -> AgentResult:
        self.tool_sockets = [*getattr(self, "tool_sockets", []), ("plan_critic", tools)]
        # Fresh session by contract; `critic_outputs` scripts the answers.
        self.critic_calls = getattr(self, "critic_calls", [])
        self.critic_calls.append(plan_text)
        outputs = getattr(self, "critic_outputs", [])
        text = outputs.pop(0) if outputs else "<verdict>ok</verdict>"
        if text is None:
            return AgentResult(ok=False, error="stub failure")
        await _stream(handle, text)
        return AgentResult(ok=True, session_id="sess-critic", usage=STUB_USAGE, text=text)

    async def revise_plan(self, issue: IssueContext, gaps, workdir: str, session_id, agent_home=None, on_step=None, handle=None, tools=None) -> AgentResult:
        # The planner's session (resumed); `revise_plan_outputs` scripts the answers.
        self.sessions.append(session_id)
        self.revise_plan_calls = getattr(self, "revise_plan_calls", [])
        self.revise_plan_calls.append(gaps)
        outputs = getattr(self, "revise_plan_outputs", [])
        text = outputs.pop(0) if outputs else "#### Approach\nRevised.\n<questions></questions>"
        await _stream(handle, text)
        return AgentResult(ok=True, session_id="sess-stub", usage=STUB_USAGE, text=text)

    async def tighten_plan(self, issue: IssueContext, lines, workdir: str, session_id, agent_home=None, on_step=None, handle=None, tools=None) -> AgentResult:
        # The same session (resumed); `tighten_outputs` scripts the answers.
        self.sessions.append(session_id)
        self.tighten_calls = getattr(self, "tighten_calls", [])
        self.tighten_calls.append(lines)
        outputs = getattr(self, "tighten_outputs", [])
        text = outputs.pop(0) if outputs else "#### Approach\nShorter.\n<questions></questions>"
        await _stream(handle, text)
        return AgentResult(ok=True, session_id="sess-stub", usage=STUB_USAGE, text=text)

    async def reply(self, issue: IssueContext, comment_body, workdir: str, session_id=None, agent_home=None, on_step=None, handle=None) -> AgentResult:
        self.sessions.append(session_id)
        text = f"Re: {comment_body!r} — looks fine."
        await _stream(handle, text)
        return AgentResult(ok=True, session_id="sess-stub", usage=STUB_USAGE, text=text)

    async def ask(self, issue: IssueContext, question, workdir: str, session_id, agent_home=None, handle=None) -> AgentResult:
        self.sessions.append(session_id)
        self.ask_calls = getattr(self, "ask_calls", [])
        self.ask_calls.append({"question": question, "workdir": workdir, "session": session_id,
                               "agent_home": agent_home})
        if self.fail:
            return AgentResult(ok=False, error="stub failure")
        text = f"About {question!r}: the plan keeps the flag in `feature.txt`, read at startup."
        await _stream(handle, text, ("Read", {"file_path": "on_test.txt"}, "base"))
        return AgentResult(ok=True, session_id=session_id, usage=STUB_USAGE, text=text)

    async def replan(self, issue: IssueContext, comment_body, workdir: str, session_id=None, agent_home=None, on_step=None, handle=None, effort_override=None) -> AgentResult:
        # Gate feedback: outputs popped per call; exhausted ⇒ answer-only (no
        # <plan> block, the stored plan stays).
        self.sessions.append(session_id)
        self.efforts.append(("replan", effort_override))
        if self.fail:
            return AgentResult(ok=False, error="stub failure")
        text = (
            self.replan_outputs.pop(0) if self.replan_outputs
            else f"Re: {comment_body!r} — plan unchanged."
        )
        await _stream(handle, text)
        return AgentResult(ok=True, session_id="sess-stub", usage=STUB_USAGE, text=text)

    async def steer(self, issue: IssueContext, phase, comments, workdir: str, session_id=None, agent_home=None, on_step=None, handle=None, origin="jira") -> AgentResult:
        self.sessions.append(session_id)
        text = f"<reply>Noted.</reply>\nContinued after steering: {comments}"
        await _stream(handle, text)
        return AgentResult(ok=True, session_id="sess-stub", usage=STUB_USAGE, text=text)

    async def revise(self, issue: IssueContext, comment_body, workdir: str, session_id=None, agent_home=None, on_step=None, handle=None, effort_override=None) -> AgentResult:
        self.sessions.append(session_id)
        self.efforts.append(("revise", effort_override))
        if on_step:
            on_step({"kind": "tool", "tool": "Edit", "text": "feature.txt"})
        if self.fail:
            return AgentResult(ok=False, error="stub failure")
        if self.make_change:
            (Path(workdir) / "revision.txt").write_text(f"revised {issue.identifier}: {comment_body}\n")
        text = f"Applied revision to {issue.identifier}."
        await _stream(handle, text, ("Edit", {"file_path": "feature.txt", "old_string": "implemented",
                                              "new_string": "revised"}, "The file feature.txt has been updated."))
        return AgentResult(ok=True, session_id="sess-stub", usage=STUB_USAGE, text=text)


class StubGitHub:
    """Stand-in for GitHubClient. Returns a fake, numbered PR URL per call
    without calling `gh` (multi-repo runs open several PRs). A posted review
    joins its PR's `pr_reviews` (what `reviews` lists) as the bot's, its
    inline comments `review_comments_by` (by review id, with ids)."""

    def __init__(self, base_url: str = "https://github.com/example/demo/pull"):
        self.base_url = base_url
        self.calls: list[dict] = []
        self.posted_reviews: list[dict] = []
        self.pr_reviews: dict[int, list[dict]] = {}
        self.review_requests: list[dict] = []
        self.dismissed: list[dict] = []
        self.review_comments_by: dict[int, list[dict]] = {}
        self.replies: list[dict] = []

    async def create_pr(self, cwd: str, base: str, head: str, title: str, body: str,
                        reviewers: list[str] = (), draft: bool = True):
        self.calls.append({"base": base, "head": head, "title": title, "body": body,
                           "reviewers": list(reviewers), "draft": draft})
        return f"{self.base_url}/{len(self.calls)}"

    async def pr_info(self, repo_slug: str, number: int) -> dict:
        return (getattr(self, "prs", {}) or {}).get(number) or {
            "title": f"PR {number}", "body": "", "headRefName": "feature/x",
            "baseRefName": "test", "isDraft": False, "author": {"login": "alice"},
            "url": f"https://github.com/{repo_slug}/pull/{number}",
        }

    async def post_review(self, repo_slug: str, number: int, body: str, comments: list[dict],
                          event: str = "COMMENT", commit_id: str | None = None) -> int:
        rid = 1000 + len(self.posted_reviews)
        self.posted_reviews.append({"repo": repo_slug, "number": number, "body": body,
                                    "comments": comments, "event": event, "id": rid,
                                    "commit_id": commit_id})
        self.pr_reviews.setdefault(number, []).append({
            "id": rid, "state": "APPROVED" if event == "APPROVE" else "COMMENTED",
            "user": {"login": "factory[bot]", "type": "Bot"}})
        self.review_comments_by[rid] = [{**c, "id": 5000 + 10 * len(self.posted_reviews) + i,
                                         "in_reply_to_id": None} for i, c in enumerate(comments)]
        return rid

    async def reviews(self, repo_slug: str, number: int) -> list[dict]:
        return list(self.pr_reviews.get(number, []))

    async def dismiss_review(self, repo_slug: str, number: int, review_id: int, message: str) -> bool:
        self.dismissed.append({"number": number, "id": review_id, "message": message})
        for r in self.pr_reviews.get(number, []):
            if r["id"] == review_id:
                r["state"] = "DISMISSED"
        return True

    async def request_reviewers(self, repo_slug: str, number: int, reviewers: list[str]) -> bool:
        self.review_requests.append({"number": number, "reviewers": list(reviewers)})
        return True

    async def failed_ci_log(self, repo_slug: str, head_sha: str, max_bytes: int) -> str:
        return getattr(self, "ci_log", "FAILED tests/test_x.py::test_y - assert 1 == 2")

    async def checks_state(self, repo_slug: str, sha: str) -> str:
        return getattr(self, "combined_checks", "success")

    async def review_comments(self, repo_slug: str, number: int, review_id: int) -> list[dict]:
        return list(self.review_comments_by.get(review_id, getattr(self, "inline_comments", [])))

    async def reply_comment(self, repo_slug: str, number: int, comment_id: int, body: str) -> bool:
        self.replies.append({"number": number, "comment_id": comment_id, "body": body})
        return True

    async def pr_comment(self, repo_slug: str, number: int, body: str) -> bool:
        self.pr_comments = getattr(self, "pr_comments", [])
        self.pr_comments.append({"number": number, "body": body})
        return True

    async def recent_merged(self, repo_slug: str, limit: int = 5) -> list[dict]:
        return list(getattr(self, "merged", []))[:limit]

    async def pulls(self, repo_slug: str, state: str, page: int, per_page: int) -> list[dict]:
        # `open_prs` scripts the repository's open PRs, `pr_file_map` their files.
        return list(getattr(self, "open_prs", []))[:per_page]

    async def pr_files(self, repo_slug: str, number: int) -> list[dict]:
        # A file is a name, or (name, changed lines).
        return [{"filename": f, "additions": 1} if isinstance(f, str) else {"filename": f[0], "additions": f[1]}
                for f in getattr(self, "pr_file_map", {}).get(number, [])]


async def build_demo_repo(base: Path, key: str = "demo") -> tuple[Path, RepoConfig]:
    """Create a bare origin with main + test, return (origin, RepoConfig)."""
    prefix = "" if key == "demo" else f"{key}-"
    origin = base / f"{prefix}origin.git"
    seed = base / f"{prefix}seed"
    origin.mkdir(parents=True)
    await git_ops.run_git(["init", "--bare", str(origin)], cwd=str(base))
    await git_ops.run_git(["clone", str(origin), str(seed)], cwd=str(base))
    (seed / "on_test.txt").write_text("base\n")
    await git_ops.run_git(["-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], cwd=str(seed))
    await git_ops.run_git(
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "init"], cwd=str(seed)
    )
    await git_ops.run_git(["branch", "-M", "main"], cwd=str(seed))
    await git_ops.run_git(["push", "-u", "origin", "main"], cwd=str(seed))
    await git_ops.run_git(["checkout", "-b", "test"], cwd=str(seed))
    await git_ops.run_git(["push", "-u", "origin", "test"], cwd=str(seed))
    repo = RepoConfig(
        key=key,
        remote=str(origin),
        local_path=str(base / f"{prefix}clone"),
        base_branch="test",
        review=True,
    )
    return origin, repo


def demo_issue() -> IssueContext:
    return IssueContext(
        id="issue_demo",
        identifier="DEMO-42",
        title="Add feature flag for beta users",
        description="We need a simple feature file to gate beta access.",
        url="https://example.atlassian.net/browse/DEMO-42",
    )


async def build_engine(
    base: Path,
    make_change: bool = True,
    fail: bool = False,
    extra_repos: tuple[str, ...] = (),
    fail_impl_keys: tuple[str, ...] = (),
    profile_dir: str = "",
) -> tuple[Engine, dict]:
    """Wire a real Engine over throwaway local repos. `extra_repos` registers
    additional targets (each its own bare origin) for multi-repo fan-out tests;
    an issue picks them up via Jira components named like their key."""
    _origin, repo = await build_demo_repo(base)
    repos = [repo]
    for key in extra_repos:
        _, extra = await build_demo_repo(base, key=key)
        repos.append(extra)
    settings = Settings(
        dry_run=True,
        push_in_dry_run=True,  # push to the throwaway local remote only
        require_approval=False,  # demos/e2e exercise the straight-through flow
        base_branch="test",
        workspaces_root=str(base / "ws"),
        agent_home_root=str(base / "agent-home"),
        assistant_dir=str(base / "assistant"),
        db_path=str(base / "archbot.db"),
        profile_dir=profile_dir,
    )
    state = {
        "issue": demo_issue(),
        "comments": [],
        "attachments": [],
        "state_changes": [],
        "worklogs": [],
    }
    engine = Engine(
        settings=settings,
        registry=RepoRegistry(repos),
        runner=StubRunner(
            settings, make_change=make_change, fail=fail, fail_impl_keys=fail_impl_keys
        ),
        github=StubGitHub(),
        tracker_factory=lambda: RecordingTracker(state),
        confluence_factory=lambda: StubConfluence(state),
    )
    engine.start_inline()
    return engine, state


async def run_demo(base: Path) -> dict:
    """Run assign -> plan -> implement -> PR (no approval gate) and return the
    transcript."""
    engine, state = await build_engine(base)
    issue_id = state["issue"].id

    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    jobs = await engine.store.get_for_issue(issue_id)
    final_job = jobs[0] if jobs else None

    return {
        "comments": state["comments"],
        "attachments": state["attachments"],
        "state_changes": state["state_changes"],
        "worklogs": state["worklogs"],
        "final_phase": final_job.phase.value if final_job else None,
        "final_job": final_job,
    }
