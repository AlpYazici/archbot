import type { FactoryEvent, Job, JobIssue, Run, Step } from './api';
import { tEnum, translate, type TKey } from './i18n';
import { formatDuration, type Tone } from './utils';

// Pure derivations of the SDLC pipeline from fields the API already exposes
// (engine order: queue → plan → approval gate → implement → verify (+fix) →
// review → policy gate → draft PR). Kept out of JSX so the rules stay
// readable.

// The engine phase that produced the step.
export function stepPhase(s: Step): string {
  return s.phase;
}

type JobKind = 'task' | 'pr_review' | 'insight';

// Mandatory PR reviews are `pr:<repo>#<n>`, weekly insight runs `insight:<…>`.
export function jobKind(job: Pick<Job, 'id'>): JobKind {
  if (job.id.startsWith('pr:')) return 'pr_review';
  if (job.id.startsWith('insight:')) return 'insight';
  return 'task';
}

export function isLive(job: Pick<Job, 'phase'>): boolean {
  return job.phase === 'planning' || job.phase === 'implementing';
}

const DAY_MS = 24 * 60 * 60 * 1000;

// Finished (done or error) within the last 24 h.
export function finishedRecently(job: Pick<Job, 'phase' | 'updated_at'>, now = Date.now()): boolean {
  return (job.phase === 'done' || job.phase === 'error') && now - new Date(job.updated_at).getTime() <= DAY_MS;
}

// When the job entered its current stage, as far as the API tells: the gate
// timestamp while awaiting approval, otherwise its last state change.
export function stageSince(job: Job): string {
  return job.phase === 'awaiting_approval' && job.gate_since ? job.gate_since : job.updated_at;
}

// Human label for a run / step phase (dictionary `runPhase.*`).
export function runPhaseLabel(phase: string): string {
  const label = tEnum('runPhase', phase);
  return label === phase ? phase.replace(/_/g, ' ') : label;
}

// Sub-status of a live job from its latest step ("Verifying", "Reviewing", …).
export function liveSubstatus(job: Job, steps: Step[] = job.steps): string | null {
  if (!isLive(job)) return null;
  const last = steps.length > 0 ? stepPhase(steps[steps.length - 1]) : null;
  if (!last) return translate(job.phase === 'planning' ? 'live.planning' : 'live.starting');
  const label = tEnum('live', last);
  return label === last ? runPhaseLabel(last) : label;
}

// ---------------- stage strip ----------------

type StageState = 'pending' | 'active' | 'done' | 'error' | 'skipped';

export type Stage = { id: string; label: string; state: StageState; note?: string };

// Compact stage strip for the job header. Evidence-based: a stage is done
// when the job carries its artifact (plan, verify rounds, review verdict, PR
// url).
// Run / step phase -> stage id (where a run belongs, where an errored job stopped).
const PHASE_STAGE: Record<string, string> = {
  technical_analysis: 'plan',
  planning: 'plan',
  replan: 'plan',
  plan_critic: 'plan',
  tester: 'implement',
  implementing: 'implement',
  revise: 'implement',
  steer: 'implement',
  fix: 'verify',
  verify: 'verify',
  review: 'review',
};

