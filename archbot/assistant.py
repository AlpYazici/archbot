"""The Assistant — the factory's shared intelligence: one read-only agent that
knows the whole system (every repository, the Confluence copy, every job and
its conversation, Slack), reachable from the dashboard, the CLI and Slack. It
answers and may PROPOSE actions; a person confirms them. It never acts.

Threads (`assistant_threads`): one agent session each, resumed by every
later question; a Slack thread is one Assistant thread. Memory across
threads, per scope (`memory_scope`: a Slack channel — a DM its own — or the
dashboard, web and CLI): after every answer its question and answer join the
scope's latest `_MEMORY_ENTRIES` lines (setting `assistant.memory:<scope>`,
with a `summary` once compacted), and every question gets its scope's memory
(<memory>) — never another channel's. Questions, the run's
steps, answers and proposals are `messages` rows with the thread's id (no
job), live on SSE `message`; `assistant_thread` `{id, running}` when a run
starts and ends. One run per thread at a time (`AssistantBusy`).

Private knowledge (`render`): `assistant_dir` — never inside `knowledge_dir`,
which the job agents read — holds `FACTORY.md` (every job by recency, the
Slack channels with their day counts), `jobs/<job>.md` (issue, repo, phase,
tier, plan, outcome, PR, verify / review, the condensed conversation) and
`slack/<channel>/<day>.md` (the day's note and its messages; DMs and ignored
channels left out) — each job masked by its project's `[privacy]`, Slack by
the instance's `[slack]` (`SlackHub.mask`). Incremental: only
the jobs and channel-days written since the last render (cursor: the
`assistant.render` setting), before every run and nightly
(`archbot assistant-render`). Mounted read-only at /factory for this role
only (agent_runner).

A run: the brakes (pause, daily token ceiling, account pool) first, then the
render, then the `assistant` role on the thread's session, in the
instance's file set (its guidance and `[agents.assistant]`) — read-only
tools, at most 40 turns, a stable per-thread work dir and (container
mode) a per-thread agent home so `--resume` works across restarts; the
role's model, unless the person picked one for the question
(one of the runtime's `models`, the thread's `model` keeps the latest; Slack never
picks). The prompt: the live status and the question. Usage is a `runs` row
(phase `assistant`, no job) with the instance's revision and the model that
ran. The run's final text
is recorded once, as the answer (`AnswerSink`).

Actions: the answer may end with `<action kind="approve|changes|stop|say"
job="<job id>">text</action>` blocks. Parsed and validated in code (the job
exists and is a work item; the action fits its phase), each kept as an
`action` message (`data`: action_id, kind, job_id, text, status `pending`);
an invalid one is dropped with a `status` message saying why. The run's live
tools (assistant_tools.py: Jira search / issues, Confluence pages) add the
`create_issue` proposals of its `propose_issue` calls (`data.issue`, no
job). Only a confirm call executes one — through the dashboard's / CLI's
own job controls (api/jobs.py), a `create_issue` through the tracker —
and marks it `confirmed` / `failed` (+ `result`); dismiss marks it
`dismissed`.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from . import analyst_run, limits, project_scope, redact
from .agent_execution import session_exists
from .agent_process import RunHandle
from .agent_stream import AnswerSink
from .assistant_tools import ToolServer
from .event_bus import bus
from .eventstore import NO_LIMIT
from .files import safe_name, write_if_changed
from .limits import NOT_WORK
from .models import ACTIVE_PHASES, LOOP_JOB_PREFIX, AgentResult, Job, Phase, day_range, utcnow
from .project_scope import INSTANCE
from .prompts import build_assistant_prompt
from .textfmt import cut, elapsed, pct

log = logging.getLogger(__name__)

ACTION_KINDS = ("approve", "changes", "stop", "say")
PHASE = "assistant"           # the runs' phase and the messages' data.phase

_RENDER_KEY = "assistant.render"           # the render cursor (settings)
_RENDER_MARGIN = timedelta(seconds=30)     # a write racing the cursor is rendered again, not lost
_DAY_MESSAGES = 2000          # the latest messages of one channel-day in its file
_TEXT = 2000                  # characters of one human / agent text in a job file
_LINE = 200                   # characters of one tool-call / status line in a job file
_INDEX_JOBS = 500             # jobs FACTORY.md lists
_STATUS_JOBS = 15             # jobs per category in the live status
_TITLE = 80
_MEMORY_KEY = "assistant.memory:"           # + the scope: a Slack channel id, or "dashboard"
_MEMORY_ENTRIES = 60                        # the latest questions a scope's memory keeps …
_MEMORY_QUESTION, _MEMORY_ANSWER = 200, 400  # … each cut to this many characters
_MEMORY_KEEP = 10                           # compaction folds all but the latest this many …
_MEMORY_COMPACT_AT = 25                     # … once a scope holds this many lines
_MEMORY_SUMMARY = 4000                      # characters of a scope's summary
_COMPACT_SYSTEM = (
    "You keep the long-term memory of a software team's assistant for ONE place it is "
    "asked in (a Slack channel, or the dashboard). Merge the earlier summary and the "
    "question / answer lines into one new summary: the facts learned, the decisions, "
    "who asked about what, the open threads — keep issue keys, names and dates; drop "
    "small talk and what later lines superseded. Plain bullet points, at most "
    f"{_MEMORY_SUMMARY} characters. Answer with the summary alone."
)

_ACTION_RE = re.compile(r"<action\b([^>]*?)(?:/>|>(.*?)</action>)", re.DOTALL | re.IGNORECASE)
_ATTR_RE = re.compile(r'(\w+)\s*=\s*"([^"]*)"')


class AssistantBusy(Exception):
    """The thread has a run in progress (the API answers 409)."""


class ActionNotPending(Exception):
    """Confirm / dismiss of an action that was already decided (409)."""


@dataclass
class Reply:
    """What one question produced: the answer (or the status saying why
    there is none) and the proposals kept, each with its description."""

    ok: bool
    text: str
    actions: list[tuple[dict, str]] = field(default_factory=list)


def parse_actions(text: str) -> tuple[str, list[dict]]:
    """The answer without its `<action>` blocks, and the blocks as
    {kind, job, text} — unvalidated."""
    found = []
    for m in _ACTION_RE.finditer(text or ""):
        attrs = {k.lower(): v.strip() for k, v in _ATTR_RE.findall(m.group(1))}
        found.append({"kind": attrs.get("kind", "").lower(), "job": attrs.get("job", ""),
                      "text": (m.group(2) or "").strip()})
    return _ACTION_RE.sub("", text or "").strip(), found


def describe(kind: str, label: str, text: str) -> str:
    """An action in words: `approve the plan of K-1 (repo)`, …"""
    return {"approve": f"approve the plan of {label}",
            "changes": f"request changes to the plan of {label}: {text}",
            "stop": f"stop {label}",
            "say": f"say to {label}: {text}"}[kind]


def _label(job: Job) -> str:
    return f"{job.issue_identifier} ({job.repo_key})" if job.repo_key else job.issue_identifier


def memory_scope(thread: dict) -> str:
    """Whose memory a thread shares: its Slack channel's (a DM's own), or
    the dashboard's (web and CLI)."""
    return thread.get("slack_channel") or "dashboard"


