"""Local runs with no live writes: `simulate` (offline, scripted) and `local-run` (one synthetic
sub-task through the real engine against the local pool, dry_run forced).
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import typer

from ..config import get_settings
from ..models import IssueContext, TriggerEvent, TriggerKind
from ..repos import RepoRegistry
from .common import setup_logging

app = typer.Typer()


@app.command()
def simulate(
    factory: bool = typer.Option(False, "--factory", help="the whole factory, end to end"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Run the full flow offline (no network, no writes) and print the transcript."""
    setup_logging(verbose)
    from ..simulation import run_demo

    if factory:
        from ..factory_demo import run_factory_demo

        tmp = Path(tempfile.mkdtemp(prefix="archbot-factory-"))
        try:
            r = asyncio.run(run_factory_demo(tmp))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        typer.echo("== factory simulation ==\n")
        for i, s in enumerate(r["steps"], 1):
            typer.echo(f"{i}. {s}")
        typer.echo(f"\n== conversation of {r['job'].id} ==")
        for m in r["conversation"]:
            who = f"{m['role']}/{m['kind']}"
            text = " ".join(m["text"].split())
            typer.echo(f"{m['data'].get('phase') or '-':<18} {who:<18} {text[:90]}")
        a = r["assistant"]
        typer.echo(f"\n== the Assistant ==\nQ: {a['question']}\nA: {a['answer']}")
        for words in a["actions"]:
            typer.echo(f"proposed (pending): {words}")
        typer.echo(f"its folder: {', '.join(a['files'])}")
        typer.echo("\n== event trail ==")
        for e in r["events"]:
            typer.echo(f"{e['ts'][11:19]}  {e['kind']:<40} {e['origin']:<6} {e['issue'] or e['repo'] or ''}")
        typer.echo("\n" + r["observer"])
        typer.echo(r["metrics"])
        if not (r["job"].pr_url and r["job"].phase.value == "done"):
            raise typer.Exit(1)
        typer.echo("✅ factory flow completed")
        return

    tmp = Path(tempfile.mkdtemp(prefix="archbot-sim-"))
    try:
        result = asyncio.run(run_demo(tmp))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    typer.echo("== simulation transcript ==\n")
    for i, c in enumerate(result["comments"], 1):
        typer.echo(f"--- Jira comment #{i} ---\n{c}\n")
    typer.echo(f"attachments: {result['attachments']}")
    typer.echo(f"state changes: {result['state_changes']}")
    typer.echo(f"final phase: {result['final_phase']}")
    if result["final_phase"] != "done":
        raise typer.Exit(1)
    typer.echo("\n✅ full flow completed: assign -> plan -> branch -> push -> draft PR -> linked")


@app.command("local-run")
def local_run(
    repo_key: str = typer.Argument(..., help="registered repo key (the pool repo)"),
    title: str = typer.Argument(..., help="synthetic sub-task title"),
    description: str = typer.Argument("", help="synthetic sub-task description"),
    labels: str = typer.Option("", help="comma-separated labels (e.g. chore)"),
    project: str = typer.Option(None, "--project", envvar="ARCHBOT_PROJECT",
                                help="the project the sub-task belongs to (default: the repo's)"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Drive ONE synthetic sub-task through the real engine against the local
    pool: the real agent, real worktree, verify in the sandbox image, review and
    policy gates — with a recording tracker and dry_run forced on (nothing is
    pushed, nothing is written to the tracker), in the repo's project.
    Prints the transcript, the resulting commit and the event-store trail."""
    setup_logging(verbose)
    from ..engine import Engine
    from ..simulation import RecordingTracker

    s = get_settings()
    s.dry_run = True
    s.require_approval = False
    registry = RepoRegistry.load(s)
    known = registry.for_project(project) if project else registry.repos
    repo = next((r for r in known if r.key == repo_key), None)
    if repo is None:
        typer.echo(f"unknown repo {repo_key!r}; known: {', '.join(r.key for r in known)}")
        raise typer.Exit(2)
    key = f"LOCAL-{int(time.time()) % 100000}"
    issue = IssueContext(
        id=key.lower(), identifier=key, title=title, description=description,
        url=f"local://{key}", labels=[x.strip() for x in labels.split(",") if x.strip()],
        components=[repo_key], issue_type="Sub-task",
    )
    state = {"issue": issue, "comments": [], "attachments": [], "state_changes": [], "worklogs": []}
    engine = Engine(s, registry=registry, tracker_factory=lambda: RecordingTracker(state))

    async def go():
        await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue.id),
                            project=repo.project)
        jobs = await engine.store.get_for_issue(issue.id)
        runs = await engine.events.runs(job_id=jobs[0].id) if jobs else []
        return jobs, runs

    try:
        jobs, runs = asyncio.run(go())
    finally:
        engine.close()
    for i, c in enumerate(state["comments"], 1):
        typer.echo(f"--- tracker comment #{i} ---\n{c}\n")
    job = jobs[0] if jobs else None
    if job is None:
        raise typer.Exit(1)
    typer.echo(f"phase: {job.phase.value}  risk: {job.risk_class}  diff lines: {job.diff_lines}  "
               f"verify rounds: {job.verify_attempts}  review: {job.review_verdict}")
    for r in runs:
        typer.echo(f"run {r['phase']:<13} ok={r['ok']} tokens in/out={r['input_tokens']}/"
                   f"{r['output_tokens']} cost=${r['cost_usd'] or 0:.4f}")
    if job.branch:
        out = subprocess.run(
            ["git", "log", "--stat", "-p", f"origin/{job.base_branch}..{job.branch}"],
            cwd=repo.local_path, capture_output=True, text=True,
            check=False,
        ).stdout
        typer.echo(f"\n== commit on {job.branch} (local only) ==\n{out[:20000]}")
    if job.phase.value != "done":
        raise typer.Exit(1)
