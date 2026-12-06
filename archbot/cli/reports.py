"""Measuring the factory, code only: the night observer report, the weekly retro, the metrics, the
PR-history backfill that is the metrics' baseline.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import typer

from ..config import get_settings
from ..models import utcnow
from ..projects import Projects
from ..repos import RepoRegistry
from ..store import JobStore
from .common import setup_logging

app = typer.Typer()


def _stores(s):
    from ..eventstore import EventStore

    return EventStore(s.db_path), JobStore(s.db_path)


@app.command()
def observe(
    days: int = typer.Option(1, help="window in days"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Night observer: classify the window's failures, record learnings and
    work candidates, write the report and the heartbeat event."""
    setup_logging(verbose)
    from ..observer import observe as run_observe

    s = get_settings()

    async def go():
        es, store = _stores(s)
        try:
            report = await run_observe(es, store, Projects.open(s).instance_config, days=days)
            md = report.to_markdown()
            out = Path(s.reports_dir) / f"observer-{utcnow():%Y%m%d}.md"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(md)
            await es.record_event("archbot", "archbot.observer", origin="agent",
                                  payload={"report": str(out), "learnings": report.learnings_added,
                                           "candidates": len(report.candidates_added)})
            return md, out
        finally:
            es.close()
            store.close()

    md, out = asyncio.run(go())
    typer.echo(md)
    typer.echo(f"report: {out}")


@app.command()
def retro(
    days: int = typer.Option(7, help="window in days"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Weekly retro: metrics, failure classes, learnings, open work candidates."""
    setup_logging(verbose)
    from ..metrics import retro as run_retro

    s = get_settings()

    async def go():
        es, store = _stores(s)
        try:
            return await run_retro(es, store, Projects.open(s).instance_config, days=days)
        finally:
            es.close()
            store.close()

    md = asyncio.run(go())
    out = Path(s.reports_dir) / f"retro-{utcnow():%Y%m%d}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md)
    typer.echo(md)
    typer.echo(f"report: {out}")


@app.command("backfill")
def backfill_cmd(
    days: int = typer.Option(30, help="PRs created in the last N days"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Metrics baseline: import the registered repos' PR history from GitHub
    into the event store (idempotent)."""
    setup_logging(verbose)
    from ..backfill import backfill
    from ..eventstore import EventStore

    s = get_settings()

    async def go():
        es = EventStore(s.db_path)
        try:
            return await backfill(s, Projects.open(s), RepoRegistry.load(s), es, days=days)
        finally:
            es.close()

    for slug, n in asyncio.run(go()).items():
        typer.echo(f"{slug}: {'failed' if n < 0 else f'{n} events'}")


@app.command()
def metrics(
    days: int = typer.Option(30, "--days", help="window in days"),
    markdown: bool = typer.Option(False, "--markdown", help="print a markdown table instead of JSON"),
) -> None:
    """The factory metrics over the event store (JSON or markdown)."""
    import json

    from .. import metrics as m
    from ..eventstore import EventStore

    async def go():
        es = EventStore(get_settings().db_path)
        try:
            return await m.compute(es, days=days)
        finally:
            es.close()

    report = asyncio.run(go())
    typer.echo(report.to_markdown() if markdown else json.dumps(report.as_dict(), indent=2))
