"""Configuration.

Secrets are injected into the environment at runtime (for example with
`sops exec-env <file> '<cmd>'`); this module never reads
plaintext secret files. The bot's Jira credentials are kept in the secrets under
`JIRA_BOT_EMAIL` / `JIRA_BOT_API_TOKEN` / `JIRA_WEBHOOK_SECRET`.

Safety defaults are intentionally conservative:
  - dry_run = True           -> no live Jira/GitHub writes until explicitly enabled
  - allow_human_assignment=F -> the bot may NEVER set an issue's human assignee
  - protected_branches       -> branches the bot may never commit to or push onto

Settings holds only what the environment sets and what follows from it; the
configuration held in the database (the projects' profile, policy and
harness, the instance's file set) is read through projects.Projects.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import agent_cli, runtimes


class RepoConfig(BaseModel):
    """Mapping for one target repository the bot may work on."""

    key: str          # unique across the installation
    remote: str  # e.g. git@github.com:<org>/foo.git
    # Absolute path to a local clone used as the source for worktrees.
    local_path: str
    base_branch: str = "test"
    # Default branch to open PRs against (usually same as base_branch).
    pr_base: str | None = None
    # Free-text team labels shown on the dashboard.
    teams: list[str] = Field(default_factory=list)
    # Verification commands the ORCHESTRATOR runs in the worktree root after
    # implement/revise (e.g. ["npm run lint", "npm test"]). Exit codes decide
    # pass/fail — never the agent's claim. Empty ⇒ the verify stage is skipped.
    verify: list[str] = Field(default_factory=list)
    # Deploy verification: commands run on the HOST after a successful deploy
    # notification (they reach the deployed environment), with DEPLOY_URL /
    # DEPLOY_ENV / DEPLOY_SHA set — e.g. `curl -fsS "$DEPLOY_URL/health"`.
    smoke: list[str] = Field(default_factory=list)
    # The mandatory factory review of every non-bot PR on this repo (off until
    # turned on, e.g. on the dashboard's repo list).
    review: bool = False
    # Repositories this one interacts with (APIs, shared data, events): the
    # technical analyst gets them read-only next to this one.
    related: list[str] = Field(default_factory=list)
    # The project the repo belongs to (projects.py); "" = not assigned yet
    # (repos.RepoRegistry.adopt).
    project: str = ""

    @property
    def effective_pr_base(self) -> str:
        return self.pr_base or self.base_branch


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ARCHBOT_",
        env_file=None,
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,  # allow constructing by field name alongside env aliases
    )

    # --- Jira ---
    # Separate Atlassian account for the bot; its accountId is resolved at
    # runtime (GET /rest/api/3/myself), never configured statically.
    jira_bot_email: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ARCHBOT_JIRA_BOT_EMAIL", "JIRA_BOT_EMAIL"),
    )
    jira_bot_api_token: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ARCHBOT_JIRA_BOT_API_TOKEN", "JIRA_BOT_API_TOKEN"),
    )
    jira_webhook_secret: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ARCHBOT_JIRA_WEBHOOK_SECRET", "JIRA_WEBHOOK_SECRET"),
    )
    jira_base_url: str = ""  # e.g. https://<site>.atlassian.net

    # --- Agent runtime (runtimes.py) ---
    # The executable every agent runs on, one per installation: "claude" (the
    # claude CLI) or "openai" (archbot-agent on an OpenAI-compatible
    # chat-completions API, container only). An unknown name fails when the
    # settings load.
    agent_runtime: str = "claude"
    # The openai runtime's API base URL (/chat/completions is appended) and
    # the model of a run whose role names none (archbot-agent has no default
    # of its own). Not secrets: the agent gets them as OPENAI_BASE_URL /
    # OPENAI_MODEL (`runtime_env`; an empty URL is left out: the agent's
    # default, which is also this one's).
    openai_base_url: str = agent_cli.DEFAULT_BASE_URL
    openai_model: str | None = None

    @property
    def runtime(self) -> runtimes.Runtime:
        return runtimes.get(self.agent_runtime)

    @property
    def agent_model(self) -> str | None:
        """The model of a run whose role names none: openai_model on the
        openai runtime, else claude_model (None: the claude CLI's default)."""
        return self.openai_model if self.agent_runtime == "openai" else self.claude_model

    @property
    def runtime_env(self) -> dict[str, str]:
        """The active runtime's non-secret variables (`Runtime.env`) with
        their values from these settings, unset ones left out: an agent
        process gets them, its container by name."""
        values = {"OPENAI_BASE_URL": self.openai_base_url, "OPENAI_MODEL": self.openai_model}
        return {var: values[var] for var in self.runtime.env if values[var]}

    # --- Agent runs (claude_* settings apply to the claude runtime only) ---
    claude_bin: str = "claude"
    # "adaptive" lets the runner pick effort per task; can be overridden to a
    # fixed value. See agent_runner.py for the mapping.
    agent_effort: str = "adaptive"
    claude_model: str | None = None  # None -> claude default (Auto); the claude runtime only
    agent_permission_mode: str = "dontAsk"
    # Comma list passed to the agent as `--allowedTools`. Kept tight for safety.
    agent_allowed_tools: str = "Read,Edit,Write,Glob,Grep,Bash"
    # Denied even when Bash is allowed: the agent must never touch version
    # control — the orchestrator owns all git/gh. Enforced at the tool layer via
    # `--disallowedTools`, not just the system prompt.
    agent_disallowed_tools: str = "Bash(git *),Bash(gh *),Bash(git),Bash(gh)"
    agent_timeout_seconds: int = 1800
    # Persist one agent session + one worktree per ISSUE, so comments/phases on
    # the same issue continue in the same context (auto-compacting as it grows).
    # A different issue gets a fresh session + worktree.
    persist_issue_context: bool = True
    agent_home_root: str = str(Path.home() / ".archbot" / "agent-home")
    # Hard per-invocation spend cap passed as `--max-budget-usd` to every
    # `claude` call on an API-key account (accounts.py; a subscription's cost
    # is notional, so an OAuth account gets none); the CLI stops the run and reports
    # subtype="error_max_budget_usd" past it. It caps one `claude` call, not
    # the sum across a job's several phases/fix turns — there is no job-wide
    # cap. None -> no cap.
    claude_max_budget_usd: float | None = None

    # --- Git / branching ---
    base_branch: str = "test"  # global default; a RepoConfig may override
    # The bot may NEVER commit to or push directly onto these.
    protected_branches: tuple[str, ...] = ("main", "master", "production", "test", "staging")
    branch_prefix: str = "arch-bot/"
    git_author_name: str = "archbot"
    git_author_email: str = "archbot@example.com"

    # --- Slack (slack.py, slack_socket.py) ---
    # Web API (xoxb-) and Socket Mode app-level token (xapp-, connections:write).
    # Slack is on with both tokens (recording, answers, notes); alerts also
    # need the project's `[slack] channel`, the digest the instance's `digest_channel`.
    slack_bot_token: str | None = Field(
        default=None, validation_alias=AliasChoices("ARCHBOT_SLACK_BOT_TOKEN", "SLACK_BOT_TOKEN"))
    slack_app_token: str | None = Field(
        default=None, validation_alias=AliasChoices("ARCHBOT_SLACK_APP_TOKEN", "SLACK_APP_TOKEN"))

    # --- Deploy notifications (/webhook/deploy) ---
    deploy_webhook_secret: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ARCHBOT_DEPLOY_WEBHOOK_SECRET", "DEPLOY_WEBHOOK_SECRET"),
    )

    # --- GitHub App (github_auth.py) ---
    # When both are set, host git/gh authenticate with an installation token
    # minted per repository owner (the app is installed in each org) instead
    # of the host's own credentials.
    github_app_id: str = Field(default="", validation_alias=AliasChoices("ARCHBOT_GITHUB_APP_ID", "GITHUB_APP_ID"))
    github_app_private_key: str | None = Field(
        default=None, validation_alias=AliasChoices("ARCHBOT_GITHUB_APP_PRIVATE_KEY", "GITHUB_APP_PRIVATE_KEY"))

    # --- GitHub ---
    # HMAC secret of the GitHub webhook (org or repo level) posting to
    # /webhook/github. Unset -> that endpoint returns 503 (fail-closed).
    github_webhook_secret: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ARCHBOT_GITHUB_WEBHOOK_SECRET", "GITHUB_WEBHOOK_SECRET"),
    )
    gh_bin: str = "gh"
    github_org: str = ""  # org(s) for repo discovery in the dashboard (comma-separated)

    # --- Event polling (poller.py) ---
    # Seconds between two polls of Jira (`Projects.tracker_keys`) and GitHub
    # (every registered repo): the default way events enter the system, no
    # inbound route needed. 0 = off (webhooks only).
    poll_seconds: int = 60

    # --- Timeouts / limits ---
    max_queue_size: int = 1000  # bound the webhook work queue
    max_webhook_body_bytes: int = 1_000_000  # reject oversized webhook bodies early

    # --- API access (api/auth.py) ---
    # Shared secret guarding every /api call (bearer header, or the
    # dashboard's session cookie); from the environment, never logged. Unset: /api is
    # served only on a loopback bind (local development), refused elsewhere.
    api_token: str | None = None
    # Serve /api with no sign-in on any bind, the token ignored: whoever
    # reaches the port controls the bot. An explicit choice for a trusted
    # network only (doctor warns).
    api_open: bool = False

    # --- Triggers ---
    # When true, the bot STOPS after posting the plan and waits for a human to
    # approve with a comment ("go", "approve", "implement", …) before
    # implementing. When false, plan runs straight through to a PR.
    require_approval: bool = True

    # --- Sandbox ---
    workspaces_root: str = str(Path.home() / ".archbot" / "workspaces")
    docker_image: str = "archbot-sandbox:latest"
    # When true, the agent process itself runs inside a container with the
    # worktree mounted at /workspace. git stays on the host,
    # so the agent never sees the repo's .git, gh, or anything outside the worktree.
    # Requires a pool credential of the agent runtime (runtimes.py; claude:
    # CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY) — a container cannot use
    # the host login. The openai runtime runs only here.
    run_agent_in_container: bool = False
    # The agent needs the network to reach its model API, so this cannot be
    # "none"; isolation here is filesystem/process, not network.
    agent_container_network: str = "bridge"
    # Allow-list egress (deploy/egress): with the sandbox on an --internal
    # network, this proxy is the containers' only way out.
    sandbox_egress_proxy: str = ""
    # `uid:gid` the sandbox containers run as. On a Linux host set it to the
    # service user so files the agent / verify write in the worktree stay
    # owned (and removable) by it. Empty = the image default (root).
    sandbox_user: str = ""
    # Caps of every sandbox container (agent and verify): processes + threads
    # (`--pids-limit`; test runners size their worker pools by the HOST's CPU
    # count, ~7 tasks per node worker), memory with no swap on top
    # (`--memory` = `--memory-swap`), CPUs (`--cpus`). 0 / empty drops that flag.
    sandbox_pids_limit: int = 1024
    sandbox_memory: str = "4g"
    sandbox_cpus: float = 2.0
    # Read-only root filesystem for every sandbox container: only the mounts
    # (worktree, package cache, agent home) and a tmpfs /tmp, also HOME, of
    # `sandbox_tmp_size` are writable. The tmpfs counts against
    # `sandbox_memory`; empty size = Docker's default. False = the image's
    # writable layer.
    sandbox_read_only: bool = True
    # Who started a sandbox container (`--label archbot.sandbox=<owner>`):
    # the server ("serve") or the scheduler, which sets "scheduler" for its
    # steps. Each kills its own leftovers when it starts (a restart leaves
    # the sibling containers running): `container.kill_orphan_sandboxes`.
    sandbox_owner: str = "serve"
    sandbox_tmp_size: str = "2g"
    # The SHARED package-manager cache (npm/yarn/pip/uv), mounted read-write
    # at /sandbox-cache ONLY into the baseline verify on the base commit (no
    # agent, no agent code). Every other container — agent runs and verify on
    # the agent's code — gets its worktree's own cache there instead
    # (job_worktrees.job_cache_dir), removed with the worktree. Created on demand.
    sandbox_cache_dir: str = str(Path.home() / ".archbot" / "cache")

    # Run the repo verify commands in the sandbox image even when the agent runs
    # on the host (local development: host claude login, toolchains only in
    # the image). None -> follow run_agent_in_container.
    verify_in_container: bool | None = None

    @property
    def verify_in_docker(self) -> bool:
        # The agent's code never runs on the host while the agent itself is
        # sandboxed: verify_in_container=False is for host-mode development.
        return self.run_agent_in_container or bool(self.verify_in_container)

    # --- Verify loop (deterministic gate between implement and PR) ---
    # Max verify rounds per job: the first failing round triggers a fix turn,
    # and hitting this cap (or an identical failure twice in a row) fails the
    # job with the real output instead of opening a PR.
    verify_max_attempts: int = 3
    # Per command. A timeout that did not also happen on the base commit is an
    # infrastructure failure: the job fails at once, without a fix turn.
    verify_cmd_timeout_seconds: int = 600
    # Flake retry: a failing command is re-run this many times before it
    # counts as failed (on the base commit and after the change alike).
    verify_flake_retries: int = 1
    verify_output_tail_lines: int = 80     # kept per failing command (last N lines)
    verify_payload_max_bytes: int = 12288  # cap on the joined failure payload

    # --- PR shepherd (the bot's own PRs, GitHub webhook) ---
    # Red CI on a bot PR -> fix turn on the same session (local verify +
    # policy gate before the push); a human review on a bot PR -> revision;
    # green CI + clean review + criteria met -> a merge PROPOSAL comment. The
    # bot never merges.
    pr_shepherd_enabled: bool = True
    ci_fix_max_attempts: int = 2
    ci_log_max_bytes: int = 12288

    # --- Self-review (fresh-session reviewer after verify passes) ---
    self_review_enabled: bool = True
    # Total reviewer passes per job: the initial review + at most one re-check
    # after a fix turn. Unresolved findings never block the PR — they are
    # stamped on it (and high-severity ones posted to Jira).
    review_max_rounds: int = 2
    # Refute pass: at most this many of a review pass's high findings get one
    # cheap fresh-session check each; a refuted one skips the fix round
    # (0 = off; findings beyond the cap stay as reported).
    review_refute_max: int = 5
    # Diffs smaller than this many lines skip review (0 = review every diff).
    review_min_lines: int = 0
    # Larger diffs are sent as `--stat` + the first N lines with a truncation note.
    review_diff_max_lines: int = 4000

    # --- Separate test writer (policy [flow] test_writer) ---
    # The share of the test writer's new test modules held back from the
    # implementer and run only by the orchestrator (verifier.hidden_split:
    # rounded, at least one once there are two, at least one always visible;
    # 0 = none held back).
    hidden_test_share: float = Field(1 / 3, ge=0, lt=1)

    # Where the repos a project import registers are cloned (the pool,
    # `<pool_dir>/<key>`; `archbot pool-sync` clones / fetches them).
    pool_dir: str = str(Path.home() / ".archbot" / "pool")

    # --- Project profile ---
    # The profile directory that seeds an empty database's first project:
    # everything organization-specific (tracker workflow names, approval
    # words, tiers, custom fields, reply language, policy) and its harness
    # (guidance, PR template, agent roles, skills, rules). Empty -> the
    # package's neutral default. After the seed the database is the source
    # of truth; more projects are created at runtime (`POST /api/projects`,
    # `archbot project create`). See archbot/profile.py, harness.py and
    # projects.py.
    profile_dir: str = ""
    # The directory that seeds the installation's own file set when the
    # database has none (instance.toml, guidance.md, agents.toml: display
    # name, timezone, Slack recording, schedule, global limits, accounts, the
    # Assistant's and the Slack role's configuration). Empty -> the package's
    # neutral default.
    instance_dir: str = ""

    # --- Orchestrator ---
    # The one SQLite database: jobs, settings and the repo registry
    # (store.py, repos.py) and the factory's event history (eventstore/).
    db_path: str = str(Path.home() / ".archbot" / "archbot.db")
    # Raw event payloads older than this are dropped by `archbot backup`
    # (the event row stays for metrics), conversation messages deleted.
    events_retention_days: int = 180
    # `archbot housekeeping` (nightly) removes what a finished job left on
    # disk — worktree, package cache, held-back tests, agent homes — once it
    # (and its PR's close) is this many days old, and orphans / baseline
    # verify results of the same age (housekeeping.py).
    housekeeping_keep_days: int = Field(14, ge=1)
    backup_dir: str = str(Path.home() / ".archbot" / "backups")
    # False: `archbot backup` writes no copy, it only prunes (a host whose
    # policy keeps no backups on it).
    backup_copy: bool = True
    # Night observer / weekly retro markdown reports.
    reports_dir: str = str(Path.home() / ".archbot" / "reports")
    # /api/factory/health flags the observer as stale after this many hours.
    observer_stale_hours: int = 26
    # The knowledge folder (knowledge.py): INDEX.md, repos/, confluence/,
    # rendered from the database after every sync and mounted read-only into
    # the agents at /knowledge. Never inside a worktree.
    knowledge_dir: str = str(Path.home() / ".archbot" / "knowledge")
    # The Assistant's private folder (assistant.py): FACTORY.md, jobs/,
    # slack/ — every job and its conversation, the team's Slack. Mounted
    # read-only at /factory into the Assistant only; never inside
    # knowledge_dir (the job agents read that).
    assistant_dir: str = str(Path.home() / ".archbot" / "assistant")
    # The ONLY directory the management API may clone into or delete from. All
    # file operations are confined here (path-traversal guarded).
    repo_clones_root: str = str(Path.home() / ".archbot" / "projects")
    host: str = "127.0.0.1"
    port: int = 8787
    max_concurrent_jobs: int = 2
    # Allowed browser origins for the management API (comma-separated). The API
    # is reachable only privately (localhost / a VPN).
    ui_origins: str = "http://localhost:3000"
    # If set to a built static-export dir (ui/out), the dashboard is served at /.
    # Reachable only privately (localhost / a VPN).
    ui_dir: str = ""

    # --- Safety ---
    dry_run: bool = True
    allow_human_assignment: bool = False
    # On startup, reset jobs left mid-flight by a crash.
    recover_on_startup: bool = True
    # In dry_run, git push to the real remote is skipped too (a pushed branch is
    # a live side effect). The simulation harness sets this True to push to a
    # throwaway local remote; never set it True against a real remote in dry_run.
    push_in_dry_run: bool = False

    @model_validator(mode="after")
    def _normalise(self) -> Settings:
        # base_branch is implicitly protected: we branch FROM it, never onto it.
        if self.base_branch not in self.protected_branches:
            self.protected_branches = (*self.protected_branches, self.base_branch)
        # A sandbox sharing the host's or another container's network is no sandbox.
        if self.agent_container_network == "host" or self.agent_container_network.startswith("container:"):
            raise ValueError(f"agent_container_network {self.agent_container_network!r} is not allowed")
        runtimes.get(self.agent_runtime)  # raises naming the known runtimes
        return self

    def require_jira_token(self) -> str:
        if not self.jira_bot_api_token:
            raise RuntimeError(
                "Jira API token missing. Set it in the environment "
                "(e.g. sops exec-env <file> '<cmd>')  (key name: JIRA_BOT_API_TOKEN)."
            )
        return self.jira_bot_api_token

    def require_jira_bot_email(self) -> str:
        if not self.jira_bot_email:
            raise RuntimeError(
                "Jira bot email missing. Set it in the environment "
                "(e.g. sops exec-env <file> '<cmd>')  (key name: JIRA_BOT_EMAIL)."
            )
        return self.jira_bot_email


