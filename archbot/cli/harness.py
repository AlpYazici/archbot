"""The `harness` group: a project's versioned files over the API (ls, show, $EDITOR edit, history,
diff, rollback).
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import typer

from .. import client
from .remote import JSON_OPTION, REV_OPTION, call_remote

app = typer.Typer()


harness_app = typer.Typer(no_args_is_help=True, help=(
    "The project's files — profile.toml, policy.toml, analysis-format.toml and the agent "
    "harness — versioned in the database: ls, show, edit, history, diff, rollback. "
    "Every change is a new revision authored `cli`."))


app.add_typer(harness_app, name="harness")


@harness_app.command("ls")
def harness_ls(rev: int = REV_OPTION, as_json: bool = JSON_OPTION) -> None:
    """The files of a revision: path, kind, size."""
    call_remote(lambda c: client.harness_ls(c, rev), as_json)


@harness_app.command("show")
def harness_show(
    path: str = typer.Argument(..., help="e.g. profile.toml, guidance.md, rules/<name>.md"),
    rev: int = REV_OPTION, as_json: bool = JSON_OPTION,
) -> None:
    """A harness file's content."""
    call_remote(lambda c: client.harness_show(c, path, rev), as_json)


def _harness_edit(c: client.Client, path: str, reason: str | None) -> str:
    """$EDITOR on a temp copy of the file (empty for a new one); a changed
    copy becomes a new revision. A copy the server rejects (400) can be
    edited again; whenever it is not saved, it is kept and its path named."""
    import shlex

    current, base_rev = client.harness_content(c, path) or ("", None)
    fd, tmp = tempfile.mkstemp(prefix="archbot-harness-", suffix="-" + Path(path).name)
    with os.fdopen(fd, "w") as f:
        f.write(current)
    editor = shlex.split(os.environ.get("EDITOR") or "vi")
    kept = f"your copy is kept in {tmp}"
    try:
        while True:
            rc = subprocess.run([*editor, tmp], check=False).returncode
            content = Path(tmp).read_text()
            if content == current:
                os.unlink(tmp)
                return "no change"
            if rc:
                raise client.ApiError(f"the editor exited with {rc} — {kept}")
            reason = reason or typer.prompt("reason")
            try:
                done = client.harness_put(c, path, content, reason, base_rev)
            except client.ApiError as exc:
                if exc.status != 400:
                    raise client.ApiError(f"{exc} — {kept}") from None
                typer.echo(f"error: {exc}", err=True)
                if not typer.confirm("edit again?", default=True):
                    raise client.ApiError(kept) from None
                continue
            os.unlink(tmp)
            return done
    except typer.Abort:
        raise client.ApiError(f"aborted — {kept}") from None


@harness_app.command("edit")
def harness_edit(
    path: str = typer.Argument(..., help="e.g. policy.toml, rules/<name>.md (new: created)"),
    reason: str = typer.Option(None, "--reason", help="why (asked for when missing)"),
) -> None:
    """Edit a harness file in $EDITOR; saved changes become a new revision."""
    call_remote(lambda c: _harness_edit(c, path, reason))


@harness_app.command("history")
def harness_history(
    limit: int = typer.Option(20, "--limit", help="newest N revisions"),
    as_json: bool = JSON_OPTION,
) -> None:
    """Revisions, newest first: who, when, why, which files."""
    call_remote(lambda c: client.harness_history(c, limit), as_json)


@harness_app.command("diff")
def harness_diff(
    from_rev: int = typer.Argument(..., metavar="FROM"),
    to_rev: int = typer.Argument(None, metavar="[TO]", help="default: the active revision"),
    as_json: bool = JSON_OPTION,
) -> None:
    """A unified diff per changed file between two revisions."""
    call_remote(lambda c: client.harness_diff(c, from_rev, to_rev), as_json)


@harness_app.command("rollback")
def harness_rollback(
    rev: int = typer.Argument(..., help="the revision whose files come back"),
    reason: str = typer.Option(..., "--reason", help="why"),
) -> None:
    """A new revision with the files of an older one."""
    call_remote(lambda c: client.harness_rollback(c, rev, reason))
