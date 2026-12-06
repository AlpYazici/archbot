"""Runs and token accounting: one `runs` row per agent invocation with its usage, the context it
was given and its texts, and the spend the daily token ceiling and the usage reports read.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from .base import EventStoreBase, iso

_RUN_LIGHT = ("id, ts, job_id, issue, repo, phase, session_id, ok, error, input_tokens, output_tokens, "
              "cache_read, cache_creation, cost_usd, duration_ms, num_turns, account, model, harness_rev, run_id")


class RunsPart(EventStoreBase):
    """The `runs` and `scratch_spend` tables."""

    async def record_run(
        self, *, phase: str, ok: bool, job_id: str | None = None, issue: str | None = None,
        repo: str | None = None, session_id: str | None = None, error: str | None = None,
        usage: Any = None, context: dict | None = None, system_prompt: str | None = None,
        prompt: str | None = None, tools: str | None = None, output: str | None = None,
        account: str | None = None, model: str | None = None, harness_rev: int | None = None,
        run_id: str | None = None,
    ) -> None:
        u = usage
        await self._write(
            "INSERT INTO runs (ts, job_id, issue, repo, phase, session_id, ok, error, "
            "input_tokens, output_tokens, cache_read, cache_creation, cost_usd, duration_ms, "
            "num_turns, context, system_prompt, prompt, tools, output, account, model, harness_rev, "
            "run_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                iso(), job_id, issue, repo, phase, session_id, int(ok), error,
                getattr(u, "input_tokens", 0) or 0, getattr(u, "output_tokens", 0) or 0,
                getattr(u, "cache_read_tokens", 0) or 0, getattr(u, "cache_creation_tokens", 0) or 0,
                getattr(u, "cost_usd", None), getattr(u, "duration_ms", None),
                getattr(u, "num_turns", None),
                json.dumps(context) if context else None,
                system_prompt, prompt, tools, (output or "")[:50_000] or None, account, model,
                harness_rev, run_id,
            ),
        )

    async def run(self, run_id: int) -> dict | None:
        rows = await self._read("SELECT * FROM runs WHERE id = ?", (run_id,))
        return rows[0] if rows else None

    async def session_cost(self, session_id: str) -> float:
        """The cost recorded so far for one agent session (its runs)."""
        rows = await self._read("SELECT COALESCE(SUM(cost_usd), 0) AS c FROM runs WHERE session_id = ?",
                                (session_id,))
        return float(rows[0]["c"])

    async def runs(self, since: datetime | None = None, job_id: str | None = None,
                   light: bool = False) -> list[dict]:
        """`light`: without the texts (prompts, tools, output, context) — for aggregates."""
        sql, args = f"SELECT {_RUN_LIGHT if light else '*'} FROM runs WHERE 1=1", []
        if since:
            sql += " AND ts >= ?"
            args.append(iso(since))
        if job_id:
            sql += " AND job_id = ?"
            args.append(job_id)
        return await self._read(sql + " ORDER BY id", tuple(args))

    async def last_run_ts(self) -> str | None:
        """When the latest agent run was recorded (None before the first)."""
        return (await self._read("SELECT MAX(ts) AS ts FROM runs"))[0]["ts"]

    async def record_scratch_spend(self, kind: str, spend: dict) -> None:
        """Count a finished scratch job's `spend` (runs, tokens, cost_usd as
        replay.usage returns them) against the daily token ceiling."""
        if spend["tokens"]:
            await self._write(
                "INSERT INTO scratch_spend (ts, kind, runs, tokens, cost_usd) VALUES (?, ?, ?, ?, ?)",
                (iso(), kind, spend["runs"], spend["tokens"], spend["cost_usd"]))

    async def tokens_since(self, since: datetime, job_id: str | None = None,
                           account: str | None = None) -> int:
        """Input + output tokens (cache reads excluded — they are cheap and
        would dominate) summed over runs since `since` — of one job or one
        agent account if asked —, plus the scratch runs' (replay) when
        neither is."""
        sql = "SELECT COALESCE(SUM(input_tokens + output_tokens + cache_creation), 0) AS t FROM runs WHERE ts >= ?"
        args: list = [iso(since)]
        if job_id:
            sql += " AND job_id = ?"
            args.append(job_id)
        if account:
            sql += " AND account = ?"
            args.append(account)
        total = int((await self._read(sql, tuple(args)))[0]["t"])
        if not (job_id or account):
            total += int((await self._read(
                "SELECT COALESCE(SUM(tokens), 0) AS t FROM scratch_spend WHERE ts >= ?",
                (iso(since),)))[0]["t"])
        return total
