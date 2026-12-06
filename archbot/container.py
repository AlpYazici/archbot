"""The sandbox boundary of every subprocess that runs an agent or repository code.

Agent runs, verify commands and the deploy smoke take their environment from
here (`scrubbed_env`: the allow-list plus exactly one credential, the chosen
account's under its runtime's variable, `agent_credential`; none without an
account) and, in a container, their `docker run` argv (`container_run_argv`:
the hardening flags, the caps and the mounts at the mount points below; a
credential goes by name only). `docker_kill` and `kill_group` stop such a
process. Two installation-level docker queries live here too: the sandboxes
an owner left running (`kill_orphan_sandboxes`) and the subnets of the
sandbox network (`sandbox_subnets`). Nothing here depends on the prompts, the
harness or the runner.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import signal
from pathlib import Path

from . import accounts, redact, runtimes
from .config import Settings
from .job_worktrees import job_cache_dir

log = logging.getLogger(__name__)

# Where the rendered knowledge folder (knowledge.py) appears in a container.
KNOWLEDGE_MOUNT = "/knowledge"
# Where the Assistant's private folder (assistant.py, `assistant_dir`)
# appears in its container — mounted for no other role.
FACTORY_MOUNT = "/factory"
# Where the screenshotter's job-private shots dir (engine.shots_dir)
# appears in its container, writable — mounted for no other run.
SHOTS_MOUNT = "/shots"
# Where the Assistant's per-run tools socket directory (assistant_tools.py)
# appears in its container, read-only — mounted for no other run.
TOOLS_MOUNT = "/run/archbot-tools"
# The label of every sandbox container, its value the owner (settings.sandbox_owner).
SANDBOX_LABEL = "archbot.sandbox"

# Only these env vars are exposed to the agent subprocess (and, in docker mode,
# the docker client). This scrubs GH_TOKEN / JIRA_BOT_API_TOKEN / JIRA_WEBHOOK_SECRET /
# ANTHROPIC_API_KEY / cf_* / SOPS_* so a prompt-injected agent can't read them
# from its environment. (Security review H1/M2.)
_ENV_ALLOW = {
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "TERM", "TMPDIR", "SHELL",
    "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT",
}


def agent_credential(account: str, runtime: runtimes.Runtime) -> tuple[str, str] | None:
    """(variable, secret): the account's credential under the variable the
    runtime's executable reads for its kind, or None. The one source of what
    `scrubbed_env` sets and the runner's `_container_wrap` passes by name."""
    cred = accounts.credential(account, runtime)
    return (runtime.credentials[cred[0]], cred[1]) if cred else None


def scrubbed_env(account: str | None, settings: Settings | None = None) -> dict:
    """The subprocess env: the allow-list plus exactly ONE credential — the
    chosen account's, under the variable the runtime's executable reads for
    its kind (claude: CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY; openai:
    OPENAI_API_KEY) — and the runtime's non-secret variables
    (`Settings.runtime_env`). No other credential-named variable passes: not
    the pool's other tokens or keys, not the other kind. `settings`: the
    installation's, required with an account (its runtime names the
    credential). `account=None`: no credential at all (verify and smoke
    commands run repository code, which never needs one)."""
    if account and settings is None:
        raise TypeError("an account's environment needs the installation's settings")
    env = {
        k: v for k, v in os.environ.items()
        if (k in _ENV_ALLOW or k.startswith("LC_") or (account and k.startswith("CLAUDE_")))
        and not redact.SECRET_ENV.search(k)
    }
    if account and (cred := agent_credential(account, settings.runtime)):
        env[cred[0]] = cred[1]
    if account:
        env.update(settings.runtime_env)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


# The fixed -e flags of every sandbox container, after the run's own.
_SANDBOX_ENV = (
    "-e", "npm_config_cache=/sandbox-cache/npm",
    "-e", "YARN_CACHE_FOLDER=/sandbox-cache/yarn",
    "-e", "PIP_CACHE_DIR=/sandbox-cache/pip",
    "-e", "UV_CACHE_DIR=/sandbox-cache/uv",
    "-e", "UV_PYTHON_INSTALL_DIR=/sandbox-cache/uv/python",
    # A --rm container has no state to persist an update into, so a
    # background auto-update attempt on every single job is both wasted
    # work and a source of version drift — the image pins one version.
    "-e", "DISABLE_AUTOUPDATER=1",
    "-e", "DISABLE_TELEMETRY=1",
    # No traffic beyond the API calls themselves (updater, telemetry,
    # error reporting, feature flags): the egress allow-list stays short.
    "-e", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1",
    # verify runs python in the checkout: no stray __pycache__ in the diff.
    "-e", "PYTHONDONTWRITEBYTECODE=1",
    "-e", "DISABLE_ERROR_REPORTING=1",
)


