# CLAUDE.md — archbot conventions

Self-hosted Jira → Claude Code agent. Read this before changing anything here.

## Golden rules

### DRY — reusable code lives in ONE shared place, imported everywhere
- **Never re-implement the same UI/logic inline in multiple files.** If a
  component, markup snippet, hook, or helper is used (or will be used) more than
  once, define it ONCE and import it.
- **Frontend:** shared UI primitives live in **`ui/components/ui.tsx`**
  (`Panel`, `Section`, `HairGrid`, `StatTile`, `StatusDot`, `PhaseBadge`,
  `PrStateBadge`, `JobBadges`, `Meter`, `Sparkline`, `Toggle`, `Segmented`,
  `EventLog`, `DocViewer`, `Markdown`, `MonoViewer`, `DataState`, `Modal`,
  `ConfirmDialog`, `ExtLink`, `ErrorBanner`, `Toolbar`, `Breadcrumb`,
  `Callout`, `ListBlock`, `CapMeter`, `PageTabs`, `Fact`, …), the chat
  timeline and its composer in **`ui/components/Conversation.tsx`**
  (`Conversation`, `Composer` — the job page's Conversation tab and the
  Assistant), the diff viewer in `ui/components/DiffView.tsx` (PR changes and
  harness history), chart pieces in
  `ui/components/charts.tsx`, the shadcn components in
  **`ui/components/ui/`** (badge, button, card, dialog, tabs), shared helpers
  in **`ui/lib/utils.ts`** (`cn`, `phaseTone`, `phaseLabel`, `relativeTime`,
  `formatUsd`, …), pipeline logic in `ui/lib/pipeline.ts`,
  diff parsing in `ui/lib/diff.ts`, and hooks in
  `ui/lib/` (`useLiveFetch`, `useLiveSteps`, `useOnce`, `useHashRoute`,
  `useConversation`, `useTiers`, `i18n`). Import them; do not re-write the markup. Before
  writing new markup, check if it already exists.
- **Backend:** shared logic lives in its module and is imported (`git_ops`,
  `jira_client`, `atlassian`, `prompts`, `system_prompts`, `event_bus`, `textfmt`, `files`,
  `analyst_run`, …). Don't copy-paste a helper.

### No dead code
- Keep the tree clean: `ruff check archbot tests` must pass and
  `vulture archbot` must be clear of real dead code. Remove unused
  functions/settings/enum values/imports as part of your change — don't leave
  orphans behind after a refactor. (ruff/vulture are not installed on every
  dev machine; when they're missing, do an AST/import sweep instead and say so.)

### Tests are non-negotiable
- `uv run pytest` (or `.venv/bin/python -m pytest tests`) must be green.
- Add focused tests for new behavior; never mark work done with failing tests.

### Safety invariants (must never regress)
- The bot **only ever pushes `arch-bot/…` branches and opens PRs** — drafts unless a
  project's `[pr] draft = false` (owner's choice), never merged by the bot. It must
  **never** commit to, push onto, or merge a protected branch
  (main/master/production/test/staging). Guards live in `git_ops.py`
  (`assert_not_protected`, `push` refuses any branch outside `branch_prefix`,
  no `--force`); there is **no** merge command anywhere.
- Host git **never runs a program the agent planted** in its worktree:
  `git_ops.run_git` runs every call with `core.hooksPath=/dev/null` and
  `core.fsmonitor=false`; in a tracked worktree it first checks that `.git` is
  still the link to its clone (`assert_worktree`) and reads no system / global
  config. A refused worktree is a job error, never a push.
- Every sandbox container (agent and verify, `container.container_run_argv`)
  runs with `--cap-drop ALL`, `no-new-privileges`, `--init`, `--ipc private`,
  the pids / memory / CPU caps (`sandbox_pids_limit` / `_memory` / `_cpus`)
  and a `--read-only` root with a tmpfs `/tmp`, also HOME (`sandbox_read_only`,
  `sandbox_tmp_size`).
