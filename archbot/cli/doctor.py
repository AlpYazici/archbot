"""`archbot doctor`: the environment checks, section by section from one table;
nothing live is written."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import typer

from .. import accounts, git_ops, github_auth, runtimes
from ..config import get_settings, unknown_env
from ..harness import read_dir, validate
from ..instance import DEFAULT_INSTANCE_DIR
from ..profile import DEFAULT_PROFILE_DIR
from ..project_scope import INSTANCE
from ..projects import Projects
from ..repos import RepoRegistry
from .common import setup_logging

app = typer.Typer()


def _check(label: str, ok: bool, detail: str = "") -> bool:
    mark = "✅" if ok else "❌"
    line = f"{mark} {label}"
    if detail:
        line += f"  — {detail}"
    typer.echo(line)
    return ok


def _cmd(args: list[str]) -> tuple[bool, str]:
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=15, check=False)
        return out.returncode == 0, (out.stdout or out.stderr).strip().splitlines()[0] if (out.stdout or out.stderr) else ""
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


async def _jira_checks(s, keys: list[str]) -> None:
    """Live Jira checks: auth (/myself) and access to the tracker project
    `keys`. Skipped entirely when base URL/credentials are missing — those
    gaps are already reported by the caller."""
    from ..jira_client import JiraClient, JiraError

    try:
        async with JiraClient(s) as jira:
            try:
                account_id = await jira.me()
            except JiraError as exc:
                _check("Jira auth (GET /myself)", False, str(exc))
                return
            except Exception as exc:  # noqa: BLE001 — never crash doctor on a network hiccup
                _check("Jira auth (GET /myself)", False, f"connection failed: {exc}")
                return
            _check("Jira auth (GET /myself)", True, f"accountId={account_id}")

            if not keys:
                return
            label = f"project access ({', '.join(keys)})"
            try:
                data = (
                    await jira._request(
                        "GET", "/rest/api/3/project/search", params={"keys": ",".join(keys)}
                    )
                ).json()
            except JiraError as exc:
                _check(label, False, str(exc))
                return
            except Exception as exc:  # noqa: BLE001 — never crash doctor on a network hiccup
                _check(label, False, f"connection failed: {exc}")
                return
            found = {p["key"] for p in data.get("values", [])}
            missing = [k for k in keys if k not in found]
            _check(label, not missing, "ok" if not missing else f"no access to: {', '.join(missing)}")
    except Exception as exc:  # noqa: BLE001 — never crash doctor if the client can't be constructed
        _check("Jira auth (GET /myself)", False, f"connection failed: {exc}")


async def _repo_access_checks(repos, cwd: str) -> None:
    """Each registered repo's remote answers with the credentials archbot
    uses (the GitHub App token of its owner) and has its base branch: one
    read-only `git ls-remote` each."""
    for r in repos:
        label = f"repo {r.key}"
        try:
            rc, out, err = await git_ops.run_git(
                ["ls-remote", "--heads", r.remote, r.base_branch], cwd=cwd, check=False,
                timeout=30, owner=github_auth.owner_of(r.remote))
        except Exception as exc:  # noqa: BLE001 — e.g. the App is not installed on the owner
            _check(label, False, f"no access: {exc}"[:200])
            continue
        if rc != 0:
            last = (err or out).strip().splitlines()
            _check(label, False, f"no access: {last[-1] if last else 'git failed'}"[:200])
        else:
            _check(label, bool(out.strip()), f"base `{r.base_branch}` at {out[:7]}" if out.strip()
                   else f"base branch `{r.base_branch}` not found on the remote")


def _env_check(s) -> None:
    """ARCHBOT_* variables no setting reads (`archbot serve` refuses them)."""
    unknown = unknown_env(os.environ)
    _check("ARCHBOT_* variables", not unknown,
           f"unknown: {', '.join(unknown)} — rename or remove them; serve refuses to start"
           if unknown else "every one is a setting or known")


def _runtime_checks(s) -> None:
    """The agent runtime: its executable (host or sandbox image) and model."""
    runtime = s.runtime
    _check(f"agent runtime {runtime.name}", True, f"{runtime.exe} (ARCHBOT_AGENT_RUNTIME)")
    if runtime.name == "claude":
        ok_claude, claude_v = _cmd([s.claude_bin, "--version"])
        _check(
            "claude CLI (host)",
            ok_claude or s.run_agent_in_container,
            claude_v if ok_claude
            else "not used: every run is in the sandbox image" if s.run_agent_in_container
            else "needed for `claude setup-token`; add ~/.local/bin to PATH",
        )
    if runtime.container_only:
        _check(f"{runtime.name} runtime in the sandbox container", s.run_agent_in_container,
               "every run is in the sandbox image" if s.run_agent_in_container
               else "MISSING: it never runs on the host, every run is refused — "
                    "set ARCHBOT_RUN_AGENT_IN_CONTAINER=true")
    if s.run_agent_in_container:
        ok_img, img_v = _cmd(["docker", "run", "--rm", "--network", "none", "--cap-drop", "ALL",
                              "--security-opt", "no-new-privileges", "--read-only",
                              s.docker_image, runtime.exe, "--version"])
        _check(
            f"sandbox image {runtime.exe}",
            ok_img,
            img_v if ok_img else f"build it: docker build -f deploy/Dockerfile.sandbox -t {s.docker_image} .",
        )
    if runtime.model_required:
        _check("agent model", bool(s.agent_model), s.agent_model if s.agent_model
               else f"none: every run is refused unless its role names one — set "
                    f"ARCHBOT_{runtime.name.upper()}_MODEL (or `model` in agents.toml)")


def _github_cli_check(s) -> None:
    """gh: installed (GitHub App) or logged in."""
    if github_auth.enabled():  # gh gets the App's token per call, never a login
        ok_gh, gh_v = _cmd([s.gh_bin, "--version"])
        _check("gh CLI", ok_gh, f"{gh_v} (GitHub App token per call)" if ok_gh else "gh is not installed")
    else:
        ok_gh, _ = _cmd([s.gh_bin, "auth", "status"])
        _check("gh authenticated", ok_gh, "run `gh auth login` if missing")


def _account_checks(s) -> None:
    """The runtime's accounts, and credentials set only for another runtime."""
    runtime = s.runtime
    labels = [f"{label} ({kind})" for label in runtimes.LABELS
              if (kind := accounts.kind(label, runtime))]
    _check(
        f"{runtime.title} accounts",
        bool(labels),
        ", ".join(labels) if labels
        else f"none — set {' or '.join(runtime.credentials.values())} (and _2 / _3)"
             " in the environment",
    )
    # Credentials set for another runtime only: the runtime setting is likely wrong.
    others = [r.name for r in runtimes.RUNTIMES.values() if r.name != runtime.name
              and any(accounts.credential(label, r) for label in runtimes.LABELS)]
    if others and not labels:
        _check("credentials of another runtime", False,
               f"set for {', '.join(others)}, none for {runtime.name}: "
               f"is ARCHBOT_AGENT_RUNTIME={runtime.name} intended?")


