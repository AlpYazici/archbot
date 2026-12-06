"""Questions over the API: `ask` (the Assistant, or a job's agent with --job) and the `assistant`
group (chat, threads), with the y/N confirm of proposed actions.
"""

from __future__ import annotations

import typer

from .. import client, runtimes
from .remote import JSON_OPTION, call_remote, echo_notice

app = typer.Typer()


def _interactive() -> bool:
    """Whether stdin is a terminal a person answers y/N on."""
    import sys

    return sys.stdin.isatty()


def _assistant_step(m: dict) -> None:
    """A step of an Assistant run while the CLI waits: tool calls and notes."""
    if m["kind"] == "tool_use":
        echo_notice(f"→ {m['text']}")
    elif m["role"] == "system":
        echo_notice(m["text"])


def _assistant_turn(c: client.Client, text: str, thread_id: str | None,
                    after: int, model: str | None) -> tuple[str, int, bool]:
    """One question to the Assistant, answered with `model` (None: the
    role's): its steps dimmed on stderr, the answer on stdout, then each
    proposed action — confirmed with y/N when stdin is a terminal,
    otherwise left pending for the dashboard. Returns (the thread id, the
    last message id seen, answered)."""
    tid = client.assistant_post(c, text, thread_id, model)
    answer, actions = client.assistant_answer(c, tid, after, echo_notice, _assistant_step)
    if answer["kind"] != "answer":
        typer.echo(f"error: {answer['text']}", err=True)
        return tid, answer["id"], False
    typer.echo(answer["text"])
    for m in actions:
        action_id = m["data"]["action_id"]
        typer.echo(typer.style(m["text"], bold=True))
        if _interactive() and typer.confirm("  confirm?", default=False):
            r = client.assistant_confirm(c, action_id)
            typer.echo(f"  {'done' if r['ok'] else 'failed'}: {r['result']}")
        else:
            typer.echo(f"  pending — confirm or dismiss it in the dashboard (action {action_id})")
    return tid, max(m["id"] for m in [answer, *actions]), True


# Every model some runtime's Assistant offers. The server's runtime decides
# which of them it takes (its 422 is shown); this client's settings never do.
_ASSISTANT_MODELS = sorted({m for r in runtimes.RUNTIMES.values() for m in r.models})


def _assistant_model(model: str | None) -> str | None:
    if model is not None and model not in _ASSISTANT_MODELS:
        raise typer.BadParameter(f"{model!r} is not one of {', '.join(_ASSISTANT_MODELS)}")
    return model


_MODEL = typer.Option(None, "--model", "-m", callback=_assistant_model,
                      help="the Assistant's model (default: the assistant role's)")


@app.command()
def ask(
    question: str = typer.Argument(..., help="the question"),
    job_ref: str = typer.Option(None, "--job", "-j",
                                help="job id or issue key: ask that job's agent, not the Assistant"),
    model: str | None = _MODEL,
) -> None:
    """Ask the Assistant (a new thread) and print its answer; each action it
    proposes is confirmed with y/N on a terminal, else left pending for the
    dashboard. With --job: ask a job's agent — its build session answers
    read-only (a finished job's pushed branch is checked out again for it),
    nothing changes, nothing reaches the issue; a running job gets the
    question as a message to its live run instead."""
    if job_ref and model:
        raise typer.BadParameter("only the Assistant takes a model, not a job's agent",
                                 param_hint="--model")
    if job_ref is None:
        try:
            with client.Client() as c:
                tid, _, answered = _assistant_turn(c, question, None, 0, model)
        except client.ApiError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1)
        except KeyboardInterrupt:
            typer.echo("interrupted — the answer still lands in the thread "
                       "(`archbot assistant threads`)", err=True)
            raise typer.Exit(130)
        echo_notice(f"thread {tid} · go on with `archbot assistant chat --thread {tid}`")
        if not answered:
            raise typer.Exit(1)
        return
    try:
        with client.Client() as c:
            answered, text = client.ask(c, job_ref, question, echo_notice)
    except client.ApiError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1)
    except KeyboardInterrupt:
        typer.echo("interrupted — the answer still lands in the job's conversation "
                   "(`archbot attach`)", err=True)
        raise typer.Exit(130)
    if not answered:
        typer.echo(f"error: {text}", err=True)
        raise typer.Exit(1)
    typer.echo(text)


assistant_app = typer.Typer(no_args_is_help=True, help=(
    "The Assistant, the factory's read-only shared intelligence: chat, threads. "
    "A single question: `archbot ask \"…\"`."))


app.add_typer(assistant_app, name="assistant")


@assistant_app.command("chat")
def assistant_chat(
    thread: str = typer.Option(None, "--thread", "-t",
                               help="go on in this thread (`archbot assistant threads`)"),
    model: str | None = _MODEL,
) -> None:
    """Talk to the Assistant: one question per line, all in one thread (its
    session remembers the conversation), each answered with --model.
    Proposed actions ask y/N on a terminal. Ctrl-D exits."""
    import sys

    try:
        with client.Client() as c:
            last = 0
            if thread:
                for m in client.messages(c, None, thread_id=thread):
                    if m["kind"] in ("ask", "answer", "action", "status"):
                        typer.echo(client.format_message(m))
                    last = m["id"]
            echo_notice("one question per line · Ctrl-D exits")
            while True:
                if _interactive():
                    typer.echo("> ", nl=False, err=True)
                line = sys.stdin.readline()
                if not line:
                    break
                if not line.strip():
                    continue
                try:
                    thread, last, _ = _assistant_turn(c, line.strip(), thread, last, model)
                except client.ApiError as exc:
                    if exc.status is None:
                        raise
                    typer.echo(f"error: {exc}", err=True)
    except client.ApiError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1)
    except KeyboardInterrupt:
        pass


@assistant_app.command("threads")
def assistant_threads(as_json: bool = JSON_OPTION) -> None:
    """The Assistant's threads, newest first: id, origin, last activity, title."""
    call_remote(client.assistant_threads, as_json)
