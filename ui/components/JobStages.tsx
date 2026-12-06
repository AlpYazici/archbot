'use client';

import { ChevronDown, TriangleAlert, X } from 'lucide-react';
import type { FactoryEvent, Job, JobDiff, JobIssue, Run, Step } from '@/lib/api';
import { tEnum, useT } from '@/lib/i18n';
import {
  completionComment,
  eventNote,
  gateComments,
  gateEvents,
  parseFindings,
  runStage,
  severityTone,
  stageSince,
  verifyRounds,
  type Stage,
  type VerifyRound,
} from '@/lib/pipeline';
import type { JobTab } from '@/lib/useHashRoute';
import type { Once } from '@/lib/useOnce';
import { cn, elapsed, formatDuration, formatUsd, verdictTone, type Tone } from '@/lib/utils';
import { Badge } from './ui/badge';
import {
  ClampedMarkdown,
  CommentLine,
  DataState,
  Disclosure,
  EmptyState,
  EventLine,
  ExtLink,
  Fact,
  ListBlock,
  Markdown,
  MonoViewer,
  Notice,
  PrStateBadge,
  QuestionList,
  RunLine,
  Section,
  ShowMore,
  StatusDot,
  TextButton,
  TimeAgo,
  TONE_FILL,
  TONE_TEXT,
} from './ui';

// The job page's stage strip and, under it, the detail of the stage picked
// on it: what that stage did, from the job, its agent runs, its factory
// events and its verify steps. The checks (verify, test integrity,
// dependencies, test writer, self-review, criteria) live here, in their
// stage — the Summary tab only counts them.

const BOX = 'overflow-x-auto rounded-lg border border-border bg-surface';

const STAGE_TONE: Record<Stage['state'], Tone> = {
  done: 'success',
  active: 'accent',
  error: 'danger',
  pending: 'neutral',
  skipped: 'neutral',
};

// Accent marks agent work; a job parked at the gate waits on a human.
function stageTone(s: Stage): Tone {
  return s.id === 'approval' && s.state === 'active' ? 'warning' : STAGE_TONE[s.state];
}

// One segment per stage (the set follows the job): a state bar and a label.
// A click opens the stage's detail under the strip; a second one closes it.
export function StageTrack({
  stages,
  selected,
  onSelect,
}: {
  stages: Stage[];
  selected: string | null;
  onSelect: (id: string | null) => void;
}) {
  const t = useT();
  return (
    <ol
      aria-label={t('job.stageTrack')}
      className="grid gap-3"
      style={{ gridTemplateColumns: `repeat(${stages.length}, minmax(0, 1fr))` }}
    >
      {stages.map((s) => {
        const gate = s.id === 'approval' && s.state === 'active';
        const tone = stageTone(s);
        const idle = s.state === 'pending' || s.state === 'skipped';
        const open = selected === s.id;
        return (
          <li key={s.id}>
            <button
              type="button"
              onClick={() => onSelect(open ? null : s.id)}
              aria-expanded={open}
              aria-controls={open ? 'stage-detail' : undefined}
              title={`${s.label}: ${tEnum('stageState', s.state)}`}
              className={cn(
                '-mx-1.5 block w-[calc(100%+12px)] rounded-md px-1.5 pb-1 pt-1.5 text-left transition-colors hover:bg-surface-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30',
                open && 'bg-surface-2'
              )}
            >
              <span
                className={cn('block h-1 rounded-full', idle ? 'bg-border' : TONE_FILL[tone], s.state === 'active' && !gate && 'live-pulse')}
              />
              <span
                className={cn(
                  'mt-1.5 flex items-center gap-1 text-[12px] font-medium',
                  idle ? 'text-subtle' : s.state === 'done' ? 'text-text' : TONE_TEXT[tone]
                )}
              >
                <span className={cn('truncate', s.state === 'skipped' && 'line-through decoration-border-strong')}>{s.label}</span>
                <ChevronDown className={cn('h-3 w-3 shrink-0 text-subtle transition-transform', open && 'rotate-180')} />
              </span>
              <span className="block h-4 truncate text-[11.5px] text-muted">
                {s.note ?? (gate ? t('job.waitingForYou') : s.state === 'active' ? t('job.running') : s.state === 'error' ? t('job.stoppedHere') : '')}
              </span>
            </button>
          </li>
        );
      })}
    </ol>
  );
}