def _jira_config_checks(s) -> None:
    """Jira's base URL and the bot's credentials in the environment."""
    _check(
        "Jira base URL",
        bool(s.jira_base_url),
        s.jira_base_url or "set ARCHBOT_JIRA_BASE_URL (e.g. https://<site>.atlassian.net)",
    )
    _check(
        "Jira bot email in env",
        bool(s.jira_bot_email),
        "present" if s.jira_bot_email else "set it in the environment, e.g. sops exec-env <file> '...'  (key: JIRA_BOT_EMAIL)",
    )
    _check(
        "Jira bot API token in env",
        bool(s.jira_bot_api_token),
        "present" if s.jira_bot_api_token else "set it in the environment, e.g. sops exec-env <file> '...'  (key: JIRA_BOT_API_TOKEN)",
    )


def _profile_seed(s) -> Path:
    """The profile directory that seeds a new database."""
    return Path(s.profile_dir or DEFAULT_PROFILE_DIR)


def _tracker_keys(s) -> list[str]:
    """The tracker project keys whose access doctor checks."""
    seed = _profile_seed(s)
    try:  # the database's projects, or the profile that seeds a new one: doctor creates nothing
        return (Projects.open(s).tracker_keys() if Path(s.db_path).is_file()
                else validate(read_dir(seed)).profile.tracker.project_keys)
    except Exception:  # noqa: BLE001 — reported under "factory"
        return []


def _jira_event_checks(s) -> None:
    """How Jira events arrive, then the live auth and project access."""
    keys = _tracker_keys(s)
    jira_polled = s.poll_seconds > 0 and bool(keys)
    _check(
        "Jira webhook secret",
        bool(s.jira_webhook_secret) or jira_polled,
        "present" if s.jira_webhook_secret
        else f"unset — fine: Jira is polled every {s.poll_seconds}s" if jira_polled
        else "MISSING — no Jira events: list [tracker] project_keys in the profile (polling) "
             "or set JIRA_WEBHOOK_SECRET (/webhook)",
    )
    if s.jira_base_url and s.jira_bot_email and s.jira_bot_api_token:
        asyncio.run(_jira_checks(s, keys))
    else:
        _check("Jira auth (GET /myself)", False, "skipped — base URL/credentials missing above")


def _registry_check(s) -> None:
    """The repos registered in the database."""
    if Path(s.db_path).is_file():
        try:
            reg = RepoRegistry.load(s)
            _check("repos", bool(reg.repos),
                   f"{len(reg.repos)} repo(s): {', '.join(r.key for r in reg.repos)}" if reg.repos
                   else "none registered — run `archbot pool-sync` or add them on the dashboard")
        except Exception as exc:  # noqa: BLE001
            _check("repos", False, f"database error: {exc}")
    else:
        _check("repos", False, f"{s.db_path} not found — `archbot pool-sync` creates it and registers the pool")


