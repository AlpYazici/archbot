"""Slack: alerts out to the project's channel (profile `[slack]`, `cfg`),
conversations in through the Socket Mode connection (slack_socket.py); what
is recorded and how it is masked is the instance's (`[slack]` in
instance.toml, `workspace`).

Out: alerts of the kinds the project lists (job failures, closed gates,
decisions waiting for a human, high-severity review findings, CI that stays
red, failed deploy smoke checks, high-severity suggestions) and the daily
digest file into the instance's `digest_channel`. Every work item gets ONE
thread: its first alert is the root, everything later (including the bot's
tracker comments, when `mirror_comments`) goes under it.

In (events from the socket): a reply in a work item's thread is that item's
comment: it is echoed to the tracker for the record and routed exactly like
a tracker comment (approval at the gate, steering of a live run, plan
feedback, a revision). A reply under the digest or a suggestion is answered
by the `slack` agent role (a cheap model) from the factory's own data; a
mention anywhere or a DM by the Assistant (assistant.py), one Assistant
thread per Slack thread (`answer_mention`). Answers never act: the actions
the Assistant proposes are listed as text and confirmed in the dashboard.

Nightly notes (`write_notes`): per channel and day a short note of what was
decided, reported, asked; its actionable items become suggestions.

Secrets: SLACK_BOT_TOKEN, SLACK_APP_TOKEN (sops); with both set Slack is on
(recording, answers, notes), an alert also needs the project's channel.
Posting honors dry_run like every other write. Every Slack text is masked by
the instance's `[slack]` mask (`SlackHub.mask`, independent of a project's
`[privacy]`) before it reaches a model or a rendered file; the recorded rows
stay raw in the database. The `slack` role's runs work in the instance's
file set (project_scope.scope).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta

import httpx

from . import analyst_run, project_scope, redact
from .analyst_findings import DRAFT_CONTRACT, evidence, parse_findings
from .assistant import AssistantBusy
from .metrics import compute
from .models import Phase, day_range, utcnow
from .profile_messages import MessagesProfile
from .project_scope import INSTANCE, ProjectScopeError

log = logging.getLogger(__name__)

# A thread reply's message subtypes: plain, "also sent to the channel", or
# with a file attached. Edits, joins and the rest are no reply.
REPLY_SUBTYPES = (None, "thread_broadcast", "file_share")

_API = "https://slack.com/api"
_RATE_RETRIES = 5                    # attempts of a rate-limited (429) call
_NAME_TTL = timedelta(days=7)        # directory names older than this are looked up again
_MENTION_RE = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>")
_TEXT_MAX = 2000                     # characters of one message an agent sees
_FILE_TEXT_MAX = 3000                # characters of one shared file an agent sees
_DM_BEFORE = 6                       # a new DM message: the conversation's messages before it


def enabled(settings) -> bool:
    """Slack is on with both tokens; otherwise nothing Slack runs (no posts,
    no socket, no notes)."""
    return bool(settings.slack_bot_token and settings.slack_app_token)


class SlackClient:
    """The Web API calls the bot needs. Posts and uploads honor dry_run (they
    log instead); `api` is for reads and the channel joins the socket gates
    itself."""

    def __init__(self, settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self._client = client

    async def _call(self, method: str, token: str | None = None, **kw) -> dict:
        """POST one method with the bot token (or `token`); a rate limit
        (429) waits its Retry-After and tries again, a few times."""
        own = self._client is None
        client = self._client or httpx.AsyncClient(timeout=30)
        headers = {"Authorization": f"Bearer {token or self.settings.slack_bot_token}"}
        try:
            for _ in range(_RATE_RETRIES):
                r = await client.post(f"{_API}/{method}", headers=headers, **kw)
                if r.status_code != 429:
                    break
                await asyncio.sleep(float(r.headers.get("retry-after", "1")))
            data = r.json()
        finally:
            if own:
                await client.aclose()
        if not data.get("ok"):
            raise RuntimeError(f"slack {method}: {data.get('error')}")
        return data

    async def api(self, method: str, token: str | None = None, **params) -> dict:
        """A call with form parameters (None ones left out)."""
        return await self._call(method, token=token,
                                data={k: v for k, v in params.items() if v is not None})

    async def download(self, url: str, limit: int) -> bytes:
        """A shared file's bytes (bot token; `files:read`). An invisible
        read, so it also runs in dry_run. ValueError past `limit` bytes."""
        own = self._client is None
        client = self._client or httpx.AsyncClient(timeout=60, follow_redirects=True)
        try:
            r = await client.get(url, headers={"Authorization": f"Bearer {self.settings.slack_bot_token}"})
            r.raise_for_status()
        finally:
            if own:
                await client.aclose()
        if len(r.content) > limit:
            raise ValueError("file too large")
        return r.content

    async def post(self, channel: str, text: str, thread_ts: str | None = None) -> str | None:
        if self.settings.dry_run:
            log.info("[dry_run] slack post (%s): %s", thread_ts or "root", text[:120])
            return None
        body = {"channel": channel, "text": text[:39_000], "unfurl_links": False}
        if thread_ts:
            body["thread_ts"] = thread_ts
        return (await self._call("chat.postMessage", json=body)).get("ts")

    async def upload(self, channel: str, filename: str, content: bytes, title: str,
                     comment: str = "", thread_ts: str | None = None) -> bool:
        if self.settings.dry_run:
            log.info("[dry_run] slack upload %s (%d bytes)", filename, len(content))
            return False
        up = await self._call("files.getUploadURLExternal",
                              data={"filename": filename, "length": str(len(content))})
        async with httpx.AsyncClient(timeout=60) as c:
            (await c.post(up["upload_url"], content=content)).raise_for_status()
        done = {"files": [{"id": up["file_id"], "title": title}], "channel_id": channel,
                "initial_comment": comment}
        if thread_ts:
            done["thread_ts"] = thread_ts
        await self._call("files.completeUploadExternal", json=done)
        return True


class SlackHub:
    """The engine's Slack side: thread bookkeeping, alerts, mirroring and
    routing of replies. Silent when no token is configured; no alerts
    without the project's channel."""

    def __init__(self, engine, client: SlackClient | None = None):
        self.engine = engine
        self.client = client or SlackClient(engine.settings)

    @property
    def cfg(self):
        """The project's `[slack]`: its alert channel and alerts."""
        return self.engine.profile.slack

    @property
    def workspace(self):
        """The instance's `[slack]`: recording, masking, the digest channel."""
        return self.engine.instance.slack

    def enabled(self) -> bool:
        return enabled(self.engine.settings)

    def mask(self, text: str) -> str:
        """A Slack text as a model or a rendered file may see it: masked by
        the instance's `[slack]` rules."""
        return redact.mask(text, self.workspace.rules())[0]

    def messages(self) -> MessagesProfile:
        """The texts of the Assistant's posts, which no project owns: the
        `[messages]` of the project in scope, else of the only project; the
        English defaults with several."""
        try:
            return self.engine.profile.messages
        except ProjectScopeError:
            return MessagesProfile()

    async def _thread(self, key: str) -> str | None:
        row = await self.engine.events.slack_thread_for(key)
        return row["thread_ts"] if row else None

    async def alert(self, kind: str, text: str, key: str | None = None) -> None:
        """Post an alert of `kind` (if the project wants it) to its channel,
        in the thread of `key` (an issue id or `suggestion:<id>`), opening it
        if needed."""
        if not (self.enabled() and self.cfg.channel) or kind not in self.cfg.alerts:
            return
        try:
            thread = await self._thread(key) if key else None
            ts = await self.client.post(self.cfg.channel, text, thread_ts=thread)
            if ts and key and not thread:
                await self.engine.events.add_slack_thread(ts, self.cfg.channel, key, kind, text)
            await self.engine.record(self.engine.events.record_event(
                "archbot", "slack.alert", origin="agent", payload={"kind": kind, "key": key}))
        except Exception as exc:  # noqa: BLE001 — Slack never breaks the factory
            log.warning("slack alert %s failed: %s", kind, exc)

    async def mirror(self, key: str, text: str) -> None:
        """The bot's tracker comment, also under the item's thread (if any)."""
        if not (self.enabled() and self.cfg.channel and self.cfg.mirror_comments):
            return
        try:
            thread = await self._thread(key)
            if thread:
                await self.client.post(self.cfg.channel, text, thread_ts=thread)
        except Exception as exc:  # noqa: BLE001
            log.warning("slack mirror failed: %s", exc)

    async def route_reply(self, event: dict):
        """A Slack message event: None unless it is a human reply in one of
        the bot's threads. Returns ("issue", issue_id, text, user) for a work
        item thread or ("ask", key, text, root) for any other bot thread."""
        if (event.get("type") != "message" or event.get("bot_id")
                or event.get("subtype") not in REPLY_SUBTYPES):
            return None
        thread, ts = event.get("thread_ts"), event.get("ts")
        if not thread or thread == ts:
            return None                      # not a reply in a thread
        row = await self.engine.events.slack_thread(thread)
        if row is None:
            return None                      # a thread the bot did not open
        # Masked like every Slack text: it becomes a tracker comment and a
        # model's input.
        text = self.mask((event.get("text") or "").strip())
        if not text:
            return None
        if row["key"].startswith(("suggestion:", "digest:")):
            return ("ask", row["key"], text, row["text"])
        return ("issue", row["key"], text, event.get("user") or "slack")

    async def answer(self, key: str, question: str, root_text: str) -> None:
        """The `slack` role answers a question under a non-work-item thread."""
        context = [f"Bot message this thread replies to:\n{root_text[:4000]}"]
        if key.startswith("suggestion:"):
            s = await self.engine.events.suggestion(int(key.split(":")[1]))
            if s:
                context.append(f"Suggestion: {s['title']}\n{s['summary']}\n{(s['report'] or '')[:6000]}")
        context.append((await compute(self.engine.events, days=7)).to_markdown()[:6000])
        prompt = "\n\n".join(context) + f"\n\nQuestion from the team:\n{question}"
        row = await self.engine.events.slack_thread_for(key)
        await self._reply(f"slack-{int(time.time())}", SLACK_SYSTEM, prompt,
                          row["channel"] if row else "", row["thread_ts"] if row else None)

    async def answer_mention(self, channel: str, thread_ts: str, ts: str, question: str,
                             user: str | None) -> None:
        """A mention or a DM (message `ts`), answered in its Slack thread by
        the Assistant (assistant.py): one Assistant thread per Slack thread,
        given the Slack thread's messages since its last question there (all
        masked by `[slack]`, see `render`). The actions it proposes are
        listed as text and stay pending — Slack cannot confirm them, the
        dashboard can. Nothing read in Slack ever acts."""
        es, assistant = self.engine.events, self.engine.assistant
        asked = await self.render([{"ts": ts, "thread_ts": None, "user": user, "text": question,
                                    "files": []}])
        thread = await assistant.slack_thread(channel, thread_ts, asked)
        seen = max((float(m["data"]["slack_ts"])
                    for m in await es.thread_messages(thread["id"], limit=10_000)
                    if m["role"] == "human" and m["data"].get("slack_ts")), default=0.0)
        before = [m for m in await es.slack_messages(channel, thread_ts=thread_ts)
                  if m["ts"] != ts and float(m["ts"]) > seen]
        where = "a direct message" if channel.startswith("D") else f"#{await self.name(channel)}"
        context = f"Asked in Slack, in {where}."
        if before:
            context += (f" The Slack thread {'since the last question' if seen else 'so far'}:\n"
                        f"{await self.render(before)}")
        elif channel.startswith("D") and thread_ts == ts and (earlier := await self._dm_before(channel, ts)):
            context += f" The direct messages before it (the bot's own too):\n{await self.render(earlier)}"
        try:
            task = await assistant.start(thread, asked, "slack", context=context,
                                         data={"slack_ts": ts})
        except AssistantBusy:
            await self.client.post(channel, self.messages().assistant_busy, thread_ts=thread_ts)
            return
        reply = await task
        if not reply.ok:
            await self.client.post(channel, f"({reply.text})", thread_ts=thread_ts)
            return
        m = self.messages()
        lines = [f"• {m.assistant_proposed.format(action=words)}" for _, words in reply.actions]
        await self.client.post(channel, "\n\n".join([reply.text, "\n".join(lines)]).strip(),
                               thread_ts=thread_ts)

    async def _dm_before(self, channel: str, ts: str) -> list[dict]:
        """A DM's latest messages before `ts`, oldest first — the bot's own too
        (never recorded, e.g. a reminder a new message answers). Best effort:
        none when Slack does not tell."""
        try:
            data = await self.client.api("conversations.history", channel=channel, latest=ts,
                                         limit=_DM_BEFORE, inclusive="false")
        except Exception as exc:  # noqa: BLE001 — the question is answered without them
            log.warning("slack history of %s: %s", channel, exc)
            return []
        return [{"ts": m["ts"], "thread_ts": None, "user": m.get("user") or m.get("bot_id"),
                 "text": m.get("text") or "", "files": []}
                for m in reversed(data.get("messages") or [])
                if m.get("subtype") in (None, "bot_message") and m.get("ts")]

    async def _reply(self, name: str, system: str, prompt: str, channel: str,
                     thread_ts: str | None) -> None:
        """One `slack` role run (in the instance's file set) on the masked
        prompt, its answer posted in the thread; while the brakes hold
        (pause, token ceiling) a note instead."""
        braked = await self.engine.brakes()
        if braked:
            if thread_ts:
                await self.client.post(channel, self.messages().assistant_braked.format(reason=braked),
                                       thread_ts=thread_ts)
            return
        job = analyst_run.loop_job(name, "Slack question")
        await self.engine.store.save(job)
        # No single project's: masked by every project's `[privacy]` too.
        masked = redact.mask(self.mask(prompt), self.engine.all_privacy())[0]
        with project_scope.scope(INSTANCE):
            result = await analyst_run.run(self.engine, job, "slack", system, masked,
                                           analyst_run.workdir(self.engine, "slack"))
        job.phase = Phase.DONE if result.ok else Phase.ERROR
        await self.engine.store.save(job)         # carries the run's usage
        if thread_ts:
            await self.client.post(channel, result.text if result.ok
                                   else self.messages().assistant_failed.format(error=result.error),
                                   thread_ts=thread_ts)

    # ---------------- directory, ignore list, transcripts ----------------

    async def name(self, sid: str | None, lookup: bool = True) -> str:
        """A user's or channel's name from the directory, looked up on a miss
        or when older than a week (`lookup=False`: the directory only); the
        id itself when Slack does not tell."""
        if not sid:
            return "?"
        es = self.engine.events
        row = await es.slack_name(sid)
        if not lookup or (row and utcnow() - datetime.fromisoformat(row["updated_at"]) < _NAME_TTL):
            return row["name"] if row else sid
        try:
            if sid[0] in "UW":
                u = (await self.client.api("users.info", user=sid))["user"]
                kind, name = "user", u.get("real_name") or u.get("name")
            elif sid[0] in "CGD":
                c = (await self.client.api("conversations.info", channel=sid))["channel"]
                kind, name = "channel", c.get("name") or ("dm" if c.get("is_im") else None)
            else:
                return row["name"] if row else sid
        except Exception as exc:  # noqa: BLE001 — a name is never worth failing for
            log.warning("slack name of %s: %s", sid, exc)
            return row["name"] if row else sid
        await es.set_slack_name(sid, kind, name or sid)
        return name or sid

    async def ignored(self, channel: str, lookup: bool = True) -> bool:
        """Whether the instance's `ignore_channels` names the channel (by id
        or name): never joined, recorded or summarised. DMs are never ignored."""
        ignore = self.workspace.ignore_channels
        if not ignore or channel.startswith("D"):
            return False
        if channel in ignore:
            return True
        return (await self.name(channel, lookup)).lower() in {i.lstrip("#").lower() for i in ignore}

    async def render(self, messages: list[dict], lookup: bool = True) -> str:
        """Recorded messages as `[YYYY-MM-DD HH:MM] name: text` lines in the
        instance's time zone (thread replies indented, mentions as @name;
        `lookup=False`: names from the directory only), masked (`mask`)."""
        ids = {m["user"] for m in messages if m["user"]}
        ids |= {u for m in messages for u in _MENTION_RE.findall(m["text"] or "")}
        names = {i: await self.name(i, lookup) for i in ids}
        tz = self.engine.instance.tz
        lines = []
        for m in messages:
            text = _MENTION_RE.sub(lambda x: "@" + names.get(x.group(1), x.group(1)),
                                   (m["text"] or "")[:_TEXT_MAX])
            files = ", ".join(f.get("name") or "?" for f in m["files"])
            indent = "  " if m["thread_ts"] and m["thread_ts"] != m["ts"] else ""
            when = datetime.fromtimestamp(float(m["ts"]), tz)
            who = names.get(m["user"], m["user"] or "?")
            lines.append(f"{indent}[{when:%Y-%m-%d %H:%M}] {who}: {text}"
                         + (f" [files: {files}]" if files else ""))
            for f in m["files"]:
                if f.get("text"):
                    body = f["text"][:_FILE_TEXT_MAX].replace("\n", f"\n{indent}    ")
                    cut = " (cut)" if len(f["text"]) > _FILE_TEXT_MAX else ""
                    lines.append(f"{indent}  file {f.get('name') or '?'}{cut}:\n{indent}    {body}")
        return self.mask("\n".join(lines))