// What every stage detail reads (loaded once by the job page).
export type StageInputs = {
  job: Job;
  steps: Step[];
  runs: Run[];
  events: FactoryEvent[];
  issue: Once<JobIssue>;
  pr: Once<JobDiff>;
  onTab: (tab: JobTab) => void;
};

type StageProps = StageInputs & { stage: Stage };

export function StageDetail({ onClose, ...p }: StageProps & { onClose: () => void }) {
  const t = useT();
  return (
    <section
      id="stage-detail"
      aria-label={p.stage.label}
      className="flex flex-col gap-5 rounded-lg border border-border bg-surface px-4 py-3.5"
    >
      <div className="flex items-center gap-2">
        <StatusDot tone={stageTone(p.stage)} />
        <h2 className="text-[13px] font-semibold text-text">{p.stage.label}</h2>
        <span className="text-[12px] text-muted">{tEnum('stageState', p.stage.state)}</span>
        <button
          type="button"
          onClick={onClose}
          aria-label={t('common.close')}
          title={t('common.close')}
          className="ml-auto rounded p-1 text-muted transition-colors hover:bg-surface-2 hover:text-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>
      <StageBody {...p} />
    </section>
  );
}

function StageBody(p: StageProps) {
  switch (p.stage.id) {
    case 'plan':
      return <PlanStage {...p} />;
    case 'approval':
      return <ApprovalStage {...p} />;
    case 'implement':
      return <ImplementStage {...p} />;
    case 'verify':
      return <VerifyStage {...p} />;
    case 'review':
      return <ReviewStage {...p} />;
    case 'pr':
      return <PrStage {...p} />;
  }
  return null;
}

const ofStage = (runs: Run[], id: string) => runs.filter((r) => runStage(r.phase) === id);

// The stage's agent runs, newest at the bottom, with their total time and cost.
function RunsSection({ runs, title }: { runs: Run[]; title?: string }) {
  const t = useT();
  if (!runs.length) return null;
  const cost = runs.reduce((n, r) => n + (r.cost_usd ?? 0), 0);
  const seconds = runs.reduce((n, r) => n + (r.duration_ms ?? 0), 0) / 1000;
  return (
    <Section
      title={title ?? t('stage.runs')}
      meta={t('stage.runsMeta', { count: runs.length, time: formatDuration(seconds), cost: formatUsd(cost) })}
    >
      <div className="flex flex-col divide-y divide-border/70 rounded-md border border-border px-3">
        <ShowMore items={runs} limit={8} from="end" className="py-1.5">
          {(shown) => shown.map((r) => <RunLine key={r.id} run={r} />)}
        </ShowMore>
      </div>
    </Section>
  );
}

// ---------------- plan ----------------

const CRITIC_TONE: Record<string, Tone> = { ok: 'success', gaps: 'warning', failed: 'danger' };

function PlanStage({ job, runs, events, issue, onTab }: StageProps) {
  const t = useT();
  const critic = events.find((e) => e.kind === 'archbot.plan_critic');
  const note = critic ? eventNote(critic) : null;
  const written = events.find((e) => e.kind === 'archbot.analysis.technical')?.detail?.url;
  const analysis = issue.data?.technical_analysis_url ?? (typeof written === 'string' ? written : null);
  return (
    <>
      <dl className="flex flex-col">
        <Fact label={t('stage.plan.critic')}>
          {critic && note ? (
            <span className="inline-flex items-center gap-2">
              <StatusDot tone={CRITIC_TONE[String(critic.detail?.verdict)] ?? 'neutral'} />
              {note.text}
              <TimeAgo iso={critic.ts} className="text-subtle" />
            </span>
          ) : (
            <span className="text-subtle">{t('stage.plan.noCritic')}</span>
          )}
        </Fact>
        {job.has_issue && (
          <Fact label={t('jobPanel.technicalAnalysis')}>
            {analysis ? (
              <ExtLink href={analysis}>{t('jobPanel.open')}</ExtLink>
            ) : (
              <span className="text-subtle">{issue.loading ? '…' : '—'}</span>
            )}
          </Fact>
        )}
      </dl>
      <Section
        title={t('jobPanel.plan')}
        actions={job.plan_text ? <TextButton onClick={() => onTab('plan')}>{t('stage.openPlanTab')}</TextButton> : undefined}
      >
        {job.plan_text ? (
          <ClampedMarkdown text={job.plan_text} lines={10} />
        ) : (
          <EmptyState className="items-start px-0 py-2 text-left" title={t('jobPanel.noPlan')} hint={t('jobPanel.noPlanHint')} />
        )}
      </Section>
      <RunsSection runs={ofStage(runs, 'plan')} />
    </>
  );
}

