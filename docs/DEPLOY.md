# Deploying archbot with Docker Compose

archbot runs as three containers on one Linux host with Docker, described by
`deploy/compose/docker-compose.yml`. **Stay in `dry_run` until the very
end** — flip it off only after a clean, supervised rehearsal.

```
build the three images (§1)
   ─► docker-compose.yml + .env in a directory of their own (§2)
   ─► secrets in the environment of every compose command (§3)
   ─► docker compose up -d ─► GET /health ─► profile import, pool-sync,
      doctor, rehearsal in dry-run (§8)
```

---

## 1. Images

Three images, built from this repository:

```bash
docker build -t archbot:<tag> .
docker build -f deploy/Dockerfile.sandbox -t archbot-sandbox:<tag> .
docker build -t archbot-egress:<tag> deploy/egress
```

- `archbot` — the service and the built dashboard (`Dockerfile`).
- `archbot-sandbox` — the agent / verify sandbox (`deploy/Dockerfile.sandbox`);
  add each target repo's build and test toolchain to it.
- `archbot-egress` — the allow-list proxy (`deploy/egress`).
- The compose file runs all three under one tag (`ARCHBOT_IMAGE_TAG`,
  default `latest`) and the names `ARCHBOT_IMAGE` / `ARCHBOT_SANDBOX_IMAGE` /
  `ARCHBOT_EGRESS_IMAGE` (defaults `archbot`, `archbot-sandbox`,
  `archbot-egress`). Build on the host itself, or push the three to a
  registry (e.g. `registry.example.com/archbot`) and set the names in `.env`.
- Base images from a mirror instead of the public registries:
  `--build-arg REGISTRY=registry.example.com/mirror/` and
  `--build-arg UV_IMAGE=registry.example.com/mirror/astral-sh/uv:0.13.0`.
- The service image installs the Python dependencies exactly as `uv.lock`
  pins them (`--require-hashes`). Update the lock deliberately
  (`uv lock --upgrade`).
- UI changes, Dockerfile changes and sandbox-image changes all travel with
  the images — nothing is built on the host at run time.

CI (`.github/workflows/ci.yml`, GitHub-hosted runners) builds the same three
images on every pull request and push to `main`, runs the test suite inside
the service image and `archbot simulate --factory`, and lints with ruff. It
publishes and deploys nothing: building, hosting and rolling out the images
is yours.

## 2. Containers (`deploy/compose/docker-compose.yml`)

Copy `deploy/compose/docker-compose.yml` and `deploy/compose/.env.example`
(as `.env`) into a directory of their own on the host, e.g. `/opt/archbot/`
(compose names the containers after the directory: `archbot-archbot-1`, …).
The compose file also travels inside the service image
(`/app/deploy/compose/`), so an update can take the file of the tag it runs:
`docker run --rm archbot:<tag> cat /app/deploy/compose/docker-compose.yml > docker-compose.yml`.

`.env` holds the non-secret settings (`.env.example`: image names and tag,
data dir, uid/gid, `DOCKER_GID`, the Jira site, the GitHub org(s), bind
address, port, `ARCHBOT_DRY_RUN`, concurrency, nightly time, git author,
the agent runtime `ARCHBOT_AGENT_RUNTIME` with `ARCHBOT_OPENAI_BASE_URL` /
`ARCHBOT_OPENAI_MODEL`).
The compose file also reads these (its defaults in parentheses):
`ARCHBOT_API_OPEN` (false, §7), `ARCHBOT_BACKUP_COPY` (true, §9),
`ARCHBOT_POLL_SECONDS` (60), `ARCHBOT_SANDBOX_MEMORY` (`3g`),
`ARCHBOT_INSTANCE_DIR` (empty: the packaged default, §5). Any other setting
keeps its default until the compose file passes it (see
[CONFIG.md](CONFIG.md)).

