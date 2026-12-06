# Security

archbot runs an AI coding agent on code and tickets it does not control. This
page states what the code enforces, what it assumes, and what it does not
protect. Every claim names the module that implements it; if the code and this
page disagree, the code is right, so please report the difference.

## Reporting a vulnerability

Report a vulnerability privately through GitHub's private vulnerability
reporting for this repository: the **Security** tab, then **Report a
vulnerability**. The report is visible to the maintainers only and stays
private until a fix is published; please do not open a public issue, pull
request or discussion for it. Include what is affected (module, setting,
version or commit), how to reproduce it and what an attacker gains.

## What archbot can never do

- **Push to a protected branch.** `git_ops.assert_not_protected` refuses
  branch creation, commit and push on `main`, `master`, `production`, `test`,
  `staging`, the global base (`Settings.protected_branches`) and the worktree's
  own repo bases — the job's, the repo's and its PR base, whatever their
  names (`WorktreeSandbox._protected`). The bot
  pushes only `arch-bot/...` branches, with an explicit same-name refspec.
- **Force-push.** `git_ops.push` never passes `--force`.
- **Merge.** There is no merge command anywhere in the code. PRs are opened as
  drafts unless a project sets `[pr] draft = false` (`github.py`, `--draft`);
  a merge is only ever *proposed* in a comment.
- **Assign a human.** `jira_client._assert_no_assignee` refuses any write that
  would set an assignee (a transition's fields, a field write, a new issue).
  The parent issue's status, fields and estimate are never written.
- **Write live by default.** `dry_run` defaults to true (`config.py`); Jira,
  GitHub and Slack writes are skipped until `ARCHBOT_DRY_RUN=false`.

These are guards in the orchestrator, not instructions to the agent. They bind
the bot's own code; a GitHub App or Jira account with broader rights than the
bot needs would not be limited by them, so give the integrations least
privilege.

## The sandbox model

Write phases (test writer, implement, fix, revise, screenshotter) run only in
a Docker container; on the experimental `openai` agent runtime every run does
(`AgentExecution._run` refuses a host run). Each run and each verify command gets its own container
(`container.container_run_argv`, shared with `verifier.run_verify`):

- `--cap-drop ALL`, `--security-opt no-new-privileges`, `--init`,
  `--ipc private`.
- `--pids-limit`, `--memory` (with the same `--memory-swap`) and `--cpus`
  (defaults 1024 / 4g / 2).
- `--read-only` root with a tmpfs `/tmp` (also `HOME`), `sandbox_read_only`,
  default on. Only the worktree, the job's package cache and the job's agent
  home are writable mounts (plus `/shots` for the screenshotter,
  which runs in a scratch copy of the change, never the worktree; code decides
  which of its files are uploaded). The knowledge folder, the Assistant's
  `/factory` folder and other repositories (`/repos/<key>`, for the
  analysis roles and the Assistant) are mounted read-only.
- **Egress allow-list.** With `ARCHBOT_SANDBOX_EGRESS_PROXY` set and the
  container network internal, the container has no route out except the proxy
  (`deploy/egress`, `deploy/compose/docker-compose.yml`). The proxy allows
  only the hosts in `deploy/egress/allowlist.txt`: the Anthropic API,
  npm / yarn / PyPI registries and GitHub. The `openai` runtime's API host
  is not listed: an operator adds it (the file carries a commented-out
  example). Every listed host is reachable from every sandbox container,
  verify commands included.
- **One credential per run.** The subprocess env is the allow-list plus exactly
  the chosen pool account's credential of the selected agent runtime (a Claude
  subscription token or API key; `OPENAI_API_KEY` on the `openai` runtime,
  with its non-secret `OPENAI_BASE_URL` / `OPENAI_MODEL`); any other credential-named variable
  is dropped (`container.scrubbed_env`, `redact.SECRET_ENV`). The pool
  holds the selected runtime's credentials only, and one function names the
  variable for both the process env and the container (`container.agent_credential`). Verify
  commands get no agent credential at all and an empty stdin. Variables are
  passed into the container by name (`-e VAR`), never by value, so they do not
  appear in `ps` or argv. GitHub and Jira credentials never enter a container.
