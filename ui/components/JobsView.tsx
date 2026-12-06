'use client';

import { useMemo, useState } from 'react';
import { Search, Trash2 } from 'lucide-react';
import { api, type Job, type QueueDoc, type QueueWait } from '@/lib/api';
import { tEnum, useT, type TKey } from '@/lib/i18n';
import { finishedRecently, isLive, liveSubstatus } from '@/lib/pipeline';
import type { Live } from '@/lib/useLiveFetch';
import { useTiers } from '@/lib/useTiers';
import {
  absoluteTime,
  byNewestFirst,
  compactNumber,
  elapsed,
  errorMessage,
  formatDuration,
  formatUsd,
  phaseTone,
  relativeTime,
  upcomingTime,
} from '@/lib/utils';
import { Badge } from './ui/badge';
import { Button } from './ui/button';
import {
  ConfirmDelete,
  DataState,
  ErrorBanner,
  ExtLink,
  JobBadges,
  Panel,
  PhaseBadge,
  Segmented,
  StatusDot,
} from './ui';

type Filter = 'all' | 'queued' | 'active' | 'approval' | 'pr_open' | 'finished24' | 'done' | 'error';

const FILTERS: { value: Filter; label: TKey }[] = [
  { value: 'all', label: 'jobs.filter.all' },
  { value: 'queued', label: 'jobs.filter.queued' },
  { value: 'active', label: 'jobs.filter.active' },
  { value: 'approval', label: 'jobs.filter.approval' },
  { value: 'pr_open', label: 'jobs.filter.pr_open' },
  { value: 'finished24', label: 'jobs.filter.finished24' },
  { value: 'done', label: 'jobs.filter.done' },
  { value: 'error', label: 'jobs.filter.error' },
];

function matches(job: Job, f: Filter): boolean {
  switch (f) {
    case 'all':
      return true;
    case 'active':
      return isLive(job);
    case 'approval':
      return job.phase === 'awaiting_approval';
    case 'finished24':
      return finishedRecently(job);
    default:
      return job.phase === f;
  }
}

const has = (needle: string, ...fields: (string | null | undefined)[]) =>
  !needle || fields.some((f) => (f ?? '').toLowerCase().includes(needle));

// ---------------- queued work (/api/queue) ----------------

// What a queue entry waits for (translated; the backend reason is the
// fallback and the tooltip) and when it can start, where known.
function Wait({ reason, wait }: { reason: string | null; wait: QueueWait }) {
  const t = useT();
  if (!wait.kind) return <Badge tone="success">{t('queue.nextInLine')}</Badge>;
  const why = wait.kind === 'other' ? reason : tEnum('queueWait', wait.kind);
  const when = wait.starts_at
    ? t('queue.startsAt', { time: upcomingTime(wait.starts_at) })
    : wait.kind === 'paused'
      ? t('queue.whenResumed')
      : wait.kind === 'max_pending_agent_prs'
        ? t('queue.whenPrCloses')
        : wait.kind === 'accounts'
          ? t('queue.whenAccountFree')
          : null;
  return (
    <span title={reason ?? undefined}>
      <span className="text-text">{why}</span>
      {when && <span className="block text-[11.5px] text-muted">{when}</span>}
    </span>
  );
}

function Since({ at }: { at: string | null }) {
  return at ? <span title={absoluteTime(at)}>{elapsed(at)}</span> : <span className="text-subtle">—</span>;
}

