const BASE = process.env.NEXT_PUBLIC_API_BASE ?? '';

export type Status = {
  // The product's display name (instance.toml `name`).
  name: string;
  dry_run: boolean;
  backend: string;
  repos: number;
  jobs: number;
  // The agent runtime and the models its Assistant offers (empty: no choice,
  // the configured model answers).
  runtime: string;
  assistant_models: string[];
  // Today's agent spend (cost + run count).
  usage_today: { cost_usd: number; runs: number };
};

// One usage bucket — a job's total, one of its phases, or a workspace-level
// aggregate row. Same keys everywhere (`usage_view` server-side).
export type Usage = {
  cost_usd: number;
  tokens_in: number;
  tokens_out: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  duration_ms: number;
  runs: number;
};

// GET /api/usage — workspace aggregates over a rolling window of `days`.
// Every by_* list is sorted by cost, one row per value of its dimension.
export type UsageReport = {
  days: number;
  totals: Usage;
  by_day: (Usage & { date: string })[];
  by_repo: (Usage & { repo_key: string })[];
  by_phase: (Usage & { phase: string })[];
  by_task: (Usage & { task: string })[];
  by_routine: (Usage & { routine: string })[];
  by_model: (Usage & { model: string })[];
  by_account: (Usage & { account: string })[];
};

// GET /api/limits — work caps (0 = unlimited; a repo `value` of null inherits
// the global cap). `override` is the runtime override, `file` the policy file.
export type LimitCap = { value: number | null; file: number | null; override: number | null };
export type LimitUsage = {
  open_prs: number;
  prs_today: number;
  prs_week: number;
  reviews_today: number;
  reviews_week: number;
};
export type LimitsDoc = {
  timezone: string;
  keys: string[];
  global: Record<string, LimitCap>;
  repos: Record<string, Record<string, LimitCap>>;
  usage: {
    global: LimitUsage & { tokens_today: number };
    repos: Record<string, LimitUsage>;
  };
};
// PUT /api/limits — null clears an override.
export type LimitsUpdate = {
  global?: Record<string, number | null>;
  repos?: Record<string, Record<string, number | null>>;
};

// GET /api/queue — work waiting for a cap, the pause switch or the token
// ceiling; `reason` null = next in line.
// `wait`: what the entry waits for (kind: paused | token_ceiling | accounts |
// a cap key | other; null = next in line) and, where the clock decides, when
// it can start.
export type QueueWait = { kind: string | null; starts_at: string | null };
export type QueuedJob = {
  job_id: string;
  issue: string;
  title: string;
  repo: string | null;
  reason: string | null;
  wait: QueueWait;
  queued_at: string | null;
  position: number;
};
export type QueuedReview = {
  repo: string;
  pr_number: number;
  title: string;
  url: string;
  reason: string | null;
  wait: QueueWait;
  queued_at: string | null;
  position: number;
};
export type QueueDoc = { jobs: QueuedJob[]; reviews: QueuedReview[] };

// GET /api/accounts — the agent account pool.
export type AccountState = 'ok' | 'cooling' | 'over_threshold';
export type Account = {
  label: string;
  active: boolean;
  state: AccountState;
  until: string | null;
  reason: string | null;
  // Latest subscription status the CLI reported (allowed | allowed_warning | rejected), null until observed.
  status: string | null;
  five_hour: AccountWindow;
  seven_day: AccountWindow;
  observed_at: string | null;
};
// utilization is 0..1 (null until observed), the whole subscription's (other use of the account
// counts too); switch_at is the policy fraction (0 = off); own_tokens the bot's own runs in the window.
export type AccountWindow = { utilization: number | null; resets_at: string | null; switch_at: number; own_tokens: number };

export type Repo = {
  key: string;
  // The project the repo belongs to.
  project: string;
  remote: string;
  base_branch: string;
  // Effective PR target (falls back to base_branch server-side).
  pr_base: string;
  teams: string[];
  // Orchestrator-run verification commands (empty = verify stage skipped).
  verify: string[];
  cloned: boolean;
  // Mandatory factory review of every non-bot PR on this repo (off until turned on).
  review: boolean;
  // Related repo keys (context for the agent).
  related: string[];
};

