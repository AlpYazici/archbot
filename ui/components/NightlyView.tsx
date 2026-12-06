'use client';

import { useMemo, useState } from 'react';
import { api, type FactoryEvent, type FactoryHealth, type FileRow, type Job, type Report } from '@/lib/api';
import { tEnum, translate, useT, type TKey } from '@/lib/i18n';
import { EVENT_GROUPS, eventGroup, eventTone, jobKind } from '@/lib/pipeline';
import { useLiveFetch } from '@/lib/useLiveFetch';
import { useOnce } from '@/lib/useOnce';
import {
  absoluteTime,
  cn,
  dayKeys,
  formatBytes,
  formatDuration,
  formatUsd,
  relativeTime,
  shortDate,
  type Tone,
} from '@/lib/utils';
import { Badge } from './ui/badge';
import {
  DataState,
  DocViewer,
  EmptyState,
  EventLog,
  HairGrid,
  Meter,
  Panel,
  Segmented,
  StatTile,
  PhaseBadge,
  StatusLabel,
  StatusDot,
} from './ui';

type OpenJob = (id: string) => void;

const HOUR = 3600_000;
const WINDOW = 30;
// The nightly routine's default time (UTC) until health reports the
// instance's `[schedule] nightly_at`; the weekly steps run on Mondays.
const NIGHTLY_AT = '00:15';

const fetchArchbot = () => api.getFactoryEvents(WINDOW, 1000, 'archbot.');
const fetchDeploy = () => api.getFactoryEvents(WINDOW, 500, 'deploy.');

// ---------------- schedule ----------------

function nextNightly(now: Date, at: string, mondayOnly = false): Date {
  const [hour, minute] = at.split(':').map(Number);
  const d = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate(), hour, minute));
  while (d <= now || (mondayOnly && d.getUTCDay() !== 1)) d.setUTCDate(d.getUTCDate() + 1);
  return d;
}

const inTime = (d: Date) => translate('monitor.in', { time: formatDuration((d.getTime() - Date.now()) / 1000) });
const utcStamp = (d: Date) => `${d.toISOString().slice(0, 10)} ${d.toISOString().slice(11, 16)} UTC`;

// ---------------- nightly routine ----------------

type Routine = {
  id: string;
  label: string;
  schedule: string;
  last: string | null;
  status: { label: string; tone: Tone };
  evidence: React.ReactNode;
  days: Set<string> | null; // null = the step leaves no trace to chart
};

function freshness(last: string | null, maxHours: number): { label: string; tone: Tone } {
  if (!last) return { label: translate('status.observerNever'), tone: 'neutral' };
  return Date.now() - new Date(last).getTime() > maxHours * HOUR
    ? { label: translate('status.observerStale'), tone: 'danger' }
    : { label: translate('status.observerOk'), tone: 'success' };
}

const day = (iso: string) => iso.slice(0, 10);

// One cell per day of the window (routine trace / event heat).
function DayStrip({
  days,
  height,
  cell,
}: {
  days: string[];
  height: string;
  cell: (day: string) => { title: string; className: string };
}) {
  return (
    <div className="grid grid-cols-[repeat(30,minmax(0,1fr))] gap-[2px]">
      {days.map((d) => {
        const { title, className } = cell(d);
        return <span key={d} title={title} className={cn(height, 'rounded-sm', className)} />;
      })}
    </div>
  );
}

