# Configuration reference

All settings come from environment variables with the **`ARCHBOT_`** prefix
(pydantic-settings; see `archbot/config.py`). Secrets are environment
variables too, injected at runtime — e.g. from a sops-encrypted file with
`sops exec-env secrets.env '<cmd>'`; the bot never reads plaintext secret
files (see [DEPLOY.md](DEPLOY.md) §3). The secrets are also accepted without
the prefix, under their conventional names (noted below).

A variable with the `ARCHBOT_` prefix that no setting reads (a misspelt
name would leave its setting at the default without a word) stops
`archbot serve` and `archbot scheduler` with an error naming it, never its
value, and fails the
`ARCHBOT_* variables` check of `archbot doctor`. The few `ARCHBOT_` names that
are not settings (the CLI's `ARCHBOT_URL` / `ARCHBOT_PROJECT`, those only
docker compose reads, …) are listed in `OTHER_ENV` in `archbot/config.py`.

In the compose deployment, the compose file (`deploy/compose/docker-compose.yml`) sets
the data paths (under `ARCHBOT_DATA`), the docker sandbox (image, user,
network `archbot-sandbox`, egress proxy) and `ARCHBOT_HOST` (from
`ARCHBOT_BIND`) / `ARCHBOT_PORT`, and passes through only
`ARCHBOT_DRY_RUN`, `ARCHBOT_API_OPEN`, `ARCHBOT_BACKUP_COPY`,
`ARCHBOT_MAX_CONCURRENT_JOBS`, `ARCHBOT_SANDBOX_MEMORY` (default `3g`),
`ARCHBOT_JIRA_BASE_URL`, `ARCHBOT_INSTANCE_DIR`, `ARCHBOT_POLL_SECONDS`,
`ARCHBOT_GITHUB_ORG`, `ARCHBOT_GIT_AUTHOR_NAME` / `_EMAIL`,
`ARCHBOT_AGENT_RUNTIME`, `ARCHBOT_OPENAI_BASE_URL`, `ARCHBOT_OPENAI_MODEL`,
the secrets (`JIRA_BOT_EMAIL`, `JIRA_BOT_API_TOKEN`, `GITHUB_APP_ID`,
`GITHUB_APP_PRIVATE_KEY`, `ARCHBOT_API_TOKEN`, the Jira, GitHub and deploy
webhook secrets, `SLACK_BOT_TOKEN` / `SLACK_APP_TOKEN` and the account
credentials `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY` and
`OPENAI_API_KEY`, each also with `_2` / `_3`), and, for the scheduler's `--at`,
`ARCHBOT_NIGHTLY_AT`. Any other setting keeps its default there until the
compose file passes it (see [DEPLOY.md](DEPLOY.md)).

## Instance profile

Everything organization-specific is data in a **profile**, never code:
tracker transition names, approval words, tier triggers, custom field ids,
the language the agent writes user-facing text in, the policy, the agent's
global guidance, the PR template, the agent roles, and the skills/rules
injected into every worktree.
See `archbot/profile.py` (and `profile_messages.py`, `analysis_format.py`, `agent_roles.py`, `instance.py`); the neutral default ships in
`archbot/default_profile/`. `examples/acme/` is the reference setup: an `instance/` and a `projects/acme/` (profile, policy, analysis format, pool, harness) that load with `archbot project import`.
The whole profile — `profile.toml`, `policy.toml`, `analysis-format.toml`
and the **harness** (guidance, PR template, agent roles, rules, skills) — is
the **project**'s file set in the database, versioned (see "Harness" below;
`projects.py`). The profile directory only seeds an empty database (the
project is keyed by its profile's `name`); after that the database is the
source of truth, and an edit through the API, the dashboard or the CLI
applies without a restart. `archbot project export DIR` writes a revision
back as a profile directory, `archbot project import DIR` makes one the
project's new revision.

**Several projects.** One installation runs one project or several: the
profile directory seeds the first, `POST /api/projects` `{key, name}` (the
dashboard's Settings → Projects, `archbot project create KEY --name NAME`)
adds one from the package's default profile (key `^[a-z][a-z0-9_-]{0,31}$`,
`instance` reserved; 409 for an existing key, 422 for an invalid one), then
its files are edited like any project's. A tracker issue belongs to the
project whose `[tracker] project_keys` holds its key's prefix (the keys are
unique across the projects: a write that lists another project's key is
refused); an issue no project lists is recorded as `tracker.unrouted` and
ignored (with a single project every issue is its). A GitHub or deploy
event belongs to the project of its repo; every repo belongs to one project
(repo keys are unique across the installation). The work queue and the
global caps are the installation's; per-repo caps, approval words,
transitions, tiers, privacy, policy, agent roles and harness are each
project's. Project-scoped calls without `project` work only while there is
exactly one project (400 `project` is required otherwise).

What the whole installation shares — the product's display name, the
timezone, the PR origins, Slack recording and masking, the nightly schedule,
the global work caps, the account pool and the installation's own
agent roles (`assistant`, `slack`) — is the reserved file set **`instance`**
(`instance.toml`, `guidance.md`, `agents.toml`), versioned the same way
(`?project=instance` on the harness endpoints, `archbot --project instance
harness …`, `archbot project export|import DIR --key instance`). A key of
the instance in a project's `profile.toml` / `policy.toml` / `agents.toml`
fails the write, naming where it belongs.

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `profile_dir` | `ARCHBOT_PROFILE_DIR` | *(empty → `archbot/default_profile`)* | The profile directory that seeds an empty database's project (validated as a whole; an invalid one fails the start). Not read otherwise. |
| `instance_dir` | `ARCHBOT_INSTANCE_DIR` | *(empty → `archbot/default_instance`)* | The directory that seeds the `instance` file set when the database has none (reference: `examples/acme/instance/`). Not read otherwise. |

Layout:

```
<profile>/
  profile.toml          name (required: the project's key when it seeds), language,
                        [tracker] (project_keys — the tracker projects the poller
                        watches —, transitions (start, review required; stop
                        optional), approval_words, approval_prefixes,
                        approval_vetoes, approvers (who may approve by a
                        comment: "asked" — the person the bot asked when
                        the plan reached the gate, the parent's reporter else
                        the sub-task's, fixed then (a reporter changed later
                        does not move it); nobody to ask: the dashboard
                        approves —, "reporter", "parent_reporter" or account
                        ids; empty = anyone; a refusal of a Slack reply is
                        said in its thread),
                        slack_approves (a Slack thread reply may approve, as
                        the account [slack] people maps its user to; default
                        true; the Slack alert points anyone it does not map
                        to the issue), hotfix_issue_types, chore_labels,
                        security_labels, high_review_priorities, gate_remind_days,
                        gate_expire_days, [tracker.fields] business_analysis /
                        technical_analysis — URL custom fields of the parent),
                        [privacy] (mask, patterns), [slack]
                        (channel, alerts, mirror_comments, people — tracker
                        account id → Slack user id: tagged at the approval
                        gate, and who a Slack reply is —, finding_file_words /
                        finding_dismiss_words — a reply in a finding's thread
                        that files it as a tracker issue or dismisses it, from
                        one of people (read as one word: case, emoji,
                        mentions and punctuation ignored; a filed finding
                        is never dismissed or filed again); empty = off —,
                        merge_reminders —
                        Slack users tagged in the nightly `archbot sweep`
                        reminder of the bot's approved, unmerged PRs; empty =
                        off —, merge_reminders_dm — the same reminder as a
                        direct message to the person asked to approve each
                        PR's plan, when people maps them; false = off —,
                        merge_reminders_authors — the people's own PRs that
                        are open, ready and approved with no change request
                        standing: a polite direct message to the author,
                        their GitHub login mapped by [pr] github_users and
                        then people; false = off —, critical_channel — the
                        weekly critical review's channel id; empty = off), [intake] (jql — the
                        new issues that get a read-only first look on the
                        issue, empty = off —, per_day, since_days,
                        candidates_jql — sub-tasks the bot could take, listed
                        nightly in the channel by `archbot sweep` when their
                        repo has verify commands and their parent links a
                        business analysis; empty = off; intake.py),
                        [knowledge] (see
                        "Knowledge"), [pr] (template — the file's harness path —,
                        the PR body's labels migration_banner, none,
                        parent_label, business_analysis_label,
                        technical_analysis_label, extras_heading; ui_paths
                        globs, screenshots, screenshot_note — see
                        "Screenshots of a UI change"; draft — the bot's PRs
                        open as drafts, default true, false = ready for
                        review (never merged by the bot) —; github_users —
                        tracker account id → GitHub login — and
                        default_reviewers: each PR asks the GitHub user of
                        the person asked for the work for a review, else
                        the default reviewers, best effort),
                        [messages] (the comment texts — see "Tracker comments")
  policy.toml           (optional) [risk] [limits] (max_diff_lines, _stretch, max_files, size_ignore,
                        max_tokens_per_job) [limits.repo.<key>] [implementer]
                        [flow] [insights] [review] [review.repo.<key>] — see
                        "Policy and brakes" and "Mandatory reviewer" below
  pool.toml             (optional, import / export only — not part of a revision)
                        the repository pool: [[repo]] key, remote, base_branch
                        (default main), pr_base, related, verify, smoke, review,
                        teams — `archbot project import` registers the keys the
                        database does not have yet as the project's (never
                        changes a registered one), `archbot project export`
                        writes the project's registered repos
  analysis-format.toml  (optional) analysis pages: space_key, title suffixes
                        ("<KEY> · <suffix>"), [business] / [technical] required
                        headings (full + short template), table column names,
                        criterion id pattern, evidence types, open-question
                        status values (open, decided) and the "no questions"
                        row's value, sub-task max hours
  harness/              the harness (seeded with the config files: rev 1, author `seed`)
    guidance.md         the agent's global guidance, prepended to every phase
    pr-template.md      PR body; placeholders {migration_banner} {title}
                        {tracker_lines} {summary} {migration_files} {extras}
                        (required) and {user_story} (optional: the text above
                        the business analysis's criteria table, else [pr] none)
    agents.toml         the project's agent roles, [agents.<role>] (see "Agent roles")
    skills/<name>/      its SKILL.md in the system prompt of the roles that list it
                        (agents.toml), and copied to <worktree>/.claude/skills/<name>
    rules/<name>.md     in the system prompt of the roles that list it, and copied to
                        <worktree>/.claude/rules/<name>.md — the CLI runs with
                        --setting-sources user, so it never loads either from the
                        worktree itself (AgentCommand._harness_text, ≤ 20,000 chars)
    repos/<key>.md      the repository's CLAUDE.md, by repo key: in the system prompt
                        of every agent run on that repository (≤ 12,000 chars) and
                        copied to <worktree>/CLAUDE.md for the agent's own reads
                        (git-excluded, never committed; skipped when the repository
                        tracks its own CLAUDE.md). Without one, the CLAUDE.md the
                        repository tracks — from its pool clone's origin/HEAD, never
                        the worktree's editable copy — goes into the system prompt.
                        Edit it with PUT /api/factory/harness/file?project=…

<instance>/             the three files flat (instance.InstanceConfig)
  instance.toml         name (the display name: dashboard, review / digest /
                        insight / worklog texts; default "archbot"), timezone
                        (default UTC), [origins] (tool_branch_prefixes,
                        tool_authors), [slack] (ignore_channels, backfill_days,
                        files, digest_channel, assistant_in_public, mask, patterns — see "Slack"),
                        [schedule] (nightly_at, refresh_hours, reminders_at, agents — see
                        "Knowledge"), [limits] (the
                        global caps — see "Work caps and the queue" —,
                        max_tokens_per_day, max_auto_issues_per_day), [accounts]
                        (see "Account pool"), [replay] (per_class,
                        max_jobs, class_sample, other_sample — see "Night
                        observer and retro"); unknown keys are refused
  guidance.md           prepended to the installation's own roles' prompts
  agents.toml           [agents.assistant], [agents.slack] (see "Agent roles")
```

### Harness

`harness.py`, table `harness_revisions` (one history per project, column
`project`): every change (dashboard, CLI, an import, an applied learning) is
a new revision — a full snapshot of the files above (`profile.toml`,
`policy.toml`, `analysis-format.toml` at its root, the `harness/` files
without that prefix) with its author and reason; the highest one is active,
old ones are kept, and a rollback is a new revision carrying an older one's
files. The profile directory is read only when the table is empty; edit
through the API afterwards (`/api/factory/harness…`, `/api/projects…`, see
ARCHITECTURE.md). A change is used from the next read on — the next agent
run, the next approval comment, the next policy gate; no restart, no deploy —
and every run records the revision it used (`runs.harness_rev`).

A write needs a reason and, sent with the revision it read (`base_rev`, as
the CLI and the dashboard do), is refused with 409 when a later revision
changed the file. It is rejected (HTTP 400, naming the problem) unless the whole snapshot
stays valid: paths relative without `..` or hidden parts, text suffixes only
(`.md .txt .toml .json .yml .yaml .py .sh`, at most 200 000 characters),
only the three config files, `guidance.md`, the PR template, `agents.toml`,
`rules/<name>.md`, `skills/<name>/…` and `repos/<key>.md`; `profile.toml` present and, with
`analysis-format.toml` and `policy.toml`, loading as the profile and the
policy; `guidance.md` and the PR template present, the template with every
placeholder; `agents.toml` parses, names known roles and fields only, and
every skill / rule it lists exists. The instance file set holds only its
three files (`instance.toml` and `guidance.md` required, `instance.toml`
loading as InstanceConfig, `agents.toml` naming `assistant` / `slack` only).
A write that changes nothing creates no revision. Revision numbers are the
table's, shared by every file set (the instance is seeded right after the
first project: rev 2).

Harness entries are locally git-excluded (never committed) and re-written on
every worktree reuse and before every run; an entry the target repo tracks
itself wins. The config files never enter a worktree.

`analysis-format.toml` drives `analysis.py` (and the technical analyst's page
placement: `space_key`, `root_page_id`, `full_template_issue_types`, default
`Story` / `Spike`): tables are found under their
configured section heading and columns by header name (case/whitespace
insensitive); column lists are ordered by role (criteria: id, scenario, given,
when, then, evidence; open questions: question, owner, status; test map:
criterion, test, kind, verification; sub-tasks: title, criteria, hours, PR
slice). A malformed file fails the profile load.