// One captured agent action: a chunk of thinking, an assistant text reply, a
// tool invocation, or an orchestrator verify-command result. `text` is the
// target (file/command/query) for tool steps. `phase` tags which engine phase
// produced the step (planning/implementing/fix/verify/review/revise/reply).
// `preexisting` marks a verify command that fails on the base commit too; a
// verify step also says when the command finished (`ts`), its wall time and
// how often it ran (2 = re-run once as the flake check).
export type Step = {
  kind: 'thinking' | 'text' | 'tool' | 'verify';
  text: string;
  tool?: string;
  phase: string;
  preexisting?: boolean;
  ts?: string;
  seconds?: number;
  runs?: number;
};

// One message of a job's conversation (GET /api/jobs/{id}/messages) or of an
// assistant thread (GET /api/assistant/threads/{id}/messages), live as SSE
// `message`: an agent step, a tool result, a human message, a status line or
// (assistant) a prepared action. `data` carries the run's `phase` and `agent`
// role, a human message's `origin` (jira | dashboard | cli | slack | web),
// tool name, input and `tool_use_id`, `truncated`, on an ask's answer /
// status the question's message id (`ask`), and an action's fields
// (`AssistantAction`).
export type Message = {
  id: number;
  ts: string;
  job_id: string | null;
  thread_id: string | null;
  run_id: string | null;
  seq: number | null;
  role: 'agent' | 'human' | 'tool' | 'system';
  kind: string;
  text: string;
  data: Record<string, unknown>;
};

// One test-integrity flag (verifier.INTEGRITY kind, the file, what was found).
export type IntegrityFlag = { kind: string; path: string; detail: string };

// One dependency change (verifier.DEPENDENCY_KINDS kind, the file; for a
// manifest's dependency its name, spec and, when changed, the spec before).
export type DependencyChange = { kind: string; path: string; name: string; spec: string; old: string };

export type Job = {
  id: string;
  // The project the job belongs to.
  project: string;
  issue_identifier: string;
  title: string;
  // Null for the repo-less waiting job (no Jira component resolved a repo yet).
  repo_key: string | null;
  base_branch: string;
  // Branch the PR targets when it differs from base_branch (repo pr_base);
  // null = PR into base_branch.
  pr_base: string | null;
  branch: string | null;
  phase: string;
  pr_url: string | null;
  issue_url: string | null;
  // False for loop and PR-review jobs: no tracker issue stands behind them.
  has_issue: boolean;
  error: string | null;
  summary: string | null;
  plan_text: string | null;
  // The planner's open questions; non-empty holds the job at the gate.
  questions: string[];
  changed_files: string[];
  steps: Step[];
  // Verify loop: failed rounds this run + the last failure output (if any),
  // and the output of the commands the base commit fails too (not fed to fixes).
  verify_attempts: number;
  verify_failed: string | null;
  verify_preexisting: string | null;
  // Self-review: last verdict ("OK"/"FIX") + findings left unresolved, the
  // refuted ones as [finding, reason], the first pass's finding count and
  // how many of them the fix rounds cleared.
  review_verdict: string | null;
  review_findings: string | null;
  // Why the last reviewer run gave no review (it failed or returned nothing).
  not_reviewed: string | null;
  review_refuted: [string, string][];
  review_found: number;
  review_fixed: number;
  // Policy gate: risk class + size of the last checked diff, and why it is
  // high: the paths the policy's `[risk] high` patterns match (the change's
  // files, or the plan's paths before there is a change).
  risk_class: string | null;
  risk_paths: string[];
  diff_lines: number | null;
  // Test files in the change's diff.
  test_files: string[];
  // Test integrity of the last verified state: the flags computed from the
  // diff, and the output of the existing tests that now fail with the change.
  test_integrity: IntegrityFlag[];
  base_tests_failed: string | null;
  // The direct dependencies the same diff adds or re-specifies in its
  // manifests, and its lockfiles changed without their manifest.
  dependency_changes: DependencyChange[];
  // The separate test writer: its commit, the files the implementer sees,
  // the held-back ones, and the held-back tests' failures (the gap).
  tester_commit: string | null;
  tester_files: string[];
  hidden_tests: string[];
  hidden_tests_failed: string | null;
  // Held-back tests restored under another name because the implementer
  // wrote its own file at their path: {path: restored as}.
  hidden_renamed: Record<string, string>;
  // The agent's `<blocked>` reason while it holds the job at the gate, and
  // the no-progress signal a failed job was stopped on.
  blocked: string | null;
  stuck: string | null;
  // Acceptance criteria ids from the analysis, and those a test covers.
  criteria_ids: string[];
  criteria_covered: string[];
  // Reviewer verdicts per criterion: {criterion id: [verdict, evidence]} + overall.
  criteria_verdicts: Record<string, string[]>;
  criteria_verdict: string | null;
  // A human approved the plan at the gate (an auto-approving tier did not).
  human_approved: boolean;
  // When the job started waiting at the approval gate (null = not waiting).
  gate_since: string | null;
  // `queued` phase: when it was queued and what it waits for.
  queued_at: string | null;
  queue_reason: string | null;
  // Agent usage: the job's running total + a per-phase breakdown (keys:
  // planning/implementing/fix/review/revise/reply/steer).
  usage_total: Usage;
  usage_by_phase: Record<string, Usage>;
  duration_seconds: number;
  updated_at: string;
  created_at: string;
};

