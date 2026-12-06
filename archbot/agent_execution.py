"""Running an agent command and accounting for the run: `AgentExecution`, the
middle class of the runner's chain (on agent_command.AgentCommand, under
agent_runner.AgentRunner).

`_run` refuses what may not run on the host (a write phase; any run of a
container-only runtime, the openai one), adds the repository's guidance to the
command and runs it on the pool's next account, once more on the next one when
that account hit its usage limit. Auth comes from the chosen pool account
(accounts.py: a subscription OAuth token or an Anthropic API key) or, with none
configured, the host's existing `claude` login. `_run_on` runs it on one
account, in the sandbox container or on the host, and stamps the result with
the account, the harness revision, the model and the texts the run was given;
`_exec` runs the process with the scrubbed env under the timeout and the
StuckDetector, and its `result` event becomes the run's AgentResult with, on a
resumed session, only the cost this run added. The CLI's stream-json protocol
is agent_stream.py and the process (start, its stream and stderr, stop, the
handle on a live run) agent_process.py.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import accounts, agent_process, runtimes
from .agent_command import AgentCommand
from .agent_process import RunHandle
from .agent_stream import STUCK, StuckDetector, event_to_steps, is_stuck, parse_result, top_model
from .container import scrubbed_env
from .models import AgentResult, RunUsage

log = logging.getLogger(__name__)


def _flag_value(cmd: list[str], flag: str) -> str | None:
    return cmd[cmd.index(flag) + 1] if flag in cmd and cmd.index(flag) + 1 < len(cmd) else None


def session_exists(agent_home: str, session_id: str, runtime: runtimes.Runtime) -> bool:
    """Whether a per-job agent home holds `runtime`'s transcript of
    `session_id` (another runtime's session is not resumable)."""
    return any(Path(agent_home).glob(runtime.sessions.format(sid=session_id)))


def _resume(cmd: list[str], agent_home: str | None, runtime: runtimes.Runtime) -> list[str]:
    """`cmd` for a repeat on another account: a pre-set `--session-id` whose
    transcript the failed attempt already wrote is resumed instead (the CLI
    refuses to reuse an existing id); the session stays the same."""
    if "--session-id" not in cmd or not agent_home:
        return cmd
    i = cmd.index("--session-id")
    if not session_exists(agent_home, cmd[i + 1], runtime):
        return cmd
    return [*cmd[:i], "--resume", *cmd[i + 1:]]


@dataclass
class _RunState:
    """What a run's stream has told so far: its stuck detector, `result` event and model."""
    detector: StuckDetector
    result_event: dict | None = None
    init_model: str | None = None


class AgentExecution(AgentCommand):
    """A command's run on the pool's account and what it cost."""

    async def _run(
        self, cmd: list[str], host_workdir: str, prompt: str, agent_home: str | None = None,
        on_step=None, handle: RunHandle | None = None, require_container: bool = False,
        extra_mounts: dict[str, str] | None = None, role: str | None = None,
        cache_dir: str | None = None, shots_dir: str | None = None, tools_dir: str | None = None,
        guidance_ref: str | None = None,
    ) -> AgentResult:
        """One run of `cmd` on the pool's next account; `role` names the
        agent role whose `max_tokens` the run is held to (StuckDetector);
        `cache_dir` / `shots_dir` / `tools_dir` go to the container
        (`_container_wrap`); `guidance_ref`: where the repo's CLAUDE.md is
        read (`_with_repo_guidance`, default `origin/HEAD`)."""
        # Write phases (implement/revise/fix) may ONLY run in the container: the
        # mount is the real isolation barrier (no .git, no gh, no host FS), a
        # host-side `--disallowedTools` is just a deny-list the agent's own
        # shell could route around. Read-only phases are unaffected.
        if require_container and not self.settings.run_agent_in_container:
            log.error("refusing write phase on the host — run_agent_in_container is false")
            return AgentResult(ok=False, error="write phase requires run_agent_in_container=true")
        # A container-only runtime never runs on the host, whatever the phase:
        # the host-side kill would not reach its commands' process groups.
        runtime = self.settings.runtime
        if runtime.container_only and not self.settings.run_agent_in_container:
            log.error("refusing a %s run on the host — run_agent_in_container is false",
                      runtime.name)
            return AgentResult(
                ok=False, error=f"the {runtime.name} runtime requires run_agent_in_container=true")
        if runtime.model_required and "--model" not in cmd:
            return AgentResult(ok=False, error=(
                f"no model for this run: the {runtime.name} runtime has no default model; set "
                f"ARCHBOT_{runtime.name.upper()}_MODEL or the role's `model` in agents.toml"))
        max_tokens = self.projects.current().active().agent(role).max_tokens if role else 0
        cmd = await self._with_repo_guidance(cmd, host_workdir, guidance_ref or "origin/HEAD")
        args = (host_workdir, prompt, agent_home, on_step, handle, extra_mounts, max_tokens,
                cache_dir, shots_dir, tools_dir)
        # A run that fails on its account's usage limit rests that account and
        # is repeated ONCE on the next one — same session (a local file),
        # nothing else changes; any other failure (a stuck run too) is final.
        for repeat in (False, True):
            label = await self.accounts.pick()
            if label is None:
                return AgentResult(ok=False, error=accounts.all_unavailable(runtime))
            run_cmd = _resume(cmd, agent_home, runtime) if repeat else cmd
            result = await self._run_on(label, run_cmd, *args)
            if result.ok or is_stuck(result) or not accounts.is_limit_error(result.text, result.error):
                return result
            await self.accounts.cool(label, result.text or result.error)
        return result

    async def _run_on(
        self, account: str, cmd: list[str], host_workdir: str, prompt: str, agent_home: str | None,
        on_step, handle: RunHandle | None, extra_mounts: dict[str, str] | None, max_tokens: int,
        cache_dir: str | None, shots_dir: str | None, tools_dir: str | None,
    ) -> AgentResult:
        harness_rev = self.projects.current().active().rev  # the revision `cmd` was built from
        # A spend cap is real money only on an API key (a subscription's cost
        # is notional), so only an API-key account gets one.
        budget = self.settings.claude_max_budget_usd
        if budget is not None and accounts.kind(account, self.settings.runtime) == "api-key":
            cmd = [*cmd, "--max-budget-usd", str(budget)]
        if self.settings.run_agent_in_container:
            name = f"archbot-{uuid.uuid4().hex[:12]}"
            docker_cmd = self._container_wrap(cmd, host_workdir, name, agent_home, extra_mounts, account,
                                              cache_dir=cache_dir, shots_dir=shots_dir, tools_dir=tools_dir)
            result = await self._exec(
                docker_cmd, cwd=None, container_name=name, prompt=prompt, on_step=on_step,
                handle=handle, account=account, max_tokens=max_tokens,
            )
        else:
            result = await self._exec(
                cmd, cwd=host_workdir, container_name=None, prompt=prompt, on_step=on_step,
                handle=handle, account=account, max_tokens=max_tokens,
            )
        result.account = account
        result.harness_rev = harness_rev
        result.model = result.model or _flag_value(cmd, "--model")  # what was asked for
        result.prompt = prompt
        result.system_prompt = _flag_value(cmd, "--append-system-prompt")
        result.tools = _flag_value(cmd, "--tools") or _flag_value(cmd, "--allowedTools")
        return result

    @staticmethod
    def _session_from_cmd(cmd: list[str]) -> str | None:
        """The session id this run is known to use — pre-set (`--session-id`) or
        resumed (`--resume`) — so it survives an interrupted/failed run that
        never emitted a `result` event."""
        for flag in ("--session-id", "--resume"):
            if flag in cmd:
                return cmd[cmd.index(flag) + 1]
        return None

    @staticmethod
    def _tools_from_cmd(cmd: list[str]) -> str | None:
        """The tool allow-list this run was built with — `--tools` (readonly
        phases) or `--allowedTools` (write phases). A read-only run with live
        tools carries both (`_live_tools` adds `--allowedTools mcp__archbot`):
        its `--tools` list is the one returned."""
        for flag in ("--tools", "--allowedTools"):
            if flag in cmd:
                return cmd[cmd.index(flag) + 1]
        return None

    async def _exec(
        self, cmd: list[str], cwd: str | None, container_name: str | None, prompt: str,
        on_step=None, handle: RunHandle | None = None, account: str = "a1", max_tokens: int = 0,
    ) -> AgentResult:
        log.info(
            "agent effort=%s tools=%s %s",
            cmd[cmd.index("--effort") + 1],
            self._tools_from_cmd(cmd),
            f"container={container_name}" if container_name else f"cwd={cwd}",
        )
        # The agent never sees GH_TOKEN / Jira / webhook secrets, nor another account's credential.
        env = scrubbed_env(account, self.settings)
        proc = await agent_process.start(cmd, cwd, env)
        known_session = self._session_from_cmd(cmd)
        if handle is not None:
            await agent_process.attach(handle, proc, container_name)
        state = _RunState(StuckDetector(max_tokens))
        stderr_buf = bytearray()
        try:
            stuck, _, _ = await asyncio.wait_for(
                asyncio.gather(
                    agent_process.read_events(
                        proc, container_name,
                        lambda ev: self._on_event(ev, state, account, on_step, handle)),
                    agent_process.read_stderr(proc, stderr_buf),
                    agent_process.write_prompt(proc, prompt),
                ),
                timeout=self.settings.agent_timeout_seconds,
            )
        except TimeoutError:
            log.error("agent timed out after %ss — killing", self.settings.agent_timeout_seconds)
            await agent_process.stop(proc, container_name)
            return AgentResult(ok=False, error="timeout", session_id=known_session)

        await proc.wait()
        rc = proc.returncode or 0
        if stuck:
            return AgentResult(ok=False, error=STUCK + stuck, session_id=known_session,
                               usage=state.detector.usage())
        if handle is not None and handle.steered:
            # Interrupted for steering — not a timeout, not a real failure. The
            # engine resumes this same session with the user's comment(s).
            return AgentResult(ok=False, error="steered", session_id=known_session)
        return await self._parsed_result(cmd, state, stderr_buf, rc, known_session)

    async def _on_event(
        self, ev: dict, state: _RunState, account: str, on_step, handle: RunHandle | None,
    ) -> str | None:
        """Record one stream event and pass it on; returns why the run is stuck, if it is."""
        if ev.get("type") == "result":
            state.result_event = ev
        elif ev.get("type") == "rate_limit_event":
            # The subscription's real utilization: feeds the pool's
            # proactive switch. A malformed event never fails the run.
            try:
                await self.accounts.observe(account, ev.get("rate_limit_info"))
            except Exception:
                log.exception("rate limit event not recorded")
        elif ev.get("type") == "system" and ev.get("subtype") == "init":
            state.init_model = ev.get("model") if isinstance(ev.get("model"), str) else None
        if on_step:
            for step in event_to_steps(ev):
                try:
                    on_step(step)
                except Exception:
                    log.exception("on_step failed")
        if handle is not None:
            await handle.emit(ev)
        if stuck := state.detector.feed(ev):
            # A loop: read_events stops the run on the reason returned.
            log.warning("agent run stuck — killing: %s", stuck)
        return stuck

    async def _parsed_result(
        self, cmd: list[str], state: _RunState, stderr: bytearray, rc: int,
        known_session: str | None,
    ) -> AgentResult:
        """The run's `result` event as its AgentResult, with its session, model and cost share."""
        res = parse_result(json.dumps(state.result_event) if state.result_event else "",
                           stderr.decode(errors="replace"), rc)
        if not res.session_id:
            res.session_id = known_session
        res.model = state.init_model or top_model(state.result_event)
        if res.usage is not None:
            sid = res.session_id or known_session
            await self._seed_baseline(sid, cmd)
            res.usage = self._usage_delta(sid, res.usage)
        return res

    async def _seed_baseline(self, session_id: str | None, cmd: list[str]) -> None:
        """A resumed session this process has not seen yet (a restart since
        its last run): its recorded runs' cost is the baseline, so the
        running total it restates is never billed twice."""
        if (session_id and session_id not in self._usage_baselines and "--resume" in cmd
                and self.session_cost is not None):
            self._usage_baselines[session_id] = await self.session_cost(session_id)

    def _usage_delta(self, session_id: str | None, reported: RunUsage) -> RunUsage:
        """A `--resume` run's `result` event restates the SESSION's running
        cost (the CLI restores it), so the cost of every earlier phase would be
        counted again; its token counts are this call's own (measured with CLI
        2.1.287 and 2.1.303). Keep the last reported cost per session id and
        return only the increase; tokens, duration and turns pass through. A
        session seen for the first time has nothing to subtract. Clamped at 0
        in case a session ever reports a lower total than before (a reset)."""
        if not session_id or reported.cost_usd is None:
            return reported
        baseline = self._usage_baselines.get(session_id)
        self._usage_baselines[session_id] = reported.cost_usd
        if baseline is None:
            return reported
        return reported.model_copy(update={"cost_usd": max(0.0, reported.cost_usd - baseline)})
