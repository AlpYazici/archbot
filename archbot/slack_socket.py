"""Slack over Socket Mode: the bot connects out, Slack pushes its events in.

No inbound route and no public URL: `apps.connections.open` (the app-level
token, SLACK_APP_TOKEN) hands out a websocket URL; on it Slack sends
`hello`, then `events_api` envelopes, and now and then a `disconnect`
asking for a fresh connection. Every envelope is acknowledged by its id the
moment it arrives; its event is processed off the receive loop (a queue and
one worker), so a slow step never delays an ack. A dropped connection is
opened again with capped exponential backoff, a requested one at once.

After every `hello`:
  - join: every public channel that is neither archived nor ignored (the
    instance's `[slack].ignore_channels`, names or ids) — `conversations.list`
    (paginated) + `conversations.join`; a `channel_created` event joins the
    new one. A join shows in the channel, so dry_run only logs it. Private
    channels only when someone invites the bot.
  - backfill, in the background after every connection and at once when the
    bot is invited (its own `channel_join`), one run at a time: the last `[slack].backfill_days` (30; 0 =
    none) of every channel the bot is in that was not backfilled yet (`conversations.history`, and
    `conversations.replies` for threads, also those rooted before the window
    whose `latest_reply` falls inside it — only their in-window replies are kept), resumable from the job store's
    `slack.backfill` setting; a rate limit (429) waits its Retry-After.

Events:
  - every message of a channel the bot is in (public, private, group DM, DM)
    is recorded in `slack_messages` — an edit updates the row, a delete marks
    it; the bot's own messages and ignored channels are left out; the text of
    a shared text / docx / PDF file (`slack_files`, `[slack].files`) is read
    from a live message — an invisible download, so also in dry_run — and kept
    in the row's `files` (`text`, or the `error`); backfilled messages keep
    file metadata only;
  - a reply in a thread the bot opened is routed as it always was
    (`SlackHub.route_reply`): a work item's thread → a tracker comment + a
    comment trigger (approval at the gate, steering, revision); a digest /
    suggestion thread → `SlackHub.answer`;
  - a mention anywhere or a DM → `SlackHub.answer_mention`, in the message's
    thread. Nothing else read in Slack ever triggers an action.

Actions are deduplicated by Slack's event id (the event store's delivery id
`slack:<event_id>`), recording by the message's (channel, ts). Status —
connected, last event, reconnects, last error — is `slack` in
`/api/factory/health`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from websockets.asyncio.client import connect as ws_connect

from . import insights, project_scope, slack, slack_files
from .config import Settings
from .models import TriggerEvent, TriggerKind, utcnow
from .projects import Projects

log = logging.getLogger(__name__)

_BACKOFF_MAX = 60.0         # seconds between two failed connection attempts, at most
_QUEUE_MAX = 10_000         # events waiting for the worker
_ANSWERS = 2                # mention / DM answers running at once
_BACKFILL_KEY = "slack.backfill"
_PAGE = 200
# The websocket URL carries a one-time ticket: never in a log or the status.
_TICKET_RE = re.compile(r"ticket=[^&\s'\"]+")


# A mention or a :shortcode: emoji in a reply: never part of its word.
_REPLY_NOISE_RE = re.compile(r"<@[A-Z0-9]+>|:[a-z0-9_+'-]+:")


def _reply_word(text: str) -> str:
    """A thread reply as the word it is, for comparing with the profile's
    finding words: mentions, emoji, punctuation and symbols dropped,
    NFKC-normalized, the dotted capital I and the dotless i (U+0130 /
    U+0131, what a Turkish keyboard capitalizes to) read as i, case-folded
    ("Ok 👍", "<@U1> OK!" -> "ok"). More than one word stays more than one."""
    t = unicodedata.normalize("NFKC", _REPLY_NOISE_RE.sub(" ", text))
    t = "".join(c for c in t if unicodedata.category(c)[0] not in "PSC" or c.isspace())
    return " ".join(t.replace("\u0130", "i").replace("\u0131", "i").casefold().split())


def _slack_time(ts: str | None) -> datetime | None:
    """When a Slack message was written, from its `ts` (epoch seconds)."""
    try:
        return datetime.fromtimestamp(float(ts), UTC) if ts else None
    except ValueError:
        return None


def _row(channel: str, m: dict) -> dict:
    """A Slack message as a `slack_messages` row."""
    return {
        "channel": channel, "ts": m["ts"], "thread_ts": m.get("thread_ts"),
        "user": m.get("user") or m.get("bot_id"), "text": m.get("text") or "",
        "subtype": m.get("subtype"), "edited_ts": (m.get("edited") or {}).get("ts"),
        "files": [{k: f.get(k) for k in ("id", "name", "mimetype", "size")}
                  for f in m.get("files") or []],
    }


class SlackSocket:
    def __init__(self, engine, enqueue: Callable[[object], bool], settings: Settings,
                 projects: Projects, connect=ws_connect):
        self.engine = engine
        self.enqueue = enqueue
        self.settings = settings
        self.projects = projects
        self._connect = connect
        self._queue: asyncio.Queue[dict] = asyncio.Queue(_QUEUE_MAX)
        self._tasks: list[asyncio.Task] = []
        self._background: set[asyncio.Task] = set()
        self._answers = asyncio.Semaphore(_ANSWERS)
        self._me: dict = {}                       # auth.test: the bot's user_id / bot_id
        self._after_hello: asyncio.Task | None = None
        self._backfilling = asyncio.Lock()          # one at a time: each reads the saved progress
        self._delay = 1.0
        self._status = {"enabled": False, "connected": False, "last_event": None,
                        "reconnects": 0, "last_error": None, "last_error_at": None}

    @property
    def hub(self) -> slack.SlackHub:
        return self.engine.slack

    # ---------------- lifecycle ----------------

    def start(self) -> None:
        if not slack.enabled(self.settings):
            log.info("Slack off: needs SLACK_BOT_TOKEN and SLACK_APP_TOKEN")
            return
        self._status["enabled"] = True
        self._tasks = [asyncio.create_task(self._run(), name="archbot-slack-socket"),
                       asyncio.create_task(self._work(), name="archbot-slack-events")]

    async def stop(self) -> None:
        tasks = [*self._tasks, *self._background]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks = []

    def status(self) -> dict:
        return dict(self._status)

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._done)
        return task

    def _done(self, task: asyncio.Task) -> None:
        self._background.discard(task)
        if not task.cancelled() and task.exception():
            log.error("slack task failed", exc_info=task.exception())

    async def _run(self) -> None:
        while True:
            asked = False
            try:
                asked = await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — connected again below
                error = _TICKET_RE.sub("ticket=…", f"{type(exc).__name__}: {exc}")[:500]
                log.warning("slack socket: %s", error)
                self._status.update(last_error=error, last_error_at=utcnow().isoformat())
            self._status["connected"] = False
            self._status["reconnects"] += 1
            if not asked:
                await asyncio.sleep(self._delay)
                self._delay = min(self._delay * 2, _BACKOFF_MAX)

    async def _session(self) -> bool:
        """One connection: True when Slack asked for a new one, False when it
        dropped."""
        if not self._me:
            self._me = await self.hub.client.api("auth.test")
        opened = await self.hub.client.api("apps.connections.open",
                                           token=self.settings.slack_app_token)
        async with self._connect(opened["url"]) as ws:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("envelope_id"):
                    await ws.send(json.dumps({"envelope_id": msg["envelope_id"]}))
                kind = msg.get("type")
                if kind == "hello":
                    self._status["connected"] = True
                    self._delay = 1.0
                    if self._after_hello is None or self._after_hello.done():
                        self._after_hello = self._spawn(self._joined())
                elif kind == "disconnect":
                    log.info("slack asked for a new connection (%s)", msg.get("reason"))
                    return True
                elif kind == "events_api":
                    self._status["last_event"] = utcnow().isoformat()
                    try:
                        self._queue.put_nowait(msg.get("payload") or {})
                    except asyncio.QueueFull:
                        log.warning("slack event dropped: %d events waiting", self._queue.qsize())
        return False

    async def _joined(self) -> None:
        """After `hello`: join what is missing, then backfill what is new."""
        try:
            channels = await self.join_all()
        except Exception as exc:  # noqa: BLE001 — tried again on the next connection
            log.warning("slack channel join failed: %s", exc)
            return
        await self.backfill(channels)

    async def _work(self) -> None:
        while True:
            payload = await self._queue.get()
            try:
                await self.dispatch(payload)
            except Exception:
                log.exception("slack event failed")

    # ---------------- events ----------------

    async def dispatch(self, payload: dict) -> None:
        """One Events API payload (`event_callback`)."""
        ev, event_id = payload.get("event") or {}, payload.get("event_id")
        kind = ev.get("type")
        if kind == "message":
            await self._message(ev, event_id)
        elif kind == "app_mention":
            await self._mention(ev, event_id)
        elif kind == "channel_created":
            ch = ev.get("channel") or {}
            await self.engine.events.set_slack_name(ch["id"], "channel", ch.get("name") or ch["id"])
            await self._join(ch)

    def _own(self, m: dict) -> bool:
        return bool((m.get("user") and m.get("user") == self._me.get("user_id"))
                    or (m.get("bot_id") and m.get("bot_id") == self._me.get("bot_id")))

    async def _message(self, ev: dict, event_id: str | None) -> None:
        channel = ev.get("channel") or ""
        if not await self.hub.ignored(channel):
            await self.record(channel, ev)
        if ev.get("subtype") == "channel_join" and self._own(ev):
            self._spawn(self.backfill([channel]))   # invited: its history now, not at the next connection
        if ev.get("subtype") not in slack.REPLY_SUBTYPES or self._own(ev):
            return
        routed = await self.hub.route_reply(ev)
        if routed is not None:
            await self._route(routed, ev, event_id)
        elif (ev.get("channel_type") == "im" and not ev.get("bot_id") and not ev.get("subtype")
              and (ev.get("text") or "").strip()):
            await self._ask(ev, event_id, "slack.dm")

    async def _mention(self, ev: dict, event_id: str | None) -> None:
        channel = ev.get("channel") or ""
        if self._own(ev) or channel.startswith("D") or await self.hub.ignored(channel):
            return  # a DM is answered from its message event
        if ev.get("thread_ts") and await self.engine.events.slack_thread(ev["thread_ts"]):
            return  # a reply in the bot's own thread: routed from its message event
        if not self.hub.workspace.assistant_in_public and not await self._private(channel):
            if await self._fresh("slack.mention", ev, event_id):
                await self.hub.client.post(
                    channel, self.hub.messages().assistant_private_only,
                    thread_ts=ev.get("thread_ts") or ev.get("ts"))
            return
        await self._ask(ev, event_id, "slack.mention")

    async def _private(self, channel: str) -> bool:
        """Whether `channel` is private (unknown: not)."""
        try:
            data = await self.hub.client.api("conversations.info", channel=channel)
        except Exception:  # noqa: BLE001 — unknown is treated as public
            return False
        ch = data.get("channel") or {}
        return bool(ch.get("is_private") or ch.get("is_im") or ch.get("is_mpim"))

    async def _with_files(self, channel: str, m: dict) -> dict:
        """The message's row with the text of its readable files (`text`, or
        `error`); an edit keeps what an earlier copy already read."""
        row = _row(channel, m)
        if not self.hub.workspace.files:
            return row
        known = {f["id"]: f for f in await self.engine.events.slack_message_files(channel, m["ts"])}
        for f, raw in zip(row["files"], m.get("files") or [], strict=True):
            if f["id"] in known and ("text" in known[f["id"]] or "error" in known[f["id"]]):
                f.update({k: v for k, v in known[f["id"]].items() if k in ("text", "error")})
            elif slack_files.kind(f["name"], f["mimetype"]):
                try:
                    f["text"] = await self._file_text(f, raw)
                except Exception as exc:  # noqa: BLE001 — the message is recorded without it
                    f["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return row

    async def _file_text(self, f: dict, raw: dict) -> str:
        if (f["size"] or 0) > slack_files.MAX_BYTES:
            raise ValueError("file too large")
        url = raw.get("url_private_download") or raw.get("url_private")
        data = await self.hub.client.download(url, slack_files.MAX_BYTES)
        # A PDF or docx parse takes a while: off the event loop.
        return await asyncio.to_thread(slack_files.extract, f["name"], f["mimetype"], data)

    async def record(self, channel: str, ev: dict) -> None:
        """A message event into `slack_messages`: new, edited or deleted."""
        es = self.engine.events
        sub = ev.get("subtype")
        if sub == "message_deleted":
            await es.delete_slack_message(channel, ev.get("deleted_ts"))
        elif sub == "message_changed":
            m = ev.get("message") or {}
            if m.get("ts") and not self._own(m):
                await es.record_slack_message(await self._with_files(channel, m), edit=True)
        elif ev.get("ts") and not ev.get("hidden") and not self._own(ev):
            await es.record_slack_message(await self._with_files(channel, ev))

    async def _fresh(self, kind: str, ev: dict, event_id: str | None) -> bool:
        """Record an action's event once per Slack event id; False when
        Slack delivered it again."""
        return bool(await self.engine.events.record_event(
            "slack", kind, origin="human", delivery_id=f"slack:{event_id}" if event_id else None,
            payload={"user": ev.get("user"), "channel": ev.get("channel"),
                     "thread_ts": ev.get("thread_ts")}))

    async def _route(self, routed: tuple, ev: dict, event_id: str | None) -> None:
        """A human reply in a thread the bot opened (SlackHub.route_reply)."""
        if not await self._fresh("slack.reply", ev, event_id):
            return
        if routed[0] == "issue":
            _, issue_id, text, user = routed
            jobs = await self.engine.store.get_for_issue(issue_id)
            with project_scope.scope(next((j.project for j in jobs if j.project), None)):
                head = self.engine.profile.messages.from_slack.format(user=user)
            await self.engine.comment(issue_id, f"💬 {head}\n\n{text}", mirror=False)
            self.enqueue(TriggerEvent(
                kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id,
                comment_id=f"slack-{ev.get('ts')}", comment_body=text, mentioned=True,
                slack_user=ev.get("user"), created_at=_slack_time(ev.get("ts"))))
            return
        _, key, text, root = routed
        if key.startswith("suggestion:") and await self._act_on_finding(int(key[11:]), text, ev):
            return
        self._spawn(self._bounded(self.hub.answer(key, text, root)))

    async def _act_on_finding(self, sid: int, text: str, ev: dict) -> bool:
        """A reply in finding `sid`'s thread that is one of its project's
        `[slack] finding_file_words` / `finding_dismiss_words`: filed as a
        tracker issue or dismissed — by one of `[slack] people` only — and
        the outcome said in the thread. False: not such a reply."""
        s = await self.engine.events.suggestion(sid)
        if s is None:
            return False
        with project_scope.scope(insights.item_project(self.projects, s)):
            cfg = self.engine.profile.slack
            word = _reply_word(text)
            if word in {_reply_word(w) for w in cfg.finding_file_words}:
                act = "file"
            elif word in {_reply_word(w) for w in cfg.finding_dismiss_words}:
                act = "dismiss"
            else:
                return False
            user, thread = ev.get("user"), ev.get("thread_ts")
            msgs = self.engine.profile.messages
            try:
                if user not in cfg.people.values():
                    note = msgs.finding_not_team
                elif act == "file":
                    outcome = await insights.accept(self.engine, sid, "issue", f"slack:{user}")
                    note = msgs.finding_filed.format(outcome=outcome)
                else:
                    filed = await insights.dismiss(self.engine, sid, f"slack:{user}")
                    note = msgs.finding_already_filed.format(outcome=filed) if filed else msgs.finding_dismissed
            except Exception as exc:  # noqa: BLE001 — said in the thread, never silent
                log.warning("finding %s: %s failed: %s", sid, act, exc)
                note = msgs.finding_failed.format(error=exc)
                if getattr(exc, "transient", False) and act == "file":
                    note += f" {msgs.finding_maybe_filed}"
            await self.hub.client.post(ev["channel"], note, thread_ts=thread)
        return True

    async def _ask(self, ev: dict, event_id: str | None, kind: str) -> None:
        if await self._fresh(kind, ev, event_id):
            self._spawn(self._bounded(self.hub.answer_mention(
                ev["channel"], ev.get("thread_ts") or ev["ts"], ev["ts"], ev.get("text") or "",
                ev.get("user"))))

    async def _bounded(self, coro) -> None:
        async with self._answers:
            await coro

    # ---------------- channels ----------------

    async def join_all(self) -> list[str]:
        """Join every public channel that is neither archived nor ignored;
        returns the channels the bot is in (public and private)."""
        api, es = self.hub.client.api, self.engine.events
        members, cursor = [], None
        while True:
            data = await api("conversations.list", types="public_channel,private_channel",
                             exclude_archived="true", limit=_PAGE, cursor=cursor)
            for ch in data.get("channels") or []:
                await es.set_slack_name(ch["id"], "channel", ch.get("name") or ch["id"])
                if ch.get("is_member") or await self._join(ch):
                    members.append(ch["id"])
            cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return members

    async def _join(self, ch: dict) -> bool:
        if ch.get("is_private") or ch.get("is_archived") or await self.hub.ignored(ch["id"]):
            return False
        if self.settings.dry_run:
            log.info("[dry_run] slack join #%s", ch.get("name"))
            return False
        try:
            await self.hub.client.api("conversations.join", channel=ch["id"])
        except Exception as exc:  # noqa: BLE001 — the other channels still join
            log.warning("slack join #%s: %s", ch.get("name"), exc)
            return False
        return True

    async def backfill(self, channels: list[str]) -> None:
        """The last `backfill_days` of every channel not backfilled yet, one after
        the other. Progress — the finished channels, and the page cursor of
        an unfinished one — is saved after every page, so a restart or a
        failed channel continues where it stopped (tried again next time)."""
        async with self._backfilling:
            store, api = self.engine.store, self.hub.client.api
            if not self.hub.workspace.backfill_days:
                return
            state = await store.get_setting(_BACKFILL_KEY) or {"done": [], "partial": {}}
            for channel in channels:
                if channel in state["done"] or await self.hub.ignored(channel):
                    continue
                oldest = (utcnow() - timedelta(days=self.hub.workspace.backfill_days)).timestamp()
                cur = state["partial"].get(channel) or {"cursor": None, "oldest": f"{oldest:.6f}"}
                try:
                    while True:
                        # No `oldest`: it filters on the ROOT's ts, which would hide the
                        # recent replies of an older thread; the window is applied below.
                        data = await api("conversations.history", channel=channel,
                                         limit=_PAGE, cursor=cur["cursor"])
                        for m in data.get("messages") or []:
                            await self._backfill_message(channel, m, cur["oldest"])
                        cur["cursor"] = (data.get("response_metadata") or {}).get("next_cursor") or None
                        if not cur["cursor"]:
                            break
                        state["partial"][channel] = cur
                        await store.set_setting(_BACKFILL_KEY, state)
                except Exception as exc:  # noqa: BLE001
                    log.warning("slack backfill of %s stopped: %s", channel, exc)
                    continue
                state["done"].append(channel)
                state["partial"].pop(channel, None)
                await store.set_setting(_BACKFILL_KEY, state)
                log.info("slack backfill of %s done", channel)

    async def _backfill_message(self, channel: str, m: dict, oldest: str) -> None:
        """A message of the history inside the window, and the replies inside
        the window of a thread it roots (the root may be older: the history
        gives its `latest_reply`)."""
        es = self.engine.events
        in_window = float(m["ts"]) >= float(oldest)
        if in_window and not self._own(m):
            await es.record_slack_message(_row(channel, m))
        if not (m.get("reply_count") and m.get("thread_ts") == m["ts"]):
            return
        if float(m.get("latest_reply") or m["ts"]) < float(oldest):
            return
        cursor = None
        while True:
            data = await self.hub.client.api("conversations.replies", channel=channel, ts=m["ts"],
                                             oldest=oldest, limit=_PAGE, cursor=cursor)
            for r in data.get("messages") or []:
                if r["ts"] != m["ts"] and float(r["ts"]) >= float(oldest) and not self._own(r):
                    await es.record_slack_message(_row(channel, r))
            cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return