// One changed file of a PR. `patch` is GitHub's unified diff (null for
// binary / very large files, or `truncated` when past the response budget).
export type DiffFile = {
  path: string;
  previous_path: string | null;
  status: string;
  additions: number;
  deletions: number;
  patch: string | null;
  truncated: boolean;
};

// GET /api/jobs/{id}/diff — the job's PR (pr_url null = no PR yet).
export type JobDiff = {
  pr_url: string | null;
  number?: number;
  title?: string | null;
  body?: string | null;
  state?: string | null;
  draft?: boolean;
  additions: number;
  deletions: number;
  changed_files: number;
  files: DiffFile[];
  truncated: boolean;
};

// GET /api/prs — the bot's PRs; `github` null when GitHub could not be read.
export type PrState = {
  state: 'open' | 'merged' | 'closed' | null;
  draft: boolean;
  ci: 'success' | 'failure' | 'pending' | null;
  review: string | null;
  additions: number | null;
  deletions: number | null;
  changed_files: number | null;
  updated_at: string | null;
  merged_at: string | null;
};
export type BotPr = {
  job_id: string;
  issue_identifier: string;
  title: string;
  repo_key: string | null;
  phase: string;
  pr_url: string;
  number: number | null;
  branch: string | null;
  updated_at: string;
  github: PrState | null;
};

export type RepoJobs = {
  key: string;
  stats: {
    total: number;
    prs_opened: number;
    files_changed: number;
    by_phase: Record<string, number>;
  };
  jobs: Job[];
};

export type IssueRef = { identifier: string; title: string; url: string | null; state?: string | null };

export type JobIssue = {
  description: string | null;
  state: string | null;
  labels: string[];
  comments: { id: string; user: string | null; body: string; created_at: string | null }[];
  // The sub-task's parent and the parent's other sub-tasks.
  parent: IssueRef | null;
  siblings: IssueRef[];
  // The analysis pages: the issue's own links, else the parent's.
  business_analysis_url: string | null;
  technical_analysis_url: string | null;
};

export type GithubRepo = {
  name: string;
  // Organisation the repo lives in (discovery spans several).
  owner: string;
  default_branch: string;
  clone_url: string;
};

export type CreateRepoBody = {
  key: string;
  remote: string;
  base_branch: string;
  teams: string[];
  // Optional verify commands (one per entry); empty/omitted skips the stage.
  verify?: string[];
  clone: boolean;
  project?: string;
};

export type UpdateRepoBody = {
  base_branch?: string;
  verify?: string[];
  review?: boolean;
  project?: string;
};

// GET /api/projects — every project (not the installation's own file set).
export type Project = { key: string; name: string; rev: number };

// The installation's own file set (the `instance` project key).
export const INSTANCE = 'instance';

// GET /api/factory/settings — the dashboard's switches (a project's
// profile.toml, the installation's instance.toml) and the Slack channels.
export type BotSettingValue = boolean | number | string | string[];
export type BotSetting = { file: string; table: string; key: string; type: string; value: BotSettingValue };
export type BotSettingsDoc = { project: string; settings: BotSetting[]; channels: { id: string; name: string }[] };

// The dashboard's project: the hash route's `project`, null = "All
// projects". Project-scoped reads get `?project=`; the file endpoints
// (harness, agents) read this project's files, or the installation's under
// "All projects". Set by app/page.tsx before its views mount.
let project: string | null = null;
export function setApiProject(key: string | null) {
  project = key;
}
export const apiProject = () => project;

const withProject = (path: string, key: string | null) =>
  key ? `${path}${path.includes('?') ? '&' : '?'}project=${encodeURIComponent(key)}` : path;