// ---------------- approval ----------------

function ApprovalStage({ job, stage, runs, events, issue }: StageProps) {
  const t = useT();
  const gate = job.phase === 'awaiting_approval';
  const log = gateEvents(events, runs);
  const newest = [...log].reverse();
  const approved =
    newest.find((e) => e.kind === 'archbot.approved') ?? newest.find((e) => e.kind === 'archbot.ui_approve');
  const commentId = approved?.detail?.comment_id;
  const comment = commentId ? issue.data?.comments.find((c) => c.id === commentId) : undefined;
  // The issue's comments while the questions were open (answers, re-plans), the approving one aside.
  const answers = gateComments(issue.data?.comments ?? [], log).filter((c) => c !== comment);
  const via = approved
    ? approved.kind === 'archbot.approved'
      ? tEnum('conversation.origin', String(approved.detail?.origin ?? ''))
      : String(approved.detail?.actor ?? '')
    : '';
  const decision = gate
    ? t('stage.approval.waiting', { time: elapsed(stageSince(job)) })
    : comment?.user
      ? t('stage.approval.approvedBy', { who: comment.user })
      : approved
        ? t('stage.approval.approvedVia', { origin: via })
        : job.human_approved
          ? t('stage.approval.approved')
          : stage.state === 'done'
            ? t('stage.approval.auto')
            : stage.state === 'skipped'
              ? t('stage.approval.skipped')
              : stage.state === 'error'
                ? t('job.stoppedHere')
                : t('stage.approval.notYet');
  return (
    <>
      <dl className="flex flex-col">
        <Fact label={t('stage.approval.decision')} wrap>
          {decision}
          {approved && !gate && (
            <>
              {' · '}
              <TimeAgo iso={approved.ts} className="text-muted" />
            </>
          )}
        </Fact>
      </dl>
      {comment && (
        <Section title={t('stage.approval.comment')}>
          <div className="rounded-md border border-border px-3">
            <CommentLine user={comment.user} at={comment.created_at} body={comment.body} />
          </div>
        </Section>
      )}
      {job.questions.length > 0 && (
        <Section title={t('jobPanel.questions')} meta={job.questions.length} tone="warning">
          <QuestionList questions={job.questions} />
        </Section>
      )}
      <Section title={t('stage.approval.log')} meta={log.length || undefined}>
        {log.length > 0 ? (
          <div className="flex flex-col divide-y divide-border/70 rounded-md border border-border px-3">
            <ShowMore items={log} limit={10} from="end" className="py-1.5">
              {(shown) => shown.map((e) => <EventLine key={e.id} event={e} />)}
            </ShowMore>
          </div>
        ) : (
          <p className="text-[12px] text-muted">{t('stage.approval.noLog')}</p>
        )}
      </Section>
      {answers.length > 0 && (
        <Section title={t('stage.approval.answers')} meta={answers.length}>
          <div className="flex flex-col divide-y divide-border/70 rounded-md border border-border px-3">
            <ShowMore items={answers} limit={6} from="end" className="py-1.5">
              {(shown) => shown.map((c) => <CommentLine key={c.id} user={c.user} at={c.created_at} body={c.body} />)}
            </ShowMore>
          </div>
        </Section>
      )}
    </>
  );
}

