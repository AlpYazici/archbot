"""The command of an agent run: `AgentCommand`, the lowest class of the
runner's chain (agent_execution.AgentExecution on it, agent_runner.AgentRunner
on that; one object, the same `self`), holds the runner's construction
(settings, the projects registry, the account pool) and builds the argv of the
runtime's executable.

`build_command` sets the flags (permission mode, tools, effort, turn cap,
session, model) and appends the knowledge folder's note and a work role's
harness rules and skills to the system prompt; a role's model, effort,
knowledge mode and turn cap are read from the active harness revision's
`agents.toml`. `_live_tools` adds the run's live tools as an MCP server,
`_with_repo_guidance` the repository's guidance, and `_container_wrap` wraps
the argv in the sandbox container's `docker run` (the sandbox boundary itself
is container.py).

Uses the `claude` CLI in print mode (`-p --output-format stream-json`), NOT
the Agent SDK — the SDK cannot authenticate with a consumer subscription. On
the openai runtime (runtimes.py) the same argv runs `archbot-agent`
(agent_cli.py) instead.
"""

from __future__ import annotations

import json
import sys
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

from . import git_ops, project_scope, tools_relay
from .accounts import AccountPool
from .config import Settings
from .container import (
    FACTORY_MOUNT,
    KNOWLEDGE_MOUNT,
    TOOLS_MOUNT,
    agent_credential,
    container_run_argv,
)
from .project_scope import INSTANCE
from .projects import Projects
from .system_prompts import knowledge_index, knowledge_line

# The roles that work on a job's repository: their rules and skills from the
# harness go into their system prompt (`_harness_text`), at most this long.
_HARNESS_ROLES = frozenset(("planner", "technical_analyst", "tester", "implementer", "reviewer",
                            "screenshotter"))
_HARNESS_CHARS = 20_000
# The repository guidance inlined into a run's system prompt (`_with_repo_guidance`).
_REPO_GUIDANCE_CHARS = 12_000


def _session_flags(resume_session: str | None) -> list[str]:
    """The flags of the run's session: the one to resume, else a new one's id."""
    # Resume the issue's session so this run has the full prior context.
    if resume_session:
        return ["--resume", resume_session]
    # Pre-set the id of the NEW session: an interrupted run emits no
    # `result` event, so without this the session id would be lost and
    # steering could not resume it.
    return ["--session-id", str(uuid.uuid4())]