- **No package cache crosses jobs from an agent.** Agent runs and verify on
  the agent's code get the worktree's own cache at `/sandbox-cache`
  (`job_worktrees.job_cache_dir`, removed with the worktree; the base-tests,
  hidden and screenshotter runs in their scratch snapshots get the job's via
  `run_verify(cache_dir=…)` / `screenshots(cache_dir=…)`); only the baseline
  verify on the base commit (`run_verify(shared_cache=True)`) mounts the
  shared `sandbox_cache_dir`. Never mount the shared cache writable into a
  run that executes an agent or its code.
- It **never** sets a human assignee (`jira_client._assert_no_assignee`).
- **dry_run defaults on**; no live writes until `ARCHBOT_DRY_RUN=false`.
- **Secrets only via the environment** (for example `sops exec-env`), never
  plaintext on disk, never in subprocess argv or logs. The agent subprocess env is scrubbed to only the
  one credential of the selected agent runtime (`settings.runtime`, `runtimes.py`;
  the pool holds that runtime's credentials only) — exactly the chosen pool
  account's, under the variable the runtime's executable reads for its kind
  (claude: `CLAUDE_CODE_OAUTH_TOKEN` for a subscription token,
  `ANTHROPIC_API_KEY` for an API key; openai: `OPENAI_API_KEY`), passed to the
  container by name only, the same name the env sets
  (`container.agent_credential`); every other token and key is dropped
  (`container.scrubbed_env`, `accounts.py`). The openai runtime's
  `OPENAI_BASE_URL` / `OPENAI_MODEL` are not secrets and also go by name.
  The openai runtime runs only in the sandbox container. Credentials never appear in
  events, logs or the API (labels `a1`–`a3` and their kind only), and a
  change whose added lines carry one (a process credential's value, a
  token shape) is never committed — neither the test writer's commit nor
  the change's (`redact.credential_refusal`).

## Architecture (where things live)
Full detail: `docs/ARCHITECTURE.md`. Short map:
- `config.py` — settings (env prefix `ARCHBOT_`; reference in `docs/CONFIG.md`).
  `models.py` — domain models.
- `poller.py` — the default event source (no inbound route): polls Jira
  (the projects' `[tracker] project_keys`, read every tick) and GitHub (the
  registered repos) every
  `ARCHBOT_POLL_SECONDS`, one loop per source, and feeds the changes through
  the webhook parsers with stable synthetic delivery ids (event-store dedup);
  cursors and PR snapshots in the `settings` table, no history replay on first start.
  A delivery counts as handled only once the engine dispatched it to the end
  (`deliveries` table; a transient tracker error leaves it unhandled), and the
  Jira cursor never passes one that is not — a restart loses no comment.
- `webhooks.py` / `jira_webhook.py` / `github_webhook.py` / `server.py` — the
  HMAC fail-closed webhooks (Jira `/webhook`, `/webhook/github`,
  `/webhook/deploy`, one secret each; Jira/GitHub ones optional, dormant
  without their secrets; `webhooks.py` the endpoints and their one signature
  check, the other two the parsers the poller shares) + FastAPI app
  (`server.py`: starts the poller and the Slack socket).
- `tracker.py` — the `Tracker` Protocol (`get_issue`, `comments`, `changelog`, `post_comment`,
  `transition`, `log_work`, `set_field`, `search`, `create_issue`, `attach`,
  `upload_attachment`, `delete_attachment`, `download_file`, `me`); `jira_client.py` is its only
  implementation. The engine uses `jira_client` only for its
  default `tracker_factory` (`engine/core.py`), the component-name resolver and the
  `JiraError` it catches; every call goes through the `Tracker` Protocol.
- `engine/` — the SDLC state machine: admission (pause, token ceiling, agent-PR
  caps; over a cap the job is `QUEUED`, not refused) → analysis gates → work
  package → plan (high-risk plans, policy `[flow] plan_critic`: a fresh
  read-only **plan critic** whose gaps go back to the planner once and are listed under the
  plan; never a gate) → approval → (high-risk plans, policy `[flow] test_writer`: a separate
  **test writer** in a fresh session, part of its tests held back) →
  implement → **verify** → **review** (with a verdict per
  acceptance criterion) → (a UI change, `[pr] screenshots`: the **screenshotter**
  in a scratch snapshot, PNGs to the sub-task, a revision's replacing the
  earlier ones; never a gate) → policy gate →
  draft PR; then the delivery loops (mandatory PR review, PR
  shepherd, deploy verification). Implement, fix and revise may answer
  `<blocked>reason</blocked>` instead (task, criteria or tests contradict each
  other; `blocked_reason` / `_block`): no PR, the reason posted once, the job parked
  at the approval gate with it as its open question (outcome `agent_blocked`;
  an open PR stays as it is). The unit of work is a Jira **sub-task**;
  its parent's status/fields/estimate are never touched (only a one-line
  pointer comment when a PR opens). Multi-repo fan-out is one sub-job per Jira
  **component** (`Job.id = issue:repo`) behind one shared approval gate, plus
  mid-run steering (a comment interrupts live runs and resumes the same
  session; a dashboard / API message with `after_step` waits for the run to
  finish instead). Tiers (profile-configured: default `chore` label on the sub-task
  / parent issue type `Hotfix`) tune the gate/effort/review. One agent session + one worktree
  **per job**.
  `Engine` is one object composed of parts: each module holds one part class
  (`verify.py` → `VerifyPart`, …), a slice of the engine's methods on the
  same `self`, on top of `EngineCore` (`core.py`: construction, shared
  state, the project in scope); `contracts`, `findings`, `phases`, `roles`
  and `tiers` hold the pure functions and constants the parts share. A part's bases are parts it calls, and every
  part it calls is in its MRO (a base, or below one), so the modules form layers
  (an upward import is a cycle). A call into a part that is not yet in the
  caller's MRO adds that part to its bases.
  `tests/test_part_layers.py` checks this for calls written `self.x` between
  parts only, here and for the event store's parts (`eventstore/`; the
  kernel's state is shared by every part; `SlackHub` and the
  Assistant hold the whole `Engine`); `docs/ARCHITECTURE.md` ("The engine")
  lists every module with its bases and says what to do when a call crosses parts.
