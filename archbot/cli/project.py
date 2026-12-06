"""The `project` group: projects as profile directories (ls, create, import, export), read and
written locally with harness.read_dir / write_dir.
"""

from __future__ import annotations

from pathlib import Path

import typer

from .. import client
from ..harness import HarnessError, read_dir, write_dir
from .remote import JSON_OPTION, REV_OPTION, call_remote

app = typer.Typer()


project_app = typer.Typer(no_args_is_help=True, help=(
    "The projects' configuration — profile, policy, analysis format, harness — as profile "
    "directories: ls, create, import, export. An import is one new revision authored `cli`."))


app.add_typer(project_app, name="project")


_KEY = typer.Option(None, "--key", help="the project (default: --project, else the only one)")


_IMPORT_DIR = typer.Argument(..., exists=True, file_okay=False,
                             help="a profile directory (profile.toml, harness/, …)")


_EXPORT_DIR = typer.Argument(..., help="a new or empty directory")


@project_app.command("ls")
def project_ls(as_json: bool = JSON_OPTION) -> None:
    """The projects: key, name, active revision."""
    call_remote(client.projects, as_json)


@project_app.command("create")
def project_create(
    key: str = typer.Argument(..., help="the new project's key (lowercase letters, digits, - _)"),
    name: str = typer.Option(..., "--name", help="its display name"),
) -> None:
    """A new project from the package's default profile (rev 1); edit its
    files with `archbot --project KEY harness edit …` or import a profile
    directory into it."""
    call_remote(lambda c: client.project_create(c, key, name))


@project_app.command("import")
def project_import(
    directory: Path = _IMPORT_DIR,
    key: str = _KEY,
    reason: str = typer.Option(None, "--reason", help="why (default: the directory's name)"),
) -> None:
    """A profile directory's files as the project's new revision (none when
    nothing differs); the repos of its pool.toml the database lacks are
    registered, registered ones never changed."""
    pool = directory / "pool.toml"
    files, text = read_dir(directory), pool.read_text() if pool.is_file() else ""
    call_remote(lambda c: client.project_import(c, key, files, text,
                                                reason or f"import {directory.resolve().name}"))


@project_app.command("export")
def project_export(
    directory: Path = _EXPORT_DIR,
    key: str = _KEY, rev: int = REV_OPTION,
) -> None:
    """A project's revision as a profile directory, with the registered
    repos as its pool.toml."""

    def export(c: client.Client) -> str:
        doc = client.project_files(c, key, rev)
        try:
            write_dir(directory, doc["files"])
        except HarnessError as exc:
            raise client.ApiError(str(exc)) from None
        if doc["pool"]:
            (directory / "pool.toml").write_text(doc["pool"])
        return f"project {doc['key']} rev {doc['rev']}: {len(doc['files'])} file(s) in {directory}"
    call_remote(export)