class AgentCommand:
    """The runner's construction and the command of a run."""

    def __init__(self, settings: Settings, projects: Projects | None = None):
        self.settings = settings
        self.projects = projects or Projects.open(settings)
        # Last cumulative usage/cost reported per agent session id, so a
        # later `--resume` of the same session can be turned into an
        # incremental delta (see `_usage_delta`). Lives on this instance
        # (shared by the engine across all jobs) — not persisted, so a
        # process restart re-bases a resumed session at its next call.
        self._usage_baselines: dict[str, float] = {}   # session id -> its last reported cost
        # A session's recorded cost so far (the engine's event store): the
        # baseline of its first --resume after a restart (`_seed_baseline`).
        self.session_cost: Callable[[str], Awaitable[float]] | None = None
        # The runtime's credentials a run may use, one at a time (accounts.py).
        # The engine replaces this with its persisted pool.
        self.accounts = AccountPool(lambda: self.projects.instance_config, settings.runtime)

    def build_command(
        self,
        system_prompt: str,
        allowed_tools: str,
        effort: str,
        add_dir: str,
        permission_mode: str,
        disallowed_tools: str | None = None,
        resume_session: str | None = None,
        max_turns: int | None = None,
        readonly: bool = False,
        model: str | None = None,
        knowledge: bool = True,
        role: str | None = None,
    ) -> list[str]:
        # The knowledge folder, once rendered, is readable by every agent
        # (unless `knowledge=False` or the role's `knowledge` is "off"): one
        # extra --add-dir and, per the role's mode, one pointer line or the
        # index itself in the system prompt. In a container `_container_wrap`
        # mounts it read-only.
        note, seen = self._knowledge_note(role, knowledge)
        system_prompt += note + self._harness_text(role)
        # No positional prompt here: the prompt text is written to the
        # process's stdin by _exec (argv has a size limit a large diff/review
        # prompt can hit; stdin does not), so `-p` stands alone as the "print
        # and exit" flag.
        cmd = [
            self.settings.claude_bin,
            "-p",
            "--output-format", "stream-json", "--verbose",  # stream events for live steps
            "--permission-mode", permission_mode,
            # Nobody answers a permission prompt in headless mode — anything
            # that would prompt is denied outright instead of hanging/falling
            # back to a default. Defense in depth alongside the tool allow-list.
            "--permission-prompts", "none",
            "--effort", effort,
            # Read-only phases pass `readonly=True`: `--tools` removes every
            # other tool from the built-in set entirely, so the invariant
            # holds even if a future default ever stopped denying by itself —
            # unlike `--allowedTools`, which only governs the permission
            # prompt and still leaves the tool "in context". Write phases keep
            # `--allowedTools` (needed for the `Bash(git *)`-style scoped
            # patterns `--tools` cannot express).
            ("--tools" if readonly else "--allowedTools"), allowed_tools,
            "--append-system-prompt", system_prompt,
            "--add-dir", add_dir,
            # Always render the system prompt fresh: the default (on, as of
            # 2.1.257+) snapshots it on a session's first request and replays
            # that snapshot verbatim on every later request/resume, so a
            # later phase's different `--append-system-prompt` would
            # otherwise be silently ignored.
            "--system-prompt-snapshot", "off",
            # Never load the target repo's own .claude/settings.json or
            # .mcp.json — only the user's own config, and no MCP servers
            # beyond what we explicitly pass (none).
            "--setting-sources", "user",
            "--strict-mcp-config",
        ]
        if seen:
            cmd += ["--add-dir", seen]
        cmd += _session_flags(resume_session)
        if disallowed_tools:
            cmd += ["--disallowedTools", disallowed_tools]
        cmd += self._turn_flags(role, max_turns)
        # The role's model (or a person's pick), else the runtime's default
        # setting; a runtime without a default of its own is refused in _run
        # when neither is set.
        model = model or self.settings.agent_model
        if model:
            cmd += ["--model", model]
        return cmd

    def _knowledge_note(self, role: str | None, knowledge: bool) -> tuple[str, str | None]:
        """The system prompt's knowledge note and the folder the agent sees, or ("", None)."""
        mode = self._knowledge_mode(role)
        kdir = self._knowledge_dir() if knowledge and mode != "off" else None
        if kdir:
            seen = KNOWLEDGE_MOUNT if self.settings.run_agent_in_container else kdir
            note = (knowledge_index(seen, self._knowledge_index())
                    if mode == "index" else knowledge_line(seen))
            return f"\n\n{note}", seen
        return "", None

    def _turn_flags(self, role: str | None, max_turns: int | None) -> list[str]:
        """The run's `--max-turns` flag, or none without a cap."""
        # The role's turn cap (agents.toml `max_turns`, else its default); a
        # phase's own `max_turns` (fix turns, asks) only ever tightens it.
        role_turns = self.projects.current().active().agent(role).turns(role) if role else None
        if turns := min(filter(None, (max_turns, role_turns)), default=None):
            return ["--max-turns", str(turns)]
        return []

    def _harness_text(self, role: str | None) -> str:
        """A work role's rules and skills (`agents.toml`, active revision) as
        system-prompt text: the CLI runs with `--setting-sources user`, so it
        loads no `.claude/rules` and finds no project skill in the worktree,
        and the read-only roles have no Skill tool. Empty for any other run."""
        if role not in _HARNESS_ROLES:
            return ""
        harness = self.projects.current().active()
        agent, parts = harness.agent(role), []
        for kind, title in (("rules", "Project rules — follow them"),
                            ("skills", "Skills — procedures for your task")):
            texts = [f"### {name.removesuffix('.md')}\n{harness.files[path].strip()}"
                     for name, paths in harness.entries(kind).items() if agent.sees(kind, name)
                     for path in paths if path.endswith(".md") and path.count("/") <= 2]
            if texts:
                parts.append(f"## {title}\n\n" + "\n\n".join(texts))
        text = "\n\n".join(parts)
        if len(text) > _HARNESS_CHARS:
            text = text[:_HARNESS_CHARS] + "\n… (cut)"
        return f"\n\n{text}" if text else ""

    def _live_tools(self, cmd: list[str], tools: str | None) -> tuple[list[str], str | None]:
        """`cmd` with the run's live `archbot` tools (assistant_tools.ToolServer
        on the host socket `tools`) as its MCP server — the relay, allowed as
        `mcp__archbot` — and the socket's directory for the container mount;
        `cmd` unchanged without a socket."""
        if not tools:
            return cmd, None
        # On the host the relay runs by its file in isolated mode: the
        # CLI starts it in the worktree, whose files must never be imported.
        relay = (["archbot-tools", f"{TOOLS_MOUNT}/{Path(tools).name}"]
                 if self.settings.run_agent_in_container
                 else [sys.executable, "-I", str(Path(tools_relay.__file__).resolve()), tools])
        server = {"type": "stdio", "command": relay[0], "args": relay[1:]}
        return ([*cmd, "--mcp-config", json.dumps({"mcpServers": {"archbot": server}}),
                 "--allowedTools", "mcp__archbot"], str(Path(tools).parent))

    def _model(self, role: str, override: str | None = None) -> str | None:
        """The role's model from the harness (`[agents.<role>]`), unless the
        engine escalated or a person picked one (override); None = the
        global default."""
        return override or self.projects.current().active().agent(role).model

    def _effort(self, role: str, fallback: str) -> str:
        return self.projects.current().active().agent(role).effort or fallback

    def _add_dir(self, host_workdir: str) -> str:
        """Path the agent sees for the workspace: /workspace in a container."""
        return "/workspace" if self.settings.run_agent_in_container else host_workdir

    def _knowledge_mode(self, role: str | None) -> str:
        """The role's `knowledge` mode from the harness: index | pointer | off."""
        return self.projects.current().active().agent(role).knowledge if role else "pointer"

    def _knowledge_root(self) -> Path:
        """The knowledge folder a run reads: its project's
        (`knowledge_dir/<project>`, knowledge.render_all); the root with
        every project's for the installation's own runs (the instance's
        scope: the Assistant, the Slack role)."""
        root = Path(self.settings.knowledge_dir)
        if project_scope.scoped() == INSTANCE:
            return root
        return root / self.projects.project().project

    def _knowledge_index(self) -> str:
        """INDEX.md as rendered now (re-rendered while the server runs: read
        at every run, never cached)."""
        return (self._knowledge_root() / "INDEX.md").read_text()

    def _knowledge_dir(self) -> str | None:
        """Host path of the knowledge folder once a sync rendered it, else None."""
        d = self._knowledge_root()
        return str(d.resolve()) if (d / "INDEX.md").is_file() else None

    def _factory_dir(self) -> str:
        """Host path of the Assistant's factory folder."""
        return str(Path(self.settings.assistant_dir).resolve())

    def _container_wrap(
        self, agent_cmd: list[str], host_workdir: str, name: str, agent_home: str | None = None,
        extra_mounts: dict[str, str] | None = None, account: str = "a1",
        cache_dir: str | None = None, shots_dir: str | None = None, tools_dir: str | None = None,
    ) -> list[str]:
        """Wrap the agent argv in a `docker run` of the runtime's executable
        that mounts only the worktree. git/gh and the host filesystem are
        unreachable from inside.

        The account's credential (`agent_credential`: claude
        `-e CLAUDE_CODE_OAUTH_TOKEN` or `-e ANTHROPIC_API_KEY`, openai
        `-e OPENAI_API_KEY`) and the runtime's variables (`runtime_env`) are
        passed to the container by NAME only, so no value appears in the
        process argv / `ps` output — docker forwards them from the scrubbed
        env `_exec` gives the docker client. (Secret-leak hardening.)

        A per-issue agent_home is mounted at /root/.claude so the session
        transcript persists across container runs (session continuity).

        Mount/env layout (worktree, /sandbox-cache dep cache — `cache_dir`, a
        scratch snapshot's job's, else the worktree's own —, package-manager
        env vars, the screenshotter's `shots_dir`) is the shared
        `container_run_argv`, reused by the verifier."""
        runtime = self.settings.runtime
        cred = agent_credential(account, runtime)
        if not cred:
            names = " or ".join(runtime.label_vars(kind)[account] for kind in runtime.credentials)
            raise RuntimeError(
                f"run_agent_in_container needs a credential for account {account}: "
                f"{names}, set it in the environment."
            )
        inner = [runtime.exe, *agent_cmd[1:]]  # use the image's executable, not a host path
        # The knowledge and factory folders are mounted exactly when the
        # command grants them (`--add-dir` on the mount point).
        knowledge = self._knowledge_dir() if KNOWLEDGE_MOUNT in agent_cmd else None
        factory = self._factory_dir() if FACTORY_MOUNT in agent_cmd else None
        return container_run_argv(
            self.settings, inner, host_workdir, name, agent_home,
            env_passthrough=(cred[0], *self.settings.runtime_env), extra_mounts=extra_mounts,
            knowledge_dir=knowledge, factory_dir=factory, cache_dir=cache_dir, shots_dir=shots_dir,
            tools_dir=tools_dir,
        )

    async def _with_repo_guidance(self, cmd: list[str], host_workdir: str, ref: str) -> list[str]:
        """`cmd` with the repository's guidance in its system prompt. The CLI,
        run with `--setting-sources user`, loads no CLAUDE.md from the
        worktree (verified on 2.1.304): the installation's guidance for the
        repo (`repos/<key>.md` of the active harness revision), else the CLAUDE.md the repo
        tracks — read from its pool clone at `ref` (`origin/HEAD`; a review
        of a person's PR: the PR's base, `origin/<base>`), never the
        worktree's copy an agent or the PR can edit — is inlined."""
        if "--append-system-prompt" not in cmd:
            return cmd
        try:
            key = Path(host_workdir).resolve().relative_to(
                Path(self.settings.workspaces_root).resolve()).parts[0]
        except (ValueError, IndexError):
            return cmd
        text = self.projects.current().active().repo_guidance(key)
        what = "archbot's guidance for the repo"
        if text is None:
            clone = git_ops.worktree_clone(host_workdir)
            rc, text, _ = (await git_ops.run_git(["show", f"{ref}:CLAUDE.md"], cwd=clone, check=False)
                           if clone else (1, "", ""))
            what = "its CLAUDE.md"
            if rc != 0 or not text.strip():
                return cmd
        note = f"\n\n## This repository's conventions ({key}: {what})\n\n{text[:_REPO_GUIDANCE_CHARS]}"
        i = cmd.index("--append-system-prompt") + 1
        return [*cmd[:i], cmd[i] + note, *cmd[i + 1:]]