- `verifier.py` — **the deterministic gate**: runs each repo's own `verify`
  commands (from its `repos` entry) in the sandbox and owns the pass/fail verdict.
  The agent is never asked whether its work passed; failures are fed back to
  the same agent session as bounded fix turns. A failing command is re-run
  once (flake retry); the same commands run once on the job's base commit
  (`BaselinePart._base_failures`, cached per repo × sha × changed paths in
  `settings`), and a command failing there too is "failing before this
  change" — reported, never fed to a fix turn — unless its output now names
  failing tests / errors the base run did not (`verifier.failure_ids`:
  pytest, jest / vitest, tsc, go, ruff): then the failure is the change's. Every command gets the
  change's paths in `ARCHBOT_CHANGED_FILES` (a repo may test only what
  changed). A new verify timeout is infrastructure: the job fails without a
  fix turn.
- `technical_analysis.py` / `workpackage.py` / `analysis.py` — gate 0 (human
  business analysis with criteria, no open question), the technical analyst
  when no technical analysis exists (a session of its own: the planner
  starts fresh from the written page), and the work package compiled per job
  (incl. its related work, picked in code: sibling sub-tasks, open PRs with
  their files, open findings and Slack messages naming the issue)
  (a sub-task whose title / description names some of its parent's
  criterion ids delivers — and is analysed and reviewed against — only
  those, `analysis.own_criteria`); `confluence_client.py` /
  `confluence_storage.py` are the wiki boundary.