function RoutineMatrix({ rows }: { rows: Routine[] }) {
  const t = useT();
  const days = dayKeys(WINDOW);
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[980px] text-[12px]">
        <thead>
          <tr>
            <th className="th w-[150px]">{t('monitor.col.step')}</th>
            <th className="th w-[96px]">{t('monitor.col.status')}</th>
            <th className="th w-[130px]">{t('monitor.col.lastRun')}</th>
            <th className="th">
              <span className="flex justify-between">
                <span>{t('monitor.lastDays', { count: WINDOW })}</span>
                <span className="text-subtle">{t('monitor.toToday', { from: shortDate(days[0]) })}</span>
              </span>
            </th>
            <th className="th">{t('monitor.col.evidence')}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.id} className="hover:bg-surface-2/60">
              <td className="td">
                <p className="text-[12.5px] font-medium text-text">{r.label}</p>
                <p className="mt-0.5 text-[11.5px] text-subtle">{r.schedule}</p>
              </td>
              <td className="td">
                <StatusLabel tone={r.status.tone}>{r.status.label}</StatusLabel>
              </td>
              <td className="td text-[11.5px] tabular-nums" title={r.last ? absoluteTime(r.last) : undefined}>
                {r.last ? (
                  <>
                    <span className="text-text">{relativeTime(r.last)}</span>
                    <span className="block text-subtle">{r.last.slice(0, 16).replace('T', ' ')}</span>
                  </>
                ) : (
                  <span className="text-subtle">—</span>
                )}
              </td>
              <td className="td">
                <DayStrip
                  days={days}
                  height="h-3.5"
                  cell={(d) => {
                    const ran = r.days?.has(d);
                    return {
                      title: t(r.days ? (ran ? 'monitor.dayRan' : 'monitor.dayNoTrace') : 'monitor.dayNotTracked', { day: d }),
                      className: r.days === null ? 'border border-dashed border-border' : ran ? 'bg-success/80' : 'bg-surface-2',
                    };
                  }}
                />
              </td>
              <td className="td max-w-[280px] text-[11.5px] text-muted">{r.evidence}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

// ---------------- observer report ----------------

type ObserverSummary = {
  outcomes: [string, number][];
  classes: { name: string; count: number; jobs: string[] }[];
  ciFixes: [string, number][];
};

// Parses the sections ObserverReport.to_markdown writes (observer.py).
function parseObserver(md: string): ObserverSummary {
  const out: ObserverSummary = { outcomes: [], classes: [], ciFixes: [] };
  let section = '';
  for (const line of md.split('\n')) {
    const h = /^##\s+(.*)$/.exec(line);
    if (h) {
      section = h[1].toLowerCase();
      continue;
    }
    if (section.startsWith('failure classes')) {
      const m = /^- \*\*(.+?)\*\* × (\d+): ?(.*)$/.exec(line);
      if (m) out.classes.push({ name: m[1], count: Number(m[2]), jobs: m[3].split(',').map((s) => s.trim()).filter(Boolean) });
    } else if (section === 'outcomes' || section === 'ci fixes') {
      const m = /^- ([\w./-]+): (\d+)$/.exec(line);
      if (m) (section === 'outcomes' ? out.outcomes : out.ciFixes).push([m[1], Number(m[2])]);
    }
  }
  return out;
}