// `failedPhase`: phase of the job's last failed run, when known.
export function deriveStages(job: Job, steps: Step[], failedPhase?: string | null): Stage[] {
  const phases = new Set(steps.map(stepPhase));
  const terminal = job.phase === 'pr_open' || job.phase === 'done';
  const errored = job.phase === 'error';
  const live = isLive(job) ? (steps.length ? stepPhase(steps[steps.length - 1]) : job.phase) : null;

  const reached = (ids: string[]) => ids.some((p) => phases.has(p));
  const pastGate =
    terminal || reached(['tester', 'implementing', 'fix', 'verify', 'review']);

  const state = (
    ids: string[],
    done: boolean,
    { skippable = true }: { skippable?: boolean } = {}
  ): StageState => {
    if (live && ids.includes(live)) return 'active';
    if (done) return 'done';
    if (errored && reached(ids)) return 'error';
    if (terminal || (errored && pastGate)) return skippable ? 'skipped' : 'pending';
    return 'pending';
  };

  const stages: Stage[] = [
    { id: 'plan', label: translate('stage.plan'), state: state(['planning', 'replan', 'plan_critic'], !!job.plan_text && job.phase !== 'planning') },
    {
      id: 'approval',
      label: translate('stage.approval'),
      state:
        job.phase === 'awaiting_approval'
          ? 'active'
          : pastGate
            ? job.plan_text
              ? 'done'
              : 'skipped'
            : 'pending',
    },
    {
      id: 'implement',
      label: translate('stage.implement'),
      state: state(['tester', 'implementing', 'revise', 'steer'], terminal || reached(['verify', 'review'])),
    },
    {
      id: 'verify',
      label: translate('stage.verify'),
      state: state(['verify', 'fix'], reached(['verify']) && !(errored && job.verify_failed)),
      note: job.verify_attempts > 0 ? translate('stage.fixNote', { count: job.verify_attempts }) : undefined,
    },
    {
      id: 'review',
      label: translate('stage.review'),
      state: state(['review'], job.review_verdict != null),
      note: job.review_verdict ? tEnum('verdict', job.review_verdict) : undefined,
    },
    {
      id: 'pr',
      label: translate('stage.pr'),
      state: job.pr_url ? 'done' : job.phase === 'done' ? 'skipped' : 'pending',
    },
  ];
  if (errored && !stages.some((s) => s.state === 'error')) {
    // Where the job stopped: the last failed run's stage, else the first
    // unfinished one. Unreached stages before it were passed or skipped.
    const byRun = failedPhase ? stages.find((s) => s.id === PHASE_STAGE[failedPhase]) : undefined;
    const at = byRun ?? stages.find((s) => s.state === 'pending');
    if (at) {
      at.state = 'error';
      for (const s of stages.slice(0, stages.indexOf(at))) {
        if (s.state === 'pending') s.state = s.id === 'approval' && job.plan_text ? 'done' : 'skipped';
      }
    }
  }
  return stages;
}

// The stage a run of this phase belongs to (null: none — a reply, an ask).
export function runStage(phase: string): string | null {
  return PHASE_STAGE[phase] ?? null;
}

export type RunOutcome = 'ok' | 'error' | 'stuck';

// A failed run the stuck detector stopped carries the runner's "stuck: " error.
export function runOutcome(run: Pick<Run, 'ok' | 'error'>): RunOutcome {
  if (run.ok) return 'ok';
  return run.error?.startsWith('stuck: ') ? 'stuck' : 'error';
}

// ---------------- verify results ----------------

export type VerifyCheck = {
  cmd: string;
  ok: boolean;
  preexisting: boolean;
  seconds: number | null;
  runs: number;
  ts: string | null;
};
// One run of the verify commands: `attempt` of `max`, `ts` when its last
// command finished.
export type VerifyRound = { attempt: number; max: number; checks: VerifyCheck[]; ts: string | null };

const VERIFY_RE = /^(\d+)\/(\d+) · ([\s\S]*) ([✓✗])$/;

// The job's verify steps cut into rounds, oldest first: a round ends where
// the attempt number changes or a command comes again (the next loop).
export function verifyRounds(steps: Step[]): VerifyRound[] {
  const rounds: VerifyRound[] = [];
  for (const s of steps) {
    if (s.kind !== 'verify') continue;
    const m = VERIFY_RE.exec(s.text.trim());
    if (!m) continue;
    const check: VerifyCheck = {
      cmd: m[3],
      ok: m[4] === '✓',
      preexisting: !!s.preexisting,
      seconds: s.seconds ?? null,
      runs: s.runs ?? 1,
      ts: s.ts ?? null,
    };
    const attempt = Number(m[1]);
    const cur = rounds.length ? rounds[rounds.length - 1] : null;
    if (cur && cur.attempt === attempt && !cur.checks.some((c) => c.cmd === check.cmd)) {
      cur.checks.push(check);
      cur.ts = check.ts ?? cur.ts;
    } else {
      rounds.push({ attempt, max: Number(m[2]), checks: [check], ts: check.ts });
    }
  }
  return rounds;
}

