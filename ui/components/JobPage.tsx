'use client';

import { useCallback, useEffect, useState } from 'react';
import { Check, Loader2, Send, Square, X } from 'lucide-react';
import { api, type Job, type JobDiff, type JobIssue, type Message, type Run } from '@/lib/api';
import { tEnum, useT } from '@/lib/i18n';
import { deriveStages, isLive, jobKind, liveSubstatus, stageSince } from '@/lib/pipeline';
import { useConversation } from '@/lib/useConversation';
import { useLiveFetch } from '@/lib/useLiveFetch';
import { useLiveSteps } from '@/lib/useLiveSteps';
import { useOnce } from '@/lib/useOnce';
import { useTiers } from '@/lib/useTiers';
import type { JobTab } from '@/lib/useHashRoute';
import {
  absoluteTime,
  cn,
  compactNumber,
  elapsed,
  errorMessage,
  formatDuration,
  formatUsd,
  relativeTime,
  riskTone,
} from '@/lib/utils';
import { Badge } from './ui/badge';
import { Button } from './ui/button';
import { Tabs, TabsContent, TabsList, TabsTrigger } from './ui/tabs';
import {
  Breadcrumb,
  ConfirmDialog,
  DataState,
  ErrorBanner,
  ExtLink,
  Fact,
  JobBadges,
  PhaseBadge,
  PrStateBadge,
  StatusDot,
  type Crumb,
} from './ui';
import { ActivityTab, ChangesTab, ConversationTab, PlanTab, SummaryTab } from './JobPanels';
import { StageDetail, StageTrack } from './JobStages';

// The job page (`#…&job=<id>`): a main column with the title, the stage
// track (a stage opens its detail under it, `&stage=<id>`), the controls
// and the tabs, and a properties column on the right.

type Pending = 'stop' | 'changes' | 'approve' | 'revise' | null;

