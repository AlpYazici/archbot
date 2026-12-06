'use client';

import { useCallback, useMemo, useState } from 'react';
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import { api, type FactoryMetric, type FactoryOutcome } from '@/lib/api';
import { tEnum, useT, type TKey } from '@/lib/i18n';
import { useLiveFetch } from '@/lib/useLiveFetch';
import { absoluteTime, dayKeys, formatMetric, relativeTime, shortDate } from '@/lib/utils';
import { AXIS, ChartTooltip } from './charts';
import { Callout, DataState, Panel, Segmented, StatusLabel, Toolbar } from './ui';

// Outcome series: four groups so the stack stays readable (categorical
// slots 1-4, validated as a set; tokens in globals.css). `agent_blocked`:
// the agent stopped with `<blocked>`, neither shipped nor failed.
const OUTCOME_GROUPS = [
  { key: 'shipped', label: 'metrics.group.shipped', color: 'rgb(var(--series-1))', kinds: ['pr_opened', 'reviewed', 'analysis_published'] },
  { key: 'idle', label: 'metrics.group.idle', color: 'rgb(var(--series-2))', kinds: ['no_change', 'dry_run'] },
  { key: 'failed', label: 'metrics.group.failed', color: 'rgb(var(--series-3))', kinds: ['failed', 'blocked'] },
  { key: 'blocked', label: 'metrics.group.blocked', color: 'rgb(var(--series-4))', kinds: ['agent_blocked'] },
] as const satisfies readonly { key: string; label: TKey; color: string; kinds: readonly string[] }[];

function OutcomesChart({ outcomes, days }: { outcomes: FactoryOutcome[]; days: number }) {
  const t = useT();
  const data = useMemo(() => {
    const rows = new Map(
      dayKeys(days).map((date) => [date, { date, shipped: 0, idle: 0, failed: 0, blocked: 0 } as Record<string, number | string>])
    );
    for (const o of outcomes) {
      const row = rows.get(o.ts.slice(0, 10));
      const g = OUTCOME_GROUPS.find((x) => (x.kinds as readonly string[]).includes(o.outcome));
      if (row && g) row[g.key] = (row[g.key] as number) + 1;
    }
    return Array.from(rows.values());
  }, [outcomes, days]);
  return (
    <>
      <ResponsiveContainer width="100%" height={210}>
        <BarChart data={data} margin={{ top: 8, right: 8, left: -20, bottom: 0 }}>
          <CartesianGrid vertical={false} stroke="rgb(var(--border))" />
          <XAxis dataKey="date" tickFormatter={shortDate} tick={AXIS} axisLine={{ stroke: 'rgb(var(--border-strong))' }} tickLine={false} minTickGap={16} />
          <YAxis tick={AXIS} axisLine={false} tickLine={false} allowDecimals={false} width={40} />
          <Tooltip cursor={{ fill: 'rgb(var(--surface-2))' }} content={<ChartTooltip />} />
          {OUTCOME_GROUPS.map((g) => (
            <Bar
              key={g.key}
              dataKey={g.key}
              name={t(g.label)}
              stackId="o"
              fill={g.color}
              stroke="rgb(var(--surface))"
              strokeWidth={1}
              maxBarSize={22}
              isAnimationActive={false}
            />
          ))}
        </BarChart>
      </ResponsiveContainer>
      {/* Legend in text ink; the swatch carries the series identity. */}
      <ul className="mt-2 flex flex-wrap justify-center gap-x-4 gap-y-1 text-[12px] text-muted">
        {OUTCOME_GROUPS.map((g) => (
          <li key={g.key} className="inline-flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-sm" style={{ background: g.color }} />
            {t(g.label)}
          </li>
        ))}
      </ul>
    </>
  );
}

// Known metric keys have a dictionary title; unknown ones keep the backend's.
const metricTitle = (m: FactoryMetric) => {
  const label = tEnum('metric', m.key);
  return label === m.key ? m.title : label;
};

// The agent-PR metrics' splits by changed-line band and by tier; the run
// metrics' by phase/model (long, so it wraps); the finding resolution's by
// severity; the job outcome metrics' by harness revision.
function Splits({ m }: { m: FactoryMetric }) {
  const t = useT();
  const rows = [
    { key: 'size', label: t('metrics.split.size'), split: m.by_size, name: (k: string) => k },
    { key: 'tier', label: t('metrics.split.tier'), split: m.by_tier, name: (k: string) => tEnum('tier', k) },
    { key: 'phaseModel', label: t('metrics.split.phaseModel'), split: m.by_phase_model, name: (k: string) => k },
    { key: 'severity', label: t('metrics.split.severity'), split: m.by_severity, name: (k: string) => tEnum('severity', k) },
    { key: 'rev', label: t('metrics.split.rev'), split: m.by_rev ?? {}, name: (k: string) => k },
  ].filter((r) => Object.keys(r.split).length > 0);
  if (rows.length === 0) return <span className="text-subtle">—</span>;
  return (
    <>
      {rows.map((r) => (
        <div key={r.key} className={r.key === 'phaseModel' ? 'min-w-[260px]' : 'whitespace-nowrap'}>
          <span className="text-subtle">{r.label}</span>{' '}
          {Object.entries(r.split)
            .map(([k, v]) => `${r.name(k)} ${formatMetric(v, m.unit)}`)
            .join(' · ')}
        </div>
      ))}
    </>
  );
}

