'use client';

import { useMemo, useState } from 'react';
import { ArrowRight, Pause, Play } from 'lucide-react';
import { api, type FactoryHealth, type Job, type Step } from '@/lib/api';
import { translate, useT } from '@/lib/i18n';
import { finishedRecently, isLive, liveSubstatus, runPhaseLabel, stageSince, stepPhase } from '@/lib/pipeline';
import { useLatestSteps } from '@/lib/useLiveSteps';
import { useLiveFetch, type Live } from '@/lib/useLiveFetch';
import type { JobTab, View } from '@/lib/useHashRoute';
import { absoluteTime, byNewestFirst, elapsed, errorMessage, formatUsd } from '@/lib/utils';
import { Button } from './ui/button';
import { Callout, EmptyState, HairGrid, Meter, Panel, StatTile, StatusDot, Toolbar } from './ui';

type OpenJob = (id: string, tab?: JobTab) => void;
type Navigate = (view: View, ctx?: { filter?: string }) => void;

// ---------------- waiting / live ----------------

function WaitingForYou({ jobs, onOpen }: { jobs: Job[]; onOpen: OpenJob }) {
  const t = useT();
  if (jobs.length === 0)
    return <EmptyState title={t('overview.nothingWaiting')} hint={t('overview.nothingWaitingHint')} />;
  return (
    <ul>
      {jobs.map((j) => (
        <li
          key={j.id}
          className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-3 border-b border-border/70 px-4 py-2.5 last:border-0 hover:bg-surface-2"
        >
          <div className="min-w-0">
            <div className="flex items-center gap-2 font-mono text-[11px] text-muted">
              <StatusDot tone="warning" />
              <span className="font-medium text-text">{j.issue_identifier}</span>
              {j.repo_key && <span className="truncate">{j.repo_key}</span>}
            </div>
            <p className="mt-0.5 truncate text-[13px] font-medium">{j.title}</p>
          </div>
          <div className="flex items-center gap-3">
            <span className="text-right text-[12px] tabular-nums text-warning" title={absoluteTime(stageSince(j))}>
              {elapsed(stageSince(j))}
              <span className="block text-[11px] text-subtle">{t('overview.waiting')}</span>
            </span>
            <Button size="sm" variant="outline" onClick={() => onOpen(j.id, 'plan')}>
              {t('overview.review')}
              <ArrowRight />
            </Button>
          </div>
        </li>
      ))}
    </ul>
  );
}

function stepText(s: Step | undefined): string {
  if (!s) return translate('overview.firstStep');
  if (s.kind === 'tool') return `${s.tool ?? translate('overview.tool')} ${s.text ?? ''}`.trim();
  return s.text.replace(/\s+/g, ' ');
}

function LiveRuns({ jobs, onOpen }: { jobs: Job[]; onOpen: OpenJob }) {
  const t = useT();
  const latest = useLatestSteps();
  if (jobs.length === 0)
    return <EmptyState title={t('overview.noAgent')} hint={t('overview.noAgentHint')} />;
  return (
    <ul>
      {jobs.map((j) => {
        const step = latest[j.id] ?? j.steps[j.steps.length - 1];
        return (
          <li key={j.id}>
            <button
              onClick={() => onOpen(j.id)}
              className="grid w-full grid-cols-[minmax(0,1fr)_auto] gap-3 border-b border-border/70 px-4 py-2.5 text-left last:border-0 hover:bg-surface-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/30"
            >
              <div className="min-w-0">
                <div className="flex items-center gap-2 text-[11.5px]">
                  <StatusDot tone="accent" live />
                  <span className="font-mono font-medium text-text">{j.issue_identifier}</span>
                  <span className="font-medium text-accent">{liveSubstatus(j, step ? [...j.steps, step] : j.steps)}</span>
                  {j.repo_key && <span className="truncate font-mono text-subtle">{j.repo_key}</span>}
                </div>
                <p className="mt-0.5 truncate text-[13px] font-medium">{j.title}</p>
                <p className="mt-1 truncate font-mono text-[11.5px] text-muted" title={stepText(step)}>
                  {step && <span className="mr-1.5 text-subtle">{runPhaseLabel(stepPhase(step))} ›</span>}
                  {stepText(step)}
                </p>
              </div>
              <div className="text-right text-[12px] tabular-nums">
                <p className="text-text">{elapsed(stageSince(j))}</p>
                <p className="text-muted">{formatUsd(j.usage_total.cost_usd)}</p>
              </div>
            </button>
          </li>
        );
      })}
    </ul>
  );
}

