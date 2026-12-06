# archbot

[![ci](https://github.com/AlpYazici/archbot/actions/workflows/ci.yml/badge.svg)](https://github.com/AlpYazici/archbot/actions/workflows/ci.yml)

**A self-hosted coding agent that works from your Jira board.**

Assign a sub-task to the bot's account, the way you would hand it to a
developer. It writes a plan, waits for your approval, makes the change in an
isolated sandbox, checks its own work and opens a draft pull request. People
review and merge. The bot never does.

```mermaid
flowchart TD
    assign(["You assign a Jira sub-task to the bot"]):::person
    gate{"Analysis complete?"}:::code
    missing["Comment on the issue:<br/>what is missing"]:::code
    plan["Plan<br/>read-only agent, posted as a Jira comment"]:::agent
    approve{{"You approve the plan"}}:::person
    implement["Implement<br/>agent in a sandbox container"]:::agent
    verify{"Verify<br/>the repository's own<br/>lint, type-check and tests"}:::code
    failed["No pull request<br/>the failure is reported on the issue"]:::code
    review["Review<br/>second agent, fresh read-only session"]:::agent
    pr["Draft pull request<br/>on an arch-bot/ branch"]:::code
    follow["Follow-up<br/>failing CI fixed, review comments<br/>turned into revisions"]:::agent
    merge(["People review and merge"]):::person

    assign --> gate
    gate -- "no" --> missing
    gate -- "yes" --> plan --> approve --> implement --> verify
    verify -- "fails: fix turn" --> implement
    verify -- "still failing after the last attempt" --> failed
    verify -- "passes" --> review
    review -- "defect found: fix turn" --> implement
    review -- "open findings go on the PR" --> pr --> follow --> merge

    classDef person fill:#fff3bf,stroke:#e67700,color:#000
    classDef agent fill:#d0ebff,stroke:#1971c2,color:#000
    classDef code fill:#e9ecef,stroke:#495057,color:#000
```

Yellow: a person decides. Blue: an agent works, inside a sandbox container.
Grey: plain code decides or acts, with no model involved.

It runs on your own server with Docker Compose and on your own model
account: a Claude subscription, an Anthropic API key, or (experimental) any
OpenAI-compatible API.

## Three rules it is built on

1. **People decide twice.** By default a person approves the plan before any
   code is written, and it is always a person who merges the pull request.
   The bot has no merge code.
2. **Code decides whether the work passed.** The bot runs the repository's
   own lint, type-check and test commands and reads their exit codes. The
   agent is never asked whether its work passed. The review is done by a
   second agent in a fresh, read-only session that has not seen the first
   one's reasoning.
3. **The agent is boxed in.** It works in a container with all capabilities
   dropped, a read-only root, resource limits and an egress allow-list. It
   gets the task's worktree and exactly one model credential: no Jira token,
   no GitHub token.

## Try it in a minute

No Jira and no tokens: the simulation runs offline. You need `git` and
[`uv`](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/AlpYazici/archbot.git && cd archbot
uv sync --extra dev
uv run archbot simulate --factory
```

The simulation plays a whole job against a throwaway git repository with a
scripted agent: a task refused for a missing analysis, a plan with a
question, approval, implementation, a draft PR, a failing CI run fixed and a
merge proposed to a person.

## How a task flows

1. **Assign.** You assign a Jira sub-task to the bot's account. Its Jira
   components pick the repository. Several components become one job per
   repository behind a single approval.
2. **Analysis check.** The parent issue must carry a business analysis
   written by people, with acceptance criteria and no open question. A
   missing technical analysis is written by the bot before it plans.
3. **Plan.** A read-only agent posts an implementation plan as a Jira
   comment. Its questions go to the issue's reporter. A plan that touches a
   high-risk path is first checked by a second, independent agent.
4. **Approval.** You answer with `go`, `approve` or 👍. No code is written
   before that. (A project can define tiers, such as a `chore` label, that
   skip this gate for low-risk work.)
5. **Implement.** The agent works in a fresh worktree of the latest base
   branch, inside a Docker container. For a high-risk plan a separate agent
   writes the tests first, and part of them is held back from the
   implementer.
6. **Verify.** The bot runs the repository's own lint, type-check and test
   commands. Exit codes decide, and failures go back to the agent for a
   limited number of fix turns. The agent is never asked whether its work
   passed.
7. **Review.** A fresh read-only session reviews the diff for correctness,
   consistency and security, and gives a verdict per acceptance criterion.
   What stays unresolved is written on the pull request.
8. **Pull request.** The bot pushes an `arch-bot/…` branch and opens a draft
   PR. The sub-task moves to review, and its parent gets a one-line pointer.
9. **Follow-up.** A comment while the agent runs interrupts it and changes
   its course. A comment after the PR exists becomes a revision on the same
   branch.

The same flow in full detail, with every gate and loop:
[docs/PIPELINE.md](docs/PIPELINE.md).

## What else it does

- **Looks after its pull requests.** It fixes failing CI, turns review
  comments into revisions and proposes a merge when everything is green.
- **Reviews pull requests that people open**, by the rules in the project's
  policy.
- **Dashboard and CLI.** A live web dashboard (approvals, jobs, pull
  requests, agents, settings, reports) and an `archbot` command line with the
  same controls: stop a job, send it a message, approve a plan.
- **Assistant.** A read-only helper in the dashboard, the CLI and Slack. It
  answers questions from the bot's records, the repositories, Jira and
  Confluence, and only proposes actions that a person confirms.
- **Slack (optional).** Alerts, a thread per work item and a daily digest,
  over Socket Mode: no inbound route.
- **Learning loop.** Every event is recorded. A nightly observer and a weekly
  retro turn recurring failures into suggested rules for the agents. A person
  applies a rule, and only after it was replayed against past failures.

## What it will not do

- **Merge, or touch a protected branch.** It pushes only `arch-bot/…`
  branches and opens draft PRs. There is no merge code anywhere in the
  project.
- **Assign work to a person.**
- **Write to Jira, GitHub or Slack before you say so.** Dry-run is the
  default (`ARCHBOT_DRY_RUN=true`).
- **Hand the agent your secrets.** The agent runs in a container with all
  capabilities dropped, a read-only root, resource limits and an egress
  allow-list. It gets the task's worktree and exactly one model credential:
  no Jira token, no GitHub token.
- **Trust an unsigned webhook.** Jira and GitHub are polled by default. The
  optional webhooks are HMAC-verified and fail closed.

The threat model, with its known limits, is in [SECURITY.md](SECURITY.md).

## How it runs

```mermaid
flowchart LR
    jira["Jira and Confluence"]
    github["GitHub"]
    outside["Model API<br/>package registries"]

    subgraph host["Your server, Docker Compose"]
        service["archbot<br/>polling, engine, API, dashboard<br/>holds the Jira and GitHub credentials"]
        scheduler["scheduler<br/>nightly routine"]
        db[("archbot.db<br/>one SQLite file")]
        subgraph inner["Internal network, no route out"]
            sandbox["Sandbox container, one per run<br/>the agent, or the verify commands<br/>one worktree, one model credential"]
        end
        egress["egress<br/>allow-list proxy"]
    end

    jira <-- "polled" --> service
    github <-- "polled, branches, draft PRs" --> service
    service --- db
    scheduler --- db
    service -- "starts" --> sandbox
    sandbox -- "only way out" --> egress --> outside
```

Three containers: the service, its nightly scheduler and an egress proxy.
Jira and GitHub are polled, so the server needs no inbound route. Every agent
run and every verify run is its own short-lived container on an internal
network, and the allow-list proxy is its only way out. Jobs, settings and
history live in one SQLite file.

## What you need

- A server with Docker (Python 3.11+ for local development).
- Jira Cloud, with a separate Atlassian account for the bot. The analysis
  pages live in Confluence.
- A GitHub App installed on the repositories the bot may work in.
- A model account for one of the agent runtimes below.

## Agent runtimes

The agent is a separate program that the bot starts in the sandbox. One
installation uses one runtime, selected with `ARCHBOT_AGENT_RUNTIME`:

| Runtime | Program | Credential | Status |
|---|---|---|---|
| `claude` (default) | Claude Code, the `claude` CLI | `CLAUDE_CODE_OAUTH_TOKEN` (subscription) or `ANTHROPIC_API_KEY` | The runtime the project is built around |
| `openai` | `archbot-agent`, this project's own agent for OpenAI-compatible chat-completions APIs | `OPENAI_API_KEY`, with `ARCHBOT_OPENAI_BASE_URL` and `ARCHBOT_OPENAI_MODEL` | Experimental |

A runtime can have up to three accounts (the same variables with `_2` and
`_3`). They are used one at a time, and the bot moves to the next when one
reaches its limit.

**Claude: token or key?** A subscription token is for your own team's work on
your own seats. Use an API key for any other use. The reasoning is in
[docs/CONFIG.md](docs/CONFIG.md), "Account pool".

**Before you choose `openai`,** know its limits:

- It was tested only against a scripted endpoint in the test suite, never
  against a live provider.
- The model must support tool calling.
- There is no context compaction: a long implementation can outgrow the
  model's context window and fail.
- It reads no images, reports no cost and ignores the effort setting.
- It runs only in the Docker sandbox, and the provider's host must be added
  to the egress allow-list.

The full list is in [docs/CONFIG.md](docs/CONFIG.md), "Limits of the `openai`
runtime". Setup steps are in [docs/DEPLOY.md](docs/DEPLOY.md).

## Install

[docs/DEPLOY.md](docs/DEPLOY.md) walks through it: build the three images,
set the secrets, create the GitHub App, register your repositories and their
verify commands, connect Jira, rehearse in dry-run, go live.

Everything specific to your organization is data, not code: workflow names,
approval words, repositories, risk rules, the agents' instructions.
`examples/acme` is a complete reference setup to copy.

## Configuration

Settings are environment variables with the `ARCHBOT_` prefix. The full list
is in [docs/CONFIG.md](docs/CONFIG.md). The first ones you will touch:

| Variable | Default | Meaning |
|---|---|---|
| `ARCHBOT_DRY_RUN` | `true` | No live Jira, GitHub or Slack writes until `false`. |
| `ARCHBOT_REQUIRE_APPROVAL` | `true` | Stop after the plan until a person approves. |
| `ARCHBOT_AGENT_RUNTIME` | `claude` | `claude` or `openai`. |
| `ARCHBOT_JIRA_BASE_URL` | none | Your Jira Cloud site, e.g. `https://example.atlassian.net`. |
| `ARCHBOT_PROFILE_DIR` | a neutral built-in profile | The project profile that seeds an empty database (`examples/acme/projects/acme`). |
| `ARCHBOT_INSTANCE_DIR` | a neutral built-in instance | The installation's shared settings (`examples/acme/instance`). |

Secrets (the bot's Jira account, the GitHub App key, the model credential)
are plain environment variables. Keep them out of plaintext files: an
encrypted file with `sops exec-env` works well.

## Development

```bash
uv sync --extra dev                # dependencies, as pinned in uv.lock
uv run pytest                      # the test suite
uv run archbot simulate --factory  # offline end-to-end run
uv run archbot doctor              # checks your environment
cd ui && npm ci && npm run build   # the dashboard, a static export to ui/out
```

How to contribute: [CONTRIBUTING.md](CONTRIBUTING.md).

## Documentation

| Document | What is in it |
|---|---|
| [docs/DEPLOY.md](docs/DEPLOY.md) | Installing and operating with Docker Compose, the CLI, a runbook |
| [docs/CONFIG.md](docs/CONFIG.md) | Every setting, and the instance and project files |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | How it is built: modules, job lifecycle, sandbox, agent runtimes, data model, API |
| [docs/PIPELINE.md](docs/PIPELINE.md) | Diagrams: from an idea to a merged PR, where things run, one job step by step |
| [SECURITY.md](SECURITY.md) | Threat model, known limits, how to report a vulnerability |
| [CLAUDE.md](CLAUDE.md) | Code conventions and the safety invariants a change must keep |
| [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) | The community's code of conduct |

## License

Apache-2.0. See [LICENSE](LICENSE).
