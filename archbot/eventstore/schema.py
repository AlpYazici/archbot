"""The event store's schema: the SQL text every fresh store creates."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    source      TEXT NOT NULL,          -- tracker | github | ci | deploy | archbot
    kind        TEXT NOT NULL,          -- e.g. tracker.assigned, github.pull_request.opened
    origin      TEXT NOT NULL DEFAULT 'unknown',
    delivery_id TEXT UNIQUE,            -- webhook delivery id (dedup); NULL for internal
    issue       TEXT,
    repo        TEXT,
    pr          TEXT,
    job_id      TEXT,
    payload     TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events (ts);
-- A delivery the engine dispatched to the end (engine.handle): a re-delivery
-- of it is skipped, one a restart cut short is handled again.
CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    handled_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events (kind);
CREATE INDEX IF NOT EXISTS idx_events_pr ON events (pr);

CREATE TABLE IF NOT EXISTS runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts             TEXT NOT NULL,
    job_id         TEXT,
    issue          TEXT,
    repo           TEXT,
    phase          TEXT NOT NULL,
    session_id     TEXT,
    ok             INTEGER NOT NULL,
    error          TEXT,
    input_tokens   INTEGER NOT NULL DEFAULT 0,
    output_tokens  INTEGER NOT NULL DEFAULT 0,
    cache_read     INTEGER NOT NULL DEFAULT 0,
    cache_creation INTEGER NOT NULL DEFAULT 0,
    cost_usd       REAL,
    duration_ms    INTEGER,
    num_turns      INTEGER,
    context        TEXT,                -- JSON manifest of what the agent was given
    system_prompt  TEXT,
    prompt         TEXT,
    tools          TEXT,
    output         TEXT,                -- the agent's final text (truncated)
    account        TEXT,                -- the agent account label (accounts.py)
    model          TEXT,
    harness_rev    INTEGER,             -- the harness revision the run used (harness.py)
    run_id         TEXT                 -- the run's id from its start (messages.run_id)
);
CREATE INDEX IF NOT EXISTS idx_runs_ts ON runs (ts);
CREATE INDEX IF NOT EXISTS idx_runs_job ON runs (job_id);

-- Agent spend of scratch runs (the regression replay): their
-- runs live in a scratch database, so each finished scratch job adds one row
-- here. Only the daily token ceiling reads it (tokens_since) — never a job's
-- runs, the metrics, the usage aggregates or the outcomes.
CREATE TABLE IF NOT EXISTS scratch_spend (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,
    kind     TEXT NOT NULL,             -- replay
    runs     INTEGER NOT NULL,
    tokens   INTEGER NOT NULL,          -- input + output + cache creation, as tokens_since counts
    cost_usd REAL NOT NULL
);

-- Each job's conversation and each Assistant thread's: every agent step
-- (text, thinking, tool call, tool result) and every human message, live on
-- SSE `message`. Long texts are cut (data.truncated); the full transcript
-- stays in the agent's session file.
CREATE TABLE IF NOT EXISTS messages (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    job_id    TEXT,                     -- the job's conversation; NULL on an Assistant thread
    thread_id TEXT,                     -- the Assistant thread (assistant_threads.id); NULL on a job's
    run_id    TEXT,                     -- the agent run (runs.run_id); NULL for a human message
    seq       INTEGER,                  -- order within the run
    role      TEXT NOT NULL,            -- agent | human | tool | system
    kind      TEXT NOT NULL,            -- text | thinking | tool_use | tool_result | steer | reply | ask | answer | status | action
    text      TEXT NOT NULL,
    data      TEXT                      -- JSON: phase, agent role, origin, tool, input, truncated, …
);
CREATE INDEX IF NOT EXISTS idx_messages_job ON messages (job_id, id);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages (thread_id, id);

-- The Assistant's threads (assistant.py): one agent session each, resumed
-- by every later question; a Slack thread is one Assistant thread.
CREATE TABLE IF NOT EXISTS assistant_threads (
    id            TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    origin        TEXT NOT NULL,        -- web | cli | slack
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    session_id    TEXT,                 -- the thread's agent session, once a run answered
    slack_channel TEXT,                 -- origin slack: the Slack thread (channel, thread ts)
    slack_ts      TEXT,
    model         TEXT                  -- the model of its latest question; NULL = the role's
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_assistant_slack ON assistant_threads (slack_channel, slack_ts);

CREATE TABLE IF NOT EXISTS job_outcomes (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           TEXT NOT NULL,     -- one row per attempt: a retried job keeps its earlier ones
    ts               TEXT NOT NULL,
    issue            TEXT,
    repo             TEXT,
    tier             TEXT,
    risk_class       TEXT,
    outcome          TEXT NOT NULL,     -- pr_opened | no_change | dry_run | failed | blocked | agent_blocked
    reason           TEXT,
    pr_url           TEXT,
    verify_attempts  INTEGER NOT NULL DEFAULT 0,
    first_pass       INTEGER,           -- 1 = verify green on the first round
    review_verdict   TEXT,
    findings         INTEGER NOT NULL DEFAULT 0,   -- the first review pass's findings
    refuted          INTEGER NOT NULL DEFAULT 0,   -- refuted by the refute pass (any pass)
    fixed            INTEGER NOT NULL DEFAULT 0,   -- confirmed first-pass findings the fix rounds cleared
    unresolved       INTEGER NOT NULL DEFAULT 0,
    test_edits       INTEGER NOT NULL DEFAULT 0,
    diff_lines       INTEGER,
    criteria_total   INTEGER,
    criteria_tested  INTEGER,
    criteria_verdict TEXT               -- the reviewer's overall per-criterion verdict
);
CREATE INDEX IF NOT EXISTS idx_outcomes_job ON job_outcomes (job_id);

CREATE TABLE IF NOT EXISTS work_candidates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    source      TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    title       TEXT NOT NULL,
    body        TEXT,
    status      TEXT NOT NULL DEFAULT 'open',   -- open | accepted | cancelled
    issue       TEXT
);
CREATE INDEX IF NOT EXISTS idx_wc_fp ON work_candidates (fingerprint);

CREATE TABLE IF NOT EXISTS learnings (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    finding_class TEXT NOT NULL,
    summary       TEXT NOT NULL,
    evidence      TEXT,                 -- JSON list of job ids / run ids
    pr_url        TEXT,
    status        TEXT NOT NULL DEFAULT 'proposed', -- proposed | merged | rejected
    rule_path     TEXT,                 -- the drafted rule's harness file (rules/<name>.md)
    rule_text     TEXT,                 -- the drafted rule (learned_rules.draft_rules)
    applied_rev   INTEGER,              -- the harness revision that applied it (merged)
    project       TEXT,                 -- the project of most of its jobs (NULL = none known)
    replay        TEXT                  -- JSON: its last regression replay (replay.py)
);

-- Failed jobs the night observer keeps for the regression replay (replay.py),
-- bounded per failure class and in all: what re-running one needs.
CREATE TABLE IF NOT EXISTS replay_set (
    job_id        TEXT PRIMARY KEY,
    ts            TEXT NOT NULL,         -- the job's outcome
    project       TEXT,
    repo          TEXT NOT NULL,
    base_branch   TEXT,
    base_sha      TEXT NOT NULL,         -- the commit its implementation started from
    finding_class TEXT NOT NULL,
    issue         TEXT NOT NULL,         -- JSON {issue, parent}: Job.snapshot
    passed        INTEGER NOT NULL DEFAULT 0  -- its verdict under the active harness (a replay that led to an apply)
);

CREATE TABLE IF NOT EXISTS suggestions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    source      TEXT NOT NULL,          -- overseer | scanner | insight | slack
    kind        TEXT NOT NULL,          -- conflict | duplicate | cross_repo | risk | trend | …
    severity    TEXT NOT NULL DEFAULT 'medium',
    fingerprint TEXT NOT NULL,
    title       TEXT NOT NULL,
    summary     TEXT,
    evidence    TEXT,                   -- JSON: issue keys, repos, numbers
    status      TEXT NOT NULL DEFAULT 'new',  -- new | deep_dive | reported | accepted | dismissed
    report      TEXT,                   -- deep-analysis markdown
    outcome     TEXT,                   -- what acceptance produced (issue key / page url)
    updated     TEXT,
    project     TEXT                    -- the project it is about (NULL = the installation)
);
CREATE INDEX IF NOT EXISTS idx_sugg_fp ON suggestions (fingerprint);

CREATE TABLE IF NOT EXISTS slack_threads (
    thread_ts TEXT PRIMARY KEY,
    channel   TEXT NOT NULL,
    key       TEXT NOT NULL,            -- issue id | suggestion:<id> | digest:<date>
    kind      TEXT,
    text      TEXT,                     -- the root message (context for answers)
    ts        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_slack_key ON slack_threads (key);

-- Every Slack message the bot can read (slack_socket.py): an edit updates
-- the row, a delete only marks it.
CREATE TABLE IF NOT EXISTS slack_messages (
    channel     TEXT NOT NULL,
    ts          TEXT NOT NULL,          -- Slack's message id (seconds.micro)
    thread_ts   TEXT,                   -- the thread root's ts (on the root too)
    user        TEXT,                   -- user id, or another bot's bot id
    text        TEXT,
    subtype     TEXT,
    files       TEXT,                   -- JSON [{id, name, mimetype, size, text?, error?}]
    edited_ts   TEXT,
    deleted     INTEGER NOT NULL DEFAULT 0,
    received_at TEXT NOT NULL,
    changed_at  TEXT,                   -- last recorded, edited or deleted (the Assistant's render)
    PRIMARY KEY (channel, ts)
);
CREATE INDEX IF NOT EXISTS idx_slack_msg_thread ON slack_messages (channel, thread_ts);

-- Slack user / channel names, looked up on a miss and refreshed lazily.
CREATE TABLE IF NOT EXISTS slack_directory (
    id         TEXT PRIMARY KEY,        -- U… / C… / G… / D…
    kind       TEXT NOT NULL,           -- user | channel
    name       TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- The nightly note of a channel's day (slack.write_notes).
CREATE TABLE IF NOT EXISTS slack_notes (
    channel TEXT NOT NULL,
    day     TEXT NOT NULL,              -- YYYY-MM-DD, the instance's time zone
    text    TEXT NOT NULL,
    ts      TEXT NOT NULL,
    PRIMARY KEY (channel, day)
);

CREATE TABLE IF NOT EXISTS knowledge (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source     TEXT NOT NULL,           -- confluence | repo
    key        TEXT NOT NULL,           -- page id | repo key
    title      TEXT NOT NULL,
    url        TEXT,
    version    TEXT,                    -- page version number | default-branch HEAD sha
    updated_at TEXT NOT NULL,           -- when this row was last written
    content    TEXT,                    -- markdown
    meta       TEXT,                    -- JSON: space, ancestors | purpose, base
    UNIQUE (source, key)
);
"""
