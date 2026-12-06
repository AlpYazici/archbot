'use client';

import { useMemo } from 'react';
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import type { Usage } from '@/lib/api';
import { formatNumber, useT } from '@/lib/i18n';
import { dayKeys, formatUsd, shortDate } from '@/lib/utils';

// Recharts pieces shared by the chart screens (Usage, Metrics). Only these
// two screens import recharts, and both load lazily.

export const AXIS = { fontSize: 11, fill: 'rgb(var(--muted))', fontFamily: 'var(--font-geist-sans), system-ui, sans-serif' };

export function ChartTooltip({
  active,
  payload,
  label,
  money,
}: {
  active?: boolean;
  payload?: { name?: string; value?: number; color?: string }[];
  label?: string;
  money?: boolean;
}) {
  if (!active || !payload?.length) return null;
  return (
    <div className="rounded-md border border-border bg-surface px-2.5 py-1.5 text-[12px] shadow-lg">
      <p className="mb-0.5 text-text">{label}</p>
      {payload.map((p) => (
        <p key={p.name} className="flex items-center gap-1.5 tabular-nums text-muted">
          <span className="h-2 w-2 rounded-sm" style={{ background: p.color }} />
          {p.name}: <span className="text-text">{money ? formatUsd(p.value ?? 0) : p.value}</span>
        </p>
      ))}
    </div>
  );
}

// Evenly spaced y-axis ticks at a 1/2/5 x 10^k step, so a small spend never
// rounds to duplicate whole-dollar labels.
function niceTicks(max: number, count = 4): { ticks: number[]; step: number } {
  const raw = Math.max(max, 0.01) / count;
  const pow = 10 ** Math.floor(Math.log10(raw));
  const step = ([1, 2, 5, 10].find((m) => m * pow >= raw) ?? 10) * pow;
  return { ticks: Array.from({ length: Math.ceil(max / step) + 1 }, (_, i) => +(i * step).toFixed(6)), step };
}

export function CostChart({ byDay, days }: { byDay: (Usage & { date: string })[]; days: number }) {
  const t = useT();
  const data = useMemo(() => {
    const m = new Map(byDay.map((d) => [d.date, d]));
    return dayKeys(days).map((date) => ({ date, cost: m.get(date)?.cost_usd ?? 0, runs: m.get(date)?.runs ?? 0 }));
  }, [byDay, days]);
  const { ticks, step } = useMemo(() => niceTicks(Math.max(0, ...data.map((d) => d.cost))), [data]);
  const digits = Number.isInteger(step) ? 0 : 2;
  return (
    <ResponsiveContainer width="100%" height={210}>
      <BarChart data={data} margin={{ top: 8, right: 8, left: -8, bottom: 0 }}>
        <CartesianGrid vertical={false} stroke="rgb(var(--border))" />
        <XAxis dataKey="date" tickFormatter={shortDate} tick={AXIS} axisLine={{ stroke: 'rgb(var(--border-strong))' }} tickLine={false} minTickGap={16} />
        <YAxis tick={AXIS} axisLine={false} tickLine={false} width={48} ticks={ticks} domain={[0, ticks[ticks.length - 1]]} tickFormatter={(v: number) => formatNumber(v, { style: 'currency', currency: 'USD', minimumFractionDigits: digits, maximumFractionDigits: digits })} />
        <Tooltip cursor={{ fill: 'rgb(var(--surface-2))' }} content={<ChartTooltip money />} />
        <Bar dataKey="cost" name={t('charts.cost')} fill="rgb(var(--series-1))" radius={[3, 3, 0, 0]} maxBarSize={22} isAnimationActive={false} />
      </BarChart>
    </ResponsiveContainer>
  );
}
