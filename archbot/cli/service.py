"""The two long-running processes the containers start: `serve` (the FastAPI app under uvicorn) and
`scheduler` (the nightly routine, one `python -m archbot.cli <step>` subprocess per step) with
its timing functions.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time

import typer

from ..config import get_settings, unknown_env
from ..instance import AGENT_STEPS
from ..models import utcnow
from ..projects import Projects
from .common import setup_logging

app = typer.Typer()


def next_nightly(now, hour: int, minute: int):
    """The next HH:MM (UTC) strictly after `now`."""
    from datetime import timedelta

    run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return run if run > now else run + timedelta(days=1)


def next_scheduled(now, hour: int, minute: int, refresh_hours: int, reminders_at: str = ""):
    """The next scheduler run after `now` and its kind: "nightly" (HH:MM UTC),
    when `refresh_hours` > 0 a "refresh" every that many hours counted from
    the previous nightly run as long as it falls before the next one, and
    with `reminders_at` (HH:MM UTC) the daily "reminders" — the earliest."""
    from datetime import timedelta

    nightly = next_nightly(now, hour, minute)
    runs = [(nightly, "nightly")]
    if refresh_hours:
        base = nightly - timedelta(days=1)
        step = timedelta(hours=refresh_hours)
        refresh = base + ((now - base) // step + 1) * step
        if refresh < nightly:
            runs.append((refresh, "refresh"))
    if reminders_at:
        runs.append((next_nightly(now, *(int(x) for x in reminders_at.split(":"))), "reminders"))
    return min(runs, key=lambda r: r[0])


_SCHEDULE_RECHECK = 300  # seconds: an edit of the instance's [schedule] applies within this


def _refuse_unknown_env() -> None:
    """A service does not start with an ARCHBOT_* variable no setting reads:
    a misspelt one would leave its setting (e.g. container mode) at the
    default. Names them, never their values."""
    if unknown := unknown_env(os.environ):
        typer.echo(f"unknown ARCHBOT_* variables: {', '.join(unknown)} — no setting reads "
                   "them; rename or remove them (docs/CONFIG.md)", err=True)
        raise typer.Exit(1)


@app.command()
def scheduler(
    at: str = typer.Option(None, help="daily run time, HH:MM UTC (default: nightly_at in the "
                                      "instance's schedule)"),
    once: bool = typer.Option(False, help="run the routine now and exit"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Long-running nightly routine (its own container in the compose file):
    backup + retention, housekeeping, observer, rule drafts for its learnings,
    approval-gate sweep, knowledge sync, scan (issues), Slack
    notes, the night overseer, the Assistant's folder, digest, and the retro
    on Mondays. Each
    step runs as a fresh `archbot` subprocess so one failing step never
    stops the others. Between nightly runs it re-copies the Confluence spaces
    every `refresh_hours` (the loop is sequential, so never during the
    routine). Both times come from the instance's schedule (`instance.toml`), read again
    every few minutes: an edit applies without a restart."""
    setup_logging(verbose)
    _refuse_unknown_env()
    import sys

    from ..container import kill_orphan_sandboxes

    # The steps' sandboxes are the scheduler's: a restart of its container
    # kills what the last one left running, never the server's.
    env = {**os.environ, "ARCHBOT_SANDBOX_OWNER": "scheduler"}
    asyncio.run(kill_orphan_sandboxes("scheduler"))
    projects = Projects.open(get_settings())

    def routine() -> None:
        schedule = projects.instance_config.schedule
        steps = ["backup", "housekeeping", "observe", "draft-rules", "sweep", "knowledge-sync",
                 "scan", "slack-notes", "oversee", "assistant-render", "digest"] + (
            ["retro", "insights", "critical-review"] if utcnow().weekday() == 0 else [])
        for step in steps:
            if step in AGENT_STEPS and not schedule.runs(step):
                typer.echo(f"nightly {step}: skipped (schedule agents)")
                continue
            maps = schedule.runs("repo-maps")
            args = [step, "--no-repos"] if step == "knowledge-sync" and not maps else [step]
            rc = subprocess.run([sys.executable, "-m", "archbot.cli", *args], env=env, check=False).returncode
            typer.echo(f"nightly {step}: rc={rc}")
            _refresh_dashboards()

    def refresh() -> None:
        rc = subprocess.run([sys.executable, "-m", "archbot.cli", "knowledge-sync",
                             "--no-repos"], env=env, check=False).returncode
        typer.echo(f"refresh knowledge-sync: rc={rc}")
        _refresh_dashboards()

    if once:
        routine()
        return
    planned = None
    while True:
        schedule = projects.instance_config.schedule
        hour, minute = (int(x) for x in (at or schedule.nightly_at).split(":"))
        now = utcnow()
        when, kind = next_scheduled(now, hour, minute, schedule.refresh_hours, schedule.reminders_at)
        if (when, kind) != planned:
            typer.echo(f"next {kind} run at {when:%Y-%m-%d %H:%M} UTC")
            planned = (when, kind)
        wait = (when - now).total_seconds()
        if wait > _SCHEDULE_RECHECK:
            time.sleep(_SCHEDULE_RECHECK)
            continue
        time.sleep(max(wait, 0))
        planned = None
        if kind == "nightly":
            routine()
        elif kind == "reminders":
            rc = subprocess.run([sys.executable, "-m", "archbot.cli", "remind"], env=env, check=False).returncode
            typer.echo(f"reminders: rc={rc}")
        else:
            refresh()


def _refresh_dashboards() -> None:
    """Tell the server — on the same host network — that a step changed the
    database: its dashboards refetch (the SSE bus is per process).
    Best-effort: a reload shows the same."""
    import httpx

    s = get_settings()
    host = "127.0.0.1" if s.host in ("", "0.0.0.0", "::") else s.host
    headers = {"X-Archbot-Client": "scheduler",
               **({"Authorization": f"Bearer {s.api_token}"} if s.api_token else {})}
    try:
        httpx.post(f"http://{host}:{s.port}/api/factory/refresh", headers=headers, timeout=5)
    except httpx.HTTPError:
        pass


@app.command()
def serve(
    host: str = typer.Option(None, help="override bind host"),
    port: int = typer.Option(None, help="override bind port"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Run the webhook server. Provide secrets in the environment (e.g. sops exec-env)."""
    setup_logging(verbose)
    _refuse_unknown_env()
    import uvicorn

    from ..server import create_app

    s = get_settings()
    # The /api bind rule reads settings.host, so an override must land there.
    s.host, s.port = host or s.host, port or s.port
    app_instance = create_app(s)
    if s.dry_run:
        typer.echo("⚠️  dry_run is ON — no live Jira/GitHub writes. Set ARCHBOT_DRY_RUN=false to go live.")
    # No proxy in front: a client's X-Forwarded-For is never its address.
    uvicorn.run(app_instance, host=s.host, port=s.port, log_level="info", proxy_headers=False)
