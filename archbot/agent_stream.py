"""The agent CLI's stream-json protocol as pure code: no process, no I/O.

One stream event becomes conversation messages (`stream_messages`) and
progress steps (`event_to_steps`); the final `result` event becomes an
AgentResult with its usage and model (`parse_result`, `result_usage`,
`top_model`). `StuckDetector` watches a run's stream for a loop or its role's
token cap (a run stopped as stuck fails with the `STUCK` prefix, `is_stuck`),
and `AnswerSink` records an answer run's final text once.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable

from . import redact
from .models import AgentResult, RunUsage

# What one conversation message keeps of an agent text or a tool result, and
# of each field of a tool call's input; longer ones are cut and flagged
# `data.truncated`. The full transcript stays in the agent's session file.
MESSAGE_CAP = 4000
_INPUT_FIELD_CAP = 1000


def _cap(text: str, limit: int, data: dict) -> str:
    if len(text) <= limit:
        return text
    data["truncated"] = True
    return text[:limit]


def _tool_target(inp: dict) -> str:
    """The gist of a tool call's input: its file, pattern, command, path or
    query — or an Assistant tool's JQL, issue key, page or summary."""
    return str(inp.get("file_path") or inp.get("pattern") or inp.get("command")
               or inp.get("path") or inp.get("query") or inp.get("jql") or inp.get("key")
               or inp.get("page") or inp.get("summary") or "")