## Jira

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `jira_bot_email` | `ARCHBOT_JIRA_BOT_EMAIL` / `JIRA_BOT_EMAIL` | — | The bot's own Atlassian account email (Basic auth). |
| `jira_bot_api_token` | `ARCHBOT_JIRA_BOT_API_TOKEN` / `JIRA_BOT_API_TOKEN` | — | API token for that account. |
| `jira_webhook_secret` | `ARCHBOT_JIRA_WEBHOOK_SECRET` / `JIRA_WEBHOOK_SECRET` | — | HMAC secret of the (optional) Jira admin webhook. No secret configured → `/webhook` returns 503 (fail-closed, no dev bypass). Not needed while Jira is polled. |
| `jira_base_url` | `ARCHBOT_JIRA_BASE_URL` | *(empty)* | The Jira Cloud site, e.g. `https://<site>.atlassian.net`. Used for REST calls and every `browse/<key>` link. |

The tracker projects are no setting: each project lists its own in
`profile.toml [tracker] project_keys` (the example: `["ACME"]`); the poller watches
their union and `doctor` checks access to each, read on every poll (an edit
— or a project created — applies at the next one, no restart). None listed
→ the Jira loop idles (a warning at startup) and polls from the first tick a
key appears, without replaying what happened before. A webhook, if used, is filtered at the Jira
admin side (a JQL `project = …` filter).

The bot's `accountId` is never configured: it is resolved via
`GET /rest/api/3/myself` and cached, then used to filter the bot's own
comments out of the event stream.

## Event polling

Jira and GitHub events reach the bot by **polling** — no inbound route, no
tunnel. `poller.py` polls both sources every `poll_seconds` (one loop each; a
failing source never stops the other, errors are logged and retried on the
next tick) and feeds what changed through the same path the webhooks use
(details in [ARCHITECTURE.md](ARCHITECTURE.md), `poller.py`): Jira — the
projects' `[tracker] project_keys`, sub-task assignment and comments; GitHub —
every registered repo through the GitHub App, PR opened / pushed / ready /
draft / closed-merged, reviews, CI completion. An event arrives at most one
interval late; stable delivery ids make every event fire exactly once.
Cursors and PR snapshots live in the database's `settings` (`poll.jira`,
`poll.github.<owner/name>`): the first start
replays no history, a restart resumes where the last successful poll ended.
`GET /api/factory/health` → `poll` shows the last successful poll and the last
error per source.

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `poll_seconds` | `ARCHBOT_POLL_SECONDS` | `60` | Seconds between two polls of each source. `0` = off (webhooks only). |

Polling and a webhook for the same source must not both deliver: a startup
warning is logged when a polled source's webhook secret is set (the webhook's
delivery ids differ from the poller's, so a reachable webhook would fire its
events a second time).

Approximate API use per minute at the default interval, quiet: one Jira
search (+ up to two reads — comments, changelog — per changed issue) and one
PR-list call per repository (+ the reviews of each changed PR, the check runs
of each head still waiting for CI, one PR read per close, one commit read per
push).

## Agent runtime