def container_run_argv(
    settings: Settings,
    inner: list[str],
    host_workdir: str,
    name: str,
    agent_home: str | None = None,
    env_passthrough: tuple[str, ...] = (),
    extra_mounts: dict[str, str] | None = None,
    knowledge_dir: str | None = None,
    factory_dir: str | None = None,
    shared_cache: bool = False,
    cache_dir: str | None = None,
    shots_dir: str | None = None,
    tools_dir: str | None = None,
) -> list[str]:
    """`docker run` argv with the standard sandbox mounts and env: the worktree
    at /workspace (rw, also the workdir), the package-manager cache at
    /sandbox-cache (wired via the managers' env vars), and optionally a
    per-job agent state dir at /root/.claude (session files for that job,
    never shared with another job), the knowledge folder at /knowledge and the
    Assistant's factory folder at /factory (both read-only), the
    screenshotter's shots dir at /shots (rw) and the Assistant's tools
    socket directory at /run/archbot-tools (read-only; connecting needs no
    write).
    The cache is the worktree's own (`job_worktrees.job_cache_dir`), or
    `cache_dir` — a scratch snapshot of a job's code runs on that job's
    worktree cache — unless
    `shared_cache` — the baseline verify on the base commit only: what an
    agent or its code writes into a cache never reaches another job. No
    read-only view of the shared cache either: npm fails on any miss, uv
    cannot open one, pip and yarn ignore or refuse an unwritable one.
    Every container runs without capabilities or privilege gain, under an
    init, with its own IPC namespace, the `sandbox_pids_limit` /
    `sandbox_memory` / `sandbox_cpus` caps and (`sandbox_read_only`) a
    read-only root with a tmpfs /tmp, also HOME.
    Env vars in `env_passthrough` are passed by NAME only (`-e VAR`, no value)
    so they never appear in argv / `ps`. Shared by the runner's `_container_wrap`
    and verifier.run_verify."""
    mounts = _folder_mounts(host_workdir, extra_mounts, knowledge_dir, factory_dir, shots_dir,
                            tools_dir)
    env_flags: list[str] = []
    if agent_home:
        mounts += ["-v", f"{agent_home}:/root/.claude:rw"]
        # Explicit rather than relying on the image's $HOME default, so the
        # mount above is unambiguously where session/config state lands.
        env_flags += ["-e", "CLAUDE_CONFIG_DIR=/root/.claude"]
    mounts += _cache_mount(settings, host_workdir, shared_cache, cache_dir)
    env_flags += _env_flags(settings, env_passthrough)
    return [
        "docker", "run", "--rm",
        # -i: keep stdin open and piped into the container. Without it `docker
        # run` does not attach stdin at all, and the prompt (now delivered on
        # stdin instead of argv) would never reach the agent inside.
        "-i", "--name", name,
        "--label", f"{SANDBOX_LABEL}={settings.sandbox_owner}",
        "--network", settings.agent_container_network,
        *_limits(settings),
        *mounts,
        "-w", "/workspace",
        *env_flags,
        *_SANDBOX_ENV,
        settings.docker_image,
        *inner,
    ]


def _folder_mounts(
    host_workdir: str, extra_mounts: dict[str, str] | None, knowledge_dir: str | None,
    factory_dir: str | None, shots_dir: str | None, tools_dir: str | None,
) -> list[str]:
    """The -v flags of the worktree and of the folders the run is given, in their fixed order."""
    mounts = ["-v", f"{host_workdir}:/workspace:rw"]
    # Related repositories for the technical analyst: read-only snapshots.
    for key, host in (extra_mounts or {}).items():
        mounts += ["-v", f"{host}:/repos/{key}:ro"]
    if knowledge_dir:
        mounts += ["-v", f"{knowledge_dir}:{KNOWLEDGE_MOUNT}:ro"]
    if factory_dir:
        mounts += ["-v", f"{factory_dir}:{FACTORY_MOUNT}:ro"]
    if shots_dir:
        mounts += ["-v", f"{shots_dir}:{SHOTS_MOUNT}:rw"]
    if tools_dir:
        mounts += ["-v", f"{tools_dir}:{TOOLS_MOUNT}:ro"]
    return mounts