SLACK_SYSTEM = (
    "You answer questions from the engineering team in a Slack thread, about "
    "the software factory's own work: the message the thread started from, "
    "the suggestion behind it and the metrics are in the prompt. Answer "
    "briefly and concretely, citing numbers and keys; say plainly when the "
    "data does not tell. Never promise actions; people trigger them."
)


# ---------------- daily digest ----------------

async def digest_markdown(engine, hours: int = 24) -> str:
    """What the factory did in the last `hours`, from its own records."""
    since = utcnow() - timedelta(hours=hours)
    es = engine.events
    outcomes = await es.outcomes(since=since)
    events = await es.events(since=since, limit=5000)
    runs = await es.runs(since=since)
    kinds = Counter(e["kind"] for e in events)
    cost = sum(r["cost_usd"] or 0 for r in runs)
    sugg = [s for s in await es.suggestions(limit=500) if s["ts"] >= since.isoformat()]
    lines = [f"# {engine.instance.name} digest — {utcnow():%Y-%m-%d}", "",
             f"Last {hours} h · {len(runs)} agent runs · ${cost:.2f}", "", "## Work", ""]
    by = Counter(o["outcome"] for o in outcomes)
    lines += [f"- {k}: {v}" for k, v in sorted(by.items())] or ["- no job finished"]
    for o in outcomes:
        mark = {"failed": "⚠️", "agent_blocked": "🚧", "blocked": "⏸️"}.get(o["outcome"])
        if mark:    # a failure, the agent's own <blocked>, a gate waiting for a person
            lines.append(f"  - {mark} {o['issue']} ({o['repo'] or '-'}): {(o['reason'] or '')[:160]}")
        elif o["pr_url"]:
            lines.append(f"  - ✅ {o['issue']} → {o['pr_url']}")
    lines += ["", "## Delivery", "",
              (f"- PRs opened: {kinds.get('github.pull_request.opened', 0)}, merged/closed: "
              f"{kinds.get('github.pull_request.closed', 0)}"),
              (f"- factory reviews: {kinds.get('archbot.pr_review', 0)}, CI fixes: "
              f"{kinds.get('archbot.ci_fix', 0)}, merge proposals: {kinds.get('archbot.merge_proposed', 0)}"),
              (f"- deploys verified / failed: {kinds.get('deploy.verified', 0)} / "
              f"{kinds.get('deploy.smoke_failed', 0)}"), "", "## Suggestions", ""]
    lines += [f"- #{s['id']} [{s['severity']}] {s['title']} ({s['source']})" for s in sugg] or ["- none new"]
    return "\n".join(lines) + "\n"


