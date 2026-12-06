'use client';

import { useMemo, useState } from 'react';
import { api, type FactoryEvent, type Job, type JobDiff, type JobIssue, type Run, type Step } from '@/lib/api';
import { formatNumber, tEnum, useT } from '@/lib/i18n';
import {
  criteriaCount,
  isLive,
  jobKind,
  jobTimeline,
  parseFindings,
  verifyRounds,
  verifySummary,
  type TimelineItem,
  type VerifyRound,
} from '@/lib/pipeline';
import type { ConversationState } from '@/lib/useConversation';
import type { Once } from '@/lib/useOnce';
import type { Live } from '@/lib/useLiveFetch';
import { compactNumber, formatDuration, formatUsd, phaseLabel, phaseTone, riskTone, verdictTone } from '@/lib/utils';
import { Composer, Conversation } from './Conversation';
import { DiffView } from './DiffView';
import { PrDescription } from './JobStages';
import { RunContext } from './RunDetails';
import {
  Callout,
  ClampedMarkdown,
  CommentLine,
  DataState,
  Disclosure,
  EmptyState,
  ErrorBanner,
  EventLine,
  ExtLink,
  Fact,
  HairGrid,
  ListBlock,
  Markdown,
  Notice,
  QuestionList,
  RunLine,
  Section,
  Segmented,
  ShowMore,
  Spinner,
  StatTile,
  StatusDot,
  TimeAgo,
} from './ui';

// The job page's tabs. The tracker issue and the PR (description + diff) are
// external lookups the page loads once and hands to the tabs that show them;
// so are its runs, its events and its conversation (that one only once the
// Conversation tab is opened).

// ---------------- summary ----------------

// The job at a glance: its KPIs, why it is high-risk, where the work sits,
// the agent's summary; the issue text and the PR description collapsed.
// What each stage did is in its detail under the stage strip.
export function SummaryTab({
  job,
  steps,
  issue,
  pr,
}: {
  job: Job;
  steps: Step[];
  issue: Once<JobIssue>;
  pr: Once<JobDiff>;
}) {
  const t = useT();
  // A loop run has no issue, PR or checks (the job page shows no stage track for it).
  const loop = jobKind(job) === 'insight';
  return (
    <div className="flex flex-col gap-6">
      {job.blocked && <Notice tone="warning" title={t('jobPanel.blocked')} text={job.blocked} hint={t('jobPanel.blockedHint')} />}
      {job.stuck && <Notice tone="danger" title={t('jobPanel.stuck')} text={job.stuck} hint={t('jobPanel.stuckHint')} />}
      <KpiRow job={job} steps={steps} pr={pr.data} loop={loop} />
      {job.risk_paths.length > 0 && (job.risk_class === 'high' || !job.risk_class) && <RiskReason job={job} />}
      {job.has_issue && <IssueContext job={job} issue={issue} />}
      {loop && <EmptyState className="items-start px-0 py-2 text-left" title={t('jobPanel.loopRun')} hint={t('jobPanel.loopRunHint')} />}
      {job.summary && (
        <Section title={t('jobPanel.agentSummary')}>
          <ClampedMarkdown text={job.summary} lines={6} />
        </Section>
      )}
      {job.has_issue && <IssueText issue={issue} />}
      {!loop && job.pr_url && <PrDescription pr={pr} />}
    </div>
  );
}