| Container | Role |
|---|---|
| `archbot` | The service: Jira / GitHub polling, webhooks, queue, engine, `/api` and the dashboard. Host network, bound to `ARCHBOT_BIND` (default `127.0.0.1`; set a private address to open the dashboard and the CLI to other machines — `/api` then requires `ARCHBOT_API_TOKEN` or `ARCHBOT_API_OPEN=true`, §7). Starts the agent and verify sandboxes as sibling containers through the Docker socket, as the service user (`ARCHBOT_SANDBOX_USER` = `ARCHBOT_UID:ARCHBOT_GID`), with the data dir mounted at the same path inside and outside. Health check: `GET /health`. |
| `scheduler` | `archbot scheduler` at the instance's `[schedule] nightly_at` (UTC, default `00:15`; `ARCHBOT_NIGHTLY_AT` → `--at` overrides it): backup, housekeeping (what finished jobs left on disk), observe, draft-rules, sweep, knowledge-sync (Confluence copy + repo maps; the mapper runs as a sandbox through the Docker socket like any agent), scan (issues), slack-notes, oversee (the night overseer: the Slack notes and the open suggestions checked against Jira, findings with drafts into the inbox; then the Assistant's channel memories compacted), assistant-render (the Assistant's folder), digest every night; Mondays also retro, insights and critical-review. `[schedule] agents` picks the steps that run an agent: `true` (all), `false` (none) or a list of `draft-rules`, `scan`, `slack-notes`, `oversee`, `insights`, `critical-review`, `repo-maps` (a list without `repo-maps` makes knowledge-sync run `--no-repos`); a skipped step logs `skipped (schedule agents)`. Every `[schedule] refresh_hours` (e.g. 4) between two nightly runs it re-copies the Confluence spaces. The schedule is re-read every 5 minutes, no restart. |
| `sandbox-image` | One-shot, exits at once: listing the sandbox image makes `docker compose pull` / `up -d` fetch it with the others for every new tag; the service starts the sandboxes itself. |
| `egress` | Allow-list proxy (tinyproxy). The sandboxes run on the internal network `archbot-sandbox` and reach only `http://archbot-egress:3128`; the proxy has the outside leg. |

Data (`ARCHBOT_DATA`, default `/var/lib/archbot`; create it owned by
`ARCHBOT_UID` / `ARCHBOT_GID`, default 1000 / 1000): `archbot.db` (the one
database: jobs, settings, repos, event history; the service and the
scheduler share it), `pool/`, `workspaces/` (worktrees, each with its job's
package cache `<worktree>.cache` beside it; `_hidden-tests/` the test
writer's held-back tests, `_shots/` the screenshotter's PNGs, `_replay/`
replay scratch dirs), `cache/` (the shared package cache, written only by
the baseline verify), `agent-home/`, `backups/`, `reports/`, `knowledge/`
(`ARCHBOT_KNOWLEDGE_DIR`: the rendered knowledge folder, written by the
scheduler's `knowledge-sync`, mounted read-only at `/knowledge` into every
agent sandbox — it lives in the data dir, so no extra volume: the same path
inside and outside), `assistant/` (`ARCHBOT_ASSISTANT_DIR`: the Assistant's
private folder — jobs, their conversations, Slack — written by the service
before every Assistant run and by the scheduler's `assistant-render`,
mounted read-only at `/factory` into the Assistant's sandbox only, never
into a job agent's; also in the data dir), `home/`.

`DOCKER_GID` (`getent group docker | cut -d: -f3`) is required: it lets the
service user reach the Docker socket.

## 3. Secrets and variables

Secrets are plain environment variables of the `docker compose` command —
nothing reads a secret file, and none belongs in `.env`. Provide them the
way you keep secrets: exported in the shell, or wrapped in a secrets tool.
A recommended way is a sops-encrypted env file, so no plaintext copy ever
lands on disk: `sops exec-env secrets.env 'docker compose up -d'`. Keys:

```
JIRA_BOT_EMAIL                 the bot's own Atlassian account email        (required)
JIRA_BOT_API_TOKEN             API token for that account (Basic auth)      (required)
CLAUDE_CODE_OAUTH_TOKEN        `claude setup-token` subscription token = account a1
                               (the claude runtime, the default: this or the API key below)
CLAUDE_CODE_OAUTH_TOKEN_2/_3   optional extra Claude accounts a2 / a3 (account pool)
ANTHROPIC_API_KEY[_2/_3]       an Anthropic API key as the account instead of a token
                               (a label with both uses its token; CONFIG.md "Account pool")
OPENAI_API_KEY                 the openai runtime's account a1 (required there, see below)
OPENAI_API_KEY_2/_3            its optional extra accounts a2 / a3
GITHUB_APP_ID                  GitHub App (required)
GITHUB_APP_PRIVATE_KEY         the App's PEM private key (required)
ARCHBOT_API_TOKEN              guards /api, the dashboard and the CLI (§7) — required
                               unless ARCHBOT_BIND is loopback or ARCHBOT_API_OPEN=true
                               (`openssl rand -hex 32`)
JIRA_WEBHOOK_SECRET            Jira admin webhook HMAC — not needed: Jira is polled (§6b)
GITHUB_WEBHOOK_SECRET          GitHub webhook HMAC — not needed: GitHub is polled (§6d)
DEPLOY_WEBHOOK_SECRET          HMAC for /webhook/deploy (§6e)
SLACK_BOT_TOKEN                Slack bot token xoxb-… (§6e, optional)
SLACK_APP_TOKEN                Slack app-level token xapp-…, connections:write (§6e, optional)
```

Compose refuses to start without the four required keys (Jira and the
GitHub App). It does not enforce the agent runtime's credential: `archbot
doctor` reports a missing one, and without it every agent run fails. Jira and GitHub
events are polled, so `JIRA_WEBHOOK_SECRET` / `GITHUB_WEBHOOK_SECRET` stay
empty (their endpoints then answer 503); setting one while that source is
polled logs a startup warning — a reachable webhook would deliver its events
a second time.
The extra tokens and keys are passed to the containers when set; the pool
holds the selected runtime's and switches accounts automatically (see
[CONFIG.md](CONFIG.md) "Account pool"). `SLACK_BOT_TOKEN` / `SLACK_APP_TOKEN` are optional (Slack stays off
unless both are set; alerts also need the profile's `[slack] channel`).
A changed secret reaches the containers with the next `docker compose up -d`.

### Running on an OpenAI-compatible API (experimental)

With `ARCHBOT_AGENT_RUNTIME=openai`, every agent runs `archbot-agent`
instead of the `claude` CLI. It works against any chat-completions API
whose model supports tool calling, hosted or self-hosted. Read its limits
in the [README](../README.md#agent-runtimes) first: it has been tested
against a scripted endpoint only, and it has no context compaction, no
image reading, no cost reporting and no proactive account switching. The
sandbox image already contains the executable:
`deploy/Dockerfile.sandbox` installs `archbot/agent_cli.py` as
`/usr/local/bin/archbot-agent` and runs `archbot-agent --version` while
it builds.

1. In `.env`:

   ```
   ARCHBOT_AGENT_RUNTIME=openai
   ARCHBOT_OPENAI_BASE_URL=https://api.openai.com/v1    # the provider's base URL; /chat/completions is appended
   ARCHBOT_OPENAI_MODEL=<model>                         # a model of that provider with tool calling
   ```

2. Secrets: put `OPENAI_API_KEY` (and `OPENAI_API_KEY_2` / `_3` for more
   accounts) into the environment of the compose commands, like the other
   secrets. Use a dedicated key with a spend limit at the provider: the bot
   reports no cost, and code the agent runs in its container can read the
   key ([SECURITY.md](../SECURITY.md)). An endpoint without authentication still needs
   a non-empty value. The Claude tokens can stay unset, since the pool reads
   only the selected runtime's variables.
3. Egress: add the base URL's host to `deploy/egress/allowlist.txt`. For
   the default URL, uncomment `#^api\.openai\.com$`; for another host, add
   a line of the same form. Then rebuild the egress image, which copies the
   file in (`docker build -t archbot-egress:<tag> deploy/egress`, §1). The
   proxy tunnels https only to ports 443 and 80
   (`deploy/egress/tinyproxy.conf`).
4. Models per role: a role's `model` / `escalate_model` in `agents.toml`
   goes to the provider unchanged. If your profile names Claude models (the
   example uses `sonnet`, `haiku` and `opus`), replace them with the
   provider's names or remove them so that `ARCHBOT_OPENAI_MODEL` applies:
   `archbot harness edit agents.toml --reason …` for the project (with
   several projects, once per project with `--project KEY`), and
   `archbot --project instance harness edit agents.toml --reason …` for the
   Assistant and the Slack role (§11).
5. `docker compose up -d`, then `docker compose exec archbot archbot doctor`.
   Expect these checks: `agent runtime openai`, `openai runtime in the
   sandbox container`, `sandbox image archbot-agent`, `agent model` and
   `OpenAI-compatible accounts`. doctor does not call the provider, so it
   proves neither the allow-list line nor the model's tool calling.
   Rehearse in dry-run (§8) before going live.

Switch runtimes while no job is running, waiting at the approval gate or
holding an open PR. A session that one runtime started cannot be resumed
by the other, so such a job fails at its next phase. Account
cool-downs are kept per runtime and do not carry over. To go back, set
`ARCHBOT_AGENT_RUNTIME=claude` and run `docker compose up -d`.

## 4. GitHub access (GitHub App)

`archbot/github_auth.py` looks up the App's installation for each
repository owner (`GET /orgs/{owner}/installation`, cached), mints a
short-lived installation token per owner (RS256 JWT from `GITHUB_APP_ID` /
`GITHUB_APP_PRIVATE_KEY`) and gives it to host-side git and `gh` through the
environment only — never argv, never an agent or sandbox. Install the App in
**every org that owns a registered repo** (§5) with access to that repo; an owner without an
installation fails with a clear error. Permissions: Metadata read, Contents
read & write, Pull requests read & write, Actions read, Checks read
(Workflows write only if the bot may change `.github/workflows`, which the
implementer's forbidden paths exclude by default). The App needs **no webhook**
(leave "Webhook → Active" unchecked): the poller reads PRs, reviews, check
runs and commits with the same installation tokens. `ARCHBOT_GITHUB_ORG` takes a
comma-separated list for the dashboard's repo discovery. Without an App
configured, git / gh fall back to the host's own credentials (local
development); a push from a worktree reads no system / global git config, so
there it needs an ssh or local remote.

## 5. Target repos, profile, verify commands

Your configuration lives in a profile directory of your own — copy
`examples/acme/` (here `my-profile/`: `instance/` for the installation,
`projects/acme/` for one project) and edit it; see [CONFIG.md](CONFIG.md)
"Instance profile".

Repos live in the database's `repos` table — the source of truth, edited live
on the dashboard (Settings › Repositories) or with `PATCH /api/repos/<key>`
(a new `remote` also repoints the clone's origin). A project's pool is
declared in its profile directory's `pool.toml`
(`examples/acme/projects/acme/pool.toml`: remote, base branch, `related`,
`verify`, `smoke`, `review`); `archbot project import my-profile/projects/acme`
registers the keys the database does not have yet
(`local_path` = `pool/<key>`) — a registered repo is never changed by it
(edit it on the dashboard) — and `archbot pool-sync` clones or fetches every
registered repo, the same commands on every machine. Per repo: `base_branch` (branch-from) and
optional `pr_base` (PR-into, when they differ).

Sub-task → repo mapping is via Jira **components** — one component per repo,
named exactly as the repo's `key`. A sub-task with no components of its own
inherits its parent's; several components on one sub-task (own or inherited)
= multi-repo fan-out (one sub-job, branch and PR per repo).

Optional per-repo agent guidance: the project's harness file `repos/<key>.md`
(edited through `PUT /api/factory/harness/file?project=…`) is copied into each
task worktree as `CLAUDE.md` (git-excluded; can never enter a PR; a repo's own
committed CLAUDE.md wins). The self-review stage reads it too.

**Project profile**: the image ships none. An empty database seeds its
first project from `ARCHBOT_PROFILE_DIR`, which the compose file does not
set, so the first start creates the project `default` from the packaged
neutral profile (`archbot/default_profile`: English approval words, generic
PR template and guidance). `archbot project import my-profile/projects/acme`
(§8) makes your directory that project's new revision; from then on the
database is the source of truth (edit on the dashboard or with `archbot
harness`; importing a changed directory again makes the next revision). The
installation's file set (`instance.toml`, its guidance and the Assistant's
and Slack roles) seeds the same way from `ARCHBOT_INSTANCE_DIR`, else the
packaged `archbot/default_instance`; `archbot project import
my-profile/instance --key instance` replaces it.

### Verify commands (per repo)

Each repo's `verify` list is what the orchestrator runs after the agent
finishes — exit codes decide whether a PR may open. Write them against the
sandbox image's reality:

- Every command runs in a **fresh container**; only the checkout and the
  package cache persist between them. An install in command 1 is gone in
  command 2 — chain install + run in ONE command (`&&`).
- Every command gets the change's paths (relative to the repo root, one per
  line) in `ARCHBOT_CHANGED_FILES`, so it can test only what changed (e.g.
  skip an untouched part, `jest --findRelatedTests`); the variable is unset
  where no change is known — then test everything. The baseline on the base
  commit is cached per repo × sha × set of paths.
- The root filesystem is **read-only** (`sandbox_read_only`); `/tmp` (also
  `HOME`) is a tmpfs of `sandbox_tmp_size` (2g) that shares `sandbox_memory`
  (4g; the compose file sets 3g) with the processes. Write only to the
  checkout and `/tmp`.
- The package cache is the job's own (cold on the job's first install, warm
  for its later commands and fix rounds); only the baseline on the base
  commit writes the shared one. Prefer lockfile installs (`npm ci`,
  `uv sync --frozen`, hashed requirements): the repo's own discipline, not
  rewritten by the bot.
