"""Keeping the installation's data in shape: database backup + retention, housekeeping, the repo
pool, the knowledge sync, the Assistant's folder.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import typer

from .. import git_ops, github_auth
from ..config import get_settings
from ..models import utcnow
from ..repos import RepoRegistry
from .common import engine_run, setup_logging

app = typer.Typer()


@app.command("pool-sync")
def pool_sync(
    project: str = typer.Option(None, "--project", envvar="ARCHBOT_PROJECT",
                                help="only this project's repos (default: every project's)"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """The repository pool: clone or fetch every registered repo (or
    `--project`'s) into its local_path with the bot's credentials (`archbot
    project import` registers a profile's pool.toml). A repo that cannot be
    cloned or fetched is reported."""
    setup_logging(verbose)
    s = get_settings()
    registry = RepoRegistry.load(s)
    repos = registry.for_project(project) if project else registry.repos

    async def sync(r) -> bool:
        dest = Path(r.local_path)
        try:
            if (dest / ".git").exists():
                await git_ops.run_git(["fetch", "--prune", "origin"], cwd=str(dest), timeout=600,
                                      owner=await git_ops.remote_owner(str(dest), "origin"))
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                await git_ops.run_git(["clone", r.remote, str(dest)], cwd=str(dest.parent),
                                      timeout=1800, owner=github_auth.owner_of(r.remote))
            return True
        except Exception as exc:  # noqa: BLE001
            typer.echo(f"!! {r.key}: {exc}")
            return False

    async def go():
        return [await sync(r) for r in repos]

    ok = asyncio.run(go())
    typer.echo(f"pool: {sum(ok)}/{len(repos)} repos ready ({s.db_path})")
    if not all(ok):
        raise typer.Exit(1)


@app.command("knowledge-sync")
def knowledge_sync(
    confluence: bool = typer.Option(True, help="copy the projects' Confluence spaces (incremental)"),
    repos: bool = typer.Option(True, help="map the repositories whose default-branch HEAD moved"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """The knowledge layer: Confluence copy and repo maps into the database,
    then the read-only knowledge folder (knowledge_dir) re-rendered. Exits 1
    when a source reported an error."""
    setup_logging(verbose)
    from .. import knowledge

    out = engine_run(lambda e: knowledge.sync(e, confluence=confluence, repos=repos))
    cf, rp = out.get("confluence"), out.get("repos")
    if cf is not None:
        typer.echo(f"confluence: {cf.get('fetched', 0)} fetched, {cf.get('unchanged', 0)} unchanged, "
                   f"{cf.get('deleted', 0)} deleted")
    if rp is not None:
        typer.echo(f"repo maps: generated {', '.join(rp['generated']) or 'none'}; "
                   f"unchanged {len(rp['unchanged'])}")
    errors = (cf or {}).get("errors", []) + [f"{k}: {v}" for k, v in (rp or {}).get("failed", {}).items()]
    for e in errors:
        typer.echo(f"!! {e}")
    r = out["render"]
    typer.echo(f"folder: {r['files']} files, {r['written']} written, {r['removed']} removed "
               f"({get_settings().knowledge_dir})")
    if errors:
        raise typer.Exit(1)


@app.command("assistant-render")
def assistant_render(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """The Assistant's private folder (assistant_dir: FACTORY.md, jobs/,
    slack/): the jobs and Slack channel-days written since the last render.
    Also done before every Assistant run."""
    setup_logging(verbose)
    out = engine_run(lambda e: e.assistant.render())
    typer.echo(f"assistant folder: {out['jobs']} job(s) rendered, {out['written']} file(s) written, "
               f"{out['removed']} removed ({get_settings().assistant_dir})")


@app.command()
def backup(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """Nightly maintenance: an online copy of the database into backup_dir
    (`archbot-<stamp>.db`, keeps the last 14; none with `backup_copy` off),
    then drop raw event payloads and run texts and delete conversation
    messages past the retention period. Safe while the bot runs."""
    setup_logging(verbose)
    from ..eventstore import EventStore

    s = get_settings()
    stamp = utcnow().strftime('%Y%m%d-%H%M%S')

    async def go() -> tuple[str, int, int, int]:
        es = EventStore(s.db_path)
        try:
            dest = (await es.backup(str(Path(s.backup_dir) / f"archbot-{stamp}.db"))
                    if s.backup_copy else "no copy (backup_copy is off)")
            pruned = await es.prune(s.events_retention_days)
            texts = await es.prune_run_texts(s.events_retention_days)
            deleted = await es.prune_messages(s.events_retention_days)
            return dest, pruned, texts, deleted
        finally:
            es.close()

    dest, pruned, texts, deleted = asyncio.run(go())
    if s.backup_copy:
        for old in sorted(Path(s.backup_dir).glob("archbot-*.db"))[:-14]:
            old.unlink()
    typer.echo(f"backup: {dest}\npayloads pruned (> {s.events_retention_days} d): {pruned}\n"
               f"run texts pruned (> {s.events_retention_days} d): {texts}\n"
               f"messages deleted (> {s.events_retention_days} d): {deleted}")


@app.command()
def housekeeping(
    dry_run: bool = typer.Option(False, "--dry-run", help="list what would go, remove nothing"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Nightly cleanup (housekeeping.py): the worktrees, package caches,
    held-back tests and agent homes of jobs finished for
    housekeeping_keep_days (never while their PR is open), crashed
    replay scratch dirs, orphaned worktrees and caches, stale
    baseline verify results. Safe while the bot runs."""
    setup_logging(verbose)
    from .. import housekeeping as hk

    r = engine_run(lambda e: hk.run(e, dry_run=dry_run))
    verb = "would remove" if dry_run else "removed"
    for d in r["removed"]:
        typer.echo(f"{verb} {d['kind']:<8} {d['bytes']:>12} B  {d['path']}")
    for k in r["keys"]:
        typer.echo(f"{verb} setting  {k}")
    for reason in r.get("unreconciled", []):
        typer.echo(f"kept (PR state unknown): {reason}")
    if r.get("reconciled"):
        typer.echo(f"{r['reconciled']} PR close(s) GitHub reported that the bot had missed")
    typer.echo(f"housekeeping: {verb} {r['dirs']} dir(s), {r['bytes']} bytes, "
               f"{r['settings']} verify.base setting(s) (> {r['keep_days']} d)")
