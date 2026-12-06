# Architecture

How archbot works internally. For setup see [DEPLOY.md](DEPLOY.md);
for settings see [CONFIG.md](CONFIG.md).

## Module map

| Module | Responsibility |
|---|---|
| `server.py` | The FastAPI app: `create_app` assembles it, `lifespan` starts and stops what runs behind it — the engine, the job queue, the poller (`poller.py`, the default way Jira and GitHub events enter) and the Slack socket (`slack_socket.py`, outbound — no Slack route). Serves `/health`, `/api/*` (the `api` package behind the token guard of `api/auth.py`: with `ARCHBOT_API_TOKEN` set every call — the SSE stream too — needs the bearer header or the session cookie, 401 otherwise; without a token only a loopback bind serves `/api`, any other answers 403; `ARCHBOT_API_OPEN` serves it with no sign-in on any bind, for a trusted network only, `archbot doctor` warns), the webhooks (`webhooks.py`) and the static dashboard at `/` when `ARCHBOT_UI_DIR` is set (answers over 1 KB gzipped — never the SSE stream —, the build's hashed `/_next/static/` assets cached as immutable). Resolves and caches the bot's own `accountId` at startup (`GET /myself`) so the webhook can filter out the bot's own comments. |
| `webhooks.py` | The three HMAC webhooks, all fail-closed (missing secret → 503, bad signature → 401, body over `max_webhook_body_bytes` → 413): `/webhook` (Jira Cloud, `JIRA_WEBHOOK_SECRET`), `/webhook/github` (`GITHUB_WEBHOOK_SECRET`), `/webhook/deploy` (`DEPLOY_WEBHOOK_SECRET`); the GitHub and deploy events are recorded once by their delivery id. `verify_signature` is the one signature check of all three. A handler verifies, parses (`jira_webhook.py` / `github_webhook.py`) and enqueues; the worker pool does the work. |
| `jira_webhook.py` | Checks the payload `timestamp` when present (replay protection; the HMAC signature over the raw body is checked by `webhooks.verify_signature`, the one check of all three webhooks), and classifies `jira:issue_updated` (an `assignee` changelog entry whose new value is the bot's own accountId), `jira:issue_created` (`fields.assignee` already the bot) and `comment_created` into a `TriggerEvent`. Either assignment path is gated on the issue being a **Sub-task**. The payload is only a trigger — the engine always re-reads the issue from REST before acting. |
| `poller.py` | The default event source — the bot needs no inbound route. Every `ARCHBOT_POLL_SECONDS` (default 60, 0 = off), one loop per source (a failing source never stops the other; errors are logged and retried next tick): **Jira** — a JQL search of the projects' `[tracker] project_keys` (their union, `Projects.tracker_keys`) for issues updated since the persisted cursor minus 3 minutes, never before the first poll's start (`floor`; relative minutes, so the bot account's time zone does not matter; at most 1000 issues a poll, a longer backlog continues after its last issue next time; a project key Jira refuses — a typo, a project the bot cannot see — is left out and shown as the source's last error, the others still polled; an issue unchanged since it was last read is not read again), then each changed issue's comments and, for sub-tasks, its changelog become webhook-shaped payloads for `jira_webhook.parse_event` (assignment on creation or by an `assignee` change, comments; the bot's own filtered there) → `TriggerEvent` → `EntryPart.handle`; a delivery is handled once the engine dispatched it to the end (`deliveries`: a re-delivery is skipped, one in flight too; a restart or a transient tracker error leaves it unhandled), and the cursor never passes an enqueued event that is not handled yet — its issue is read again each tick until it is; **GitHub** — every registered repo's PRs by latest update (paging stops at the cursor), diffed against a persisted snapshot of each open PR (head sha, draft, the ids of its submitted reviews — a review left pending keeps its id, so one submitted after a newer one is still new —, CI conclusion of the head) → the webhook's payloads for `github_webhook.parse` + `ingest`: `pull_request` opened / reopened / synchronize / ready_for_review / converted_to_draft / closed, `pull_request_review` submitted, `check_suite` completed once every check run of the head completed (a red head of a bot PR is checked again, so a green re-run reaches the shepherd). Reviews are read only for PRs that changed, check runs only for heads without a result; the full PR only for a close. A repo whose poll fails (e.g. one the credentials cannot reach) leaves the others polling: it is logged when it starts failing or its error changes and when it recovers, and shows as the source's last error; only every repo failing fails the tick. A GitHub event is handled once `GitHubEventsPart.handle_github` ran it to the end (`deliveries`); one recorded but cut short by a restart — the snapshot has moved past it — is resubmitted at the next start (`GitHubEventsPart._resubmit_github`: the last day's, never from before `github.durable_since`). Every derived event has a stable synthetic delivery id (`jira:comment:<id>`, `jira:changelog:<id>`, `jira:created:<id>`, `github:pr:…`, `github:review:<id>`, `github:ci:…`) — the event store's UNIQUE key — so overlapping windows and retried polls never fire twice (tracker events are deduped where `EntryPart.handle` records them). Cursors and snapshots live in the job store's `settings` (`poll.jira`, `poll.github.<owner/name>`); the very first start records them without emitting anything (no history replay), a restart resumes at the saved cursor. The Jira loop always runs: the keys are read on every tick, so a project created or edited later is polled without a restart; while no project lists a key it only moves the cursor (nothing replayed once one does). Last successful poll / last error per source: `/api/factory/health` → `poll`; a source failing for 15 minutes straight is a `poll_down` alert in every project's channel, once per outage, and again when it works. |
| `queue_worker.py` | Bounded async queue; `ARCHBOT_MAX_CONCURRENT_JOBS` workers. Routes tracker triggers to `EntryPart.handle`, GitHub events to `handle_github`, deploy notifications to `handle_deploy`. A tracker event whose issue is busy (`EngineCore.issue_busy`: an event holds or waits for its lock) waits in a task of its own, never in a worker — comments on a long-running issue do not stall the other issues' intake; stop cancels those (the poller reads them again). |
| `engine/` | The orchestrator state machine: one `Engine` composed of parts, one module each (see "The engine" below; the flow under "Job lifecycle"). One engine serves every project: `handle` (an issue's project from its jobs, else `Projects.for_issue` of the event's `issue_key`; an issue of no project → `tracker.unrouted`, ignored), `handle_github` / `handle_deploy` / the review queue (the repo's project), the dashboard controls, `recover_stuck` and `sweep_gates` (the job's project) enter `project_scope.scope`; repos, linked issues and the technical analyst's related repos stay in the project; the work queue, the global caps and the brakes are the installation's, per-repo caps each project's for its own repos; the per-job token ceiling does not apply to the instance's runs. |
| `tracker.py` | The `Tracker` Protocol the engine and the poller talk to (`get_issue`, `comments`, `changelog`, `post_comment`, `transition`, `log_work`, `set_field`, `search`, `create_issue`, `attach`, `upload_attachment`, `delete_attachment`, `download_file`, `me`) — structural typing, no inheritance needed. `jira_client.py` is the only production implementation; `simulation.RecordingTracker` is the test one. |
| `jira_client.py` | Jira Cloud REST client (Basic auth: bot email + API token). A 429 is retried for any call, a 5xx or a broken connection only for reads (GET, the search) — twice, a Retry-After honoured; what still fails is a `JiraError` with `transient`, and the engine's top-level guard then keeps every job's phase (an `archbot.tracker_unavailable` event) instead of failing the issue's jobs. Reads are always live; writes (`post_comment`, `transition`, `log_work`, `set_field`, `create_issue`, `upload_attachment`, `delete_attachment`) are dry-run gated. `upload_attachment` (a UI change's screenshots) is a multipart POST to `/rest/api/3/issue/{id}/attachments`, field `file`, with `X-Atlassian-Token: no-check` and its own multipart Content-Type (the client's JSON default would win otherwise), returning the attachment id; `delete_attachment` (`DELETE /rest/api/3/attachment/{id}`) removes one the bot uploaded (a revision's screenshots replace the earlier ones). `transition` finds the named workflow transition among those reachable from the issue's CURRENT status (Jira has no direct "set state" mutation) and refuses any `fields` that would set a human `assignee`. `attach` is a no-op — GitHub for Jira links PRs automatically by branch/commit key. |
| `adf.py` | The only module crossing the ADF (Atlassian Document Format) ↔ text boundary: `markdown_to_adf` for the bot's own comments (a constrained subset: paragraph, heading, bullet list, code block, link, bold, and a collapsible `:::expand <title>` … `:::` block → an ADF expand), `adf_to_text` for reading issue/comment bodies back (mentions → `@<accountId>`, images → `[image:<attachment id>]`, an expand → its title, then its text). |
| `repos.py` | The repo registry in the database's `repos` table (the source of truth; the dashboard edits it, `register_missing` adds the keys of a project import's pool as that project's). Repo keys are unique across the installation; every repo has a `project` (`for_project`, `project_of(key or owner/name)`; `adopt` gives repos registered in memory without one the first project). `parse_pool` reads a `pool.toml` (each repo at `<pool_dir>/<key>`), `pool_toml` writes repos as one (a project's export). `resolve_all(components, project)`: each Jira **component** name matched against a `RepoConfig.key` of the project, in order, deduped (the caller resolves component inheritance from the parent); no match and exactly one repo in the project ⇒ that repo; otherwise empty, and the engine picks the repo itself (`_pick_repos`: the repo keys the task's text names, else the repo picker) or, when nothing is picked, asks (via comment) for a component. |
| `job_worktrees.py` | Git worktrees cut from the latest base (`prepare` / `prepare_existing`), detached PR-head checkouts for the mandatory review (`prepare_review`) and read-only base snapshots for the analysis agents and the baseline verify (`prepare_snapshot`, optionally at a commit), per-repo guidance injection, the harness (active revision, `harness.py`) written per agent role (`apply_harness`: each role sees only its own skills / rules), `finalize` = commit + push (host-side git only). Each worktree's package cache (`job_cache_dir`, `<worktree>.cache`) is removed with it. |
| `git_ops.py` | Host git helpers. `assert_not_protected` guards every commit/push; no force-push, **no merge command exists**. `run_git` never runs a hook or an fsmonitor command (`-c core.hooksPath=/dev/null -c core.fsmonitor=false` on every call); a worktree added through it is tracked, and every later call there first checks its `.git` (`assert_worktree`: a regular file whose `gitdir:` is `<clone>/.git/worktrees/<name>` and points back) and runs without system / global config (`GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`). `build_branch_name` keeps the Jira key's case (GitHub for Jira's dev panel only recognizes an UPPERCASE key) and only slugifies the title. |
| `agent_runner.py` | `AgentRunner`, the engine's face to the agent and the top of the runner's chain of classes on the same `self` (on `AgentExecution`, which is on `AgentCommand`). One method per phase: `plan`, `tighten_plan`, `critique_plan` / `revise_plan` (the plan critic), `replan`, `technical_analysis` (a session of its own: the planner starts fresh from the written page), `write_tests` (the separate test writer: fresh session, write tools, container only), `implement`, `fix`, `review_diff`, `refute_finding` (the refute pass: reviewer role, fresh read-only session, low effort), `screenshots` (the screenshotter: fresh session, write tools, container only, in a scratch snapshot on the job's cache, the only command that mounts `/shots`), `revise`, `reply`, `steer`, `ask`, plus `analyst` for the intelligence loops and `assistant` (the only command that mounts `/factory`). The active harness revision's guidance is prepended to every system prompt (adaptive effort where the role's `agents.toml` sets none, `choose_effort`); per-phase tool allow/deny lists, steering resume. |
| `agent_execution.py` | Running a command and accounting for it: `AgentExecution`, on `AgentCommand`. A run is on the host or in a Docker container (`openai` in a container only); write phases refuse to run outside a container. Each run picks an account from the pool (`accounts.py`); a limit error is repeated once on the next account, and the sandbox env carries exactly the chosen account's credential under the variable the runtime's executable reads for its kind (`container.agent_credential`: `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` on `openai`; `--max-budget-usd` only for a Claude API key). Env scrubbing, `RunHandle` interrupts; every stream-json event becomes conversation messages (`stream_messages` → `RunHandle.on_message`, same parser for host and container), and each result carries the revision it was built from (`runs.harness_rev`). `StuckDetector` (`agent_stream.py`) stops a run on the stream — the same tool call failing with the same output 3 times in a row, or the role's `max_tokens` passed — as `stuck: <reason>` (never repeated on another account). The stream protocol is `agent_stream.py`, the process `agent_process.py`. |
| `agent_command.py` | The command of an agent run: `AgentCommand`, the lowest class of the runner's chain, holds the runner's construction and builds the argv of the agent runtime's executable (`runtimes.py`): `claude -p --output-format stream-json`, or `archbot-agent` with the same argv on the `openai` runtime, wrapped in the sandbox container's `docker run` in container mode (`_container_wrap`). Per-role model / effort come from the active harness revision's `agents.toml`; a `--session-id` is set up front (a fresh uuid, so an interrupted run's session is known). The knowledge folder a run mounts is its project's `knowledge_dir/<project>`; the instance's runs (the Assistant, the `slack` role) get the root. Every run gets its role's `--max-turns` (`agents.toml` `max_turns`, else `agent_roles.DEFAULT_MAX_TURNS`). The sandbox boundary is `container.py`. |
| `container.py` | The sandbox boundary of every subprocess that runs an agent or repository code: its environment (`scrubbed_env`: the allow-list plus exactly one credential, the chosen account's under its runtime's variable, `agent_credential`; none without an account, as for verify and smoke commands) and, in a container, its `docker run` argv (`container_run_argv`: sandbox mounts, the worktree's own package cache or — baseline only — the shared one, user, egress proxy env, hardening flags, read-only root and caps; a credential by name only), shared by the runner and the verifier. `docker_kill` / `kill_group` stop such a process; `kill_orphan_sandboxes` kills the sandbox containers an owner left running, `sandbox_subnets` reads the sandbox network's subnets. |
| `agent_stream.py` | The CLI's stream-json protocol as pure code (no process, no I/O): an event becomes conversation messages (`stream_messages`) and progress steps (`event_to_steps`), the final `result` event an `AgentResult` with its usage and model (`parse_result`, `result_usage`, `top_model`). `StuckDetector` watches a run for a loop or its role's token cap (`STUCK`, `is_stuck`); `AnswerSink` records an answer run's final text once. |
| `agent_process.py` | One agent process: `start`, the prompt on its stdin (`write_prompt`), its events and stderr (`read_events`, `read_stderr`), `stop`; and `RunHandle`, which another task uses to interrupt a live run (SIGINT first, a kill after a grace period), with the run's `run_id` and its conversation sink (`on_message`). |
| `runtimes.py` | The agent runtimes as data (`Runtime`: `name`; `title`, how texts name its accounts; `exe`, the executable in the sandbox image; `credentials`, credential kind → the variable the executable reads, in selection order, with `label_vars` giving `a1` / `a2` / `a3` as the variable, `_2`, `_3`; `env`, the non-secret variables passed to the container by name; `sessions`, the transcript glob in the runtime home; `models`, the Assistant's picks; `container_only`; `model_required`): `CLAUDE`, `OPENAI`, `RUNTIMES`, `get(name)` (an unknown name raises, naming the known ones). The installation's is `settings.runtime` (`ARCHBOT_AGENT_RUNTIME`); see "Agent runtimes". |
| `agent_cli.py` | `archbot-agent`, the `openai` runtime's executable (experimental): a stand-in for the `claude` CLI as the runner calls it, over an OpenAI-compatible chat-completions API, with its own tool permission checks. Standard library only, Python 3.11; the sandbox image installs it as `/usr/local/bin/archbot-agent`; the service imports only its `DEFAULT_BASE_URL` (`openai_base_url`'s default). See "Agent runtimes". |
| `verifier.py` | Deterministic VERIFY gate: runs `RepoConfig.verify` commands in the worktree (host subprocess or `docker run` with the sandbox mounts), scrubbed env without an agent credential, empty stdin, the change's paths in `ARCHBOT_CHANGED_FILES`, per-command timeout, a failing command re-run `verify_flake_retries` times before it counts; fail-fast except past `known_failing` (the base commit's failures), `keep_going` for the base-commit run. Tails/collapses/caps the output in code; test-edit snapshots for the guard; the test-integrity table (`INTEGRITY`), its flags over the change's diff, the high-finding rule, and the base-tests run's trigger and overlay; the dependency changes over the same diff (`dependency_changes`); the test writer's held-back split (`hidden_split`) and the host-side copies of those tests (`copy_files`). |
| `system_prompts.py` | What each role is told once: the phase, Assistant and second-check system prompts (mechanics only; the agent's global guidance comes from the harness) and the contracts they embed (questions, the screenshotter's blocked exit, escalate, screenshot limits, the live-tools note, the knowledge folder's pointer / index). |
| `prompts.py` | The prompt of one run, built from its task: one `build_*` function per phase, the issue block and the plan sections they share. Untrusted issue/comment text is tag-neutralized (`_untrusted`); the write phases' `<blocked>` exit is `_blocked_contract`. |
| `profile.py` | The project profile's model and parsing (`profile.toml`): tracker transition names, approval words, tier triggers, custom field ids, reply language, `[tracker] project_keys`, `[slack]` (the alert channel and its alert kinds), `[privacy]`, `[pr]` (labels, the template's path, `ui_paths`, `screenshots`, `screenshot_note`), `[knowledge]`, `[intake]`, with `[messages]` and the analysis format as members; `parse_profile(texts)` (from a revision's `profile.toml` + `analysis-format.toml`); `render_pr_body`; `MISPLACED` (with `policy.MISPLACED`): keys that belong in the instance, refused in a project's files naming where they belong. The package itself carries no organization data — `tests/test_profile.py` enforces it. |
| `profile_messages.py` | `[messages]`: `MessagesProfile`, the text of the plan, questions, completion, revision and merge-proposal comments, the alerts and the failure reasons, English defaults (a template may use only its default's placeholders); `english(key, **fields)` fills a default in for the texts code reads back. |
| `analysis_format.py` | `analysis-format.toml`: `AnalysisFormat` (space, page title suffixes, required headings and table columns of the business and technical analysis pages). |
| `agent_roles.py` | The agent roles: `PROJECT_ROLES` (a project's `agents.toml`), `INSTANCE_ROLES` = `assistant`, `slack` (the instance's), `ROLE_FACTS` (what each role is), `DEFAULT_MAX_TURNS`, `AgentProfile` (`[agents.<role>]`: model, effort, harness entries, limits) and `parse_agents(text, roles)`. |
| `instance.py` | `instance.toml`: `InstanceConfig` / `parse_instance` (display name, timezone, `[origins]` (`OriginsProfile`), `[slack]` recording and masking (`InstanceSlack`) — every built-in class by default —, `[schedule]` (`ScheduleConfig`: `nightly_at`, `refresh_hours`, `agents` — true, false or a list of `AGENT_STEPS`), global `[limits]`, `[accounts]`, `[replay]`). |
| `harness.py` | A project's file set in the database (`harness_revisions`, column `project`): the config files `profile.toml`, `policy.toml`, `analysis-format.toml` and the harness — `guidance.md` (prepended to every phase), `pr-template.md`, `agents.toml` (`[agents.<role>]`: model, escalation model, effort, skills, rules), `rules/*.md`, `skills/<name>/**`, `repos/<key>.md` (a repository's CLAUDE.md). Every change is an append-only full snapshot (author, reason); per project the highest rev is active, rollback = a new revision with old files; every query is filtered by the project (another project's revision is unknown). `active()` checks the highest rev per call and parses a revision once — `Revision.profile`, `.policy`, `.agents` — so changes apply from the next read without a restart (in every process on the file). Writes are validated as a whole (`validate(files, kind)` → `Config`: path safety, text suffixes, allowed names, profile / policy / analysis format, template placeholders, `agents.toml` roles / fields / referenced skills and rules; kind `instance`: only `instance.toml`, `guidance.md`, `agents.toml`; a project's `[tracker] project_keys` that another project lists are refused), done in one `BEGIN IMMEDIATE` transaction; a no-op creates no revision. The reserved key `instance` is the installation's own file set (`Revision.instance`; `.profile` / `.policy` are a project's). History, file at rev, per-path unified diff. `read_dir` / `write_dir`: a profile directory (config files at its root, the rest under `harness/`; an instance directory's three files flat) ↔ a snapshot. |
| `projects.py` | `Projects(db, seed_dir, instance_dir)`, or `Projects.open(settings)` over the settings' database and directories — a process builds its registry where it starts and hands it on: `create_app` (`app.state.projects`, read by the API through `projects_of(request)`) to the engine, the poller, the Slack socket and its own tracker client; the engine (`engine.projects`) to its runner, worktree sandbox and tracker clients; a CLI command builds its own. A collaborator built without one opens its own over the same database (every read asks the database, so they agree): `keys()` (the projects, `instance` aside), `get(key)` → its `Harness` (`instance` too), `instance()`, `current()` (the file set in scope, else the only project), `project()` (the project in scope; none or `instance` in scope: the only one) — with several projects and none in scope both raise `ProjectScopeError` (fail closed; the API answers 400 "`project` is required"), `for_issue(key)` (the project whose `[tracker] project_keys` holds the issue key's prefix; none: the only project when there is one, else None), `create(key, name, author)` (rev 1 from `archbot/default_profile/` with `name` set; key `KEY_RE`, `instance` reserved), `import_files` (one revision + the pool's missing repos registered as the project's), `export(key, rev)`. The scope (`project_scope.py`) sets the file set the readers work in; the Assistant's and the `slack` role's runs work under `instance` (its guidance, its `[agents.*]`, its revision on the run). Prepares the table once per process: an empty one is seeded from `ARCHBOT_PROFILE_DIR` (the project keyed by its profile's `name`, rev 1, author `seed`), a missing instance from `ARCHBOT_INSTANCE_DIR` (else `archbot/default_instance/`). `current()` is the scoped file set, `profile` / `policy` the project's, `instance_config` the instance's `instance.toml`, `tracker_keys()` the projects' `[tracker] project_keys`, each once (they and the engine's `profile`, `policy`, `instance`, approval regex, privacy rules read the active revision on every access). |
| `project_scope.py` | The project scope: `scope(key)` (a ContextVar context manager the entry points enter), `scoped()` (the key in scope), `INSTANCE` (the installation's own key) and `ProjectScopeError`. Imports nothing of the package, so the job store, the harness and the projects all read it. |
| `atlassian.py` | `AtlassianClient`, the base of `JiraClient` and `ConfluenceClient`: the HTTP client on the site (`jira_base_url`) with the bot's Basic auth (`async with`; a client passed in stays the caller's) and the dry-run guard of every write. |
| `confluence_client.py` | Confluence Cloud client on the Jira site and credential: `get_page` (v2, storage body), `find_page` (CQL by space + title), `space` / `space_pages` (v2 listing without bodies, cursor-paginated, next links only on the site's own API path), dry-run gated `create_page` / `update_page` (version + 1). A 429 waits its `Retry-After` (capped at 60 s, four retries). `page_id_from_url` accepts only the site's own host (no SSRF); tiny links are not resolved. |
| `knowledge.py` | The knowledge layer (table `knowledge`, folder `knowledge_dir`): the incremental Confluence copy of the projects' `[knowledge]` spaces (each space once), one map per repo (its project's `mapper` role, regenerated when the default-branch HEAD moves), the rendered read-only folder per project (`<project>/INDEX.md`, `repos/`, `confluence/`; a root `INDEX.md` of the projects) its job agents read at `/knowledge` (the Assistant the root); the repo maps only when the routine's `repo-maps` step runs (`[schedule] agents`). Details below. |
| `files.py` | File helpers of the rendered folders (the knowledge folder, the Assistant's private one): `safe_name` (one path segment) and `write_if_changed` (an atomic write, skipped when the file already holds the text). |
| `assistant.py` | The Assistant, the shared intelligence (details below): threads (`assistant_threads`, one agent session each, one run at a time), its private folder (`assistant_dir`: `FACTORY.md`, `jobs/`, `slack/`, rendered incrementally, mounted at `/factory` for this role only), the live status snapshot, the `assistant` role's runs (read-only, resumed per thread, accounted as `runs` phase `assistant` without a job), and its proposed actions — parsed and validated in code, kept `pending`, executed only by a confirm call through the dashboard's job controls. |
| `assistant_tools.py` | The Assistant's live tools (`jira_search`, `jira_issue`, `confluence_page`, `propose_issue`) as one run's MCP server on a Unix socket (`ToolServer`; `read_only` for the job roles that only read): the bot's own clients answer, no credential enters the container. Details under "Assistant". |
| `tools_relay.py` | `archbot-tools`, the MCP server process in the Assistant's container: relays the CLI's stdio JSON-RPC to the run's tools socket. Standard library only. |
| `confluence_storage.py` | The only module crossing the Confluence storage-format boundary (stdlib `html.parser`): `storage_to_sections` (h1..h3 sections, table cell text; `details`/`expand` macros skipped — `keep_expand=True` keeps an expand body under its title, used by the knowledge copy —, status macros as their title), `storage_to_text`, `markdown_to_storage`. |
| `analysis.py` | Parses business / technical analysis pages with the profile's `analysis-format.toml` (columns matched by header name) into acceptance criteria, open questions, the criterion→test map and sub-task proposals; `validate_business` / `validate_technical` return problem lists computed in code; `criteria_block` renders the criteria for prompts. |
| `attachments.py` | Inline issue screenshots for the agent: Jira attachment downloads need the bot's own Basic-auth credential, which the credential-scrubbed agent never holds, so they are downloaded host-side into `<worktree>/.arch-bot/attachments` (git-excluded, never in a PR), and the issue text is rewritten to the local paths with an `<images>` Read hint. Host-allowlisted (the site's own host + `api.media.atlassian.com`, no SSRF), ≤5 images, ≤8 MB each; a failed download leaves its `[image:<id>]` placeholder as-is — the flow never blocks on a picture. |
| `github.py` | `gh` wrapper: PR creation (a draft unless the project's `[pr] draft` is false; an OPEN PR of the branch is reused — `existing_pr_url`; a closed one never stands in), failed CI logs, combined check state, PR info / review comments, posting reviews and PR comments, recent merged PRs, a PR's files (the job page's Changes), one compare (the finding resolution at merge), the PRs' states in one GraphQL query per owner (`pr_states`: the PR list, housekeeping), and the poller's REST reads (PR list by update, one PR, reviews, check runs, commit author). |
| `github_auth.py` | GitHub App credentials: finds the installation per repository owner and mints a short-lived installation token (RS256 JWT) per owner, handed to git / gh through the environment only. Not configured → the host's own credentials. |
| `store.py` | The live state in the one SQLite database (schema below): jobs (Job JSON + query columns, `project` among them — `save()` fills a job without one from the scope, `list_all(project=)`), the review queue, `settings` (get / set / delete / list-by-prefix of JSON values) and the `repos` table; `connect()` opens the file (WAL, busy timeout) for every user. |
| `redact.py` | Privacy masking (a project's `[privacy]`; the instance's `[slack]` mask for Slack texts): secrets and personal data out of every issue/comment text before an agent reads it; invisible Unicode (zero-width, bidi controls, tag characters) is stripped first, whatever the rules (the engine records `security.invisible_unicode` for tracker texts). |
| `policy.py` | Factory policy from the project's `policy.toml` (`parse_policy`): path globs → risk class, `[[risk.high_content]]` rules (`ContentRule`: `paths`, `patterns`, `ignore_after`; `content_risks` over a change's added lines → high, whatever the path's class), approval-required classes, the project's limits (`max_diff_lines`, `max_files`, `max_tokens_per_job`, per-repo caps `[limits.repo.<key>]`), implementer-forbidden paths, path prediction from plan text (`paths_in_text`: a code-formatted directory also stands for what goes inside it), the analysis gates and when the plan critic and the separate test writer run (`[flow]`, `needs_plan_critic` / `needs_test_writer`), the intelligence loops' switches (`[insights]`). The instance-wide models live here too — `GlobalLimits` (the instance's `[limits]`: agent-PR / review caps, daily token ceiling) and `Accounts` (its `[accounts]` switch points) —; `MISPLACED` refuses them in a project's `policy.toml`. Pure functions; `CapacityPart._job_blocked` / `brakes` (admission) and `PolicyGatePart._policy_gate` (finished diff, against the job's base commit — renames as old + new path, `-diff` / binary-looking code files counted from their blobs, a `.gitattributes` edit always high risk) act on them. |
| `limits.py` | The work caps (agent PRs open / per day / per week, reviews per day / week; global from the instance's `[limits]` (`global_caps`), per repo from the project's `[limits.repo.<key>]`), runtime overrides (`settings` `limit:<scope>:<key>`), the instance-timezone day / week windows, and the usage counters computed from the event and job stores — reservations included. No queues of its own: the engine owns them. |
| `accounts.py` | The account pool of the selected runtime (`AccountPool(instance, runtime, …)`, its credentials only): on `claude` `a1` = `CLAUDE_CODE_OAUTH_TOKEN` (kind `oauth`) or `ANTHROPIC_API_KEY` (kind `api-key`; the token wins when both are set), on `openai` `OPENAI_API_KEY` (kind `openai`), `a2` / `a3` = the same with `_2` / `_3`; per-run selection in label order, `[accounts]` switch points on the utilization the CLI reports per run (`claude` only) (`rate_limit_event`, snapshot in the setting `account:<label>:limits`), limit-error detection → cool-down (setting `account:<label>:cooling`; on another runtime both keys are `account:<runtime>:<label>:…`, so a switch inherits nothing) and one retry on the next account; `blocked()` is the brake when none is left (`all_unavailable(runtime)`: "all Claude accounts are at their limit", "all OpenAI-compatible accounts …"). Every account event also goes to `on_event` (the engine's `account_limit` Slack alert on a switch point or a cool-down, naming the runtime's accounts). `GET /api/accounts` (with the pool's `runtime`) adds per 5-hour / 7-day window the bot's own tokens (`own_tokens`, from its `runs` rows) next to the subscription-wide utilization. Labels and kinds only in events, logs and the API. |
| `technical_analysis.py` | The analysis gates before planning (policy `[flow]`): gate 0 (`require_business_analysis`) — a business analysis (human work) with criteria and no open question; the technical analysis (`technical_analysis` = `agent` / `human` / `off`, default off) — an existing page, or (`agent`) the technical analyst writes it now on a base snapshot of the main repo plus its related repos (extra repos on request, escalation model), validated in code, published under the owner's work page and linked on the item; `human` closes the gate until a page exists. The analyst runs in a session of its own (the job's build session id is restored afterwards): the planner starts fresh and reads the written page through the work package, not the analyst's exploration. |
| `backfill.py` | `archbot backfill --days N`: the registered repos' PR history from GitHub as the webhook's event shapes (opened / a synchronize per later commit / reviews / closed-merged, real timestamps, origins; `--days` default 30), idempotent — the metrics baseline. |
| `slack.py` | Slack: on with both tokens (`enabled`); `cfg` is the project's `[slack]` (alert channel, alerts — no channel, no alerts), `workspace` the instance's (recording, masking, `digest_channel`). Alerts by kind (incl. `account_limit`, sent to every project's channel), one thread per work item (event store `slack_threads`), tracker comments mirrored under it, replies under the bot's own messages routed like tracker comments (or answered by the `slack` role), a mention or DM answered by the Assistant in its Slack thread (`answer_mention`; its proposals listed as text, confirmable only in the dashboard), the user/channel name directory, daily digest file (the instance's `digest_channel`), nightly notes per channel and day (`write_notes`) with their actionable items as suggestions of kind `slack`; the `slack` role runs under the `instance` scope. Every Slack text is masked by the instance's `[slack].mask` (`SlackHub.mask`, independent of `[privacy]`; `render` masks its lines) before a model or a rendered file sees it — the recorded rows stay raw; answers never act. |
| `slack_socket.py` | Slack Socket Mode: `apps.connections.open` (`SLACK_APP_TOKEN`) → an outbound websocket; every envelope acked by id on arrival, its event processed off the receive loop (queue + worker); a dropped connection reopened with capped backoff, a `disconnect` at once. After each `hello`: joins every public, non-archived, non-ignored channel (`conversations.list` + `conversations.join`, `dry_run` only logs) — and new ones on `channel_created` — then backfills the instance's `[slack].backfill_days` (30; 0 = none) per channel it is in (`conversations.history` / `.replies` — threads rooted before the window keep their in-window replies —, `Retry-After` honoured, progress in the `slack.backfill` setting); an invite (the bot's own `channel_join`) backfills that channel at once; one backfill runs at a time. Records every message (`slack_messages`: edits update, a delete marks it and drops its text and files' text; a live message's readable files get their text in `files` — `slack_files.py`: text-like, docx, PDF, capped, never on disk, also in `dry_run`; the bot's own and ignored channels left out), routes replies in the bot's threads (work item → tracker comment + `COMMENT_MENTION`; digest / suggestion → answer), answers mentions and DMs. Actions dedup on `slack:<event_id>`. Status under `slack` in `/api/factory/health`. |
| `slack_files.py` | The text of a file shared in Slack: text-like files, `.docx` (the document XML) and PDF (`pypdf`); at most 10 MB downloaded and 200 000 characters kept, handled in memory, never written to disk; anything else keeps its metadata only. |
| `intake.py` | A first look at new work another system filed into the tracker: every issue a project's `[intake] jql` names (e.g. support tickets a platform transferred into Jira, by the field it fills), created in the last `since_days`, gets ONE read-only look (at most `per_day` a day) by the deep-analyst role — its live tools for similar issues and open work, the repositories of the issue's components mounted read-only (none: the project's clones, as the Assistant reads them) plus the knowledge folder's maps — and the look (summary, similar work, where it likely lives, open questions, draft acceptance criteria, size) is posted once on the issue (the bot's comment, `[messages] intake_title` / `intake_note`, mentioning nobody). Nothing is assigned, created or changed. Every 15 minutes in the server (`ServingPart._intake_loop`), per project; once per issue (`intake:<key>` setting), under the brakes; `archbot.intake` events. Off without a `jql`. `pick_repos` (the repo picker): for a sub-task assigned to the bot that no component places and whose text names no repo key, one low-effort read-only look by the same role at the sub-task's and its parent's title / description, the project's clones and the maps; it answers `<repos>key, …</repos>` and `<why>…</why>`, and code keeps only the project's keys (`insight:repo-pick-<KEY>` job). `POST /api/factory/intake/<KEY>/preview`: the same look at any issue of a project, returned and never posted (not counted against `per_day`) — to see what the intake would write before turning it on. `post_candidates` (nightly in `archbot sweep`, `[intake] candidates_jql`, empty = off): the sub-tasks a person could hand to the bot — the query's hits whose repository has verify commands and whose parent links a business analysis — listed in the project's Slack channel; nothing assigned. |
| `insights.py` | Intelligence loops into the suggestion inbox: nightly technical scan of all open issues (scanner role), deep analysis on request (deep_analyst, read-only repo snapshots, daily cap), weekly insights (insight role); accept → tracker issue / wiki page, dismiss. Findings parsed and cleaned in code (`analyst_findings.py`), each with a Jira-ready draft (title + markdown description, in the profile's language; `evidence.draft`, refined by a deep dive, malformed ones dropped) that accept files as the issue (without a draft: its title, its report or summary and the evidence). Every loop runs per project in its scope (`archbot scan` / `insights` loop over the projects; loop job ids `insight:<name>@<project>`; suggestions carry the project, NULL = the installation's, e.g. Slack notes); a deep dive and an acceptance run in the item's project (none: the first project). |
| `learned_rules.py` | The life of a learned rule, per project. Rule drafts (`draft_rules`, insight role, low effort, nightly after the observer): a proposed learning → a short rule + its `rules/<name>.md` (parsed in code); `apply_learning` replays past failures against the candidate revision first (`replay.py`) and only when that is regression-free and catches a failure of the learning's class appends it — with a `prevents: <class>` line — as a harness revision authored `learning:<id>` and marks the learning `merged` (`force`: without the replay, said in the revision's reason). Rule retirement (`retire_rules`, weekly in `archbot insights`, code only): a rule no role loads, or one whose failure class did not get rarer per job since it was applied (enough days and jobs only), becomes a `rule_retire` suggestion. A draft and its application run in the learning's project (none: the first project, `insights.item_project`); `archbot draft-rules` loops over the projects. Imports `insights` (`item_project`), never the reverse. |
| `analyst_findings.py` | The findings answer of an analyst run (the scanner, the weekly insight, the night overseer, the Slack channel notes): the `<findings>` JSON array the agent is asked for, each item with a Jira-ready draft (`DRAFT_CONTRACT`), and its parsing in code (`parse_findings`: the block's array or the answer's last fenced one; unknown issue keys / repos dropped, kind and severity normalised, a malformed draft dropped, `clean_draft`); `evidence`, what a suggestion stores of a finding. Imports nothing of the package; `insights.py` and `slack.py` both read it. |
| `analyst_run.py` | One run of the factory's own loops (the intelligence loops, the repo maps, the Slack answers and notes, the intake, the Assistant's memory compaction): its loop job (`loop_job`), its scratch working directory (`workdir`) and the run (`run`), recorded like every agent run. |
| `observer.py` | Night observer over the event store, code only: failure classes (incl. `stuck`), learnings (each with the project most of its jobs belong to), the replay set (failed jobs with an issue snapshot and a base commit, the newest per class, bounded by the instance's `[replay]`), work candidates (capped, no self-generated ones), markdown report, heartbeat. |
| `replay.py` | The regression replay before a learned rule is applied: a sample of the replay set (the newest of the learning's class, the still-failing first, plus a few others, the regression guards first) driven one at a time through a scratch engine like `local-run` — dry-run, recording tracker, a scratch database holding only the candidate revision and the instance's files, a shared clone of the pool repo whose `origin/<base>` is the job's base commit, own worktrees and agent homes under `<workspaces_root>/_replay/`, removed afterwards; a plan held at the gate is approved once. The scratch engines draw from the live account pool (cool-downs and utilization are the installation's), and each replayed job's tokens are recorded as a `scratch_spend` row the live daily token ceiling counts. Pass per job in code: the change reached finalize (verify green, policy gate passed) and the criteria verdict is not `fail`. The gate: no job that passed under the active harness fails now, and a job of the class that failed passes now. |
| `housekeeping.py` | `archbot housekeeping [--dry-run]` (nightly, right after the backup): removes what a finished job left — its kept worktree (`git_ops.remove_worktree` in its pool clone, never a bare delete), the worktree's `.cache`, its `_hidden-tests/<job>`, its `_shots/<job>` and its agent homes (`<job>` and the roles' own: `<job>.tester`, `.reviewer`, `.shots` — `engine.ROLE_HOMES`) — once the job is `done` / `error`, not updated for `housekeeping_keep_days` and, with a PR, the PR's close (`github.pull_request.closed` in the event store, not reopened since) is as old; a PR without a recorded close counts as open unless GitHub (`pr_states`, bounded to those jobs) reports it merged / closed that long ago — the missed close is then recorded as the event path would, and GitHub being unreachable keeps the job —, and an issue's jobs wait for its last one. Also the `_replay/*` scratch dirs a crash left (a day old), `verify.base:*` settings that old whose sha is no unfinished job's base, and orphans under `<workspaces_root>/<registered repo>/` no job references (`<branch prefix>*` worktrees, `snapshot-*`, `*.cache`). Never a pool clone or anything inside / around one, never another directory. One logged summary and one `archbot.housekeeping` event per run, with the free space of the data and the root disk (`engine.capacity.disk_paths`; also in `/api/factory/health` → `disk`) — under 10% free afterwards is a `disk_low` alert. |
| `workpackage.py` | Work package compiler, run once per issue at plan time: the harness (active revision) and repo guidance (named), the parent's business/technical analysis pages (link field or title lookup, parsed with `analysis-format.toml` — criteria with ids, open questions, test map; a sub-task whose title or description names some of the parent's criterion ids — e.g. when the sub-tasks are created with the criterion ids in their text — gets only those as its `<acceptance_criteria>`, with a line naming the siblings' ones, and its own technical analysis is validated against them: `analysis.own_criteria`), each repo's recent merged PRs and recent factory failures, recent deploys/incidents, and the related work picked in code (`_related`, manifest `related`): the parent's other sub-tasks, each repo's 15 latest open PRs with their files, the open scan / insight suggestions naming the issue or its parent (and up to 3 per repo), the latest 5 Slack channel messages of 30 days naming the issue or its parent (never a DM or an ignored channel) — the planner names an overlap under Risks, the plan critic reports an unreconciled one as a gap. Stored on the jobs, re-attached to the issue every phase (`<acceptance_criteria>` / `<work_package>` blocks), and its manifest is written on every `runs` row. Criterion coverage = ids named in the lines the change adds to test files. Every source is best-effort. |
| `eventstore/` | Factory event store (its tables in the one database file), one `EventStore` composed of parts, one module each: `events.py` (events, deliveries), `runs.py` (runs, token accounting), `conversations.py` (messages, Assistant threads), `learning.py` (outcomes, candidates, learnings, replay set, suggestions), `slack_archive.py`, `knowledge_items.py`, `upkeep.py` (retention, backup), over `base.py` (the connection) and `schema.py` (the schema). Its tables: `events` (source, kind, origin, delivery id UNIQUE), `deliveries` (the deliveries the engine handled to the end), `runs` (one per agent call: usage, account label, the harness revision, the context manifest, prompts and output, `run_id`), `messages` (every job's conversation and every Assistant thread, see Conversations and Assistant), `assistant_threads`, `job_outcomes` (one row per attempt — a retried job keeps its earlier ones: outcome, tier, risk class, verify first-pass, review verdict, review findings / refuted / fixed / unresolved, test edits, diff size, criteria coverage, criteria verdict), `work_candidates`, `learnings` (+ the drafted rule, the revision that applied it, its project, its last replay), `replay_set` (the observer's replayable failed jobs: issue snapshot, repo, base branch and commit, failure class, the verdict under the active harness), `suggestions` (the inbox; `project`, NULL = the installation's), `slack_threads`, `slack_messages` / `slack_directory` / `slack_notes` (Slack), `knowledge` (the Confluence copy and the repo maps, `knowledge.py`), `scratch_spend` (the tokens of replay jobs, whose runs live in a scratch database; read only by `tokens_since`). Online backup (of the whole file) and retention (event payloads dropped, conversation messages deleted) live here. Engine writes are best-effort — a recording failure never fails a job. |
| `github_webhook.py` | `/webhook/github`: HMAC (`X-Hub-Signature-256`, `webhooks.verify_signature`), PR / review / CI events classified into a `GitHubEvent` with origin agent / human / tool; `ingest` records it once per delivery id, then queues it to `GitHubEventsPart.handle_github` — the poller goes through the same `parse` + `ingest`. |
| `metrics.py` | The factory metrics computed by code from the event store: the factory's own (PR lead time, first-pass verify, human correction, AC coverage, CI red rate, tokens per merged PR, size/unreviewed merges, …) and the field's (merge rate, reverts, rework, agent time vs review wait, cost per merged / closed PR, review findings resolved by merge), split by origin (agent / human / tool), by risk class and by the harness revision of each attempt's last run (`by_rev`: did a rule help?) for job outcomes, by size band (0-100 / 101-400 / 401+ changed lines) and tier for the agent-PR metrics and by severity for the finding resolution; and per phase/model the run pass rate and cost per run (`runs`), for routing roles to models. A metric whose signal is not recorded is `null` with a note naming the missing signal — never estimated. `loop_closed` checks the "loop is closed" definition. `retro`, the weekly retro: these metrics with the observer's report over the same window, its learnings, the open rule retirement suggestions (`learned_rules.retire_rules`) and the open work candidates (`archbot retro`). Exposed as `archbot metrics [--days N] [--markdown]` and `GET /api/factory/metrics?days=N`. |
| `event_bus.py` | In-process SSE bus for the dashboard. |
| `api/` | Everything under `/api`, for the dashboard and the CLI: one module per resource with its own router, behind the token guard (`api/auth.py`); never on a public route. The modules under "The API" below, the endpoints under "Dashboard API + SSE". |
| `config.py` | Pydantic settings, `ARCHBOT_` prefix ([CONFIG.md](CONFIG.md)): the environment and what follows from it only — the configuration held in the database is read through `projects.Projects`, and of the package it imports `agent_cli` and `runtimes` alone (`tests/test_imports.py`, which also keeps the package's import graph free of cycles, imports inside functions and under `TYPE_CHECKING` included); `runtime` (the agent runtime, `runtimes.get(agent_runtime)`), `agent_model` (the default model of a run: `openai_model` on `openai`, else `claude_model`) and `runtime_env` (the runtime's non-secret variables with their values: `OPENAI_BASE_URL`, `OPENAI_MODEL` on `openai`). |
| `models.py` | The domain models: `Job` (a job's whole state — the job store's JSON, see Data model), `Phase`, `TriggerEvent` / `TriggerKind` (a tracker change or a platform message: `origin`, `approval`, `after_step`, `delivery_id`), `GitHubEvent`, `DeployEvent`, `IssueContext`, the usage records (`RunUsage`, `JobUsage`), `IntegrityFlag`, `DependencyChange`, `Screenshot`, `AgentResult`, `SandboxResult`. |
| `simulation.py` / `factory_demo.py` | Offline end-to-end harnesses: `simulate` (the classic flow) and `simulate --factory` (every loop: gate 0 with a question to the reporter, technical analyst, review with criteria verdicts, mandatory review, CI fix, merge proposal, observer, metrics) with real git and the real engine, scripted stand-ins for Claude / tracker / wiki / GitHub. CI runs `simulate --factory`. |
| `cli/` | The `archbot` command: the server, the doctor, local runs, the nightly routine and its steps, and the API client commands, thin wrappers over `client.py`. The modules under "The CLI" below. |
| `client.py` | HTTP client of the API for the CLI: `ARCHBOT_URL` (default `http://127.0.0.1:8787`) and `ARCHBOT_API_TOKEN` (bearer) from the environment only, never argv or output; plain text or `--json`; HTTP failures become one-line errors (exit 1) with a hint for 401 and an unreachable URL; an issue key resolves to its job; actions use the dashboard's endpoints (`X-Archbot-Client: cli` names the actor, also as the author of harness revisions). `attach` / `ask` follow a job's conversation on the SSE stream (`/api/events`, `message` events of the job): on every (re)connect — once the server's first frame says the stream is subscribed — the messages recorded meanwhile are fetched first (`GET …/messages?after=<last id>`), so nothing is lost or printed twice; a dropped stream reconnects after 3 s, an HTTP error ends the command. `attach` prints compactly (local time, phase, who — agent role, `human/<origin>`, tool, system — a tool call on one line, a tool result cut to three lines, thinking dimmed; styles only on a terminal) and sends typed lines to the ask endpoint, which steers a live run and asks any other job. `ask --job` waits for the answer whose `data.ask` is its question's message id. `follow` takes a job or an Assistant thread (`thread_id`); `ask` without a job opens an Assistant thread and waits the same way for its answer and the proposals the answer lists (`data.actions`), confirming each on `y` at a terminal. `harness edit` runs `$EDITOR` on a temp copy and PUTs a changed one; it sends the revision it read as `base_rev`; a 400 is shown and the editor re-opened on the same copy, a copy not saved (a 409 conflict included) is kept and its path named. |
| `textfmt.py` | Plain-text display helpers of `client.py` and the Assistant's live status, standard library only: `cut` (one line, at most n characters), `pct` (an account window's utilization), `ago` (an ISO timestamp as `3d ago`), `elapsed` (a duration in hours, from 48 on in days). |
| `ui/` | Next.js static-export dashboard (`ui/app/page.tsx`), light only; SSE only, no polling. Eight pages in two groups behind a left rail, everything in the URL hash (project, view, section — a page's tab —, filter, repo, assistant thread, open job, its tab and its open stage), no title blocks (detail pages carry a breadcrumb). **Operate:** Overview (four tiles linking to their page — live runs, waiting for you, open bot PRs (open on GitHub, from `GET /api/prs`), finished in 24 h —, *Waiting for you*, *Running now*, pause / resume switch), Approvals (jobs at the gate or held by the planner's questions), Jobs (ledger + search; filters incl. Queued — the work queues with why / when — and Finished · 24h), PRs (the bot's PRs with live GitHub state, by state and repo), Assistant (thread list — title, origin web / cli / slack, time, running dot — and the open thread in the shared conversation view with a composer, disabled while an answer is written, its model picker the runtime's `assistant_models` from `/api/status` (read again on a reconnect; a thread's earlier pick the runtime no longer offers is not sent); prepared actions as cards with Confirm / Dismiss and their status; an empty state with example questions). **System:** Agents (the chosen project's roles and files; under "All projects" the installation's — the `assistant` and `slack` roles, `instance.toml`, `guidance.md`, `agents.toml`. One card per role from `GET /api/factory/agents` — what it does, model and escalation, memory, permissions, what it reads, its rules and skills (each opens the file), the task material of its stage —, then the files: Files (tree, view, edit every file — config files too — with a reason → a new revision, validation errors inline), History (revisions, the diff of each against the file set's previous revision in the shared diff viewer, roll back with a confirm), Rule suggestions (a project's drafted rules: edit path / text, choose which roles follow it, apply)), Settings (Repositories — each with its project, chosen when adding or changed in the row — + repo page, Projects — key, name, active revision, "New project" with key and name —, Limits, Accounts — 5 h / 7 d utilization against the switch points (the subscription hint on `claude` only), the bot's own tokens in each window (`own_tokens`), state —, Connections — Jira, Confluence, GitHub, the agent runtime (its card named by `details.runtime`), Slack from `GET /api/connections`: connected?, last contact and error, what the bot may do there, details), Reports (Metrics, Usage & cost, Nightly routine — every scheduler step's last trace, reports, failure classes, work candidates, what the bot did on its own, the loop runs (`insight:*` jobs, newest 50, each with its note; the work pages list tracker work only) —, Suggestions, Learnings, Slack notes per day, Knowledge — the Confluence spaces (expand one for its pages) and the repo maps; a page or a map opens in a reader). The job page (`#…&job=<id>&tab=…&stage=…`): stage track whose stages open their detail under it (`JobStages.tsx`; again closes it) — Plan (the plan, the plan critic's result, the technical analysis link, the planner runs), Approval (who approved and when — the `archbot.approved` event, its tracker comment's author — or why none was needed, the open questions, the questions / feedback / decisions at the gate and the issue's comments while the questions were open), Implement (the test writer and implementer runs, the changed files with a link to Changes, the agent's summary), Verify (each round's commands with pass / fail, failing before this change, a flake re-run and the wall time, the outputs, the fix runs, test integrity, dependency changes, the test writer's visible and held-back files), Review (verdict, found / fixed / refuted / open counts, the open findings, the refuted ones with their reasons, the per-criterion verdicts, the reviewer runs), PR (link, state, branch, the completion comment, the description collapsed); each run line says role · phase · model · duration · cost · ok / error / stuck —, the decisions where they are due (approve / request changes / cancel at the gate, Stop while an agent works, a revision request on an open PR — the comment path), tabs Summary (a blocked or stuck job's reason on top, one KPI row computed from the job — status, verify n/n, criteria met, review verdict with open findings, diff ± lines and files, agent time, cost, risk class — and, for a high risk, why (`risk_paths`: the policy gate's `Job.risk_reasons` — high paths and `[[risk.high_content]]` hits —, else the `[risk] high` patterns the change or the plan matched); the context — the tracker issue, its parent, sibling sub-tasks, the analysis pages and the criteria the job delivers —, the agent's summary, the issue text and the PR description collapsed), Plan, Changes (in-house diff viewer), Conversation (`Conversation.tsx`: `GET /api/jobs/{id}/messages` — fetched once the tab is first opened, then kept — + live SSE `message`, caught up with `?after=` on every reconnect; human messages on the right with their origin, agent text as markdown, thinking folded, one line per tool call, grouped per run under role · model · time · harness revision with the run details — system prompt, prompt, tools, context manifest, output — one click away; a composer that messages a running agent — its now / after-this-step switch shown only while a run is live — now (it interrupts the run, which resumes its session with the message) or after this step (`after_step`: the run finishes and the message is answered on its session) — or asks any other job, showing a refusal's reason inline), Activity (one timeline: agent runs, verify rounds, factory events — a label per kind and its one-line `detail` —, Jira comments cut to three lines; the latest 60 until "show earlier"), and a properties column. Long lists show their first (or latest) items until "show more"; the tracker issue and the PR load in the background, nothing waits for them. `GET /api/jobs` carries each job's last step only (the job's own view has them all). The status strip starts with the project picker ("All projects" + each project of `GET /api/projects`; `setApiProject` adds `?project=` to every project-scoped read, the file endpoints get the project or `instance`, and the page remounts on a switch so every view refetches; under "All projects" a job's tags show its project); it adds the Jira / GitHub polling and Slack (both open Settings › Connections) and, when a token is configured, sign out. `LoginGate` (around every page) checks `GET /api/session` once and shows a one-field token login on any 401 (also when the event stream is refused); login sets the cookie and reloads. The browser title is the display name from `/api/status`. |

### The engine (`engine/`)

`Engine` is one object composed of parts. Each part is a class in a module of
its own and holds a slice of the engine's methods; all of them work on the
same `self`. `EngineCore` (`core.py`) is the kernel under every part. A part's
bases are parts it calls, and every part it calls is in its MRO (a base, or
below one), so the modules form layers: a module imports the modules of its
bases, and Python refuses an upward import as a cycle. `Engine` defines
nothing itself and inherits the parts no other part inherits. Five modules
hold the pure functions and constants the parts share.

`tests/test_part_layers.py` checks what Python does not, for the engine and
for the event store's parts (`eventstore/`): a part uses only members of its
own MRO, every base is a part it uses (`order_only` lists the bases that only
fix the MRO's order), every member is defined in one part, and the composed
class's bases are exactly the top parts. When a new call crosses
parts into one that is not yet in the caller's MRO, add the called part to the
caller's bases (highest layer first). If the called part already inherits the
caller, the call goes upward: move the member down instead. If Python then
refuses the classes (`Cannot create a consistent method resolution order`),
make the lower of the two parts it names a base of the other and add the pair
to that object's `order_only`.

The test covers calls written `self.x` between parts, nothing else: the
kernel's state is shared by every part, and `SlackHub` and the Assistant hold
the whole `Engine`.

This document names an engine method by its part (`VerifyPart._verify_loop`).
The table lists the parts from the bottom layer up, so a part's bases come
before it.

| Module | Part ← bases | What it holds |
|---|---|---|
| `core.py` | `EngineCore` | Construction and shared state (settings, stores, clients, the per-issue locks, background tasks), the project in scope (`profile`, `policy`, `instance`, its repos), the installation's alerts. |
| `records.py` | `RecordsPart` ← `EngineCore` | Factory events, runs and their usage (`_record_usage`), outcomes, the job's conversation; a failed write never breaks a job. |
| `workspace.py` | `WorkspacePart` ← `EngineCore` | A job's worktree and agent home, and whether worktrees are kept. |
| `capacity.py` | `CapacityPart` ← `EngineCore` | The pause switch, the brakes (token ceiling, low disk: `DISK_BRAKE`, `disk_paths`), the work caps (`_job_blocked`), the limits view. |
| `baseline.py` | `BaselinePart` ← `EngineCore` | The job's base commit, changed paths and diff; the verify commands failing on the base commit (`_base_failures`, `new_failure`). |
| `privacy.py` | `PrivacyPart` ← `RecordsPart` | A project's `[privacy]` rules on tracker text (`mask`). |
| `tracker_io.py` | `TrackerPart` ← `RecordsPart` | The tracker as a job reads and writes it: the parent's context, components and repos, images, comments (`comment`, `_notify`), decision notes, transitions, comment dedup, `ask_whom`. |
| `policy_gate.py` | `PolicyGatePart` ← `BaselinePart` | The policy gate on the finished diff (`_policy_gate`, `_own_changes`). |
| `approvals.py` | `ApprovalsPart` ← `TrackerPart` | Approval words and emoji, the approver check and its refusal, auto-approval, the gate's state. |
| `deploy.py` | `DeployPart` ← `TrackerPart` | A deploy notification and its smoke check (`handle_deploy`). |
| `failures.py` | `FailuresPart` ← `TrackerPart`, `WorkspacePart` | A failed job, and the agent's `<blocked>` exit parked at the gate (`_block`). |
| `queues.py` | `QueuesPart` ← `TrackerPart`, `CapacityPart` | Admission (`_admit`), the job queue and the review queue. |
| `reminders.py` | `RemindersPart` ← `TrackerPart` | The gate sweep (`sweep_gates`) and the merge reminders (`remind_merges`). |
| `steering.py` | `SteeringPart` ← `PrivacyPart`, `TrackerPart`, `WorkspacePart` | An agent run with mid-run steering (`steered_run`), its replies, a read-only run's live tools. |
| `plan_comment.py` | `PlanCommentPart` ← `ApprovalsPart` | The plan comment with its KPIs and excerpt, and the questions section. |
| `screenshots.py` | `ScreenshotsPart` ← `SteeringPart`, `BaselinePart` | The screenshotter of a UI change, the PNGs code keeps, their upload (`_screenshots`). |
| `tester.py` | `TesterPart` ← `FailuresPart`, `SteeringPart`, `BaselinePart` | The separate test writer (`_test_writer`), the held-back tests and their run. |
| `integrity.py` | `IntegrityPart` ← `TesterPart` | The change's test integrity (`_test_integrity`): the flags, the base-tests run, the facts for the reviewer and the PR. |
| `pull_request.py` | `PullRequestPart` ← `ScreenshotsPart` | The PR body, its reviewers, the completion comment, the tracker writes once a PR is open. |
| `verify.py` | `VerifyPart` ← `IntegrityPart` | The verify loop and its fix turns (`_verify_loop`). |
| `review.py` | `ReviewPart` ← `VerifyPart` | Self-review, the refute pass and the fix round (`_review_loop`, `_refute_pass`); the verify-then-review gates that implement and revise share. |
| `implement.py` | `ImplementPart` ← `ReviewPart`, `PullRequestPart`, `PolicyGatePart`, `CapacityPart` | An approved plan to a draft PR, one sub-job per repo. |
| `pr_review.py` | `PrReviewPart` ← `ReviewPart`, `QueuesPart` | The factory review of a person's PR (`_review_pr`), its approval and the approval's withdrawal. |
| `revise.py` | `RevisePart` ← `ReviewPart`, `ScreenshotsPart`, `PolicyGatePart` | A revision of an open PR on its own branch and session. |
| `explanations.py` | `ExplanationsPart` ← `PrReviewPart` | A PR author's explanation of a finding, checked against the code (`_explanations`). |
| `planning.py` | `PlanningPart` ← `ImplementPart`, `PlanCommentPart`, `QueuesPart` | An issue's repos, the analysis gates, the work package, one plan per repo with the plan critic, re-plans (`_do_replan`), then the gate. |
| `shepherd.py` | `ShepherdPart` ← `RevisePart`, `CapacityPart` | The bot's own PRs: CI fixes, review revisions, merge proposals (`_shepherd`). |
| `comments.py` | `CommentsPart` ← `PlanningPart`, `RevisePart` | What a human comment means for the issue's jobs (`_do_comment`). |
| `entry.py` | `EntryPart` ← `CommentsPart` | A tracker event handled under its issue's lock (`handle`), its dispatch, the bot taken off a sub-task, the queue drain. |
| `github_events.py` | `GitHubEventsPart` ← `EntryPart`, `ExplanationsPart`, `ShepherdPart` | GitHub events (`handle_github`) and finding resolution at merge. |
| `serving.py` | `ServingPart` ← `GitHubEventsPart` | Start, crash recovery (`recover_stuck`), the window timer, the intake loop. |
| `controls.py` | `ControlsPart` ← `ServingPart` | The dashboard's and the CLI's controls: stop, message, ask (`ui_ask`), limits. |
| `__init__.py` | `Engine` ← `ControlsPart`, `DeployPart`, `RemindersPart` | The engine; it defines nothing itself. |
| `contracts.py` | — | The agents' answer contracts and their parsers (`blocked_reason`, `refuted_reason`, `check_verdict`, …). |
| `findings.py` | — | Review findings as text, the findings and criteria tables, finding resolution at merge. |
| `phases.py` | — | The error markers (`STOPPED`, `REPO_WAIT`) and the repo jobs an issue's run left cut short (`cut_short`). |
| `roles.py` | — | The agent role of each phase, and `ROLE_HOMES`: the roles with an agent home of their own. |
| `tiers.py` | — | The workflow tiers (`resolve_tier`, `resolve_review_effort`). |

### The API (`api/`)

Every route under `/api` lives in `archbot/api/`, one module per resource,
each with its own router; `server.py` mounts them behind the guard of
`auth.py`. Paths are relative to `/api`; the endpoints are under "Dashboard
API + SSE".

| Module | What it serves |
|---|---|
| `__init__.py` | `router`: every module's router, included in an order that keeps a `{job_id:path}` route from swallowing a longer path. |
| `auth.py` | The token guard (`guard`, the `/api` middleware: the bearer header or the `archbot_session` cookie, compared in constant time; the loopback rule; a request from the sandbox network refused; a call that changes something needs a JSON body or `X-Archbot-Client`) and `POST /login`, `POST /logout`, `GET /session`. The cookie (HttpOnly, SameSite=Strict, `Secure` over https, valid 90 days) holds a random session id the server keeps (hashed, `api.sessions`): a sign-out or the expiry ends it, a copy included; a token rotation ends them all. Never the token. |
| `request_context.py` | What every module reads from a request: the settings, the projects registry (`projects_of`), the engine, the event store, a `?project=` key, the acting client (`actor_of`); the repo registry's reload after a change. |
| `event_stream.py` | `GET /events`, the SSE stream of the bus (`event_bus.py`). |
| `status.py` | `GET /status` (the installation at a glance) and `GET /connections`. |
| `usage.py` | `GET /usage`: what the agent runs spent over a window, from the `runs` table. |
| `repos.py` | `/repos` (list, register, change, remove, clone, a repo's jobs and branches) and `/github/repos` (the organizations' repositories and branches to register from); every filesystem operation confined to `repo_clones_root`. |
| `jobs.py` | `/jobs` (the list, one job, its live tracker issue and PR diff, its conversation, stop, message, ask, approve, delete) and `/prs`; the tracker's and GitHub's answers reused for a minute. |
| `assistant.py` | `/assistant`: the Assistant's threads and their messages, and the confirm or dismiss of a proposed action (a confirmed one runs through the job controls of `jobs.py`). |
| `capacity.py` | `/limits`, `/accounts` (the pool, labels only) and `/queue`. |
| `factory.py` | `/factory`: the event store's events (payloads never returned), runs, outcomes, work candidates and learnings; `health`, `pause`, `refresh`, `metrics`. |
| `harness.py` | `/factory`: a project's versioned files (`harness`, `harness/file`, `harness/history`, `harness/diff`, `harness/rollback`), the agent roles (`agents`) and the dashboard's switches (`settings`). |
| `inbox.py` | `/factory`: a learning's replay plan and its apply, the suggestion inbox (deep dive, accept, dismiss), the intake's preview. |
| `nightly.py` | `/factory`: what the nightly routine produced, read-only — the knowledge status and items, the Slack notes, the reports, the backups. |
| `projects.py` | `/projects` (`projects_router`): the projects, a new one, a project's whole file set with its pool. |

### The CLI (`cli/`)

`archbot` is one Typer app; each module of `archbot/cli/` adds its
commands. The local commands run in the process (most with one `Engine`);
the API client commands call the server over HTTP through `client.py`
(`ARCHBOT_URL`), with the global `--project` / `ARCHBOT_PROJECT` sent as
`?project=`.

| Module | Commands |
|---|---|
| `__init__.py` | The app: adds every module's commands, sets up the GitHub App credentials, takes the global `--project`. |
| `__main__.py` | `python -m archbot.cli`, as the images, the scheduler's steps and CI start it. |
| `common.py` | What the local commands share: the logging setup and one `Engine` per command run. |
| `service.py` | `serve` (the FastAPI app under uvicorn) and `scheduler` (the nightly routine, below). |
| `doctor.py` | `doctor`: the environment checks, section by section from one table, nothing live written — the agent runtime (its executable in the sandbox image, its accounts, on `openai` the model and container mode, credentials set only for another runtime), every project's configuration, `api_open`, and each registered repo's remote with archbot's own credentials plus its base branch (one read-only `git ls-remote`). |
| `local.py` | `simulate` (offline, scripted) and `local-run` (one synthetic sub-task through the real engine, dry-run, in the repo's project; `--project`). |
| `maintenance.py` | `backup` (an online copy of the database into `backup_dir`, the last 14 kept; `backup_copy = false`: no copy, only the retention prune of event payloads, run texts and conversation messages), `housekeeping [--dry-run]`, `pool-sync [--project]` (clone / fetch every registered repo, or one project's, at its `local_path`), `knowledge-sync [--no-confluence] [--no-repos]`, `assistant-render`. |
| `reports.py` | Code only: `observe`, `retro`, `metrics [--days N] [--markdown]`, `backfill [--days N]`. |
| `learning.py` | The agent-driven loops, each once per project: `scan` (open issues), `insights`, `critical-review`, `draft-rules`, `oversee [--day]` (the night overseer, then the memory compaction); and `apply-learning <id> [--force] [--yes]` (the regression replay here and now after showing its plan, then the apply; exit 1 when refused), `deep-dive <id>`. |
| `notices.py` | `sweep` (the approval-gate SLA, the intake candidates; the merge reminders too without `[schedule] reminders_at`), `remind` (the merge reminders), `digest`, `slack-notes`. |
| `remote.py` | What the API client commands share: one call over `client.py`, plain text or `--json`, a one-line error and exit 1. |
| `jobs.py` | `status`, `jobs`, `job`, `approve`, `changes`, `stop`, `say`, `prs`, `attach` (follow a job's conversation; a typed line goes to the agent). |
| `assistant.py` | `ask` (the Assistant, or a job's agent with `--job`) and `assistant chat` / `assistant threads`. |
| `harness.py` | `harness ls`, `show`, `edit`, `history`, `diff`, `rollback`: every file of the project, config files included. |
| `project.py` | `project ls`, `create KEY --name NAME`, `import DIR [--key]`, `export DIR [--key] [--rev]`: a profile directory read and written locally with `harness.read_dir` / `write_dir`, its `pool.toml` sent along. |

`scheduler` runs the nightly routine at the instance's `[schedule] nightly_at`
(UTC, default 00:15, or `--at HH:MM`; `--once` runs it now): backup,
housekeeping, observe, draft-rules, sweep, knowledge-sync, scan,
slack-notes, oversee, assistant-render, digest; Mondays also retro, insights
and critical-review. Each step is one `archbot` subprocess, followed by
`POST /api/factory/refresh` to the server on the same host network so its
dashboards refetch (the SSE bus is per process). It re-reads `[schedule]`
every 5 minutes, re-copies the Confluence spaces (`knowledge-sync
--no-repos`) every `refresh_hours` between runs (0 = nightly only) and, with
`reminders_at`, runs `remind` daily at that time. `[schedule] agents` picks
which of its agent steps run (`instance.AGENT_STEPS`; see "Which agent steps
run at night").

## Job lifecycle

The bot's unit of work is a Jira **sub-task** — never its parent. The parent's
status, fields and estimate are never written; it only ever gets a one-line
pointer comment once a PR opens.

```
ASSIGNED (the sub-task is assigned to the bot's Jira account)
        │  resolve_all(components) → 1..N repos (own components, else the
        │  parent's; 0 → `_pick_repos`: the repo keys the task's text names,
        │  else the read-only repo picker (intake.pick_repos) — set as the
        │  sub-task's components, `archbot.repo_picked`, the plan comment says
        │  which and why, the gate always held; nothing picked → ask via
        │  comment and wait)
        │  ADMISSION (`_admit`, hotfix tier exempt): pause switch · daily token
        │  ceiling · no pool account left · agent-PR caps (global + per
        │  repo, reservations counted) → QUEUED (`queue_reason`, one comment
        │  with the position); `drain` starts it by itself when capacity
        │  returns (job finished, PR closed, limits changed, new day / week)
        ▼
   ┌─ per repo: Job(id = "issue:repo") ─┐
   │ GATES (policy [flow], technical_analysis.py), once per issue:
   │   gate 0   (require_business_analysis) business analysis (human work)
   │            exists, has acceptance criteria, no open question — else
   │            "Not starting: …" listing the problems, mentioning the
   │            parent's reporter; the next human comment re-checks
   │            (`analysis_gate_closed`)
   │   technical analysis (technical_analysis agent | human | off, default
   │            off): the linked page is used; missing → `agent`: the
   │            technical analyst writes it in a session of its own (main +
   │            related repos read-only, validated in code, published to
   │            Confluence; the planner starts fresh from the written page),
   │            `human`: the gate closes until a page is linked
   │ WORK PACKAGE (workpackage.py): analyses, criteria ids (a sub-task
   │            naming some of its parent's: only those), recent PRs and
   │            failures, deploys — stored on the jobs, re-attached every phase
   │ PLAN CONTRACT (system_prompts.system_plan): Approach, Files to touch,
   │            Interfaces and behaviour, Acceptance criteria -> tests,
   │            Risks, Non-goals, then the questions block — written in the
   │            profile's language (the headings as given); over
   │            PLAN_MAX_LINES (60) non-empty lines → one tighten turn on
   │            the same session (a failed / empty answer keeps the plan)
   │ PLAN CRITIC (policy [flow] plan_critic high | all | off, default
   │            high): a first plan (after the tighten turn; a re-plan is not
   │            checked) whose predicted risk class is high — the paths it
   │            names, a code-formatted directory standing for what goes
   │            inside it (`policy.paths_in_text`) — is checked by the
   │            reviewer role in a FRESH read-only session against the task
   │            and the code (`<gaps>`, at most 5, parsed in code); the gaps
   │            go back to the planner's session once; the plan comment's
   │            header gives the result (`[messages]` `plan_check_*`), the
   │            gaps are listed under the collapsed full plan
   │            ("🧐 plan check"). A failed / malformed check changes nothing,
   │            a failed / empty revision keeps the plan; never a gate
   │            (`archbot.plan_critic` event)
   │  PLANNING  → plan comment per repo │        }  plans run in PARALLEL,
   │  (KPI header computed in code, the │        }
   │  approach in short, the full plan  │        }
   │  collapsed; profile [messages])    │        }
   └────────────────────────────────────┘        }  one worktree + one Claude
        ▼                                            session per job
 AWAITING_APPROVAL   ← ONE gate for all repos: a single repo's plan comment
        │  carries the approval hint, several get one wait comment after the
        │  last plan (and a Slack alert either way). Tiers that auto-approve
        │  are overridden when the plan names a high-risk path (policy
        │  [risk] require_approval), when the bot picked the repo itself
        │  (`Job.repo_picked`) or when the planner
        │  asked questions (`<questions>` block → a questions section in the
        │  plan comment, the parent's reporter mentioned; answers re-plan the
        │  same session, `archbot.question_asked`).
        │  plain approval comment: one of the profile's approval words (default
        │  go / approve / approved / proceed / continue / implement / start*),
        │  or a 👍/✅ (also `:+1:` / `:thumbsup:`) in the comment text — no
        │  reaction mechanism. Also approvable from
        │  the dashboard. Each approved job records `archbot.approved`
        │  (where — jira / dashboard / cli — and the tracker comment's id).
        │  Approval words and emoji only count in a short comment (≤80 chars)
        │  with no "?" and none of the profile's `approval_vetoes` ("ok but …"):
        │  any other comment is treated as PLAN FEEDBACK — a re-plan turn on the
        │  same session posts the updated plan and re-arms the gate (`_do_replan`;
        │  a pure question just gets an answer). While the planner's questions
        │  are open, only an approval alone ("go", "approved, go 👍") approves:
        │  an answer that starts with "yes" re-plans. A comment written before
        │  the plan reached the gate (`TriggerEvent.created_at` < `gate_since`:
        │  it waited for the issue while the plan was made) never approves it —
        │  the bot asks for a fresh approval. At the gate the bot mentions the
        │  person it asks (`ask_whom`: the parent's reporter, else the
        │  sub-task's) on the issue and tags them in the Slack decision message
        │  (`[slack] people`). The profile's `[tracker] approvers` ("asked",
        │  "reporter", "parent_reporter", account ids; empty = anyone) and
        │  `slack_approves` decide whose comment counts (`_approver_refusal`;
        │  a refusal is said on the issue, the dashboard's Approve unaffected).
        │  Waiting past gate_remind_days / gate_expire_days (`archbot sweep`):
        │  one reminder, then release (job error + the profile's `stop`
        │  transition).
        ▼
 IMPLEMENTING (parallel per repo) — "Start" transition fires ONCE per issue
        │  (`Job.started`: a re-approval after `<blocked>` or the high-risk
        │  gate, or an ERROR retry, never fires it again)
        │  TEST WRITER (repos with verify commands, plans whose predicted risk
        │  class is high — policy [flow] test_writer high | all | off): a
        │  FRESH session writes the criteria's tests first; code checks its
        │  diff is test paths only and adds no credential, holds a share of
        │  its new test files back
        │  in a job-private dir and commits the rest (see "Separate test
        │  writer" below)
        │  IMPLEMENTER: resumes the planning session; writes a few focused
        │  tests only when the repo has a test suite (the test writer's are
        │  read-only for it); `<escalate>` → one
        │  rerun on the role's escalation model; `<blocked>` (also from a fix
        │  turn) → no PR, back at the gate (see "Blocked exit" below).
        ▼
 VERIFY (repos with `verify` commands; orchestrator-owned verdict)
        │  failing on the base commit too ⇒ reported, not fixed; a new
        │  timeout ⇒ job ERROR, no fix turn
        │  new fail → low-effort fix turn on the SAME session → re-verify
        │  (≤ verify_max_attempts, early stuck exit when a fix turn changes
        │  no file or the failure repeats unchanged) — cap hit
        │  ⇒ job ERROR with the real output, NO commit/push/PR
        │  pass ⇒ test-integrity check (flags + base-tests run, never a gate;
        │  with a test writer: its changed files + the hidden run)
        ▼
 REVIEW (self_review_enabled; FRESH read-only session, three lenses, plus a
        │  <criteria> verdict per acceptance criterion: met / not_met / unclear;
        │  not_met = a high correctness finding; the test-integrity report as
        │  facts; an unsanctioned deleted test / new skip, a changed test
        │  writer's file, a visible-vs-hidden gap = a high finding)
        │  REFUTE: each high finding of the reviewer's own (≤ review_refute_max,
        │  never a not_met or an integrity finding) gets one fresh low-effort
        │  check; refuted ⇒ no fix, listed on the PR with the reason
        │  FIX → fix turn on the BUILD session → re-verify → one re-check
        │  (review_max_rounds total); unresolved findings NEVER block —
        │  stamped on the PR body, high severity also posted to Jira
        ▼
 SCREENSHOTS (profile [pr] screenshots, a change touching [pr] ui_paths, a
        │  repo with verify commands; not in a dry run without a push; on a
        │  revision too): the screenshotter in a
        │  FRESH session renders the changed screens with mock data in a
        │  scratch snapshot (base + the change), PNGs into the job's /shots;
        │  code keeps the valid ones (≤ 6, ≤ 2 MB); never a gate — none ⇒
        │  the reason on the PR (see "Screenshots of a UI change" below)
        ▼
 POLICY GATE (`_policy_gate`: risk class from the diff paths, raised to
        │  high by a `[[risk.high_content]]` rule — a file under its `paths`
        │  whose ADDED lines match one of its `patterns` (case-insensitive
        │  regexes; added lines after its `ignore_after` match not read) —,
        │  the reasons on `Job.risk_reasons` (high paths + `path: matched
        │  text`); forbidden paths, max_diff_lines, max_files — the
        │  held-back tests restored
        │  into the worktree first; the two caps count the implementer's
        │  changes only (`_own_changes`): the test writer's files by what
        │  changed in them since its commit, its held-back tests not at all
        │  (the PR's whole size stays `Job.diff_lines`); a high-risk diff without an approved plan is
        │  parked at the gate, not pushed) · criterion coverage (ids named in
        │  added test lines) · the criteria table goes into the PR body
        ▼
 commit → push arch-bot/<KEY>-<slug> → draft PR into the repo's pr_base
        │  (an OPEN PR of the branch is reused, never a closed one; the body
        │  from the harness's pr-template.md, the change's files recorded
        │  first, plus code's sections — ✅ Verify, 🔍 Self-review, ⚠️ test
        │  integrity, 📦 dependency changes, 🧪 test writer, 📸 screenshots)
        ▼
 PR_OPEN → DONE   the screenshots uploaded to the sub-task (attachments);
                  worklog (summed agent time) + "Review" transition fire ONCE,
                  after every sub-job ends; the PARENT gets a one-line pointer
                  comment to the PR (never its own transition/field write/attach)
```

After the PR exists the factory keeps watching it — see "Delivery" below.

- **Workflow tiers** (`engine.tiers.resolve_tier`, over the profile's `[tracker]`
  lists): the **parent's issue type** in `hotfix_issue_types` (never a label)
  → hotfix tier; a `chore_labels` **label on the sub-task itself** → chore
  tier; anything else → standard. Resolved fresh at dispatch (`Job.tier`
  keeps only its name, a query label). The verify gate runs for every tier. The hotfix tier skips
  admission (no queueing); the chore tier skips the approval gate unless the
  plan names a high-risk path or asks questions.

  | Tier | Approval gate | Effort | Self-review | Urgent tone |
  |---|---|---|---|---|
  | chore (sub-task label) | skipped | `low` | off | — |
  | standard (default) | as configured | adaptive | as configured | — |
  | hotfix (parent issue type) | skipped | `high` | on | 🚨 on start notifications |

  A `high_review_priorities` priority, or a `security_labels` label on the
  sub-task, separately raises the self-review pass to `xhigh` effort
  regardless of tier.

- `ERROR` is retryable (re-trigger — reassign the sub-task away and back to
  the bot; taking it away — or closing it — first stops the unfinished
  jobs, `_withdrawn` —
  or approval retries errored siblings; a multi-repo issue some of
  whose repos opened their PRs while others failed after the approval —
  `cut_short` — gets those retried with their approved plans by a re-assign
  or an approval, never a refusal or a revision of the open PRs, and moves
  to Review once they all pushed); `DONE` is terminal. A crash
  mid-phase is healed on startup (`recover_stuck`: a planning / implementing
  job becomes ERROR "interrupted by restart" with a comment, a PR_OPEN one
  with its PR DONE — its PR announced on the issue, which moves to Review
  (worklog first) once its repo jobs are all done); a question (Assistant or job ask mode) left without an answer by the restart gets a `status` "No answer: the server restarted while answering - ask again" (`close_orphan_asks`, asks older than the start).
- **Blocked exit** (`engine.contracts.blocked_reason` / `FailuresPart._block`): the implement, fix and
  revise prompts let the agent answer `<blocked>reason</blocked>`, written in
  the profile's language, when the task, its criteria and its tests
  contradict each other or the change could only pass by weakening, skipping
  or deleting tests. Code parses it (a missing, unclosed or empty block is no
  exit): nothing is committed or pushed; the reason goes into the
  conversation, an `archbot.blocked` event and one comment mentioning the
  parent's reporter. A job without a PR parks at AWAITING_APPROVAL with the
  reason as its open question and on `Job.blocked` until the re-plan or the
  next implement run (outcome `agent_blocked` — neither shipped nor
  failed, not a manual takeover): an answer re-plans the same session, an
  approval implements again; the gate SLA and restart recovery treat it like
  any plan at the gate. On an open PR (revision, CI fix) the PR stays as it
  is and the next comment is a revision again.
- **Screenshots of a UI change** (`ScreenshotsPart._screenshots`, profile `[pr]
  screenshots` — default off — + `ui_paths`; when on, every UI change gets real
  screenshots on the sub-task). After the review loop, before the policy
  gate and the commit, for a change whose paths match `ui_paths`, in a repo
  with verify commands, not in a dry run without a push (nothing would
  receive them; a regression replay never takes any): a detached snapshot of
  the base commit gets the whole change copied in (`overlay_source(tests=True)`,
  the hidden run's machinery) and the issue's inline images, and the
  `screenshotter` role runs there in a FRESH session (the build session
  restored afterwards), never steered, with write tools in the container on
  the job's package cache, its job-private `<workspaces_root>/_shots/<job>`
  mounted writable at `/shots` (no other run mounts it; never the worktree,
  so nothing it installs or writes can reach the PR). Its prompt
  (`system_prompts.system_screenshots`, `build_screenshots_prompt`) gives the issue,
  the approved plan and the change's files and asks it to install the
  package's dependencies, render each changed screen or component in the
  states the change is about with invented but realistic mock data
  (`renderToStaticMarkup` + the app's compiled CSS, or a page on localhost)
  and capture them with `archbot-shot` (`deploy/archbot-shot`:
  playwright-core on Debian's chromium; network idle and fonts loaded; an
  element by selector, else the full page) — at most 6 kebab-case PNGs, each
  at most 2 MB — answering `<screenshots>` `file | caption` lines or
  `<blocked>`. Code decides (`_kept_screenshots`): regular files directly in
  the dir, never a link (the host would follow it), a plain `.png` name, the
  PNG signature, 1 byte to 2 MB, at most 6, in the block's order, captioned
  from it (`Job.screenshots`; else `Job.screenshots_missing` with the reason:
  no verify commands, a failed run, `<blocked>`, no valid PNG); an
  `archbot.screenshots` event. After the draft PR opens they are uploaded
  to the sub-task (`Tracker.upload_attachment`, best-effort: a failed upload
  is logged and left out; none uploaded becomes the reason; the attachment
  ids on `Job.screenshot_attachments`). The PR body gets `📸 Screenshots`
  (`[messages]` `screenshots_heading` / `screenshots_intro`: captions, the
  images on the sub-task) and the completion comment `📸 Screenshots
  attached: n` (`[messages]` `screenshots`; none: `screenshots_none` with
  the reason); a UI change without them also carries `[pr]
  screenshot_note`. Never a gate; a stop meanwhile is the policy gate's. A
  revision of a UI change (a comment on an open PR) renders them afresh
  after its review loop and, once pushed, replaces the job's earlier ones
  on the sub-task (`Tracker.delete_attachment` of the ids it uploaded
  before), named in the revision's comment (`[messages]` `pr_updated`).
  The shots dir stays until housekeeping.
- Partial failure keeps sibling PRs; failures are reported per repo.
- **Session continuity**: each job keeps one agent session (`--session-id` set
  at first run, `--resume` afterwards) and one worktree; later comments and
  revisions continue in the same context.

## Verify loop

Between the write phase (implement OR revise) and `finalize`, repos with a
non-empty `verify` list get a deterministic gate (`VerifyPart._verify_loop` +
`verifier.py`):

- **The orchestrator owns the verdict.** It runs the commands sequentially in
  the worktree (fail-fast at the first failure) and reads the exit codes — the
  prompt never asks "did it pass?". Host mode: subprocess in the worktree;
  container mode: `docker run` with the sandbox image and the same mounts as
  the agent (`container.container_run_argv`). Env is scrubbed either way
  (no agent credential either) and stdin is empty. Every command gets the
  change's paths against the base commit in `ARCHBOT_CHANGED_FILES`
  (`verifier.CHANGED_FILES_VAR`, one per line; unset without a merge base),
  so a repo's command may test only what changed; the hidden run adds the
  held-back tests' paths. A failing command is re-run `verify_flake_retries` times (default 1) before
  it counts — on the base commit and after the change alike. Each command's
  verify step on the job says when it finished, its wall time over its runs
  and, when re-run, how often it ran (the job page's Verify stage).
- **Baseline: new vs pre-existing.** Before the first round
  `BaselinePart._base_failures` runs the same commands, with the same runner and
  sandbox mode but no fail-fast, on the job's base commit (merge base of the
  worktree with `origin/<base>`, a detached snapshot) — once per repo × sha ×
  set of changed paths (the commands see them), cached in `settings` as
  `verify.base:<repo>:<sha>:<digest>` (the first 12 hex of the paths'
  sha1) → `{cmd: {rc, ids}}` (`ids`: the failing tests / errors its output
  names, `verifier.failure_ids` — pytest, jest / vitest, tsc, go test,
  ruff / flake8) and shared by every job on that base with those paths
  (one run per repo at a time; a verify command the entry lacks re-runs it). A command that fails there too — naming no
  failing test / error the base run did not (`engine.baseline.new_failure`; else
  the failure is the change's and goes to a fix turn) — is *failing before
  this change*: it does not stop the run, is not re-run, never reaches a fix
  turn and does not count as an attempt; its output goes to
  `Job.verify_preexisting`, the step (`preexisting`), and the PR body
  ("⚠️ Verify: failing before this change"). The PR body's `✅ Verify`
  section lists each verify command as the gate saw it (passed, or failing
  before this change) — code's verdict, whatever the agent's summary says
  (the implement / revise prompts ask the summary to name only the checks
  it actually ran). Only new failures (passed on
  the base) are the agent's. Granularity is the command's exit code, so a
  pre-existing failing command also hides new failures inside it. No merge
  base or a broken base run ⇒ no baseline: every failure is new. The
  baseline is the only run that writes the shared package cache (it runs
  the base branch's code, no agent); every run on the change uses the
  worktree's own cache (see "Dependency cache, split by trust").
- **Timeouts are infrastructure.** A new failure that is a timeout fails the
  job at once — "verification timed out", no fix turn, no attempt counted,
  observer class `verify_timeout`; a retry of the job runs verify again. A
  timeout the base commit has too is pre-existing for that job, but it is
  never cached as the base commit's result (the next job on that base runs
  the baseline again), and the base-tests run reports a timed-out command as
  nothing, like the hidden run.
- **Failure → fix turn.** The new failures' output is processed in code
  (last `verify_output_tail_lines` lines, consecutive duplicates collapsed,
  joined payload capped at `verify_payload_max_bytes`) and fed to
  `runner.fix()`: the SAME build session, write tools, fixed `low` effort,
  `--max-turns 40` (or the implementer's lower `max_turns`); after two failed
  rounds the fix turn runs on the implementer's `escalate_model` when the
  harness names one. The fix prompt forbids weakening/skipping/deleting tests
  and offers the `<blocked>` exit instead (see "Blocked exit").
  Fix runs are steerable like any other write run.
- **Caps.** At `verify_max_attempts` failed rounds — or as soon as a fix turn
  makes no progress: it changed no file (content hashes of every uncommitted
  file before and after it, `verifier.snapshot_changes`), or the failure
  payload repeats unchanged — the job fails with the REAL output in the Jira
  comment: no commit, no push, no PR. A no-progress stop is prefixed
  `stuck: …` (observer class `stuck`). The failure is
  retryable like any implement failure (verify state resets on retry); in
  persisted mode the worktree survives so a retry resumes the fix attempts.
- **Test-edit guard** (anti reward-hacking, pure code): changed test-pattern
  files (`tests?/`, `__tests__/`, `conftest*`, `*.test.*`, `*.spec.*`,
  `*_test.*`) are content-hashed before the first fix turn and re-hashed after
  verify passes; any fix-turn edit is listed in the `⚠️ Test integrity`
  section (below). Never blocks the flow.
- **Test integrity** (anti reward-hacking, pure code, never a gate). Every
  verify pass (and, in a repo without `verify`, the end of its write phase)
  runs `IntegrityPart._test_integrity` on the whole change, whichever phase wrote it:
  - *The stamp.* `verifier.integrity_flags` over the staged worktree's
    diff against the base commit (`-M --text`, whole-file context), one row
    per check in `verifier.INTEGRITY`: test file deleted / renamed; a skip /
    only marker added to a test file (`@pytest.mark.skip|skipif|xfail`,
    `pytest.skip|xfail(`, `@unittest.skip|expectedFailure`, `SkipTest`,
    `.skipTest(`, `it|test|describe|context|suite.skip|only`,
    `xit|xtest|xdescribe|fit|fdescribe(`, `t|b.Skip|SkipNow|Skipf(`,
    `@Disabled`, `@Ignore`, `#[ignore]`); fewer
    `assert*` / `expect(` matches in an existing test file's added than
    removed lines; any change to `pytest.ini` / `jest.config.*` /
    `vitest.config.*`; an edit of an existing `conftest.py` or `fixtures/`
    file; changed lines in pyproject's `[tool.pytest…]` table or in a
    package.json `test` / `pretest` / `test:*` script; any change under
    `.github/workflows/`; a changed path a verify command names (not a
    dependency manifest or lockfile: those are the dependency report's,
    below); `sys.exit(`
    / `os._exit(` / `process.exit(` / `os.Exit(` added to a non-test file.
    A new test file is never flagged unless it adds a skip / only marker.
    Recorded as `Job.test_integrity`.
  - *The high-finding rule.* A deleted test file or a new skip marker is a
    high `integrity` finding for the review fix round, whatever the
    reviewer's verdict, unless the approved plan or the acceptance criteria
    name the file (its path or file name). Unresolved, it stays in the
    PR's Self-review section like any finding. A skipped review (tier, size)
    leaves only the stamp.
  - *The base-tests run.* Only when the change edits, renames or deletes a
    test file, test config or fixture that exists at base: a detached
    snapshot of the base commit (the baseline's `prepare_snapshot`) gets the
    change's other files copied in (`overlay_source`, symlinks as links), so
    the base's grader runs against the agent's source with the same
    `run_verify`, sandbox mode, no fail-fast. Commands that pass in the
    cached baseline but fail there are *existing tests that now fail with
    the change* (`Job.base_tests_failed`): a regression or an intended
    behaviour change, never a job failure. pyproject.toml and package.json
    stay the agent's (they carry dependencies), so their test settings are
    only stamped. Cost: one extra verify run per verified state that
    changed existing tests (at most 1 + the review fix rounds), on the
    job's own package cache (no cache across jobs).
  - The fix-turn edits, the flags and the base-tests failures form the
    `⚠️ Test integrity` / `⚠️ Existing tests that now fail with the change`
    sections of the PR body and the completion message, and the reviewer's
    `<test_integrity>` block (the test writer's held-back failures too,
    below). Coverage of the changed lines is left out (it is
    language-specific).
  - *Dependency changes* (slopsquatting). From the same diff,
    `verifier.dependency_changes` compares each changed manifest's direct dependencies at base and after
    the change — `package.json` (`dependencies`, `devDependencies`,
    `peerDependencies`, `optionalDependencies`, and the versions `overrides`
    — nested as `parent > child` — and yarn `resolutions` force),
    `pyproject.toml` (`[project]` dependencies and optional-dependencies,
    `[dependency-groups]`, poetry's dependencies and groups, the sources
    `[tool.uv.sources]` sets), `requirements*.txt` and `requirements/*.txt`,
    `go.mod` (not `// indirect`; a `replace` as `<module> (replace)`) — parsed with `json` / `tomllib`: an added, a removed (with
    its spec at base) or a re-versioned one is reported (a manifest that
    does not parse is skipped), and so is a lockfile (`package-lock.json`,
    `yarn.lock`, `pnpm-lock.yaml`, `uv.lock`, `poetry.lock`, `go.sum`)
    changed while no manifest of its kind at or below its directory
    changed. Recorded as `Job.dependency_changes`; the `📦 Dependency
    changes` section of the PR body and the completion message, lines in
    the reviewer's `<test_integrity>` block (its security lens judges
    whether each package is needed and real), and a
    `security.dependency_changes` event once per job and set. Never a gate
    and never a finding by itself.
- **Separate test writer** (`TesterPart._test_writer`, policy `[flow]
  test_writer`: `high` (default) = plans whose predicted risk class — the paths the approved plan names — is
  high, `all` = every job, `off`; only in repos with verify commands, and
  only on a worktree that holds no work yet). Before the implementer, the
  `tester` role runs in a FRESH session (never the build session; its own
  agent home `<job>.tester`, never mounted for the implementer, because its
  transcript holds the held-back tests) with write tools in the container,
  never steered (a comment meanwhile takes the locked path: a steered resume
  would run under the implementer's prompt, and its reply would reach the
  issue the implementer reads). It
  gets the issue with its acceptance criteria and work package, the plan's
  "Interfaces and behaviour" section only (`prompts.plan_interfaces`) and the
  code — never the implementer's work — and writes the criteria's tests, one
  new test file per criterion, named with the criterion id. Code decides:
  - *Test paths only.* Its staged diff against HEAD must be test-pattern
    files (`is_test_file`); anything else fails the job, and so does a
    credential in the lines it adds (`redact.credential_refusal`, the policy
    gate's check: this commit is pushed with the branch). What it leaves that
    git ignores (test caches, build output — they can carry the held-back
    tests' names) is removed, the harness aside.
  - *The hidden split.* `verifier.hidden_split`: of its NEW test modules (by
    file name: `test_*`, `*_test.*`, `*.test.*`, `*.spec.*` — never a
    conftest, `__init__`, helper or fixture the visible tests may need),
    `hidden_test_share` (default a third), rounded, at least one once there
    are two, always at least one visible; which ones by a hash of the job id
    and the path (deterministic). They move to `<workspaces_root>/_hidden-tests/<job>`
    — outside the worktree, never mounted into any container. The rest is
    committed in the worktree (`<KEY>: tests for the acceptance criteria (test
    writer)`) before the implementer starts (`Job.tester_commit`,
    `tester_files`, `hidden_tests`; event `archbot.tests_written`).
  - *Read-only for the implementer.* Its prompt lists the visible files as
    read-only and says more tests are held back. Not enforced with mounts:
    every verified state compares the visible files with the test writer's
    commit (`_tester_flags`); a modified or deleted one is a `tester`
    integrity flag — a high finding for the review fix round, never refuted,
    never sanctioned by the plan. So is a file the implementer wrote at a
    held-back test's path (its file stays; the held-back test joins the PR
    next to it, see below — the flag names where).
  - *The hidden run.* After each verify pass, a detached snapshot of the base
    commit gets the whole change copied in, tests included
    (`overlay_source(tests=True)`), plus the held-back tests, and the verify
    commands run there like the base-tests run. A command failing there (not
    on the base commit, not a timeout) is a visible-vs-hidden gap: a `hidden`
    flag — a high finding, never refuted — and its output on
    `Job.hidden_tests_failed`, given to the reviewer in `<test_integrity>`
    (the orchestrator hands the fix turn only the finding line, never the
    hidden output; the reviewer names the defect behind it) and
    stamped in the PR body (`⚠️ Held-back tests that fail`).
  - *The PR holds every test.* The held-back tests are copied back into the
    worktree before the policy gate (so its risk class and forbidden paths,
    the criterion coverage and the commit see them; its size caps count
    neither them nor the test writer's commit, only the implementer's edits
    to those files), never over a file already there: when the implementer
    wrote its own file at a held-back path, the test writer's version goes
    next to it under a name runners still discover (`verifier.heldback_path`:
    `test_x.py` → `test_x_heldback.py`, `x_test.go` → `x_heldback_test.go`,
    `x.test.ts` → `x_heldback.test.ts`; `Job.hidden_renamed`) — the hidden
    run had the test writer's version at the original path. A
    gate that parks or fails the change takes the restored ones out of the
    kept worktree again. The PR body lists the visible
    and held-back files (`🧪 Test writer`, a renamed one with its new name;
    the job page's test-writer section too). The hidden dir lives as long as
    the worktree: a retry on a kept worktree reuses the tests (no second
    test writer; a re-assign after a restart carries `tester_commit`,
    `tester_files`, `hidden_tests` and `hidden_renamed` over to the new job
    in `_admit`), a new worktree gets a new test writer. A `<blocked>`
    answer drops the worktree of a job with a test writer (the answer may
    say a test is wrong), so the next approval writes them afresh.
  - The guard holds while the job implements; a later revision of the PR may
    change those tests like any other (the regular integrity flags apply).
  - *Cost:* one extra agent run per such job (the `tester` role's model and
    effort; `--max-turns` 100 by default) plus one more verify run per
    verified state (at most 1 + the review fix rounds).
- Each round streams `🧪 <attempt>/<max> · <cmd> ✓|✗` steps through the normal
  step pipeline (dashboard SSE); `Job.verify_attempts` / `Job.verify_failed`
  / `Job.verify_preexisting` feed the job page.

## Self-review

After verify passes (and before finalize), `ReviewPart._review_loop` runs an
independent REVIEW stage on both the implement and revise paths
(`self_review_enabled`, default on):

- **Independent eyes.** `runner.review_diff` starts a **fresh agent session**
  (never `--resume` of the build session — the build session id is restored
  right after the run), read-only tools (`Read,Glob,Grep` so it can open
  surrounding files to judge consistency), `high` effort (`xhigh` for a
  `high_review_priorities` priority or a `security_labels` label,
  `engine.tiers.resolve_review_effort`), `--max-turns 30`, in an agent home of its
  own (`.reviewer`). Never steered: a comment during the review waits for
  its verdict.
- **The orchestrator computes the diff** host-side (`git diff <the job's base
  commit>` in the worktree, everything staged first; lockfiles named, not
  shown); over `review_diff_max_lines` lines or 150,000 characters it sends
  `--stat` + the head with a truncation note. Diffs under
  `review_min_lines` skip the stage (default 0 = review everything).
- **Three lenses, strict contract** (`system_prompts.system_review_diff`):
  correctness (real bugs, edge cases, AND every acceptance criterion in the
  issue checked against the diff), consistency (repo conventions/patterns,
  duplicated logic, wrong layer), security (validation, authz, secrets,
  injection, ecosystem invariants). Style nits are out of scope. Output is
  `<verdict>OK|FIX</verdict>` + a `<findings>` block
  (`lens | severity | file:line | statement`) + (with acceptance criteria) a
  `<criteria>` block, one line per criterion id: met / not_met / unclear +
  evidence. All parsed in code; `not_met` is added as a high correctness
  finding, and the table is stamped on the PR body (and on the review comment
  of a human PR); a `<findings>` / `<criteria>` block whose closing tag is
  missing ends at the next block or at the end of the answer; the reviewer
  is never retry-looped. A reviewer run that fails (the per-job token
  ceiling, stuck detection, a timeout, a CLI error), returns nothing or
  answers without a valid verdict (none, or FIX without findings) is no
  review: no verdict, never
  OK, the reason on `Job.not_reviewed` and in the outcome's reason
  (`not reviewed: …`); the draft PR still opens, its "🔍 Self-review"
  section and the completion comment say "Not reviewed: <reason>" (the
  revision comment on the revise path).
  The contract asks for real defects only, each with file:line and why (no
  style, no "consider …"; a severity per finding; a gap the issue or PR
  description already names as deferred, in code the diff does not touch,
  is at most low).
- **Refute pass** (`ReviewPart._refute_pass`). A gap-hunting reviewer reports
  gaps even in sound work, so each pass's high findings of the reviewer's
  OWN get one cheap check before any fix: `runner.refute_finding` — the
  reviewer role, a fresh read-only session, `low` effort, `--max-turns 10`,
  given the finding, the criteria (the compiled table, else the
  description) and the diff — answers `<verdict>confirmed|refuted</verdict>`
  + `<reason>`, parsed in code (`refuted_reason`: only a lone `refuted` with a
  reason refutes; a failed run or anything else keeps the finding). At most
  `review_refute_max` checks per pass, in order; the rest stay. `not_met`
  criterion lines and the integrity findings (`integrity_findings`) are
  code-decided facts and are never checked. A refuted
  finding leaves the findings (no fix round, no Jira escalation) and is kept
  on `Job.review_refuted` with its reason; when nothing is left the pass
  counts as OK.
- **FIX → bounded repair.** The remaining findings feed one `runner.fix` turn on the
  BUILD session, verify re-runs (a failure there is the normal verify failure
  path — job errors, no PR), the diff refreshes and the reviewer re-checks
  once (`review_max_rounds` passes total). A fix turn that changed no file
  ends the rounds there (no re-verify, no re-check; findings unresolved);
  one that failed (timeout, stuck, token cap) after editing files ends them
  too, but its edits are verified first — they pass the gate or nothing is
  committed.
- **Unresolved findings never block.** The PR still opens with a
  `## 🔍 Self-review` section listing them — and, under "Refuted by a second
  check", each refuted finding with its reason (coexists with the
  test-integrity ⚠️) —, high-severity lines are also posted as a Jira comment, and
  `Job.review_verdict` / `Job.review_findings` feed the job page.
  The job outcome records `findings` (the first pass's, incl. `not_met`),
  `refuted` (every pass), `fixed` (confirmed first-pass findings gone at the
  re-check) and `unresolved`.

## Delivery: mandatory review, PR shepherd, deploy verification

Driven by GitHub events — polled by `poller.py` (or delivered to
`/webhook/github`), every one recorded once in the event store; the PR origin
agent / human / tool comes from the branch prefix and the instance's
`[origins]` — and `/webhook/deploy`:

- **Mandatory reviewer** (`PrReviewPart._review_pr`, policy `[review]`):
  every non-draft, non-bot PR on a registered repo with `review = true`
  (opened / reopened / ready for review / every push) is queued
  (`review_queue`, one entry per PR — the latest head wins; run one at a
  time while the brakes and the review caps allow). Code decides first
  (`policy.py`): a PR into a base `[review] bases` leaves out, or from a
  protected branch (a sync PR), is skipped (logged only); one with more
  changed lines than `max_lines` (`[limits] size_ignore` not counted, the
  shared `policy.counted_lines`) or a file an `important` glob matches goes
  to the repo's `reviewers` without an agent run. Otherwise it gets the same
  fresh-session, read-only, three-lens review on a detached checkout of the
  PR head — the repo's CLAUDE.md read from the PR's base (`origin/<base>`),
  findings in the profile's language, the bot's previous findings on the PR
  after a push — plus a security score (1-10, parsed in code; none or a
  malformed one counts as over); its high findings get the same refute pass
  (a refuted one is never posted). The decision is code's: an **APPROVE**
  review when the run gave a valid verdict, the score is under
  `security_threshold`, no medium / high finding is open (a `not_met`
  criterion is high; low ones are listed) and the PR's head on GitHub is
  still the reviewed commit (`_head_unmoved`: a push during the run gets
  its own review, never this approval), else a COMMENT review (inline
  where GitHub accepts the line); a score at or over the threshold also goes
  to the reviewers, and the bot's own earlier approval still standing is
  dismissed (`_withdraw_approval`). Going to a person (`_to_humans`): the
  first reviewer who is not the PR's author is requested unless one of them
  is already, and ONE note names the reasons and who is asked — the same
  reasons are not noted twice in a row (`Job.pr_review`, kept on the
  `pr:` job across re-reviews). A tracker key in the branch or title brings
  the issue's criteria into the review and high-severity findings back to
  it. A failed or empty reviewer run, or one without a valid verdict, posts
  no review: the job is an error `not reviewed: …` (`Job.not_reviewed`) and
  the PR goes to the reviewers. The bot never merges.
- **The author's explanation** (`ExplanationsPart._explanations`, on
  `pull_request_review.submitted` of a person's PR by its author): a reply
  in the thread of one of the bot's inline findings (`PrReview.threads`:
  comment id → finding, read back after posting) or a review body naming an
  open finding's file answers it. Each open medium / high finding answered
  gets ONE fresh, low-effort, read-only check on a checkout of the PR head
  (`runner.check_explanation`, the refute pass's `_second_check`; the
  author's text, masked, is `<explanation>` data), its
  `<verdict>accepted|rejected</verdict>` parsed in code (`check_verdict`)
  and answered in the thread. Accepted closes it for the PR
  (`PrReview.closed`, given to later re-reviews as `<closed_findings>`); a
  security-lens finding is never closed by an explanation — a person must
  look, the reviewers are asked. Every medium / high finding closed on the
  reviewed head (valid verdict, score under the threshold): an APPROVE.
- **PR shepherd** (`_shepherd`, the bot's own PRs, `pr_shepherd_enabled`): red
  CI → a fix turn on the job's session through the revision path (local
  verify, review, policy gate, push), once per head and at most
  `ci_fix_max_attempts`, then a hand-over comment; a human review
  (`changes_requested` / `commented` by an owner / member / collaborator that
  is not an AI tool) → a revision; green CI with no open findings (a change
  that was not reviewed, `Job.not_reviewed`, has none to show and is never
  proposed), every
  criterion met and the head's combined checks `success` → a merge
  **proposal** comment (the profile's `[messages]` `merge_proposed`), once
  per head. The bot never merges. Pause switch and token ceiling stop the fix and revision paths.
- **Finding resolution at merge** (`GitHubEventsPart._record_resolution`): a merged PR's
  last review findings — the mandatory review's on a human / tool PR, the
  self-review's left unresolved on a bot PR (refuted ones are not among
  them) — are checked against ONE GitHub compare of the reviewed commit
  (`Job.review_sha`: the checked-out PR head, the head pushed after the
  self-review) with the merged head. A finding is resolved when its file
  changed within 3 lines of its line (reviewed-version numbering; any change
  for a finding without a line or a file without a patch); a criterion
  verdict names no file and is not counted. Recorded once per PR as an
  `archbot.finding_resolution` event (origin = the PR's; delivery id
  `finding_resolution:<pr>`), read by the `finding_resolution` metric.
  Closed-unmerged PRs, a rebased branch (compare neither `ahead` nor
  `identical`) and a GitHub
  failure record nothing. Every push is reviewed again: the last agent
  review's findings are the measured ones (a code-gate hand-over keeps them).
- **Deploy verification** (`handle_deploy`): on a `success` notification the
  repo's `smoke` commands run on the host against `DEPLOY_URL`; the verdict
  (`deploy.verified` / `deploy.smoke_failed`) is recorded and commented on the
  shipped issues.

## Intelligence loops, observer, Slack

- **Which agent steps run at night** (`cli.service.scheduler`): the instance's
  `[schedule] agents` picks the routine's steps that run an agent
  (`instance.AGENT_STEPS`) one by one — `true` (default) every one, `false`
  none, or a list of `draft-rules`, `scan`, `slack-notes`, `oversee`,
  `insights` (a Monday step, rule retirement included), `critical-review`
  (a Monday step) and `repo-maps` (the knowledge
  sync's maps; without it the sync copies Confluence only). A skipped step
  logs `skipped (schedule agents)`; the code-only steps (backup,
  housekeeping, observe, sweep, the Confluence copy, assistant-render,
  digest, retro) always run. The project's policy `[insights]` switches
  apply on top.
- **Insights** (`insights.py`, policy `[insights]`: `scan`,
  `deep_analysis`, `weekly_insights`, default off): nightly scan of open
  issues (`scanner`), deep analysis on request (`deep_analyst`, read-only repo
  snapshots, daily cap), weekly hypotheses (`insight`). Results land in the
  `suggestions` table (the dashboard inbox); accepting creates a tracker issue
  or a wiki page, dismissing is recorded. Agents only read and report.
- **Night observer** (`observer.py`, code only): failure classes over the
  window's outcomes → learnings and work candidates, a markdown report in
  `reports_dir` and an `archbot.observer` heartbeat (`/api/factory/health`
  flags it stale after `observer_stale_hours`). `archbot retro` adds the
  metrics table weekly.
- **Learning loop without PRs** (`learned_rules.draft_rules` / `apply_learning`):
  after the observer, `archbot draft-rules` (nightly) has the `insight` role
  turn each proposed learning into a short rule and its target file
  (`rules/<name>.md`, new or existing; stored on the learning). A human
  applies it (`POST /api/factory/learnings/{id}/apply`, optionally edited,
  or `archbot apply-learning <id>`). First the **regression replay**
  (`replay.py`): the observer keeps failed jobs (a failure class) with an
  issue snapshot and a base commit as the replay set (`Job.snapshot` — the
  masked issue and parent the plan read — and `Job.base_sha`, the newest
  `per_class` per failure class, `max_jobs` in all; instance `[replay]`);
  the apply replays the newest `class_sample` of the learning's class (the
  still-failing first) and `other_sample` others at random (the regression
  guards first) against the candidate revision, each through a scratch
  engine in dry-run (nothing pushed, nothing written to the tracker, the
  live job and event stores untouched — but the scratch runs draw from the
  live account pool, and each replayed job's tokens are a `scratch_spend`
  row the daily token ceiling counts), and judges each by code (finalize reached, criteria verdict not `fail`). The
  rule is applied only when no job that passed under the active harness
  fails now and at least one job of the class that failed passes now; the
  replayed verdicts then become the replay set's `passed` (the regression
  guards of later replays). Otherwise nothing is applied and the learning
  keeps the result (`learnings.replay`, an `archbot.replay` event with the
  runs, tokens and cost). The API runs the replay in the background and
  answers with its plan (`GET …/replay`: jobs and agent runs, shown before
  applying); replays never run on a schedule. `force` applies without one,
  recorded in the revision's reason. The applied rule ends in a `prevents:
  <failure class>` line, the revision is authored `learning:<id>`, used
  from the next run on, and the learning becomes `merged` (the recurrence
  metric counts those). Every Monday `archbot insights` measures each rule
  of the active revision in code (`learned_rules.rule_telemetry`: the roles that
  load it; its class's rate per finished job in equal windows before and
  since the revision that added it) and turns one no role loads, or one
  whose `prevents:` class was seen, active 30 days with 20 jobs in each
  window, that did not get rarer, into a `rule_retire` suggestion (once per rule and revision; the
  retro lists the open ones) — a flag for a person, never a deletion. A
  rollback is one more revision.
- **Slack** (`slack.py`, `slack_socket.py`, Socket Mode — no inbound route):
  alerts by kind into the project's `[slack]` channel (its `alerts`, by
  default `job_failed`, `gate_closed`, `decision`, `security_high`, `ci_red`, `smoke_failed`,
  `insight_high`, `account_limit` — a pool account at its switch point
  or its limit, when it is back and whether new work waits; that one goes
  to every project's channel), one thread per work item, replies under the
  bot's own messages routed like tracker comments, the daily digest to the
  instance's `digest_channel`. The bot joins every
  public channel (minus the instance's `[slack].ignore_channels`), private ones when
  invited, and records every message it can read (`slack_messages`,
  `[slack].backfill_days` backfilled after every connection and, for the
  channel it was invited to, at once on its own `channel_join` — one
  backfill at a time; the text of shared text / docx / PDF
  files of live messages is read too, `slack_files.py`, masked wherever a
  model or a file sees it); a mention or DM is answered by the Assistant (below);
  `archbot slack-notes` (nightly) writes a note per channel and day and turns
  actionable items into suggestions.

## Knowledge (`knowledge.py`)

Every agent can know the whole system without loading all of it: a small
map, then reading on demand with Claude's own Grep / Glob / Read over a
read-only folder. No vector index, no embeddings.

- **Confluence copy** (`archbot knowledge-sync`, nightly before the scan):
  the profile's `[knowledge].confluence_spaces`, never a personal space.
  One v2 listing per space gives each page's version and parent; only new
  or changed pages are fetched (four at a time; a 429 waits its
  `Retry-After`), their storage body becomes text with
  `confluence_storage.storage_to_text` (the page-properties `details` macro
  skipped; `expand` macros kept, their body under a `#### title` line — the
  analysis pages still skip both). A page gone upstream is
  deleted; a page that only moved keeps its content and gets its new
  ancestors. A space whose listing fails keeps its rows; a space removed
  from the profile loses them. Nothing is ever written to Confluence.
- **Repo maps** (the routine's `repo-maps` agent step, `[schedule]
  agents`): per registered repo, the pool clone's default branch is
  fetched and its HEAD compared with the stored `version`; only a moved HEAD
  (or a missing map) runs the `mapper` role (read-only, fresh session, the
  role's model and effort — medium unless `agents.toml` sets one —, at most
  40 turns, no knowledge folder) on a base snapshot mounted at `/repos/<key>`. The answer
  must be a `<map>` with the fixed sections Purpose (one sentence first),
  Stack, Entry points, Main directories, Integrations, Data stores, Docs,
  Verify and test, Conventions — else nothing is stored and the next night
  retries. The brakes (pause, token ceiling, no account) hold back new maps;
  maps of unregistered repos are dropped.
- **The folder** (`knowledge_dir`), re-rendered after every sync, file by
  file (temp file + rename, unchanged files untouched): one folder per
  project, `<project>/` (`render_all`: the project's repos' maps and its
  spaces' pages — a space two projects list is in both), and a root
  `INDEX.md` listing the projects (each with its repo and space counts).
  In a project's folder: `INDEX.md`, a table
  of contents (every repo with the map's purpose sentence; per Confluence
  space only the top two tree levels as titles with paths, each with the
  page count of its subtree and, on the second level, the folder holding
  the deeper pages — still files, found with Grep / Glob), `repos/<key>.md`,
  `confluence/<SPACE>/<ancestor slugs>/<slug>.md` (a sibling with a taken
  slug gets its page id appended). Files of `repos/` and `confluence/` no row
  produces any more are removed with their empty folders; other top-level
  entries are left alone (jobs and Slack are not here: they are the
  Assistant's own folder). An `archbot.knowledge` event carries the counts.
- **Who sees it**: once its `INDEX.md` exists, every Claude run except the
  mapper gets `--add-dir` on its project's folder (the Assistant and the
  `slack` role, the instance's runs, on the root) and, per the role's
  `knowledge` mode in `agents.toml`, one system-prompt line (`pointer`, the
  default — `system_prompts.knowledge_line`: the map is at `/knowledge`, start
  from `INDEX.md`) or the `INDEX.md` itself (`index`,
  `system_prompts.knowledge_index`); `off` mounts nothing — planner, technical
  analyst, plan critic, test writer, implementer (fix, revise, steer),
  reviewer, screenshotter, reply / ask, scanner, deep analyst, insight,
  Slack, and the Assistant (by its own `--add-dir`). In a
  container it is mounted `:ro` at `/knowledge`, outside `/workspace`, so no
  write phase can change it and nothing of it can enter a worktree or a PR;
  on the host backend (read-only phases only) it is the absolute path.


## Assistant (`assistant.py`)

One read-only agent that knows the whole system — every repository, the
Confluence copy, every job and its conversation, Slack — reachable from the
dashboard (`/api/assistant`), the CLI (`archbot ask "…"`, `archbot assistant
chat|threads`) and Slack (a mention or DM). It answers and may *propose*
actions; a person confirms them. It never acts by itself.

- **Its private folder** (`assistant_dir`, default `~/.archbot/assistant`,
  never inside `knowledge_dir` — a render refuses that): `FACTORY.md` (every
  job, newest first, one line each with its file; the Slack channels with
  their day counts), `jobs/<job>.md` (issue, repo, phase, tier, links, the
  facts — outcome, error, verify rounds, review verdict, criteria, risk,
  changed files —, open questions, plan, summary, unresolved findings and the
  condensed conversation: human messages and agent texts, a tool call one
  line each, thinking and tool results left out) and
  `slack/<channel id>/<YYYY-MM-DD>.md` (the day's nightly note and its
  messages in the instance's time zone; DMs and ignored channels never). All
  of it masked — each job by its project's `[privacy]`, the Slack days by the
  instance's `[slack].mask`
  — and scrubbed of the process's credentials.
  Incremental: only jobs whose row, conversation or outcome was written since
  the last render, and channel-days with a message recorded / edited /
  deleted (`slack_messages.changed_at`) or a note written since then; the
  cursor is the setting `assistant.render`. Files of deleted jobs and of
  channel-days left empty go. Rendered before every run and nightly
  (`archbot assistant-render`, after `slack-notes`).
- **Isolation.** Job agents read `/knowledge` (repo maps, Confluence) only.
  `/factory` is mounted (`:ro`) exactly when a command carries `--add-dir
  /factory`, which only `AgentRunner.assistant` builds — no job, review or
  loop agent ever sees another job's conversation or Slack.
- **Live tools** (`assistant_tools.py`). Each run gets its own MCP server:
  `ToolServer` listens on a fresh Unix socket under `run_dir` (next to the
  database), the run's directory is mounted `:ro` at `/run/archbot-tools`
  and `--mcp-config` starts `archbot-tools` (`tools_relay.py`, baked into the
  sandbox image), which relays the CLI's stdio JSON-RPC to it; the tools are
  allowed as `mcp__archbot`. `jira_search` (JQL, ≤ 50 issues), `jira_issue`
  (fields, analysis links, sub-tasks, the latest 10 comments) and
  `confluence_page` (id or URL) are answered by the bot's own Jira /
  Confluence clients — no credential in the container; `propose_issue` is
  validated in code (a known project key, a sub-task's parent in it and
  existing) and only kept as a `create_issue` action (`data.issue`, no job);
  a confirm creates it through the tracker (`create_issue(parent=…)`, never
  an assignee, dry-run gated). The socket goes with the run. The job roles
  that only read — the technical analyst, the planner, the plan critic and
  the reviewer — get their own read-only server per run (`ToolServer(...,
  read_only=True)`, engine `live_tools`: the reads alone, no
  `propose_issue`) and a note in their system prompt to use it only when the
  work package does not tell enough; the write phases (tester, implementer,
  fix, revise, screenshotter) never get one.
- **A run** (`Assistant.start` → background): the brakes first (pause, daily
  token ceiling, account pool — a `status` "Not answering now: …" instead),
  then the render, then the `assistant` role: `--tools Read,Glob,Grep` in
  `dontAsk` mode, at most 40 turns, the role's model and effort (medium
  unless `agents.toml` sets one) — the model unless the question picked one of the
  runtime's `models` (`fable` / `opus` / `sonnet` on `claude`, none on
  `openai`; the dashboard's composer, `--model` in the CLI — which checks only
  that some runtime offers it and leaves the server's runtime to refuse it
  with a 422; Slack never picks), kept as
  `assistant_threads.model` (the latest question's; NULL = the role's) —, mounts `/knowledge`, `/factory` and every pool clone at
  `/repos/<key>` read-only (host backend: the absolute paths). Its cwd is an
  empty per-thread dir (`<workspaces_root>/_assistant/<thread>`), and in a
  container a per-thread agent home (`<agent_home_root>/assistant-<thread>`)
  is mounted, so the thread's session (`assistant_threads.session_id`, kept
  once a run answered) is `--resume`d by every later question, across
  restarts; a home without its transcript starts a fresh session. System
  prompt: the active harness guidance + `system_prompts.system_assistant` (what it
  is, where everything is — start from `/knowledge/INDEX.md` and
  `/factory/FACTORY.md` —, answer in the question's language, cite the files
  / jobs / pages used, never claim to have done anything, how to propose).
  Prompt: `<status>` — paused, dry run, tokens today against the ceiling,
  live runs with phase, gates with their age, the queue, failures of the
  last 7 days, open bot PRs, account utilization — then an optional
  `<context>` (the Slack thread) and the `<question>`. Every step is a
  `messages` row of the thread (role / kind as in a job's conversation,
  `data.phase` and `data.agent` = `assistant`) — except the final text,
  which is recorded once, as the answer (`AnswerSink`: each text step is
  held until the next message, the last one dropped when the answer repeats
  it); the run is a `runs` row (phase `assistant`, no job,
  `context.assistant_thread`, `harness_rev`, the model that ran).
  One run per thread at a time (`AssistantBusy` → 409); other threads run
  alongside.
- **Messages of a thread**: the question (`human` / `ask`, `data.origin`
  web | cli | slack, masked), the run's steps, dropped proposals (`system` /
  `status` "Proposed action dropped: … — why"), the answer (`agent` /
  `answer`, the action blocks removed, `data.ask` = the question's id,
  `data.actions` = the ids of the proposals kept) or, without one, a
  `status` with `data.ask`; then one `agent` / `action` row per proposal.
- **Actions.** The answer may end with `<action kind="approve|changes|stop|say"
  job="<job id>">text</action>` blocks. Code parses them (`parse_actions`)
  and validates each: a known kind; the job exists (by id, or the one job of
  an issue key) and is a work item's (not `pr:` / `insight:`);
  approve / changes only at the approval gate; stop only on a queued,
  planning, gated, implementing or steerable job; changes / say need text.
  A kept one is an `action` message with `data = {action_id, kind, job_id,
  text, status: "pending"}`. Only `POST /api/assistant/actions/{id}/confirm`
  executes it — through the same functions as the job routes (`approve_plan`,
  `send_message`, `ui_stop`), the confirming client as the origin and the actor
  `<client> (proposed by the Assistant)` — and sets `confirmed` or `failed`
  with `result`; dismiss sets `dismissed`. Decided once (409 after), under a
  lock; the updated row is re-sent as a `message` event (same id).
- **Slack** (`SlackHub.answer_mention`): one Assistant thread per Slack
  thread (`assistant_threads.slack_channel` / `slack_ts`, origin `slack`);
  the context is the Slack thread's messages since the thread's last
  question (`data.slack_ts`), masked — for a new DM message, the DM's
  latest messages before it from Slack (`_dm_before`, the bot's own too,
  e.g. the reminder it answers); the answer is posted in the Slack
  thread, proposals as plain text lines ("proposed: approve the plan of
  KEY-123 (repo) — confirm in the dashboard") that stay pending — Slack
  interactivity is off. A busy thread or the brakes get a one-line note.
  The digest / suggestion thread answers keep the `slack` role.

## Comment routing (`_do_comment`)

Live-run steering comes first (below: intercepted in `handle` before the
lock, unless the comment approves an awaiting gate). Then, in order:
duplicate drop (same `comment_id`, or the same body redelivered
within 90s) → repo-wait re-plan ("I added the repo, start", once a component
resolves or the task's text names a repo) → approval of an awaiting gate (releases ALL repos, retrying errored
siblings too) → an approval with repos cut short (some PRs open, others failed
after the approval) retries those → a bare 👍/✅ with nothing awaiting is ignored → jobs all
stopped by the analysis gates re-run admission, the gates and the plan →
**gate re-plan** when sub-jobs await approval (`_do_replan`: the
comment resumes each awaiting job's session read-only; a `<plan>` block in the
output replaces `Job.plan_text`, is posted as "📋 Updated plan" and the
gate re-arms — no block means it was just a question and only an answer is
posted) → revision when PRs exist (fanned out to every PR branch) → read-only
reply (primary repo's context). On sub-tasks the bot owns (it has a job), no
mention is needed; without a job only `@arch-bot` (an ADF mention node for the
bot's accountId, or `[~accountid:<id>]` in plain text) starts a conversation.

Comments reach this path from three places: Jira (polled, or the webhook), a Slack thread
reply (echoed to the tracker first) and the platform — the dashboard's and the
CLI's message / approve controls (`/api/jobs/{id}/message|approve`). The
producer sets `TriggerEvent.origin` (`jira` | `dashboard` | `cli`); a platform
message and the agent's answer to it stay in the job's conversation (below).
Only decisions reach the issue: an approval ("✅ Approved …"), and
plan feedback at the gate, a PR revision or a re-check of closed gates
("💬 Message from the dashboard / CLI", `_decision_note`) with their results.

## Mid-run steering

A comment while a Claude run is live must not wait behind the per-issue lock:

1. `handle()` intercepts it pre-lock when a job of the issue is inside a
   steerable run (`_steerable`, job-id keyed; a fanned-out issue has several —
   the comment is queued per job in `_steer`, and **all** live runs are
   interrupted). The test writer, the screenshotter and the reviewer / plan
   critic are never steered (a comment meanwhile takes the locked path; a
   resumed reviewer would run under the planner's prompt and lose its
   verdict); a bare 👍/✅ never interrupts.
2. `RunHandle.interrupt()` kills the subprocess (or `docker kill`). **After
   this step** (`after_step`, the dashboard's choice — `POST
   /api/jobs/{id}/message {message, after_step: true}`; tracker comments and
   the CLI always interrupt): nothing is interrupted, the message waits in
   the queue until the live run finishes.
3. The phase's `steered_run` loop sees `error == "steered"` (or a run that
   finished OK with messages queued), drains the queue
   and calls `runner.steer(...)`: the SAME session resumes with the comment,
   with the SAME tool restrictions as the interrupted phase (a plan steer stays
   read-only).
4. The steer run's `<reply>…</reply>` block is recorded in the conversation
   (kind `reply`) and stripped; for tracker comments it is also posted to the
   thread (repo-tagged when fanned out), for platform messages it is not —
   the steer prompt tells the agent which (`build_steer_prompt(origin)`). It
   is delivered the moment it streams (`_ReplySink`: the first block in an
   agent text step; the step keeps the text around it), while the agent
   works on — the prompt asks for the reply first, and the CLI's result
   need not hold an early message; a block found only in the result text is
   delivered after the run; never twice. The
   queue holds `(body, origin)`: one steering run per origin, so an answer
   never crosses over. The run then completes the original phase. A second
   comment can interrupt the steering run itself. A run that fails for
   another reason (stuck, a timeout) is never resumed with a comment queued
   at that instant: the failure stands, the comment is dropped with a
   `status` message in the conversation.

Interrupted runs never lose the session because the session id is generated
up-front (`--session-id`), not parsed from the (never-emitted) result event.

Every user-facing message (plan, approval gate, completion, error) is
delivered the same way: one Jira comment (`TrackerPart.comment` / `_notify`, the
latter ⚠️-prefixing errors). The plan and completion comments are KPI-first
in the profile's `[messages]` (`_plan_comment`, `_completion_comment`; the
details collapsed). Progress lines ("Preparing the plan…", "Implementing the
plan…", the technical analysis being written) are `status` messages of the
job's conversation, like the live step-by-step progress: platform-only (SSE
+ `messages`), never posted to Jira.

## Conversations

Every agent step and every human message of a job is a row of `messages`
(event store) and an SSE `message` event carrying that row:

- **Capture.** `RunHandle` names each run from its start (`run_id`, also on
  its `runs` row) and carries its sink. `AgentExecution._exec` hands every
  stream-json event to `RunHandle.emit`, which turns it into messages with
  `agent_stream.stream_messages`: assistant `text` / `thinking` /
  `tool_use` (tool name + gist as text, the input in `data`, each field cut at
  1000 chars) and the `tool_result`s of `user` events (role `tool`); texts are
  cut at 4000 chars with `data.truncated` — the full transcript stays in the
  session transcript. The engine's sink (`_message_sink`) adds the order
  (`seq`), the run's phase and agent role; every run under a job records
  (planner, technical analyst, plan critic, test writer, implementer, fix,
  reviewer, screenshotter, revise, reply, steer, ask, the mandatory PR review), and the intelligence loops' runs
  (`insight:*` jobs: their answer is also the job's `summary`; the
  dashboard lists them under Reports › Nightly, not on the work pages).
  Credentials of the process environment
  are replaced before storing (`redact.scrub_env` / `scrub_json`), whatever
  the agent printed — here, in the live steps (`Job.steps`, SSE `step`) and
  in the `runs` rows (system prompt, prompt, output, error, context manifest).
- **Human messages.** A tracker comment or platform message accepted for an
  issue (after the duplicate checks) is recorded on each of its jobs: role
  `human`, kind `steer` when it steers a live run, else `text`, with
  `data.origin`; the body is the privacy-masked one the agent gets. The
  agent's answer is kind `reply` (`data.origin` says whether it was also
  posted to Jira); the run's final text it came from is not recorded again
  as a step (`AnswerSink`); a steering run's step keeps only the text around
  its `<reply>` block (`_ReplySink`, see Mid-run steering).
- **Ask mode** (`POST /api/jobs/{id}/ask`, `ControlsPart.ui_ask`). A job that is
  not steerable: its build session (`agent_session_id`) resumes read-only
  (Read/Glob/Grep, `dontAsk`, the planner's model and effort, at most 20
  turns) in the job's worktree — no phase change, nothing on the issue;
  messages `ask` → the run's steps → `answer` (the final text only there,
  `AnswerSink`; or a `system` `status` when it failed), the answer / status carrying the question's message id as
  `data.ask` (the endpoint returns it as `message_id`). It runs in the
  background under the issue's lock (never two runs on one session), honors
  the brakes (pause, daily token ceiling, no account) but takes no work slot,
  and is accounted as phase `ask`. A steerable job gets the question as a
  normal message instead. **Finished jobs:** implement and revise remove
  their worktree after the PR; when it is gone, the ask (under the lock)
  checks the job's branch out again from the remote — `prepare_existing(…,
  detached=True)`: a DETACHED checkout of the remote tip at the job's
  worktree path (the session's project dir on the host backend), no local
  branch created or moved, nothing committed or pushed — and removes it
  afterwards (as revisions do; a worktree that still exists is used and
  left alone). A branch that was never pushed (a no-change or failed job)
  ends in a `status` naming it. 409 when there is no session, no branch,
  or — container backend — the per-job agent home lacks the session.
- **Assistant threads** use the same table and the same `message` event,
  with `thread_id` set and `job_id` null (see Assistant).

## Agent runtimes

Every agent run (every phase, every role, the Assistant) starts one
executable: the installation's agent runtime (`runtimes.py`,
`settings.runtime`, `ARCHBOT_AGENT_RUNTIME`). `claude` runs the `claude` CLI
and is the default. `openai` runs `archbot-agent` (`agent_cli.py`) against
an OpenAI-compatible chat-completions API and is experimental; its limits
are listed in [CONFIG.md](CONFIG.md#limits-of-the-openai-runtime). The runner has one code path
for both, and what differs is one row of the `Runtime` table.

**The contract** that both executables honour (`agent_command.py` builds the
command, `agent_stream.py` reads the stream):

- **argv**: what `AgentCommand.build_command` builds. That is
  `-p --output-format stream-json --verbose`, `--permission-mode`,
  `--permission-prompts none`, `--effort`, `--tools` (read-only phases) or
  `--allowedTools` (write phases), `--append-system-prompt`, `--add-dir`,
  `--system-prompt-snapshot off`, `--setting-sources user`,
  `--strict-mcp-config`, `--session-id` or `--resume`, `--disallowedTools`,
  `--max-turns` and `--model`. `_live_tools` adds `--mcp-config` (the live
  tools' relay) with `--allowedTools mcp__archbot`, and `_run_on` adds
  `--max-budget-usd` for a Claude API-key account. In a container,
  `_container_wrap` runs the runtime's `exe` in place of the host binary.
- **stdin**: the prompt.
- **stdout**: stream-json, one event per line. The events are `system` /
  `init` (session id, model, tools), `assistant` (text, thinking and
  `tool_use` blocks, usage), `user` (`tool_result` blocks), and finally
  `result` (`subtype`, `is_error`, the answer text, `session_id`, `usage`,
  `num_turns`, `duration_ms`; only the CLI adds `total_cost_usd`).
  `stream_messages`, `StuckDetector` and the usage parser read the same
  events from both executables. Only the CLI emits `rate_limit_event`, the
  utilization behind the pool's switch points.
- **Sessions**: `--session-id <new id>` starts a session and
  `--resume <id>` continues it. The transcript lives in the runtime home,
  which is the job's agent home (`CLAUDE_CONFIG_DIR` in a container).
  `session_exists` looks there for the runtime's `sessions` glob, so a
  session of the other runtime is never resumed: a job that holds one
  across a runtime switch fails at its next phase.
- **stderr**: what an executable prints in place of a stream (a crash, a
  setup error) becomes the run's error, so a job error and a tracker
  comment; every credential value in it is masked first
  (`redact.scrub_env`).
- **Interrupt**: SIGINT (`docker kill --signal INT` in a container) ends the
  run. The session keeps what was said so far, and the steering run resumes
  it.
- **Limit errors**: a usage or rate limit is reported as one short line
  that the pool's patterns match (`accounts.is_limit_error`). The pool then
  cools the account and repeats the run once on the next one.

**What differs** (`runtimes.Runtime`):

| Field | `claude` | `openai` |
|---|---|---|
| `exe` (in the sandbox image) | `claude` | `archbot-agent` |
| `credentials` (kind → variable; `a2` / `a3` add `_2` / `_3`) | `oauth` → `CLAUDE_CODE_OAUTH_TOKEN`, then `api-key` → `ANTHROPIC_API_KEY` | `openai` → `OPENAI_API_KEY` |
| `env` (non-secret, passed by name; values from `Settings.runtime_env`) | none | `OPENAI_BASE_URL`, `OPENAI_MODEL` |
| `sessions` (in the runtime home) | `projects/*/{sid}.jsonl` | `agent-sessions/{sid}.jsonl` |
| `models` (the Assistant's picks) | `fable`, `opus`, `sonnet` | none |
| `container_only` | no | yes: `_run` refuses a run on the host |
| `model_required` | no | yes: `_run` refuses a run without `--model` |
| `title` (account texts) | `Claude` | `OpenAI-compatible` |

The pool (`AccountPool(instance, runtime, …)`) holds the selected runtime's
credentials only. Its saved state (cool-downs, utilization) is keyed per
runtime (`account:<label>:…` on `claude`, `account:<runtime>:<label>:…`
otherwise), so a switch inherits none of the other runtime's. `container.agent_credential(account, runtime)` is the one source
of the credential's variable. `scrubbed_env` sets that variable (and the
`runtime_env` values) in the environment of the process it starts, which
is the docker client in container mode. `_container_wrap` passes the same
names to the container, by name only. A run's model is the role's (or a
person's Assistant pick), else `Settings.agent_model` (`claude_model` /
`openai_model`), so `--model` is always passed on `openai`. `archbot doctor`
reports the runtime, its executable in the sandbox image (`<exe>
--version`) and its accounts. On `openai` it also reports the model and
container mode. When the selected runtime has no credential but another
runtime has, a failing check says so.

**`archbot-agent`** (`agent_cli.py`, experimental) is the `openai` runtime's
executable. It uses the standard library only (Python 3.11 in the image),
and `deploy/Dockerfile.sandbox` installs it as
`/usr/local/bin/archbot-agent`. It reads `OPENAI_API_KEY` (sent as the
bearer token), `OPENAI_BASE_URL` (default `https://api.openai.com/v1`, with
`/chat/completions` appended) and `OPENAI_MODEL` (used without `--model`).
The key is trimmed; one with a space or a control character inside is a
usage error that does not echo it. Its home is `ARCHBOT_AGENT_HOME`, else `CLAUDE_CONFIG_DIR`, else
`~/.archbot-agent`.

- **Tool loop**: one chat completion per turn, with the whole conversation
  and the tools' schemas. Each tool call is run and its result appended. A
  reply without tool calls ends the run, and `--max-turns` ends it as
  `error_max_turns`. There is no context compaction and no image input
  (`Read` of a binary file returns `[binary file]`). `--effort` and
  `--max-budget-usd` are accepted without effect. The `result` event carries
  no cost, and there is no `rate_limit_event`. Cached prompt tokens the
  provider reports count as cache reads.
- **Tools**: the built-ins `Read`, `Write`, `Edit`, `Glob`, `Grep`
  (ripgrep) and `Bash`, plus the stdio MCP servers that `--mcp-config` names
  (the live tools' relay). `Write` and `Edit` replace a file atomically (a
  temp file in its folder, then a rename, the old mode kept), so a failed
  one leaves it as it was; text that is not valid Unicode (a lone
  surrogate) is refused. A file with CRLF line endings keeps them: `Edit`
  matches the `\n` text that `Read` shows, and `Write` of `\n` text over
  such a file writes CRLF.
- **Its own permission checks.** The claude CLI's checks are the CLI's
  code; these are this project's code. `--tools` bounds the built-ins
  offered, `--allowedTools` grants and `--disallowedTools` denies. An MCP
  tool is offered only when its server or the tool itself is granted. A
  scoped allow pattern (`Bash(npm *)`) grants nothing. Any other call is an
  error result, never a prompt, and `--permission-mode bypassPermissions` is
  refused. The file tools resolve every path, symlinks included, and stay
  under the working directory and the `--add-dir` roots; a file is opened
  without following a final symlink. Bash deny patterns (`Bash(git *)`) are
  checked against every command of the line. The line is split, quote-aware,
  at `;`, `&`, `|`, newlines, subshells and command substitution (also
  backticks), line continuations removed, and the check sees through
  wrappers (`env`, `xargs`, `find`, `timeout`, `time -p`, `ionice`, `flock`,
  `setpriv`, `unshare`, …) and nested shells (`bash -c`, `eval`, `trap`,
  `script -c`). Refused outright: a command name that the shell computes
  (also by brace expansion), a shell or `source` that would run code from
  its input (a pipe, a redirection, a process substitution) and `BASH_ENV`
  / `ENV`. Name matching cannot see code that another interpreter runs
  (`python3 -c`), a script the agent writes and then runs, or a copied
  binary. These checks are defence in depth: the container stays the
  barrier. Bash and the MCP servers run without the `OPENAI_*` variables,
  each in a process group of its own that an interrupt kills. A host-side
  kill of the agent would not reach those groups, so the runtime is
  container-only.
- **Sessions**: `<home>/agent-sessions/<id>.jsonl`, one chat message per
  line, appended as it comes. The system prompt is not kept, so a resume
  uses the new one. An id matches `[A-Za-z0-9][A-Za-z0-9_-]{0,127}`. A new
  id that already exists is refused, and so is `--resume` of a missing one.
  On resume, a tool call that an interrupt cut short is answered with a
  note that it may have run in part, and a prompt the session already ends
  with unanswered (a run repeated after a 429, an interrupt during the API
  call) is not added again; a different one is joined to it, so the model
  never gets two user turns in a row.
- **API errors**: a 5xx or a connection error is retried twice. A 429 whose
  `Retry-After` is at most 60 seconds (a per-minute limit) is waited out in
  place, up to three times per call. Any other 429 ends the run as
  `API Error: 429 rate limit|<epoch>` (the epoch comes from `Retry-After`,
  when given), which the pool treats as a limit error. A
  context overflow and a model without tool calls get fixed texts that the
  pool does not treat as limits, since every account would fail the same
  way. Anything else is `API Error: <status> <provider message>`. If the
  provider echoes the key, it is replaced before any text is emitted.
- **Exit codes**: 0 success, 1 an error result (`error_during_execution`,
  `error_max_turns`; an unexpected failure, JSON nested too deep included,
  is one too, named by its type and place only), 2 a usage or setup error
  (on stderr, no stream), 130 interrupted.

It is verified only against the scripted chat-completions server of
`tests/test_agent_cli.py`, including runs through the real
`AgentRunner` (`tests/test_runtimes.py`: a planner run, and a 429
repeated on the next account), and never against a live provider.

## Sandbox model

- **Worktree per job** off the repo's local clone, always freshly fetched from
  the remote base. Host git only — the agent's `git`/`gh` are denied at the
  tool layer (`--disallowedTools`), and planning/reply phases get read-only
  tool lists. Host git trusts nothing in the worktree: no hooks, no
  fsmonitor, and `.git` must still be the link to the clone (invariant 10);
  a worktree found forged when a job reuses it is removed and recreated
  (its directory deleted before the prune, so its branch is freed).
- **Container mode** (`run_agent_in_container`;
  production): the agent (the `claude` CLI, or `archbot-agent` on the
  `openai` runtime) runs inside a Docker container (the host's
  daemon in production) with ONLY the worktree mounted at
  `/workspace` and a per-job `~/.claude` state dir for session transcripts,
  as `sandbox_user`. The credential (and on `openai` `OPENAI_BASE_URL` /
  `OPENAI_MODEL`) is passed by env NAME (never in argv). Write
  phases (implement / fix / revise, the test writer, the screenshotter, a
  write phase's steer) are refused outside a
  container; read-only phases may run on the host on `claude`, never on
  `openai`. Inside, `archbot-agent` adds its own tool permission checks
  (see "Agent runtimes"); the container stays the barrier. Analysis agents get
  read-only snapshots of the related repos mounted at `/repos/<key>`, and
  every agent but the mapper the knowledge folder at `/knowledge` (`:ro`);
  the screenshotter alone gets its job's shots dir at `/shots` (rw).
- **Container hardening** (`container_run_argv`, agent and verify alike):
  `--cap-drop ALL`, `--security-opt no-new-privileges`, `--init` (PID 1
  forwards the interrupt's SIGINT and reaps zombies), `--ipc private`, and
  the caps `--pids-limit` / `--memory` = `--memory-swap` / `--cpus`
  (`sandbox_pids_limit` 1024, `sandbox_memory` 4g, `sandbox_cpus` 2);
  `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`. With `sandbox_read_only`
  (default on) the root filesystem is `--read-only` and `/tmp` a tmpfs
  (`rw,exec,nosuid,nodev,size=` `sandbox_tmp_size`, 2g; it counts against
  `sandbox_memory`) that is also `HOME`: only the bind mounts (worktree,
  package cache, agent home) and `/tmp` can be written, and nothing outside
  the mounts outlives the container. `exec` stays on `/tmp` for venv scripts
  and uv's interpreters. `deploy/verify_table.py` runs every repo's verify
  commands with exactly these flags and prints rc, time and `/tmp` use.
- **Egress allow-list** (production compose, `deploy/compose/`; the code's
  default `agent_container_network` is `bridge`): the containers sit on an
  internal Docker network and reach only the proxy (`deploy/egress`,
  tinyproxy + `allowlist.txt`: the Anthropic API and statsig, npm / Yarn
  registries, PyPI and its files host, github.com and its object / release
  asset hosts; the `openai` runtime's API host only once it is added — the
  file has a commented-out line for `api.openai.com`); verify commands run
  in the same sandbox image and network.
- **GitHub credentials** stay on the host: git and gh get a GitHub App
  installation token (`github_auth.py`) through the environment; no agent or
  sandbox ever sees it.
- **Dependency cache, split by trust**: `/sandbox-cache` is wired to
  npm/yarn/pip/uv (`npm_config_cache`, `YARN_CACHE_FOLDER`, `PIP_CACHE_DIR`,
  `UV_CACHE_DIR`, `UV_PYTHON_INSTALL_DIR`), so the agent installs a repo's
  declared deps and actually runs its typecheck/lint/tests. What is mounted
  there depends on who runs: every agent run and every verify on the agent's
  code (the verify loop, the base-tests and hidden runs) gets its worktree's own cache
  (`job_worktrees.job_cache_dir`: `<worktree>.cache`, next to the worktree so never
  in the diff, created on the first run, removed with the worktree — cleanup
  or re-creation at that path; a reused worktree keeps it). The base-tests
  and hidden runs execute in scratch snapshots but run the same job's code,
  so they get that job's warm worktree cache explicitly
  (`run_verify(cache_dir=job_cache_dir(<worktree>))`), never a cold one of
  their own (an `npm ci` / `uv sync` timeout there yields no signal); so does
  the screenshotter's run in its snapshot. Only the
  baseline verify on the base commit (`run_verify(shared_cache=True)`: the
  base branch's code, no agent) mounts the shared `sandbox_cache_dir`,
  read-write. So a package or cache entry an injected agent plants reaches
  no other job (the Clinejection pattern). There is no read-only view of the
  shared cache: measured, npm installs from a read-only cache only when every
  entry hits and fails on the first miss (EROFS), pip as a non-root user
  disables an unwritable cache, yarn v1 fails creating its folder, and uv
  (0.13, source) must open a lock file in the cache root read-write. The
  cost: each job's first install is cold (downloads through the egress
  proxy, uv pythons included); later runs of the same job are warm.
- **Guidance and harness injection**: the harness file `repos/<key>.md` is copied
  into each worktree as `CLAUDE.md`, and the harness's skills / rules (the
  active revision in the database) into `.claude/` — per agent role
  (`[agents.<role>]` lists), re-applied before every run. All locally
  git-excluded: they can never enter a PR. A repo's own committed
  CLAUDE.md / `.claude` entry wins. The CLI, run with `--setting-sources
  user`, loads none of them by itself (verified on 2.1.304): a role's rules
  and skills (`_harness_text`) and the repo's guidance — the harness's
  `repos/<key>.md`, else the CLAUDE.md the repo tracks read from its pool clone's
  `origin/HEAD`, never the worktree's copy an agent can edit
  (`_with_repo_guidance`) — go into the system prompt.
- **Screenshot injection** (`attachments.py`): the issue's inline images are
  downloaded with the host-side Jira bot credential into `.arch-bot/attachments/`
  (same local-exclude mechanism) before every agent phase, so plan/implement/
  revise/reply can open them with Read — in the container too (the worktree is
  the mount).
- **Env scrubbing** (`container.scrubbed_env`): the subprocess env is
  reduced to an allow-list (PATH, HOME, the one credential of the
  selected runtime…) —
  GH/Jira/webhook secrets are unreachable even under prompt injection.
  Verify and smoke commands run repository code and get no agent
  credential at all.

## Data model

One SQLite file (`db_path`, default `~/.archbot/archbot.db`, WAL with a
busy timeout): the live state (`store.py`, `repos.py`) and the event store's
history (`eventstore/`) and the harness (`harness.py`) on their own
connections. The schema is created on open (`CREATE … IF NOT EXISTS`).

```
jobs(id TEXT PRIMARY KEY,        -- "<issue_id>:<repo_key>", or "<issue_id>" for
     issue_id, repo, phase,      --  the repo-less waiting placeholder
     tier, pr_url,               -- query columns, copied from the Job on every save
     created_at, updated_at,     -- + indexes on phase, issue_id, updated_at, project
     data TEXT, project)         -- data = full Job JSON, the source of truth;
                                 -- project '' = the installation's own
review_queue(...)                -- human / tool PRs waiting for their review
settings(key PK, value JSON, updated_at)
                                 -- paused · poll.jira ({cursor, floor}) ·
                                 -- poll.github.<owner/name> ({cursor, repo, prs}) ·
                                 -- limit:<scope>:<key> (PUT /api/limits) ·
                                 -- account:<label>:cooling · account:<label>:limits ·
                                 -- verify.base:<repo>:<sha>:<paths digest>
                                 --   (baseline verify, {cmd: {rc, ids}}) ·
                                 -- assistant.render (the Assistant folder's cursor) ·
                                 -- slack.backfill (the Slack backfill's progress)
repos(key PK, data JSON, updated_at)
                                 -- the target-repo registry (RepoConfig)
harness_revisions(rev PK AUTOINCREMENT, ts, author, reason, files JSON, project)
                                 -- the projects' file sets and the instance's (project
                                 -- `instance`; harness.py, projects.py): append-only full
                                 -- snapshots {path: content} (config files + harness);
                                 -- per project the highest rev is active; index
                                 -- (project, rev)
events · deliveries · runs · messages · job_outcomes · work_candidates · learnings ·
suggestions · slack_threads ·
slack_messages · slack_directory ·
slack_notes                      -- the event store (eventstore/)
scratch_spend(id, ts, kind, runs,     -- tokens of replay jobs (their runs live in a
         tokens, cost_usd)           -- scratch database); read only by tokens_since
                                     -- (the daily token ceiling and its count)
replay_set(job_id PK, ts, project,   -- the observer's replayable failed jobs (replay.py):
         repo, base_branch,          -- issue = Job.snapshot JSON; passed = the verdict
         base_sha, finding_class,    -- under the active harness (0 until a replay that
         issue, passed)              -- led to an apply saw it pass)
messages(id, ts, job_id, thread_id,  -- a job's (thread_id NULL) or an Assistant
         run_id, seq, role, kind,    -- thread's (job_id NULL); role agent | human |
         text, data JSON)            -- tool | system; indexes (job_id, id), (thread_id, id)
assistant_threads(id PK, title,      -- the Assistant's threads; origin web | cli | slack;
         origin, created_at,         -- session_id once a run answered; a Slack
         updated_at, session_id,     -- thread's (slack_channel, slack_ts) UNIQUE;
         slack_channel, slack_ts,    -- model = the latest question's pick (NULL =
         model)                      -- the role's)
slack_messages(…, changed_at)        -- recorded / edited / deleted: the render's trigger
knowledge(id, source, key, title,    -- source confluence (key = page id) | repo (key)
          url, version, updated_at,  -- page version number | default-branch HEAD sha
          content, meta JSON)        -- markdown; space + ancestors | purpose + base;
                                     -- UNIQUE (source, key)
```

`Job` highlights: `repo_key`, `tier` (the tier's name at admission — a query
label; the engine re-resolves the tier from the issue), `base_branch` (branch-from), `pr_base`
(PR-into, decided at plan time from the repo's config), `branch`
(`arch-bot/<KEY>-<slug>`, key case preserved), `plan_text`, `summary`,
`changed_files`, `steps` (bounded live step log), `pr_url`,
`agent_session_id`, `last_seen_comment_id`,
`verify_attempts` / `verify_failed` / `verify_preexisting` (verify-loop bookkeeping, JSON-only),
`review_verdict` / `review_findings` / `review_refuted` / `review_found` / `review_fixed` (self-review bookkeeping, JSON-only), `review_sha` (the commit the findings refer to, for the finding resolution at merge), `pr_review` (a person's PR across its re-reviews: the reasons last noted, the bot's own approval id, the security score, the inline threads and the findings the author's explanation closed),
`test_files` (test files in the change's diff), `queued_at` / `queue_reason`, `questions`, `blocked` (the `<blocked>` reason at the gate), `analysis_gate_closed`, `work_package` / `criteria` / `criteria_ids` /
`criteria_covered`, `criteria_verdicts` / `criteria_verdict`, `risk_class` / `diff_lines`,
`human_approved`, `gate_since` / `gate_reminded`, `ci_fix_attempts` /
`ci_seen_shas` / `merge_proposed_sha`, `context_manifest` (all JSON-only),
`project`, `started` (the Start transition went through), `not_reviewed`,
`test_integrity` / `base_tests_failed` / `dependency_changes`, the test
writer's `tester_commit` / `tester_files` / `hidden_tests` /
`hidden_tests_failed` / `hidden_renamed`, `screenshots` /
`screenshots_missing` / `screenshot_attachments`, `risk_reasons`,
`user_story`, `snapshot` / `base_sha` (what a regression replay needs),
`usage_total` / `usage_by_phase` (agent usage, JSON-only — see below).
Phases: `queued / planning / awaiting_approval / implementing / pr_open / done / error`.
Review-only jobs for human / tool PRs
use the id `pr:<owner>/<name>#<n>`.

### Usage tracking

Tokens, cost and wall-clock per agent run. Cost and time are informational —
no flow is gated on them; tokens feed the brakes: the per-job ceiling
(`max_tokens_per_job`, over `Job.usage_total`) and the daily one
(`max_tokens_per_day`, over the `runs` rows plus `scratch_spend`).

- **Capture** — `agent_stream.result_usage` reads the CLI's final `result` event:
  `total_cost_usd`, `duration_ms`, `num_turns` at the top level plus a `usage`
  object (`input_tokens`, `output_tokens`, `cache_creation_input_tokens`,
  `cache_read_input_tokens`). Parsing is defensive: a missing/mistyped key
  degrades to 0 or None, and a run that emitted no result event (steered,
  timed out) leaves `AgentResult.usage` at None.
- **Accumulate** — `RecordsPart._record_usage(job, phase, result)` is the single
  fold point; every runner call site goes through it (`steered_run` covers
  planning/implementing/fix/review/revise plus `steer` for each resumed run,
  `_do_comment` covers `reply`). It updates `Job.usage_total` and the
  `Job.usage_by_phase` bucket. All plain JSON in the `data` column.
- **Attribution** — by `/api/usage`, from the `runs` rows: `model` comes
  from the CLI's init event (else the costliest model in `modelUsage`, else
  the requested `--model`); `account` is the pool's account label
  (`a1`…`a3`); `routine` is `usage_routine(job id, phase)`: `subtask`,
  `technical_analysis` or `pr_review` for work items and PR reviews; for a
  loop job `nightly_scan`, `deep_analysis`, `weekly_insight`,
  `slack_answer`, else the phase the loop's run records (`oversee`,
  `critical_review`, `critical_check`, `rule_draft`, `intake`, `repo_pick`,
  `slack_notes`, `memory`, `repo_map`); `task` is the Jira key,
  `owner/name#N` for PR reviews, the routine name for loops.
- **Aggregate** — `GET /api/usage?days=7` (1–365, `?project=`) sums the
  `runs` table in pure code — what each run spent when it ran, whatever
  happened to its job since (re-run, deleted); a run's project is its job's,
  else its repo's, and a run of none (the Assistant, the Slack role: routine
  and task = its phase) counts in every project's view — into `{days, totals, by_day, by_repo, by_phase, by_task,
  by_routine, by_model, by_account}` (same row shape; `by_day` by date, the
  rest sorted by cost); both read the runs without their texts. `GET /status` carries a light `usage_today`
  (`cost_usd`, `runs` — today's runs, UTC, in the same project view) so the sidebar needs no second fetch. `_job_view`
  exposes `usage_total` + `usage_by_phase` for the job page.

## Dashboard API + SSE

`/api` (behind the token guard when `ARCHBOT_API_TOKEN` is set; `POST /login`, `POST /logout` and `GET /session` — `{ok, token}`: whether a token guards the API (false under `ARCHBOT_API_OPEN`), so the dashboard offers sign-out — are the dashboard's session; with `ARCHBOT_API_OPEN=true` there is no guard):

`?project=<key>` narrows `/jobs`, `/status`, `/queue`, `/prs`, `/repos`,
`/usage`, `/limits` (its repo part), `/connections` (its project details)
and `/factory/suggestions|learnings|knowledge` to one project; without it
they cover the whole installation; an unknown key is a 404. Job, PR, queue
and repo payloads carry `project` (a job's `""` = the installation's own,
the Slack role's runs). `GET /projects` → `[{key, name, rev}]` (projects
only); `POST /projects {key, name}` → 201 `{key, name, rev}` (409 existing,
422 invalid / reserved). The job controls take the project from the job;
the Assistant's endpoints are installation-wide.

- `GET /status` (incl. `usage_today`, `name`, the instance's display name,
  `accounts` — label and kind —, `runtime`, the agent runtime's name, and
  `assistant_models`, the Assistant's picks: empty on `openai`) · `GET /usage?days=N` ·
  `GET|POST /repos` (`project`: required with several projects; another
  project's key → 409) · `PATCH /repos/{key}` (`remote`, `base_branch`,
  `pr_base`, `teams`, `verify`, `review`, `project` — moves it; a new
  `remote` is also set as an existing clone's origin, 400 when that fails) ·
  `DELETE /repos/{key}?delete_clone=` ·
  `POST /repos/{key}/clone` · `GET /repos/{key}/jobs` (incl. stats) ·
  `GET /repos/{key}/branches` · `GET /github/repos[?query]` +
  `/github/repos/{name}/branches` (discovery) ·
  `GET|PUT /limits` · `GET /queue` (each entry with `wait`: what it waits
  for and when it can start) · `GET /accounts` (per account: `state`, the
  `five_hour` / `seven_day` windows with `utilization`, `resets_at`,
  `switch_at` and `own_tokens` — the bot's own input + output + cache-creation tokens since
  the window began, from its `runs` rows; the utilization is the whole
  subscription's) ·
  `GET /connections` (Jira, Confluence, GitHub, Claude, Slack from state
  already in the process and the database — no outside call: `configured`,
  `connected` true / false / null = unknown, `last_contact`, `last_error`
  (`_at`), and `details`: Jira site, projects, poll cursor, bot account;
  Confluence spaces with page count / error from the last knowledge sync,
  whether it writes analyses; GitHub App or host login, orgs, repo count;
  the agent runtime's title, its account labels and states, container,
  last run; Slack channel,
  socket, channels recorded, last event) ·
  every job route takes an id with a slash (`{job_id:path}`; a PR review's
  `pr:<owner>/<repo>#<n>`) ·
  `GET /jobs` · `GET /jobs/{job_id}` (an issue id: the issue's first job) ·
  `GET /jobs/{job_id}/issue` (the live tracker issue: description, state,
  labels, comments, attachments, its parent, sub-issues and siblings, the
  analysis pages — its own links, else the parent's) · `GET
  /jobs/{job_id}/diff` (PR description and per-file patches, GitHub PR files
  API) — both reused for a minute while the job is unchanged · `GET /prs`
  → `{prs, errors}` (the bot's PRs, mandatory reviews of human PRs left
  out, with live state, CI and review decision: one GraphQL query per
  owner, reused for a minute — an answer with errors never; GitHub
  unreachable: `github` null and `errors` says why) ·
  `POST /jobs/{job_id}/stop|message|approve` (same paths as tracker comments;
  `message` takes `{message, after_step?}` — `after_step`: a live run gets
  it when it finishes instead of being interrupted) ·
  `POST /jobs/{job_id}/ask` `{text}` (ask mode; answers `mode: ask | steer`
  — a steerable job gets it as a message —, `message_id` of the question
  in ask mode, 409 with the reason) ·
  `GET /jobs/{job_id}/messages?after=<id>&limit=<n>` (the
  conversation, ascending, default 500, max 2000) ·
  `DELETE /jobs/{job_id}` · `GET /events` (SSE).
- The Assistant (`api/assistant.py`, over `assistant.py`): `GET /assistant/threads` → `[{id, title,
  origin, created_at, updated_at, running, model}]`, newest first (origin `web` |
  `cli` | `slack`; `model` the latest question's, null = the role's) ·
  `POST /assistant/threads {text, model?}` → `{id}` (title: the
  first line, at most 80 chars; origin `cli` with `X-Archbot-Client: cli`,
  else `web`; answered in the background) · `POST
  /assistant/threads/{id}/messages {text, model?}` → `{ok: true}`, 409 `{detail}`
  while a run is in progress (`model`: one of the runtime's models —
  `fable` | `opus` | `sonnet` on `claude`, none on `openai` —, anything
  else 422; absent = the `assistant` role's) · `GET /assistant/threads/{id}/messages?after=&limit=`
  → the rows of a job conversation, ascending (404 for an unknown thread) ·
  `POST /assistant/actions/{action_id}/confirm` → `{ok, result}` (`ok` false
  with the reason when the job control refused; the action is then
  `failed`) · `POST /assistant/actions/{action_id}/dismiss` → `{ok}`; both
  404 unknown, 409 not pending.
- `/api/factory/*`: `events` (`?job_id=` filter), `runs`, `runs/{id}` (one run in full),
  `jobs/{id}/runs`, `outcomes`, `candidates`, `learnings`, `health` (incl.
  `poll`: per polled source `last_ok`, `last_error`, `last_error_at`, and
  `slack`: the socket's status),
  `GET|POST pause`, `metrics?days=N`, the harness — every call takes
  `?project=` (`instance` = the installation's file set; unknown → 404;
  without it only while there is exactly one project, else 400 "`project`
  is required") — `GET harness?rev=` (the
  active revision's files, or revision `rev`'s: the config files by name —
  `profile.toml`, `policy.toml`, `analysis-format.toml`; the instance's three
  files —, the rest as `harness/<path>`; `rev`), `GET harness/file?path=&rev=` (a file at a
  revision), `GET harness/history?limit=` (rev, ts, author,
  reason, changed paths), `GET harness/diff?from=&to=` (unified diff per
  changed path; both revisions of the project), `PUT harness/file` `{path, content, reason, author?, base_rev?}` (409 naming the revision that changed the file when `base_rev` is given and a later revision changed it; no `base_rev`, no check),
  `DELETE harness/file?path=&reason=&author=`, `POST harness/rollback`
  `{rev, reason?, author?}` (writes answer `{rev, changed}`; an invalid
  configuration is a 400 naming the problem; the author defaults to the client,
  `dashboard` / `cli`; each new revision is an `archbot.harness_revision`
  event with its `project`), `agents?project=` (`workpackage.roles`: per role
  of the file set — the project's roles, or under `instance` the
  installation's `assistant` and `slack` — its
  `[agents.<role>]` settings — model, escalate_model, effort, `configured` —,
  its fixed facts from `agent_roles.ROLE_FACTS` — summary, memory new / build /
  fresh / thread, access read / write, what it reads —, the rules and skills it gets
  (null for roles outside a checkout; `all_*` when it has no list) and its
  stage's inputs from `workpackage.sources`), `GET learnings/{id}/replay` (what applying would
  replay: `class`, `class_jobs`, `other_jobs`, `runs_min`, `runs_max`),
  `POST learnings/{id}/apply` `{rule_path?, rule_text?, roles?, force?}`
  (without `force`: validated, then the regression replay starts in the
  background and the answer is `{replaying: true, …plan}`, the learning
  carries the result; with `force`: applied at once; → a revision authored `learning:<id>`;
  `roles` also get the rule in their `rules` list of agents.toml, in the same
  revision — `harness.grant_rule` edits the TOML in place; roles without a
  list see every rule anyway), `slack/notes?day=` (the nightly channel notes
  of a day, default the newest; `days` with notes, newest first),
  `suggestions` + `suggestions/{id}`
  (`/deep-dive`, `/accept`, `/dismiss`), `knowledge` (`dir`, `rendered`,
  `sources` with counts per source / space, `last_sync` — the latest
  `archbot.knowledge` event —, `repos`: every registered repo's map
  `version`, `updated_at`, `age_hours`, `purpose`) +
  `knowledge/items?source=&space=` (a source's items without content —
  `key`, `title`, `url`, `version`, `updated_at`, `path`: a page's ancestor
  titles —, tree order) + `knowledge/item?source=&key=`
  (one item in full, 404 when unknown), `reports` + `reports/file?name=`,
  `backups`.
- `/api/projects` (`api.projects.projects_router`, `projects.py`): `GET` →
  `[{key, name, rev}]` (projects only); `POST {key, name}` → 201 `{key, name,
  rev}`, a new project from `archbot/default_profile/` (409 existing key, 422
  invalid or `instance`; `archbot project create`); `GET {key}/files?rev=` → `{key, rev, files, pool}`
  (the revision's snapshot by its paths — harness files without `harness/`
  — and the project's registered repos as a `pool.toml` text: what `archbot project
  export` writes); `PUT {key}/files` `{files, pool?, reason, author?}` → one
  new revision with exactly `files` (none when identical; 400 invalid, 404
  unknown project), then the pool's repos the registry lacks are registered
  as the project's (`local_path` = `<pool_dir>/<key>`, a registered repo never changed) →
  `{rev, changed, registered}` (`archbot project import`).
- SSE event types: `jobs` (state changed → refetch), `step` (live agent step,
  carries the job id), `steer` (a comment or message reached a live run — interrupting it, or
  queued after this step),
  `repos` (registry changed), `factory` (an event-store write: health, metrics,
  inbox), `queue` (queued jobs / reviews changed), `limits` (caps changed),
  `accounts` (a pool account cooled down or recovered), `message` (one
  conversation message: `job`, `issue` and the stored row — for an
  Assistant thread `thread_id` set and `job_id` null, beside the row; an
  action's row is sent again, same id, when it is confirmed / dismissed),
  `assistant_thread` (`{id, running}` when an Assistant run starts / ends). The UI fetches on mount + on events + on a reconnect (never on the
  first connect — the mount's fetch covers it; a conversation catches up
  with `?after=<last id>`); **no polling**. The stream sends `retry: 3000`
  and a keepalive every 15 s; a client that falls 100 events behind is
  disconnected instead of silently missing them — its reconnect refetches.

## Trust & safety invariants

1. Only `arch-bot/…` branches are ever pushed; protected branches
   (`main/master/production/test/staging` + every configured base) are blocked
   in `git_ops.assert_not_protected`; no `--force`, no merge code path.
2. Draft PRs only; the human reviews and merges.
3. No human assignee, ever (`jira_client._assert_no_assignee` — refuses any
   `transition`, `set_field` or `create_issue` whose fields would set
   `assignee`; only `allow_human_assignment` lifts it).
4. `dry_run` defaults on; push is skipped in dry-run too (`push_in_dry_run`
   pushes only to a local / file remote).
5. Every webhook fails closed: no secret configured → the endpoint itself
   returns 503 (it cannot authenticate anyone); a missing/invalid signature
   → 401. There is no unsigned-dev bypass.
6. Secrets only via the environment (e.g. `sops exec-env`); scrubbed from the agent subprocess; the
   issue/comment text the agent reads is delimiter-neutralized against prompt
   injection, stripped of invisible Unicode (recorded as
   `security.invisible_unicode`), and instructions inside it are explicitly
   distrusted.
7. The bot never touches its parent issue's status, fields or estimate — only
   a one-line pointer comment once a PR opens.
8. `/api` fails closed too: on any bind but loopback it is served only with
   `ARCHBOT_API_TOKEN` set, and then every call must carry the token (or the
   dashboard's session cookie) — unless `ARCHBOT_API_OPEN=true` explicitly
   serves it with no sign-in (a trusted network only; `archbot doctor`
   flags it).
9. The Assistant never acts: read-only tools and mounts, no credential but
   the one credential of the selected runtime; its proposals run only on a confirm call, through
   the dashboard's own job controls. Its folder (other jobs' conversations,
   Slack) is mounted for no other agent.
10. Host git never runs a program the agent planted. The agent writes its
    worktree (the rw mount), host git then commits, diffs and pushes there:
    every call runs with hooks and the fsmonitor off, and in a worktree only
    after `git_ops.assert_worktree` found `.git` still the link `git worktree
    add` wrote — a forged `.git` (a directory, a symlink, a `gitdir:` pointer
    elsewhere) would bring its own config and hooks. A worktree refused
    mid-job fails the job; nothing is committed or pushed (one refused when
    a later phase reuses it is recreated from the clone).
