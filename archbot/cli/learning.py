"""The agent-driven learning loop over insights.py and learned_rules.py, once per project: scan,
insights, critical review, rule drafts, apply-learning (with its regression replay), deep dive,
the night overseer.
"""

from __future__ import annotations

import typer

from .. import project_scope
from ..harness import HarnessError
from .common import engine_run, setup_logging

app = typer.Typer()


def _per_project(coro_fn) -> list:
    """`coro_fn(engine)` once per project, each in its scope (a nightly
    step of every project); the results in project order."""

    async def go(engine):
        out = []
        for key in engine.projects:
            with project_scope.scope(key):
                out.append(await coro_fn(engine))
        return out
    return engine_run(go)


@app.command()
def scan(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """Nightly scan into the suggestion inbox, per project: the technical
    scan of its open issues."""
    setup_logging(verbose)
    from .. import insights

    results = _per_project(insights.scan)
    typer.echo(f"scan: {sum(len(a) for a in results)} new suggestion(s)")


@app.command("insights")
def insights_cmd(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """Weekly, per project, into the suggestion inbox: the rules to retire
    (code only) and the insight hypotheses."""
    setup_logging(verbose)
    from .. import insights, learned_rules

    async def go(engine):
        return await learned_rules.retire_rules(engine), await insights.weekly(engine)

    results = _per_project(go)
    retire, added = sum(len(r) for r, _ in results), sum(len(a) for _, a in results)
    typer.echo(f"insights: {added} new suggestion(s); rules to retire: {retire} new suggestion(s)")


@app.command("critical-review")
def critical_review_cmd(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """Weekly, per project: every open finding checked; one confirmed
    critical by two independent runs is posted to `[slack] critical_channel`."""
    setup_logging(verbose)
    from .. import insights

    posted = sum(len(p) for p in _per_project(insights.critical_review))
    typer.echo(f"critical review: {posted} finding(s) posted")


@app.command("draft-rules")
def draft_rules_cmd(
    learning: int = typer.Option(None, "--learning", help="draft (again) for this learning only"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Draft a harness rule for each proposed learning without one (the
    `insight` role of the learning's project, read-only). A human applies
    it (`archbot apply-learning`, POST /api/factory/learnings/{id}/apply):
    a regression replay, then a new harness revision."""
    setup_logging(verbose)
    from .. import learned_rules

    drafted = [i for ids in _per_project(lambda e: learned_rules.draft_rules(e, learning))
               for i in ids]
    typer.echo(f"rules drafted for learning(s): {', '.join(f'#{i}' for i in drafted) or 'none'}")


@app.command("apply-learning")
def apply_learning_cmd(
    learning: int = typer.Argument(..., help="the learning whose drafted rule to apply"),
    force: bool = typer.Option(False, "--force",
                               help="apply without the regression replay (said in the revision)"),
    yes: bool = typer.Option(False, "--yes", "-y", help="replay without asking"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Apply a learning's drafted rule as a new harness revision — after a
    regression replay of past failures against it (in dry-run, here and now;
    every replayed job is a full agent run), only when that is
    regression-free and catches a failure of the learning's class. Exits 1
    when the replay refuses it."""
    setup_logging(verbose)
    from .. import learned_rules

    try:
        if not force:
            p = engine_run(lambda e: learned_rules.replay_plan(e, learning, check=True))
            if not p["class_jobs"]:
                typer.echo(f"no replayable job of class {p['class']}: nothing to replay "
                           "(--force applies without the replay)")
                raise typer.Exit(1)
            typer.echo(f"replay: {p['class_jobs']} {p['class']} job(s) and {p['other_jobs']} "
                       f"other(s), {p['runs_min']}-{p['runs_max']} agent runs")
            if not yes and not typer.confirm("replay now?"):
                raise typer.Exit(1)
        out = engine_run(lambda e: learned_rules.apply_learning(e, learning, "cli", force=force))
    except (HarnessError, KeyError) as exc:
        typer.echo(f"not applied: {exc}")
        raise typer.Exit(2)
    r = out["replay"]
    for j in (r or {}).get("jobs", []):
        typer.echo(f"  {j['job']:<36} {j['class']:<22} before={'pass' if j['before'] else 'fail'} "
                   f"now={'pass' if j['after'] else 'fail'}  {j['reason'] or ''}"[:200])
    if r:
        typer.echo(f"replay: {r['why']} ({r['runs']} runs, {r['tokens']} tokens, ${r['cost_usd']})")
    if not out["applied"]:
        typer.echo(f"learning #{learning} not applied")
        raise typer.Exit(1)
    typer.echo(f"learning #{learning} applied: rev {out['rev']}, {out['path']}, seen by "
               f"{', '.join(out['seen_by']) or 'nobody'}")


@app.command("deep-dive")
def deep_dive_cmd(suggestion: int, verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """Deep analysis of one suggestion (same as the inbox button)."""
    setup_logging(verbose)
    from .. import insights

    typer.echo(engine_run(lambda e: insights.deep_dive(e, suggestion, actor="cli")))


@app.command("oversee")
def oversee_cmd(
    day: str = typer.Option(None, help="YYYY-MM-DD (default: yesterday, the instance's time zone)"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """The night overseer, per project: yesterday's Slack notes and the open
    suggestions checked against the tracker (live read-only tools), its
    findings with Jira drafts into the suggestion inbox; then the Assistant's
    channel memories compacted."""
    setup_logging(verbose)
    from datetime import date

    from .. import insights

    when = date.fromisoformat(day) if day else None
    results = _per_project(lambda e: insights.oversee(e, when))
    compacted = engine_run(lambda e: e.assistant.compact_memories())
    typer.echo(f"oversee: {sum(len(a) for a in results)} new suggestion(s); "
               f"{compacted} memory scope(s) compacted")