// ---------------- implement ----------------

function ImplementStage({ job, runs, onTab }: StageProps) {
  const t = useT();
  return (
    <>
      <RunsSection runs={ofStage(runs, 'implement')} />
      {job.changed_files.length > 0 ? (
        <div className="flex flex-col gap-2">
          <ListBlock title={t('stage.implement.files')} items={job.changed_files} limit={12} />
          <TextButton onClick={() => onTab('changes')}>{t('stage.openChanges')}</TextButton>
        </div>
      ) : (
        <p className="text-[12px] text-muted">{t('stage.implement.noFiles')}</p>
      )}
      {job.summary && (
        <Section title={t('jobPanel.agentSummary')}>
          <ClampedMarkdown text={job.summary} lines={6} />
        </Section>
      )}
    </>
  );
}

// ---------------- verify ----------------

function VerifyStage({ job, steps, runs }: StageProps) {
  const t = useT();
  const rounds = verifyRounds(steps);
  const fixes = t('jobPanel.fixRounds', { count: job.verify_attempts });
  return (
    <>
      <Section
        title={t('stage.verify.commands')}
        tone={job.verify_failed ? 'danger' : rounds.length ? 'success' : undefined}
        actions={
          <span className="text-[12px] text-muted">
            {job.verify_failed
              ? t('jobPanel.failingAfter', { rounds: fixes })
              : job.verify_attempts > 0
                ? t('jobPanel.greenAfter', { rounds: fixes })
                : t('jobPanel.noFixRounds')}
          </span>
        }
      >
        <p className="text-[12px] text-muted">{t('jobPanel.verifyNote')}</p>
        {rounds.length > 0 ? <VerifyRounds rounds={rounds} /> : <p className="text-[12px] text-muted">{t('stage.verify.none')}</p>}
        {job.verify_failed && <MonoViewer text={job.verify_failed} maxHeight="max-h-[320px]" title={t('jobPanel.verifyOutput')} />}
        {job.verify_preexisting && (
          <MonoViewer text={job.verify_preexisting} maxHeight="max-h-[320px]" title={t('jobPanel.preexistingOutput')} />
        )}
      </Section>
      <RunsSection runs={ofStage(runs, 'verify')} title={t('stage.verify.fixRuns')} />
      <IntegritySection job={job} />
      <DependencySection job={job} />
      <TesterSection job={job} />
      {job.test_files.length > 0 && <ListBlock title={t('jobPanel.testFilesInDiff')} items={job.test_files} limit={12} />}
    </>
  );
}

// Each round of the verify commands (the last three until "show earlier"):
// per command its result, "failing before this change", a flake re-run and
// its wall time.
function VerifyRounds({ rounds }: { rounds: VerifyRound[] }) {
  const t = useT();
  return (
    <div className="flex flex-col gap-3">
      <ShowMore items={rounds} limit={3} from="end">
        {(shown) =>
          shown.map((r, i) => (
            <div key={i} className="overflow-hidden rounded-md border border-border">
              <h4 className="label flex items-center gap-2 border-b border-border bg-surface-2 px-3 py-1.5">
                {t('stage.verify.round', { attempt: r.attempt, max: r.max })}
                {r.ts && <TimeAgo iso={r.ts} className="ml-auto text-subtle" />}
              </h4>
              <ul className="text-[12px]">
                {r.checks.map((c, j) => (
                  <li key={j} className="flex items-center gap-2 border-b border-border/60 px-3 py-1.5 last:border-0">
                    <StatusDot tone={c.ok ? 'success' : c.preexisting ? 'warning' : 'danger'} />
                    <code className="min-w-0 flex-1 break-all font-mono text-[11.5px] text-text">{c.cmd}</code>
                    {c.preexisting && <Badge tone="warning">{t('jobPanel.preexisting')}</Badge>}
                    {c.runs > 1 && (
                      <Badge tone="outline" title={t('stage.verify.rerunTitle')}>
                        {c.ok ? t('stage.verify.flaky') : t('stage.verify.rerun', { count: c.runs })}
                      </Badge>
                    )}
                    {c.seconds ? <span className="shrink-0 tabular-nums text-muted">{formatDuration(c.seconds)}</span> : null}
                  </li>
                ))}
              </ul>
            </div>
          ))
        }
      </ShowMore>
    </div>
  );
}