const scoped = (path: string) => withProject(path, project);
const fileSet = (path: string) => withProject(path, project ?? INSTANCE);

// Conversation messages per request; a full page means there may be more.
export const MESSAGE_PAGE = 500;

// Fired on window when the API answers 401 (ARCHBOT_API_TOKEN is set and this
// browser has no valid session); the login gate (components/LoginGate.tsx)
// listens for it.
export const UNAUTHORIZED = 'archbot:unauthorized';

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      ...(init?.headers ?? {}),
    },
  });
  if (res.status === 401) window.dispatchEvent(new Event(UNAUTHORIZED));
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      if (body?.detail) detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* ignore parse errors */
    }
    throw new Error(detail);
  }
  if (res.status === 204) return undefined as T;
  const text = await res.text();
  return (text ? JSON.parse(text) : undefined) as T;
}

// /api/factory — the event store, the pause switch and the metrics.
// `poll`: per polled source (jira / github) the last good poll and the last
// error; `slack`: the Socket Mode connection.
export type PollStatus = { last_ok: string | null; last_error: string | null; last_error_at: string | null };
export type SlackStatus = {
  enabled: boolean;
  connected: boolean;
  last_event: string | null;
  reconnects: number;
  last_error: string | null;
  last_error_at: string | null;
};
export type FactoryHealth = {
  paused: boolean;
  last_event: string | null;
  last_observer: string | null;
  observer_stale: boolean;
  poll?: Record<string, PollStatus>;
  slack?: SlackStatus;
  // The nightly routine's time, "HH:MM" UTC (instance [schedule] nightly_at).
  nightly_at?: string;
};

export type FactoryMetric = {
  key: string;
  title: string;
  value: number | null;
  unit: string;
  by_origin: Record<string, number | null>;
  // agent-PR metrics: by changed-line band ("0-100", "101-400", "401+") and by job tier
  by_size: Record<string, number | null>;
  by_tier: Record<string, number | null>;
  // run metrics: by "<phase>/<model>"
  by_phase_model: Record<string, number | null>;
  // finding resolution: by finding severity
  by_severity: Record<string, number | null>;
  // job outcome metrics: by the harness revision of the attempt's last run
  by_rev?: Record<string, number | null>;
  sample: number;
  note: string;
};

export type FactoryMetrics = {
  days: number;
  generated_at: string;
  metrics: FactoryMetric[];
  loop_closed?: { closed: boolean; reasons: string[] };
};

// `detail`: the few payload fields of its kind the dashboard shows (the
// job page's one-line highlight; api/factory.py _DETAIL), never the raw payload.
export type FactoryEvent = {
  id: number;
  ts: string;
  source: string;
  kind: string;
  origin: string;
  issue: string | null;
  repo: string | null;
  pr: string | null;
  job_id: string | null;
  detail?: Record<string, string | number | boolean | null>;
};

export type FactoryOutcome = {
  job_id: string;
  ts: string;
  issue: string | null;
  repo: string | null;
  tier: string | null;
  risk_class: string | null;
  outcome: string;
  reason: string | null;
  pr_url: string | null;
  diff_lines: number | null;
  criteria_total: number | null;
  criteria_tested: number | null;
  criteria_verdict: string | null;
};

// A recurring failure class; `rule_path` / `rule_text` hold the drafted
// harness rule, `applied_rev` the revision that applied it.
export type FactoryLearning = {
  id: number;
  ts: string;
  finding_class: string;
  summary: string;
  evidence: string | null;
  pr_url: string | null;
  status: string;
  rule_path: string | null;
  rule_text: string | null;
  applied_rev: number | null;
  // JSON of its last regression replay (LearningReplay), null before one.
  replay: string | null;
};

// A learning's regression replay (backend replay.py): `running`, then
// `passed` (applied) or `refused` (nothing applied); `forced` = applied
// without one; `failed` = the replay itself broke. `why` is backend text.
export type LearningReplay = {
  state: 'running' | 'passed' | 'refused' | 'forced' | 'failed';
  ts?: string;
  why?: string;
  caught?: string[];
  regressions?: string[];
  runs?: number;
};

// What applying a learning would replay: jobs of its class, others, agent runs.
export type ReplayPlan = {
  class: string;
  class_jobs: number;
  other_jobs: number;
  runs_min: number;
  runs_max: number;
};