- **No credential reaches a commit.** Before anything is committed the policy
  gate reads the lines the change adds: the value of any credential-named
  variable of the process (the agent can read its own credential) or a
  well-known token shape (GitHub, `sk-` keys as Anthropic and OpenAI-style
  providers issue them, Slack, AWS keys, a private key block) fails the job — the reason names the file and the kind, never the
  value (`redact.credential_refusal`, `PolicyGatePart._policy_gate`). The test
  writer's tests are committed earlier, so the same check runs on the lines
  they add before that commit (`TesterPart._test_writer`).
- **Host git runs no agent-planted program.** Every host git call uses
  `core.hooksPath=/dev/null` and `core.fsmonitor=false`; inside a worktree it
  also ignores system and global config. Before a host git call in a worktree,
  `git_ops.assert_worktree` checks that the worktree's `.git` is still the link
  `git worktree add` wrote, and refuses to run if the agent forged it.
- **Package caches do not cross jobs.** Each worktree has its own cache
  (`job_worktrees.job_cache_dir`), removed with it. The shared cache
  (`sandbox_cache_dir`) is mounted writable only into the baseline verify on
  the base commit, where no agent and no agent code runs
  (`container._cache_mount`; only `BaselinePart` passes `shared_cache=True`).
- The agent's tools are read-only in every other phase — plan, plan critic,
  technical analysis, reply, ask, review, refute check, the analysts and the
  Assistant (`--tools Read,Glob,Grep`, mode `dontAsk`).
- **On the `openai` runtime the tool checks are this project's code.** The
  claude CLI enforces the tool lists itself; `archbot-agent`
  (`agent_cli.py`, experimental) enforces the same command line on its own:
  a read-only role is offered `Read`, `Glob` and `Grep` only (plus its
  read-only live tools, where it has them), a tool or MCP server that is
  not granted is never offered, a scoped allow pattern
  grants nothing, and `bypassPermissions` is refused. The file tools
  resolve every path, symlinks included, and refuse one outside the
  worktree and the `--add-dir` roots. The `Bash(git *)`-style deny patterns
  are checked against every command of a line (quote-aware, through
  wrappers and nested shells; a command name the shell computes, by
  substitution or brace expansion, a shell or `source` that would run code
  from its input, and `BASH_ENV` / `ENV` are refused). These checks are
  defence in depth, not the boundary: a shell cannot be parsed completely,
  and name matching cannot see code another interpreter runs
  (`python3 -c`), a script the agent writes and then runs, or a copied
  binary. The container is the real barrier.
- **The Assistant's live tools** (`assistant_tools.py`) reach Jira and
  Confluence without a credential in its container: each run gets its own
  Unix socket, mounted read-only for that run only, and the bot's own clients
  answer `jira_search`, `jira_issue` and `confluence_page` through it. The one
  writing tool, `propose_issue`, only records a proposal; the issue is created
  by a person's confirm in the dashboard, unassigned and dry-run gated. The
  reads stay in the configured projects: a search runs inside their Jira keys
  (a clause with unbalanced parentheses or quotes, which could step out, is
  refused), another project's issue is refused, and every answer is masked
  like a tracker text (`PrivacyPart.mask`). What
  the tools return is shown to whoever asked — in Slack, everyone in that
  channel. The read-only job roles (technical analyst, planner, plan critic,
  reviewer) get the reads alone; the write phases, which run the agent's
  code, get no tools socket.

## Trust boundaries

Ticket text, comments, attachments, Slack messages, repository files and PR
text are **untrusted input**. The credentials, the harness and the
orchestrator are trusted.

- Text interpolated into prompts has closing tags neutralized
  (`prompts._untrusted`), and the system guidance tells the agent to treat the
  delimited blocks as data.
- Invisible characters that can hide instructions (zero-width, bidi, tag
  characters) are stripped from issue text before any phase reads it
  (`redact.mask`); a strip is recorded as a `security.invisible_unicode`
  event (`engine/privacy.py`).