// The stamp's flags and the existing tests that fail with the change; only
// when there are any.
function IntegritySection({ job }: { job: Job }) {
  const t = useT();
  const flags = job.test_integrity;
  if (!flags.length && !job.base_tests_failed) return null;
  return (
    <Section title={t('jobPanel.integrity')} meta={flags.length || undefined} tone="warning">
      <p className="text-[12px] text-muted">{t('jobPanel.integrityNote')}</p>
      {flags.length > 0 && (
        <ListBlock
          title={t('jobPanel.integrityFlags')}
          mono={false}
          limit={12}
          items={flags.map((f) => (
            <span className="flex items-baseline gap-2">
              <TriangleAlert className="h-3.5 w-3.5 shrink-0 self-center text-warning" />
              <span className="shrink-0 font-medium text-text">{tEnum('integrity', f.kind)}</span>
              <span className="font-mono text-[11.5px] text-muted">{f.path}</span>
              {f.detail && <span className="text-muted">{f.detail}</span>}
            </span>
          ))}
        />
      )}
      {job.base_tests_failed && <MonoViewer text={job.base_tests_failed} maxHeight="max-h-[320px]" title={t('jobPanel.baseTestsOutput')} />}
    </Section>
  );
}

// The dependency changes computed from the change's manifests and
// lockfiles; only when there are any.
function DependencySection({ job }: { job: Job }) {
  const t = useT();
  const deps = job.dependency_changes;
  if (!deps.length) return null;
  return (
    <Section title={t('jobPanel.dependencies')} meta={deps.length} tone="warning">
      <p className="text-[12px] text-muted">{t('jobPanel.dependenciesNote')}</p>
      <ListBlock
        title={t('jobPanel.dependencyChanges')}
        mono={false}
        limit={12}
        items={deps.map((d) => {
          // A dependency as `name@spec`, as on the PR.
          const pin = (spec: string) => (spec ? `${d.name}@${spec}` : d.name);
          return (
            <span className="flex items-baseline gap-2">
              <span className="shrink-0 font-medium text-text">{tEnum('dependency', d.kind)}</span>
              {d.name && (
                <span className="font-mono text-[11.5px] text-text">
                  {d.kind === 'changed' ? `${pin(d.old)} → ${pin(d.spec)}` : pin(d.spec)}
                </span>
              )}
              <span className="font-mono text-[11.5px] text-muted">{d.path}</span>
            </span>
          );
        })}
      />
    </Section>
  );
}

// The separate test writer's files (visible / held back) and the held-back
// tests' failures; only when a test writer ran.
function TesterSection({ job }: { job: Job }) {
  const t = useT();
  if (!job.tester_commit && !job.tester_files.length && !job.hidden_tests.length) return null;
  return (
    <Section
      title={t('jobPanel.tester')}
      meta={job.tester_commit ? <span className="font-mono">{job.tester_commit.slice(0, 7)}</span> : undefined}
      tone={job.hidden_tests_failed ? 'danger' : undefined}
    >
      <p className="text-[12px] text-muted">{t('jobPanel.testerNote')}</p>
      <div className="grid gap-3 md:grid-cols-2">
        <ListBlock title={t('jobPanel.testerVisible')} items={job.tester_files} limit={12} />
        <ListBlock
          title={t('jobPanel.testerHeld')}
          limit={12}
          items={job.hidden_tests.map((p) =>
            job.hidden_renamed[p] ? (
              <span className="flex flex-col gap-0.5">
                <span>{p}</span>
                <span className="font-sans text-[12px] text-warning">{t('jobPanel.heldRenamed', { path: job.hidden_renamed[p] })}</span>
              </span>
            ) : (
              p
            ),
          )}
        />
      </div>
      {job.hidden_tests_failed && <MonoViewer text={job.hidden_tests_failed} maxHeight="max-h-[320px]" title={t('jobPanel.heldFailing')} />}
    </Section>
  );
}