// One row of the job's numbers, each computed from the job: status, the last
// verify round, the criteria verdicts, the review, the diff, agent time,
// cost and the risk class.
function KpiRow({ job, steps, pr, loop }: { job: Job; steps: Step[]; pr: JobDiff | null; loop: boolean }) {
  const t = useT();
  const u = job.usage_total;
  const status = (
    <StatTile compact label={t('job.prop.status')} value={phaseLabel(job.phase)} tone={phaseTone(job.phase)} hint={<TimeAgo iso={job.updated_at} />} />
  );
  const time = (
    <StatTile
      compact
      label={t('kpi.agentTime')}
      value={u.duration_ms ? formatDuration(u.duration_ms / 1000) : '—'}
      hint={t('status.runsShort', { count: u.runs })}
    />
  );
  const cost = (
    <StatTile
      compact
      label={t('job.prop.cost')}
      value={formatUsd(u.cost_usd)}
      hint={t('kpi.tokens', { tokensIn: compactNumber(u.tokens_in), tokensOut: compactNumber(u.tokens_out) })}
    />
  );
  if (loop) {
    return (
      <HairGrid className="grid-cols-3">
        {status}
        {time}
        {cost}
      </HairGrid>
    );
  }
  const v = verifySummary(verifyRounds(steps));
  const c = criteriaCount(job);
  const open = parseFindings(job.review_findings).length;
  const files = pr?.changed_files ?? job.changed_files.length;
  const verifyHint = !v
    ? t('kpi.verifyNone')
    : v.failed
      ? t('kpi.failing', { count: v.failed })
      : v.preexisting
        ? t('kpi.preexisting', { count: v.preexisting })
        : job.verify_attempts > 0
          ? `${t('kpi.passed')} · ${t('stage.fixNote', { count: job.verify_attempts })}`
          : t('kpi.passed');
  return (
    <HairGrid className="grid-cols-2 sm:grid-cols-4 2xl:grid-cols-8">
      {status}
      <StatTile
        compact
        label={t('jobPanel.verify')}
        value={v ? `${v.passed}/${v.total}` : '—'}
        tone={job.verify_failed || v?.failed ? 'danger' : v ? 'success' : undefined}
        hint={verifyHint}
      />
      <StatTile
        compact
        label={t('kpi.criteria')}
        value={c.total ? `${c.met}/${c.total}` : '—'}
        tone={!c.total ? undefined : c.notMet ? 'danger' : c.met === c.total ? 'success' : 'warning'}
        hint={
          c.total
            ? t('kpi.met')
            : job.criteria_ids.length
              ? t('kpi.criteriaPending', { count: job.criteria_ids.length })
              : t('kpi.noCriteria')
        }
      />
      <StatTile
        compact
        label={t('jobPanel.review')}
        value={job.not_reviewed ? t('jobPanel.notReviewed') : job.review_verdict ? tEnum('verdict', job.review_verdict) : '—'}
        tone={job.not_reviewed ? 'warning' : job.review_verdict ? verdictTone(job.review_verdict) : undefined}
        hint={job.review_verdict || job.not_reviewed ? t('kpi.openFindings', { count: open }) : t('jobPanel.notRun')}
      />
      <StatTile
        compact
        label={t('job.prop.diff')}
        value={job.diff_lines != null ? `±${formatNumber(job.diff_lines)}` : '—'}
        hint={t('kpi.files', { count: files })}
      />
      {time}
      {cost}
      <StatTile
        compact
        label={t('job.prop.risk')}
        value={job.risk_class ? tEnum('risk', job.risk_class) : '—'}
        tone={job.risk_class ? riskTone(job.risk_class) : undefined}
        hint={job.risk_paths[0]}
        title={job.risk_paths.join('\n') || undefined}
      />
    </HairGrid>
  );
}

// Why the job is high-risk: the paths the project's policy marks so (the
// change's, or the plan's before there is a change).
function RiskReason({ job }: { job: Job }) {
  const t = useT();
  const shown = job.risk_paths.slice(0, 8);
  return (
    <Callout tone="danger" className="flex flex-col gap-1.5 px-4 py-3">
      <span className="font-semibold">{t(job.risk_class ? 'kpi.riskWhy' : 'kpi.riskWhyPlan')}</span>
      <span className="flex flex-wrap items-center gap-1.5">
        {shown.map((p) => (
          <code key={p} className="rounded border border-danger/20 bg-surface px-1 font-mono text-[11.5px] text-text">
            {p}
          </code>
        ))}
        {job.risk_paths.length > shown.length && (
          <span className="text-[12px] text-muted">{t('kpi.riskMore', { count: job.risk_paths.length - shown.length })}</span>
        )}
      </span>
      <span className="text-[12px] text-muted">{t('kpi.riskHint')}</span>
    </Callout>
  );
}