// One agent run (`runs` table). The list endpoint replaces the heavy text
// fields with has_* flags; GET /api/factory/runs/{id} returns them in full.
export type Run = {
  id: number;
  ts: string;
  job_id: string | null;
  issue: string | null;
  repo: string | null;
  phase: string;
  session_id: string | null;
  ok: number;
  error: string | null;
  input_tokens: number;
  output_tokens: number;
  cache_read: number;
  cache_creation: number;
  cost_usd: number | null;
  duration_ms: number | null;
  num_turns: number | null;
  // Agent account label (a1…) and model of the run; the agent role (list only).
  account: string | null;
  model: string | null;
  role?: string | null;
  // The run's id from its start (its messages carry it) and the harness revision it used.
  run_id: string | null;
  harness_rev: number | null;
  has_system_prompt?: boolean;
  has_prompt?: boolean;
  has_output?: boolean;
  has_context?: boolean;
};

// What the work package supplied to a run (workpackage.py manifest).
export type AnalysisPageRef = {
  id: string;
  version: number | string;
  title: string;
  criteria?: number;
  open_questions?: boolean;
  problems?: string[];
};

export type ContextManifest = {
  fixed?: string[];
  pages?: Record<string, AnalysisPageRef>;
  dynamic?: { recent_prs?: (string | null)[]; past_failures?: string[] };
  system?: { last_deploy?: string; incidents?: number };
  notes?: string[];
  // The agent role of the run and the harness (skills / rules) it saw.
  role?: string;
  harness?: string[];
};

export type RunDetail = Run & {
  system_prompt: string | null;
  prompt: string | null;
  tools: string | null;
  output: string | null;
  context: ContextManifest | null;
};

// Observer-proposed work from production signals (sentry./support. events).
export type FactoryCandidate = {
  id: number;
  ts: string;
  source: string;
  fingerprint: string;
  title: string;
  body: string | null;
  status: string;
  issue: string | null;
};

// Suggestion inbox: findings of the nightly technical scan and the weekly
// insights; people decide (deep dive → report → issue / page, or dismiss).
export type SuggestionStatus = 'new' | 'deep_dive' | 'reported' | 'accepted' | 'dismissed';

export type Suggestion = {
  id: number;
  ts: string;
  source: 'scanner' | 'insight' | string;
  kind: string;
  severity: 'low' | 'medium' | 'high' | string;
  title: string;
  summary: string;
  evidence: { issues?: string[]; repos?: string[]; draft?: { title: string; description: string } } | null;
  status: SuggestionStatus;
  report: string | null;
  outcome: string | null;
  updated: string | null;
};

// Nightly artefacts: markdown reports (reports_dir) and database backups.
export type ReportKind = 'observer' | 'retro' | 'baseline' | 'other';
export type FileRow = { name: string; size: number; mtime: string };
export type Report = FileRow & { kind: ReportKind };

export type HarnessKind = 'guidance' | 'rule' | 'skill' | 'config';

// The active revision's files: a project's config files and its harness
// (`harness/…`), or the installation's own files; every one editable.
export type Harness = {
  profile: string;
  language: string;
  rev: number;
  files: { path: string; kind: HarnessKind; size: number }[];
};

export type HarnessRevision = { rev: number; ts: string; author: string; reason: string; changed: string[] };
export type HarnessDiff = {
  from: number;
  to: number;
  files: { path: string; status: 'added' | 'deleted' | 'modified'; diff: string }[];
};
// A harness write: the new revision (`changed` false = nothing changed).
export type HarnessChange = { rev: number; changed: boolean };

// GET /api/factory/agents — one row per agent role: its settings from the
// active harness's agents.toml and fixed facts about it. `rules` / `skills`
// are null for roles that work outside a repository; `inputs` are the work
// package sources of its stage (location values are instance data).
export type AgentInput = { kind: string; location: { key: string; value: string }[]; access: 'read' | 'write' };
export type AgentRole = {
  role: string;
  configured: boolean;
  model: string | null;
  escalate_model: string | null;
  effort: string | null;
  summary: string;
  memory: string;
  access: 'read' | 'write';
  sees: string[];
  rules: string[] | null;
  skills: string[] | null;
  all_rules: boolean;
  all_skills: boolean;
  inputs: AgentInput[];
};
export type AgentsDoc = { rev: number; default_model: string | null; roles: AgentRole[] };

