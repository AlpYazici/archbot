"""The instance and its jobs over the API: status, jobs, job, approve, changes, stop, say, prs, and
`attach` (follow a job's conversation live, a typed line goes to the agent).
"""

from __future__ import annotations

import typer

from .. import client
from .remote import JSON_OPTION, call_remote, echo_notice

app = typer.Typer()


_REF = typer.Argument(..., help="job id or issue key")


@app.command()
def status(as_json: bool = JSON_OPTION) -> None:
    """Instance health: paused, dry run, live runs, gates, open PRs, agent accounts."""
    call_remote(client.status, as_json)


@app.command()
def jobs(
    filter_: str = typer.Option("all", "--filter", help="active | queued | waiting | finished | all"),
    repo: str = typer.Option(None, "--repo", help="only this repo key"),
    as_json: bool = JSON_OPTION,
) -> None:
    """Jobs as a compact table."""
    call_remote(lambda c: client.jobs(c, filter_, repo), as_json)


@app.command()
def job(ref: str = _REF, as_json: bool = JSON_OPTION) -> None:
    """One job: summary, phase, plan, PR, last steps."""
    call_remote(lambda c: client.job(c, ref), as_json)


@app.command()
def approve(ref: str = _REF) -> None:
    """Approve the plan of a job waiting at the gate."""
    call_remote(lambda c: client.approve(c, ref))


@app.command()
def changes(ref: str = _REF, text: str = typer.Argument(..., help="what to change in the plan")) -> None:
    """Request changes at the approval gate: the plan is revised, not approved."""
    call_remote(lambda c: client.changes(c, ref, text))


@app.command()
def stop(ref: str = _REF) -> None:
    """Stop a job: kill its live run, or release it at the gate / in the queue."""
    call_remote(lambda c: client.stop(c, ref))


@app.command()
def say(ref: str = _REF, text: str = typer.Argument(..., help="message to the agent")) -> None:
    """Message the agent like an issue comment: steer, gate feedback, PR revision."""
    call_remote(lambda c: client.say(c, ref, text))


@app.command()
def prs(
    state: str = typer.Option("open", "--state", help="open | merged | closed | all"),
    as_json: bool = JSON_OPTION,
) -> None:
    """The bot's PRs with their live GitHub state."""
    call_remote(lambda c: client.prs(c, state), as_json)


def _message_text(m: dict) -> str:
    text = client.format_message(m)
    return typer.style(text, dim=True) if m["kind"] == "thinking" else text


@app.command()
def attach(
    ref: str = _REF,
    no_input: bool = typer.Option(False, "--no-input", help="only follow; read nothing from stdin"),
) -> None:
    """Follow a job's conversation live: everything so far, then every new
    step. A typed line goes to the agent — a live run is steered with it,
    otherwise the job is asked (read-only). Ctrl-C or Ctrl-D exits."""
    import sys
    import threading

    lock, stop, failed = threading.Lock(), threading.Event(), []

    def show(text: str, err: bool = False) -> None:
        with lock:
            typer.echo(text, err=err)

    def notice(text: str) -> None:
        with lock:
            echo_notice(text)

    def live(c: client.Client, job_id: str, last: int) -> None:
        for m in client.follow(c, job_id, last, stop, notice):
            show(_message_text(m))

    def background(c: client.Client, job_id: str, last: int) -> None:
        try:
            live(c, job_id, last)
        except Exception as exc:  # noqa: BLE001 — ends the session; after an exit it is moot
            if not stop.is_set():
                failed.append(exc)
                show(f"error: {exc} (Enter or Ctrl-D exits)", err=True)
                stop.set()

    try:
        with client.Client() as c:
            j = client.resolve(c, ref)
            show(f"{j['issue_identifier']}  {j['title']}  ({j['id']}, {j['phase']})")
            last = 0
            for m in client.messages(c, j["id"]):
                show(_message_text(m))
                last = m["id"]
            show(typer.style("-- live · " + ("Ctrl-C exits" if no_input else
                             "a typed line goes to the agent · Ctrl-D exits") + " --", dim=True))
            if no_input:
                live(c, j["id"], last)     # until Ctrl-C
                return
            threading.Thread(target=background, args=(c, j["id"], last), daemon=True).start()
            while not stop.is_set():
                line = sys.stdin.readline()
                if not line:
                    break
                if not line.strip():
                    continue
                try:
                    client.send(c, j, line.strip())
                except client.ApiError as exc:
                    show(f"error: {exc}", err=True)
    except client.ApiError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
    if failed:
        raise typer.Exit(1)