def _result_text(content) -> str:
    """A tool result's content: a string, or blocks (text kept, others named)."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join((b.get("text") or "") if b.get("type") == "text" else f"[{b.get('type')}]"
                     for b in content if isinstance(b, dict))


def _blocks(event: dict) -> list[dict]:
    """The content blocks of a stream-json event's message; none when the
    event has no structured message (some CLI events carry plain text)."""
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def stream_messages(event: dict) -> list[dict]:
    """A stream-json event as conversation messages (`role`, `kind`, `text`,
    `data`): the assistant's text, thinking and tool calls (`tool_use`: the
    tool's name and gist as text, the input in `data`), and the tool results
    the CLI feeds back in `user` events (role `tool`). Anything else (init,
    rate limit, result) is no message."""
    etype = event.get("type")
    if etype not in ("assistant", "user"):
        return []
    out = []
    for b in _blocks(event):
        bt, data = b.get("type"), {}
        if etype == "assistant" and bt in ("text", "thinking") and b.get(bt):
            out.append({"role": "agent", "kind": bt, "text": _cap(str(b[bt]), MESSAGE_CAP, data),
                        "data": data})
        elif etype == "assistant" and bt == "tool_use":
            raw = b.get("input") if isinstance(b.get("input"), dict) else {}
            inp = {k: v if isinstance(v, (bool, int, float, type(None)))
                   else _cap(v if isinstance(v, str) else json.dumps(v, default=str), _INPUT_FIELD_CAP, data)
                   for k, v in raw.items()}
            data.update(tool=b.get("name"), tool_use_id=b.get("id"), input=inp)
            text = f"{b.get('name') or 'tool'} {_tool_target(raw)}".strip()
            out.append({"role": "agent", "kind": "tool_use", "text": _cap(text, MESSAGE_CAP, data),
                        "data": data})
        elif etype == "user" and bt == "tool_result":
            data.update(tool_use_id=b.get("tool_use_id"), is_error=bool(b.get("is_error")))
            out.append({"role": "tool", "kind": "tool_result",
                        "text": _cap(_result_text(b.get("content")), MESSAGE_CAP, data), "data": data})
    return out


def event_to_steps(event: dict) -> list[dict]:
    """Turn a stream-json event into user-facing progress steps."""
    if event.get("type") != "assistant":
        return []
    steps = []
    for b in _blocks(event):
        bt = b.get("type")
        if bt == "thinking" and b.get("thinking"):
            steps.append({"kind": "thinking", "text": b["thinking"][:4000]})
        elif bt == "text" and b.get("text"):
            steps.append({"kind": "text", "text": b["text"][:4000]})
        elif bt == "tool_use":
            steps.append({"kind": "tool", "tool": b.get("name"),
                          "text": _tool_target(b.get("input") or {})[:400]})
    return steps


# A run stopped as stuck fails with this error prefix (the observer's
# failure class `stuck`).
STUCK = "stuck: "
# The same tool call failing with the same output this many times in a row.
STUCK_REPEATS = 3
# Durations differ between otherwise identical failures ("in 0.52s", "Time:
# 1.2 s", "(12 ms)"); they are blanked before outputs are compared.
_DURATION = re.compile(r"\b\d+(?:\.\d+)?\s?(?:ms|s|sec|secs|seconds|m|min)\b")
# The stream's per-message `output_tokens` is mostly the API message's
# initial count (2–16 on messages that really emitted 100–2600 with CLI
# 2.1.303), so a message's output is also estimated from what it emitted: its
# text and tool input at this many characters per token (measured, incl. the
# formatting the stream does not show), plus the CLI's `thinking_tokens`
# estimate (thinking text is not streamed).
OUTPUT_CHARS_PER_TOKEN = 2


def is_stuck(result: AgentResult) -> bool:
    return (result.error or "").startswith(STUCK)


class StuckDetector:
    """Watches one run's stream-json events for a loop: the same tool call
    (its name and input, the `description` aside) failing with the same
    output STUCK_REPEATS times in a row, or the run's tokens past
    `max_tokens` (0 = off) — input + output + cache creation of each API
    call (assistant message), as the per-job ceiling counts them; a
    message's output is the larger of its reported count and the estimate
    from what it emitted (OUTPUT_CHARS_PER_TOKEN). `feed` returns the reason
    once the run is stuck, else None."""

    def __init__(self, max_tokens: int = 0) -> None:
        self.max_tokens = max_tokens
        self._calls: dict[str, tuple[str, str]] = {}   # tool_use_id -> (call key, gist)
        self._last: tuple[str, str] | None = None      # the last result's (call key, output)
        self._repeats = 0
        self._usage: dict[str, dict[str, int]] = {}    # message id -> its largest usage per key
        self._emitted: dict[str, int] = {}             # message id -> output estimated from content
        self._thinking = 0                             # thinking estimate not yet in a message

    def _total(self, key: str) -> int:
        if key == "output_tokens":
            return self._thinking + sum(max(u.get(key, 0), self._emitted[mid])
                                        for mid, u in self._usage.items())
        return sum(u.get(key, 0) for u in self._usage.values())

    def tokens(self) -> int:
        return sum(map(self._total, ("input_tokens", "output_tokens", "cache_creation_input_tokens")))

    def usage(self) -> RunUsage:
        """The run's usage as counted on the stream (a stopped run has no
        `result` event)."""
        return RunUsage(input_tokens=self._total("input_tokens"),
                        output_tokens=self._total("output_tokens"),
                        cache_read_tokens=self._total("cache_read_input_tokens"),
                        cache_creation_tokens=self._total("cache_creation_input_tokens"))

    def feed(self, event: dict) -> str | None:
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        content = message.get("content") if isinstance(message.get("content"), list) else []
        blocks = [b for b in content if isinstance(b, dict)]
        if event.get("type") == "system" and event.get("subtype") == "thinking_tokens":
            if isinstance(d := event.get("estimated_tokens_delta"), int):
                self._thinking += d
        elif event.get("type") == "assistant":
            # One message streams as one event per content block, each with
            # the same id and usage: counted once per id.
            mid = message.get("id") or str(len(self._usage))
            usage = self._usage.setdefault(mid, {})
            reported = message.get("usage") if isinstance(message.get("usage"), dict) else {}
            for k, v in reported.items():
                if isinstance(v, int):
                    usage[k] = max(usage.get(k, 0), v)
            chars = 0
            for b in blocks:
                if b.get("type") == "text":
                    chars += len(b.get("text") or "")
                elif b.get("type") == "tool_use":
                    raw = b.get("input") if isinstance(b.get("input"), dict) else {}
                    chars += len(json.dumps(raw, ensure_ascii=False, default=str))
                    key = json.dumps({k: v for k, v in raw.items() if k != "description"},
                                     sort_keys=True, default=str)
                    gist = f"{b.get('name') or 'tool'} {_tool_target(raw)}".strip()[:200]
                    self._calls[b.get("id")] = (f"{b.get('name')} {key}", gist)
            self._emitted[mid] = (self._emitted.get(mid, 0) + self._thinking
                                  + chars // OUTPUT_CHARS_PER_TOKEN)
            self._thinking = 0
        elif event.get("type") == "user":
            for b in blocks:
                if b.get("type") != "tool_result":
                    continue
                call = self._calls.get(b.get("tool_use_id"))
                seen = ((call[0], _DURATION.sub("#", _result_text(b.get("content"))))
                        if call and b.get("is_error") else None)
                self._repeats = (self._repeats + 1 if seen == self._last else 1) if seen else 0
                self._last = seen
                if self._repeats >= STUCK_REPEATS:
                    return (f"the same tool call failed {self._repeats} times in a row with the "
                            f"same output: `{call[1]}`")
            return None
        if self.max_tokens and (n := self.tokens()) > self.max_tokens:
            return f"the run used {n} tokens, over its role's cap of {self.max_tokens}"
        return None


def result_usage(data: dict) -> RunUsage | None:
    """Usage reported by the CLI's final `result` event. The event carries
    `total_cost_usd` / `duration_ms` / `num_turns` at the top level and a
    `usage` object with `input_tokens`, `output_tokens`,
    `cache_creation_input_tokens` and `cache_read_input_tokens`. Parsed
    defensively — anything missing or of the wrong type degrades to 0/None,
    and an event with none of these at all yields None."""
    usage = data.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    cost, duration, turns = (
        data.get("total_cost_usd"), data.get("duration_ms"), data.get("num_turns")
    )
    if not usage and cost is None and duration is None and turns is None:
        return None
    counts = {
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "cache_read_tokens": usage.get("cache_read_input_tokens"),
        "cache_creation_tokens": usage.get("cache_creation_input_tokens"),
    }
    return RunUsage(
        **{k: v if isinstance(v, int) else 0 for k, v in counts.items()},
        cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
        duration_ms=int(duration) if isinstance(duration, (int, float)) else None,
        num_turns=int(turns) if isinstance(turns, (int, float)) else None,
    )


def parse_result(stdout: str, stderr: str, rc: int) -> AgentResult:
    stdout = stdout.strip()
    if not stdout:
        # The process's own words (a crash, a setup error) become the job's
        # error and a tracker comment: never with a credential in them.
        return AgentResult(ok=False, error=redact.scrub_env(stderr.strip()) or "empty output")
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        # Fall back to raw text if not JSON.
        return AgentResult(ok=(rc == 0), text=stdout)
    is_error = bool(data.get("is_error"))
    subtype = data.get("subtype")
    result = data.get("result") or ""
    ok = (not is_error) and subtype == "success" and rc == 0
    return AgentResult(
        ok=ok,
        text=result,
        session_id=data.get("session_id"),
        error=None if ok else (data.get("subtype") or "the agent reported an error"),
        usage=result_usage(data),
    )


def top_model(result_event: dict | None) -> str | None:
    """The costliest model in the result event's `modelUsage` (the CLI may
    also run a small model for side work); None when it reports none."""
    usage = (result_event or {}).get("modelUsage")
    if not isinstance(usage, dict) or not usage:
        return None
    return max(usage, key=lambda m: ((usage[m] if isinstance(usage[m], dict) else {})
                                     .get("costUSD") or 0))


class AnswerSink:
    """The conversation sink of a run whose final text is recorded once more
    after it ends, as its answer (an Assistant answer, a job's ask answer or
    reply): each agent text is held back until the next message, and
    `finish` drops the held one — the run's final text — when the answer
    repeats it, so the answer is in the conversation once, not as a step and
    again as itself."""

    def __init__(self, sink: Callable[[dict], Awaitable[None]]) -> None:
        self._sink = sink
        self._held: dict | None = None

    async def __call__(self, msg: dict) -> None:
        held, self._held = self._held, None
        if held is not None:
            await self._sink(held)
        if msg["role"] == "agent" and msg["kind"] == "text":
            self._held = msg
        else:
            await self._sink(msg)

    async def finish(self, answer: str | None) -> None:
        """The run ended: its held text is recorded unless `answer` (the text
        recorded as the answer; None: there is none) repeats it — whole, or
        as the start a cut message keeps."""
        held, self._held = self._held, None
        if held is not None and (answer is None or held["text"] not in answer):
            await self._sink(held)
