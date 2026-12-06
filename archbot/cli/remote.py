"""What the API client commands share: the one-call wrapper over client.py (text or --json, a one-
line error and exit 1), the dimmed stderr notice, the --json and --rev options.
"""

from __future__ import annotations

import typer

from .. import client

JSON_OPTION = typer.Option(False, "--json", help="print the raw JSON")


def call_remote(fn, as_json: bool = False) -> None:
    """One client command against ARCHBOT_URL: text (or --json) on stdout; a
    one-line error on stderr and exit 1 on failure."""
    import json

    try:
        with client.Client() as c:
            out = fn(c)
    except client.ApiError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1)
    if isinstance(out, tuple):
        data, text = out
        out = json.dumps(data, indent=2) if as_json else text
    typer.echo(out)


def echo_notice(text: str) -> None:
    typer.echo(typer.style(f"({text})", dim=True), err=True)


REV_OPTION = typer.Option(None, "--rev", help="a past revision (default: the active one)")