// Where the work sits: the tracker issue, its parent and the parent's other
// sub-tasks, the analysis pages and the acceptance criteria the job delivers.
// The job's own facts show at once; the issue's fill in when it loads.
function IssueContext({ job, issue }: { job: Job; issue: Once<JobIssue> }) {
  const t = useT();
  const d = issue.data;
  const waiting = issue.loading || (!d && !issue.error);
  const none = <span className="text-subtle">{waiting ? '…' : '—'}</span>;
  const link = (ref: { identifier: string; title: string; url: string | null }) =>
    ref.url ? <ExtLink href={ref.url}>{`${ref.identifier} · ${ref.title}`}</ExtLink> : `${ref.identifier} · ${ref.title}`;
  return (
    <Section title={t('jobPanel.context')} actions={waiting ? <Spinner /> : undefined}>
      <dl className="flex flex-col">
        <Fact label={t('jobPanel.issue')}>
          {job.issue_url ? <ExtLink href={job.issue_url}>{`${job.issue_identifier} · ${job.title}`}</ExtLink> : job.issue_identifier}
        </Fact>
        <Fact label={t('jobPanel.parent')}>{d?.parent ? link(d.parent) : none}</Fact>
        {d && d.siblings.length > 0 && (
          <Fact label={t('jobPanel.siblings')} wrap>
            <span className="flex flex-col gap-0.5">
              <ShowMore items={d.siblings} limit={6}>
                {(shown) =>
                  shown.map((s) => (
                    <span key={s.identifier}>
                      {link(s)}
                      {s.state && <span className="text-subtle">{` · ${s.state}`}</span>}
                    </span>
                  ))
                }
              </ShowMore>
            </span>
          </Fact>
        )}
        <Fact label={t('jobPanel.businessAnalysis')}>
          {d?.business_analysis_url ? <ExtLink href={d.business_analysis_url}>{t('jobPanel.open')}</ExtLink> : none}
        </Fact>
        <Fact label={t('jobPanel.technicalAnalysis')}>
          {d?.technical_analysis_url ? <ExtLink href={d.technical_analysis_url}>{t('jobPanel.open')}</ExtLink> : none}
        </Fact>
        <Fact label={t('jobPanel.criteria')}>
          {job.criteria_ids.length > 0 ? job.criteria_ids.join(', ') : <span className="text-subtle">—</span>}
        </Fact>
      </dl>
      {issue.error && <ErrorBanner compact message={issue.error} />}
    </Section>
  );
}

// The tracker issue's text, collapsed; its state and labels on the header.
function IssueText({ issue }: { issue: Once<JobIssue> }) {
  const t = useT();
  const d = issue.data;
  return (
    <Disclosure title={t('jobPanel.issueText')} meta={d ? [d.state, ...d.labels].filter(Boolean).join(' · ') : undefined}>
      <DataState loading={issue.loading || (!d && !issue.error)} error={issue.error} empty={false}>
        {d?.description ? <Markdown text={d.description} /> : <p className="text-[12.5px] text-muted">{t('jobPanel.noDescription')}</p>}
      </DataState>
    </Disclosure>
  );
}

// ---------------- plan ----------------

export function PlanTab({ job }: { job: Job }) {
  const t = useT();
  return (
    <div className="flex flex-col gap-8">
      {job.questions.length > 0 && (
        <Section title={t('jobPanel.questions')} meta={job.questions.length} tone="warning">
          <QuestionList questions={job.questions} />
          <p className="text-[12px] text-muted">{t('jobPanel.questionsHint')}</p>
        </Section>
      )}
      <Section title={t('jobPanel.plan')}>
        {job.plan_text ? (
          <Markdown text={job.plan_text} />
        ) : (
          <EmptyState className="items-start px-0 py-2 text-left" title={t('jobPanel.noPlan')} hint={t('jobPanel.noPlanHint')} />
        )}
      </Section>
    </div>
  );
}

// ---------------- changes ----------------

export function ChangesTab({ job, pr }: { job: Job; pr: Once<JobDiff> }) {
  const t = useT();
  if (!job.pr_url)
    return (
      <div className="flex flex-col gap-4">
        <EmptyState className="py-12" title={t('jobPanel.noPrYet')} hint={t('jobPanel.noDiffHint')} />
        {job.changed_files.length > 0 && <ListBlock title={t('jobPanel.worktreeFiles')} items={job.changed_files} limit={30} />}
      </div>
    );
  return (
    <DataState loading={pr.loading || (!pr.data && !pr.error)} error={pr.error} empty={false}>
      {pr.data && <DiffView diff={pr.data} />}
    </DataState>
  );
}

// ---------------- activity ----------------

// One verify round on a line: how many commands passed and which failed.
function VerifyLine({ round }: { round: VerifyRound }) {
  const t = useT();
  const failed = round.checks.filter((c) => !c.ok && !c.preexisting);
  const passed = round.checks.filter((c) => c.ok).length;
  return (
    <div className="flex min-w-0 items-center gap-2 py-1.5 text-[12px]">
      <StatusDot tone={failed.length ? 'danger' : 'success'} />
      <span className="shrink-0 font-medium text-text">{t('stage.verify')}</span>
      <span className="shrink-0 text-muted">{t('stage.verify.round', { attempt: round.attempt, max: round.max })}</span>
      <span className="min-w-0 truncate text-muted" title={round.checks.map((c) => `${c.ok ? '✓' : '✗'} ${c.cmd}`).join('\n')}>
        {t('kpi.passedOf', { passed, total: round.checks.length })}
        {failed.length > 0 && ` · ${failed.map((c) => c.cmd).join(', ')}`}
      </span>
      {round.ts && <TimeAgo iso={round.ts} className="ml-auto shrink-0 text-subtle" />}
    </div>
  );
}