- `policy.py` — the project's `policy.toml` as pure functions (risk class
  from the touched paths and `[[risk.high_content]]` — added lines matching a
  rule's `patterns` in its `paths`, read up to `ignore_after` —, limits,
  forbidden paths, `[flow]` incl. `plan_critic` / `test_writer`, `[insights]`)
  and the models of the instance's global `[limits]` and `[accounts]`;
  `limits.py` counts the work caps (reservations, per-repo, overrides) and
  `accounts.py` is the account pool of the selected agent runtime (claude: an
  OAuth token or an API key per label; openai: an API key; selection,
  utilization switch points (claude only), cool-down; the saved state is
  kept per runtime, so a switch inherits none; an account at its
  switch point or limit is the engine's `account_limit` Slack alert;
  `GET /api/accounts` adds the bot's own tokens per 5-hour / 7-day window,
  `own_tokens`).
- `job_worktrees.py` / `git_ops.py` — worktrees off the latest base, host-side git;
  `github_auth.py` mints the GitHub App token for it (environment only).
- `runtimes.py` — the agent runtimes as data (`Runtime`: the executable in
  the sandbox image, credential kind → variable, non-secret variables by
  name, the session glob, the Assistant's models, `container_only`,
  `model_required`): `claude` (the default) and `openai`; the installation's
  is `settings.runtime` (`ARCHBOT_AGENT_RUNTIME`). Everything that differs
  per runtime reads it there.