_FONTS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",          # Debian (service image)
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",     # macOS
    "/Library/Fonts/Arial Unicode.ttf",
)
# Pictographs (emoji, dingbats) are not in text fonts: they never reach a PDF.
_PICTO = re.compile("[\U0001F000-\U0001FFFF\u2600-\u27BF\uFE0F\u200D]")


def render_pdf(markdown: str) -> bytes | None:
    """The digest as PDF (fpdf2) with a Unicode TTF when one is available
    (ARCHBOT_PDF_FONT, else the system's); None without fpdf2 — the caller
    then sends the markdown file."""
    try:
        from fpdf import FPDF  # optional dependency
    except ImportError:
        return None
    font = next((f for f in (os.environ.get("ARCHBOT_PDF_FONT"), *_FONTS) if f and os.path.isfile(f)), None)
    pdf = FPDF()
    pdf.add_page()
    if font:
        pdf.add_font("body", "", font)
        pdf.set_font("body", size=10)
    else:
        pdf.set_font("Helvetica", size=10)
    for line in markdown.splitlines():
        text = _PICTO.sub("", line).strip()
        if not font:
            text = text.encode("latin-1", "replace").decode("latin-1")
        size = 15 if line.startswith("# ") else 12 if line.startswith("## ") else 10
        pdf.set_font_size(size)
        pdf.multi_cell(0, 6, text.lstrip("# ") or " ", new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


async def send_digest(engine) -> str:
    hub = engine.slack
    channel = hub.workspace.digest_channel
    if not (hub.enabled() and channel):
        return "slack digest off"
    md = await digest_markdown(engine)
    day = f"{utcnow():%Y-%m-%d}"
    head = md.split("\n## ")[0].replace("# ", "📊 ", 1)
    ts = await hub.client.post(channel, head + "\nReply in this thread to ask about it.")
    if ts:
        await engine.events.add_slack_thread(ts, channel, f"digest:{day}", "digest", md)
    pdf = render_pdf(md)
    name, content = (f"factory-digest-{day}.pdf", pdf) if pdf else (f"factory-digest-{day}.md", md.encode())
    await hub.client.upload(channel, name, content, f"{engine.instance.name} digest {day}",
                            thread_ts=ts)
    await engine.record(engine.events.record_event(
        "archbot", "slack.digest", origin="agent", payload={"file": name}))
    return name


# ---------------- nightly notes ----------------

_NOTE_RE = re.compile(r"<note>\s*(.*?)\s*</note>", re.DOTALL | re.IGNORECASE)
_SLUG_RE = re.compile(r"\W+")
_NOTES_MIN_MESSAGES = 3      # a quieter channel-day gets no note
_NOTES_MAX_MESSAGES = 200    # the latest this many of a channel-day reach the model

NOTES_SYSTEM = (
    "You keep the daily notes of one Slack channel of a software team. From "
    "the day's messages write a short note in markdown: decisions taken, "
    "problems reported, requests made, repositories and tracker issues "
    "mentioned, open questions — only what the messages support, no small "
    "talk, at most 15 lines, in the language of the messages. Then list the "
    "actionable items nobody has captured yet (e.g. a bug discussed without a "
    "tracker issue key). Output contract (parsed by a machine): a <note> block "
    "with the markdown, then a <findings> block holding a JSON array; each item "
    '{"kind": "bug|request|risk|question", "severity": "low|medium|high", '
    '"title": "...", "issues": [], "repos": ["repo-key", ...], "why": "what was '
    'said, by whom",' + DRAFT_CONTRACT + '}. An empty array when nothing is actionable; '
    "the draft in the language of the messages."
)


async def write_notes(engine, day: date | None = None) -> str:
    """Per channel with conversation on `day` (default: yesterday in the
    instance's time zone) a short note by the `slack` role (in the
    instance's file set) into `slack_notes`, and its actionable items as
    suggestions of kind `slack` (one per fingerprint per week). Skipped: DMs
    with the bot, ignored and quiet channels, channel-days that already have
    a note. At most the latest `_NOTES_MAX_MESSAGES` messages per
    channel-day, masked, reach the model."""
    hub, es = engine.slack, engine.events
    if not hub.enabled():
        return "slack off"
    tz = engine.instance.tz
    day = day or datetime.now(tz).date() - timedelta(days=1)
    since, until = day_range(day, tz)
    done = {n["channel"] for n in await es.slack_notes(day.isoformat())}
    repos = {r.key for r in engine.registry.repos}
    notes, added = 0, []
    for channel, n in (await es.slack_activity(since, until)).items():
        if (n < _NOTES_MIN_MESSAGES or channel in done or channel.startswith("D")
                or await hub.ignored(channel)):
            continue
        braked = await engine.brakes()
        if braked:
            log.info("slack notes stopped: %s", braked)
            break
        msgs = await es.slack_messages(channel, since=since, until=until, limit=_NOTES_MAX_MESSAGES)
        name = await hub.name(channel)
        prompt = (f"Channel #{name}, {day} — {n} messages"
                  + (f", the latest {len(msgs)} below" if n > len(msgs) else "") + ":\n\n"
                  + await hub.render(msgs)
                  + f"\n\nRepositories of the system: {', '.join(sorted(repos)) or 'none'}.")
        job = analyst_run.loop_job(f"slacknotes-{day:%Y%m%d}-{channel}",
                                   f"Slack notes #{name} {day}")
        await engine.store.save(job)
        with project_scope.scope(INSTANCE):
            result = await analyst_run.run(engine, job, "slack", NOTES_SYSTEM, hub.mask(prompt),
                                           analyst_run.workdir(engine, "slack-notes"),
                                           phase="slack_notes")
        job.phase = Phase.DONE if result.ok else Phase.ERROR
        await engine.store.save(job)
        note = _NOTE_RE.search(result.text or "") if result.ok else None
        if note is None:
            log.warning("slack notes #%s %s: no note (%s)", name, day,
                        result.error or "contract broken")
            continue
        await es.set_slack_note(channel, day.isoformat(), note.group(1)[:8000])
        notes += 1
        for f in parse_findings(result.text, None, repos):
            slug = _SLUG_RE.sub("-", f["title"].casefold()).strip("-")
            sid = await es.add_suggestion(
                "slack", "slack", f["title"], summary=f["why"], severity=f["severity"],
                evidence={"channel": channel, "day": day.isoformat(), "type": f["kind"],
                          **evidence(f)},
                fingerprint=f"slack:{channel}:{slug}")
            if sid:
                added.append(sid)
    await engine.record(es.record_event(
        "archbot", "archbot.slack_notes", origin="agent",
        payload={"day": day.isoformat(), "notes": notes, "suggestions": added}))
    return f"slack notes {day}: {notes} note(s), {len(added)} new suggestion(s)"