// GET /api/connections — every outside service: set up?, reachable?
// (null = unknown), last contact and error, and its details.
export type ServiceId = 'jira' | 'confluence' | 'github' | 'claude' | 'slack';
export type Service = {
  id: ServiceId;
  configured: boolean;
  connected: boolean | null;
  last_contact: string | null;
  last_error: string | null;
  last_error_at: string | null;
  details: Record<string, unknown>;
};
export type Connections = { dry_run: boolean; services: Service[] };

// GET /api/factory/slack/notes — the nightly channel notes of one day.
export type SlackNotes = {
  day: string | null;
  days: string[];
  notes: { channel: string; name: string | null; text: string; ts: string }[];
};

// GET /api/factory/knowledge — the read-only knowledge folder.
export type KnowledgeStatus = {
  dir: string;
  rendered: boolean;
  sources: {
    confluence: { configured: string[]; items: number; spaces: Record<string, number> };
    repo: { items: number };
  };
  last_sync: { ts: string; result: { confluence?: { errors?: string[] } } } | null;
  repos: {
    key: string;
    version: string | null;
    updated_at: string | null;
    age_hours: number | null;
    purpose: string | null;
  }[];
};
// One item in a list (no content): `path` = a page's ancestor titles, root first.
export type KnowledgeEntry = {
  key: string;
  title: string;
  url: string | null;
  version: string | null;
  updated_at: string;
  path: string[];
};
export type KnowledgeItem = {
  source: string;
  key: string;
  title: string;
  url: string | null;
  version: string | null;
  updated_at: string;
  content: string | null;
};

// The Assistant: read-only threads; it may only PREPARE an action, a person
// confirms it. `running` = an answer is being written; `model` = the one the
// latest question picked (null: the `assistant` role's).
export type AssistantThread = {
  id: string;
  title: string;
  origin: string;
  created_at: string;
  updated_at: string;
  running: boolean;
  model: string | null;
};
// `data` of an action message (role agent, kind action).
export type AssistantAction = {
  action_id: string;
  kind: string;
  job_id: string;
  text: string;
  status: string;
  result?: string | null;
};