function MetricsTable({ metrics }: { metrics: FactoryMetric[] }) {
  const t = useT();
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[980px] text-[12.5px]">
        <thead>
          <tr>
            <th className="th">{t('metrics.col.metric')}</th>
            <th className="th text-right">{t('metrics.col.value')}</th>
            <th className="th text-right">{t('metrics.col.agent')}</th>
            <th className="th text-right">{t('metrics.col.human')}</th>
            <th className="th text-right">{t('metrics.col.sample')}</th>
            <th className="th">{t('metrics.col.split')}</th>
            <th className="th">{t('metrics.col.note')}</th>
          </tr>
        </thead>
        <tbody>
          {metrics.map((m) => (
            <tr key={m.key} className="hover:bg-surface-2">
              <td className="td font-medium text-text">{metricTitle(m)}</td>
              <td className="td num whitespace-nowrap text-[13px] font-semibold text-text">{formatMetric(m.value, m.unit)}</td>
              <td className="td num whitespace-nowrap text-muted">{formatMetric(m.by_origin?.agent, m.unit)}</td>
              <td className="td num whitespace-nowrap text-muted">{formatMetric(m.by_origin?.human, m.unit)}</td>
              <td className="td num text-muted">{m.sample}</td>
              <td className="td num text-[11.5px] text-muted">
                <Splits m={m} />
              </td>
              <td className="td text-[11.5px] text-muted">{m.note}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function MetricsView() {
  const t = useT();
  const [days, setDays] = useState(7);
  const fetchMetrics = useCallback(() => api.getFactoryMetrics(days), [days]);
  const metrics = useLiveFetch(['factory'], fetchMetrics, t('metrics.loadMetrics'));
  const outcomes = useLiveFetch(['factory'], api.getFactoryOutcomes, t('metrics.loadOutcomes'));

  const loop = metrics.data?.loop_closed;
  const windowOutcomes = useMemo(() => {
    const since = dayKeys(days)[0];
    return (outcomes.data ?? []).filter((o) => o.ts.slice(0, 10) >= since);
  }, [outcomes.data, days]);

  return (
    <>
      <Toolbar>
        <Segmented
          label={t('metrics.window')}
          options={[
            { value: 7, label: t('metrics.days7') },
            { value: 30, label: t('metrics.days30') },
          ]}
          value={days}
          onChange={setDays}
        />
      </Toolbar>

      {loop && (
        <Callout tone={loop.closed ? 'success' : 'warning'}>
          <StatusLabel tone={loop.closed ? 'success' : 'warning'}>
            {t(loop.closed ? 'metrics.loopClosed' : 'metrics.loopOpen')}
          </StatusLabel>
          {loop.reasons.length > 0 && (
            <ul className="mt-1 list-disc pl-5 text-[12px] text-muted">
              {loop.reasons.map((r) => (
                <li key={r}>{r}</li>
              ))}
            </ul>
          )}
        </Callout>
      )}

      <Panel title={t('metrics.outcomesPerDay')} meta={t('metrics.outcomesTotal', { count: windowOutcomes.length })}>
        <div className="p-3">
          <DataState loading={outcomes.loading && !outcomes.data} error={outcomes.data ? null : outcomes.error} empty={false}>
            <OutcomesChart outcomes={windowOutcomes} days={days} />
          </DataState>
        </div>
      </Panel>

      <Panel
        title={t('metrics.factoryMetrics')}
        meta={metrics.data?.metrics.length}
        actions={
          metrics.data && (
            <span className="text-[11.5px] text-subtle" title={absoluteTime(metrics.data.generated_at)}>
              {t('metrics.computed', { time: relativeTime(metrics.data.generated_at) })}
            </span>
          )
        }
      >
        <DataState
          loading={metrics.loading && !metrics.data}
          error={metrics.data ? null : metrics.error}
          empty={(metrics.data?.metrics ?? []).length === 0}
          emptyTitle={t('metrics.noMetrics')}
        >
          <MetricsTable metrics={metrics.data?.metrics ?? []} />
        </DataState>
      </Panel>
    </>
  );
}