- `agent_cli.py` — `archbot-agent`, the openai runtime's executable
  (experimental): a drop-in for the `claude` CLI as the runner calls it
  (same argv, prompt on stdin, stream-json on stdout, `--session-id` /
  `--resume`, SIGINT) over an OpenAI-compatible chat-completions API, with
  its own tool permission checks (tool sets, path confinement after
  realpath, Bash deny patterns — defence in depth, the container is the
  barrier). Standard library only, Python 3.11 (the sandbox image's); the
  service imports only its `DEFAULT_BASE_URL` (the setting's default).
- `agent_runner.py` / `agent_execution.py` / `agent_command.py` — runs the
  runtime's executable, `claude` or
  `archbot-agent` (host, or a Docker container — mandatory
  for write phases and for every openai run; per-role model/effort from the harness; RunHandle
  interrupts, a pre-set `--session-id`, `/sandbox-cache` dep cache incl.
  `uv` managed pythons — the worktree's own, the shared one for the baseline
  only; one method per phase: `plan`, `tighten_plan`, `critique_plan` /
  `revise_plan`, `replan`, `technical_analysis`, `write_tests`, `implement`,
  `fix`, `review_diff`, `refute_finding`, `screenshots` (the only one
  mounting `/shots`), `revise`, `reply`, `steer`, `ask`, `analyst`,
  `assistant`; per-role `--max-turns`). Captures per-run usage
  (tokens/cost/duration) from the CLI result event and the harness revision it used (`runs.harness_rev`), and
  stops a run its `StuckDetector` sees looping (same failing tool call 3×,
  the role's `max_tokens`) as `stuck: …`. `AgentRunner` (the methods per phase) is
  the top of a chain of classes on the same `self`: `AgentExecution` (running a
  command on an account and its usage) on `AgentCommand` (construction, the argv);
  `tests/test_part_layers.py` checks that no class uses a member of a class above
  it. Around it: `container.py` is the
  sandbox boundary (the scrubbed env, the `docker run` argv),
  `agent_stream.py` the stream-json protocol (messages, usage,
  `StuckDetector`), `agent_process.py` the process and its `RunHandle`.
  Global sandbox guidance for
  target-repo work is the harness's `guidance.md` (the bot's *own* system
  prompt for the code it writes — separate from this file).
- `profile.py` — the project profile (`parse_profile` over a revision's
  `profile.toml` + `analysis-format.toml`): every organization-specific value
  (transition names, approval words and vetoes, tier triggers, custom fields,
  reply language, Slack, `[privacy]`, `[knowledge]`, `[pr]` labels /
  `ui_paths` / `screenshots`, `[messages]`: the plan / completion
  comments' text, English defaults). A profile directory (`ARCHBOT_PROFILE_DIR`,
  kept outside the repository; `examples/acme` shows the layout) only seeds
  an empty database and is the layout of `archbot project import / export`.
  `profile_messages.py` is the `[messages]` table, `analysis_format.py` the
  analysis format, `agent_roles.py` the agent roles of an `agents.toml`
  (`AgentProfile`, `ROLE_FACTS`), `instance.py` the instance's
  `instance.toml` (`InstanceConfig`: timezone, `[origins]`, Slack recording,
  `[schedule]`, global `[limits]`, `[accounts]`, `[replay]`).
  **The `archbot/` package must stay organization-free and English-only** —
  `tests/test_profile.py` greps for violations; put such data in a profile
  directory outside the repository (`examples/acme` shows the layout), never
  in code.
- `harness.py` — **a project's configuration lives in the database**,
  versioned (`harness_revisions`, column `project`: append-only full
  snapshots with author + reason; per project the highest rev active;
  rollback = a new revision): the config files `profile.toml`,
  `policy.toml`, `analysis-format.toml` and the harness — `guidance.md`,
  `pr-template.md`, `agents.toml` (agent roles `[agents.<role>]`),
  `rules/*.md`, `skills/<name>/**` (a work role's rules and skills go into
  its system prompt, `AgentCommand._harness_text`: the CLI's
  `--setting-sources user` loads none from the worktree). `Revision.profile` / `.policy` /
  `.agents` are parsed once per rev; `read_dir` / `write_dir` map a profile
  directory (config files at its root, the rest under `harness/`). Writes go
  through the validated API (`/api/factory/harness…?project=`,
  `/api/projects…`). Applied learnings (`learned_rules.draft_rules` /
  `apply_learning`) are revisions authored `learning:<id>`. The
  installation's own file set (`instance.toml`, `guidance.md`, `agents.toml`
  for the `assistant` / `slack` roles) is the reserved project key `instance`.
- `projects.py` — `Projects` (`Projects.open(settings)`: a process builds its
  registry where it starts — `app.state.projects`, `engine.projects`, a CLI
  command's — and hands it to what reads the configuration): `keys`, `get`, `current`
  / `project` (the one in `scope(key)`; without a scope the only project —
  several projects and none in scope raise `ProjectScopeError`, the API's
  400), `for_issue` (an issue's project by its key prefix), `create`,
  `import_files` (one revision + the pool's missing repos), `export`. One
  engine serves every project; the entry points enter the work's project
  (`project_scope.scope`). Seeds an empty table from
  `ARCHBOT_PROFILE_DIR` once (keyed by the profile's `name`) and a missing
  instance file set from `ARCHBOT_INSTANCE_DIR`; never reads the
  directories after.
  Its `current()` / `profile` / `policy` / `instance_config` and the engine's
  `profile` / `policy` read the active revision on every access → no restart
  after a change. `config.py` (Settings) holds only the environment.
- `project_scope.py` — the project in scope (`scope(key)`, `scoped()`,
  `INSTANCE`, `ProjectScopeError`) as a leaf module that imports nothing of
  the package, so the job store, the harness and the projects all read it.
- `adf.py` — the only module crossing the ADF JSON ↔ markdown/plain-text
  boundary (Jira comment/description bodies are ADF, not markdown).
- `atlassian.py` — `AtlassianClient`, the one base of `jira_client` and
  `confluence_client`: the site's HTTP client, Basic auth and the dry-run
  guard of every write.
- `textfmt.py` — the plain-text display helpers (`cut`, `pct`, `ago`,
  `elapsed`) of `client.py` and the Assistant's live status; standard library only.
- `files.py` — `safe_name` and `write_if_changed`, for the folders the bot
  renders for its agents (the knowledge folder, the Assistant's private one).
- `analyst_run.py` — one run of the factory's own loops (insights, repo maps,
  Slack answers and notes, intake, memory compaction): its loop job, scratch
  workdir and the recorded run.
- `api/` — `/api` and `/api/factory` for the dashboard and the CLI, one
  module per resource (`jobs.py`, `repos.py`, `harness.py`, …), incl.
  `/api/usage` aggregates, `/api/accounts` (the
  pool, labels only) and the job stop / message / approve controls. Behind
  the token guard (`api/auth.py`): with `ARCHBOT_API_TOKEN` set every `/api` call needs the
  bearer header or the dashboard's session cookie (`/api/login`); without a
  token `/api` is served only on a loopback bind; `ARCHBOT_API_OPEN=true`
  (explicit, doctor flags it) serves it with no sign-in. Reached only over a
  private network (an internal network or a VPN) — no public route. Every
  module in `docs/ARCHITECTURE.md` ("The API").
- `client.py` — the CLI's HTTP client (`archbot status|jobs|job|approve|
  changes|stop|say|prs|attach|ask|assistant|harness|project` → `ARCHBOT_URL`, token from the
  environment only, global `--project` / `ARCHBOT_PROJECT` as `?project=`;
  `attach` / `ask` follow the SSE stream with a catch-up on every
  reconnect); `cli/` (one module per command group, listed in
  `docs/ARCHITECTURE.md`, "The CLI") stays thin.
- `event_bus.py` — SSE bus. **One SQLite file** (`ARCHBOT_DB_PATH`,
  `archbot.db`, WAL) holds everything: `store.py` — live state (jobs with
  query columns, review queue, the `settings` key → JSON table for pause /
  poll cursors / limit overrides / account state; `connect()` for every
  user); `eventstore/` — the factory event history (events, runs,
  outcomes, suggestions, …; online backup of the whole file) and `messages`,
  every job's conversation (agent steps + human messages, SSE `message`;
  dashboard / CLI messages and their answers never reach Jira — only the
  decisions they lead to (plan feedback at the gate, a PR revision, an
  approval or stop) leave a note there; ask mode =
  `ControlsPart.ui_ask`); `harness.py` — the projects' versioned file sets;
  `repos.py` — the `repos` table registry (Jira component name ↔
  `RepoConfig.key`; the DB is the source of truth, a project import only adds
  missing keys, `pool-sync` clones / fetches the registered repos).
- `metrics.py` / `observer.py` / `insights.py` / `learned_rules.py` / `replay.py` /
  `slack.py` —
  the learning side: the field metrics, the code-only night observer (and
  its bounded replay set of failed jobs), the intelligence loops into the
  suggestion inbox (`insights.py`) and the rule drafts for learnings (`learned_rules.py`) — **a rule is applied
  only after a regression replay** (`replay.py`: past failures re-run in
  dry-run against the candidate revision, judged in code; regression-free
  and catching a failure of its class, else nothing applied; `force` is
  explicit and recorded; each rule ends in `prevents: <class>`) —, the
  weekly retirement suggestions for applied rules (`learned_rules.retire_rules`),
  Slack alerts/threads/digest,
  mention/DM answers (the Assistant) and nightly channel notes.
- `slack_socket.py` — Slack via Socket Mode (outbound websocket, no
  inbound route): acks, reconnects, joins every public channel, records
  every message it can read (`slack_messages`; backfill of the instance's
  `[slack] backfill_days`, 30, after every connect and at once for a channel
  the bot is invited to, one run at a time), routes work-item thread replies
  as tracker comments.
- `intake.py` — a first look at new work another system filed into the
  tracker (profile `[intake] jql`, e.g. support tickets): one read-only
  look per issue, posted on it; nothing assigned or created.
- `knowledge.py` — the knowledge layer: the incremental read-only Confluence
  copy (profile `[knowledge]`), one map per repo (`mapper` role, only when
  HEAD moves; the nightly sync skips the maps when `[schedule] agents`
  leaves out `repo-maps`), the rendered folder per project (`knowledge_dir/<project>/`)
  its job agents read at `/knowledge` (`:ro`; the Assistant the root).
  No vector DB.
- `assistant.py` — the read-only Assistant (dashboard, `archbot ask`, Slack
  mentions) over `/knowledge`, its private `/factory` (jobs, conversations,
  Slack — never mounted for a job agent) and the repo clones; it only
  proposes actions, a human's confirm runs them via the job controls.
  `assistant_tools.py` gives each of its runs live tools — Jira search and
  issues, Confluence pages, issue proposals — as an MCP server on a per-run
  socket (mounted `:ro` for that run only, relayed by `tools_relay.py`):
  the bot's own clients answer, no tracker / wiki credential enters its
  container; a proposed issue is created only on a confirm, unassigned. The
  job roles that only read (technical analyst, planner, plan critic,
  reviewer) get the same server with the reads alone (`read_only`,
  engine `live_tools`); the write phases get none.
- Production: containers `archbot`, `scheduler`, `egress` with Docker Compose
  (`deploy/compose/`); CI (`.github/workflows/ci.yml`) builds the images,
  runs the tests and the simulation and lints, and deploys nothing; see
  `docs/DEPLOY.md`.
  The `scheduler` runs the nightly routine (`cli.service.scheduler`, one `archbot`
  subprocess per step, times from the instance's `[schedule]`; its `agents`
  — true, false or a list of `instance.AGENT_STEPS`: draft-rules, scan,
  slack-notes, oversee, insights, critical-review, repo-maps — picks the agent steps that run):
  backup, **housekeeping** (`housekeeping.py`: the worktrees, caches,
  held-back tests, screenshots and agent homes of jobs finished for
  `housekeeping_keep_days` — never with an open PR (asked of GitHub when no close was recorded), at the gate or live —,
  crashed replay scratch dirs, orphaned worktrees, stale
  `verify.base:*` settings; worktrees only through git in their pool clone,
  the pool clones never touched), observe, draft-rules, sweep,
  knowledge-sync, scan, slack-notes, oversee (the night overseer + the
  Assistant's memory compaction), assistant-render, digest; Mondays
  retro, insights and critical-review.

### The verification contract (do not weaken)
- **Code decides, the agent produces.** Verify results, review verdicts, diff
  and test-file analysis are computed by orchestrator code — never inferred
  from what the agent claims.
- **Reviewer runs in a FRESH session** (never `--resume` of the build session,
  never steered, in an agent home of its own — nothing the implementer wrote
  into its agent home reaches it, `engine.ROLE_HOMES`),
  read-only tools, three lenses: correctness incl. acceptance criteria,
  consistency with the repo, security; real defects only, each with
  file:line and why. It also returns a `<criteria>` verdict
  per acceptance criterion, parsed in code; `not_met` becomes a high finding
  that feeds the review fix round. Unresolved findings go into the PR body
  ("🔍 Self-review"); high-severity ones also posted to Jira. A reviewer run
  that fails (token ceiling, stuck, timeout, CLI error), returns nothing or
  answers without a valid verdict is **never OK** (and never steered): `Job.not_reviewed` holds the reason, and the PR body ("Not
  reviewed: …"), the completion comment and the outcome reason say so (the
  draft PR still opens).
- **Refute pass:** each high finding of the reviewer's OWN (at most
  `review_refute_max` per pass) gets one cheap fresh read-only check
  (reviewer role, low effort) answering `<verdict>confirmed|refuted</verdict>`
  + a reason, parsed in code. Only a refuted one skips the fix round; it is
  listed in the PR body as "refuted by a second check" with the reason. A
  failed or malformed check keeps the finding; `not_met` and the integrity
  findings computed in code are never refuted.
- **Anti reward-hacking:** the fix prompt forbids weakening/skipping/deleting
  tests, the write prompts offer the `<blocked>` exit instead of a forced
  change, the default `guidance.md` carries Anthropic's anti-hack sentence, and
  the orchestrator independently computes the change's test integrity in code
  (one pattern table, `verifier.INTEGRITY`): fix-turn test edits, deleted /
  renamed tests, new skip / only markers, fewer assertions, test config /
  fixture / CI / verify-script edits, process exits in non-test code —
  stamped ⚠️ on the PR and given to the reviewer as facts. A deleted or
  renamed test, a new skip (incl. `pytestmark`, `importorskip`, `skipIf` /
  `todo`) or a process exit in a conftest the plan / criteria do not name is a high finding for the review
  fix round. When existing tests changed, the base commit's tests run against
  the agent's source; the ones that now fail are reported, never a gate.
- **Dependency changes** (slopsquatting): from the same diff, code computes
  the direct dependencies the change adds, removes or re-versions in `package.json`
  (incl. `overrides` / `resolutions`), `pyproject.toml` (incl. poetry and
  `[tool.uv.sources]`), `requirements*.txt` / `requirements/*.txt` and
  `go.mod` (incl. `replace`), and a lockfile changed
  without its manifest (`verifier.dependency_changes`, `Job.dependency_changes`)
  — stamped 📦 on the PR, given to the reviewer as facts (needed? real?),
  recorded as a `security.dependency_changes` event. Never a gate, never a
  finding by itself, never refuted.
- **Separate test writer** (high-risk plans by default, policy `[flow]
  test_writer`): a fresh session writes the criteria's tests before the
  implementer, from the criteria, the plan's interfaces section and the code —
  never the implementer's work. Code checks its diff is test paths only and
  adds no credential, commits it, and moves a deterministic share of its new test modules
  (`hidden_test_share`) to a job-private dir no container mounts. Its visible
  files are read-only for the implementer (a changed one is a high finding);
  the held-back ones run after verify in a scratch copy, and a command that
  fails there while the visible run passed is a visible-vs-hidden gap — a high
  finding, stamped on the PR (with its output); the reviewer learns only which
  commands, never the output, since its findings feed the fix turn. Both are
  code facts, never refuted; the PR
  holds every test (a held-back test whose path the implementer wrote a file
  at joins next to it as `…_heldback…`, `verifier.heldback_path`, named in
  the PR body).

## Frontend conventions
- Off-white minimal aesthetic, light only (no dark theme); design tokens in
  `ui/app/globals.css`.
- **Routes live in the URL hash** (`useHashRoute`: project, view, section — a page's
  tab —, filter, repo, assistant thread, open job, its tab and its open
  stage). Eight pages: Overview,
  Approvals, Jobs, PRs, Assistant, Agents, Settings, Reports. Screens have
  no title block — the rail shows where you
  are; detail pages (the job page `JobPage`, the repo page) open with a
  `Breadcrumb` back to where they came from. No side sheets.
- **Pure SSE, no polling** — components fetch on mount + on `/api/events` events
  + on a reconnect (`onopen` after the first connect, the `reopen` channel of
  `ui/lib/events.ts`). No `setInterval`/`setTimeout` for data fetching.
- **All user-visible strings go through `t()`** (`useT()` from `ui/lib/i18n.tsx`,
  English + Turkish): dictionaries live in `ui/locales/` (`en.ts` is the key
  set, `tr.ts` is type-checked against it). Add a key to both for every new
  string; backend free text (reasons, errors, markdown) is shown as-is.
  A new language is one file + one line in `ui/locales/index.ts`
  (see `ui/locales/README.md`); no language code is hardcoded elsewhere.
- Static export (`output: 'export'`), served by the bot when `ARCHBOT_UI_DIR` is set.

## Dev
```
uv sync --extra dev            # backend deps, as pinned in uv.lock (update: uv lock --upgrade)
uv run pytest                  # tests
uv run archbot simulate        # offline end-to-end
cd ui && npm run build         # dashboard static export -> ui/out
```

Commits/PRs must be purely technical — no Claude/Anthropic attribution, no
session links.
