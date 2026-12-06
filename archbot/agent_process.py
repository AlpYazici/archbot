"""One agent CLI process: starting it (`start`), the prompt on its stdin
(`write_prompt`), its stream-json events and stderr (`read_events`,
`read_stderr`), stopping it (`stop`), and `RunHandle`, the handle another task
uses to interrupt a run (SIGINT first, a kill after a grace period), with the
run's id and its conversation sink (`attach` registers the process on it).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import uuid
from collections.abc import Awaitable, Callable

from .agent_stream import stream_messages
from .container import docker_kill, kill_group

log = logging.getLogger(__name__)


class RunHandle:
    """Registration for one live agent run, so another asyncio task (a user
    comment landing mid-run) can interrupt it for steering. `interrupt()` is
    idempotent and never raises — even before the subprocess exists or after
    it already died; the `steered` flag alone marks the run as interrupted.

    The first signal is SIGINT (`docker kill --signal INT` in container mode):
    a clean cancellation the CLI can catch and flush its transcript for, unlike
    SIGTERM/SIGKILL which cut the run before anything is written. Only a
    process that ignores SIGINT gets force-killed, after a short grace period.

    It also names the run from its start — `run_id`, on the run's `runs` row
    and on each of its conversation messages — and carries the run's
    conversation sink: `on_message` is awaited with every message the stream
    yields (`stream_messages`); None = the run's steps are not recorded."""

    def __init__(self) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.container: str | None = None
        self.steered = False
        self.run_id = uuid.uuid4().hex
        self.on_message: Callable[[dict], Awaitable[None]] | None = None

    async def emit(self, event: dict) -> None:
        """Hand a stream-json event's conversation messages to `on_message`;
        a failing sink never breaks the run."""
        if self.on_message is None:
            return
        for msg in stream_messages(event):
            try:
                await self.on_message(msg)
            except Exception:
                log.exception("conversation message not recorded")

    async def interrupt(self) -> None:
        self.steered = True
        proc = self.proc
        if proc is None or proc.returncode is not None:
            return
        if self.container:
            await docker_kill(self.container, sig="INT")
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGINT)
            except (ProcessLookupError, PermissionError):
                try:
                    proc.terminate()
                except ProcessLookupError:
                    return
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except (TimeoutError, ProcessLookupError):
            if self.container:
                await docker_kill(self.container)  # escalate: SIGKILL
            else:
                await kill_group(proc)


async def start(cmd: list[str], cwd: str | None, env: dict) -> asyncio.subprocess.Process:
    """Start the agent CLI in a session of its own, its stdin, stdout and stderr piped."""
    return await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True, env=env,
        # stream-json emits one JSON object per line; a single event can be
        # megabytes (large file reads). The default 64 KiB StreamReader limit
        # kills the run with "Separator is found, but chunk is longer than
        # limit" on big repos — raise it well past any realistic event.
        limit=32 * 1024 * 1024,
    )


async def attach(
    handle: RunHandle, proc: asyncio.subprocess.Process, container: str | None,
) -> None:
    """Register the started process on its handle; a run steered already is interrupted now."""
    handle.proc = proc
    handle.container = container
    if handle.steered:  # interrupted before the process even started
        await handle.interrupt()


async def write_prompt(proc: asyncio.subprocess.Process, prompt: str) -> None:
    """Write the prompt to the process's stdin and close it."""
    # The prompt travels on stdin, not argv (a multi-thousand-line
    # review/fix prompt can exceed the OS argv size limit). Runs
    # alongside the readers (read_events, read_stderr) so a large prompt
    # can't deadlock on full pipe buffers before the agent starts draining stdout.
    if proc.stdin is None:
        return
    try:
        proc.stdin.write(prompt.encode())
        await proc.stdin.drain()
        proc.stdin.close()
    except (BrokenPipeError, ConnectionResetError):
        # the agent exited before consuming the whole prompt (e.g. a bad
        # flag or auth failure) — not our failure to report. Let the exit
        # code and the stderr read_stderr captures determine the
        # AgentResult instead of raising out of gather().
        pass


async def read_events(
    proc: asyncio.subprocess.Process, container: str | None,
    on_event: Callable[[dict], Awaitable[str | None]],
) -> str | None:
    """Hand each stdout event to `on_event`; stops the run on the stuck reason it returns."""
    async for raw in proc.stdout:
        s = raw.decode(errors="replace").strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):  # a JSON line that is no event
            continue
        if stuck := await on_event(ev):
            # A loop: stop it here, like a timeout — no further turns.
            await stop(proc, container)
            return stuck
    return None


async def read_stderr(proc: asyncio.subprocess.Process, buf: bytearray) -> None:
    """Collect the process's stderr into `buf`."""
    async for raw in proc.stderr:
        buf.extend(raw)


async def stop(proc: asyncio.subprocess.Process, container: str | None) -> None:
    """Kill the run: its container, if it has one, then its process group."""
    if container:
        await docker_kill(container)
    await kill_group(proc)