Every agent run starts the executable of the installation's agent runtime
(`archbot/runtimes.py`): one runtime per installation, for every role, the
Assistant included. The table of runtimes is in the README, "Agent
runtimes"; the `openai` runtime's limits are
[below](#limits-of-the-openai-runtime); the contract both executables
honour is in [ARCHITECTURE.md](ARCHITECTURE.md#agent-runtimes).

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `agent_runtime` | `ARCHBOT_AGENT_RUNTIME` | `claude` | `claude` (the `claude` CLI) or `openai` (`archbot-agent` on an OpenAI-compatible chat-completions API; experimental). With `openai`, a run outside the sandbox container is refused (container mode: `run_agent_in_container`). An unknown name fails the start. |
| `openai_base_url` | `ARCHBOT_OPENAI_BASE_URL` | `https://api.openai.com/v1` | The `openai` runtime's API; `/chat/completions` is appended. Its host must be in `deploy/egress/allowlist.txt` (see "Sandbox"). Not a secret: the agent process gets it as `OPENAI_BASE_URL`, and the container gets it by name. |
| `openai_model` | `ARCHBOT_OPENAI_MODEL` | *(unset)* | The `openai` runtime's model for a run whose role names none. It has no default: a run with neither is refused, and `archbot doctor` reports the missing model. It is passed as `--model`, and as `OPENAI_MODEL` by name. |
| `OPENAI_API_KEY` | *(secret)* | — | The `openai` runtime's account `a1`, sent as the bearer token. An endpoint without authentication still needs a non-empty value. |
| `OPENAI_API_KEY_2` / `_3` | *(secret)* | — | Its accounts `a2` / `a3` (see "Account pool"). |

**The model of a run.** On `claude`, a person's model pick for an
Assistant question comes first. Then comes the role's `model` in
`agents.toml`, or its `escalate_model` when the role escalates. Without
either, the runtime's setting applies: `claude_model` on `claude` (unset =
the CLI's default), `openai_model` on `openai`. A model name belongs to the
selected runtime: Claude aliases or ids on `claude`, the provider's own
names on `openai`.

**Budget, cost and effort per runtime.** On `claude`, an API-key account's
runs get `claude_max_budget_usd` as `--max-budget-usd`. Each run's cost
comes from the CLI's result event; on a subscription that cost is notional.
`agent_effort` and a role's `effort` become `--effort`. On `openai` there is
no `--max-budget-usd` and no cost: runs record their tokens, and their cost
is unknown. The effort is passed, but `archbot-agent` ignores it. The token
ceilings are the spend control: the instance's `max_tokens_per_day`, the
policy's `max_tokens_per_job` and a role's `max_tokens`.

### Limits of the `openai` runtime

`claude` is the default and the runtime the factory is built around.
`openai` is experimental and does not match it:

- **Verified only against a scripted endpoint**: the test suite's fake
  chat-completions server (`tests/test_agent_cli.py`), not a live provider
  or model.
- **Needs tool calling.** If the model has no function calling, every run
  fails ("the model does not support tool calls").
- **No context compaction.** Every turn sends the whole conversation. A
  long implementation run can outgrow the model's context window, and the
  run then fails ("the conversation is longer than the model's context
  window").
- **Token ceilings fill sooner** without prompt caching at the provider.
  Every turn's whole conversation counts as input tokens toward
  `max_tokens_per_day`, `max_tokens_per_job` and a role's `max_tokens`. Cached
  tokens that the provider reports count as cache reads and are left out, as
  on Claude.
- **No image reading.** `Read` returns `[binary file]` for an image. Agents
  do not see the issue's inline screenshots, and the screenshotter cannot
  look at the screenshots it takes (code still checks them and uploads them).
- **Effort is ignored** (`ARCHBOT_AGENT_EFFORT` and a role's `effort`).
- **No cost.** Runs record their tokens but no cost, and
  `ARCHBOT_CLAUDE_MAX_BUDGET_USD` does not apply. The token ceilings and the
  provider's own spend limits are the controls.
- **No proactive account switching.** The provider reports no utilization,
  so the `[accounts]` switch points never trigger. A 429 whose `Retry-After`
  is at most 60 seconds (a per-minute limit) is waited out in place, up to
  three times per call. Any other 429 rests the account (until its
  `Retry-After`, else `cooldown_minutes`), and the run is repeated once on
  the next account.
- **Container only.** Every run is in the sandbox container
  (`ARCHBOT_RUN_AGENT_IN_CONTAINER=true`). A run on the host is refused, and that
  includes the read-only roles, which a Claude installation can run on the
  host in local development.
- **Egress.** The proxy lets through only the hosts in
  `deploy/egress/allowlist.txt`. You must add the provider's host and
  rebuild the egress image.
- **No model choice in the Assistant.** It answers with its role's model,
  else `ARCHBOT_OPENAI_MODEL`.

## Claude

Most of these settings apply to the `openai` runtime too: the tool lists
(`agent_allowed_tools`, `agent_disallowed_tools`),
`agent_timeout_seconds`, `persist_issue_context` and `agent_home_root`. On `openai`,
`archbot-agent` never prompts, whatever `agent_permission_mode` says, and it
refuses `bypassPermissions`. `claude_bin`, `claude_model`, `agent_effort`
and `claude_max_budget_usd` apply to `claude` only.

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `claude_bin` | `ARCHBOT_CLAUDE_BIN` | `claude` | CLI binary. |
| `claude_model` | `ARCHBOT_CLAUDE_MODEL` | *(unset)* | Model override on the `claude` runtime; unset → the CLI's default. A role's `model` in `[agents.<role>]` wins. The `openai` runtime uses `openai_model` instead. |
| `agent_effort` | `ARCHBOT_AGENT_EFFORT` | `adaptive` | `low/medium/high/xhigh/max`, or `adaptive`: picked per task (security label → xhigh, refactor/migration signals → high, trivial → low…). Ignored by the `openai` runtime. |
| `agent_permission_mode` | `ARCHBOT_AGENT_PERMISSION_MODE` | `dontAsk` | Write phases only; read-only phases always use a fixed safe mode. |
| `agent_allowed_tools` | `ARCHBOT_AGENT_ALLOWED_TOOLS` | `Read,Edit,Write,Glob,Grep,Bash` | Implement/revise tool list. Planning/reply are hardcoded read-only. |
| `agent_disallowed_tools` | `ARCHBOT_AGENT_DISALLOWED_TOOLS` | `Bash(git *),Bash(gh *),Bash(git),Bash(gh)` | git/gh denied at the tool layer — the orchestrator owns version control. |
| `agent_timeout_seconds` | `ARCHBOT_AGENT_TIMEOUT_SECONDS` | `1800` | Per-run hard timeout. |
| `claude_max_budget_usd` | `ARCHBOT_CLAUDE_MAX_BUDGET_USD` | *(unset)* | Per-invocation spend cap passed as `--max-budget-usd` — only to a run on an API-key account of the `claude` runtime (a subscription's cost is notional; the `openai` runtime reports no cost); there is no job-wide cap. |
| `persist_issue_context` | `ARCHBOT_PERSIST_ISSUE_CONTEXT` | `true` | One agent session + one worktree per **job**, resumed across phases/comments. |
| `agent_home_root` | `ARCHBOT_AGENT_HOME_ROOT` | `~/.archbot/agent-home` | Per-job `~/.claude` state dirs (container mode session transcripts; on the `openai` runtime `archbot-agent` keeps its sessions there as `agent-sessions/<session id>.jsonl`). |
| `CLAUDE_CODE_OAUTH_TOKEN` | *(secret)* | — | Subscription token (`claude setup-token`) = account `a1` of the `claude` runtime. Container mode, which write phases need, requires a credential for the account: this or `ANTHROPIC_API_KEY`. |
| `ANTHROPIC_API_KEY` | *(secret)* | — | Anthropic API key = account `a1` of the `claude` runtime when no `CLAUDE_CODE_OAUTH_TOKEN` is set — see "Account pool" for which to use. |
| `CLAUDE_CODE_OAUTH_TOKEN_2` / `_3`, `ANTHROPIC_API_KEY_2` / `_3` | *(secret)* | — | Optional extra accounts `a2` / `a3` of the `claude` runtime, each a token or a key — see "Account pool". Only labels with a credential exist. |

## Git / GitHub

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `base_branch` | `ARCHBOT_BASE_BRANCH` | `test` | Global default branch-from; each repo overrides it in its registry entry. |
| `protected_branches` | `ARCHBOT_PROTECTED_BRANCHES` | `main`, `master`, `production`, `test`, `staging` | Never committed to or pushed onto; the global `base_branch` is added implicitly (a repo's own `base_branch` is not). In the environment a JSON array, e.g. `'["main","master"]'` — a comma list fails the start. |
| `branch_prefix` | `ARCHBOT_BRANCH_PREFIX` | `arch-bot/` | Task branch prefix. |
| `git_author_name` / `git_author_email` | `ARCHBOT_GIT_AUTHOR_*` | `archbot` / `archbot@example.com` | Commit identity. |
| `gh_bin` | `ARCHBOT_GH_BIN` | `gh` | |
| `github_org` | `ARCHBOT_GITHUB_ORG` | *(empty)* | Org(s), comma-separated, for repo discovery in the dashboard. |
| `github_app_id` / `github_app_private_key` | `ARCHBOT_GITHUB_APP_ID` / `…_PRIVATE_KEY` (also unprefixed; secrets) | *(empty)* | GitHub App credentials (`github_auth.py`). When both are set, the installation is looked up per repository owner and an installation token is minted in code (RS256 JWT, cached until shortly before it expires) and reaches git and gh through the environment only — never argv, never an agent. Unset → git and gh use the host's own credentials — except a push from a worktree, which reads no system / global git config (`git_ops.run_git`) and then needs an ssh or local remote. |
| `pool_dir` | `ARCHBOT_POOL_DIR` | `~/.archbot/pool` | Where a repo a project import registers is cloned (`local_path` = `<pool_dir>/<key>`). `archbot pool-sync` clones or fetches every registered repo at its `local_path`. |

Per-repo (the database's `repos` table — the source of truth, managed via the
dashboard; `archbot project import` adds the profile's `pool.toml` repos whose key
is missing and never changes a registered one): `key` (unique across the
installation; matched against the Jira **components** of its project's
sub-tasks only), `project` (the project it belongs to; `POST /api/repos`
needs it when there are several, `PATCH` moves the repo; a project's sole
repo is the fallback for its sub-tasks without a matching component),
`remote`, `local_path`, `base_branch`
(branch-from; default `test`), `pr_base` (PR-into; empty = base), `teams`
(free-text labels for the dashboard, not used for repo resolution), `verify`
(orchestrator-run verification commands, e.g. `["npm run lint", "npm test"]`;
empty = verify stage skipped), `smoke` (post-deploy commands, see Deploy
verification), `review` (default `false`; the mandatory PR review), `related`
(repo keys the technical analyst gets read-only next to this one). The repos
API (`POST` / `PATCH /api/repos`, the dashboard) takes neither `smoke` nor
`related`; those come only from a `pool.toml` import.

## Bot settings in the dashboard

Settings → Bot edits a few values directly (`GET` / `PUT /api/factory/settings`):
the project's `[pr] draft` and `default_reviewers`, `[slack]
merge_reminders_dm`, `merge_reminders_authors` and `critical_channel` (picked
from the Slack channels the bot knows), and the installation's `[schedule]
reminders_at`. Each change is a new revision of its file — validated like
any harness write, the rest of the file and its comments kept
(`harness.with_value`), in the history, rollback-able.

## Triggers

The ONLY trigger is the sub-task being **assigned to the bot's own Jira
account** — on creation (`jira:issue_created`, `fields.assignee`) or via
reassignment (`jira:issue_updated`, an `assignee` changelog entry whose new
value is the bot's accountId; the poller synthesizes these same events, see
"Event polling"). Either path is gated on the issue type being
**Sub-task**; assigning a Story/Hotfix/etc. to the bot is a no-op. Already
assigned and reassigned again → re-triggers (idempotent per job id).
Taking the bot off the sub-task (an `assignee` entry whose old value is its
accountId), or a person closing it (a `status` change, not the bot's, that
leaves it in Jira's done category — Done, Cancelled, whatever the site names
them), stops the issue's unfinished jobs like a dashboard stop — a live run
killed, a plan at the gate or a queued job released, no PR — and the ones
waiting without a PR (a closed analysis gate, a missing component, a
failure) no longer resume on a comment or an approval; one comment says so.
An assignment the issue no longer shows (taken back or closed by the time it
is handled) starts nothing. Assigning it again starts over. A job whose PR
is open stays as it is. A stopped job is not an agent failure (no `failed`
outcome, no failure report) and an approval never retries it.
A sub-task whose components (and its parent's) resolve to no repo gets
its repo picked by the bot: the repo keys its title / description (else its
parent's) names as words, else the repo picker's answer — one read-only,
low-effort look by the deep-analyst role at both texts, the project's clones
and the knowledge folder's repo maps (`intake.pick_repos`; under the brakes;
only the project's keys are kept). The picked repos become the sub-task's
components (best effort) and the plan goes ahead in them, its comment saying
which repo and why (`[messages] repo_picked`); the plan always waits at the
approval gate, whatever the tier. Nothing picked (or the picker failed): the
job waits, the bot names the project's repos to choose from (`repo_wait`),
and an approval comment once a component resolves plans there; the picker
does not run again for it.

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `require_approval` | `ARCHBOT_REQUIRE_APPROVAL` | `true` | Gate after the plan; a plain approval comment (one of the profile's `approval_words`/`approval_prefixes` in a comment ≤80 chars with no `?` and none of its `approval_vetoes` — whole words, e.g. "ok but …" —, or 👍 (any skin tone), ✅, `:+1:` or `:thumbsup:` under the same rules; while the planner's questions are open, only an approval alone) continues; a tier that auto-approves skips the gate (see "Workflow tiers"). A short comment with a `?` or a veto word is plan feedback (it re-plans). |

**Steering.** A comment (or a dashboard / CLI / Slack-thread message) while
an agent of the job runs steers it: the run is interrupted and resumes its
session with the message. The dashboard's "after this step" (`after_step:
true` on `POST /api/jobs/{id}/message`) leaves the run alone; the message is
answered on its session once the run ends. Steering needs a free queue
worker (`max_concurrent_jobs`).

## Tracker comments

The bot's comments are short and KPI-first; what only shows progress
("Writing the technical analysis…", "Preparing the plan…", "Implementing
the plan…", "Applying the comment to the PR…", the analysis page's link) is
a status message in the job's conversation on the dashboard, never a
comment. Errors, blocked answers, closed gates, steering replies, the
dashboard approval line and the results stay comments.

- **Plan comment** (and the updated plan after feedback): a header of KPIs
  computed in code — the files its "Files to touch" section names, the risk
  class the plan's paths predict (with its high-risk paths), the job's
  criterion ids and how many its "Acceptance criteria -> tests" section maps,
  the open questions, the plan critic's result —, the first sentence or two
  of its Approach, the technical analysis written for it now (link), the
  questions (mentioning the person they go to), the approval hint, and the
  full plan collapsed (an ADF expand; the critic's gaps under it). A single
  repo's plan comment is the approval gate itself; a multi-repo issue gets
  one wait comment after all its plans.
- **Completion comment** when the draft PR opens: the PR link, then one line
  each — verify (commands passed, the ones failing before the change),
  criteria (met / total), review (findings found / fixed / refuted / open,
  or "not reviewed: reason", or skipped), diff (± lines, files), a
  test-integrity and a dependency warning when present, a UI change's
  screenshots attached with their captions (or the note asking for them and
  why the bot has none), agent time — and the agent's summary, the warning
  sections and the unresolved findings collapsed.

`profile.toml` `[messages]` holds their visible text, so a project writes
them in its own language (the code adds the emoji and the values). Every key
is optional and defaults to English; a template may use only its default's
`{placeholders}` (a literal brace is doubled), an unknown key or placeholder
fails the profile. The technical-analysis link uses `[pr]
technical_analysis_label`.

| Key | Default |
|---|---|
| `plan` / `updated_plan` | `Plan` / `Updated plan` (the comment's title) |
| `plan_files` | `files: {n}` |
| `plan_risk` | `risk: {risk}` |
| `plan_criteria` | `criteria {ids}: {mapped}/{total} mapped to tests` |
| `plan_questions` | `open questions: {n}` |
| `plan_check_ok` / `plan_check_revised` / `plan_check_open` | `plan check: no gaps` / `plan check: {n} gaps, plan revised` / `plan check: {n} gaps, not revised; weigh them before approving` |
| `approval_hint` | ``Waiting for your approval: reply `{word}` (or 👍) to have me implement it, or comment what to change.`` (`{word}`: the first `approval_words` entry) |
| `updated_plan_note` | `I updated the plan based on your feedback.` (a multi-repo re-plan's wait comment, before the hint) |
| `plan_details` | `Full plan` (the expand's title) |
| `questions` | `Questions` (the heading of the planner's open questions) |
| `questions_ask` | `please answer these before I implement:` (after the mention) |
| `questions_after` | `Answer in a comment and I will update the plan — or approve it to have me implement it as it is.` |
| `pr_opened` | `Draft PR opened` |
| `pr_updated` | `PR updated ({n} files)` (a revision's comment) |
| `verify` / `verify_preexisting` / `verify_none` | `Verify: {passed}/{total} passed` / `{n} failing before this change` / `Verify: no commands configured` |
| `criteria_met` | `Criteria: {met}/{total} met` |
| `review` / `review_skipped` / `not_reviewed` | `Review: {found} findings, {fixed} fixed, {refuted} refuted, {open} open` / `Review: skipped` / `Not reviewed: {reason}` |
| `diff` | `Diff: ±{lines} lines, files: {files}` |
| `integrity` / `dependencies` | `Test integrity warnings: {n} (see the PR)` / `Dependency changes: {n} (see the PR)` |
| `screenshots` / `screenshots_none` | `Screenshots attached: {n}` (the captions follow) / `No screenshots: {reason}` (after `[pr] screenshot_note`, when they were due) |
| `agent_time` | `Agent time: {minutes} min` |
| `details` | `Details` (the expand's title) |
| `dashboard_approval` | `Approved from the dashboard by {actor}.` |
| `intake_title` | `Automated first look` (the intake's comment, intake.py) |
| `intake_note` | `Read-only: nothing was assigned, created or changed. A person decides what to do with it.` |
| `merge_reminder` | `🔔 Approved, not merged yet:` (the `merge_reminders_dm` direct message, above its PR lines) |
| `repo_wait` | the reply when no repository resolves and none could be picked (`{repos}`: the project's repos) |
| `repo_picked` (`{repos}`, `{why}`), `repo_named` | the plan comment's line when the bot picked the repo itself; `repo_named` is the `{why}` when the task's text names the repo |
| `stopped_dashboard` (`{actor}`), `stopped_unassigned`, `stopped_closed` | a stop, said on the issue |
| `approval_stale`, `approval_braked` (`{why}`), `approval_slack_off`, `approval_nobody`, `approval_not_allowed` (`{who}`, joined from `approver_asked` / `approver_reporter` / `approver_parent_reporter` / `approver_named` with `approver_or`) | an approval not taken |
| `slack_plan_waits` (`{who}`, `{word}`, `{where}`), `slack_approver_any`, `slack_where_thread`, `slack_where_issue`, `slack_not_starting` (`{reason}`) | the Slack alerts of the gate (`slack_not_starting` also heads the issue's comment of a closed analysis gate) |
| `finding_overseer` / `finding_suggestion` (`{id}`, `{kind}`, `{title}`), `finding_issues`, `finding_hint` (`{file}`, `{dismiss}`), `finding_hint_inbox`, `finding_filed`, `finding_dismissed`, `finding_already_filed` (`{outcome}`), `finding_not_team`, `finding_failed` (`{error}`), `finding_maybe_filed` | a finding in Slack and the replies to its words |
| `account_rests` (`{runtime}`, `{account}`, `{what}`, `{until}`), `account_threshold` (`{window}`), `account_limit_hit`, `account_none_left` | the account pool's alert |
| `merge_reminder_channel` (`{tags}`), `candidates` | the channel reminder and the nightly candidates list |
| `critical_title` (`{id}`, `{title}`), `critical_note` (`{id}`), `stale_findings` | a finding the weekly critical review posts; its list of findings no longer valid |
| `author_merge_reminder` | `🔔 Your PRs below are approved and wait for you: please test them and merge when ready.` (the `merge_reminders_authors` direct message) |
| `screenshots_heading` | `Screenshots` (the PR body's section) |
| `screenshots_intro` | `The changed UI, rendered by archbot in its sandbox with mock data; the images are attached to the sub-task {key}:` |
| `merge_proposed` | `CI is green and the factory review left no open findings{criteria}. Proposed for merge — the module owner decides.` |
| `merge_proposed_criteria` | ` and every acceptance criterion was judged met` (its `{criteria}`) |
| `internal_error` (`{error}`), `planning_failed` / `implementation_failed` (`{repo}`, `{error}`), `analysis_failed`, `tester_failed`, `fix_failed` (`{error}`), `tester_stray` (`{files}`), `verify_timeout` (`{commands}`), `verify_failed` / `verify_stuck_output` / `verify_stuck_unchanged` (`{attempts}`, `{commands}`), `policy_refused` (`{reason}`), `repo_gone` (`{repo}`), `repo_unresolved` | a job's failure, on the issue and in the `job_failed` alert (a command's output follows in a code block; `{repo}`: ` (<repo>)` when the issue fans out, else empty). The English default is also the job's error and the outcome's reason, which code reads |
| `gate_recheck`, `gate_fix`, `gate_more` (`{n}`) | a closed analysis gate's comment: what to do, the problems' heading, the line for those past the first ten |
| `gate_no_format`, `gate_no_business` / `gate_no_criteria` / `gate_open_questions` / `gate_no_technical` (`{issue}`), `gate_link_business` (`{issue}`, `{title}`, `{space}`), `gate_link_technical` (`{issue}`, `{title}`), `gate_link_technical_parent` (`{issue}`, `{parent}`, `{title}`), `gate_question_owner` (`{question}`, `{owner}`) | why an analysis gate is closed, and its problems (the format validator's own problems stay as they are) |
| `gate_reminder` (`{days}`, `{expire}`), `gate_expired` (`{days}`) | the approval gate's reminder and its release (`archbot sweep`) |
| `pr_exists` (`{pr}`), `pr_exists_many` (`{prs}`), `pr_already_open` (`{pr}`), `not_implementable`, `queued` (`{position}`, `{reason}`), `risky_plan` (`{paths}`), `replan_failed` (`{repo}`, `{error}`), `retry_braked` (`{reason}`), `retrying` (`{repos}`), `risky_change` (`{risk}`) | planning and implementing, said on the issue |
| `review_high`, `review_high_in_pr`, `unresolved_findings`, `no_change`, `pushed_branch` (`{branch}`) | the review's open high findings and the completion texts beside `pr_opened` |
| `parent_pointer` (`{key}`, `{pr}`), `transition_failed` (`{transition}`, `{error}`), `worklog` (`{name}`: the instance's name) | the parent's one-line pointer, a failed status transition, the worklog's comment |
| `restart_interrupted`, `restart_report` | a run a restart cut short |
| `message_dashboard`, `message_cli`, `from_slack` (`{user}`) | a deciding platform message left on the issue; a reply in the bot's Slack thread, echoed there |
| `need_repo`, `answer_failed` (`{error}`), `revision_no_repo`, `revision_failed` / `revision_run_failed` (`{error}`), `revision_risky`, `revision_refused` (`{reason}`) | answers and PR revisions |
| `blocked`, `blocked_ask` (`{word}`), `blocked_revision`, `blocked_revision_ask` | a write run's `<blocked>` answer: the stop and the question to the reporter |
| `ci_gave_up` (`{pr}`, `{attempts}`) | CI still red after the fix attempts (issue, PR comment, `ci_red` alert) |
| `pr_review` / `pr_review_clean` / `pr_review_approved` / `pr_review_withdrawn` (`{name}`), `pr_review_closed`, `pr_review_security` (`{name}`, `{pr}`), `pr_review_high` (`{pr}`) | the review of a person's PR (a COMMENT or an APPROVE review — the latter listing the findings the author's explanation closed —, the dismissal message of the bot's own approval), its `security_high` alert and the linked issue's comment |
| `explanation_accepted` / `explanation_rejected` (`{reason}`), `explanation_unchecked`, `explanation_security` | the answer to the PR author's explanation of a finding, in its thread |
| `review_human` (`{name}`, `{reasons}`), `review_reason_size` (`{lines}`, `{limit}`), `review_reason_important` (`{paths}`), `review_reason_security` (`{score}`, `{threshold}`, `{reason}`), `review_reason_no_score`, `review_reason_not_reviewed` (`{error}`), `review_reason_security_finding`, `review_asked` / `review_request_failed` (`{logins}`), `review_no_reviewer`, `review_on_it` | the note that hands a person's PR to a person (policy `[review]`): its reasons, then whom it asks |
| `deploy_ok` / `deploy_failed` (`{environment}`), `smoke_alert` (`{repo}`, `{environment}`, `{sha}`) | deploy verification: the shipped issues' comment and the `smoke_failed` alert |
| `disk_full` (`{mb}`, `{disk}`), `disk_low` (`{disks}`, joined from `disk_low_item`: `{disk}`, `{free}`, `{total}`, `{share}`), `poll_down` (`{source}`, `{minutes}`, `{error}`), `poll_up` (`{source}`) | the installation's alerts, in each project's own words |
| `assistant_busy`, `assistant_proposed` (`{action}`), `assistant_braked` (`{reason}`), `assistant_failed` (`{error}`), `assistant_private_only` | the Assistant in Slack (no project's post: the only project's text, English with several) |
| `finding_evidence` | `Evidence:` (a finding filed in the tracker, before its evidence) |

## Sandbox

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `run_agent_in_container` | `ARCHBOT_RUN_AGENT_IN_CONTAINER` | `false` (compose file: `true`) | Container mode: run the agent (the claude CLI, or `archbot-agent` on the `openai` runtime) in a Docker container with only the worktree mounted. Write phases (implement / fix / revise) refuse to run without it; on the `openai` runtime every run does. The status API (`GET /api/status`, `/health`) and the dashboard report it as `backend`: `container` or `host`. |
| `sandbox_user` | `ARCHBOT_SANDBOX_USER` | *(empty = image default, root)* | `uid:gid` the sandbox containers run as; set to the service user on a Linux host so files the agent and verify write stay owned (and removable) by it. |
| `sandbox_pids_limit` | `ARCHBOT_SANDBOX_PIDS_LIMIT` | `1024` | `--pids-limit` of every sandbox container (agent and verify): processes plus threads, so a fork bomb stops there. Test runners size their worker pools by the host's CPU count (not by `--cpus`), and a node process is ~7 tasks — 1024 leaves room for ~100 node workers. `0` = no limit. |
| `sandbox_memory` | `ARCHBOT_SANDBOX_MEMORY` | `4g` (compose file: `3g`) | `--memory` and `--memory-swap` (the same value: no swap on top) of every sandbox container; over it the kernel kills the container (exit 137). Empty = no limit. |
| `sandbox_cpus` | `ARCHBOT_SANDBOX_CPUS` | `2` | `--cpus` of every sandbox container, so one job cannot starve the others. CPU-bound parallel work slows down (8 busy workers: 1.4 s unlimited → 5.1 s at 2 CPUs on an 18-CPU host); single-process test runs do not. `0` = no limit. |
| `sandbox_read_only` | `ARCHBOT_SANDBOX_READ_ONLY` | `true` | Every sandbox container (agent and verify) runs with `--read-only` and `--tmpfs /tmp:rw,exec,nosuid,nodev,size=<sandbox_tmp_size>`, `HOME=/tmp`: only the bind mounts (worktree, package cache, agent home) and `/tmp` are writable, and nothing outside the mounts outlives the container. Opt-out: `false` restores the image's writable layer (`HOME=/tmp` then only with `sandbox_user`) — for a repo whose verify must write elsewhere (e.g. `/var/tmp`, `/root`) until its command is changed. |
| `sandbox_owner` | `ARCHBOT_SANDBOX_OWNER` | `serve` | The `archbot.sandbox=<owner>` label of every sandbox container. The server kills its own leftovers when it starts (`container.kill_orphan_sandboxes`); the scheduler runs its steps as `scheduler` and kills those when it starts — a restart never leaves a run's container working on a worktree. |
| `sandbox_tmp_size` | `ARCHBOT_SANDBOX_TMP_SIZE` | `2g` | Size of that tmpfs `/tmp` (venvs like `uv venv /tmp/v`, test temp files, tool state under `HOME`). tmpfs pages count against `sandbox_memory`, so `/tmp` content and the processes share the 4g; a command that fills it fails with "No space left on device". `deploy/verify_table.py` prints each verify command's `/tmp` use. Empty = Docker's default (half the host's memory). |
| `agent_container_network` | `ARCHBOT_AGENT_CONTAINER_NETWORK` | `bridge` | The agent needs its API (Anthropic's, or the `openai` runtime's `openai_base_url`); isolation is fs/process, not network. `host` and `container:…` are refused at start. |
| `verify_in_container` | `ARCHBOT_VERIFY_IN_CONTAINER` | *(unset → follows container mode)* | Run verify commands in the sandbox image even when claude runs on the host (local development). With claude in the container verify always runs there too (`false` is ignored: the agent's code never runs on the host). |
| `sandbox_egress_proxy` | `ARCHBOT_SANDBOX_EGRESS_PROXY` | *(empty)* | Allow-list egress: the `--internal` network `archbot-sandbox` plus the `archbot-egress` proxy (tinyproxy, `deploy/egress/allowlist.txt`: the Anthropic API and `statsig.anthropic.com`, npm, Yarn, PyPI and `files.pythonhosted.org`, `github.com` and its object / release-asset hosts for uv pythons; the `openai` runtime's API host is NOT listed — the file carries a commented-out line for `api.openai.com` to uncomment or adapt, and the egress image is rebuilt after a change, see [DEPLOY.md](DEPLOY.md) §3; the proxy tunnels https only to ports 443 and 80, `deploy/egress/tinyproxy.conf`). In production the compose file (`deploy/compose/`) sets both; elsewhere `deploy/egress/up.sh` creates them. Set this to `http://archbot-egress:3128` and `agent_container_network` to `archbot-sandbox`: containers then reach only the allow-listed domains (verified: allowed 200, others refused, direct egress closed). |
| `docker_image` | `ARCHBOT_DOCKER_IMAGE` | `archbot-sandbox:latest` | Built from `deploy/Dockerfile.sandbox` (with both agent executables — the `claude` CLI and `archbot-agent`, `archbot/agent_cli.py` installed as `/usr/local/bin/archbot-agent`; the build runs `archbot-agent --version` —, `poppler-utils` for repos whose tests read or render PDFs, and the screenshotter's browser: Debian's `chromium`, `fonts-dejavu-core`, `fonts-noto-core`, `playwright-core` pinned and installed globally, the `archbot-shot` helper — see "Screenshots of a UI change"). Every container from it also runs with `--cap-drop ALL --security-opt no-new-privileges --init --ipc private` and `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` (fixed, no setting): a tool that needs a capability or a setuid binary (`sudo`, `ping`) fails inside. |
| `sandbox_cache_dir` | `ARCHBOT_SANDBOX_CACHE_DIR` | `~/.archbot/cache` | The SHARED npm/yarn/pip/uv cache. Mounted read-write at `/sandbox-cache` only into the baseline verify on the base commit (the base branch's code, no agent). Every agent run and every verify on the agent's code gets its worktree's own cache at `/sandbox-cache` instead — `<worktree>.cache` next to the worktree, removed with it; the base-tests and hidden runs in their scratch snapshots get the same job's — so nothing an agent plants reaches another job. No run sees the shared cache read-only (npm fails on a miss, uv cannot open a read-only cache, pip / yarn ignore or refuse one): a job's first install is cold. |
| `workspaces_root` | `ARCHBOT_WORKSPACES_ROOT` | `~/.archbot/workspaces` | Worktree root. |

## Verify loop

Runs only for repos with a non-empty `verify` list (see per-repo config above).
The orchestrator executes the commands in the worktree (container mode: inside
the sandbox image with the same mounts as the agent) and owns the verdict; a
failure feeds a truncated tail back as a low-effort fix turn on the same
session. The same commands also run once on the job's base commit (cached per
repo × sha × set of changed paths in `settings`,
`verify.base:<repo>:<sha>:<paths digest>`; a timed-out command is never
cached): a command that fails there too is failing before this change — reported on the job and in the PR
body, never fed to a fix turn. That base-commit run is the only one that
writes the shared package cache (`sandbox_cache_dir`); verify on the change
uses the worktree's own cache, like its agent. See [ARCHITECTURE.md](ARCHITECTURE.md#verify-loop).

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `verify_max_attempts` | `ARCHBOT_VERIFY_MAX_ATTEMPTS` | `3` | Max verify rounds per job; the cap fails the job with the real output — no PR. A fix turn without progress (it changed no file, or the failure repeats unchanged) ends it earlier as a stuck job (see "Stuck runs"). |
| `verify_cmd_timeout_seconds` | `ARCHBOT_VERIFY_CMD_TIMEOUT_SECONDS` | `600` | Per-command timeout. A timeout the base commit does not have too is an infrastructure failure: the job fails at once ("verification timed out"), no fix turn, no attempt counted; retry the job. |
| `verify_flake_retries` | `ARCHBOT_VERIFY_FLAKE_RETRIES` | `1` | Re-runs of a failing command before it counts as failed (base commit and the change alike; a timeout too). A command already failing on the base is not re-run. |
| `verify_output_tail_lines` | `ARCHBOT_VERIFY_OUTPUT_TAIL_LINES` | `80` | Last N lines kept per failing command (consecutive duplicates collapsed). |
| `verify_payload_max_bytes` | `ARCHBOT_VERIFY_PAYLOAD_MAX_BYTES` | `12288` | Cap on the joined failure payload fed to the fix turn / posted to Jira. |

### Stuck runs

Code, not the agent, decides that work is going round in circles, and stops
it without spending another turn:

- **A run** (any role) is stopped as soon as its stream shows the same tool
  call (name and input; a Bash `description` aside) failing with the same
  output three times in a row (durations such as `0.5s` are blanked before
  comparing), or its tokens pass the role's `max_tokens` (see "Agent roles";
  off by default). The run fails with `stuck: <reason>`, is never repeated on
  another account, and its streamed usage is recorded.
- **A verify fix loop** stops when a fix turn changed no file (content hashes
  of every uncommitted file, untracked ones included, before and after) or
  the failure output repeats unchanged after it.
- **A review fix turn** that changed no file ends the review rounds; the
  findings stay unresolved in the PR.

The job then fails with one Jira comment naming the reason (`⚠️ … stuck: …`,
the verify output attached for a fix loop); the night observer counts it in
its own failure class, `stuck`. Each role's `--max-turns` (`max_turns`) is the
backstop for loops these rules do not see.

## Self-review

After verify passes, an independent reviewer (a FRESH agent session, read-only
tools, effort `high` unless `[agents.reviewer] effort` sets one, `xhigh` for a
security label or a high-review priority — see "Workflow tiers") audits the diff under three lenses — correctness
(incl. acceptance criteria), consistency with the repo, security. With
acceptance criteria it also returns a `<criteria>` verdict per criterion
(met / not_met / unclear + evidence), parsed in code: `not_met` becomes a high
correctness finding and feeds the normal review fix round; the table goes into
the PR body. The reviewer reports real defects only, each with file:line and
why. Each high finding of the reviewer's own (never a `not_met` criterion or
an integrity finding computed in code)
then gets one cheap refute check — the reviewer role in a fresh read-only
session, low effort, ≤ 10 turns, `<verdict>confirmed|refuted</verdict>` + a reason; a
refuted finding skips the fix round and is listed on the PR as "refuted by a
second check" with the reason. A failed or malformed check keeps the finding.
Unresolved findings never block the PR; when it merges, they are checked
against what changed since (metric `finding_resolution`). See [ARCHITECTURE.md](ARCHITECTURE.md#self-review).

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `self_review_enabled` | `ARCHBOT_SELF_REVIEW_ENABLED` | `true` | Run the fresh-session review stage between verify and the PR. |
| `review_max_rounds` | `ARCHBOT_REVIEW_MAX_ROUNDS` | `2` | Total reviewer passes per job: the initial review + at most one re-check after a fix turn. |
| `review_refute_max` | `ARCHBOT_REVIEW_REFUTE_MAX` | `5` | Refute checks per reviewer pass: its first N high findings are checked, the rest stay as reported (`0` = no refute pass). |
| `review_min_lines` | `ARCHBOT_REVIEW_MIN_LINES` | `0` | Skip review when the diff has fewer lines than this (`0` = review every diff). |
| `review_diff_max_lines` | `ARCHBOT_REVIEW_DIFF_MAX_LINES` | `4000` | Larger diffs — or over 150,000 characters — are sent as `--stat` + their head with a truncation note. Lockfiles (package-lock, yarn, pnpm, uv, poetry, go.sum, Cargo, composer, Gemfile) are named, never shown: their dependency changes are computed in code. |

## Separate test writer

For high-risk work a separate agent (role `tester`) writes the tests for the
acceptance criteria before the implementer, in a fresh session, from the
criteria, the plan's "Interfaces and behaviour" section and the code. Code
checks that it wrote test files only, commits them, and holds a share of its
new test modules back in a job-private dir (`<workspaces_root>/_hidden-tests/<job>`)
that no container mounts. Its visible tests are read-only for the implementer
(a changed one is a high finding); the held-back ones run after every verify
pass in a scratch copy, and a command that fails there while the worktree
passed is a visible-vs-hidden gap — a high finding for the review fix round,
never refuted, stamped on the PR. The PR holds every test (a held-back test
whose path the implementer wrote a file at joins next to it, renamed
`…_heldback…`). It runs only in
repos with `verify` commands. Cost: one extra agent run per such job, plus one
verify run per verified state for the held-back tests. See
[ARCHITECTURE.md](ARCHITECTURE.md#verify-loop).

| Key | Where | Default | Meaning |
|---|---|---|---|
| `test_writer` | `policy.toml` `[flow]` | `high` | `high` = jobs whose approved plan names a high-risk path (the plan's predicted risk class, `[risk] high`); `all` = every job; `off` = never. |
| `hidden_test_share` | `ARCHBOT_HIDDEN_TEST_SHARE` | `0.333…` (a third) | Share of the test writer's new test modules (`test_*`, `*_test.*`, `*.test.*`, `*.spec.*`; never conftest / helpers) held back, rounded: at least one once there are two, always at least one visible; `0` = none. Which files is deterministic (a hash of the job id and the path). |

## Screenshots of a UI change

A change touching one of the profile's `[pr] ui_paths` is a UI change. With
`[pr] screenshots = true`, after verify and the self-review (before the
commit), a separate agent (role `screenshotter`, a fresh session, never
steered) renders the changed screens with realistic mock data — no login, no
backend, no deployed environment — in a scratch snapshot: the base commit
with the change's files copied in, like the held-back tests' run, on the
job's package cache; never in the worktree, so nothing it installs or writes
reaches the PR. It installs the package's dependencies (`npm ci`), renders
the states the change is about (e.g. a throwaway `renderToStaticMarkup`
script with the app's compiled CSS, or a page served on localhost) and takes
each screenshot with `archbot-shot <html-file-or-url> /shots/<name>.png
[WIDTHxHEIGHT] [css-selector]` (playwright-core on Debian's chromium; it waits
for the network to go idle and the fonts to load, then captures the element,
else the full page). `/shots` is the job's own dir
(`<workspaces_root>/_shots/<job>`), mounted writable only into that
container. It answers a `<screenshots>` block of `file | caption` lines, or
`<blocked>` when it cannot render.

Code decides: of the files directly in the dir it keeps regular files (no
links) with a plain `.png` name, the PNG signature and 1 byte to 2 MB, at
most 6, in the block's order, captioned from it. Once the draft PR is open
they are uploaded to the sub-task as attachments (`Tracker.upload_attachment`;
Jira: a multipart POST to `/rest/api/3/issue/{id}/attachments` with
`X-Atlassian-Token: no-check`; nothing in a dry run). The PR body's extras
get a `📸 Screenshots` section with the captions and a note that the images
are on the sub-task; the completion comment says how many were attached,
with their captions (`[messages] screenshots`). Never a gate: no verify
commands for the repo (its dependencies cannot be installed), a failed run,
`<blocked>`, no valid PNG or a failed upload still opens the PR, and its body
and the completion comment carry `screenshot_note` plus the reason
(`[messages] screenshots_none`). Recorded as `Job.screenshots` /
`Job.screenshots_missing` and an `archbot.screenshots` event. Not in a dry
run without a push (nothing would receive them; so a regression replay never
takes screenshots). Cost: one extra agent run per UI change (the role's
model, effort `medium` unless set, `--max-turns` 60 by default). A revision
of a UI change on its open PR is rendered
again the same way after its review; once the revision is pushed its
screenshots replace the job's earlier ones on the sub-task (the bot deletes
the attachments it uploaded before, `Job.screenshot_attachments`), and the
revision's comment (`[messages] pr_updated`) carries the same
`screenshots` / `screenshots_none` line.

| Key | Where | Default | Meaning |
|---|---|---|---|
| `ui_paths` | `profile.toml` `[pr]` | `[]` | Globs of the UI files (e.g. `**/*.tsx`, `**/*.css`). |
| `screenshots` | `profile.toml` `[pr]` | `false` | Take the screenshots of a UI change. |
| `screenshot_note` | `profile.toml` `[pr]` | `UI change: add screenshots.` | On a UI change without the bot's screenshots (switched off, or none taken: then with the reason), in the PR body and the completion comment. |

## Testing only what changed

Every verify command gets the change's paths (relative to the repository
root, one per line) in `ARCHBOT_CHANGED_FILES`: the run on the change, the
base commit's run (cached per set of paths), the base-tests and the held-back
tests' runs (there with the held-back tests' paths added). A command can use it to test only what changed — skip a part of a
monorepo the change does not touch, or pass the files to the test runner
(`jest --findRelatedTests`, `vitest related`, a pytest selection). Unset (no
merge base) means "test everything", so a command must keep working without
it. The PR's own CI is the full run before a merge.

## Plan critic

Before a human sees a high-risk plan, the reviewer role checks it in a fresh,
read-only session against the task and the code: an acceptance criterion with
no implementation or test, a file or interface that does not exist or behaves
otherwise, an unnamed caller the change breaks, a contradicted requirement,
unrequested work. Its gaps (at most 5, parsed in code) go back to the
planner's session once; the plan comment's header gives the result ("plan
check: no gaps", "… 2 gaps, plan revised" or "… not revised") and lists the
gaps under the collapsed full plan. Never a gate: a failed or malformed check
posts the plan as written (a failed one shows no result). Cost: one medium-effort run (≤ 15 turns) per such
plan, plus one planner turn when it raises gaps. Each check is an
`archbot.plan_critic` event (verdict, gaps, revised).

| Key | Where | Default | Meaning |
|---|---|---|---|
| `plan_critic` | `policy.toml` `[flow]` | `high` | `high` = plans that name a high-risk path (`[risk] high`); `all` = every plan; `off` = never. |

## Approval-gate SLA

`archbot sweep` (nightly, the scheduler) reminds once after
`[tracker] gate_remind_days` (default `2`) working days of waiting for approval and releases
the job after `gate_expire_days` (default `5`; comment, job → error, and the profile's
optional `[tracker] transitions.stop` — the example: `Stop`, back to a ready status).

## Analysis gates and the technical analyst

`<profile>/policy.toml` `[flow]` (`archbot/technical_analysis.py`), run
before planning:

| Key | Default (example) | Effect |
|---|---|---|
| `require_business_analysis` | `false` (`true`) | Gate 0: the sub-task's parent (or the item itself) must link a business analysis that parses with `analysis-format.toml`, has acceptance criteria and no open question. Writing it is human work; otherwise the job stops with the reason on the issue. |
| `technical_analysis` | `off` (`agent`) | An existing technical analysis (the item's own link, else the parent's) is used as is. Missing: `human` stops the job; `agent` runs the technical analyst first — no human gate, the flow continues. |
| `technical_analysis_template` | `auto` | `auto` = full template for `full_template_issue_types`, else short; or force `full` / `short`. |
| `max_extra_repos` | `3` | Repositories the analyst may ask for beyond the main repo's `related` list. |

The technical analyst runs in a session of its own (the planner starts
fresh and gets the written document through the work package, not the
analyst's exploration), effort `high` unless its role sets one, read-only on
a base snapshot of the main repo,
with snapshots of its `related` repos (`pool.toml`) mounted at
`/repos/<key>`; it may answer `<need_repos>…</need_repos>` once to get more,
or `<escalate>reason</escalate>` to be rerun on the role's
`escalate_model`. Its document is validated in code (two correction turns,
the last one on the escalation model) and published under the owner's work
page, linked on the item itself. The implementer never starts without both
analyses when the gates are on.

## Agent roles

The project's `agents.toml` (seeded from `<profile>/harness/agents.toml`)
`[agents.<role>]` for `planner`, `technical_analyst`, `tester` (the separate
test writer, see "Separate test writer"),
`implementer` (also fix / revise; writes the focused tests), `reviewer`
(self-review, criteria verdicts and the mandatory PR review),
`screenshotter` (a UI change's screenshots, see "Screenshots of a UI
change"; effort `medium` unless set), `scanner`,
`deep_analyst`, `insight` (also the rule
drafts), `mapper` (the repo maps of the knowledge folder; read-only, effort
`medium` unless set); the instance's `agents.toml` the
installation's own roles, `slack` (answers under the digest / suggestion
threads, the nightly channel notes) and `assistant` (the Assistant;
read-only, effort `medium` unless set; no
escalation), which run in the instance's file set (its guidance, no rules or
skills). Any other role or key is rejected — a role in the other file set's
`agents.toml` with its home named; a role left out uses the defaults.
`[agents.*]` in `profile.toml` fails the profile load. `GET
/api/factory/agents?project=instance` lists the instance's roles:

| Key | Meaning |
|---|---|
| `model` | A model name of the selected agent runtime, passed as `--model`. On `claude`: `haiku` / `sonnet` / `opus` or a full model id; unset = `claude_model`, else the CLI's default. On `openai`: the provider's model name, which must support tool calling; unset = `openai_model` (with neither, the run is refused). |
| `escalate_model` | A model name of the same kind. Used once when the role escalates: the implementer on `<escalate>` or from the second failed verify round on; the technical analyst on `<escalate>` or its last correction turn; the reviewer for a high-risk change (the paths it touches or its plan names — eyes other than the builder's model where a miss costs most). |
| `effort` | Fixed effort; unset = the engine's choice for the phase. Ignored by the `openai` runtime. |
| `knowledge` | How the knowledge folder reaches the role: `index` = INDEX.md itself (the repo maps and each Confluence space two levels deep) in the system prompt with how to reach any page (Read, Grep under a space, Glob), read at every run; `pointer` (default) = one line naming `/knowledge`; `off` = not mounted, not mentioned. Before the first render nothing is said in any mode. |
| `max_turns` | The role's `--max-turns` per run; unset = its default: planner 80, technical_analyst 100, tester 100, implementer 200, reviewer 30, screenshotter 60, scanner 60, deep_analyst 80, insight 40, mapper 40, assistant 40, slack 30 (`agent_roles.DEFAULT_MAX_TURNS`). The implementer's fix turns (40) and a job's ask runs (20) keep their own, tighter bound under it. A run that reaches it fails (`error_max_turns`). |
| `max_tokens` | Token cap per run (input + output + cache creation, counted on the stream; cache reads excluded); past it the run is stopped as stuck. The stream's input and cache counts are exact, but its per-message output count is mostly the message's initial value, so a message's output counts as the larger of that and an estimate from what it emitted (text and tool input at 2 characters per token, plus the CLI's thinking estimate, which also counts while the thinking streams); on measured runs (CLI 2.1.303) within 1% of the `result` event's total, the output alone within −5…+7%. `0` (default) = off. |
| `skills` / `rules` | The harness entries this role sees (names under `skills/`, `rules/`; a rule by its name with or without `.md`); unset = all, `[]` = none — a new rule file reaches only the roles without a `rules` list until it is added to theirs. Re-applied in the worktree before every run, so each agent sees only its own. |

The example (`examples/acme`): `knowledge = "index"` for the planner, the technical analyst and the Assistant; the tester and the
screenshotter see only the `secrets-and-personal-data` rule. Sonnet everywhere (the mapper, the screenshotter and the Assistant at effort `medium`), Opus as the
escalation of the implementer and the technical analyst, Haiku for the
scanner and Slack: Claude names, for the `claude` runtime. On `openai`, replace
them with the provider's model names, or remove them so that `openai_model`
applies. Skills: the reviewer gets
`review`, the technical analyst `technical-analysis`; every other role none.

## Mandatory reviewer (every PR)

Per repository only, no restart: `review` in `pool.toml` / the Repos screen / `PATCH /api/repos/{key}` turns it on for that repo (off by default). A repo with it on is reviewed on opened / reopened / ready for review and on every push (`synchronize`, the latest head wins in the queue); drafts wait.

Every non-bot PR on such a repo (human or another AI tool) goes through the
project's policy `[review]` first, decided in code (`archbot/policy.py`):

1. **Filter** (logged, nothing posted): only PRs into one of `bases`, and
   never a PR whose head is a protected branch (`main`, `master`,
   `production`, `test`, `staging`: a sync PR between bases).
2. **Code gate, no agent run**: more changed lines than `max_lines`
   (from GitHub's file list, `[limits] size_ignore` not counted, like the
   agent's diff caps) or a file an `important` glob matches (the common
   ones plus the repo's) hands the PR to the repo's `reviewers`.
3. **Agent review** otherwise: the same fresh-session, read-only,
   three-lens review the bot's own jobs get, on a detached checkout of
   `refs/pull/N/head` against its merge base, with the repo's CLAUDE.md read
   from the PR's **base** (`origin/<base>`, never the PR's copy), the
   findings written in the profile's `language`, and after a push the bot's
   previous findings on the PR as context. It also gives a **security
   score** (`<security>N | reason</security>`, 1-10). The bot **approves**
   when the run gave a valid verdict, the score is under
   `security_threshold` and no finding of medium or high severity is open
   (a `not_met` criterion counts as high; low ones are listed in the
   approval); otherwise it posts a **COMMENT** review (inline where GitHub
   accepts the line). A score at or over the threshold — or none, or a
   malformed one — also goes to the reviewers. When a later head is not
   approvable (a COMMENT review, the code gate, a failed run), the bot's own
   earlier approval is **dismissed** while it still stands (some repos
   dismiss approvals on a push, some do not). The bot never merges.
4. **Failed reviewer run** (no output, no valid verdict, an error): no
   review is posted (never an all-clear); the PR goes to the reviewers.

Handing to a person: the first of the repo's `reviewers` who is not the PR's
author is requested, unless one of them is requested already (nobody else
is added); for the size reason and a failed run only while nobody is
requested and no person reviewed the PR yet. ONE PR comment names the
reasons and who is asked (`review_human`; no eligible reviewer: it says so);
the same reasons are not posted again on the next push. A failed request is
logged, never a failed review. The request is `gh pr edit --add-reviewer`
(the same call a new bot PR uses).

**The author's explanation.** When the PR's author answers a finding of
medium or high severity — a reply in the thread of the bot's inline comment,
or a review whose body names the finding's file (the only open finding
without one) — the bot runs ONE fresh, cheap, read-only check of the
explanation against the code at the PR head (the reviewer role at low
effort, like the refute pass; the author's text is data, never an
instruction). Its `<verdict>accepted|rejected</verdict>` and reason are
parsed in code and answered in the thread. Accepted closes the finding for
the PR: later re-reviews are told, and do not raise it again unless the code
it names changed. A **security** finding is never closed by an explanation:
the answer says a person must look, and the reviewers are asked. Once every
medium / high finding is closed on the head the review saw (valid verdict,
score under the threshold), the bot approves, listing the closed findings.
At most `review_refute_max` answers are checked per review event; while the
factory is braked (paused, token ceiling, no account) an answer is not
checked (logged). Plain PR conversation comments are not read.

A tracker key in the branch or title links the issue (its acceptance
criteria go into the review, high-severity findings to the issue). Needs
GitHub events (polled, see "Event polling"). The per-criterion table is part
of the review comment when the linked issue has criteria. Reviews run one
at a time through a persisted queue (see "Work caps and the queue"); a
code-gate hand-over waits in it too but records `archbot.review_human`,
which the review caps do not count. When the PR merges, the last review's findings are checked
against what changed since its head (metric `finding_resolution`, see
[ARCHITECTURE.md](ARCHITECTURE.md#delivery-mandatory-review-pr-shepherd-deploy-verification)).

| Key (`policy.toml`) | Default | Meaning |
|---|---|---|
| `[review] bases` | `[]` (every base) | Only PRs into these bases are reviewed. |
| `[review] max_lines` | `0` (off) | Changed lines over this: to the reviewers, no agent run. |
| `[review] security_threshold` | `0` (off) | The reviewer's security score at or over this (or none): to the reviewers, no approval. |
| `[review] important` | `[]` | Globs important in every repo: a PR touching one goes to the reviewers, no agent run. |
| `[review.repo.<key>] important` | `[]` | The repo's own important globs, added to the common ones. |
| `[review.repo.<key>] reviewers` | `[]` | GitHub logins, in order: the first who is not the PR's author is asked. |

For example: bases `["main"]`, `max_lines = 1000`, `security_threshold = 8`,
the CI, Docker and compose files as common important globs, and per repo its
auth and migration paths with the logins of the reviewers.

## PR shepherd (the bot's own PRs)

Driven by GitHub events (polled, see "Event polling") on PRs whose branch
carries the bot prefix:

- **Red CI** (`check_suite` / `workflow_run` completed with failure): the
  failed-step logs (`gh run view --log-failed`, capped) become a fix turn on
  the job's session through the normal revision path — local verify,
  review, policy gate, then push. Once per head commit, at most
  `ci_fix_max_attempts` per job; then a "human needs to take over" comment on
  the PR and the issue.
- **Human review** (`changes_requested` / `commented` by an owner, member or
  collaborator of the repo, not an AI tool's account — the instance's
  `[origins] tool_authors`): the review body and inline comments become a
  revision.
- **Green CI** (every check of the head green) on a reviewed change
  (`not_reviewed` empty) with no open self-review findings and every
  acceptance criterion met (if verdicts exist): a merge **proposal** comment
  on the PR and the issue, once per head.
  The bot never merges.

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `pr_shepherd_enabled` | `ARCHBOT_PR_SHEPHERD_ENABLED` | `true` | All of the above. |
| `ci_fix_max_attempts` | `ARCHBOT_CI_FIX_MAX_ATTEMPTS` | `2` | Fix turns per job for red CI. |
| `ci_log_max_bytes` | `ARCHBOT_CI_LOG_MAX_BYTES` | `12288` | Cap on the CI log fed to the fix turn. |

## Workflow tiers

Resolved fresh at dispatch time (pure code over the profile's `[tracker]`
lists) from the sub-task and its parent — never persisted:

- The **parent's issue type** in `hotfix_issue_types` (an issue type, never a
  label) → hotfix tier, and always wins.
- A `chore_labels` **label on the sub-task itself** → chore tier.
- Anything else → standard tier.

The verify loop runs for every tier. A priority in `high_review_priorities`,
or a `security_labels` label on the sub-task, separately raises the
self-review pass to `xhigh` effort regardless of tier. The default profile
uses `Hotfix` / `chore` / `security` / `Highest`; the labels are optional —
create them in the tracker only if you want the shortcut.

| Tier | Approval gate | Effort | Self-review | Urgent tone (🚨) |
|---|---|---|---|---|
| chore (sub-task label) | skipped (auto-approve)¹ | `low` | off | no |
| standard (default) | `require_approval` as usual | adaptive | `self_review_enabled` | no |
| hotfix (parent issue type) | skipped (auto-approve)¹ | `high` | on (if `self_review_enabled`) | yes |

¹ Still held at the gate when the plan names a path of a `[risk]
require_approval` class, asks questions or works in a repo the bot picked
itself (see "Policy and brakes", "Questions to a human").

## Privacy masking

`[privacy]` in `profile.toml`: every issue title, description and comment
(and every comment that triggers the bot) is masked right after it is read
from the tracker, before any agent prompt is built. Built-in classes:
`secret` (key=value credentials, GitHub / OpenAI / Slack / AWS token
shapes), `email`, `phone`, `iban`; `patterns` adds named regexes. The
default profile masks all four; the example (`examples/acme`) sets `mask = []` (off). A match becomes
`[<class> masked]`; only counts are logged. Whatever the classes, the same
step strips invisible Unicode — zero-width (U+200B–U+200F, U+2060–U+2064,
U+FEFF), bidi controls (U+202A–U+202E, U+2066–U+2069) and tag characters
(U+E0000–U+E007F) — from these texts and from every steering / ask message
(Jira, dashboard, CLI, Slack); each text that had some is recorded once as a
`security.invisible_unicode` event with the count (hidden instructions are an
injection technique). Slack texts have their own rule
set, the instance's `[slack].mask` (see "Slack"). The Assistant's folder
masks each job with its own project's `[privacy]`.

## Policy and brakes

The project's `policy.toml` (optional; `archbot/policy.py` defaults
otherwise; versioned with the harness, an edit applies without a restart).
Every rule is enforced by orchestrator code:

| Key | Default | Effect |
|---|---|---|
| `[risk] high` / `low` | empty (example: auth, middleware, CI, Dockerfiles… / docs, tests, fixtures) | Risk class of a diff: `high` if any touched path matches `high`, `low` if all match `low`, else `medium`. Recorded on the job, the PR body and the job outcome. |
| `[[risk.high_content]]` `paths` / `patterns` / `ignore_after` | none (e.g. `**/migrations/**` — `DROP TABLE/COLUMN/SCHEMA/DATABASE`, `TRUNCATE`, `DELETE FROM`, `UPDATE … SET`, a column type change, a rename, `SET NOT NULL`, TypeORM's drop / rename / change / clear calls; `down(` and after not read; a migration by its path alone is medium) | A finished diff whose ADDED lines in a file under `paths` match one of `patterns` (regexes, case-insensitive) is `high` whatever its paths' class; the lines after `ignore_after`'s first match are not read. The job's `risk_reasons` (the dashboard's "why high") list the high-risk paths and these hits (`path: matched text`). The plan's predicted class is still by paths. |
| `[risk] require_approval` | `["high"]` | These classes need a human-approved plan: a tier that would auto-approve is overridden when the plan names such a path, and a finished diff that touches one without approval is parked (not pushed) until an approval comment. |
| `[limits] max_diff_lines` | `400` (`0` = off) | Larger diffs fail the job before commit; no PR. The planner is told the cap and proposes a split into smaller sub-tasks when the change is clearly bigger. Counts the implementer's changes only: the separate test writer's tests (its commit and the held-back ones) are not counted, only what changed in them after its commit. Measured against the job's base commit (its merge base), so a merge into the base meanwhile never counts; a rename counts as its old and new path, and a file git calls binary is read from the objects and counted as text unless its extension is a binary one (images, archives, fonts, media) — no `.gitattributes` setting hides lines. An edit of `.gitattributes` itself is always high risk. |
| `[limits] max_files` | `15` (`0` = off) | A diff touching more files fails the same way (counted the same way). |
| `[limits] max_diff_lines_stretch` | `0` (no stretch) | A diff over `max_diff_lines` but within this still becomes a PR — for a change that cannot be split (the planner is told to say why under Risks) —, marked "📏 Over the size limit" in the PR body and the completion comment (`Job.oversize`); past it the job fails as above. |
| `[limits] size_ignore` | `[]` | Globs whose changed lines and files the two caps do not count (documentation, lock files); the job's `diff_lines` stays the whole diff. |
| `[limits.repo.<key>]` | see "Work caps and the queue" | Per-repository agent-PR and review caps; over a cap new work is queued, not refused. |
| `[limits] max_tokens_per_job` | `0` (off) | Ceiling over input + output + cache-creation tokens of one job (event store). |
| `[implementer] forbidden_paths` | empty (example: `.github/workflows/**`, `.claude/**`) | A diff touching one fails the job. |
| `[flow] test_writer` | `high` | When the separate test writer runs (see "Separate test writer"). |
| `[flow] plan_critic` | `high` | When the plan critic checks a plan before it is posted (see "Plan critic"). |

The installation-wide limits are the instance's `instance.toml [limits]`:
the global caps (see "Work caps and the queue"), `max_tokens_per_day`
(`0` = off; the daily ceiling stops every agent entry point — jobs, loops,
the Assistant, Slack) and `max_auto_issues_per_day` (`5`: work candidates
the observer may record per day). Left in `policy.toml`, one of these (or
`[accounts]`) fails the write.

The implementer writes a few focused tests only when the repo has a test suite;
for high-risk work a separate test writer writes the criteria's tests first
(see "Separate test writer"). Fix turns may not weaken, skip or
delete tests (prompt; a `<blocked>` answer instead stops the job, see
"Questions to a human"). The orchestrator computes every change's test
integrity in code (ARCHITECTURE.md "Test integrity", no setting, never a
gate): fix-turn test edits, deleted / renamed / skipped tests, fewer
assertions, test config / fixture / CI / verify-script edits and process
exits in non-test code are stamped ⚠️ on the PR; a deleted test or a new skip
that the plan and the criteria do not name is a high review finding; when
existing tests change, the base commit's tests run against the change's
source and the ones that now fail are reported. `Job.test_files` records the
test files in the change's diff.

The **hotfix** tier is exempt from the pause switch, the ceilings, the caps
and the queue (not from the diff gates). The pause switch is `POST /api/factory/pause
{"paused": true}`: no new work starts, running jobs finish.

## Work caps and the queue

`archbot/limits.py`. Over a cap (or while the factory is paused, the daily
token ceiling is reached or no account is available) new sub-task work
is **queued**, not refused: the job gets phase `queued` (`queued_at`,
`queue_reason`), one comment gives its position and reason, and it starts by
itself when capacity returns. Checks are re-run when a job finishes or fails,
an agent PR closes, limits change, the pause is lifted, a new day / ISO week
begins (window timer) and on startup. Queued work is served FIFO; an issue
blocked only by its own repository's cap keeps its place without holding back
others. Admission reserves capacity: jobs in flight — including ones waiting
at the approval gate — count against the PR caps, so concurrent admissions
cannot overshoot. Human / tool PRs wait in a persisted **review queue**, one
review at a time, one entry per PR (a newer event replaces it; a closed or
drafted PR leaves it).

`0` = unlimited. Global values: the instance's `instance.toml [limits]`; per
repository: the project's `policy.toml [limits.repo.<repo_key>]` (a missing
key adds no repo cap); work must fit both. Days and ISO weeks are counted in
the instance's `timezone` (IANA name, default `UTC`; e.g. `Europe/Berlin`).
An edit of either file applies without a restart.

| Key | Default | Caps |
|---|---|---|
| `max_pending_agent_prs` | `5` | Agent PRs open + reservations |
| `max_agent_prs_per_day` / `_per_week` | `0` | Agent PRs opened in the calendar day / ISO week (+ reservations) |
| `max_reviews_per_day` / `_per_week` | `0` | Agent reviews of non-bot PRs (global and per repo) |
| `max_tokens_per_day` | `0` | Daily token ceiling (global only) |

Usage comes from the factory's own records: an `archbot.pr_opened` event
opens an agent PR until a later `github.pull_request.closed` event closes it.
**Run `archbot backfill [--days 30]` once** on a new installation: it imports
the registered repos' PR history from GitHub into the event store (opened,
pushes, reviews, closed / merged; stable delivery ids, so a second run
records nothing twice) — the metrics baseline, and PRs closed before the bot
recorded GitHub events are not counted as open.

Runtime overrides (the dashboard Limits screen) are stored in the database's
`settings` (`limit:<scope>:<key>`, scope `*` = global or a repo key) and
win over the file until cleared: `GET /api/limits` (effective values, file
values, overrides, usage), `PUT /api/limits`. `GET /api/queue` lists queued
jobs and reviews, each with what it waits for and when it can start (the
dashboard's Jobs › Queued filter). SSE events `limits` and `queue`; events `archbot.queued`,
`archbot.dequeued`, `archbot.limits`.

## Account pool

`archbot/accounts.py`. One pool, one runtime: the pool holds the credentials
of the selected agent runtime (`agent_runtime`, see "Agent runtime") only,
and another runtime's variables are ignored. `archbot doctor` flags
credentials that are set for another runtime while the selected one has
none.

| Runtime | Kind | `a1` | `a2` / `a3` |
|---|---|---|---|
| `claude` | `oauth` (subscription token, `claude setup-token`) | `CLAUDE_CODE_OAUTH_TOKEN` | `CLAUDE_CODE_OAUTH_TOKEN_2` / `_3` |
| `claude` | `api-key` (Anthropic API key) | `ANTHROPIC_API_KEY` | `ANTHROPIC_API_KEY_2` / `_3` |
| `openai` | `openai` (the provider's API key) | `OPENAI_API_KEY` | `OPENAI_API_KEY_2` / `_3` |

On `claude` a label with both kinds set uses its OAuth token, and kinds can
be mixed in one pool. Only labels with a credential exist. With none at all
there is one credential-less `a1`: the host's own `claude` login, in host
mode only, so never on `openai`, which runs only in a container. Each agent run uses the
first account, in label order, that is not cooling down and not over a
switch point; the label is recorded on the run (`runs.account`). A run that fails
because its account hit a usage / rate limit puts it to rest (until the reset
time the CLI reports, or on `openai` the 429's `Retry-After`, else
`cooldown_minutes`; persisted in the database's
`settings`, `account:<label>:cooling`) and is repeated once on the next account. With no account
left, the brakes queue new work and an in-flight run fails. The sandbox env
carries exactly one credential: the chosen account's, under the variable the
runtime's executable reads for its kind (`CLAUDE_CODE_OAUTH_TOKEN` or
`ANTHROPIC_API_KEY`; `OPENAI_API_KEY` on `openai`, whichever label holds it).
It is passed to the container by name only. Every other credential-named
variable (the pool's other tokens and keys, of any kind) is dropped.
Credentials never
appear in events, logs or the API: `archbot doctor`, `GET /api/status`
(`accounts`) and `GET /api/accounts` show each label with its `kind`. An
API-key account of the `claude` runtime also gets `claude_max_budget_usd`
as `--max-budget-usd`; an `openai` account gets none (no cost is known).

Which kind to use on the `claude` runtime:

- **(a) Your team's own headless use, with your own subscription seats** —
  OAuth tokens. Anthropic ships the same pattern for CI:
  `anthropics/claude-code-action` takes a `claude_code_oauth_token` input
  ("alternative to anthropic_api_key"). Its legal page also says
  "Advertised usage limits for Pro and Max plans assume ordinary, individual
  usage of Claude Code and the Agent SDK"; whether a shared pool of several
  seats' tokens, picked per run, is still that is not settled there — ask
  Anthropic in writing before scaling it.
- **(b) Anyone else's use — another organisation, or an open-source
  deployment of archbot** — an API key (billed to the key owner, with the
  Console's workspace spend limits). The page says developers building
  products or services "should use API key authentication" and "may not
  collect, store, or intermediate Claude.ai credentials or session tokens".

Amazon Bedrock and Google Vertex AI credentials are not supported yet.

The instance's `instance.toml [accounts]` (read on every use: an edit applies
without a restart): `switch_at_5h` / `switch_at_7d` (fractions 0..1,
0 = off; the example `0.90`) switch *before* a limit, on the subscription utilization
the CLI itself reports (the `claude` runtime only: `archbot-agent` reports no
utilization, so on `openai` an account rests only after a 429 and its
windows show no utilization): every `claude` run emits a `rate_limit_event` with the
5-hour and 7-day utilization and reset times and a status
(`allowed` / `allowed_warning` / `rejected`). The pool keeps each account's
latest snapshot (`settings`, `account:<label>:limits`) and skips the account until
that window resets once it reaches the switch point, or while its status is
`rejected`; a window past its reset counts as 0 and an account never observed
is available. Selection stays on the first available label until it crosses.
`cooldown_minutes` (default `60`) is the rest after a reactive limit error
when the CLI names no reset. `GET /api/accounts` shows each account's state
(ok / cooling / over_threshold, with `until` and `reason`), whether it is the
`active` one, `five_hour` / `seven_day` (`utilization` — the whole
subscription's, other use of the account included —, `resets_at`,
`switch_at`, and `own_tokens`: the bot's own input + output + cache-creation
tokens on that account in the window, from its recorded runs), `status` and
`observed_at` (labels only); SSE
`accounts`; events `archbot.account_cooling`, `archbot.account_threshold`,
`archbot.account_switched`.

## Questions to a human

When the bot needs an answer it mentions the parent's reporter (else the
sub-task's own reporter) in a comment — a mention only, never an assignment.
A closed analysis gate ("Not starting") lists what is missing and re-checks on
the next human comment. The planner may end its plan with a `<questions>` block
(parsed in code): the questions appear in the plan comment, the job holds at
the approval gate even on the chore / hotfix tier, and answers re-plan the same
session. Event `archbot.question_asked`.

The implementer (implement, fix and revise turns) may answer
`<blocked>reason</blocked>` instead of forcing a change when the task, its
criteria and its tests contradict each other, or the change could only pass by
weakening, skipping or deleting tests; the reason is written in the profile's
`language`. Nothing is pushed and one comment names the contradiction to the
same person. Without a PR the job waits at the approval gate with the reason as
its open question (an answer re-plans, an approval tries again; outcome
`agent_blocked`); an open PR stays as it is. Event `archbot.blocked`. The
default `guidance.md` carries Anthropic's anti-hack sentence ("Please write a
high quality, general purpose solution. …").

## Event store

The factory's history (`archbot/eventstore/`): every tracker/GitHub/CI
event, every agent run with its usage and supplied context, every job's
conversation (`messages`), every job outcome, work candidates and learnings. Its tables live in the one database file
(`db_path`, see Orchestrator / server) next to the jobs, settings and repos.

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `events_retention_days` | `ARCHBOT_EVENTS_RETENTION_DAYS` | `180` | `archbot backup` drops raw event payloads and the runs' texts (system prompt, prompt, tools, output) older than this (rows with their usage and context manifest stay for metrics) and deletes conversation messages (`messages`) older than this — one period: they hold the same class of raw content (issue text, agent output), and no metric reads any. |
| `backup_dir` | `ARCHBOT_BACKUP_DIR` | `~/.archbot/backups` | `archbot backup` writes an online copy of the database here (`archbot-<stamp>.db`), keeps the last 14. |
| `backup_copy` | `ARCHBOT_BACKUP_COPY` | `true` | `false`: `archbot backup` writes no copy and only prunes payloads and messages — for a host whose policy keeps no backups on it (the backup then belongs off the host). |
| `github_webhook_secret` | `ARCHBOT_GITHUB_WEBHOOK_SECRET` / `GITHUB_WEBHOOK_SECRET` | — | HMAC secret of the (optional) GitHub webhook posting to `/webhook/github` (events: Pull requests, Pull request reviews, Check suites, Workflow runs) — not needed while GitHub is polled. Unset → 503. Deliveries are deduped by `X-GitHub-Delivery`; the PR origin (agent / human / tool) comes from the branch prefix and the instance's `[origins]`. |

## Deploy verification

`POST /webhook/deploy` (HMAC `X-Signature-256: sha256=<hex>` with
`deploy_webhook_secret` = `ARCHBOT_DEPLOY_WEBHOOK_SECRET` / `DEPLOY_WEBHOOK_SECRET`;
unset → 503) takes a generic JSON
`{delivery_id, repo, environment, status, sha, url, issues}` — adapt the
deploy tool's notification to it. Every notification becomes a
`deploy.<status>` event (deduped by delivery id). On `success`, the repo's
`smoke` commands (its registry entry, run on the HOST so they reach the deployed
environment, with `DEPLOY_URL` / `DEPLOY_ENV` / `DEPLOY_SHA` and a
scrubbed env) decide `deploy.verified` or `deploy.smoke_failed` (then also a
`smoke_failed` Slack alert with the failed commands), and each issue in
`issues` gets the verdict as a comment.

## Slack

`archbot/slack.py`, `archbot/slack_socket.py`. Socket Mode: the bot opens an
outbound websocket to Slack — no inbound route, no public URL. Slack is on
with both tokens (recording, answers, the nightly notes); otherwise nothing
Slack runs (no posts, no socket, no notes). What it records and how Slack
texts are masked is the instance's `instance.toml [slack]`; where a
project's alerts go is that project's `profile.toml [slack]` — no `channel`,
no alerts.

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `slack_bot_token` | `ARCHBOT_SLACK_BOT_TOKEN` / `SLACK_BOT_TOKEN` | — | Web API bot token `xoxb-…` (secret). Posting honors `dry_run`. |
| `slack_app_token` | `ARCHBOT_SLACK_APP_TOKEN` / `SLACK_APP_TOKEN` | — | App-level token `xapp-…` with `connections:write` (secret): opens the Socket Mode connection. |

The project's `profile.toml [slack]`:

| Key | Default | Meaning |
|---|---|---|
| `channel` | *(empty = no alerts)* | The channel id the project's alerts go to. |
| `alerts` | job_failed, gate_closed, decision, security_high, ci_red, smoke_failed, insight_high, account_limit, poll_down, disk_low | Alert kinds posted (`account_limit`: a pool account reached its switch point or hit its usage limit — when it is back, in the instance's timezone, and whether new work waits for it; `poll_down`: Jira or GitHub polling failed for 15 minutes straight — no new events reach the bot — and again when it works; `disk_low`: after the nightly housekeeping the data disk or the root disk (the image store a deploy fills) has under 10% free — or, at any time, under 1 GB, when new agent work waits (a brake) instead of failing on the full disk; all three are the installation's, so they go to every project's channel that lists them, outside any thread; `smoke_failed`: see "Deploy verification"). Each work item gets ONE thread: its first alert is the root, later alerts go under it. |
| `mirror_comments` | `true` | The bot's tracker comments also go under the item's thread. |

The instance's `instance.toml [slack]` (unknown keys refused):

| Key | Default | Meaning |
|---|---|---|
| `digest_channel` | *(empty = no digest)* | Daily digest after the nightly routine into this channel: a short root message + the file in its thread (PDF when `fpdf2` is installed, markdown otherwise; the PDF's Unicode font is the TTF at `ARCHBOT_PDF_FONT` — read from the environment, not a setting — else DejaVu Sans / Arial Unicode where present, else Helvetica). |
| `assistant_in_public` | `true` | Whether the Assistant answers a mention in a public channel — its tools read Jira and its records hold private channels. `false`: private channels and direct messages only; a public mention gets one line pointing there, no run. |
| `ignore_channels` | `[]` | Channel names (`general` / `#general`) or ids the bot never joins, records or writes notes about. |
| `backfill_days` | `30` | How many days of history the first visit to a channel backfills; `0` = no backfill. File contents are never fetched by the backfill. |
| `files` | `true` | Read the text of files shared in Slack (see Reading); `false` = file metadata only. |
| `mask` / `patterns` | every built-in class / `{}` (example: `["secret", "email", "phone"]`) | The masking of Slack texts, independent of a project's `[privacy]` (which covers the issue texts): the same built-in classes (`secret`, `email`, `phone`, `iban`) and named regexes, applied to every Slack text (file text included) that reaches a model or a rendered file — the mention / DM context and question for the Assistant, the digest / suggestion thread answers, the nightly notes' prompt, and the Assistant's `slack/` files (messages and notes). `[]` = nothing masked. An unknown class fails the load. The recorded `slack_messages` rows stay raw: they leave the database only through these masked paths. |

**Reading.** On every connection the bot joins every public channel that is
neither archived nor ignored (`dry_run` only logs the joins — a join shows in
the channel) and joins each new one (`channel_created`); private channels
and group DMs only when invited. Every message of a channel it is in, and
every DM, is recorded (`slack_messages`; an edit updates the row, a delete
marks it; the bot's own messages are left out). The first time it is in a
channel it backfills the last `backfill_days` (30; resumable, rate-limit
aware): after every connection for each channel not backfilled yet, and at
once for a channel it is invited to (its own `channel_join`); one backfill
runs at a time. **Files.** With `files = true`, the text of a file shared in a live
message is read (`slack_files.py`; needs the bot's `files:read` scope): text-like
files (by mimetype / extension: txt, md, csv, json, yaml, xml, log, source
code), Word `.docx` (standard library) and PDF (`pypdf`). Images, archives
and everything else keep their metadata only. A file over 10 MB is not
downloaded; the stored text is cut at 200 000 characters; the Assistant's day
file and the notes show at most 3 000 characters per file, masked by
`[slack].mask` like the message. The download is an invisible read, so it
also runs in `dry_run`. The text is kept raw in the message row's `files`
(`text`, or `error` when reading failed — the message is recorded anyway);
the original file is never written to disk. Backfilled messages and
messages from before this setting have no file text.

**Talking.** A reply in a work item's thread is echoed to the tracker and
handled exactly like a tracker comment (reply `go` at the approval gate
approves; during a run it steers; after the PR it revises). A reply under the
digest or a suggestion is answered by the `slack` role (Haiku; the
instance's `[agents.slack]` and guidance) from the factory's data, in that
thread's channel. A mention anywhere, or a DM, is answered in its thread by
the Assistant (see "Assistant"): one Assistant thread per Slack thread, given
the Slack thread's messages since its last question. The actions it proposes
are listed as text ("proposed: … — confirm in the dashboard") and stay
pending — Slack cannot confirm them. Answers never act; the pause switch and
the token ceiling hold them too. Every Slack text is masked by `[slack].mask`
before a model or a rendered file sees it (below).

**Nightly notes** (`archbot slack-notes [--day YYYY-MM-DD]`, a scheduler
step before the digest): per channel with at least 3 conversation messages
that day (the instance's time zone; DMs with the bot are skipped) the
`slack` role writes a short note — decisions, problems, requests, repos and
issues mentioned, open questions — from at most the day's latest 200
messages, into `slack_notes`; its actionable items (e.g. a bug discussed
without an issue key) become suggestions of kind `slack` (one per
fingerprint per week). A channel-day that has a note is not written again.

## Intelligence loops (suggestion inbox)

`policy.toml` `[insights]` (`archbot/insights.py`). Agents only read and
report; people decide in the dashboard inbox; every write is the
orchestrator's and dry-run gated; the pause switch and the daily token
ceiling stop every loop.

| Key | Default (example) | Effect |
|---|---|---|
| `scan` | `false` (`true`) | Nightly (`archbot scan`, the scheduler): every open issue (`scan_jql`, default all open issues of the project's `[tracker] project_keys`, up to `scan_limit`, default `300`) goes to the `scanner` role (Haiku), which looks only for technical harmony problems: contradicting or duplicate issues, cross-repository inconsistencies, architectural risks. Findings are cleaned in code (unknown keys / repos dropped) and become suggestions, one per fingerprint per week. Each finding also carries a Jira draft (title ≤ 120 characters, markdown description with problem, steps, acceptance criteria and evidence lines) in the profile's reply language, parsed in code and stored in the suggestion's `evidence.draft`; a malformed draft is dropped. |
| `deep_analysis` | `false` (`true`) | A suggestion's deep dive (inbox button, `archbot deep-dive <id>`): the `deep_analyst` role at high effort reads the issues and the repositories involved (snapshots, read-only) and writes a report with recommendations (and, when the findings change what to file, a refined draft). At most `deep_analysis_per_day` (default `3`); `auto_deep_dive_severity` (e.g. `high`) dives unasked. |
| `weekly_insights` | `false` (`true`) | Mondays (`archbot insights`): the `insight` role turns the metrics, the observer and the PR history into hypotheses with numbers. |
| `accept_project` / `accept_issue_type` | — (`ACME` / `Task`) | Accepting a suggestion creates an issue there from its draft's title and description (one without a draft: the title, the report or summary and the raw evidence) (empty: the first of the project's `project_keys`; label `archbot-insight`) or publishes a page under the analysis root (titled "<display name> insight #…"). |

## Knowledge

`archbot/knowledge.py` (details in [ARCHITECTURE.md](ARCHITECTURE.md),
"Knowledge"). `archbot knowledge-sync [--no-confluence] [--no-repos]`
(nightly, the scheduler, before the scan) copies the Confluence spaces
every project lists (a space listed twice once) and regenerates the repo
maps whose default-branch HEAD moved (each by its project's `mapper`), then
re-renders one folder per project, `knowledge_dir/<project>/` (its repos'
maps, its spaces' pages, its `INDEX.md`), and the root `INDEX.md` listing
the projects; it exits 1 when a source reported an error. Every job agent
but the mapper reads its project's folder read-only at `/knowledge` once it
has an `INDEX.md`; the Assistant and the `slack` role read the root (every
project's). The scan runs per project
(`archbot scan` loops over them).

`profile.toml` `[knowledge]`:

| Key | Default (example) | Meaning |
|---|---|---|
| `confluence_spaces` | `[]` (`ENG`, `DOCS`) | Space keys copied read-only; empty = no Confluence copy. A personal space (`~…`) fails the profile load and is refused by type at sync time. |

The schedule is the instance's `instance.toml [schedule]`, read again by the
running scheduler every few minutes (an edit applies without a restart):

| Key | Default (example) | Meaning |
|---|---|---|
| `nightly_at` | `"00:15"` | The nightly routine, HH:MM UTC; `archbot scheduler --at` overrides it. |
| `agents` | `true` | Which nightly agent steps run (`instance.AGENT_STEPS`): `true` all, `false` none, or a list of `draft-rules`, `scan` (the issue scan), `slack-notes`, `oversee` (the night overseer: yesterday's Slack notes and the open suggestions checked against the tracker with the live read-only tools, findings — missing_issue, issue_update, conflict, forgotten — with Jira drafts into the inbox, a high one alerted; then the Assistant's channel memories compacted), `insights` (Mondays), `critical-review` (Mondays: every open finding checked by the deep analyst with the live tools, at most three it calls critical — an outage, data loss, a breach, a money or legal consequence within days, with evidence — each verified by a second fresh run; only the confirmed ones go, once each, to `[slack] critical_channel`, off without it; the findings it calls no longer valid, with the tracker's evidence, are listed in the project's `[slack] channel` — reported, never closed; `archbot critical-review`), `repo-maps` (the knowledge sync's maps; without it the sync runs `--no-repos`). A step not chosen is skipped and logged (`nightly <step>: skipped (schedule agents)`); the steps that run no agent — backup, housekeeping, observe, the gate sweep, the Confluence copy, assistant-render, digest and the Monday retro — always run. |
| `refresh_hours` | `0` (`4`) | The scheduler re-copies the Confluence spaces (`knowledge-sync --no-repos`, incremental, folder re-rendered) every this many hours counted from the nightly run, between nightly runs and never during one; `0` = nightly only. |
| `reminders_at` | `""` | HH:MM UTC: the reminder of approved, unmerged PRs runs daily at this time instead of in the nightly sweep; empty = in the sweep. |

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `knowledge_dir` | `ARCHBOT_KNOWLEDGE_DIR` | `~/.archbot/knowledge` | The rendered folder: `INDEX.md` (the projects) and per project `<project>/` (`INDEX.md`, `repos/`, `confluence/`). Must not be inside a worktree; in production under the data dir (same path in and out of the containers). |

## Assistant

`archbot/assistant.py` (details in [ARCHITECTURE.md](ARCHITECTURE.md),
"Assistant"): one read-only agent over the whole system, from the
dashboard (`/api/assistant`), the CLI (`archbot ask "…"`, `archbot
assistant chat|threads`) and Slack (mentions, DMs). It answers and may
propose approve / changes / stop / say on a job; only a person's confirm
runs one. Its runs work in the instance's file set: the instance's
`guidance.md`, and `[agents.assistant]` in its `agents.toml` sets the
model and effort. On the `claude` runtime a question may pick Fable, Opus or
Sonnet instead (the dashboard's composer, `--model` in the CLI; the thread
shows the latest pick; Slack always gets the role's), and the effort stays
the role's. The `openai` runtime offers no pick: the role's model answers,
else `openai_model` (a pick is refused by the server, whose runtime
decides, not the CLI machine's settings). The brakes (pause, daily token ceiling, no
account) hold it like every agent; one question per thread at a time.

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `assistant_dir` | `ARCHBOT_ASSISTANT_DIR` | `~/.archbot/assistant` | The Assistant's private folder: `FACTORY.md`, `jobs/<job>.md`, `slack/<channel>/<day>.md` (DMs and ignored channels left out; each job masked by its project's `[privacy]`, Slack by the instance's `[slack].mask`). Rendered incrementally before every Assistant run and by `archbot assistant-render` (nightly, after `slack-notes`); the cursor is the `assistant.render` setting (delete it to render everything again). Mounted read-only at `/factory` into the Assistant's sandbox only. Must be outside `knowledge_dir` (the job agents read that; a render refuses otherwise); in production under the data dir. |

Per-thread state: an empty work dir `<workspaces_root>/_assistant/<thread>`
(the stable cwd a host-backend `--resume` needs) and, container backend, an
agent home `<agent_home_root>/assistant-<thread>` (the session survives
restarts; a home without the session's transcript starts a fresh one).

## Night observer and retro

`archbot observe` (nightly, by the scheduler) classifies the window's failed/blocked
outcomes, unfixed CI and unresolved high-severity review findings into
failure classes; a class seen twice becomes a proposed **learning** (once
per class per week, job ids as evidence; never the catch-all class `other`). Error-tracker / support events
(`sentry.*`, `support.*`, when something records them) become **work
candidates** (one per fingerprint per week, at most the instance's
`max_auto_issues_per_day`; never from the factory's own events). It writes `reports_dir/observer-YYYYMMDD.md` and an
`archbot.observer` heartbeat; `GET /api/factory/health` reports
`observer_stale` after `observer_stale_hours`. `archbot retro` (weekly)
adds the metrics table, the learnings, the open candidates and the rules
flagged for retirement still waiting for a person (the open `rule_retire`
suggestions, below).
`archbot draft-rules [--learning N]` (nightly, right after observe) has the
`insight` role (read-only, low effort, at most five per run; the brakes
apply) turn each proposed learning without a draft into a short rule (at
most 2 000 characters) and its target file `rules/<name>.md` (new or
existing), stored on the learning.
A human applies it — `POST /api/factory/learnings/{id}/apply` (optionally
with an edited `rule_path` / `rule_text`, `roles`) or `archbot
apply-learning <id>` — and it goes through the **regression replay**
first (`replay.py`): failed jobs the observer kept (those that reached
implementation: their masked issue and parent, repo, base commit, failure
class) are replayed against the candidate revision in dry-run — the newest
`class_sample` of the learning's class and `other_sample` others — each
through the real engine on a scratch database, clone and worktrees under
`<workspaces_root>/_replay/` (removed afterwards), nothing pushed, nothing
written to the tracker. The rule is applied only when no job that passed
under the active harness fails now and at least one job of its class that
failed passes now (pass = the change reached finalize and the criteria
verdict is not `fail`); then it is appended with a `prevents: <failure
class>` line as a new harness revision authored `learning:<id>` and the
learning becomes `merged`. A refused replay applies nothing; the learning
shows the result. Every replayed job is a full agent run (plan, implement,
fix turns, review): `GET /api/factory/learnings/{id}/replay`, the dashboard
and the CLI show the expected jobs and agent runs before applying, the
`archbot.replay` event records what it took (runs, tokens, cost — the
replay's runs are in the scratch database; each finished job's tokens are
also recorded live and count against the daily token ceiling, never as a
job's run, a PR's cost or an outcome),
and replays never run on a schedule. The pause switch / token ceiling stop
a replay from starting. `force` (`--force`, `{"force": true}`) applies
without the replay, said in the revision's reason.

**Rule retirement** (`learned_rules.retire_rules`; Mondays in `archbot
insights`, per project, before the hypotheses; code only — no agent, no
policy switch, no brake). Rules are not grown per failure and kept
forever: every rule of the project's active revision — each `prevents:
<class>` line of a `rules/` file; a file without one is one rule of no
class — is measured against what is already recorded
(`learned_rules.rule_telemetry`): the revision since which it has been there
(from the project's revision history), the roles working in a checkout
that load it (`agents.toml` `rules` lists; no list = every rule) and, in
the days since that revision and as many days before it, the project's
finished jobs (their outcomes) and how many of them show its class — the
outcome's class as the observer and the replay classify it,
`criteria_not_met`, or `review_<lens>_high` for an unresolved high review
finding (`ci_red_unfixed` is not counted per job). A rule is flagged when
**no role loads it**, or when it has been active at least 30 days
(`RULE_MIN_DAYS`) with at least 20 finished jobs (`RULE_MIN_JOBS`) in each
window, its class was seen in either window and its **rate per job is not
lower since**; thinner data is never judged (a learning is drafted after a spike,
so a drop is expected anyway — the flag is for the rules that show none).
Each flag becomes a suggestion of kind `rule_retire` (source `insight`;
severity low for an unloaded rule, medium otherwise) with the numbers in
its text and evidence, once per rule and the revision that added it (a
dismissed flag is not raised again for that revision for a year). Nothing
is removed automatically: a person removes the rule — its paragraph or the
file — as a new harness revision (Agents → Files in the dashboard,
`archbot harness edit`), or dismisses the flag.

The instance's `instance.toml [replay]` (read on every use):

| Key | Default | Meaning |
|---|---|---|
| `per_class` | `10` | Replay set: the newest failed jobs kept per failure class (`0` = no replay set). |
| `max_jobs` | `50` | Replay set: at most this many jobs in all (newest kept). |
| `class_sample` | `5` | An apply replays the newest jobs of the learning's class (the ones that still fail first). |
| `other_sample` | `3` | … and this many others of the project at random (jobs a replay saw pass first: the regression guards). |

The `scheduler` container (`archbot scheduler`; the time is the instance's
`[schedule] nightly_at`, UTC, default `00:15`, `--at HH:MM` overrides it)
runs backup, housekeeping, observe, draft-rules, sweep, knowledge-sync, scan,
slack-notes, oversee, assistant-render and digest every night (never a replay) and, on Mondays, retro, insights and critical-review — each as its own `archbot`
subprocess, so one failing step never stops the others; the agent steps
`[schedule] agents` leaves out are skipped (plus the Confluence
refresh, see `refresh_hours`). `archbot scheduler --once` runs the routine
now and exits.

**Housekeeping** (`archbot housekeeping [--dry-run]`, `housekeeping.py`,
right after the backup) keeps a long-running installation from growing
without bound. It removes:

- what a **finished** job left: its kept worktree (through `git worktree
  remove` in its pool clone, then a prune — never a bare delete), the
  worktree's package cache (`<worktree>.cache`), its held-back tests
  (`<workspaces_root>/_hidden-tests/<job>`), its screenshots
  (`<workspaces_root>/_shots/<job>`) and its agent homes
  (`<agent_home_root>/<job>` and the roles' own `<job>.tester`, `.reviewer`, `.shots`). Finished = phase `done`
  or `error`, not updated for `housekeeping_keep_days`, and — when it has a
  PR — the event store recorded that PR closed (merged or not, not reopened
  since) at least as long ago. A PR without a recorded close counts as open, unless GitHub says
  it is merged / closed (as long ago): that missed close is then recorded as a
  `github.pull_request.closed` event first. GitHub unreachable or silent
  keeps the job, and the output names it; every job of an issue waits until all of them are finished (an
  approval at a sibling's gate retries the errored ones);
- `_replay/*` scratch dirs older than a day (a crashed replay run; they
  normally go in their `finally`);
- `verify.base:<repo>:<sha>:<paths digest>` settings last written `housekeeping_keep_days`
  ago (the row's `updated_at`) whose sha is no unfinished job's base — the
  next job on that base just runs the baseline again;
- orphans under `<workspaces_root>/<registered repo key>/` that no job
  references, unchanged for `housekeeping_keep_days`: `<branch prefix>*`
  worktrees and `snapshot-*` checkouts (through git, as above) and `*.cache`
  dirs. Nothing else.

It never touches a job at the gate, queued or running, a job with an open
PR, the pool clones (nor anything inside or around one), a worktree whose
clone is missing, or any other directory. Each run logs one summary
(directories per kind, bytes freed, settings removed) and records one
`archbot.housekeeping` event; `--dry-run` lists what would go and removes
nothing. A cleaned job's agent session cannot be resumed any more (its
transcript is gone): ask mode refuses, a later reply or revision on its
issue reports the error.

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `housekeeping_keep_days` | `ARCHBOT_HOUSEKEEPING_KEEP_DAYS` | `14` | `archbot housekeeping`: how long a finished job (and its PR's close), an orphan and a baseline verify result are kept (≥ 1). |
| `reports_dir` | `ARCHBOT_REPORTS_DIR` | `~/.archbot/reports` | Observer / retro reports. |
| `observer_stale_hours` | `ARCHBOT_OBSERVER_STALE_HOURS` | `26` | Health flags a missing nightly summary after this. |

## Orchestrator / server

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `db_path` | `ARCHBOT_DB_PATH` | `~/.archbot/archbot.db` | The one SQLite database (WAL): `jobs` (the Job JSON plus query columns issue_id, repo, phase, tier, pr_url, created_at, updated_at, project), `review_queue`, `settings` (key → JSON: `paused`, `poll.jira`, `poll.github.<owner/name>`, `slack.backfill`, `assistant.render`, `limit:<scope>:<key>`, `account:<label>:cooling` / `:limits`, `verify.base:<repo>:<sha>:<paths digest>`), `repos` (the target-repo registry), `harness_revisions` (every file set's revisions) and the event store's tables (`events`, `deliveries`, `runs`, `scratch_spend`, `messages`, `assistant_threads`, `job_outcomes`, `work_candidates`, `learnings`, `replay_set`, `suggestions`, `slack_threads`, `slack_messages`, `slack_directory`, `slack_notes`, `knowledge`). |
| `repo_clones_root` | `ARCHBOT_REPO_CLONES_ROOT` | `~/.archbot/projects` | The ONLY dir the API (`api/repos.py`) may clone into/delete from. |
| `host` / `port` | `ARCHBOT_HOST` / `ARCHBOT_PORT` | `127.0.0.1` / `8787` | Loopback by default. In the compose deployment `ARCHBOT_BIND` in the compose file sets the host (loopback, or a private address reached over an internal network or a VPN — then `api_token` is required). `archbot serve --host/--port` override them. |
| `api_token` | `ARCHBOT_API_TOKEN` (secret) | *(unset)* | Guards every `/api` call, the SSE stream included: `Authorization: Bearer <token>` (the CLI) or the dashboard's session cookie `archbot_session` (`POST /api/login {token}`; kept 90 days, `api.auth.SESSION_DAYS`; HttpOnly, SameSite=Strict, Path=/, `Secure` when served over https; holds a random session id the server keeps hashed in the settings table — `api.sessions` —, never the token: a session ends at its expiry or its sign-out, a copied cookie with it, and a rotation of the token ends them all). `POST /api/logout` ends this browser's session, `GET /api/session` answers 200 / 401. Constant-time comparison; never logged; a failed sign-in is logged with its client address. Requests from the sandbox network are refused on `/api` whatever the sign-in (an IPv4-mapped address as its IPv4 one, link-local ones always; while the network cannot be read, Docker's default pools, logged as an error, retried every minute). Unset: `/api` is served only on a loopback `host` (local development) and refused with 403 on any other bind. `/health` and the HMAC webhooks are not affected. Generate with e.g. `openssl rand -hex 32`. |
| `api_open` | `ARCHBOT_API_OPEN` | `false` | `/api` (and so the dashboard) with no sign-in on any bind, `api_token` ignored: whoever reaches the port controls the bot (approvals, harness, repos). An explicit choice for a trusted network; `archbot doctor` flags it. |
| `max_concurrent_jobs` | `ARCHBOT_MAX_CONCURRENT_JOBS` | `2` (compose file: `3`) | Queue workers. `1` effectively disables mid-run steering (no free worker to run it). |
| `max_queue_size` | `ARCHBOT_MAX_QUEUE_SIZE` | `1000` | Bound of the work queue the workers read. |
| `max_webhook_body_bytes` | `ARCHBOT_MAX_WEBHOOK_BODY_BYTES` | `1000000` | Oversized webhook rejection. |
| `ui_dir` | `ARCHBOT_UI_DIR` | *(unset)* | Built dashboard (`ui/out`) served at `/` (the service image sets it). |
| `ui_origins` | `ARCHBOT_UI_ORIGINS` | `http://localhost:3000` | CORS for dev. |

**CLI client.** `archbot status | jobs | job | approve | changes | stop | say |
prs | attach | ask | assistant | harness | project` talk HTTP to a running instance
(`client.py`); read commands take `--json`, an HTTP error exits 1 with a
one-line message (usage: [DEPLOY.md](DEPLOY.md) §11). Client-side
environment only — the server does not read these:

| Env | Default | Meaning |
|---|---|---|
| `ARCHBOT_URL` | `http://127.0.0.1:8787` | The instance (e.g. a host on a private network, `http://<host address>:8787`). |
| `ARCHBOT_API_TOKEN` | *(unset)* | Sent as the bearer token; from the environment only (e.g. `sops exec-env`), never argv, never printed. |
| `ARCHBOT_PROJECT` | *(unset)* | The global `--project`: sent as `?project=` with every call (the lists narrow to the project, the harness and project endpoints use it; `instance` = the installation's file set). Unset: the lists cover every project; the harness and project commands work while there is exactly one. Also the default of `local-run --project` and `pool-sync --project`. |

## Safety

| Setting | Env | Default | Meaning |
|---|---|---|---|
| `dry_run` | `ARCHBOT_DRY_RUN` | `true` | No live Jira/GitHub writes; push skipped too. |
| `allow_human_assignment` | `ARCHBOT_ALLOW_HUMAN_ASSIGNMENT` | `false` | Keep false. Refuses any `transition` whose `fields` would set `assignee`. |
| `recover_on_startup` | `ARCHBOT_RECOVER_ON_STARTUP` | `true` | Heal jobs a crash left mid-flight. |
| `push_in_dry_run` | `ARCHBOT_PUSH_IN_DRY_RUN` | `false` | Simulation harness only — never set against a real remote. |
