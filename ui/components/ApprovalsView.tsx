'use client';

import { useMemo } from 'react';
import { ArrowRight } from 'lucide-react';
import type { Job } from '@/lib/api';
import { useT } from '@/lib/i18n';
import { stageSince } from '@/lib/pipeline';
import type { Live } from '@/lib/useLiveFetch';
import { absoluteTime, elapsed } from '@/lib/utils';
import { Badge } from './ui/badge';
import { DataState, JobBadges, Panel, StatusDot } from './ui';

// Jobs waiting for a human: plans at the approval gate and plans held by the
// planner's open questions. Longest wait first; a row opens the job's Plan
// tab, where it is approved, sent back with changes, or cancelled.
export function ApprovalsView({ jobs, onOpenJob }: { jobs: Live<Job[]>; onOpenJob: (id: string) => void }) {
  const t = useT();
  const { data, error, loading } = jobs;
  const waiting = useMemo(
    () =>
      (data ?? [])
        .filter((j) => j.phase === 'awaiting_approval')
        .sort((a, b) => new Date(stageSince(a)).getTime() - new Date(stageSince(b)).getTime()),
    [data]
  );
  const asking = waiting.filter((j) => j.questions.length > 0).length;

  return (
    <Panel
      title={t('approvals.waiting')}
      meta={waiting.length || undefined}
      tone={waiting.length ? 'warning' : undefined}
      actions={asking > 0 && <span className="text-[12px] text-muted">{t('approvals.asking', { count: asking })}</span>}
    >
      <DataState
        loading={loading && !data}
        error={data ? null : error}
        empty={waiting.length === 0}
        emptyTitle={t('approvals.none')}
        emptyHint={t('approvals.noneHint')}
      >
        <ul>
          {waiting.map((j) => (
            <li key={j.id}>
              <button
                onClick={() => onOpenJob(j.id)}
                className="grid w-full grid-cols-[minmax(0,1fr)_auto_auto] items-center gap-4 border-b border-border/70 px-4 py-3 text-left last:border-0 hover:bg-surface-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/30"
              >
                <span className="min-w-0">
                  <span className="flex flex-wrap items-center gap-2 text-[12px]">
                    <StatusDot tone="warning" />
                    <span className="font-mono font-medium text-text">{j.issue_identifier}</span>
                    {j.repo_key && <span className="truncate font-mono text-muted">{j.repo_key}</span>}
                    {j.questions.length > 0 ? (
                      <Badge tone="warning">{t('approvals.questions', { count: j.questions.length })}</Badge>
                    ) : (
                      <Badge tone="neutral">{t('approvals.plan')}</Badge>
                    )}
                    <JobBadges job={j} />
                  </span>
                  <span className="mt-1 block truncate text-[13px] font-medium text-text">{j.title || j.issue_identifier}</span>
                </span>
                <span className="text-right text-[12px] tabular-nums text-warning" title={absoluteTime(stageSince(j))}>
                  {elapsed(stageSince(j))}
                  <span className="block text-[11px] text-subtle">{t('approvals.waited')}</span>
                </span>
                <ArrowRight className="h-4 w-4 text-subtle" />
              </button>
            </li>
          ))}
        </ul>
      </DataState>
    </Panel>
  );
}