def _cache_mount(
    settings: Settings, host_workdir: str, shared_cache: bool, cache_dir: str | None,
) -> list[str]:
    """The -v flag of the run's package cache, which it creates if missing."""
    cache = Path(settings.sandbox_cache_dir if shared_cache
                 else cache_dir or job_cache_dir(host_workdir))
    cache.mkdir(parents=True, exist_ok=True)
    return ["-v", f"{cache}:/sandbox-cache:rw"]


def _env_flags(settings: Settings, env_passthrough: tuple[str, ...]) -> list[str]:
    """The variables passed by name, the sandbox user, HOME and the egress proxy."""
    env_flags: list[str] = []
    for var in env_passthrough:
        env_flags += ["-e", var]
    if settings.sandbox_user:
        env_flags += ["--user", settings.sandbox_user]
    if settings.sandbox_user or settings.sandbox_read_only:
        # HOME must be writable for the tools (a service uid has none in the
        # image, a read-only root none at all); caches are mounted.
        env_flags += ["-e", "HOME=/tmp"]
    if settings.sandbox_egress_proxy:
        proxy = settings.sandbox_egress_proxy
        env_flags += ["-e", f"HTTPS_PROXY={proxy}", "-e", f"HTTP_PROXY={proxy}",
                      "-e", f"https_proxy={proxy}", "-e", f"http_proxy={proxy}",
                      "-e", "NO_PROXY=localhost,127.0.0.1"]
    return env_flags


def _limits(settings: Settings) -> list[str]:
    """The hardening flags and the resource caps of every sandbox container."""
    # No capabilities, no privilege gain through setuid, an init as PID 1
    # (reaps zombies, forwards the interrupt signal), a private IPC namespace,
    # and the resource caps.
    limits = ["--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--init", "--ipc", "private"]
    if settings.sandbox_pids_limit:
        limits += ["--pids-limit", str(settings.sandbox_pids_limit)]
    if settings.sandbox_memory:
        limits += ["--memory", settings.sandbox_memory, "--memory-swap", settings.sandbox_memory]
    if settings.sandbox_cpus:
        limits += ["--cpus", f"{settings.sandbox_cpus:g}"]
    if settings.sandbox_read_only:
        # Nothing outside the mounts can be changed or persist; /tmp stays
        # exec (venv scripts, uv's interpreters).
        size = f",size={settings.sandbox_tmp_size}" if settings.sandbox_tmp_size else ""
        limits += ["--read-only", "--tmpfs", f"/tmp:rw,exec,nosuid,nodev{size}"]
    return limits


async def kill_orphan_sandboxes(owner: str) -> int:
    """Kill the sandbox containers `owner` left running (`SANDBOX_LABEL`):
    a restart ends the runs, never their sibling containers. Returns how
    many; 0 without docker."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker", "ps", "-q", "--filter", f"label={SANDBOX_LABEL}={owner}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    except (TimeoutError, OSError):
        return 0
    ids = out.decode().split()
    if ids:
        log.warning("killing %d sandbox container(s) %s left running", len(ids), owner)
        proc = await asyncio.create_subprocess_exec(
            "docker", "kill", *ids, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(proc.wait(), timeout=60)
    return len(ids)


async def sandbox_subnets(network: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """The subnets of the docker network the sandboxes run on: a request
    from there is an agent's ([] without docker or the network)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker", "network", "inspect", network, "--format",
            "{{range .IPAM.Config}}{{.Subnet}} {{end}}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    except (TimeoutError, OSError):
        return []
    nets = []
    for cidr in out.decode().split():
        try:
            nets.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            continue
    return nets


async def docker_kill(name: str, sig: str = "KILL") -> None:
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker", "kill", "--signal", sig, name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=15)
    except Exception:  # noqa: BLE001
        log.warning("docker kill %s failed", name)


async def kill_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()
    try:
        await asyncio.wait_for(proc.wait(), timeout=10)
    except (TimeoutError, ProcessLookupError):
        pass