# The ARCHBOT_* variables the project defines outside Settings (`unknown_env`).
OTHER_ENV = frozenset({
    # The CLI client: the instance it talks to and the global --project
    # (client.py, cli/).
    "ARCHBOT_URL", "ARCHBOT_PROJECT",
    # Set for the commands the bot runs: the change's paths for the verify
    # commands (verifier.py) and archbot-agent's home (agent_cli.py).
    "ARCHBOT_CHANGED_FILES", "ARCHBOT_AGENT_HOME",
    # The digest PDF's font (slack.py).
    "ARCHBOT_PDF_FONT",
    # Only docker compose interpolates them (deploy/compose/): the images and
    # their tag, the data dir, the service user, the bind address, the
    # scheduler's --at.
    "ARCHBOT_IMAGE", "ARCHBOT_SANDBOX_IMAGE", "ARCHBOT_EGRESS_IMAGE", "ARCHBOT_IMAGE_TAG",
    "ARCHBOT_DATA", "ARCHBOT_UID", "ARCHBOT_GID", "ARCHBOT_BIND", "ARCHBOT_NIGHTLY_AT",
    # deploy/run.sh: the sops-encrypted secrets file.
    "ARCHBOT_SECRETS_FILE",
    # The tests' private organization-name pattern (tests/test_profile.py, CI).
    "ARCHBOT_GUARD_DENY",
})


def unknown_env(environ: Mapping[str, str]) -> list[str]:
    """The ARCHBOT_* variables in `environ` that are neither a Settings
    field (its environment name or an alias, case-insensitively) nor in
    OTHER_ENV: a misspelt name would leave its setting at the default
    without a word (`archbot serve` and `scheduler` refuse to start,
    doctor fails)."""
    known = set(OTHER_ENV)
    for name, field in Settings.model_fields.items():
        known.add(f"ARCHBOT_{name}".upper())
        if isinstance(field.validation_alias, AliasChoices):
            known.update(str(alias).upper() for alias in field.validation_alias.choices)
    return sorted(k for k in environ if k.upper().startswith("ARCHBOT_") and k.upper() not in known)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