export const api = {
  // Session: 200 = this browser may use the API (`token`: one is configured,
  // so signing out means something); login sets the HttpOnly cookie.
  getSession: () => request<{ ok: true; token?: boolean }>('/api/session'),
  login: (token: string) =>
    request<{ ok: true }>('/api/login', { method: 'POST', body: JSON.stringify({ token }) }),
  logout: () => request<{ ok: true }>('/api/logout', { method: 'POST' }),
  getConnections: () => request<Connections>(scoped('/api/connections')),

  getFactoryHealth: () => request<FactoryHealth>('/api/factory/health'),
  setPaused: (paused: boolean) =>
    request<{ paused: boolean }>('/api/factory/pause', {
      method: 'POST',
      body: JSON.stringify({ paused }),
    }),
  getFactoryMetrics: (days: number) =>
    request<FactoryMetrics>(`/api/factory/metrics?days=${days}`),
  getFactoryEvents: (days = 7, limit = 60, kind?: string) =>
    request<FactoryEvent[]>(
      `/api/factory/events?days=${days}&limit=${limit}${kind ? `&kind=${encodeURIComponent(kind)}` : ''}`
    ),
  getJobEvents: (id: string) =>
    request<FactoryEvent[]>(`/api/factory/events?days=365&limit=200&job_id=${encodeURIComponent(id)}`),
  getFactoryCandidates: () => request<FactoryCandidate[]>('/api/factory/candidates?days=30'),
  getReports: () => request<Report[]>('/api/factory/reports'),
  getReport: (name: string) =>
    request<{ name: string; content: string }>(
      `/api/factory/reports/file?name=${encodeURIComponent(name)}`
    ),
  getBackups: () => request<FileRow[]>('/api/factory/backups'),
  getSuggestions: () => request<Suggestion[]>(scoped('/api/factory/suggestions')),
  deepDiveSuggestion: (id: number) =>
    request<{ started: boolean }>(`/api/factory/suggestions/${id}/deep-dive`, { method: 'POST' }),
  acceptSuggestion: (id: number, action: 'issue' | 'page') =>
    request<{ result: string }>(`/api/factory/suggestions/${id}/accept`, {
      method: 'POST',
      body: JSON.stringify({ action }),
    }),
  dismissSuggestion: (id: number) =>
    request<{ dismissed: boolean }>(`/api/factory/suggestions/${id}/dismiss`, { method: 'POST' }),
  getFactoryOutcomes: () => request<FactoryOutcome[]>('/api/factory/outcomes?days=30'),
  getFactoryLearnings: () => request<FactoryLearning[]>(scoped('/api/factory/learnings?days=90')),
  getLearningReplay: (id: number) => request<ReplayPlan>(`/api/factory/learnings/${id}/replay`),
  // A learning's rule as a new harness revision, also named in `roles`' rule lists: the
  // replay starts in the background (its plan comes back); `force` applies at once without it.
  applyLearning: (id: number, body: { rule_path: string; rule_text: string; roles: string[]; force: boolean }) =>
    request<
      | ({ replaying: true } & ReplayPlan)
      | { replaying?: undefined; applied: boolean; rev: number | null; path: string; seen_by: string[] }
    >(`/api/factory/learnings/${id}/apply`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  getSlackNotes: (day?: string) =>
    request<SlackNotes>(`/api/factory/slack/notes${day ? `?day=${encodeURIComponent(day)}` : ''}`),
  getKnowledge: () => request<KnowledgeStatus>(scoped('/api/factory/knowledge')),
  getKnowledgeItems: (source: string, space: string) =>
    request<KnowledgeEntry[]>(
      `/api/factory/knowledge/items?source=${encodeURIComponent(source)}&space=${encodeURIComponent(space)}`
    ),
  getKnowledgeItem: (source: string, key: string) =>
    request<KnowledgeItem>(
      `/api/factory/knowledge/item?source=${encodeURIComponent(source)}&key=${encodeURIComponent(key)}`
    ),
  getJobRuns: (id: string) =>
    request<Run[]>(`/api/factory/jobs/${encodeURIComponent(id)}/runs`),
  getRun: (id: number) => request<RunDetail>(`/api/factory/runs/${id}`),
  getHarness: () => request<Harness>(fileSet('/api/factory/harness')),
  // `key`: another file set than the dashboard's (the Assistant reads the installation's).
  getAgents: (key = project ?? INSTANCE) => request<AgentsDoc>(withProject('/api/factory/agents', key)),
  getHarnessFile: (path: string) =>
    request<{ path: string; rev: number; content: string }>(
      fileSet(`/api/factory/harness/file?path=${encodeURIComponent(path)}`)
    ),
  // `baseRev`: the revision the edit started from (409 when a later one changed the file).
  putHarnessFile: (path: string, content: string, reason: string, baseRev?: number) =>
    request<HarnessChange>(fileSet('/api/factory/harness/file'), {
      method: 'PUT',
      body: JSON.stringify({ path, content, reason, base_rev: baseRev }),
    }),
  getHarnessHistory: () => request<HarnessRevision[]>(fileSet('/api/factory/harness/history')),
  getHarnessDiff: (from: number, to: number) =>
    request<HarnessDiff>(fileSet(`/api/factory/harness/diff?from=${from}&to=${to}`)),
  rollbackHarness: (rev: number) =>
    request<HarnessChange>(fileSet('/api/factory/harness/rollback'), {
      method: 'POST',
      body: JSON.stringify({ rev }),
    }),

  getProjects: () => request<Project[]>('/api/projects'),
  // 409: the key exists, 422: an invalid key.
  createProject: (key: string, name: string) =>
    request<Project>('/api/projects', { method: 'POST', body: JSON.stringify({ key, name }) }),

  getAssistantThreads: () => request<AssistantThread[]>('/api/assistant/threads'),
  // No `model`: the `assistant` role's answers.
  createAssistantThread: (text: string, model?: string) =>
    request<{ id: string }>('/api/assistant/threads', { method: 'POST', body: JSON.stringify({ text, model }) }),
  // 409 with the reason while an answer is still being written.
  sendAssistantMessage: (id: string, text: string, model?: string) =>
    request<{ ok: true }>(`/api/assistant/threads/${encodeURIComponent(id)}/messages`, {
      method: 'POST',
      body: JSON.stringify({ text, model }),
    }),
  getAssistantMessages: (id: string, after = 0) =>
    request<Message[]>(
      `/api/assistant/threads/${encodeURIComponent(id)}/messages?after=${after}&limit=${MESSAGE_PAGE}`
    ),
  confirmAction: (id: string) =>
    request<{ ok: boolean; result?: string | null }>(`/api/assistant/actions/${encodeURIComponent(id)}/confirm`, {
      method: 'POST',
    }),
  dismissAction: (id: string) =>
    request<{ ok: boolean }>(`/api/assistant/actions/${encodeURIComponent(id)}/dismiss`, { method: 'POST' }),

  getStatus: () => request<Status>(scoped('/api/status')),

  getUsage: (days: number) => request<UsageReport>(scoped(`/api/usage?days=${days}`)),
  getLimits: () => request<LimitsDoc>(scoped('/api/limits')),
  putLimits: (body: LimitsUpdate) =>
    request<LimitsDoc>('/api/limits', { method: 'PUT', body: JSON.stringify(body) }),
  getQueue: () => request<QueueDoc>(scoped('/api/queue')),
  // `runtime`: the agent runtime the pool belongs to.
  getAccounts: () => request<{ accounts: Account[]; runtime: string }>('/api/accounts'),
  getBotSettings: () => request<BotSettingsDoc>(scoped('/api/factory/settings')),
  putBotSetting: (s: Pick<BotSetting, 'file' | 'table' | 'key'>, value: BotSettingValue) =>
    request<{ rev: number; changed: boolean }>(scoped('/api/factory/settings'), {
      method: 'PUT',
      body: JSON.stringify({ file: s.file, table: s.table, key: s.key, value }),
    }),

  getRepos: () => request<Repo[]>(scoped('/api/repos')),
  createRepo: (body: CreateRepoBody) =>
    request<Repo>('/api/repos', { method: 'POST', body: JSON.stringify(body) }),
  updateRepo: (key: string, body: UpdateRepoBody) =>
    request<Repo>(`/api/repos/${encodeURIComponent(key)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  deleteRepo: (key: string, deleteClone: boolean) =>
    request<{ ok: true }>(
      `/api/repos/${encodeURIComponent(key)}?delete_clone=${deleteClone}`,
      { method: 'DELETE' }
    ),
  cloneRepo: (key: string) =>
    request<{ ok: true }>(`/api/repos/${encodeURIComponent(key)}/clone`, {
      method: 'POST',
    }),
  getRepoBranches: (key: string) =>
    request<string[]>(`/api/repos/${encodeURIComponent(key)}/branches`),
  getRepoJobs: (key: string) =>
    request<RepoJobs>(`/api/repos/${encodeURIComponent(key)}/jobs`),

  getGithubRepos: () => request<GithubRepo[]>('/api/github/repos'),
  getGithubRepoBranches: (name: string, owner: string) =>
    request<string[]>(
      `/api/github/repos/${encodeURIComponent(name)}/branches?owner=${encodeURIComponent(owner)}`
    ),

  getJobs: () => request<Job[]>(scoped('/api/jobs')),
  getPrs: () => request<{ prs: BotPr[]; errors: string[] }>(scoped('/api/prs')),
  getJob: (id: string) => request<Job>(`/api/jobs/${encodeURIComponent(id)}`),
  getJobDiff: (id: string) =>
    request<JobDiff>(`/api/jobs/${encodeURIComponent(id)}/diff`),
  getJobIssue: (id: string) =>
    request<JobIssue>(`/api/jobs/${encodeURIComponent(id)}/issue`),
  // Dashboard controls — the same engine paths a tracker comment takes.
  stopJob: (id: string) =>
    request<{ result: string }>(`/api/jobs/${encodeURIComponent(id)}/stop`, {
      method: 'POST',
    }),
  // `afterStep`: a live run gets the message when its current step ends.
  messageJob: (id: string, message: string, afterStep = false) =>
    request<{ queued: boolean }>(`/api/jobs/${encodeURIComponent(id)}/message`, {
      method: 'POST',
      body: JSON.stringify({ message, after_step: afterStep }),
    }),
  approveJob: (id: string) =>
    request<{ queued: boolean }>(`/api/jobs/${encodeURIComponent(id)}/approve`, {
      method: 'POST',
    }),
  // Ask mode: a job that is not running answers read-only (409 with the
  // reason when it cannot); a running one gets the text as a message.
  // `message_id`: the question's message (ask mode), its answer's `data.ask`.
  askJob: (id: string, text: string) =>
    request<{ queued: boolean; mode: 'ask' | 'steer'; message_id?: number | null }>(`/api/jobs/${encodeURIComponent(id)}/ask`, {
      method: 'POST',
      body: JSON.stringify({ text }),
    }),
  getJobMessages: (id: string, after = 0) =>
    request<Message[]>(`/api/jobs/${encodeURIComponent(id)}/messages?after=${after}&limit=${MESSAGE_PAGE}`),
  deleteJob: (id: string) =>
    request<{ ok: true }>(`/api/jobs/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    }),
};