- Secrets and personal data in issue text are masked with `[<class> masked]`
  before they reach a prompt (`redact.py`): built-in classes `secret`, `email`,
  `phone`, `iban`, plus per-profile patterns (a project's `[privacy]`; only
  `secret` by default); the work package's wiki pages are masked the same
  way. Every Slack text that reaches a model or a rendered file is masked by
  the instance's `[slack]` rules (every built-in class by default), and Slack
  replies are masked before they become a tracker comment.
- The harness (guidance, rules, skills, agent roles) comes from the database,
  not from the branch under review: the guidance and a work role's rules and
  skills go into its system prompt (`agent_runner.py`, `agent_command.py`),
  and its rules and skills are also written into the worktree's `.claude/`
  (`job_worktrees.WorktreeSandbox.apply_harness`). A skill or rule the target
  repository tracks itself at the same path is left in place: it is
  repository content, untrusted like the rest. The CLI runs with
  `--setting-sources user` and `--strict-mcp-config`, so the target repo's own
  `.claude/settings.json` and `.mcp.json` are not loaded
  (`agent_command.py`); `archbot-agent` reads no settings file and no MCP
  configuration but the one `--mcp-config` passes. Applied learnings are new, attributed revisions.
- Secrets reach the process as environment variables only (e.g. injected
  from a sops-encrypted file with `sops exec-env`); nothing reads a
  plaintext secret file.
  Tokens do not appear in events, logs or the API (accounts are shown as
  `a1`-`a3`).
- The API is behind a token guard (`api/auth.py`); without a token it is served
  only on a loopback bind. `api_open` (an explicit setting, flagged by
  `archbot doctor`) turns the guard off: then anyone who can reach the port
  controls the bot, and the network is the only boundary. A session cookie lasts 90 days.
  Whatever the sign-in, an `/api` call that changes something (not GET) needs
  a JSON body or the clients' `X-Archbot-Client` header — what a page of
  another origin cannot send without a CORS preflight — so a browser that can
  reach the API cannot be made to approve, stop or edit blindly. A request
  from the sandboxes' docker network (`sandbox_subnets`, read at startup) is
  refused outright: an agent never reaches the API, whatever the sign-in (its
  containers also lack the capability to route anywhere else). A harness
  revision authored `learning:<id>` comes only from a learning applied through
  its replay; the API refuses that author. The webhooks (Jira, GitHub, deploy)
  are optional, HMAC-verified and fail closed: without their secret they answer 503.

## The verification contract

- **Code decides, the agent produces.** The verify verdict comes from the
  repo's own commands' exit codes (`verifier.py`), with a baseline run on the
  base commit and one flake retry; the PR body's Verify section lists each
  command's result as the gate saw it. Review verdicts and test-file analysis are
  parsed or computed in code, never taken from the agent's claim.
- **Plan critic.** A high-risk plan (`[flow] plan_critic`) is checked by a
  fresh read-only session against the task and the code before a human sees
  it; its gaps are listed under the plan. Advisory, never a gate.
- **Fresh reviewer.** The reviewer is a new session with read-only tools,
  never a resume of the build session, and returns a per-criterion
  `met` / `not_met` / `unclear` verdict that code parses.
- **Refute pass.** Each of the reviewer's own high findings gets one cheap
  fresh read-only check that may refute it. It never sees a code fact: a
  `not_met` criterion or an integrity finding is not put to it
  (`ReviewPart._refute_pass`). Refuted findings are listed with their reason in the
  PR body.
- **Test-integrity stamp.** The change's diff is analysed in code for deleted
  or renamed tests, new skip / only markers, fewer assertions, early exits,
  and edits to test config, fixtures, CI, verify scripts and the test script
  (`verifier.integrity_flags`); the existing tests are also run against the
  change's source. A deleted test or a new skip not called for by the plan or
  criteria becomes a high finding that forces a fix round, and every flag is
  stamped on the PR (`IntegrityPart._test_integrity`).
- **Dependency changes.** The same diff is checked in code for the direct
  dependencies the change adds, removes or whose version spec it changes in
  `package.json` (all four dependency sections), `pyproject.toml`
  (`[project]` dependencies and optional dependencies, `[dependency-groups]`),
  `requirements*.txt` and `go.mod` (not `// indirect`), and for a lockfile
  (`package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`, `uv.lock`,
  `poetry.lock`, `go.sum`) changed while no manifest of its kind at or below
  its directory changed (`verifier.dependency_changes`). They are listed on
  the PR, given to the reviewer as facts to judge whether each package is
  needed and real (hallucinated and look-alike names), recorded on the job
  and as a `security.dependency_changes` event. This is a report, not a
  gate: nothing is blocked, and a dependency is a finding only if the
  reviewer makes it one.