// The decisions on a job, where they are due: approve / request changes /
// cancel at the gate, Stop while an agent works, a revision request on an
// open PR. Every one is the path a tracker comment takes. Talking to the
// agent is the Conversation tab.
function Controls({ job, onChanged, onTalk }: { job: Job; onChanged: () => Promise<void>; onTalk: () => void }) {
  const t = useT();
  const [pending, setPending] = useState<Pending>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [confirmStop, setConfirmStop] = useState(false);
  const [message, setMessage] = useState('');

  const gate = job.phase === 'awaiting_approval';
  const live = isLive(job);
  const revisable = job.phase === 'pr_open' && !!job.branch;
  const busy = pending !== null;
  const text = message.trim();
  if (!gate && !live && !revisable) return null;

  const run = async (kind: Exclude<Pending, null>, fn: () => Promise<string>) => {
    setPending(kind);
    setError(null);
    setNotice(null);
    try {
      setNotice(await fn());
      await onChanged();
    } catch (e) {
      setError(errorMessage(e, t('common.requestFailed')));
    } finally {
      setPending(null);
    }
  };

  const send = (kind: 'changes' | 'revise') =>
    text &&
    run(kind, async () => {
      await api.messageJob(job.id, text);
      setMessage('');
      return t(kind === 'changes' ? 'job.changesQueued' : 'job.revise.queued');
    });
  const approve = () =>
    run('approve', async () => {
      await api.approveJob(job.id);
      return t('job.approvalQueued');
    });
  const stop = () =>
    run('stop', async () => {
      const r = await api.stopJob(job.id);
      setConfirmStop(false);
      return t('job.stopResult', { result: r.result });
    });

  const stopButton = (gate || live) && (
    <Button variant="destructive-outline" size="sm" onClick={() => setConfirmStop(true)} disabled={busy}>
      {gate ? <X /> : <Square />}
      {t(gate ? 'job.cancel' : 'job.stop')}
    </Button>
  );

  return (
    <div
      className={cn(
        'flex flex-col gap-2.5 rounded-lg border p-3.5',
        gate ? 'border-warning/30 bg-warning-soft/40' : live ? 'border-accent/20 bg-accent-soft/30' : 'border-border bg-surface'
      )}
    >
      {live ? (
        <div className="flex flex-wrap items-center gap-2">
          <p className="flex items-center gap-2 text-[12.5px] font-semibold text-accent">
            <StatusDot tone="accent" live />
            {t('job.live.title')}
          </p>
          <button onClick={onTalk} className="mr-auto text-[12px] text-accent hover:underline">
            {t('job.live.talk')}
          </button>
          {stopButton}
        </div>
      ) : (
        <>
          <p className="flex flex-wrap items-center gap-x-2 text-[12.5px] font-semibold text-text">
            {gate && <StatusDot tone="warning" />}
            <span className={gate ? 'text-warning' : undefined}>
              {t(gate ? (job.questions.length ? 'job.gate.answerTitle' : 'job.gate.title') : 'job.revise.title')}
            </span>
            {gate && (
              <span className="font-normal text-muted" title={absoluteTime(stageSince(job))}>
                · {t('job.gate.waiting', { time: elapsed(stageSince(job)) })}
              </span>
            )}
          </p>
          <label htmlFor="job-msg" className="sr-only">
            {t('job.messageLabel')}
          </label>
          <textarea
            id="job-msg"
            className="input min-h-[64px] resize-y bg-surface"
            placeholder={t(gate ? 'job.gate.placeholder' : 'job.revise.placeholder')}
            value={message}
            disabled={busy}
            onChange={(e) => setMessage(e.target.value)}
          />
          <div className="flex flex-wrap items-center gap-2">
            <p className="mr-auto min-w-[200px] flex-1 text-[11.5px] text-muted">
              {t(gate ? (job.questions.length ? 'job.gate.answerHelp' : 'job.gate.help') : 'job.revise.help')}
            </p>
            {stopButton}
            {gate ? (
              <>
                <Button variant="outline" size="sm" onClick={() => send('changes')} disabled={busy || !text}>
                  {pending === 'changes' ? <Loader2 className="animate-spin" /> : <Send />}
                  {t('job.requestChanges')}
                </Button>
                <Button size="sm" onClick={approve} disabled={busy}>
                  {pending === 'approve' ? <Loader2 className="animate-spin" /> : <Check />}
                  {t('job.approve')}
                </Button>
              </>
            ) : (
              <Button size="sm" onClick={() => send('revise')} disabled={busy || !text}>
                {pending === 'revise' ? <Loader2 className="animate-spin" /> : <Send />}
                {t('job.revise.send')}
              </Button>
            )}
          </div>
        </>
      )}
      {notice && <p className="text-[12px] text-muted">{notice}</p>}
      {error && <ErrorBanner compact message={error} onDismiss={() => setError(null)} />}
      <ConfirmDialog
        open={confirmStop}
        onClose={() => setConfirmStop(false)}
        title={t(gate ? 'job.cancelConfirmTitle' : 'job.stopConfirmTitle')}
        description={t(gate ? 'job.stopConfirmGate' : 'job.stopConfirmLive')}
        confirmLabel={t(gate ? 'job.cancel' : 'job.stopConfirmLabel')}
        onConfirm={stop}
        busy={pending === 'stop'}
      />
    </div>
  );
}

