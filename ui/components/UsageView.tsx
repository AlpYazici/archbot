'use client';

import { useCallback, useMemo, useState } from 'react';
import { api, type Job, type Usage } from '@/lib/api';
import { useT } from '@/lib/i18n';
import { runPhaseLabel } from '@/lib/pipeline';
import { useLiveFetch } from '@/lib/useLiveFetch';
import { compactNumber, formatDuration, formatUsd } from '@/lib/utils';
import { CostChart } from './charts';
import { DataState, ExtLink, HairGrid, Meter, Panel, Segmented, StatTile, Toolbar } from './ui';

const humanise = (s: string) => s.replace(/_/g, ' ');

// ---------------- breakdown tables ----------------

type Row = { key: string; label: React.ReactNode; usage: Usage };

function UsageTable({ title, head, rows, className }: { title: string; head: string; rows: Row[]; className?: string }) {
  const t = useT();
  const max = Math.max(0, ...rows.map((r) => r.usage.cost_usd));
  return (
    <Panel className={className} title={title} meta={rows.length || undefined}>
      <DataState loading={false} error={null} empty={rows.length === 0} emptyTitle={t('usage.noUsage')}>
        <div className="max-h-[420px] overflow-auto">
          <table className="w-full min-w-[640px] text-[12.5px]">
            <thead>
              <tr>
                <th className="th">{head}</th>
                <th className="th w-[22%]">{t('usage.col.share')}</th>
                <th className="th text-right">{t('usage.col.cost')}</th>
                <th className="th text-right">{t('usage.col.tokens')}</th>
                <th className="th text-right">{t('usage.col.cache')}</th>
                <th className="th text-right">{t('usage.col.runs')}</th>
                <th className="th text-right">{t('usage.col.time')}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.key} className="hover:bg-surface-2/60">
                  <td className="td text-[12px]">{r.label}</td>
                  <td className="td align-middle">
                    <Meter value={r.usage.cost_usd} max={max} />
                  </td>
                  <td className="td num font-medium text-text">{formatUsd(r.usage.cost_usd)}</td>
                  <td className="td num text-muted">
                    {compactNumber(r.usage.tokens_in)} / {compactNumber(r.usage.tokens_out)}
                  </td>
                  <td className="td num text-muted">
                    {compactNumber(r.usage.cache_read_tokens)} / {compactNumber(r.usage.cache_creation_tokens)}
                  </td>
                  <td className="td num text-muted">{r.usage.runs}</td>
                  <td className="td num whitespace-nowrap text-muted">{formatDuration(r.usage.duration_ms / 1000)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </DataState>
    </Panel>
  );
}

// A task is a tracker issue key ("ACME-1") or a PR ("org/repo#3"): link it to
// the issue (from the job list) or the pull request where we can.
function taskLabel(task: string, issueUrls: Map<string, string>): React.ReactNode {
  const pr = /^([^/\s]+\/[^#\s]+)#(\d+)$/.exec(task);
  const href = pr ? `https://github.com/${pr[1]}/pull/${pr[2]}` : issueUrls.get(task);
  return href ? (
    <ExtLink href={href} className="font-mono">
      {task}
    </ExtLink>
  ) : (
    <span className="font-mono">{task}</span>
  );
}

// Agent spend over a window: totals, per-day cost, and the same usage cut by
// task, routine, model, account, repo and phase.
export function UsageView({ jobs }: { jobs: Job[] | null }) {
  const t = useT();
  const [days, setDays] = useState(7);
  const fetchUsage = useCallback(() => api.getUsage(days), [days]);
  const { data, error, loading } = useLiveFetch(['jobs'], fetchUsage, t('usage.loadUsage'));
  const totals = data?.totals;

  const issueUrls = useMemo(
    () => new Map((jobs ?? []).filter((j) => j.issue_url).map((j) => [j.issue_identifier, j.issue_url as string])),
    [jobs]
  );

  return (
    <>
      <Toolbar>
        <Segmented
          label={t('usage.window')}
          options={[
            { value: 1, label: t('usage.day1') },
            { value: 7, label: t('usage.day7') },
            { value: 30, label: t('usage.day30') },
          ]}
          value={days}
          onChange={setDays}
        />
      </Toolbar>

      <HairGrid className="grid-cols-2 md:grid-cols-3 xl:grid-cols-6">
        <StatTile label={t('usage.agentCost')} value={totals ? formatUsd(totals.cost_usd) : '—'} />
        <StatTile label={t('usage.runs')} value={totals ? totals.runs : '—'} />
        <StatTile label={t('usage.inputTokens')} value={totals ? compactNumber(totals.tokens_in) : '—'} />
        <StatTile label={t('usage.outputTokens')} value={totals ? compactNumber(totals.tokens_out) : '—'} />
        <StatTile
          label={t('usage.cacheRead')}
          value={totals ? compactNumber(totals.cache_read_tokens) : '—'}
          hint={totals ? t('usage.written', { count: compactNumber(totals.cache_creation_tokens) }) : undefined}
        />
        <StatTile label={t('usage.agentTime')} value={totals ? formatDuration(totals.duration_ms / 1000) : '—'} />
      </HairGrid>


      <Panel title={t('usage.costPerDay')}>
        <div className="p-3">
          <DataState loading={loading && !data} error={data ? null : error} empty={false}>
            <CostChart byDay={data?.by_day ?? []} days={days} />
          </DataState>
        </div>
      </Panel>

      {data && (
        <>
          <UsageTable
            title={t('usage.byTask')}
            head={t('usage.task')}
            rows={(data.by_task ?? []).map((r) => ({ key: r.task, label: taskLabel(r.task, issueUrls), usage: r }))}
          />
          <div className="grid gap-6 2xl:grid-cols-2">
            <UsageTable
              title={t('usage.byRoutine')}
              head={t('usage.routine')}
              rows={(data.by_routine ?? []).map((r) => ({ key: r.routine, label: humanise(r.routine), usage: r }))}
            />
            <UsageTable
              title={t('usage.byModel')}
              head={t('usage.model')}
              rows={(data.by_model ?? []).map((r) => ({ key: r.model, label: <span className="whitespace-nowrap font-mono">{r.model}</span>, usage: r }))}
            />
            <UsageTable
              title={t('usage.byAccount')}
              head={t('usage.account')}
              rows={(data.by_account ?? []).map((r) => ({ key: r.account, label: <span className="font-mono">{r.account}</span>, usage: r }))}
            />
            <UsageTable
              title={t('usage.byRepo')}
              head={t('usage.repo')}
              rows={data.by_repo.map((r) => ({
                key: r.repo_key,
                label: r.repo_key ? <span className="font-mono">{r.repo_key}</span> : <span className="text-subtle">{t('usage.noRepo')}</span>,
                usage: r,
              }))}
            />
          </div>
          <UsageTable
            title={t('usage.byPhase')}
            head={t('usage.phase')}
            rows={data.by_phase.map((r) => ({ key: r.phase, label: runPhaseLabel(r.phase), usage: r }))}
          />
        </>
      )}
    </>
  );
}
