"""Command-line interface: serve, doctor, simulate, metrics, the routine
steps, and the API client commands (status, jobs, job, approve, changes,
stop, say, prs, attach, ask, assistant, harness, project — HTTP to ARCHBOT_URL through
client.py). Command modules import their heavy dependencies inside the
command, so that the client commands start fast."""

from __future__ import annotations

import typer

from .. import client, github_auth
from ..config import get_settings
from . import (
    assistant,
    doctor,
    harness,
    jobs,
    learning,
    local,
    maintenance,
    notices,
    project,
    reports,
    service,
)

app = typer.Typer(add_completion=False, help="Jira -> Claude Code agent.")


@app.callback()
def _startup(project: str = typer.Option(
        None, "--project", envvar="ARCHBOT_PROJECT",
        help="the project the API client commands address (default: the only one)")) -> None:
    """Shared setup for every command: GitHub App credentials (if any), the
    client commands' project."""
    github_auth.configure(get_settings())
    client.project = project


for _commands in (
    doctor, local, service, maintenance, reports, learning, notices, jobs, assistant, harness,
    project,
):
    app.add_typer(_commands.app)
