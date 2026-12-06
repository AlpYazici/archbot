'use client';

import { LogOut, Menu } from 'lucide-react';
import { api, type FactoryHealth, type Job, type Status } from '@/lib/api';
import { useStreamConnected } from '@/lib/events';
import { DICTS, LOCALES, tEnum, useLocale, useT } from '@/lib/i18n';
import { isLive } from '@/lib/pipeline';
import { useOnce } from '@/lib/useOnce';
import { absoluteTime, cn, elapsed, formatUsd, relativeTime, type Tone } from '@/lib/utils';
import { Button } from './ui/button';
import { Segmented, StatusDot, TONE_TEXT } from './ui';

function Cell({
  label,
  children,
  tone,
  live,
  title,
  className,
  onClick,
}: {
  label: string;
  children: React.ReactNode;
  tone?: Tone;
  live?: boolean;
  title?: string;
  className?: string;
  onClick?: () => void;
}) {
  const Tag = onClick ? 'button' : 'div';
  return (
    <Tag
      onClick={onClick}
      className={cn(
        'flex h-full shrink-0 items-center gap-2 border-r border-border px-3',
        onClick && 'hover:bg-surface-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/30',
        className
      )}
      title={title}
    >
      <span className="text-[11.5px] text-subtle">{label}</span>
      <span
        className={cn(
          'inline-flex items-center gap-1.5 text-[12px] font-medium tabular-nums',
          tone ? TONE_TEXT[tone] : 'text-text'
        )}
      >
        {tone && <StatusDot tone={tone} live={live} />}
        {children}
      </span>
    </Tag>
  );
}

// System status strip: write mode, pause switch, observer health, the Jira /
// GitHub polling and Slack (both open Settings › Connections), live runs,
// today's spend, stream connection, the language switch and signing out.
export function StatusBar({
  status,
  health,
  jobs,
  onMenu,
  onConnections,
}: {
  status: Status | null;
  health: FactoryHealth | null;
  jobs: Job[] | null;
  onMenu: () => void;
  onConnections: () => void;
}) {
  const t = useT();
  const { locale, setLocale } = useLocale();
  const connected = useStreamConnected();
  const session = useOnce('session', api.getSession, t('common.requestFailed'));
  const live = jobs ? jobs.filter(isLive).length : null;
  const today = status?.usage_today;
  // A source is failing when its last error is newer than its last good poll.
  const polls = Object.entries(health?.poll ?? {});
  const failing = polls.filter(([, p]) => p.last_error_at && (!p.last_ok || p.last_error_at > p.last_ok));
  const pollTone: Tone = polls.length === 0 ? 'neutral' : failing.length ? 'danger' : polls.every(([, p]) => p.last_ok) ? 'success' : 'warning';
  const slack = health?.slack;

  const logout = async () => {
    try {
      await api.logout();
    } finally {
      window.location.reload();
    }
  };

  return (
    <header className="sticky top-0 z-30 flex h-12 items-stretch border-b border-border bg-surface">
      <button
        onClick={onMenu}
        aria-label={t('status.openMenu')}
        className="flex w-11 items-center justify-center text-muted hover:text-text md:hidden"
      >
        <Menu className="h-4 w-4" />
      </button>
      <div className="flex min-w-0 flex-1 items-stretch overflow-x-auto">
        <Cell
          label={t('status.mode')}
          tone={status ? (status.dry_run ? 'warning' : 'success') : undefined}
          title={t(status?.dry_run ? 'status.dryRunTitle' : 'status.liveTitle')}
        >
          {status ? t(status.dry_run ? 'status.dryRun' : 'status.live') : '—'}
        </Cell>
        <Cell
          label={t('status.factory')}
          tone={health ? (health.paused ? 'warning' : 'success') : undefined}
          title={health?.paused ? t('status.pausedTitle') : undefined}
        >
          {health ? t(health.paused ? 'status.paused' : 'status.running') : '—'}
        </Cell>
        <Cell
          label={t('status.observer')}
          tone={health ? (health.observer_stale ? 'danger' : 'success') : undefined}
          title={
            health?.last_observer
              ? t('status.observerLast', { time: absoluteTime(health.last_observer) })
              : t('status.observerNever')
          }
        >
          {health
            ? health.last_observer
              ? `${t(health.observer_stale ? 'status.observerStale' : 'status.observerOk')} · ${elapsed(health.last_observer)}`
              : t('status.observerNever')
            : '—'}
        </Cell>
        <Cell
          label={t('status.sync')}
          tone={health ? pollTone : undefined}
          onClick={onConnections}
          title={
            polls.length
              ? polls
                  .map(([name, p]) =>
                    p.last_error_at && (!p.last_ok || p.last_error_at > p.last_ok)
                      ? `${tEnum('status.source', name)}: ${p.last_error ?? ''}`
                      : `${tEnum('status.source', name)}: ${p.last_ok ? relativeTime(p.last_ok) : t('status.syncWaiting')}`
                  )
                  .join('\n')
              : t('status.syncOffTitle')
          }
          className="max-md:hidden"
        >
          {!health ? '—' : polls.length === 0 ? t('status.syncOff') : failing.length ? t('status.syncError') : pollTone === 'success' ? t('status.syncOk') : t('status.syncWaiting')}
        </Cell>
        {slack?.enabled && (
          <Cell
            label={t('status.slack')}
            tone={slack.connected ? 'success' : 'danger'}
            onClick={onConnections}
            title={slack.connected ? t('status.slackUpTitle', { time: slack.last_event ? relativeTime(slack.last_event) : '—' }) : slack.last_error ?? undefined}
            className="max-md:hidden"
          >
            {t(slack.connected ? 'status.connected' : 'status.down')}
          </Cell>
        )}
        <Cell label={t('status.liveRuns')} tone={live ? 'accent' : 'neutral'} live={!!live} className="max-sm:hidden">
          {live ?? '—'}
        </Cell>
        <Cell
          label={t('status.spendToday')}
          title={today ? t('status.runsToday', { count: today.runs }) : undefined}
          className="max-lg:hidden"
        >
          {today ? formatUsd(today.cost_usd) : '—'}
          {today && <span className="font-normal text-subtle">· {t('status.runsShort', { count: today.runs })}</span>}
        </Cell>
        <Cell
          label={t('status.stream')}
          tone={connected ? 'success' : 'danger'}
          title={t(connected ? 'status.streamUp' : 'status.streamDown')}
          className="ml-auto border-l border-r-0 max-lg:hidden"
        >
          {t(connected ? 'status.connected' : 'status.down')}
        </Cell>
      </div>
      <div className="flex shrink-0 items-center border-l border-border px-2">
        <Segmented
          label={t('locale.label')}
          value={locale}
          onChange={setLocale}
          options={LOCALES.map((l) => ({ value: l, label: DICTS[l]['locale.name'] }))}
        />
        {session.data?.token && (
          <Button variant="ghost" size="icon" className="ml-1" onClick={logout} aria-label={t('status.logout')} title={t('status.logout')}>
            <LogOut />
          </Button>
        )}
      </div>
    </header>
  );
}