function TimelineRow({ item }: { item: TimelineItem }) {
  if (item.kind === 'run') return <RunLine run={item.run} />;
  if (item.kind === 'verify') return <VerifyLine round={item.round} />;
  if (item.kind === 'event') return <EventLine event={item.event} />;
  return <CommentLine user={item.user} at={item.at} body={item.body} />;
}

// Everything that happened on the job in time order — agent runs, verify
// rounds, factory events (approvals among them), tracker comments — the
// latest 60 until "show earlier". What an agent said step by step is the
// Conversation tab.
export function ActivityTab({
  steps,
  runs,
  events,
  issue,
}: {
  steps: Step[];
  runs: Live<Run[]>;
  events: Live<FactoryEvent[]>;
  issue: Once<JobIssue>;
}) {
  const t = useT();
  const feed = useMemo(
    () => jobTimeline(runs.data ?? [], steps, events.data ?? [], issue.data?.comments ?? []),
    [runs.data, steps, events.data, issue.data]
  );
  return (
    <Section title={t('jobPanel.activity')} meta={feed.length || undefined} actions={issue.loading ? <Spinner /> : undefined}>
      <DataState
        loading={(runs.loading || events.loading) && feed.length === 0}
        error={feed.length ? null : (events.error ?? runs.error)}
        empty={feed.length === 0}
        emptyTitle={t('jobPanel.noActivity')}
      >
        <div className="flex flex-col gap-2">
          <ShowMore items={feed} limit={60} from="end">
            {(shown) => (
              <ol className="flex flex-col divide-y divide-border/70 rounded-lg border border-border bg-surface px-3.5">
                {shown.map((it, i) => (
                  <li key={`${it.kind}:${it.at}:${i}`}>
                    <TimelineRow item={it} />
                  </li>
                ))}
              </ol>
            )}
          </ShowMore>
        </div>
      </DataState>
      {issue.error && <ErrorBanner compact message={issue.error} />}
    </Section>
  );
}

// ---------------- conversation ----------------

// Everything the agents said and did on this job, run by run, and the
// people's messages (loaded by the page once this tab is first opened). A
// running job takes a message (it steers the live run); any other can be
// asked about (a read-only answer from its session).
export function ConversationTab({
  job,
  runs,
  steering,
  conversation,
}: {
  job: Job;
  runs: Live<Run[]>;
  steering: boolean;
  conversation: ConversationState;
}) {
  const t = useT();
  const live = isLive(job);
  // A live run: interrupt it now, or hand the message over when its step ends.
  const [when, setWhen] = useState<'now' | 'after'>('now');
  return (
    <div className="flex flex-col gap-3">
      <Conversation
        messages={conversation.messages}
        loading={conversation.loading}
        error={conversation.error}
        runs={runs.data ?? []}
        details={(r) => <RunContext runId={r.id} job={job} />}
        live={live}
        liveLabel={steering ? t('conversation.steering') : undefined}
        emptyTitle={t('conversation.empty')}
        emptyHint={t('conversation.emptyHint')}
        className="max-h-[68vh] rounded-lg border border-border bg-surface px-4 py-3"
      />
      {live ? (
        <Composer
          key="message"
          label={t('conversation.messageLabel')}
          placeholder={t('conversation.messagePlaceholder')}
          hint={t('conversation.messageHint')}
          sendLabel={t('conversation.send')}
          controls={
            steering ? (
              <Segmented
                label={t('conversation.steerWhen')}
                value={when}
                onChange={setWhen}
                options={[
                  { value: 'now', label: t('conversation.steerNow') },
                  { value: 'after', label: t('conversation.steerAfter') },
                ]}
              />
            ) : undefined
          }
          onSend={async (text) => {
            await api.messageJob(job.id, text, steering && when === 'after');
          }}
        />
      ) : (
        <Composer
          key="ask"
          label={t('conversation.askLabel')}
          placeholder={t('conversation.askPlaceholder')}
          hint={t('conversation.askHint')}
          sendLabel={t('conversation.ask')}
          onSend={async (text) => {
            await api.askJob(job.id, text);
          }}
        />
      )}
    </div>
  );
}