function FailureClasses({ report, onOpenJob }: { report: Report | null; onOpenJob: OpenJob }) {
  const t = useT();
  const key = report ? `${report.name}@${report.mtime}` : null;
  const { data, error, loading } = useOnce(key, () => api.getReport(report!.name), t('monitor.observerReportLoad'));
  const summary = useMemo(() => (data ? parseObserver(data.content) : null), [data]);
  if (!report) return <EmptyState title={t('monitor.noObserverReport')} hint={t('monitor.noObserverReportHint')} />;
  const max = Math.max(1, ...(summary?.classes ?? []).map((c) => c.count));
  const outcomeTotal = (summary?.outcomes ?? []).reduce((n, [, v]) => n + v, 0);
  return (
    <DataState loading={loading || (!data && !error)} error={error} empty={false}>
      {summary && (
        <div>
          <p className="border-b border-border px-3 py-1.5 text-[11.5px] text-subtle">
            {t('monitor.fromReport', { name: report.name, time: relativeTime(report.mtime) })}
          </p>
          {summary.classes.length === 0 ? (
            <EmptyState title={t('monitor.noClasses')} hint={t('monitor.noClassesHint')} />
          ) : (
            <ul>
              {summary.classes
                .sort((a, b) => b.count - a.count)
                .map((c) => (
                  <li key={c.name} className="border-b border-border/70 px-3 py-2 last:border-0">
                    <div className="flex items-baseline justify-between gap-2">
                      <span className="font-mono text-[11.5px] text-text">{c.name}</span>
                      <span className="font-mono text-[12px] tabular-nums text-danger">×{c.count}</span>
                    </div>
                    <Meter value={c.count} max={max} tone="danger" className="mt-1" />
                    <div className="mt-1 flex flex-wrap gap-x-2 font-mono text-[11.5px]">
                      {c.jobs.slice(0, 6).map((j) => (
                        <button key={j} className="text-muted underline decoration-border-strong underline-offset-2 hover:text-accent" onClick={() => onOpenJob(j)}>
                          {j}
                        </button>
                      ))}
                    </div>
                  </li>
                ))}
            </ul>
          )}
          <div className="grid grid-cols-2 gap-px border-t border-border bg-border">
            <div className="bg-surface px-3 py-2">
              <p className="label mb-1">{t('monitor.outcomes')}</p>
              {summary.outcomes.length === 0 ? (
                <p className="text-[12px] text-subtle">{t('monitor.none')}</p>
              ) : (
                summary.outcomes.map(([k, v]) => (
                  <div key={k} className="mb-1">
                    <div className="flex justify-between text-[12px]">
                      <span className="text-muted">{k}</span>
                      <span className="tabular-nums text-text">{v}</span>
                    </div>
                    <Meter value={v} max={outcomeTotal} />
                  </div>
                ))
              )}
            </div>
            <div className="bg-surface px-3 py-2">
              <p className="label mb-1">{t('monitor.ciFixes')}</p>
              {summary.ciFixes.length === 0 ? (
                <p className="text-[12px] text-subtle">{t('monitor.none')}</p>
              ) : (
                summary.ciFixes.map(([k, v]) => (
                  <div key={k} className="flex justify-between text-[12px]">
                    <span className={k === 'failed' ? 'text-danger' : 'text-muted'}>{k}</span>
                    <span className="tabular-nums text-text">{v}</span>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      )}
    </DataState>
  );
}

// ---------------- reports ----------------

const REPORT_TONE: Record<Report['kind'], 'info' | 'accent' | 'neutral' | 'outline'> = {
  observer: 'info',
  retro: 'neutral',
  baseline: 'outline',
  other: 'outline',
};

function reportDate(r: Report): string {
  const m = /(\d{4})(\d{2})(\d{2})/.exec(r.name);
  return m ? `${m[1]}-${m[2]}-${m[3]}` : r.mtime.slice(0, 10);
}

function ReportList({ reports, selected, onSelect }: { reports: Report[]; selected: string | null; onSelect: (n: string) => void }) {
  return (
    <ul className="max-h-[560px] overflow-y-auto">
      {reports.map((r) => {
        const on = r.name === selected;
        return (
          <li key={r.name}>
            <button
              onClick={() => onSelect(r.name)}
              aria-current={on ? 'true' : undefined}
              className={cn(
                'relative grid w-full grid-cols-[72px_minmax(0,1fr)_auto] items-center gap-2 border-b border-border/70 px-3 py-2 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/30',
                on ? 'bg-accent-soft/50' : 'hover:bg-surface-2'
              )}
            >
              {on && <span className="absolute inset-y-0 left-0 w-[2px] bg-accent" aria-hidden />}
              <Badge tone={REPORT_TONE[r.kind]} className="justify-center">
                {tEnum('monitor.reportKind', r.kind)}
              </Badge>
              <span className="min-w-0">
                <span className="block font-mono text-[11.5px] tabular-nums text-text">{reportDate(r)}</span>
                <span className="block truncate font-mono text-[11.5px] text-subtle">{r.name}</span>
              </span>
              <span className="text-right font-mono text-[11.5px] tabular-nums text-muted">
                {formatBytes(r.size)}
                <span className="block text-subtle">{relativeTime(r.mtime)}</span>
              </span>
            </button>
          </li>
        );
      })}
    </ul>
  );
}

function ReportReader({ report }: { report: Report }) {
  const t = useT();
  const { data, error } = useOnce(`${report.name}@${report.mtime}`, () => api.getReport(report.name), t('monitor.reportLoad'));
  return <DocViewer name={report.name} content={data?.content ?? null} error={error} meta={absoluteTime(report.mtime)} />;
}

// ---------------- autonomous activity ----------------

function heat(n: number): string {
  if (n === 0) return 'bg-surface-2';
  if (n === 1) return 'bg-accent-fill/25';
  if (n <= 3) return 'bg-accent-fill/50';
  if (n <= 7) return 'bg-accent-fill/75';
  return 'bg-accent-fill';
}

function ActivityMatrix({
  events,
  selected,
  onSelect,
}: {
  events: FactoryEvent[];
  selected: string;
  onSelect: (g: string) => void;
}) {
  const t = useT();
  const days = dayKeys(WINDOW);
  const rows = useMemo(
    () =>
      EVENT_GROUPS.map((g) => {
        const mine = events.filter((e) => eventGroup(e.kind) === g.id);
        const perDay = new Map<string, number>();
        for (const e of mine) perDay.set(day(e.ts), (perDay.get(day(e.ts)) ?? 0) + 1);
        return { group: g, total: mine.length, last: mine[0]?.ts ?? null, kind: mine[0]?.kind ?? g.prefixes[0], perDay };
      }),
    [events]
  );
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[980px] text-[12px]">
        <thead>
          <tr>
            <th className="th w-[210px]">{t('monitor.col.activity')}</th>
            <th className="th w-[64px] text-right">{WINDOW}d</th>
            <th className="th w-[96px] text-right">{t('monitor.col.last')}</th>
            <th className="th">
              <span className="flex justify-between">
                <span>{t('monitor.perDay')}</span>
                <span className="text-subtle">{t('monitor.toToday', { from: shortDate(days[0]) })}</span>
              </span>
            </th>
          </tr>
        </thead>
        <tbody>
          {rows.map(({ group, total, last, kind, perDay }) => {
            const on = selected === group.id;
            return (
              <tr
                key={group.id}
                className={cn('cursor-pointer', on ? 'bg-surface-2' : 'hover:bg-surface-2/60')}
                onClick={() => onSelect(on ? 'all' : group.id)}
                title={t(group.hint)}
              >
                <td className="td py-1.5">
                  <span className="flex items-center gap-2">
                    <StatusDot tone={total ? eventTone(kind) : 'neutral'} hollow={!total} />
                    <span className={cn('text-[12px]', total ? 'text-text' : 'text-subtle')}>{t(group.label)}</span>
                  </span>
                </td>
                <td className={cn('td num py-1.5 text-[12px]', total ? 'text-text' : 'text-subtle')}>{total}</td>
                <td className="td num py-1.5 text-[11px] text-muted" title={last ? absoluteTime(last) : undefined}>
                  {last ? relativeTime(last) : '—'}
                </td>
                <td className="td py-1.5">
                  <DayStrip
                    days={days}
                    height="h-3"
                    cell={(d) => {
                      const n = perDay.get(d) ?? 0;
                      return { title: t('monitor.dayCount', { day: d, count: n }), className: heat(n) };
                    }}
                  />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

// The factory's own agent runs (nightly scans, repo maps, Slack answers):
// not tracker work, so listed here instead of on the work pages. Each opens
// its job page — the agent's note and its conversation.
function BackgroundRuns({ jobs, onOpenJob }: { jobs: Job[]; onOpenJob: OpenJob }) {
  const t = useT();
  return (
    <ul>
      {jobs.map((j) => (
        <li key={j.id}>
          <button
            onClick={() => onOpenJob(j.id)}
            className="grid w-full grid-cols-[minmax(0,1fr)_auto] items-center gap-3 border-b border-border/70 px-4 py-2 text-left last:border-0 hover:bg-surface-2"
          >
            <span className="min-w-0">
              <span className="block truncate text-[13px] font-medium">{j.title}</span>
              <span className="block truncate text-[11.5px] text-muted">{j.summary ?? t('monitor.runNoNote')}</span>
            </span>
            <span className="flex items-center gap-3 text-[12px] tabular-nums text-muted">
              <PhaseBadge phase={j.phase} />
              <span>{formatUsd(j.usage_total.cost_usd)}</span>
              <span>{relativeTime(j.updated_at)}</span>
            </span>
          </button>
        </li>
      ))}
    </ul>
  );
}

// ---------------- the screen ----------------

// The nightly routine (`archbot scheduler`): each step's last trace, the
// reports it wrote, what the observer found and what the bot did on its own.
export function NightlyView({
  health,
  jobs,
  onOpenJob,
}: {
  health: FactoryHealth | null;
  jobs: Job[] | null;
  onOpenJob: OpenJob;
}) {
  const t = useT();
  const runs = useMemo(
    () => (jobs ?? []).filter((j) => jobKind(j) === 'insight').sort((a, b) => b.updated_at.localeCompare(a.updated_at)).slice(0, 50),
    [jobs]
  );
  const archbot = useLiveFetch(['factory'], fetchArchbot, t('monitor.loadEvents'));
  const deploy = useLiveFetch(['factory'], fetchDeploy, t('monitor.loadDeploy'));
  const reports = useLiveFetch(['factory'], api.getReports, t('monitor.loadReports'));
  const backups = useLiveFetch(['factory'], api.getBackups, t('monitor.loadBackups'));
  const candidates = useLiveFetch(['factory'], api.getFactoryCandidates, t('monitor.loadCandidates'));
  const [group, setGroup] = useState('all');
  const [picked, setPicked] = useState<string | null>(null);

  const events = useMemo(
    () => [...(archbot.data ?? []), ...(deploy.data ?? [])].sort((a, b) => b.id - a.id),
    [archbot.data, deploy.data]
  );
  const reportList = reports.data ?? [];
  const latestObserver = reportList.find((r) => r.kind === 'observer') ?? null;
  const latestRetro = reportList.find((r) => r.kind === 'retro') ?? null;
  const report = reportList.find((r) => r.name === picked) ?? reportList[0] ?? null;

  const now = new Date();
  const nightlyAt = health?.nightly_at ?? NIGHTLY_AT;
  const nextRun = nextNightly(now, nightlyAt);
  const nextRetro = nextNightly(now, nightlyAt, true);

  const routine: Routine[] = useMemo(() => {
    // A step that leaves an event of `kind` each time it runs.
    const eventStep = ([id, label, schedule, kind, maxH, what]: readonly [string, TKey, TKey, string, number, TKey]): Routine => {
      const evs = events.filter((e) => e.kind === kind);
      return {
        id,
        label: t(label),
        schedule: t(schedule),
        last: evs[0]?.ts ?? null,
        status: freshness(evs[0]?.ts ?? null, maxH),
        evidence: (
          <span>
            <span className="font-mono">{kind}</span> · {t(what)}
          </span>
        ),
        days: new Set(evs.map((e) => day(e.ts))),
      };
    };
    const bk: FileRow[] = backups.data ?? [];
    const obsEvents = events.filter((e) => e.kind === 'archbot.observer');
    const obsDays = new Set([
      ...obsEvents.map((e) => day(e.ts)),
      ...reportList.filter((r) => r.kind === 'observer').map((r) => reportDate(r)),
    ]);
    return [
      {
        id: 'backup',
        label: t('monitor.step.backup'),
        schedule: t('monitor.schedule.daily'),
        last: bk[0]?.mtime ?? null,
        status: freshness(bk[0]?.mtime ?? null, 26),
        evidence: bk[0] ? (
          <span className="font-mono">
            {t('monitor.evidence.backup', { name: bk[0].name, size: formatBytes(bk[0].size), count: bk.length })}
          </span>
        ) : (
          t('monitor.evidence.noBackup')
        ),
        days: new Set(bk.map((b) => day(b.mtime))),
      },
      {
        id: 'observe',
        label: t('monitor.step.observe'),
        schedule: t('monitor.schedule.daily'),
        last: health?.last_observer ?? obsEvents[0]?.ts ?? null,
        status: health
          ? health.last_observer
            ? health.observer_stale
              ? { label: t('status.observerStale'), tone: 'danger' }
              : { label: t('status.observerOk'), tone: 'success' }
            : { label: t('status.observerNever'), tone: 'neutral' }
          : { label: '—', tone: 'neutral' },
        evidence: latestObserver ? (
          <span className="font-mono">{t('monitor.evidence.observer', { name: latestObserver.name })}</span>
        ) : (
          t('monitor.evidence.observerNone')
        ),
        days: obsDays,
      },
      ...(
        [
          ['draft_rules', 'monitor.step.draftRules', 'monitor.schedule.daily', 'archbot.rules_drafted', 26, 'monitor.what.draftRules'],
        ] as const
      ).map(eventStep),
      {
        id: 'sweep',
        label: t('monitor.step.sweep'),
        schedule: t('monitor.schedule.daily'),
        last: null,
        status: { label: t('monitor.untracked'), tone: 'neutral' },
        evidence: t('monitor.evidence.sweep'),
        days: null,
      },
      ...(
        [
          ['knowledge', 'monitor.step.knowledge', 'monitor.schedule.daily', 'archbot.knowledge', 26, 'monitor.what.knowledge'],
          ['scan', 'monitor.step.scan', 'monitor.schedule.nightly', 'archbot.scan', 26, 'monitor.what.scan'],
          ['slack_notes', 'monitor.step.slackNotes', 'monitor.schedule.daily', 'archbot.slack_notes', 26, 'monitor.what.slackNotes'],
        ] as const
      ).map(eventStep),
      {
        id: 'digest',
        label: t('monitor.step.digest'),
        schedule: t('monitor.schedule.daily'),
        last: null,
        status: { label: t('monitor.untracked'), tone: 'neutral' },
        evidence: t('monitor.evidence.digest'),
        days: null,
      },
      {
        id: 'retro',
        label: t('monitor.step.retro'),
        schedule: t('monitor.schedule.mondays'),
        last: latestRetro?.mtime ?? null,
        status: freshness(latestRetro?.mtime ?? null, 8 * 24 + 2),
        evidence: latestRetro ? <span className="font-mono">{latestRetro.name}</span> : t('monitor.evidence.noRetro'),
        days: new Set(reportList.filter((r) => r.kind === 'retro').map((r) => reportDate(r))),
      },
      eventStep(['insights', 'monitor.step.insights', 'monitor.schedule.weekly', 'archbot.insights', 8 * 24 + 2, 'monitor.what.insights']),
    ];
  }, [backups.data, events, reportList, health, latestObserver, latestRetro, t]);

  const labelOf = (id: string) => {
    const g = EVENT_GROUPS.find((x) => x.id === id);
    return g ? t(g.label) : id;
  };
  const logEvents = group === 'all' ? events : events.filter((e) => eventGroup(e.kind) === group);
  const failing = routine.filter((r) => r.status.tone === 'danger').length;
  const tracked = routine.filter((r) => r.days !== null).length;
  const fresh = routine.filter((r) => r.status.tone === 'success').length;

  return (
    <>
      <HairGrid className="grid-cols-2 xl:grid-cols-4">
        <StatTile
          label={t('monitor.nextNightly')}
          value={nextRun.toISOString().slice(11, 16)}
          hint={t('monitor.nextNightlyHint', { in: inTime(nextRun), at: nightlyAt })}
        />
        <StatTile label={t('monitor.nextRetro')} value={shortDate(nextRetro.toISOString())} hint={t('monitor.nextRetroHint', { in: inTime(nextRetro) })} />
        <StatTile
          label={t('monitor.health')}
          value={failing ? t('monitor.healthStale', { count: failing }) : fresh === tracked ? t('status.observerOk') : `${fresh}/${tracked}`}
          tone={failing ? 'danger' : fresh === tracked ? 'success' : 'warning'}
          hint={t('monitor.healthHint', { fresh, tracked })}
        />
        <StatTile label={t('monitor.reports')} value={reportList.length} hint={latestObserver ? t('monitor.latestReport', { time: relativeTime(latestObserver.mtime) }) : t('monitor.noReportsYet')} />
      </HairGrid>

      <Panel
        title={t('monitor.nightly')}
        meta={t('monitor.nextAt', { at: utcStamp(nextRun) })}
        tone={failing ? 'danger' : undefined}
        actions={<span className="label text-subtle">{t('monitor.nightlySummary')}</span>}
      >
        <DataState loading={backups.loading && reports.loading && !reports.data} error={null} empty={false}>
          <RoutineMatrix rows={routine} />
        </DataState>
      </Panel>

      <Panel title={t('monitor.backgroundRuns')} meta={runs.length || undefined} actions={<span className="label text-subtle">{t('monitor.backgroundRunsMeta')}</span>}>
        <DataState loading={jobs === null} error={null} empty={runs.length === 0} emptyTitle={t('monitor.noBackgroundRuns')}>
          <BackgroundRuns jobs={runs} onOpenJob={onOpenJob} />
        </DataState>
      </Panel>

      <div className="grid gap-6 xl:grid-cols-12">
        <Panel className="xl:col-span-4" title={t('monitor.reports')} meta={reportList.length || undefined} actions={<span className="label text-subtle">{t('monitor.reportsDir')}</span>}>
          <DataState
            loading={reports.loading && !reports.data}
            error={reports.data ? null : reports.error}
            empty={reportList.length === 0}
            emptyTitle={t('monitor.noReports')}
            emptyHint={t('monitor.noReportsHint')}
          >
            <ReportList reports={reportList} selected={report?.name ?? null} onSelect={setPicked} />
          </DataState>
        </Panel>
        <div className="min-w-0 xl:col-span-8">
          {report ? (
            <ReportReader key={report.name} report={report} />
          ) : (
            <Panel title={t('monitor.reportReader')}>
              <EmptyState title={t('monitor.nothingToRead')} hint={t('monitor.nothingToReadHint')} />
            </Panel>
          )}
        </div>
      </div>

      <div className="grid gap-6 xl:grid-cols-12">
        <Panel className="xl:col-span-4" title={t('monitor.failureClasses')} meta={t('monitor.latestObserver')}>
          <DataState loading={reports.loading && !reports.data} error={null} empty={false}>
            <FailureClasses report={latestObserver} onOpenJob={onOpenJob} />
          </DataState>
        </Panel>
        <Panel className="xl:col-span-8" title={t('monitor.candidates')} meta={candidates.data?.length || undefined} actions={<span className="label text-subtle">{t('monitor.candidatesMeta')}</span>}>
          <DataState
            loading={candidates.loading && !candidates.data}
            error={candidates.data ? null : candidates.error}
            empty={(candidates.data ?? []).length === 0}
            emptyTitle={t('monitor.noCandidates')}
            emptyHint={t('monitor.noCandidatesHint')}
          >
            <div className="max-h-[360px] overflow-auto">
              <table className="w-full min-w-[720px] text-[12px]">
                <thead>
                  <tr>
                    <th className="th w-[56px] text-right">#</th>
                    <th className="th">{t('monitor.col.when')}</th>
                    <th className="th">{t('monitor.col.source')}</th>
                    <th className="th">{t('monitor.col.title')}</th>
                    <th className="th">{t('monitor.col.fingerprint')}</th>
                    <th className="th">{t('monitor.col.status')}</th>
                    <th className="th">{t('monitor.col.issue')}</th>
                  </tr>
                </thead>
                <tbody>
                  {[...(candidates.data ?? [])].reverse().map((c) => (
                    <tr key={c.id} className="hover:bg-surface-2">
                      <td className="td num text-[11px] text-subtle">{c.id}</td>
                      <td className="td whitespace-nowrap text-[11.5px] text-muted" title={absoluteTime(c.ts)}>
                        {relativeTime(c.ts)}
                      </td>
                      <td className="td text-[11.5px] text-muted">{c.source}</td>
                      <td className="td text-text">{c.title}</td>
                      <td className="td max-w-[180px] truncate font-mono text-[11.5px] text-subtle" title={c.fingerprint}>
                        {c.fingerprint}
                      </td>
                      <td className="td">
                        <Badge tone={c.status === 'open' ? 'warning' : c.status === 'accepted' ? 'success' : 'neutral'}>{tEnum('monitor.candidateStatus', c.status)}</Badge>
                      </td>
                      <td className="td font-mono text-[11px] text-muted">{c.issue ?? '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </DataState>
        </Panel>
      </div>

      <Panel
        title={t('monitor.activity')}
        meta={t('monitor.activityMeta', { count: events.length, days: WINDOW })}
        actions={<span className="label text-subtle">{t('monitor.activityHint')}</span>}
      >
        <DataState
          loading={archbot.loading && !archbot.data}
          error={archbot.data ? null : archbot.error}
          empty={false}
        >
          <ActivityMatrix events={events} selected={group} onSelect={setGroup} />
        </DataState>
      </Panel>

      <Panel
        title={t('monitor.actionLog')}
        meta={group === 'all' ? t('common.all') : labelOf(group)}
        actions={
          <Segmented
            label={t('monitor.eventGroup')}
            value={group === 'all' ? 'all' : 'one'}
            onChange={(v) => v === 'all' && setGroup('all')}
            options={[
              { value: 'all', label: t('common.all') },
              ...(group === 'all' ? [] : [{ value: 'one', label: labelOf(group) }]),
            ]}
          />
        }
      >
        {logEvents.length === 0 ? (
          <EmptyState
            title={t(group === 'all' ? 'monitor.noActions' : 'monitor.noEventsOfKind')}
            hint={t('monitor.noActionsHint')}
          />
        ) : (
          <EventLog events={logEvents.slice(0, 300)} onOpenJob={onOpenJob} className="max-h-[420px]" />
        )}
      </Panel>
    </>
  );
}