# ---------------- the private folder ----------------

def _job_file(job_id: str) -> str:
    return f"jobs/{safe_name(job_id)}.md"


def _conversation(msgs: list[dict]) -> list[str]:
    """Human messages and agent texts (a run's answer that repeats its last
    text once), tool calls one line each; thinking and tool results left
    out."""
    lines, said = [], set()
    for m in msgs:
        d = m["data"] or {}
        head = f"- {m['ts'][:16].replace('T', ' ')} "
        text = m["text"][:_TEXT].replace("\n", "\n  ")
        if m["role"] == "human":
            lines.append(f"{head}human ({d.get('origin') or '?'}): {text}")
        elif m["role"] == "agent" and m["kind"] == "tool_use":
            lines.append(f"{head}{d.get('agent') or 'agent'} → {cut(m['text'], _LINE)}")
        elif m["role"] == "agent" and m["kind"] != "thinking" and (m["run_id"], m["text"]) not in said:
            said.add((m["run_id"], m["text"]))
            lines.append(f"{head}{d.get('agent') or 'agent'} [{d.get('phase') or '-'}]: {text}")
        elif m["role"] == "system":
            lines.append(f"{head}system: {cut(m['text'], _LINE)}")
    return lines


def _job_md(job: Job, outcome: dict | None, msgs: list[dict]) -> str:
    out = [f"# {job.issue_identifier} · {job.title}", "",
           (f"> Job `{job.id}` · repo {job.repo_key or '-'} · phase {job.phase.value} · "
           f"tier {job.tier or '-'} · created {job.created_at:%Y-%m-%d %H:%M} · "
           f"updated {job.updated_at:%Y-%m-%d %H:%M} UTC")]
    links = [f"{k}: {v}" for k, v in (("Issue", job.issue_url), ("PR", job.pr_url),
                                      ("Branch", job.branch)) if v]
    if links:
        out.append("> " + " · ".join(links))
    facts = []
    if outcome:
        facts.append(f"- Outcome: {outcome['outcome']}"
                     + (f" — {outcome['reason']}" if outcome.get("reason") else ""))
    if job.error:
        facts.append(f"- Error: {job.error}")
    if job.phase == Phase.QUEUED and job.queue_reason:
        facts.append(f"- Queued: {job.queue_reason}")
    if job.verify_attempts or job.verify_failed:
        facts.append(f"- Verify: {job.verify_attempts} failed round(s)"
                     + (f"; last failure: {cut(job.verify_failed, 600)}"
                        if job.verify_failed else ""))
    if job.review_verdict:
        facts.append(f"- Review: {job.review_verdict}")
    if job.criteria_verdict:
        facts.append(f"- Acceptance criteria: {job.criteria_verdict} "
                     f"({len(job.criteria_covered)}/{len(job.criteria_ids)} tagged in tests)")
    if job.risk_class or job.diff_lines is not None:
        size = "-" if job.diff_lines is None else job.diff_lines
        facts.append(f"- Risk {job.risk_class or '-'}, diff {size} lines")
    if job.changed_files:
        facts.append(f"- Changed files: {', '.join(job.changed_files[:30])}")
    if facts:
        out += ["", "## Facts", "", *facts]
    for title, body in (("Open questions", "\n".join(f"- {q}" for q in job.questions)),
                        ("Plan", job.plan_text), ("Summary", job.summary),
                        ("Unresolved review findings", job.review_findings)):
        if body:
            out += ["", f"## {title}", "", body.strip()]
    convo = _conversation(msgs)
    if convo:
        out += ["", f"## Conversation ({len(msgs)} messages, condensed)", "", *convo]
    return "\n".join(out) + "\n"