// The last round's count, as the completion comment counts it: the
// commands that passed, failed before this change, and failed.
export function verifySummary(rounds: VerifyRound[]): { passed: number; total: number; preexisting: number; failed: number } | null {
  if (!rounds.length) return null;
  const checks = rounds[rounds.length - 1].checks;
  const preexisting = checks.filter((c) => !c.ok && c.preexisting).length;
  const failed = checks.filter((c) => !c.ok && !c.preexisting).length;
  return { passed: checks.length - preexisting - failed, total: checks.length, preexisting, failed };
}

// The reviewer's per-criterion verdicts: met, not met, of all it judged.
export function criteriaCount(job: Pick<Job, 'criteria_verdicts'>): { met: number; notMet: number; total: number } {
  const verdicts = Object.values(job.criteria_verdicts ?? {}).map((v) => v[0]);
  return {
    met: verdicts.filter((v) => v === 'met').length,
    notMet: verdicts.filter((v) => v === 'not_met').length,
    total: verdicts.length,
  };
}

// ---------------- factory events ----------------

// What the factory does on its own, grouped for Reports › Nightly routine. Kinds
// are the event store's (`record_event` call sites); first prefix match wins.
export const EVENT_GROUPS: { id: string; label: TKey; hint: TKey; prefixes: string[] }[] = [
  { id: 'scan', label: 'eventGroup.scan', hint: 'eventGroup.scan.hint', prefixes: ['archbot.scan'] },
  { id: 'insights', label: 'eventGroup.insights', hint: 'eventGroup.insights.hint', prefixes: ['archbot.insights'] },
  { id: 'deep_dive', label: 'eventGroup.deep_dive', hint: 'eventGroup.deep_dive.hint', prefixes: ['archbot.deep_dive'] },
  { id: 'suggestion', label: 'eventGroup.suggestion', hint: 'eventGroup.suggestion.hint', prefixes: ['archbot.suggestion_'] },
  { id: 'observer', label: 'eventGroup.observer', hint: 'eventGroup.observer.hint', prefixes: ['archbot.observer'] },
  { id: 'knowledge', label: 'eventGroup.knowledge', hint: 'eventGroup.knowledge.hint', prefixes: ['archbot.knowledge'] },
  { id: 'rules', label: 'eventGroup.rules', hint: 'eventGroup.rules.hint', prefixes: ['archbot.rules_drafted', 'archbot.replay', 'archbot.learning_applied', 'archbot.harness_revision'] },
  { id: 'slack', label: 'eventGroup.slack', hint: 'eventGroup.slack.hint', prefixes: ['archbot.slack_notes'] },
  { id: 'pr_review', label: 'eventGroup.pr_review', hint: 'eventGroup.pr_review.hint', prefixes: ['archbot.pr_review'] },
  { id: 'ci_fix', label: 'eventGroup.ci_fix', hint: 'eventGroup.ci_fix.hint', prefixes: ['archbot.ci_fix'] },
  { id: 'merge', label: 'eventGroup.merge', hint: 'eventGroup.merge.hint', prefixes: ['archbot.merge_proposed'] },
  { id: 'deploy', label: 'eventGroup.deploy', hint: 'eventGroup.deploy.hint', prefixes: ['deploy.'] },
  { id: 'pr_opened', label: 'eventGroup.pr_opened', hint: 'eventGroup.pr_opened.hint', prefixes: ['archbot.pr_opened'] },
  { id: 'queue', label: 'eventGroup.queue', hint: 'eventGroup.queue.hint', prefixes: ['archbot.queued', 'archbot.dequeued'] },
  { id: 'limits', label: 'eventGroup.limits', hint: 'eventGroup.limits.hint', prefixes: ['archbot.limits'] },
  { id: 'analysis', label: 'eventGroup.analysis', hint: 'eventGroup.analysis.hint', prefixes: ['archbot.analysis.', 'archbot.analysis_failed'] },
  { id: 'gate', label: 'eventGroup.gate', hint: 'eventGroup.gate.hint', prefixes: ['archbot.gate_closed', 'archbot.escalated'] },
  { id: 'ui', label: 'eventGroup.ui', hint: 'eventGroup.ui.hint', prefixes: ['archbot.ui_'] },
  { id: 'pause', label: 'eventGroup.pause', hint: 'eventGroup.pause.hint', prefixes: ['archbot.pause', 'archbot.resume'] },
];