- **Replay.** Applying a learned rule first runs a regression replay
  (`replay.py`), started by a human-applied learning, not on every job.

- **Separate test writer for high-risk work.** A `tester` role in a fresh
  session writes the criterion tests before the implementer starts; code
  holds a share of them back where the implementer's container cannot see
  them, runs them after implementation, and turns a held-back failure or an
  edited tester file into a high finding that is never refuted
  (`TesterPart._test_writer`, `verifier.hidden_split`; `[flow] test_writer`).

The stamp and the held-back tests detect test tampering; they do not prevent
it — the implementer can still edit test files, which is then reported.

## Known limits and what is NOT protected

- **Prompt injection is mitigated, not solved.** Tag neutralization, masking and
  Unicode stripping reduce risk; a model can still follow malicious text in a
  ticket or repo file. The defense is containment: no merge, no protected
  branch, scrubbed env, egress allow-list, human approval and PR review.
- **The agent's credential is inside the container.** An agent that is prompt-injected
  can read it: the Claude token or key, and on the `openai` runtime the API
  key exactly the same way. `archbot-agent` starts Bash and the MCP servers
  without the `OPENAI_*` variables, but the code they run shares the
  container and its user with it. Use a dedicated key for this runtime,
  limited in scope and spend at the provider. Containment is the allow-list, which still permits the agent's
  API host, GitHub and the package registries. A hostname allow-list cannot inspect
  TLS, so data can leave through an allowed host.
- **Defaults are not hardened.** Out of the box the container network is
  `bridge`, no egress proxy is set, and `run_agent_in_container` is off (write
  phases still require a container). The deployment in `deploy/` and
  `docs/DEPLOY.md` sets the internal network and the proxy. Read-only phases
  can run on the host in local development, with no sandbox.
- **The control plane is powerful.** The compose deployment mounts the Docker
  socket into the archbot container, so a compromise of the orchestrator is
  host-equivalent.
- **The sandbox is a container, not a microVM.** A kernel or runtime escape is
  out of scope for these controls; keep Docker and runc patched. The sandbox
  base image is a tag (`debian:12-slim`), not a digest. The screenshotter's
  Chromium runs with `--no-sandbox` (its own sandbox needs privileges the
  container drops; `deploy/archbot-shot`), so the container alone contains
  the page it renders.
- **The `openai` runtime is experimental.** Its permission checks and its
  handling of the provider's answers are tested only against a scripted
  endpoint (`tests/test_agent_cli.py`), not against live providers. The
  prompts (the masked issue text among them) and the code the agent reads
  go to the provider at `ARCHBOT_OPENAI_BASE_URL`. What that provider logs or keeps
  is a matter between the operator and the provider. Its runs report no
  cost, so the token ceilings and the provider's spend limit are the only
  spend controls.
- **Masking is pattern-based.** It misses secrets and personal data that do not
  match a class or a profile pattern.
- **Dependencies are reported, not blocked.** New, removed and re-versioned direct
  dependencies are listed for the reviewer and on the PR, but nothing checks
  that a package exists or is the intended one, and other manifests
  (Poetry's `[tool.poetry]` tables, `Pipfile`, `Cargo.toml`, …) are not
  read. Installs inside the sandbox are limited only by the registry
  allow-list and the job's own cache.
- **Review is advisory.** The self-review is one input; a human still reviews
  and merges. Merged-without-review is measured (`size_or_unreviewed`), not
  prevented. On a person's PR the factory review APPROVES a clean change:
  where branch protection asks for one approval, the
  bot's can satisfy it; the code gate (`[review]` size, important paths,
  security score) hands the risky ones to a person, and the bot never
  merges.
- **Audit trail.** Events, runs and outcomes are recorded in the SQLite event
  store; commits are not signed and no SBOM is produced.