// Queued jobs and mandatory reviews, each in its start order.
function QueuedWork({ queue, needle, onOpen }: { queue: Live<QueueDoc>; needle: string; onOpen: (id: string) => void }) {
  const t = useT();
  const { data, error, loading } = queue;
  const jobs = (data?.jobs ?? []).filter((j) => has(needle, j.issue, j.title, j.repo));
  const reviews = (data?.reviews ?? []).filter((r) => has(needle, r.repo, r.title));
  return (
    <DataState loading={loading && !data} error={data ? null : error} empty={false}>
      <Panel title={t('queue.jobs')} meta={jobs.length || undefined}>
        <DataState loading={false} error={null} empty={jobs.length === 0} emptyTitle={t('queue.noJobs')} emptyHint={t('queue.noJobsHint')}>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[820px] text-left text-[12.5px]">
              <thead>
                <tr>
                  <th className="th w-14 text-right">#</th>
                  <th className="th">{t('jobs.col.issue')}</th>
                  <th className="th">{t('jobs.col.title')}</th>
                  <th className="th">{t('jobs.col.repo')}</th>
                  <th className="th">{t('queue.waitingFor')}</th>
                  <th className="th text-right">{t('queue.queued')}</th>
                </tr>
              </thead>
              <tbody>
                {jobs.map((j) => (
                  <tr key={j.job_id} className="cursor-pointer hover:bg-surface-2" onClick={() => onOpen(j.job_id)}>
                    <td className="td num text-muted">{j.position}</td>
                    <td className="td whitespace-nowrap font-mono text-[12px] font-medium">{j.issue}</td>
                    <td className="td max-w-[360px] truncate" title={j.title}>
                      {j.title}
                    </td>
                    <td className="td whitespace-nowrap font-mono text-[11.5px] text-muted">{j.repo ?? '—'}</td>
                    <td className="td">
                      <Wait reason={j.reason} wait={j.wait} />
                    </td>
                    <td className="td num whitespace-nowrap text-muted">
                      <Since at={j.queued_at} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </DataState>
      </Panel>

      <Panel title={t('queue.reviews')} meta={reviews.length || undefined}>
        <DataState loading={false} error={null} empty={reviews.length === 0} emptyTitle={t('queue.noReviews')} emptyHint={t('queue.noReviewsHint')}>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[820px] text-left text-[12.5px]">
              <thead>
                <tr>
                  <th className="th w-14 text-right">#</th>
                  <th className="th">{t('queue.pullRequest')}</th>
                  <th className="th">{t('jobs.col.title')}</th>
                  <th className="th">{t('queue.waitingFor')}</th>
                  <th className="th text-right">{t('queue.queued')}</th>
                </tr>
              </thead>
              <tbody>
                {reviews.map((r) => (
                  <tr key={r.url} className="hover:bg-surface-2">
                    <td className="td num text-muted">{r.position}</td>
                    <td className="td whitespace-nowrap font-mono text-[12px]">
                      <ExtLink href={r.url}>
                        {r.repo}#{r.pr_number}
                      </ExtLink>
                    </td>
                    <td className="td max-w-[360px] truncate" title={r.title}>
                      {r.title}
                    </td>
                    <td className="td">
                      <Wait reason={r.reason} wait={r.wait} />
                    </td>
                    <td className="td num whitespace-nowrap text-muted">
                      <Since at={r.queued_at} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </DataState>
      </Panel>
    </DataState>
  );
}

// ---------------- the ledger ----------------

function JobRow({
  job,
  tier,
  onOpen,
  onChanged,
  onError,
}: {
  job: Job;
  tier?: string;
  onOpen: (id: string) => void;
  onChanged: () => void;
  onError: (msg: string) => void;
}) {
  const t = useT();
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const sub = liveSubstatus(job);

  const doDelete = async () => {
    setBusy(true);
    try {
      await api.deleteJob(job.id);
      onChanged();
    } catch (e) {
      onError(errorMessage(e, t('jobs.deleteFailed')));
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  };

  return (
    <tr className="group cursor-pointer hover:bg-surface-2" onClick={() => onOpen(job.id)}>
      <td className="td whitespace-nowrap">
        <button
          className="inline-flex items-center gap-2 font-mono text-[12px] font-medium text-text hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30"
          onClick={(e) => {
            e.stopPropagation();
            onOpen(job.id);
          }}
        >
          <StatusDot tone={phaseTone(job.phase)} live={isLive(job)} />
          {job.issue_identifier}
        </button>
      </td>
      <td className="td max-w-[420px]">
        <p className="truncate text-[12.5px] text-text" title={job.title}>
          {job.title || '—'}
        </p>
        <div className="mt-1 flex flex-wrap gap-1 empty:hidden">
          <JobBadges job={job} tier={tier} />
        </div>
        {job.phase === 'error' && job.error && (
          <p className="mt-1 truncate font-mono text-[11px] text-danger" title={job.error}>
            {job.error}
          </p>
        )}
      </td>
      <td className="td whitespace-nowrap">
        <PhaseBadge phase={job.phase} />
        {sub && <p className="mt-1 text-[11.5px] font-medium text-accent">{sub}</p>}
      </td>
      <td className="td whitespace-nowrap font-mono text-[11px] text-muted">{job.repo_key ?? '—'}</td>
      <td className="td num text-[11.5px] text-muted">{job.diff_lines ?? '—'}</td>
      <td className="td num text-[11.5px] text-muted">
        {job.usage_total.runs ? compactNumber(job.usage_total.tokens_in + job.usage_total.tokens_out) : '—'}
      </td>
      <td className="td num text-[11.5px] text-text">{formatUsd(job.usage_total.cost_usd)}</td>
      <td className="td num text-[11.5px] text-muted">{formatDuration(job.duration_seconds)}</td>
      <td className="td whitespace-nowrap text-[11.5px]">
        {job.pr_url ? (
          <ExtLink href={job.pr_url} onClick={(e) => e.stopPropagation()} className="font-mono">
            PR
          </ExtLink>
        ) : (
          <span className="text-subtle">—</span>
        )}
      </td>
      <td className="td num whitespace-nowrap text-[11px] text-muted" title={absoluteTime(job.updated_at)}>
        {relativeTime(job.updated_at)}
      </td>
      <td className="td py-1.5 text-right" onClick={(e) => e.stopPropagation()}>
        {confirming ? (
          <ConfirmDelete busy={busy} onConfirm={doDelete} onCancel={() => setConfirming(false)} />
        ) : (
          <Button
            variant="ghost"
            size="icon"
            className="opacity-0 group-hover:opacity-100 focus-visible:opacity-100"
            aria-label={t('jobs.deleteLabel', { issue: job.issue_identifier })}
            title={t('jobs.deleteTitle')}
            onClick={() => setConfirming(true)}
          >
            <Trash2 />
          </Button>
        )}
      </td>
    </tr>
  );
}

// The job ledger. The stage filter lives in the URL (`filter`), so the
// Overview tiles link straight to "live" or "finished in 24 h"; "queued"
// shows the work queues in start order with why and when.
export function JobsView({
  jobs: live,
  queue,
  filter: routeFilter,
  onFilter,
  onOpenJob,
}: {
  jobs: Live<Job[]>;
  queue: Live<QueueDoc>;
  filter: string | null;
  onFilter: (f: string | null) => void;
  onOpenJob: (id: string) => void;
}) {
  const t = useT();
  const filter: Filter = FILTERS.find((f) => f.value === routeFilter)?.value ?? 'all';
  const [q, setQ] = useState('');
  const [rowError, setRowError] = useState<string | null>(null);
  const { data, error, loading, refetch } = live;
  const tiers = useTiers();
  const needle = q.trim().toLowerCase();

  const counts = useMemo(() => {
    const c = {} as Record<Filter, number>;
    for (const f of FILTERS) c[f.value] = (data ?? []).filter((j) => matches(j, f.value)).length;
    // The queue also holds the mandatory reviews waiting for their cap.
    if (queue.data) c.queued = queue.data.jobs.length + queue.data.reviews.length;
    return c;
  }, [data, queue.data]);

  const jobs = useMemo(
    () =>
      [...(data ?? [])]
        .filter((j) => matches(j, filter))
        .filter((j) => has(needle, j.issue_identifier, j.title, j.repo_key))
        .sort(byNewestFirst),
    [data, filter, needle]
  );

  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <Segmented
          label={t('jobs.filterLabel')}
          options={FILTERS.map((f) => ({ value: f.value, label: t(f.label), count: counts[f.value] }))}
          value={filter}
          onChange={(f) => onFilter(f === 'all' ? null : f)}
        />
        <label className="relative ml-auto w-full sm:w-72">
          <span className="sr-only">{t('jobs.searchLabel')}</span>
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-subtle" />
          <input className="input h-8 pl-8" placeholder={t('jobs.searchPlaceholder')} value={q} onChange={(e) => setQ(e.target.value)} />
        </label>
      </div>

      {rowError && <ErrorBanner message={rowError} onDismiss={() => setRowError(null)} />}

      {filter === 'queued' ? (
        <QueuedWork queue={queue} needle={needle} onOpen={onOpenJob} />
      ) : (
        <Panel title={t('jobs.ledger')} meta={t('jobs.ledgerMeta', { shown: jobs.length, total: data?.length ?? 0 })}>
          <DataState
            loading={loading && !data}
            error={data ? null : error}
            empty={jobs.length === 0}
            emptyTitle={t(data?.length ? 'jobs.noMatch' : 'jobs.none')}
            emptyHint={data?.length ? undefined : t('jobs.noneHint')}
          >
            <div className="max-h-[calc(100vh-200px)] overflow-auto">
              <table className="w-full min-w-[1040px] text-left text-[12.5px]">
                <thead>
                  <tr>
                    <th className="th">{t('jobs.col.issue')}</th>
                    <th className="th">{t('jobs.col.title')}</th>
                    <th className="th">{t('jobs.col.stage')}</th>
                    <th className="th">{t('jobs.col.repo')}</th>
                    <th className="th text-right">{t('jobs.col.diff')}</th>
                    <th className="th text-right">{t('jobs.col.tokens')}</th>
                    <th className="th text-right">{t('jobs.col.cost')}</th>
                    <th className="th text-right">{t('jobs.col.active')}</th>
                    <th className="th">{t('jobs.col.pr')}</th>
                    <th className="th text-right">{t('jobs.col.updated')}</th>
                    <th className="th">
                      <span className="sr-only">{t('jobs.col.actions')}</span>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {jobs.map((j) => (
                    <JobRow key={j.id} job={j} tier={tiers[j.id]} onOpen={onOpenJob} onChanged={refetch} onError={setRowError} />
                  ))}
                </tbody>
              </table>
            </div>
          </DataState>
        </Panel>
      )}
    </>
  );
}
