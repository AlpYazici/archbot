"""What the bot tells people on a schedule: the approval-gate sweep (reminders / releases, intake
candidates), the merge reminders, the daily digest, the Slack channel notes.
"""

from __future__ import annotations

import asyncio
import logging

import typer

from .. import project_scope
from ..config import get_settings
from .common import engine_run, setup_logging

app = typer.Typer()


@app.command()
def sweep(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """Approval-gate SLA sweep (reminders / releases), the reminder of the
    bot's approved, unmerged PRs and the list of sub-tasks it could take.
    Needs the tracker credentials (run under sops); schedule it at least daily."""
    setup_logging(verbose)
    from ..engine import Engine

    engine = Engine(get_settings())

    async def go() -> tuple[dict, int, list[str]]:
        from .. import intake

        # The gates first: an optional step failing never holds them back.
        stats, reminded, listed = await engine.sweep_gates(), 0, []
        try:
            # With [schedule] reminders_at they run at their own time (`archbot remind`).
            if not engine.instance.schedule.reminders_at:
                reminded = await engine.remind_merges()
        except Exception:
            logging.getLogger(__name__).exception("merge reminders failed")
        for key in engine.projects:
            with project_scope.scope(key):
                try:
                    listed += await intake.post_candidates(engine)
                except Exception:
                    logging.getLogger(__name__).exception("candidate list of %s failed", key)
        return stats, reminded, listed
    try:
        stats, reminded, listed = asyncio.run(go())
    finally:
        engine.close()
    typer.echo(f"gate sweep: {stats}; approved PRs reminded of: {reminded}; "
               f"candidates listed: {len(listed)}")


@app.command()
def remind(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """The reminder of the bot's approved, unmerged PRs (Slack, profile
    `[slack] merge_reminders` / `merge_reminders_dm`): in the nightly sweep,
    or daily at the instance's `[schedule] reminders_at`."""
    setup_logging(verbose)
    from ..engine import Engine

    engine = Engine(get_settings())
    try:
        reminded = asyncio.run(engine.remind_merges())
    finally:
        engine.close()
    typer.echo(f"approved PRs reminded of: {reminded}")


@app.command()
def digest(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """The daily digest to the Slack channel (PDF when a PDF library is
    installed, markdown otherwise)."""
    setup_logging(verbose)
    from .. import slack

    typer.echo(engine_run(slack.send_digest))


@app.command("slack-notes")
def slack_notes(
    day: str = typer.Option(None, help="YYYY-MM-DD (default: yesterday, the instance's time zone)"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """A short note per Slack channel with conversation that day (the `slack`
    role), its actionable items into the suggestion inbox."""
    setup_logging(verbose)
    from datetime import date

    from .. import slack

    when = date.fromisoformat(day) if day else None
    typer.echo(engine_run(lambda e: slack.write_notes(e, when)))
