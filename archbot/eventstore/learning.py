"""The learning side: job outcomes, work candidates, learnings, the replay set and the suggestion
inbox.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from ..models import utcnow
from .base import EventStoreBase, iso

_OUTCOME_COLS = (
    "issue", "repo", "tier", "risk_class", "outcome", "reason", "pr_url",
    "verify_attempts", "first_pass", "review_verdict", "findings", "refuted", "fixed",
    "unresolved", "test_edits",
    "diff_lines", "criteria_total", "criteria_tested", "criteria_verdict",
)


class LearningPart(EventStoreBase):
    """The `job_outcomes`, `work_candidates`, `learnings`, `replay_set` and `suggestions` tables."""

    async def record_outcome(self, job_id: str, *, ts: datetime | None = None, **fields: Any) -> None:
        """Append a job's outcome: a retried job keeps its earlier ones, so
        the observer, the metrics and the replay set see every failure."""
        unknown = set(fields) - set(_OUTCOME_COLS)
        if unknown:
            raise ValueError(f"unknown outcome fields: {sorted(unknown)}")
        cols = ["job_id", "ts", *fields]
        vals = [job_id, iso(ts), *(int(v) if isinstance(v, bool) else v for v in fields.values())]
        await self._write(
            f"INSERT INTO job_outcomes ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            tuple(vals),
        )

    async def outcomes(self, since: datetime | None = None) -> list[dict]:
        if since:
            return await self._read("SELECT * FROM job_outcomes WHERE ts >= ? ORDER BY ts, id", (iso(since),))
        return await self._read("SELECT * FROM job_outcomes ORDER BY ts, id")

    # ---------------- work candidates / learnings ----------------

    async def add_candidate(
        self, source: str, fingerprint: str, title: str, body: str = "",
        dedup_days: int = 7,
    ) -> bool:
        """Record a work candidate unless the same fingerprint was recorded in
        the last `dedup_days` (one candidate per fingerprint per week)."""
        recent = await self._read(
            "SELECT id FROM work_candidates WHERE fingerprint = ? AND ts >= ?",
            (fingerprint, iso(utcnow() - timedelta(days=dedup_days))),
        )
        if recent:
            return False
        await self._write(
            "INSERT INTO work_candidates (ts, source, fingerprint, title, body) VALUES (?, ?, ?, ?, ?)",
            (iso(), source, fingerprint, title, body),
        )
        return True

    async def candidates(self, since: datetime | None = None) -> list[dict]:
        since = since or datetime(1970, 1, 1, tzinfo=UTC)
        return await self._read("SELECT * FROM work_candidates WHERE ts >= ? ORDER BY id", (iso(since),))

    async def add_learning(self, finding_class: str, summary: str, evidence: list | None = None,
                           project: str | None = None) -> int:
        cur = await self._write(
            "INSERT INTO learnings (ts, finding_class, summary, evidence, project) "
            "VALUES (?, ?, ?, ?, ?)",
            (iso(), finding_class, summary, json.dumps(evidence or []), project),
        )
        return int(cur.lastrowid)

    async def learnings(self, since: datetime | None = None,
                        project: str | None = None) -> list[dict]:
        """Learnings since `since`, oldest first — all, or those of `project`."""
        since = since or datetime(1970, 1, 1, tzinfo=UTC)
        sql, args = "SELECT * FROM learnings WHERE ts >= ?", [iso(since)]
        if project:
            sql += " AND project = ?"
            args.append(project)
        return await self._read(sql + " ORDER BY id", tuple(args))

    async def learning(self, lid: int) -> dict | None:
        rows = await self._read("SELECT * FROM learnings WHERE id = ?", (lid,))
        return rows[0] if rows else None

    async def update_learning(self, lid: int, **fields: Any) -> None:
        allowed = {"status", "rule_path", "rule_text", "applied_rev", "replay"}
        if set(fields) - allowed:
            raise ValueError(f"unknown learning fields: {sorted(set(fields) - allowed)}")
        if "replay" in fields:
            fields["replay"] = json.dumps(fields["replay"])
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self._write(f"UPDATE learnings SET {cols} WHERE id = ?", (*fields.values(), lid))

    # ---------------- the replay set (observer.py → replay.py) ----------------

    async def mark_replayable(self, job_id: str, *, ts: str, project: str | None, repo: str,
                              base_branch: str | None, base_sha: str, finding_class: str,
                              issue: dict) -> None:
        """Keep a failed job for the regression replay (once; its first class)."""
        await self._write(
            "INSERT OR IGNORE INTO replay_set (job_id, ts, project, repo, base_branch, base_sha, "
            "finding_class, issue) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, ts, project, repo, base_branch, base_sha, finding_class, json.dumps(issue)))

    async def prune_replay_set(self, per_class: int, max_jobs: int) -> int:
        """The newest `per_class` jobs of every class, `max_jobs` in all.
        Returns the rows dropped."""
        cur = await self._write(
            "DELETE FROM replay_set WHERE job_id IN (SELECT job_id FROM (SELECT job_id, "
            "ROW_NUMBER() OVER (PARTITION BY finding_class ORDER BY ts DESC) AS n FROM replay_set) "
            "WHERE n > ?)", (per_class,))
        dropped = cur.rowcount
        cur = await self._write(
            "DELETE FROM replay_set WHERE job_id NOT IN "
            "(SELECT job_id FROM replay_set ORDER BY ts DESC LIMIT ?)", (max_jobs,))
        return dropped + cur.rowcount

    async def replay_set(self, project: str | None = None) -> list[dict]:
        """The replayable jobs, newest first — all, or those of `project`."""
        sql, args = "SELECT * FROM replay_set", ()
        if project:
            sql, args = sql + " WHERE project = ?", (project,)
        return await self._read(sql + " ORDER BY ts DESC", args)

    async def set_replay_passed(self, verdicts: dict[str, bool]) -> None:
        """Each job's verdict under the harness that is now active."""
        for job_id, ok in verdicts.items():
            await self._write("UPDATE replay_set SET passed = ? WHERE job_id = ?", (int(ok), job_id))

    # ---------------- suggestions (scanner / insight inbox) ----------------

    async def add_suggestion(self, source: str, kind: str, title: str, *, summary: str = "",
                             evidence: dict | None = None, severity: str = "medium",
                             fingerprint: str | None = None, dedup_days: int = 7,
                             project: str | None = None) -> int | None:
        """Record a suggestion of `project` (None: the installation's) unless
        the same fingerprint was recorded for it in the last `dedup_days`;
        returns its id or None."""
        fp = fingerprint or f"{source}:{kind}:{title}"
        recent = await self._read(
            "SELECT id FROM suggestions WHERE fingerprint = ? AND ts >= ? "
            "AND COALESCE(project, '') = COALESCE(?, '')",
            (fp, iso(utcnow() - timedelta(days=dedup_days)), project))
        if recent:
            return None
        cur = await self._write(
            "INSERT INTO suggestions (ts, source, kind, severity, fingerprint, title, summary, "
            "evidence, updated, project) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (iso(), source, kind, severity, fp, title[:300], summary[:4000],
             json.dumps(evidence or {}), iso(), project))
        return int(cur.lastrowid)

    async def suggestions(self, status: str | None = None, limit: int = 200,
                          project: str | None = None) -> list[dict]:
        """Suggestions, newest first — all, or those in `status` / of `project`."""
        sql, args = "SELECT * FROM suggestions WHERE 1=1", []
        if status:
            sql += " AND status = ?"
            args.append(status)
        if project:
            sql += " AND project = ?"
            args.append(project)
        rows = await self._read(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))
        for r in rows:
            r["evidence"] = json.loads(r["evidence"] or "{}")
        return rows

    async def suggestion(self, sid: int) -> dict | None:
        rows = await self._read("SELECT * FROM suggestions WHERE id = ?", (sid,))
        if not rows:
            return None
        rows[0]["evidence"] = json.loads(rows[0]["evidence"] or "{}")
        return rows[0]

    async def update_suggestion(self, sid: int, **fields: Any) -> None:
        allowed = {"status", "report", "outcome", "severity", "evidence"}
        if set(fields) - allowed:
            raise ValueError(f"unknown suggestion fields: {sorted(set(fields) - allowed)}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        values = [json.dumps(v) if k == "evidence" else v for k, v in fields.items()]
        await self._write(f"UPDATE suggestions SET {cols}, updated = ? WHERE id = ?",
                          (*values, iso(), sid))