def _workspace_checks(s) -> None:
    """The workspaces dir, then each repo's remote with archbot's credentials."""
    ws = Path(s.workspaces_root)
    try:
        ws.mkdir(parents=True, exist_ok=True)
        writable = True
    except Exception:  # noqa: BLE001
        writable = False
    _check("workspaces dir writable", writable, str(ws))
    if writable and Path(s.db_path).is_file():
        try:
            asyncio.run(_repo_access_checks(RepoRegistry.load(s).repos, str(ws)))
        except Exception as exc:  # noqa: BLE001 — reported, doctor goes on
            _check("repo access", False, str(exc))


def _docker_check(s) -> None:
    """The Docker daemon, when the agent runs in a container."""
    if s.run_agent_in_container:
        ok_docker, _ = _cmd(["docker", "info"])
        _check("docker daemon (run_agent_in_container)", ok_docker)


def _project_config_checks(s) -> None:
    """Each project's configuration and the instance's."""
    seed = _profile_seed(s)
    instance_seed = Path(s.instance_dir or DEFAULT_INSTANCE_DIR)
    try:
        if Path(s.db_path).is_file():
            p = Projects.open(s)
            inst = p.instance().active()
            configs = [(a.profile, a.policy, f"rev {a.rev} in {s.db_path}")
                       for a in (p.get(k).active() for k in p)]
            instance, iwhere = inst.instance, f"rev {inst.rev}"
        else:
            config = validate(read_dir(seed))
            configs = [(config.profile, config.policy, f"{seed} (seeds the new database)")]
            instance = validate(read_dir(instance_seed), INSTANCE).instance
            iwhere = f"{instance_seed}"
        for prof, policy, where in configs:     # each project
            _check(f"project '{prof.name}'", True, where)
            _check("policy", True, f"max_diff={policy.limits.max_diff_lines} "
                   f"max_files={policy.limits.max_files}")
            _check("analysis format", prof.analysis is not None, prof.analysis.space_key
                   if prof.analysis else "no analysis-format.toml (analysis agents off)")
        _check(f"instance '{instance.name}'", True,
               f"{iwhere}: tz={instance.timezone} "
               f"max_pending_prs={instance.limits.max_pending_agent_prs}")
    except Exception as exc:  # noqa: BLE001
        _check("project configuration", False, str(exc))


def _service_checks(s) -> None:
    """The database dir, the webhook secrets and the egress proxy."""
    db_dir = Path(s.db_path).parent
    _check("database dir writable", db_dir.exists() and os.access(db_dir, os.W_OK), s.db_path)
    _check("GitHub webhook secret", bool(s.github_webhook_secret) or s.poll_seconds > 0,
           "present" if s.github_webhook_secret
           else f"unset — fine: GitHub is polled every {s.poll_seconds}s" if s.poll_seconds > 0
           else "unset and polling off: no GitHub events (reviewer, shepherd, metrics need them)")
    _check("deploy webhook secret", bool(s.deploy_webhook_secret),
           "present" if s.deploy_webhook_secret else "unset: /webhook/deploy answers 503 (optional)")
    if s.sandbox_egress_proxy:
        ok_px, n = _cmd(["docker", "network", "inspect", "-f", "{{len .Containers}}",
                         s.agent_container_network])
        _check("egress proxy on the sandbox network", ok_px and n.strip() not in ("", "0"),
               f"{s.sandbox_egress_proxy} on {s.agent_container_network}")


def _safety_checks(s) -> None:
    """The safety settings: dry_run, api_open, human assignment, base branch."""
    _check(f"dry_run = {s.dry_run}", True, "no live writes" if s.dry_run else "LIVE writes enabled")
    _check(f"api_open = {s.api_open}", not s.api_open,
           f"/api needs no sign-in: whoever reaches {s.host}:{s.port} controls the bot"
           if s.api_open else "/api needs the token (or a loopback bind)")
    _check(
        f"allow_human_assignment = {s.allow_human_assignment}",
        not s.allow_human_assignment,
        "bot will never assign humans" if not s.allow_human_assignment else "DANGER: humans can be assigned",
    )
    _check(f"base branch = {s.base_branch}", True, f"protected: {', '.join(s.protected_branches)}")


# doctor's output: each section's title, then its checks in order.
_SECTIONS = (
    ("== archbot doctor ==\n", (_env_check, _runtime_checks, _github_cli_check,
                                _account_checks)),
    ("\n== Jira ==", (_jira_config_checks, _jira_event_checks, _registry_check,
                      _workspace_checks, _docker_check)),
    ("\n== factory ==", (_project_config_checks, _service_checks)),
    ("\n== safety ==", (_safety_checks,)),
)


@app.command()
def doctor(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """Check the environment without touching any live service."""
    setup_logging(verbose)
    s = get_settings()
    for title, checks in _SECTIONS:
        typer.echo(title)
        for check in checks:
            check(s)