// ---------------- review ----------------

function ReviewStage({ job, runs }: StageProps) {
  return (
    <>
      <ReviewSection job={job} />
      <CriteriaSection job={job} />
      <RunsSection runs={ofStage(runs, 'review')} />
    </>
  );
}

function ReviewSection({ job }: { job: Job }) {
  const t = useT();
  const findings = parseFindings(job.review_findings);
  const refuted = job.review_refuted;
  return (
    <Section
      title={t('jobPanel.selfReview')}
      meta={findings.length ? t('jobPanel.unresolved', { count: findings.length }) : undefined}
      actions={
        job.review_verdict ? (
          <Badge tone={verdictTone(job.review_verdict)}>{tEnum('verdict', job.review_verdict)}</Badge>
        ) : (
          <span className="label text-subtle">{t('jobPanel.notRun')}</span>
        )
      }
    >
      {job.not_reviewed && (
        <Notice tone="warning" title={t('jobPanel.notReviewed')} text={job.not_reviewed} hint={t('jobPanel.notReviewedHint')} />
      )}
      {(job.review_found > 0 || refuted.length > 0) && (
        <p className="text-[12px] tabular-nums text-muted">
          {t('jobPanel.reviewCounts', { found: job.review_found, fixed: job.review_fixed, refuted: refuted.length })}
          {' · '}
          {t('stage.review.open', { count: findings.length })}
        </p>
      )}
      {findings.length === 0 ? (
        !job.not_reviewed && (
          <p className="text-[12px] text-muted">
            {t(job.review_verdict ? 'jobPanel.noFindings' : 'jobPanel.reviewNotRun')} {t('jobPanel.reviewHint')}
          </p>
        )
      ) : (
        <div className={BOX}>
          <table className="w-full min-w-[560px] text-[12px]">
            <thead>
              <tr>
                <th className="th">{t('jobPanel.col.severity')}</th>
                <th className="th">{t('jobPanel.col.lens')}</th>
                <th className="th">{t('jobPanel.col.location')}</th>
                <th className="th">{t('jobPanel.col.finding')}</th>
              </tr>
            </thead>
            <tbody>
              {findings.map((f, i) => (
                <tr key={i} className="hover:bg-surface-2">
                  <td className="td">{f.severity ? <Badge tone={severityTone(f.severity)}>{tEnum('severity', f.severity)}</Badge> : '—'}</td>
                  <td className="td capitalize text-muted">{f.lens || '—'}</td>
                  <td className="td break-all font-mono text-[11px] text-muted">{f.location || '—'}</td>
                  <td className="td text-text">{f.statement}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {refuted.length > 0 && (
        <Disclosure title={t('jobPanel.refuted')} meta={refuted.length}>
          <ul className="-mx-4 -my-3 text-[12px]">
            {refuted.map(([line, reason], i) => {
              const [f] = parseFindings(line);
              return (
                <li key={i} className="flex flex-col gap-0.5 border-t border-border/60 px-4 py-2 first:border-0">
                  <span className="break-words text-text">
                    {f?.location && <span className="mr-2 break-all font-mono text-[11px] text-muted">{f.location}</span>}
                    {f?.statement ?? line}
                  </span>
                  <span className="break-words text-muted">{t('jobPanel.refutedReason', { reason })}</span>
                </li>
              );
            })}
          </ul>
        </Disclosure>
      )}
    </Section>
  );
}

function CriteriaSection({ job }: { job: Job }) {
  const t = useT();
  const ids = job.criteria_ids;
  const covered = new Set(job.criteria_covered);
  // Every criterion the job knows about, with a verdict or not.
  const all = Array.from(new Set([...ids, ...Object.keys(job.criteria_verdicts ?? {})]));
  return (
    <Section
      title={t('jobPanel.criteria')}
      meta={ids.length ? t('jobPanel.tested', { tested: ids.filter((i) => covered.has(i)).length, total: ids.length }) : undefined}
      actions={
        job.criteria_verdict ? (
          <Badge tone={verdictTone(job.criteria_verdict)}>{tEnum('verdict', job.criteria_verdict)}</Badge>
        ) : (
          <span className="label text-subtle">{t('jobPanel.noVerdict')}</span>
        )
      }
    >
      {all.length === 0 ? (
        <p className="text-[12px] text-muted">
          {t('jobPanel.noCriteria')} {t('jobPanel.noCriteriaHint')}
        </p>
      ) : (
        <div className={BOX}>
          <table className="w-full min-w-[560px] text-[12px]">
            <thead>
              <tr>
                <th className="th">{t('jobPanel.col.criterion')}</th>
                <th className="th">{t('jobPanel.col.verdict')}</th>
                <th className="th">{t('jobPanel.col.test')}</th>
                <th className="th">{t('jobPanel.col.evidence')}</th>
              </tr>
            </thead>
            <tbody>
              {all.map((id) => {
                const [verdict, evidence] = job.criteria_verdicts?.[id] ?? [];
                return (
                  <tr key={id} className="hover:bg-surface-2">
                    <td className="td whitespace-nowrap font-mono text-[11.5px] font-medium">{id}</td>
                    <td className="td">{verdict ? <Badge tone={verdictTone(verdict)}>{tEnum('verdict', verdict)}</Badge> : <span className="text-subtle">—</span>}</td>
                    <td className="td">{covered.has(id) ? <Badge tone="success">{t('jobPanel.testedBadge')}</Badge> : <span className="text-subtle">—</span>}</td>
                    <td className="td whitespace-pre-wrap break-words text-muted">{evidence || '—'}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </Section>
  );
}

// ---------------- pull request ----------------

function PrStage({ job, events, issue, pr }: StageProps) {
  const t = useT();
  const url = job.pr_url;
  if (!url) {
    return <EmptyState className="items-start px-0 py-2 text-left" title={t('jobPanel.noPrYet')} hint={t('jobPanel.noPrYetHint')} />;
  }
  const opened = events.find((e) => e.kind === 'archbot.pr_opened');
  const done = completionComment(issue.data?.comments ?? [], url);
  return (
    <>
      <dl className="flex flex-col">
        <Fact label={t('job.prop.pr')}>
          <span className="inline-flex items-center gap-2">
            <ExtLink href={url} className="font-mono text-[12px]">
              {pr.data?.number ? `#${pr.data.number}` : t('job.pullRequest')}
            </ExtLink>
            <PrStateBadge state={pr.data?.state} draft={pr.data?.draft} />
            {pr.data?.title && <span className="truncate text-muted">{pr.data.title}</span>}
          </span>
        </Fact>
        {job.branch && (
          <Fact label={t('job.prop.branch')} title={job.branch}>
            <span className="font-mono text-[12px]">{t('job.branchTo', { branch: job.branch, target: job.pr_base ?? job.base_branch })}</span>
          </Fact>
        )}
        {opened && (
          <Fact label={t('stage.pr.opened')}>
            <TimeAgo iso={opened.ts} />
          </Fact>
        )}
      </dl>
      {done && (
        <Section title={t('stage.pr.completion')}>
          <div className="rounded-md border border-border px-3">
            <CommentLine user={done.user} at={done.created_at} body={done.body} lines={10} />
          </div>
        </Section>
      )}
      <PrDescription pr={pr} />
    </>
  );
}

// The PR's description from GitHub, collapsed (long; it renders once opened).
export function PrDescription({ pr }: { pr: Once<JobDiff> }) {
  const t = useT();
  return (
    <Disclosure title={t('jobPanel.prDescription')} meta={pr.data?.title ?? undefined}>
      <DataState
        loading={pr.loading || (!pr.data && !pr.error)}
        error={pr.error}
        empty={!pr.data?.body}
        emptyTitle={t('jobPanel.noPrBody')}
      >
        <Markdown text={pr.data?.body ?? ''} />
      </DataState>
    </Disclosure>
  );
}