- Debian's python is PEP 668-managed: never bare `pip install`. Use
  `uv venv /tmp/v -p 3.12 && uv pip install --python /tmp/v/bin/python … && /tmp/v/bin/python -m pytest -q`
  (uv-managed interpreters and wheels land in the package cache).
- Check a new or changed list on the host with the real image and flags:
  `docker compose exec archbot python /app/deploy/verify_table.py [KEY …]`
  (rc, seconds and `/tmp` use per command on a fresh base snapshot, cold
  per-job cache; `--shared` = the baseline's shared cache).
- Keep artifacts OUT of the checkout (venvs in `/tmp`; `-p no:cacheprovider` /
  `--no-cache` when the repo doesn't gitignore tool caches) — after verify the
  orchestrator runs `git add -A`, so stray files land in the PR.
- `npm ci` needs a committed lockfile; check `node_modules` (and any build
  output dir) are gitignored before splitting node steps into separate commands.
- The sandbox network is the allow-list (`deploy/egress/allowlist.txt`):
  commands that need another host fail until it is added.
- Never assume external services (DB/Redis) or tools the image lacks
  (e.g. Flutter; the image has `poppler-utils` for PDF tests, and Debian's
  Chromium with `playwright-core` for the screenshotter's `archbot-shot`).
  A repo with nothing runnable simply gets an empty list and skips the stage.

## 6. Register the integrations

### 6a. Jira bot account

Create a separate Atlassian account for the bot (its own license) with access
to the Jira projects your profiles list (and Confluence read/write on the
analysis space, plus View on every other space in the profile's
`[knowledge].confluence_spaces` — `archbot knowledge-sync` reports a space it
cannot read as an error, e.g. `Could not find space with id …`, and keeps
going). Put its email and an API token into the secrets (§3) as
`JIRA_BOT_EMAIL` / `JIRA_BOT_API_TOKEN` — the bot's own `accountId` is
resolved at runtime (`GET /rest/api/3/myself`), never configured
statically. `ARCHBOT_JIRA_BASE_URL` in `.env` is the site, e.g.
`https://example.atlassian.net`.

### 6b. Jira events (polling)

No Jira webhook and no tunnel: the service polls Jira every
`ARCHBOT_POLL_SECONDS` (default 60) for the Jira projects every project's
profile lists in `[tracker] project_keys` (e.g. `["ACME"]`; read on every
tick, so a new or edited project counts at once) with the bot account
from §6a — sub-tasks assigned to the bot (on creation or later) and comments.
An event arrives at most one interval late. The very first start records a
cursor and replays nothing from before it; later restarts pick up everything
that happened while the service was down. `GET /api/factory/health` → `poll`
shows the last successful poll and the last error per source.

Only with public ingress, and then **instead of** Jira polling (an empty
`project_keys` in the profile), a Jira admin webhook can deliver the same
events: Jira → Settings → System → **WebHooks** → `https://<public-host>/webhook`,
events **Issue updated**, **Comment created**, **Issue created**, JQL filter
`project = ACME`, signing secret as `JIRA_WEBHOOK_SECRET` (§3; without it
`/webhook` returns 503; there is no unsigned/dev bypass).

### 6c. Components, assignment, approval

- **Trigger**: assign a **Sub-task** to the bot's own Jira account, on
  creation or by reassigning an existing one — never its parent (the bot only
  ever reads/writes the sub-task it was triggered on). No repo label or OAuth
  app is needed.
- **Gates before planning** (when the project's policy asks for them, as
  `examples/acme` does): the sub-task's parent (or the item itself) must
  link a business analysis (human work) with acceptance criteria and no
  open question; a missing technical analysis is written by the technical
  analyst. See [CONFIG.md](CONFIG.md) "Analysis gates".
- **Approval**: a plain comment containing one of the profile's
  `approval_words` / `approval_prefixes` (the example: `go` / `approve` /
  `approved` / `proceed` / `continue` / `implement` / `lgtm` / `start…`) —
  or a 👍/✅ written in the comment text; or the dashboard's approve button /
  `archbot approve`. No mention, no label, no reaction mechanism. A
  word-only approval counts in a comment of ≤80 chars with no `?` and none
  of the profile's `approval_vetoes` (e.g. `but`, `later`); otherwise it is
  plan feedback.
- **Conversation**: comments on bot-owned sub-tasks are always heard (mid-run
  comments interrupt and steer the agent); elsewhere mention the bot's
  account.
- **Workflow tiers (optional)**: the parent issue **type** `Hotfix` gets the
  hotfix tier (no gate, high effort, urgent tone); a `chore` label on a
  sub-task gets the chore tier (no gate/reviewer, low effort).
  See [CONFIG.md](CONFIG.md) "Workflow tiers".
- **Safety on Jira's side**: the bot never sets `fields.assignee` (code guard +
  `ARCHBOT_ALLOW_HUMAN_ASSIGNMENT=false`). Don't add its account to
  auto-assignment round-robins or SLA rules — assignment IS the trigger.

### 6d. GitHub events (polling)

The mandatory reviewer, the PR shepherd and the metrics need GitHub events.
They are polled — no webhook, no tunnel, nothing to configure on GitHub
beyond the App (§4): every `ARCHBOT_POLL_SECONDS` each registered repo
is listed by latest PR update and compared with a stored snapshot of its open
PRs (PR opened / pushed / ready / draft / closed-merged, new reviews, CI
completion of the head). The first sight of a repo only takes the snapshot.

1. Once: `docker compose exec archbot archbot backfill` imports the last 30
   days of PR history so the metrics have a baseline.
2. Only with public ingress, and then **instead of** polling
   (`ARCHBOT_POLL_SECONDS=0`, which also stops Jira polling): an org / repo
   webhook to `https://<public-host>/webhook/github` (events **Pull
   requests**, **Pull request reviews**, **Check suites**, **Workflow runs**;
   secret as `GITHUB_WEBHOOK_SECRET`, §3, without it 503).

### 6e. Deploy notifications and Slack (optional)

- `POST /webhook/deploy` (HMAC `X-Signature-256` with `DEPLOY_WEBHOOK_SECRET`)
  — the repos' `smoke` commands then verify each successful deploy; see
  [CONFIG.md](CONFIG.md) "Deploy verification".
- Slack (Socket Mode: the bot connects out, no public URL, no route):
  1. api.slack.com/apps → Create New App → From a manifest → paste
     `deploy/slack-app-manifest.yaml` (scopes, bot events, Socket Mode on).
  2. Install it to the workspace → the bot token `xoxb-…`.
  3. Basic Information → App-Level Tokens → one with `connections:write`
     → the app token `xapp-…`.
  4. Both into the secrets (§3) as `SLACK_BOT_TOKEN` / `SLACK_APP_TOKEN`,
     the alert channel's id into the profile's `[slack] channel` and the
     digest's into the instance's `[slack] digest_channel` (both through the
     API, no restart), then `docker compose up -d` for the tokens.
  5. `/invite @archbot` in the alert channel and in every private channel
     it should read; public channels it joins by itself (not while
     `dry_run` is on — joins are only logged then). Channels it must never
     read go into the instance's `[slack] ignore_channels`.
  6. Check: `/api/factory/health` → `slack.connected`; a mention of
     @archbot in a test channel gets the Assistant's answer in its thread
     (a thread of origin `slack` in the dashboard's Assistant page).

  **Every public channel is recorded** (`slack_messages`) and summarised
  nightly; private channels and DMs once the bot is in them. Each channel's
  history is backfilled once, `[slack] backfill_days` (30) back: after a
  connection for every channel not yet done, and at once when the bot is
  invited; one backfill runs at a time and resumes where it stopped. Inform
  the teams before turning it on (the messages hold personal data; check
  what your data-protection law requires), and list the channels that must
  stay out in `ignore_channels` beforehand. The service (host network)
  needs outbound access to `slack.com` and `*.slack.com` (websocket
  `wss-*.slack.com`).

  Alerts are the profile's `[slack] alerts` kinds, posted in its `channel`
  (a work item's alerts share one thread); `account_limit` (an agent account
  at its switch point or its limit, when it is back, whether new work
  waits) goes to every project's channel.

## 7. Exposure

Nothing needs a public route: Jira and GitHub are polled (outbound only),
Slack connects out, `/webhook/deploy` is meant to be called from inside your
network, the other webhook endpoints answer 503 without their secrets, and
`archbot` binds to loopback or the address in `ARCHBOT_BIND`. Keep the
dashboard, `/api` and the CLI on a private network (an internal network or
a VPN you control) and set `ARCHBOT_API_TOKEN` whenever anything but
loopback is bound — never expose the dashboard publicly.

A VPN or a proxy in front of the service may show every user with the same
source address, so the service sees no identity; the API token is the
access control. With `ARCHBOT_API_TOKEN` set, every `/api` call needs it —
the CLI as a bearer header, the dashboard asks for it once and keeps an
HttpOnly session cookie (which the event stream sends too). Without a
token, `/api` answers 403 on any bind but loopback. The session cookie
lasts 90 days; `/health` and the webhooks are not behind the token.
Rotating the token (a new secret, then `docker compose up -d`) signs every
browser out. `ARCHBOT_API_OPEN=true` serves `/api` with no sign-in on any
bind (the token is ignored) — only for a network you fully trust; `archbot
doctor` flags it. Should webhooks ever be exposed, restrict the public
route to `^/webhook` and keep `/api` private.

## 8. First start, rehearsal, go live

On the host, in the compose directory, with the secrets in the environment
(§3):

```bash
docker compose up -d
curl -s localhost:8787/health                        # {"ok":true,...} on the bind address
```

From a checkout of this repository on a workstation, with `ARCHBOT_URL` and
the token set (§11):

```bash
archbot project import my-profile/projects/acme      # the project's files; registers its pool's repos
archbot project import my-profile/instance --key instance   # the installation's files (optional)
```

Back on the host:

```bash
docker compose exec archbot archbot pool-sync        # clone / fetch the registered repos
docker compose exec archbot archbot doctor           # env, Jira, repo access, profile, docker, egress checks
docker compose exec archbot archbot backfill
docker compose exec archbot archbot simulate --factory
```

`docker compose` checks the file's required secrets on every command, so
run `docker compose exec …` with the secrets in the environment too, or use
`docker exec archbot-archbot-1 archbot …` (the container's name follows the
compose directory's), which needs none.

Rehearse in dry-run on a throwaway sub-task (the bot logs what it *would*
do), then set `ARCHBOT_DRY_RUN=false` in `.env`, run `docker compose up -d`
and verify end-to-end under supervision: assign the sub-task to the bot →
plan → approval comment → `arch-bot/ACME-…` branch → draft PR → sub-task In
Review → one-line pointer comment on the parent.

## 9. Routine update, rollback and operations

Update to a new tag, in the compose directory with the secrets in the
environment:

```bash
# ARCHBOT_IMAGE_TAG=<new tag> in .env; the compose file of that tag (§2)
docker compose pull                                  # when the images come from a registry
docker compose up -d
docker compose ps                                    # archbot healthy (GET /health)
```

Roll back the same way: the previous tag in `.env`, then
`docker compose up -d`. Rules that apply to both:

- **Never update while a job is PLANNING/IMPLEMENTING** — recreating the
  container ends its run (the job is marked error, "interrupted by restart";
  the sandbox containers are siblings on the host, so each service kills the
  ones it left — label `archbot.sandbox=serve|scheduler` — when it starts);
  AWAITING_APPROVAL parks safely across restarts. To stop a runaway job:
  `archbot stop <id>` (or the job page). Last resort, kill the sandbox
  containers by image — their names (`archbot-<hex>`, `archbot-verify-<hex>`)
  share the `archbot-` prefix of the compose services, so never by name:
  `docker ps -q --filter ancestor=<sandbox image>:<tag> | xargs -r docker kill`.
- The nightly `backup` copies the whole database (`archbot.db`: jobs,
  settings, repos, event history) into `backups/` as `archbot-<stamp>.db`,
  last 14 kept, then drops raw event payloads and deletes conversation
  messages older than `ARCHBOT_EVENTS_RETENTION_DAYS` (180).
  `ARCHBOT_BACKUP_COPY=false` (compose passes it through) makes it prune
  only, with no copy on the host. Before an update that changes the schema,
  run `archbot backup` once more by hand.
- The nightly `housekeeping` (right after the backup) removes the kept
  worktrees, their `.cache`, held-back tests, screenshots and agent homes of jobs
  finished for `ARCHBOT_HOUSEKEEPING_KEEP_DAYS` (default 14; with a PR only
  once its recorded close is as old — a PR without one is asked of GitHub
  first — never while it is open, at the gate or
  running), crashed `_replay/*` scratch dirs, orphaned
  `arch-bot__*` / `snapshot-*` worktrees and `*.cache` dirs under
  `workspaces/<repo>/`, and stale `verify.base:*` settings; the pool clones
  are never touched (CONFIG.md "Night observer and retro", Housekeeping). Its summary is in
  `docker compose logs scheduler` and the `archbot.housekeeping` event. To
  see what it would remove:
  `docker compose exec archbot archbot housekeeping --dry-run`.
- The service loads the repo registry **at startup**; the dashboard's
  Settings › Repositories and a project import (both through the API) write
  the database and reload it live.
- Pause the factory from the dashboard (Overview screen) or
  `POST /api/factory/pause` to stop new work before maintenance; running jobs
  finish.

## 10. Running locally (development)

`archbot simulate --factory` runs the whole factory offline in seconds —
gate 0 on a sub-task without a business analysis (with a question to the parent's reporter), the technical analyst,
a plan question and its answer, approval, implementer, verify, review with
criteria verdicts, draft PR, the mandatory review of a human PR, a red-CI
fix, the merge proposal, a question to the Assistant, the night observer and
the metrics — with real git and the real engine, and prints the
event trail. CI runs it on every build.

One synthetic sub-task can also run through the real engine against a real
repository, with no tracker and no live writes (state under `~/.archbot/`,
the default paths):

```bash
docker build -f deploy/Dockerfile.sandbox -t archbot-sandbox:latest .
deploy/egress/up.sh                                  # the allow-list network and proxy
export ARCHBOT_PROFILE_DIR="$PWD/my-profile/projects/acme" ARCHBOT_INSTANCE_DIR="$PWD/my-profile/instance"
export ARCHBOT_VERIFY_IN_CONTAINER=true ARCHBOT_AGENT_CONTAINER_NETWORK=archbot-sandbox \
       ARCHBOT_SANDBOX_EGRESS_PROXY=http://archbot-egress:3128
uv run archbot serve                                 # in a second terminal, same environment
uv run archbot project import my-profile/projects/acme   # registers the pool's repos
uv run archbot pool-sync                             # clone / fetch them
uv run archbot local-run storefront "Task title" "Task description"
```

- A fresh database has no repos: the import (through the running server)
  registers the profile directory's `pool.toml`, then `pool-sync` clones
  them. Its remotes must be repositories you can read.
- This keeps claude on the host (its own login) and runs verify commands in
  the sandbox image (`ARCHBOT_VERIFY_IN_CONTAINER=true`); `local-run` forces
  dry_run on, so nothing is pushed and no tracker write happens.
- Write phases need container mode (`ARCHBOT_RUN_AGENT_IN_CONTAINER=true`)
  and a pool credential (`CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY`);
  without them `local-run` stops at the first write phase. On the `openai`
  runtime every phase needs container mode and `OPENAI_API_KEY` (no host
  login exists for it), plus the egress allow-list line for its host.
- `local-run` drives one synthetic sub-task through the real engine (plan →
  implement → verify in Docker → review → policy gate) with a recording
  tracker and prints the transcript, the diff and the event-store trail.
- `deploy/run.sh <cmd>` runs `.venv/bin/python -m archbot.cli <cmd>` under
  `sops exec-env "$ARCHBOT_SECRETS_FILE"` (required: a sops-encrypted env
  file; one word, no arguments: `serve`, `doctor`, `backfill`, …).

## 11. The CLI from a workstation

The same `archbot` command (from a checkout: `uv run archbot`, or
`.venv/bin/archbot` after `uv sync`) drives a running instance over
HTTP: `status`, `jobs [--filter active|queued|waiting|finished|all] [--repo
X]`, `job <id|issue key>`, `approve <id>`, `changes <id> "text"`, `stop <id>`,
`say <id> "text"`, `prs [--state open|merged|closed|all]`; read commands take
`--json`. The URL is not secret; the token (not needed with
`ARCHBOT_API_OPEN=true`) comes from the environment only — never argv,
never echoed. With a sops-encrypted file holding `ARCHBOT_API_TOKEN`:

```bash
export ARCHBOT_URL=http://192.0.2.20:8787           # the instance, on its private address
sops exec-env archbot-cli.env 'archbot status'
sops exec-env archbot-cli.env 'archbot jobs --filter waiting'
sops exec-env archbot-cli.env 'archbot changes ACME-123 "keep the migration separate"'
```

An issue key resolves to its job (a multi-repo sub-task lists its job ids
instead). Actions take the same engine paths as the dashboard's buttons and
are recorded with the actor `cli`. Exit code 1 with a one-line error on any
failure: 401 → the token is missing or rejected; "cannot reach" → check
`ARCHBOT_URL` and that the private network is reachable.

Conversations and the harness (same environment):

```bash
archbot attach ACME-123              # the conversation so far, then live; type to talk
archbot attach ACME-123 --no-input   # follow only (also fine with stdout piped)
archbot ask --job ACME-123 "why a new table and not a column?"
archbot ask "what is waiting for approval, and why did ACME-120 fail?"   # the Assistant
archbot ask --model opus "…"         # the Assistant on fable | opus | sonnet (claude runtime; default: its role's)
archbot assistant chat [--thread ID] [--model M] # the Assistant, one question per line, one thread
archbot assistant threads [--json]   # its threads (web, cli, slack), newest first
archbot harness ls [--rev N]         # the project's files of a revision (config files + harness)
archbot harness show rules/tests.md [--rev N]
archbot harness edit rules/tests.md --reason "run the linter too"   # $EDITOR
archbot harness history [--limit 20]
archbot harness diff 7 [9]           # rev 7 → rev 9 (default: the active one)
archbot harness rollback 7 --reason "the new rule misfired"
archbot project ls                   # the projects: key, name, active revision
archbot project create acme --name "Acme"        # a new project from the default profile (rev 1)
archbot project export /tmp/acme [--key K] [--rev N]       # a revision as a profile directory (+ pool.toml)
archbot project import my-profile/projects/acme [--key K] [--reason …] # a profile directory as the new revision
```

Every client command takes the global `--project KEY` (or
`ARCHBOT_PROJECT`); without it the instance's only project is meant
(`project import` / `export` also take `--key`).

- `attach` prints the job's conversation (time, phase, who, then the text —
  tool calls one line each, tool results cut to three lines, thinking
  dimmed) and follows it on the event stream; after a dropped connection it
  catches up what it missed. A typed line goes to the agent: a live run is
  steered with it, any other job is asked (read-only, the answer appears in
  the stream). Ctrl-C or Ctrl-D (end of input) exits with 0 — so with
  piped input it sends the lines and exits; use `--no-input` to only follow.
- `ask --job <id|key> "…"` waits for the answer and prints it (exit 0); no
  answer (e.g. the branch was never pushed) → the reason on stderr, exit 1;
  Ctrl-C → exit 130 (the answer still lands in the conversation). A running
  job gets the question as a message to its live run instead (the reply
  follows in `attach`).
- `ask "…"` without `--job` asks the Assistant (a new thread; the one
  question form — `archbot assistant ask` does not exist, so a plain
  question never needs a job id): its steps dimmed on stderr, the answer on
  stdout, then each action it proposes (approve, request changes, stop,
  say). On a terminal each one asks `confirm? [y/N]` — `y` runs it through
  the same job control as `archbot approve` / `changes` / `stop` / `say`
  (recorded as `cli (proposed by the Assistant)`), anything else leaves it
  pending; with piped stdin they stay pending for the dashboard. No answer
  (brakes on, the run failed) → the reason on stderr, exit 1. The thread id
  is printed: `archbot assistant chat --thread ID` goes on in it (the past
  questions and answers first; 409 while it still answers a question, e.g.
  one asked from the dashboard). Ctrl-D exits the chat.
- Asking a finished job works: its pushed branch is checked out again
  (detached, read-only) for the answer and removed afterwards.
- `harness edit` opens `$EDITOR` (default `vi`) on a temp copy; a saved
  change becomes a new revision authored `cli` (the reason from `--reason`,
  else asked for). An invalid harness (400) is shown and the editor can be
  re-opened on your copy; if someone else changed the file meanwhile the
  save is refused (409, naming the revision) and your copy is kept; a copy
  that is not saved is kept and its path printed. Read commands (`ls`, `show`, `history`, `diff`) take `--json`.

## Runbook

| Symptom | Check |
|---|---|
| Webhook 503 | The endpoint's secret (`JIRA_WEBHOOK_SECRET` / `GITHUB_WEBHOOK_SECRET` / `DEPLOY_WEBHOOK_SECRET`) is not set in the running environment (fail-closed by design). |
| Webhook 401 | Bad/missing signature (`X-Hub-Signature` for Jira), or a stale payload `timestamp` (clock skew >60s). |
| Nothing happens after assigning | Wait one poll interval (`ARCHBOT_POLL_SECONDS`). Is the bot assigned to the **sub-task** itself (not its parent)? Is its issue type actually `Sub-task`? Is the issue's project in the profile's `[tracker] project_keys`, and does `doctor` report access to it? Does `GET /api/factory/health` → `poll.jira` show a recent `last_ok` (else its `last_error`)? |
| No PR reviews / shepherd / CI events | `GET /api/factory/health` → `poll.github`: `last_error` names the repo that fails (typically the GitHub App not installed on its owner, or not given that repo). No reviews of human PRs only: the repo's review switch is off (Repos screen, `review`). |
| "Not starting: …" comment | Gate 0: no business analysis, no acceptance criteria, or an open question — the comment lists the problems and mentions the parent's reporter. Fix them and comment on the sub-task; the next human comment re-checks. |
| "⏳ Queued (position n) — …" comment | Not an error: the factory is paused, the daily token ceiling is reached, no account is available, or an agent-PR cap is full. The job starts by itself when it clears; see Jobs › Queued and Settings › Limits (`GET /api/queue`, `/api/limits`). |
| Everything queued, "all Claude accounts are at their limit" | Every account is cooling down or over its utilization switch point (the Slack `account_limit` alert says until when) — Settings › Accounts / `GET /api/accounts`: each window's utilization is the whole subscription's, `own_tokens` the bot's share. Add `CLAUDE_CODE_OAUTH_TOKEN_2/_3` or wait for the reset. |
| Everything queued, "all OpenAI-compatible accounts are at their limit" | The `openai` runtime: every key got a 429 beyond a short per-minute limit (a `Retry-After` of up to 60 s is waited out in place) and rests until its `Retry-After`, else `cooldown_minutes`. There is no utilization to watch, and the `claude` runtime's cool-downs do not count here; add `OPENAI_API_KEY_2/_3` or wait. |
| Pending PR cap seems stuck at the limit | PRs whose close the bot never saw (closed before GitHub was polled) still count as open: run `archbot backfill` once; the nightly housekeeping also asks GitHub about old jobs' PRs with no recorded close. |
| Bot comment: it could not determine which repo to work in (`I could not determine which repo to work in`) | Add a Jira component (named like a registered repo key) to the sub-task or its parent, then reply with an approval word, e.g. "I added the repo, start". |
| Approval not working | The approval comment must be plain text containing a recognized word (or 👍/✅) — no mention/label/reaction needed; check it's ≤80 chars, has no `?` and none of the profile's `approval_vetoes` if it's a word-only approval (otherwise it is plan feedback). |
| Job parked "high-risk change awaiting approval" | The finished diff is in a `require_approval` risk class — by its paths or a `[[risk.high_content]]` rule on its added lines (the job records its risk reasons) — without a human-approved plan: approve to open the PR (the change is re-checked first). |
| Push refused / protected branch | By design — check the repo's `base_branch`/`pr_base` in Settings › Repositories. |
| Steering doesn't trigger | `ARCHBOT_MAX_CONCURRENT_JOBS` must be ≥2 (a free worker delivers the interrupt). |
| Claude auth error | Refresh `CLAUDE_CODE_OAUTH_TOKEN` (`claude setup-token`) in your secrets and run `docker compose up -d`. |
| `openai`: every run fails "the openai runtime requires run_agent_in_container=true" | The runtime never runs on the host: set `ARCHBOT_RUN_AGENT_IN_CONTAINER=true` (the compose file does). |
| `openai`: every run fails "no model for this run" | Set `ARCHBOT_OPENAI_MODEL`, or the role's `model` in `agents.toml`. |
| `openai`: "API Error: connection failed: …" | The base URL's host is not reachable from the sandbox: add it to `deploy/egress/allowlist.txt` and rebuild the egress image (§3), and check `ARCHBOT_OPENAI_BASE_URL`. |
| `openai`: "API Error: 401 …" | The provider refused the key: replace `OPENAI_API_KEY` in your secrets, then `docker compose up -d`. |
| `openai`: "API Error: the model does not support tool calls; …" | Choose a model with function calling (`ARCHBOT_OPENAI_MODEL`, the roles' `model`). |
| `openai`: "API Error: the conversation is longer than the model's context window" | No context compaction: a model with a larger window, or a smaller sub-task. |
| Write phase fails immediately ("write phase requires run_agent_in_container") | Container mode is off (`ARCHBOT_RUN_AGENT_IN_CONTAINER`) — write phases never run on the host. |
| `/api` or dashboard 403 | Non-loopback bind (`ARCHBOT_BIND`) without `ARCHBOT_API_TOKEN` in the running environment. |
| `/api` 401, dashboard asks for the token, CLI "401 unauthorized" | Expected with a token set: sign in once per browser; run the CLI with `ARCHBOT_API_TOKEN` in its environment (§11). After a token rotation every browser signs in again. |
| Agent can't run repo tests / downloads fail | A job's first install is slow (its own cache starts cold; only the baseline writes the shared one); a host outside `deploy/egress/allowlist.txt` is refused by the proxy. |
| Job ends or parks with `stuck: …` | The run's stuck detector saw the same failing tool call three times, or the role's `max_tokens` was hit; see the conversation, then retry or reword the sub-task. |
| Job parked with an agent `<blocked>` reason | The task, criteria or tests contradict each other: the reason is posted once and is the job's open question; answer it or fix the sub-task, then comment. No PR was opened. |
| Verify never runs | That repo's `verify` list is empty (Settings › Repositories). |
| Verify always fails on a repo | Run its commands with `deploy/verify_table.py <KEY>` first — the usual causes are a missing lockfile, a lint config the repo doesn't actually have, or a pre-existing broken test. Empty the list to unblock. |
| "Read-only file system" or "No space left on device" in verify / agent output | The read-only root: write to the checkout or `/tmp` only, or raise `ARCHBOT_SANDBOX_TMP_SIZE` (it shares `ARCHBOT_SANDBOX_MEMORY`). Last resort, documented opt-out: `ARCHBOT_SANDBOX_READ_ONLY=false`. |
| PR says "Verify: failing before this change" | That verify command fails on the base commit too (baseline, cached per repo × sha × changed paths): it was not fed to a fix turn, and new failures inside the same command are not visible either. Fix the repo's tests, or narrow that repo's verify command. |
| Job failed with "verification timed out" | A verify command ran past `verify_cmd_timeout_seconds` (after its flake retry) — treated as infrastructure, no fix turn. Check the image, the dependency cache and the egress allow-list, raise the timeout if the suite is just slow, then retry the job. |
| Jira transition failed (`status transition failed`) | The named transition ("Start"/"Review") isn't reachable from the sub-task's current status, or a screen validator rejected it — check the sub-task's workflow. A workflow whose "Review" transition requires an original estimate (set by a human; the bot never sets it) and time spent > 0 works: the bot logs its summed run time just before the transition. Status sync is best-effort; the PR still opens. |
| Observer flagged stale in health | The nightly `scheduler` container is down or its `observe` step failed — check `docker compose logs scheduler`. |
| Hitting subscription cap | Non-interactive Max credit pool exhausted; falls back to API rates. Scope `max_concurrent_jobs`/effort. |

## Cost note

Accounts that hold an API key (`ANTHROPIC_API_KEY[_2/_3]`) bill at API rates
instead. On the `openai` runtime the provider bills at its own prices and
the bot records tokens but no cost: watch the provider's usage, and keep
the token ceilings set. Replay runs count toward the daily token ceiling. Subscription **non-interactive** usage draws from a monthly credit pool (~$100
Max 5x, ~$200 Max 20x). A busy bot can exhaust it; after that requests fall to
API rates (if funded) or are rejected. Multi-repo fan-out multiplies runs per
issue — scope `max_concurrent_jobs` and effort accordingly. The dashboard's
Reports › Usage & cost shows usage by task, routine, model, account, repo
and phase; Settings › Accounts the Claude subscription's utilization per
window next to the bot's own tokens in it.