export function eventGroup(kind: string): string | null {
  return EVENT_GROUPS.find((g) => g.prefixes.some((p) => kind.startsWith(p)))?.id ?? null;
}

// Tone of an event kind in logs and matrices.
export function eventTone(kind: string): Tone {
  const k = kind.toLowerCase();
  if (k.includes('failed') || k.includes('error')) return 'danger';
  if (k.includes('ci_fix') || k.endsWith('.queued') || k.endsWith('.pause') || k.includes('ui_stop') || k.includes('escalated') || k.includes('gate_closed'))
    return 'warning';
  if (k.includes('pr_opened') || k.includes('verified') || k.includes('merge_proposed') || k.endsWith('.resume') || k.includes('suggestion_accepted'))
    return 'success';
  if (k.startsWith('archbot.')) return 'info';
  return 'neutral';
}

// Human label of an event kind (`eventKind.<kind>`); an unknown kind shows as-is.
export function eventLabel(kind: string): string {
  return tEnum('eventKind', kind);
}

export type EventNote = { text: string; href?: string };

const str = (v: unknown): string => (typeof v === 'string' ? v : '');
const num = (v: unknown): number => (typeof v === 'number' ? v : 0);

// What an event says in one line, from its kind's `detail` (else the PR it names).
export function eventNote(e: FactoryEvent): EventNote | null {
  const d = e.detail ?? {};
  switch (e.kind) {
    case 'archbot.plan_critic': {
      const text = translate('eventNote.critic', { verdict: tEnum('criticVerdict', str(d.verdict)), count: num(d.gaps) });
      return { text: d.revised ? `${text} · ${translate('eventNote.revised')}` : text };
    }
    case 'archbot.question_asked':
      return { text: translate('eventNote.questions', { count: num(d.count) }) };
    case 'archbot.approved':
      return d.origin ? { text: translate('eventNote.via', { origin: tEnum('conversation.origin', str(d.origin)) }) } : null;
    case 'archbot.ui_approve':
    case 'archbot.ui_message':
    case 'archbot.ui_stop':
    case 'archbot.ui_ask':
      return d.actor ? { text: str(d.actor) } : null;
    case 'archbot.queued':
    case 'archbot.blocked':
      return d.reason ? { text: str(d.reason) } : null;
    case 'archbot.dequeued':
      return { text: translate('eventNote.waited', { time: formatDuration(num(d.waited_seconds)) }) };
    case 'archbot.tests_written':
      return { text: translate('eventNote.tests', { visible: num(d.visible), held: num(d.held_back) }) };
    case 'archbot.escalated':
      return { text: `${tEnum('agents.role', str(d.role))} → ${str(d.model)}` };
    case 'archbot.analysis.technical':
      return d.url ? { text: translate('eventNote.page'), href: str(d.url) } : null;
    case 'archbot.ci_fix':
      return { text: translate(d.ok ? 'eventNote.ciFixed' : 'eventNote.ciNotFixed', { attempt: num(d.attempt) }) };
    case 'archbot.pr_review':
      return { text: translate('eventNote.review', { verdict: tEnum('verdict', str(d.verdict)), count: num(d.findings) }) };
  }
  return e.pr ? { text: e.pr.replace(/^https:\/\/github\.com\//, ''), href: e.pr } : null;
}

const byTime = (a: { ts: string }, b: { ts: string }) => new Date(a.ts).getTime() - new Date(b.ts).getTime();

// Around the approval gate: the planner's questions, the agent's blocks,
// the approvals, and the dashboard messages sent before the implementation
// started (feedback, answers). Oldest first.
const GATE_KINDS = new Set(['archbot.question_asked', 'archbot.blocked', 'archbot.approved', 'archbot.ui_approve']);

export function gateEvents(events: FactoryEvent[], runs: Run[]): FactoryEvent[] {
  const started = runs.find((r) => runStage(r.phase) === 'implement')?.ts;
  const before = (ts: string) => !started || new Date(ts).getTime() <= new Date(started).getTime();
  return events
    .filter((e) => GATE_KINDS.has(e.kind) || (e.kind === 'archbot.ui_message' && before(e.ts)))
    .sort(byTime);
}

// The tracker comments written while the planner's questions were open:
// from the first question (in `log`, gateEvents) to the approval, or now.
export function gateComments(comments: JobIssue['comments'], log: FactoryEvent[]): JobIssue['comments'] {
  const asked = log.find((e) => e.kind === 'archbot.question_asked')?.ts;
  if (!asked) return [];
  const approved = log.find((e) => e.kind === 'archbot.approved' || e.kind === 'archbot.ui_approve')?.ts;
  const from = new Date(asked).getTime();
  const to = approved ? new Date(approved).getTime() : Infinity;
  return comments.filter((c) => {
    const at = c.created_at ? new Date(c.created_at).getTime() : NaN;
    return at >= from && at <= to;
  });
}

// The comment the bot left on the issue when the PR opened: the first one naming it.
export function completionComment(comments: JobIssue['comments'], prUrl: string | null): JobIssue['comments'][number] | null {
  return prUrl ? (comments.find((c) => c.body.includes(prUrl)) ?? null) : null;
}

// ---------------- activity timeline ----------------

export type TimelineItem =
  | { kind: 'run'; at: string; run: Run }
  | { kind: 'verify'; at: string; round: VerifyRound }
  | { kind: 'event'; at: string; event: FactoryEvent }
  | { kind: 'comment'; at: string; user: string | null; body: string };

// Everything that happened on the job in time order: its agent runs, its
// verify rounds, the factory events and the tracker comments (the approvals
// among the events).
export function jobTimeline(runs: Run[], steps: Step[], events: FactoryEvent[], comments: JobIssue['comments']): TimelineItem[] {
  const items: TimelineItem[] = [
    ...runs.map((run): TimelineItem => ({ kind: 'run', at: run.ts, run })),
    ...verifyRounds(steps).flatMap((round): TimelineItem[] => (round.ts ? [{ kind: 'verify', at: round.ts, round }] : [])),
    ...events.map((event): TimelineItem => ({ kind: 'event', at: event.ts, event })),
    ...comments.flatMap((c): TimelineItem[] => (c.created_at ? [{ kind: 'comment', at: c.created_at, user: c.user, body: c.body }] : [])),
  ];
  return items.sort((a, b) => new Date(a.at).getTime() - new Date(b.at).getTime());
}

// ---------------- review findings ----------------

export type Finding = { lens: string; severity: string; location: string; statement: string };

// Reviewer output contract: `lens | severity | file:line | statement`, one
// per line. Lines that do not match keep their text as the statement.
export function parseFindings(text: string | null): Finding[] {
  if (!text) return [];
  return text
    .split('\n')
    .map((l) => l.trim().replace(/^[-*]\s*/, ''))
    .filter(Boolean)
    .map((line) => {
      const parts = line.split('|').map((p) => p.trim());
      if (parts.length >= 4) {
        return {
          lens: parts[0],
          severity: parts[1].toLowerCase(),
          location: parts[2],
          statement: parts.slice(3).join(' | '),
        };
      }
      return { lens: '', severity: '', location: '', statement: line };
    });
}

export function severityTone(sev: string): Tone {
  if (sev === 'high') return 'danger';
  if (sev === 'medium') return 'warning';
  return 'neutral';
}