function Properties({ job, tier, runs, pr }: { job: Job; tier?: string; runs: Run[] | null; pr: JobDiff | null }) {
  const t = useT();
  const last = runs?.length ? runs[runs.length - 1] : null;
  const u = job.usage_total;
  return (
    <dl className="flex flex-col">
      <Fact label={t('job.prop.status')}>
        <PhaseBadge phase={job.phase} />
      </Fact>
      <Fact label={t('job.prop.repo')}>
        <span className="font-mono text-[12px]">{job.repo_key ?? '—'}</span>
      </Fact>
      <Fact label={t('job.prop.branch')} title={job.branch ?? undefined}>
        <span className="font-mono text-[12px]">
          {job.branch ? t('job.branchTo', { branch: job.branch, target: job.pr_base ?? job.base_branch }) : t('job.baseOnly', { branch: job.base_branch })}
        </span>
      </Fact>
      <Fact label={t('job.prop.pr')}>
        {job.pr_url ? (
          <span className="inline-flex items-center gap-2">
            <ExtLink href={job.pr_url} className="font-mono text-[12px]">
              {pr?.number ? `#${pr.number}` : t('job.pullRequest')}
            </ExtLink>
            <PrStateBadge state={pr?.state} draft={pr?.draft} />
          </span>
        ) : (
          <span className="text-subtle">—</span>
        )}
      </Fact>
      {job.has_issue && (
        <Fact label={t('job.prop.jira')}>
          {job.issue_url ? (
            <ExtLink href={job.issue_url} className="font-mono text-[12px]">
              {job.issue_identifier}
            </ExtLink>
          ) : (
            <span className="font-mono text-[12px]">{job.issue_identifier}</span>
          )}
        </Fact>
      )}
      <Fact label={t('job.prop.tier')}>{tier ? tEnum('tier', tier) : <span className="text-subtle">—</span>}</Fact>
      <Fact label={t('job.prop.risk')} title={job.risk_paths.join('\n') || undefined}>
        {job.risk_class ? <Badge tone={riskTone(job.risk_class)}>{tEnum('risk', job.risk_class)}</Badge> : <span className="text-subtle">—</span>}
      </Fact>
      <Fact label={t('job.prop.account')} wrap>
        {last ? (
          <span className="font-mono text-[12px]">
            {last.account ?? '—'}
            {last.model && <span className="text-muted"> · {last.model}</span>}
          </span>
        ) : (
          <span className="text-subtle">—</span>
        )}
      </Fact>
      <div className="my-2 border-t border-border" />
      <Fact label={t('job.prop.tokens')}>
        <span className="tabular-nums">
          {compactNumber(u.tokens_in)} / {compactNumber(u.tokens_out)}
        </span>
      </Fact>
      <Fact label={t('job.prop.cost')}>
        <span className="tabular-nums">
          {formatUsd(u.cost_usd)} <span className="text-muted">· {t('status.runsShort', { count: u.runs })}</span>
        </span>
      </Fact>
      <Fact label={t('job.prop.diff')}>{job.diff_lines != null ? t('job.lines', { count: job.diff_lines }) : <span className="text-subtle">—</span>}</Fact>
      <Fact label={t('job.prop.active')}>{formatDuration(job.duration_seconds)}</Fact>
      <div className="my-2 border-t border-border" />
      <Fact label={t('job.prop.created')} title={absoluteTime(job.created_at)}>
        {relativeTime(job.created_at)}
      </Fact>
      <Fact label={t('job.prop.updated')} title={absoluteTime(job.updated_at)}>
        {relativeTime(job.updated_at)}
      </Fact>
    </dl>
  );
}