def _remove_stale(tree: Path, root: Path, keep: set[str]) -> int:
    """Delete the files under `tree` not in `keep` (paths relative to
    `root`) and the folders left empty; returns the files removed."""
    removed = 0
    for path in sorted(tree.rglob("*"), reverse=True) if tree.is_dir() else []:
        if path.is_dir():
            if not any(path.iterdir()):
                path.rmdir()
        elif path.relative_to(root).as_posix() not in keep:
            path.unlink()
            removed += 1
    return removed


class Assistant:
    def __init__(self, engine):
        self.engine = engine
        self._live: set[str] = set()          # threads with a run in progress
        self._render_lock = asyncio.Lock()
        self._action_lock = asyncio.Lock()

    def _mask(self, text: str, rules: list | None = None) -> str:
        """`text` masked by `rules` (default: every project's `[privacy]` —
        a question to the Assistant belongs to no single project)."""
        return redact.scrub_env(redact.mask(text, self.engine.all_privacy() if rules is None
                                            else rules)[0])

    # ---------------- render ----------------

    async def render(self) -> dict:
        """Bring `assistant_dir` up to date (see the module docstring)."""
        settings, store, es = self.engine.settings, self.engine.store, self.engine.events
        root = Path(settings.assistant_dir).resolve()
        kdir = Path(settings.knowledge_dir).resolve()
        if root == kdir or kdir in root.parents:
            raise RuntimeError(f"assistant_dir {root} must be outside knowledge_dir {kdir}: "
                               "the job agents read that")
        async with self._render_lock:
            started = utcnow()
            cursor = await store.get_setting(_RENDER_KEY)
            since = datetime.fromisoformat(cursor) - _RENDER_MARGIN if cursor else None
            jobs = [j for j in await store.list_all() if not j.id.startswith(LOOP_JOB_PREFIX)]
            outcomes = {o["job_id"]: o for o in await es.outcomes()}
            changed = ({j.id for j in jobs} if since is None else
                       {j.id for j in jobs if j.updated_at > since} | await es.changed_job_ids(since))
            # Each job masked by its own project's `[privacy]` (the Assistant
            # works in the instance's file set, which has none); a job of no
            # project by every project's.
            p = self.engine.projects
            rules = {key: p.get(key).active().profile.privacy.compiled() for key in p}
            written = 0
            for job in jobs:
                if job.id not in changed:
                    continue
                msgs = await es.messages(job.id, limit=NO_LIMIT)
                written += write_if_changed(root / _job_file(job.id),
                                            self._mask(_job_md(job, outcomes.get(job.id), msgs),
                                                       rules.get(job.project)))
            removed = _remove_stale(root / "jobs", root, {_job_file(j.id) for j in jobs})
            w, r, channels = await self._render_slack(root, since)
            written += w
            removed += r
            written += write_if_changed(root / "FACTORY.md", self._index(jobs, channels, started))
            await store.set_setting(_RENDER_KEY, started.isoformat())
        return {"jobs": len(changed & {j.id for j in jobs}), "written": written, "removed": removed}

    async def _render_slack(self, root: Path, since: datetime | None):
        """The channel-days changed since `since` → (written, removed, the
        channels on disk as (id, name, days))."""
        es, hub, tz = self.engine.events, self.engine.slack, self.engine.instance.tz
        msgs, notes = await es.slack_changes(since)
        days = {(m["channel"], datetime.fromtimestamp(float(m["ts"]), tz).date().isoformat())
                for m in msgs} | {(n["channel"], n["day"]) for n in notes}
        written = removed = 0
        for channel, day in sorted(days):
            if channel.startswith("D") or await hub.ignored(channel, lookup=False):
                continue
            path = root / "slack" / safe_name(channel) / f"{day}.md"
            text = await self._slack_day(channel, day)
            if text is not None:
                written += write_if_changed(path, redact.scrub_env(text))
            elif path.is_file():
                path.unlink()
                removed += 1
        channels = []
        for folder in sorted((root / "slack").iterdir()) if (root / "slack").is_dir() else []:
            days_on_disk = sorted(p.stem for p in folder.glob("*.md"))
            if (folder.name.startswith("D") or not days_on_disk
                    or await hub.ignored(folder.name, lookup=False)):
                removed += _remove_stale(folder, root, set())
                if folder.is_dir():
                    folder.rmdir()
                continue
            channels.append((folder.name, await hub.name(folder.name, lookup=False), days_on_disk))
        return written, removed, channels

    async def _slack_day(self, channel: str, day: str) -> str | None:
        """One channel-day: its note and its latest messages, masked by the
        `[slack]` rules (None: neither)."""
        es, hub, tz = self.engine.events, self.engine.slack, self.engine.instance.tz
        since, until = day_range(date.fromisoformat(day), tz)
        msgs = await es.slack_messages(channel, since=since, until=until, limit=_DAY_MESSAGES)
        note = next((n["text"] for n in await es.slack_notes(day) if n["channel"] == channel), None)
        if not msgs and not note:
            return None
        count = f"the latest {len(msgs)}" if len(msgs) == _DAY_MESSAGES else str(len(msgs))
        out = [f"# #{await hub.name(channel, lookup=False)} · {day}", "",
               f"> Slack channel {channel} · {count} message(s), times in {tz}"]
        if note:
            out += ["", "## Note", "", hub.mask(note.strip())]
        if msgs:
            out += ["", "## Messages", "", await hub.render(msgs, lookup=False)]
        return "\n".join(out) + "\n"

    @staticmethod
    def _index(jobs: list[Job], channels: list, now: datetime) -> str:
        out = ["# Factory index", "",
               (f"The factory's own records, rendered {now:%Y-%m-%d %H:%M} UTC, private to the "
               "Assistant. Paths are relative to this folder: open a file with Read, search with "
               "Grep / Glob."), "", f"## Jobs ({len(jobs)}, newest first)", ""]
        for j in jobs[:_INDEX_JOBS]:
            pr = f" · PR {j.pr_url}" if j.pr_url else ""
            out.append(f"- `{_job_file(j.id)}` — {j.issue_identifier} · {j.repo_key or '-'} · "
                       f"{j.phase.value}{pr} · {cut(j.title, 80)} · "
                       f"updated {j.updated_at:%Y-%m-%d}")
        if len(jobs) > _INDEX_JOBS:
            out.append(f"- … {len(jobs) - _INDEX_JOBS} older job(s): Glob `jobs/*.md`")
        out += ["", f"## Slack ({len(channels)} channels)", ""]
        out += [f"- #{name} — `slack/{cid}/` — {len(days)} day(s), {days[0]} … {days[-1]}"
                for cid, name, days in channels] or ["- nothing recorded"]
        return "\n".join(out) + "\n"

    # ---------------- the live status ----------------

    async def snapshot(self) -> str:
        """The factory right now, for the prompt: pause, dry run, tokens,
        live runs, gates with their age, the queue, failures of the last 7
        days, open bot PRs, the agent accounts."""
        e, es, now = self.engine, self.engine.events, utcnow()
        jobs = [j for j in await e.store.list_all() if not j.id.startswith(LOOP_JOB_PREFIX)]

        def section(title: str, rows: list[Job], detail) -> list[str]:
            lines = [f"- {title} ({len(rows)})" + (":" if rows else "")]
            lines += [f"  - {_label(j)}, job `{j.id}`{detail(j)}" for j in rows[:_STATUS_JOBS]]
            if len(rows) > _STATUS_JOBS:
                lines.append(f"  - … {len(rows) - _STATUS_JOBS} more")
            return lines

        ceiling = (await e.global_caps())["max_tokens_per_day"]
        used = await es.tokens_since(limits.windows(e.instance.tz, now)[0])
        opened = {ev["pr"] for ev in await es.events(kind_prefix="archbot.pr_opened",
                                                     limit=NO_LIMIT) if ev["pr"]}
        out = [f"Status at {now:%Y-%m-%d %H:%M} UTC",
               f"- Paused: {'yes' if await e.paused() else 'no'}. "
               f"Dry run: {'yes' if e.settings.dry_run else 'no'}. "
               f"Tokens today: {used}" + (f" of the daily ceiling {ceiling}." if ceiling else ".")]
        out += section("Live runs", [j for j in jobs if j.phase in (Phase.PLANNING, Phase.IMPLEMENTING)],
                       lambda j: f": {j.phase.value}")
        out += section("Waiting at the approval gate",
                       [j for j in jobs if j.phase == Phase.AWAITING_APPROVAL],
                       lambda j: f", for {elapsed(j.gate_since or j.updated_at, now)}")
        out += section("Queued", [j for j in jobs if j.phase == Phase.QUEUED],
                       lambda j: f": {j.queue_reason or 'waiting'}")
        out += section("Failed in the last 7 days",
                       [j for j in jobs
                        if j.phase == Phase.ERROR and j.updated_at >= now - timedelta(days=7)],
                       lambda j: f": {cut(j.error, 160)}")
        out.append(f"- Open bot PRs: {len(opened - await es.closed_prs())}")
        accounts = await e.accounts.snapshot()
        out.append(f"- {e.settings.runtime.title} accounts: " + ("; ".join(
            f"{a['label']} {a['state']}{' (active)' if a['active'] else ''}, "
            f"5 h {pct(a['five_hour'])}, 7 d {pct(a['seven_day'])}" for a in accounts) or "none"))
        return "\n".join(out)

    # ---------------- threads ----------------

    def running(self, thread_id: str) -> bool:
        return thread_id in self._live

    def view(self, row: dict) -> dict:
        """A thread as the API lists it."""
        return {"id": row["id"], "title": row["title"], "origin": row["origin"],
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "running": self.running(row["id"]), "model": row["model"]}

    async def create_thread(self, text: str, origin: str) -> dict:
        """A new thread titled by the first line of `text` (masked)."""
        title = cut(self._mask(text).strip().splitlines()[0] if text.strip() else "", _TITLE)
        return await self.engine.events.create_thread(uuid.uuid4().hex[:12], title or "(empty)",
                                                      origin)

    async def slack_thread(self, channel: str, thread_ts: str, text: str) -> dict:
        """The Assistant thread of a Slack thread, created on its first question."""
        es = self.engine.events
        row = await es.slack_assistant_thread(channel, thread_ts)
        if row is None:
            title = cut(self._mask(text).strip().splitlines()[0] if text.strip() else "", _TITLE)
            await es.create_thread(uuid.uuid4().hex[:12], title or "(empty)", "slack",
                                   slack_channel=channel, slack_ts=thread_ts)
            row = await es.slack_assistant_thread(channel, thread_ts)
        return row

    async def _record(self, thread_id: str, role: str, kind: str, text: str, *,
                      run_id: str | None = None, seq: int | None = None,
                      data: dict | None = None) -> dict | None:
        """One message into the thread and live (SSE `message`); no
        credential of the process is ever stored. Best-effort: None when it
        was not recorded."""
        try:
            row = await self.engine.events.record_message(
                None, role, kind, redact.scrub_env(text), thread_id=thread_id, run_id=run_id,
                seq=seq, data=redact.scrub_json(data) if data else None)
        except Exception:
            log.exception("assistant message not recorded")
            return None
        self._publish(row)
        return row

    @staticmethod
    def _publish(row: dict) -> None:
        bus.publish({"type": "message", "thread_id": row["thread_id"], "job_id": None,
                     "message": row})

    @staticmethod
    def _state(thread_id: str, running: bool) -> None:
        bus.publish({"type": "assistant_thread", "id": thread_id, "running": running})

    async def start(self, thread: dict, question: str, origin: str, *, context: str = "",
                    data: dict | None = None, model: str | None = None) -> asyncio.Task:
        """Record the question (masked) and answer it in the background; the
        task's result is the `Reply`. AssistantBusy while the thread has a
        run in progress. `context` (e.g. the Slack thread) goes into the
        prompt only; `data` onto the question's message. `model`: the one
        the person picked (None: the role's), kept on the thread."""
        tid = thread["id"]
        if tid in self._live:
            raise AssistantBusy("the Assistant is still answering in this thread")
        self._live.add(tid)
        try:
            question = self._mask(question)
            asked = await self._record(tid, "human", "ask", question,
                                       data={"origin": origin, **(data or {})})
            await self.engine.events.touch_thread(tid)
            await self.engine.events.set_thread_model(tid, model)
        except BaseException:
            self._live.discard(tid)
            raise
        self._state(tid, True)
        return self.engine.spawn(self._answer(tid, question, asked["id"] if asked else None,
                                              self._mask(context) if context else "", model))

    async def _answer(self, tid: str, question: str, ask_id: int | None, context: str,
                      model: str | None) -> Reply:
        e = self.engine
        try:
            braked = await e.brakes()
            if braked:
                reply = Reply(False, f"Not answering now: {braked}")
            else:
                try:
                    await self.render()
                except Exception:
                    log.exception("assistant render failed")
                thread = await e.events.thread(tid)
                scope = memory_scope(thread)
                prompt = build_assistant_prompt(await self.snapshot(), question, context,
                                                memory=await self.memory(scope))
                with project_scope.scope(INSTANCE):    # the installation's guidance and role
                    result, proposed = await self._run_agent(thread, prompt, model)
                reply = (await self._keep(tid, result, ask_id, proposed) if result.ok
                         else Reply(False, f"No answer: {result.error}"))
                if reply.ok:
                    await self._remember(scope, question, reply)
            if not reply.ok:
                await self._record(tid, "system", "status", reply.text,
                                   data={"phase": PHASE, "ask": ask_id})
            return reply
        except Exception as exc:
            log.exception("assistant answer in thread %s failed", tid)
            reply = Reply(False, f"No answer: {exc}")
            await self._record(tid, "system", "status", reply.text, data={"phase": PHASE, "ask": ask_id})
            return reply
        finally:
            self._live.discard(tid)
            try:
                await e.events.touch_thread(tid)
            except Exception:
                log.exception("assistant thread %s not touched", tid)
            self._state(tid, False)

    # ---------------- memory ----------------

    async def memory(self, scope: str) -> str:
        """The scope's memory: its summary (when compacted) and its latest
        questions with the answers given there, one line each, oldest first."""
        row = await self.engine.store.get_setting(_MEMORY_KEY + scope) or {}
        lines = [f"- {e}" for e in row.get("entries", [])]
        summary = row.get("summary", "")
        return "\n".join(([f"Summary of earlier conversations:\n{summary}", ""] if summary else [])
                         + (["Latest:", *lines] if lines else []))

    async def _remember(self, scope: str, question: str, reply: Reply) -> None:
        """The question and its answer as the scope's newest memory line."""
        store = self.engine.store
        row = await store.get_setting(_MEMORY_KEY + scope) or {}
        proposed = "; ".join(words for _, words in reply.actions)
        entry = (f"{cut(question, _MEMORY_QUESTION)} → {cut(reply.text, _MEMORY_ANSWER)}"
                 + (f" (proposed: {cut(proposed, _MEMORY_QUESTION)})" if proposed else ""))
        row["entries"] = [*row.get("entries", []), entry][-_MEMORY_ENTRIES:]
        await store.set_setting(_MEMORY_KEY + scope, row)

    async def compact_memories(self) -> int:
        """The nightly compaction (`archbot oversee`): every scope holding at
        least `_MEMORY_COMPACT_AT` lines gets all but its latest `_MEMORY_KEEP`
        folded into its summary by the `slack` role (instance file set); a
        failed run leaves the scope as it is. Returns the scopes compacted."""
        e, done = self.engine, 0
        for key, row in (await e.store.list_settings(_MEMORY_KEY)).items():
            entries = row.get("entries", [])
            if len(entries) < _MEMORY_COMPACT_AT or await e.brakes():
                continue
            old, keep = entries[:-_MEMORY_KEEP], entries[-_MEMORY_KEEP:]
            scope = key[len(_MEMORY_KEY):]
            prompt = (f"Earlier summary:\n{row.get('summary') or '(none)'}\n\nLines to fold in, oldest "
                      "first:\n" + "\n".join(f"- {x}" for x in old))
            job = analyst_run.loop_job(f"memory-{safe_name(scope)}", f"Assistant memory {scope}")
            await e.store.save(job)
            with project_scope.scope(INSTANCE):
                result = await analyst_run.run(e, job, "slack", _COMPACT_SYSTEM, prompt,
                                               analyst_run.workdir(e, "memory"), phase="memory")
            job.phase = Phase.DONE if result.ok else Phase.ERROR
            await e.store.save(job)
            if result.ok and (result.text or "").strip():
                await e.store.set_setting(key, {"summary": result.text.strip()[:_MEMORY_SUMMARY],
                                                "entries": keep})
                done += 1
        return done

    async def _run_agent(self, thread: dict, prompt: str,
                         model: str | None) -> tuple[AgentResult, list[tuple[dict, str]]]:
        """One `assistant` run on the thread's session, its steps into the
        thread (the final text only as the answer `_keep` records), its
        usage a `runs` row; with the run's own tools socket
        (assistant_tools.ToolServer) — returned with the issue proposals its
        `propose_issue` calls made."""
        e, tid = self.engine, thread["id"]
        handle, seq = RunHandle(), itertools.count()

        async def sink(msg: dict) -> None:
            await self._record(tid, msg["role"], msg["kind"], msg["text"], run_id=handle.run_id,
                               seq=next(seq), data={**msg["data"], "phase": PHASE, "agent": PHASE})
        handle.on_message = steps = AnswerSink(sink)
        workdir = Path(e.settings.workspaces_root) / "_assistant" / safe_name(tid)
        workdir.mkdir(parents=True, exist_ok=True)
        home = e.agent_home(f"assistant-{tid}")
        session = thread["session_id"]
        if session and home and not session_exists(home, session, e.settings.runtime):
            session = None       # the session files are gone: a fresh session
        repos = {r.key: r.local_path for r in e.registry.repos if Path(r.local_path).is_dir()}
        tools = ToolServer.for_run(e)
        try:
            async with tools:
                result = await e.runner.assistant(prompt, str(workdir), repos=repos, session_id=session,
                                                  agent_home=home, handle=handle, model=model,
                                                  tools=str(tools.path))
        except Exception as exc:
            log.exception("assistant run failed")
            result = AgentResult(ok=False, error=str(exc))
        await steps.finish(result.text if result.ok else None)
        result.run_id = handle.run_id
        await e.record_run(result, PHASE, context={"assistant_thread": tid})
        if result.ok:
            await e.events.touch_thread(tid, session_id=result.session_id)
        return result, tools.proposals

    async def _keep(self, tid: str, result: AgentResult, ask_id: int | None,
                    proposed: list[tuple[dict, str]] = ()) -> Reply:
        """The answer and its proposals into the thread: dropped proposals
        (with why), the answer (`data.ask` = the question, `data.actions` =
        the proposals kept — the tools' issue proposals first), then one
        `action` message per proposal."""
        text, proposals = parse_actions(result.text)
        # Masked like its question: the answer is posted where it was asked.
        text = self._mask(text)
        kept: list[tuple[dict, str]] = list(proposed)
        for p in proposals:
            action, why = await self._validate(p)
            if action is None:
                await self._record(tid, "system", "status", f"Proposed action dropped: {why}",
                                   run_id=result.run_id, data={"phase": PHASE})
            else:
                kept.append(action)
        await self._record(tid, "agent", "answer", text, run_id=result.run_id,
                           data={"phase": PHASE, "agent": PHASE, "ask": ask_id,
                                 "actions": [a["action_id"] for a, _ in kept]})
        for action, words in kept:
            await self._record(tid, "agent", "action", f"Proposed: {words}", run_id=result.run_id,
                               data=action)
        return Reply(True, text, kept)

    # ---------------- actions ----------------

    async def _job(self, ref: str) -> Job | None:
        """A job by id, else the one job of an issue key."""
        if not ref:
            return None
        job = await self.engine.store.get(ref)
        if job is None:
            found = [j for j in await self.engine.store.list_all()
                     if (j.issue_identifier or "").lower() == ref.lower()]
            job = found[0] if len(found) == 1 else None
        return job

    async def _validate(self, p: dict) -> tuple[tuple[dict, str] | None, str]:
        """A parsed proposal → ((the action's data, its description), "")
        or (None, why it is dropped)."""
        kind, ref, text = p["kind"], p["job"], p["text"]
        what = f"{kind or '?'} {ref or '(no job)'}"
        if kind not in ACTION_KINDS:
            return None, f"{what}: unknown action (one of {', '.join(ACTION_KINDS)})"
        job = await self._job(ref)
        if job is None:
            return None, f"{what}: no such job"
        if job.id.startswith(NOT_WORK):
            return None, f"{what}: not a work item's job"
        if kind in ("approve", "changes") and job.phase != Phase.AWAITING_APPROVAL:
            return None, f"{what}: the job is {job.phase.value}, not awaiting approval"
        if kind == "stop" and job.phase not in ACTIVE_PHASES and not self.engine.steerable(job.id):
            return None, f"{what}: the job is {job.phase.value}, nothing to stop"
        if kind in ("changes", "say") and not text:
            return None, f"{what}: no text"
        text = text if kind in ("changes", "say") else ""
        return ({"action_id": uuid.uuid4().hex[:12], "kind": kind, "job_id": job.id, "text": text,
                 "status": "pending"}, describe(kind, _label(job), text)), ""

    async def resolve(self, action_id: str, execute=None) -> tuple[bool, str | None]:
        """Confirm a pending action — `execute(data)` runs the job control
        and returns (ok, result) — or, without `execute`, dismiss it. Its
        message is updated (status confirmed / failed / dismissed, result)
        and re-sent on SSE. KeyError when unknown, ActionNotPending when
        already decided."""
        es = self.engine.events
        async with self._action_lock:
            row = await es.action_message(action_id)
            if row is None:
                raise KeyError(action_id)
            data = row["data"]
            if data.get("status") != "pending":
                raise ActionNotPending(f"the action is {data.get('status')}")
            if execute is None:
                ok, result = True, None
                data["status"] = "dismissed"
            else:
                try:
                    ok, result = await execute(dict(data))
                except Exception as exc:
                    log.exception("assistant action %s failed", action_id)
                    ok, result = False, str(exc)
                data.update(status="confirmed" if ok else "failed", result=result)
            await es.set_message_data(row["id"], data)
            self._publish({**row, "data": data})
            return ok, result