// ---------------- the screen ----------------

export function OverviewView({
  jobs,
  health,
  onHealthChanged,
  onError,
  onOpenJob,
  onNavigate,
}: {
  jobs: Live<Job[]>;
  health: FactoryHealth | null;
  onHealthChanged: () => Promise<void>;
  onError: (msg: string | null) => void;
  onOpenJob: OpenJob;
  onNavigate: Navigate;
}) {
  const t = useT();
  const [pausing, setPausing] = useState(false);

  const list = useMemo(() => [...(jobs.data ?? [])].sort(byNewestFirst), [jobs.data]);
  const gates = list.filter((j) => j.phase === 'awaiting_approval');
  const live = list.filter(isLive);
  // A job is done once its PR opens; whether the PR is still open is GitHub's.
  const prs = useLiveFetch(['jobs'], api.getPrs, t('prs.loadFailed'));
  const openPrs = (prs.data?.prs ?? []).filter((p) => p.github?.state === 'open').length;
  const recent = list.filter((j) => finishedRecently(j));
  const failed24 = recent.filter((j) => j.phase === 'error').length;

  const togglePause = async () => {
    if (!health) return;
    setPausing(true);
    try {
      await api.setPaused(!health.paused);
      await onHealthChanged();
    } catch (e) {
      onError(errorMessage(e, t('overview.pauseFailed')));
    } finally {
      setPausing(false);
    }
  };

  return (
    <>
      {health && (
        <Toolbar>
          <Button variant={health.paused ? 'default' : 'outline'} onClick={togglePause} disabled={pausing}>
            {health.paused ? <Play /> : <Pause />}
            {t(health.paused ? 'overview.resume' : 'overview.pause')}
          </Button>
        </Toolbar>
      )}

      {health?.paused && (
        <Callout tone="warning">
          <span className="mr-2 font-semibold">{t('status.paused')}</span>
          {t('overview.pausedNote')}
        </Callout>
      )}

      <HairGrid className="grid-cols-2 xl:grid-cols-4">
        <StatTile
          label={t('overview.liveRuns')}
          value={jobs.data ? live.length : '—'}
          hint={t('overview.liveRunsHint')}
          live={live.length > 0}
          onClick={() => onNavigate('jobs', { filter: 'active' })}
        />
        <StatTile
          label={t('overview.waitingForYou')}
          value={jobs.data ? gates.length : '—'}
          hint={gates.length ? t('overview.oldest', { time: elapsed(stageSince(gates[gates.length - 1])) }) : t('overview.gateClear')}
          tone={gates.length ? 'warning' : undefined}
          onClick={() => onNavigate('approvals')}
        />
        <StatTile
          label={t('overview.openPrs')}
          value={prs.data ? openPrs : '—'}
          hint={t('overview.openPrsHint')}
          onClick={() => onNavigate('prs')}
        />
        <StatTile
          label={t('overview.finished24')}
          value={jobs.data ? recent.length : '—'}
          hint={recent.length ? t('overview.finishedHint', { done: recent.length - failed24, error: failed24 }) : t('overview.nothingFinished')}
          tone={failed24 ? 'danger' : undefined}
          onClick={() => onNavigate('jobs', { filter: 'finished24' })}
        >
          {recent.length > 0 && <Meter value={recent.length - failed24} max={recent.length} tone="success" className="mt-1.5 bg-danger/50" />}
        </StatTile>
      </HairGrid>

      <div className="grid gap-6 xl:grid-cols-12">
        <Panel
          className="xl:col-span-5"
          title={t('overview.waitingForYou')}
          meta={gates.length || undefined}
          tone={gates.length ? 'warning' : undefined}
          actions={<span className="text-[11.5px] text-subtle">{t('overview.approveOrFeedback')}</span>}
        >
          <WaitingForYou jobs={gates} onOpen={onOpenJob} />
        </Panel>
        <Panel className="xl:col-span-7" title={t('overview.runningNow')} meta={live.length || undefined} live={live.length > 0} actions={<span className="text-[11.5px] text-subtle">{t('overview.currentStep')}</span>}>
          <LiveRuns jobs={live} onOpen={onOpenJob} />
        </Panel>
      </div>
    </>
  );
}