export function JobPage({
  jobId,
  tab,
  stage,
  parents,
  onTab,
  onStage,
}: {
  jobId: string;
  tab: JobTab;
  stage: string | null;
  parents: Crumb[];
  onTab: (tab: JobTab) => void;
  onStage: (stage: string | null) => void;
}) {
  const t = useT();
  const fetchJob = useCallback(() => api.getJob(jobId), [jobId]);
  const { data: job, error, loading, refetch } = useLiveFetch(['jobs', 'steer'], fetchJob, t('job.loadFailed'));
  const { steps, steering } = useLiveSteps(job);
  const fetchRuns = useCallback(() => api.getJobRuns(jobId), [jobId]);
  const runs = useLiveFetch(['factory', 'jobs'], fetchRuns, t('job.loadRunsFailed'));
  // The job's factory events (the stage details and the Activity tab).
  const eventsId = job?.id ?? jobId;
  const fetchEvents = useCallback(() => api.getJobEvents(eventsId), [eventsId]);
  const events = useLiveFetch(['factory', 'jobs'], fetchEvents, t('overview.loadEvents'));
  const tiers = useTiers();
  // External lookups, each in the background: nothing on the page waits for them.
  const issue = useOnce<JobIssue>(job?.has_issue ? jobId : null, () => api.getJobIssue(jobId), t('jobPanel.issueFailed'));
  const pr = useOnce<JobDiff>(job?.pr_url ? `${jobId}|${job.pr_url}` : null, () => api.getJobDiff(jobId), t('jobPanel.diffFailed'));
  // The conversation is the heavy one: loaded once the Conversation tab is
  // first opened, then kept (and live) while the page stays open.
  const [talked, setTalked] = useState(tab === 'conversation');
  useEffect(() => {
    if (tab === 'conversation') setTalked(true);
  }, [tab]);
  const talkId = talked ? (job?.id ?? null) : null;
  const loadMessages = useCallback((after: number) => api.getJobMessages(talkId ?? '', after), [talkId]);
  const belongs = useCallback((m: Message) => m.job_id === talkId, [talkId]);
  const conversation = useConversation(talkId, loadMessages, belongs, t('conversation.loadFailed'));

  if (!job) {
    return (
      <>
        <Breadcrumb items={[...parents, { label: jobId }]} />
        <DataState loading={loading} error={error} empty={!loading && !error} emptyTitle={t('job.notFound')}>
          {null}
        </DataState>
      </>
    );
  }

  const sub = liveSubstatus(job, steps);
  const failedPhase = [...(runs.data ?? [])].reverse().find((r) => !r.ok)?.phase;
  const files = pr.data?.changed_files ?? job.changed_files.length;
  const stages = deriveStages(job, steps, failedPhase);
  const open = stages.find((s) => s.id === stage) ?? null;
  // A stage detail's link to a tab brings the tabs into view.
  const showTab = (next: JobTab) => {
    onTab(next);
    document.getElementById('job-tabs')?.scrollIntoView({ block: 'start', behavior: 'smooth' });
  };

  return (
    <>
      <Breadcrumb
        items={[
          ...parents,
          {
            label: (
              <span className="font-mono">
                {job.issue_identifier}
                {job.repo_key && <span className="text-muted"> · {job.repo_key}</span>}
              </span>
            ),
          },
        ]}
        actions={
          <>
            {job.issue_url && <ExtLink href={job.issue_url}>{t('job.jira')}</ExtLink>}
            {job.pr_url && <ExtLink href={job.pr_url}>{t('job.pullRequest')}</ExtLink>}
          </>
        }
      />

      <div className="grid gap-x-10 gap-y-6 lg:grid-cols-[minmax(0,1fr)_280px]">
        <div className="flex min-w-0 flex-col gap-5">
          <header className="flex flex-col gap-2">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="mr-1 font-mono text-[12px] font-medium text-muted">{job.issue_identifier}</span>
              <JobBadges job={job} tier={tiers[job.id]} />
              {jobKind(job) === 'insight' && <PhaseBadge phase={job.phase} />}
              {sub && (
                <span className="ml-1 inline-flex items-center gap-1.5 text-[12px] font-medium text-accent">
                  <StatusDot tone="accent" live />
                  {sub}
                </span>
              )}
            </div>
            <h1 className="text-[22px] font-semibold leading-snug tracking-[-0.01em] text-text">{job.title || job.issue_identifier}</h1>
          </header>

          {jobKind(job) !== 'insight' && (
            <div className="flex flex-col gap-3">
              <StageTrack stages={stages} selected={open?.id ?? null} onSelect={onStage} />
              {open && (
                <StageDetail
                  stage={open}
                  job={job}
                  steps={steps}
                  runs={runs.data ?? []}
                  events={events.data ?? []}
                  issue={issue}
                  pr={pr}
                  onTab={showTab}
                  onClose={() => onStage(null)}
                />
              )}
            </div>
          )}

          {job.phase === 'error' && job.error && <ErrorBanner message={job.error} />}

          <Controls job={job} onChanged={refetch} onTalk={() => onTab('conversation')} />

          <Tabs id="job-tabs" className="scroll-mt-20" value={tab} onValueChange={(v) => onTab(v as JobTab)}>
            <TabsList className="px-0">
              <TabsTrigger value="summary" className="pl-0">
                {t('job.tab.summary')}
              </TabsTrigger>
              <TabsTrigger value="plan">
                {t('job.tab.plan')}
                {job.questions.length > 0 && <StatusDot tone="warning" />}
              </TabsTrigger>
              <TabsTrigger value="changes">
                {t('job.tab.changes')}
                {files > 0 && <span className="tabular-nums text-subtle">{files}</span>}
              </TabsTrigger>
              <TabsTrigger value="conversation">
                {t('job.tab.conversation')}
                {isLive(job) && <StatusDot tone="accent" live />}
              </TabsTrigger>
              <TabsTrigger value="activity">{t('job.tab.activity')}</TabsTrigger>
            </TabsList>
            <div className="pt-6">
              <TabsContent value="summary">
                <SummaryTab job={job} steps={steps} issue={issue} pr={pr} />
              </TabsContent>
              <TabsContent value="plan">
                <PlanTab job={job} />
              </TabsContent>
              <TabsContent value="changes">
                <ChangesTab job={job} pr={pr} />
              </TabsContent>
              <TabsContent value="conversation">
                <ConversationTab job={job} runs={runs} steering={steering} conversation={conversation} />
              </TabsContent>
              <TabsContent value="activity">
                <ActivityTab steps={steps} runs={runs} events={events} issue={issue} />
              </TabsContent>
            </div>
          </Tabs>
        </div>

        <aside className="h-fit lg:sticky lg:top-[72px] lg:border-l lg:border-border lg:pl-6">
          <h2 className="label mb-1">{t('job.properties')}</h2>
          <Properties job={job} tier={tiers[job.id]} runs={runs.data} pr={pr.data} />
        </aside>
      </div>
    </>
  );
}
