'use client';

// App-level shared primitives of the operations console (built on the
// shadcn-style pieces in components/ui/). Import from here; do not re-write
// this markup inline.

import { Fragment, useEffect, useMemo, useRef, useState } from 'react';
import {
  ArrowDown,
  ArrowUp,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  CornerDownLeft,
  ExternalLink,
  Loader2,
  MessageSquare,
  Search,
  WrapText,
  X,
} from 'lucide-react';
import { apiProject, type FactoryEvent, type Job, type Run } from '@/lib/api';
import { formatNumber, tEnum, useT } from '@/lib/i18n';
import { eventLabel, eventNote, eventTone, jobKind, runOutcome, runPhaseLabel, type RunOutcome } from '@/lib/pipeline';
import {
  absoluteTime,
  clip,
  clockTime,
  cn,
  formatDuration,
  formatUsd,
  phaseLabel,
  phaseTone,
  relativeTime,
  riskTone,
  shortDate,
  type Tone,
} from '@/lib/utils';
import { Badge } from './ui/badge';
import { Button } from './ui/button';
import { Card, CardHeader, CardTitle } from './ui/card';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from './ui/dialog';
import { Tabs, TabsList, TabsTrigger } from './ui/tabs';

// ---------------- indicators ----------------

// Solid fill class per tone (squares, bars, meters).
export const TONE_FILL: Record<Tone, string> = {
  neutral: 'bg-subtle',
  accent: 'bg-accent',
  success: 'bg-success',
  warning: 'bg-warning',
  danger: 'bg-danger',
  info: 'bg-info',
};

// Text class per tone.
export const TONE_TEXT: Record<Tone, string> = {
  neutral: 'text-muted',
  accent: 'text-accent',
  success: 'text-success',
  warning: 'text-warning',
  danger: 'text-danger',
  info: 'text-info',
};

// Small round status dot; `live` pulses (running items only).
export function StatusDot({
  tone = 'neutral',
  live = false,
  hollow = false,
  title,
  className,
}: {
  tone?: Tone;
  live?: boolean;
  hollow?: boolean;
  title?: string;
  className?: string;
}) {
  return (
    <span
      role={title ? 'img' : undefined}
      aria-label={title}
      title={title}
      className={cn(
        'inline-block h-1.5 w-1.5 shrink-0 rounded-full',
        hollow ? 'border border-border-strong' : TONE_FILL[tone],
        live && 'live-pulse',
        className
      )}
    />
  );
}

// Status word with its dot ("● Live").
export function StatusLabel({
  tone,
  live,
  children,
  className,
}: {
  tone: Tone;
  live?: boolean;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <span
      className={cn(
        'inline-flex items-center gap-1.5 text-[12px] font-medium',
        TONE_TEXT[tone],
        className
      )}
    >
      <StatusDot tone={tone} live={live} />
      {children}
    </span>
  );
}

// Thin horizontal meter (share of a whole).
export function Meter({
  value,
  max,
  tone = 'neutral',
  className,
  title,
}: {
  value: number;
  max: number;
  tone?: Tone;
  className?: string;
  title?: string;
}) {
  const pct = max > 0 ? Math.max(0, Math.min(100, (value / max) * 100)) : 0;
  return (
    <div className={cn('h-1 w-full overflow-hidden rounded-full bg-border', className)} title={title}>
      <div className={cn('h-full rounded-full', TONE_FILL[tone])} style={{ width: `${pct}%` }} />
    </div>
  );
}

// Usage against a cap, as "used / cap" with a bar. A cap of 0 or null means
// unlimited: the used figure alone, no bar. Warning from 80 %, danger at the cap.
export function CapMeter({
  used,
  cap,
  format = (n) => String(n),
  className,
}: {
  used: number;
  cap: number | null | undefined;
  format?: (n: number) => string;
  className?: string;
}) {
  const t = useT();
  const c = cap && cap > 0 ? cap : 0;
  const limited = c > 0;
  const tone: Tone = !limited ? 'neutral' : used >= c ? 'danger' : used >= c * 0.8 ? 'warning' : 'accent';
  return (
    <div className={cn('flex min-w-[120px] flex-col gap-1', className)}>
      <span className="text-[12px] tabular-nums text-muted">
        <span className={cn('font-medium', limited && used >= c ? 'text-danger' : 'text-text')}>{format(used)}</span>
        {limited ? ` / ${format(c)}` : ` · ${t('ui.capNoLimit')}`}
      </span>
      {limited && <Meter value={used} max={c} tone={tone} />}
    </div>
  );
}

// Inline SVG sparkline: hairline polyline and a faint area.
// Hover shows each point's label/value via native <title> per segment.
export function Sparkline({
  values,
  labels,
  format = (v) => String(v),
  height = 28,
  className,
  tone = 'accent',
}: {
  values: number[];
  labels?: string[];
  format?: (v: number) => string;
  height?: number;
  className?: string;
  tone?: Tone;
}) {
  const w = 100;
  const n = values.length;
  if (n === 0) return null;
  const max = Math.max(...values, 0);
  const min = 0;
  const span = max - min || 1;
  const x = (i: number) => (n === 1 ? w : (i / (n - 1)) * w);
  const y = (v: number) => height - 2 - ((v - min) / span) * (height - 4);
  const pts = values.map((v, i) => `${x(i)},${y(v)}`).join(' ');
  const stroke = `rgb(var(--${tone === 'neutral' ? 'muted' : tone}))`;
  return (
    <svg
      viewBox={`0 0 ${w} ${height}`}
      preserveAspectRatio="none"
      className={cn('block w-full overflow-visible', className)}
      style={{ height }}
      aria-hidden
    >
      <line x1="0" x2={w} y1={height - 0.5} y2={height - 0.5} stroke="rgb(var(--border))" strokeWidth="1" vectorEffect="non-scaling-stroke" />
      <polygon points={`0,${height} ${pts} ${w},${height}`} fill={stroke} opacity="0.08" />
      <polyline points={pts} fill="none" stroke={stroke} strokeWidth="1.5" vectorEffect="non-scaling-stroke" strokeLinejoin="round" />
      {values.map((v, i) => (
        <rect key={i} x={x(i) - w / n / 2} y="0" width={w / n} height={height} fill="transparent">
          <title>{`${labels?.[i] ?? i + 1}: ${format(v)}`}</title>
        </rect>
      ))}
    </svg>
  );
}

// ---------------- tags ----------------

export function PhaseBadge({ phase, className }: { phase: string; className?: string }) {
  return (
    <Badge tone={phaseTone(phase)} className={className}>
      {phaseLabel(phase)}
    </Badge>
  );
}

const PR_TONE: Record<string, Tone> = { open: 'info', draft: 'neutral', merged: 'success', closed: 'danger' };

// GitHub state of a PR: open / draft / merged / closed (nothing when unknown).
export function PrStateBadge({ state, draft }: { state: string | null | undefined; draft?: boolean }) {
  if (!state) return null;
  const s = draft && state === 'open' ? 'draft' : state;
  return <Badge tone={PR_TONE[s] ?? 'neutral'}>{tEnum('prState', s)}</Badge>;
}

// Project (under "All projects" only), kind (analysis / PR review), risk
// class and tier tags of a job. Tier comes from the job's recorded outcome
// when there is one.
export function JobBadges({
  job,
  tier,
}: {
  job: Pick<Job, 'id' | 'risk_class' | 'risk_paths' | 'project'>;
  tier?: string | null;
}) {
  const t = useT();
  const kind = jobKind(job);
  return (
    <>
      {!apiProject() && job.project && (
        <Badge tone="outline" title={t('jobBadge.projectTitle')}>
          {job.project}
        </Badge>
      )}
      {kind !== 'task' && <Badge tone="info">{tEnum('kind', kind)}</Badge>}
      {tier && tier !== 'standard' && (
        <Badge tone={tier === 'hotfix' ? 'danger' : 'outline'}>{tEnum('tier', tier)}</Badge>
      )}
      {job.risk_class && (
        // On hover: why — the paths the policy's high-risk patterns matched.
        <Badge tone={riskTone(job.risk_class)} title={[t('jobBadge.riskTitle'), ...job.risk_paths].join('\n')}>
          {t('jobBadge.risk', { risk: tEnum('risk', job.risk_class) })}
        </Badge>
      )}
    </>
  );
}

// External link: underline on hover, "↗" affordance.
export function ExtLink({
  href,
  children,
  className,
  onClick,
}: {
  href: string;
  children: React.ReactNode;
  className?: string;
  onClick?: (e: React.MouseEvent) => void;
}) {
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      onClick={onClick}
      className={cn(
        'inline-flex items-center gap-1 text-accent decoration-accent/40 underline-offset-[3px] hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30',
        className
      )}
    >
      {children}
      <ExternalLink className="h-3 w-3 shrink-0" />
    </a>
  );
}

// Relative time ("5 min ago") with the absolute one on hover.
export function TimeAgo({ iso, className }: { iso: string; className?: string }) {
  return (
    <time dateTime={iso} title={absoluteTime(iso)} className={cn('whitespace-nowrap tabular-nums', className)}>
      {relativeTime(iso)}
    </time>
  );
}

// Inline text action in the accent color ("Show 12 more", "Open the Changes tab").
export function TextButton({
  onClick,
  children,
  className,
}: {
  onClick: () => void;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        'self-start rounded text-[12px] font-medium text-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30',
        className
      )}
    >
      {children}
    </button>
  );
}

// ---------------- event log ----------------

// Dense event log: time, tone dot, kind, origin, subject. Rows with a job
// open it.
export function EventLog({
  events,
  onOpenJob,
  className,
}: {
  events: FactoryEvent[];
  onOpenJob?: (id: string) => void;
  className?: string;
}) {
  const today = new Date().toISOString().slice(0, 10);
  return (
    <ol className={cn('overflow-y-auto font-mono text-[11.5px]', className)}>
      {events.map((e) => {
        const subject = e.issue ?? e.pr?.replace(/^https:\/\/github\.com\//, '') ?? e.repo ?? '';
        const open = e.job_id && onOpenJob ? () => onOpenJob(e.job_id as string) : undefined;
        return (
          <li
            key={e.id}
            className={cn(
              'grid grid-cols-[58px_7px_minmax(0,1.3fr)_52px_minmax(0,1fr)] items-center gap-x-2.5 border-b border-border/60 px-4 py-1.5 last:border-0 hover:bg-surface-2',
              open && 'cursor-pointer'
            )}
            onClick={open}
            title={absoluteTime(e.ts)}
          >
            <span className="tabular-nums text-subtle">
              {e.ts.slice(0, 10) === today ? clockTime(e.ts) : shortDate(e.ts)}
            </span>
            <StatusDot tone={eventTone(e.kind)} />
            <span className="truncate text-text">{e.kind}</span>
            <span className="truncate text-subtle">{e.origin}</span>
            <span className="truncate text-muted">{subject}</span>
          </li>
        );
      })}
    </ol>
  );
}

// ---------------- layout ----------------

// Row of a screen's controls (window switch, primary action), right-aligned
// by default. Screens carry no title: the rail shows where you are.
export function Toolbar({ children, className }: { children: React.ReactNode; className?: string }) {
  return <div className={cn('flex flex-wrap items-center justify-end gap-2', className)}>{children}</div>;
}

export type Crumb = { label: React.ReactNode; onClick?: () => void };

// Compact location line of a detail page ("PRs / ACME-123 · repo"): crumbs
// with `onClick` navigate up, the last one is the current page.
export function Breadcrumb({ items, actions }: { items: Crumb[]; actions?: React.ReactNode }) {
  const t = useT();
  return (
    <div className="flex min-h-8 flex-wrap items-center justify-between gap-x-4 gap-y-2">
      <nav aria-label={t('ui.breadcrumb')} className="flex min-w-0 items-center gap-1.5 text-[13px]">
        {items.map((c, i) => (
          <Fragment key={i}>
            {i > 0 && (
              <span className="text-subtle" aria-hidden>
                /
              </span>
            )}
            {c.onClick ? (
              <button
                onClick={c.onClick}
                className="shrink-0 rounded font-medium text-muted transition-colors hover:text-text focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30"
              >
                {c.label}
              </button>
            ) : (
              <span aria-current="page" className="min-w-0 truncate font-medium text-text">
                {c.label}
              </span>
            )}
          </Fragment>
        ))}
      </nav>
      {actions && <div className="flex flex-wrap items-center gap-x-4 gap-y-2">{actions}</div>}
    </div>
  );
}

// A page's own tabs (Agents, Settings, Reports): the row only — the page
// renders the active tab, so only it fetches. The value lives in the URL.
export function PageTabs<T extends string>({
  value,
  onChange,
  tabs,
  label,
}: {
  value: T;
  onChange: (v: T) => void;
  tabs: { value: T; label: string; badge?: React.ReactNode }[];
  label: string;
}) {
  return (
    <Tabs value={value} onValueChange={(v) => onChange(v as T)}>
      <TabsList aria-label={label} className="px-0">
        {tabs.map((tab, i) => (
          <TabsTrigger key={tab.value} value={tab.value} className={i === 0 ? 'pl-0' : undefined}>
            {tab.label}
            {tab.badge}
          </TabsTrigger>
        ))}
      </TabsList>
    </Tabs>
  );
}

// Titled panel. `live` marks the title with a pulsing accent dot.
export function Panel({
  title,
  meta,
  actions,
  live = false,
  tone,
  className,
  bodyClassName,
  children,
}: {
  title: React.ReactNode;
  meta?: React.ReactNode;
  actions?: React.ReactNode;
  live?: boolean;
  tone?: Tone;
  className?: string;
  bodyClassName?: string;
  children: React.ReactNode;
}) {
  return (
    <Card
      className={cn(
        'flex flex-col',
        tone === 'warning' && 'border-warning/40',
        tone === 'danger' && 'border-danger/40',
        className
      )}
    >
      <CardHeader className={cn(tone === 'warning' && 'bg-warning-soft/50', tone === 'danger' && 'bg-danger-soft/50')}>
        <CardTitle>
          {live ? <StatusDot tone="accent" live /> : tone ? <StatusDot tone={tone} /> : null}
          <span className="truncate">{title}</span>
          {meta != null && <span className="font-normal text-muted">{meta}</span>}
        </CardTitle>
        {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
      </CardHeader>
      <div className={cn('min-h-0 flex-1', bodyClassName)}>{children}</div>
    </Card>
  );
}

// Card-less titled block for dense detail pages (the job page): a small
// heading line with optional meta and actions, then the content.
export function Section({
  title,
  meta,
  actions,
  tone,
  className,
  children,
}: {
  title: React.ReactNode;
  meta?: React.ReactNode;
  actions?: React.ReactNode;
  tone?: Tone;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <section className={cn('flex min-w-0 flex-col gap-2.5', className)}>
      <div className="flex min-h-6 items-center gap-2">
        {tone && <StatusDot tone={tone} />}
        <h3 className="text-[12.5px] font-semibold text-text">{title}</h3>
        {meta != null && <span className="text-[12px] text-muted">{meta}</span>}
        {actions && <div className="ml-auto flex shrink-0 items-center gap-2">{actions}</div>}
      </div>
      {children}
    </section>
  );
}

// Hairline grid: children sit on the border color with 1px gaps, so the
// gaps read as rules. Children must set their own surface background.
export function HairGrid({ className, children }: { className?: string; children: React.ReactNode }) {
  return (
    <div className={cn('grid gap-px overflow-hidden rounded-lg border border-border bg-border', className)}>
      {children}
    </div>
  );
}

// KPI cell (inside a HairGrid): label, big value, hint, sparkline. With
// `onClick` the whole tile is a button (it opens the tile's own page);
// `compact` is the small size for a row of many (the job page's KPI row).
export function StatTile({
  label,
  value,
  hint,
  tone,
  live = false,
  compact = false,
  title,
  className,
  onClick,
  children,
}: {
  label: string;
  value: number | string;
  hint?: React.ReactNode;
  tone?: Tone;
  live?: boolean;
  compact?: boolean;
  title?: string;
  className?: string;
  onClick?: () => void;
  children?: React.ReactNode;
}) {
  const Tag = onClick ? 'button' : 'div';
  return (
    <Tag
      onClick={onClick}
      title={title}
      className={cn(
        'flex min-w-0 flex-col gap-0.5 bg-surface',
        compact ? 'px-3 py-2.5' : 'px-4 py-3.5',
        tone === 'warning' && 'bg-warning-soft/40',
        onClick &&
          'text-left transition-colors hover:bg-surface-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/30',
        className
      )}
    >
      <span className="label flex items-center gap-1.5 truncate">
        {live && <StatusDot tone="accent" live />}
        {label}
      </span>
      <span
        className={cn(
          'font-semibold tabular-nums',
          compact ? 'truncate text-[15px] leading-6' : 'text-[24px] leading-8',
          tone ? TONE_TEXT[tone] : 'text-text',
          live && 'text-accent'
        )}
      >
        {value}
      </span>
      {hint && <span className="truncate text-[11.5px] text-muted">{hint}</span>}
      {children}
    </Tag>
  );
}

// Label + value row for detail panels.
export function MetaRow({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-3 border-b border-border/70 py-2 last:border-0">
      <span className="label shrink-0">{label}</span>
      <span className="min-w-0 truncate text-right font-mono text-[12px] tabular-nums text-text">{value}</span>
    </div>
  );
}

// Label + value line of a properties list (inside a <dl>): the job page's
// side column, the agent cards, the connections. `wrap` lets a long value
// break instead of being cut.
export function Fact({
  label,
  children,
  title,
  wrap = false,
}: {
  label: string;
  children: React.ReactNode;
  title?: string;
  wrap?: boolean;
}) {
  return (
    <div className="grid grid-cols-[104px_minmax(0,1fr)] items-baseline gap-3 py-1.5" title={title}>
      <dt className="text-[12px] text-muted">{label}</dt>
      <dd className={cn('min-w-0 text-[12.5px] text-text', wrap ? 'break-words' : 'truncate')}>{children}</dd>
    </div>
  );
}

// Titled list in a bordered box ("Harness files · 3"); `mono` for paths / ids;
// `limit`: at most that many until "show more".
export function ListBlock({
  title,
  items,
  mono = true,
  limit,
}: {
  title: string;
  items: React.ReactNode[];
  mono?: boolean;
  limit?: number;
}) {
  const t = useT();
  return (
    <div className="flex flex-col overflow-hidden rounded-md border border-border">
      <h4 className="label border-b border-border bg-surface-2 px-3 py-1.5">
        {title} <span className="text-subtle">· {items.length}</span>
      </h4>
      {items.length === 0 ? (
        <p className="px-3 py-2 text-[12px] text-subtle">{t('common.none')}</p>
      ) : (
        <ShowMore items={items} limit={limit ?? items.length} className="mx-3 my-1.5">
          {(shown) => (
            <ul className={cn('text-[12px]', mono && 'font-mono text-[11.5px]')}>
              {shown.map((it, i) => (
                <li key={i} className="break-all border-b border-border/60 px-3 py-1.5 last:border-0">
                  {it}
                </li>
              ))}
            </ul>
          )}
        </ShowMore>
      )}
    </div>
  );
}

// A long list cut to `limit` items with a button for the rest. `from="end"`
// keeps the last ones (a time-ordered log) and puts the button above them.
export function ShowMore<T>({
  items,
  limit,
  from = 'start',
  className,
  children,
}: {
  items: T[];
  limit: number;
  from?: 'start' | 'end';
  className?: string;
  children: (shown: T[]) => React.ReactNode;
}) {
  const t = useT();
  const [all, setAll] = useState(false);
  const hidden = all ? 0 : Math.max(0, items.length - limit);
  const shown = hidden === 0 ? items : from === 'end' ? items.slice(hidden) : items.slice(0, limit);
  const more = hidden > 0 && (
    <TextButton onClick={() => setAll(true)} className={className}>
      {t(from === 'end' ? 'ui.showEarlier' : 'ui.showMore', { count: hidden })}
    </TextButton>
  );
  return (
    <>
      {from === 'end' && more}
      {children(shown)}
      {from === 'start' && more}
    </>
  );
}

// A collapsed block: a header row that opens it; the content renders only
// once it is open (a long PR description costs nothing until then).
export function Disclosure({
  title,
  meta,
  defaultOpen = false,
  children,
}: {
  title: React.ReactNode;
  meta?: React.ReactNode;
  defaultOpen?: boolean;
  children: React.ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <section className="min-w-0 overflow-hidden rounded-lg border border-border bg-surface">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="flex w-full min-w-0 items-center gap-1.5 px-3 py-2 text-left text-[12.5px] font-semibold text-text transition-colors hover:bg-surface-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/30"
      >
        {open ? <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted" /> : <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted" />}
        <span className="shrink-0">{title}</span>
        {meta != null && <span className="min-w-0 truncate font-normal text-muted">{meta}</span>}
      </button>
      {open && <div className="border-t border-border px-4 py-3">{children}</div>}
    </section>
  );
}

// ---------------- states ----------------

const CALLOUT: Record<Exclude<Tone, 'neutral' | 'accent'>, string> = {
  success: 'border-success/30 bg-success-soft text-success',
  warning: 'border-warning/30 bg-warning-soft text-warning',
  danger: 'border-danger/30 bg-danger-soft text-danger',
  info: 'border-info/30 bg-info-soft text-info',
};

// Tinted inline notice for a state ("Paused", "Outcome", "Loop closed").
export function Callout({
  tone,
  children,
  className,
}: {
  tone: keyof typeof CALLOUT;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <div role="status" className={cn('rounded-md border px-3 py-2 text-[12.5px]', CALLOUT[tone], className)}>
      {children}
    </div>
  );
}

// Why something stopped (an agent's block, a stuck run, no review): a
// titled callout with the reason and what to do.
export function Notice({ tone, title, text, hint }: { tone: 'warning' | 'danger'; title: string; text: string; hint: string }) {
  return (
    <Callout tone={tone} className="flex flex-col gap-1 px-4 py-3">
      <span className="font-semibold">{title}</span>
      <span className="whitespace-pre-wrap break-words text-[13px] text-text">{text}</span>
      <span className="text-[12px] text-muted">{hint}</span>
    </Callout>
  );
}

export function ErrorBanner({
  message,
  onDismiss,
  compact = false,
}: {
  message: string;
  onDismiss?: () => void;
  compact?: boolean;
}) {
  const t = useT();
  return (
    <div
      role="alert"
      className={cn(
        'flex items-start justify-between gap-3 rounded-md border border-danger/30 bg-danger-soft text-danger',
        compact ? 'px-2.5 py-1.5 text-[11.5px]' : 'px-3 py-2 text-[12.5px]'
      )}
    >
      <span className="min-w-0 whitespace-pre-wrap break-words">
        <span className="mr-2 font-semibold">{t('common.error')}</span>
        {message}
      </span>
      {onDismiss && (
        <button
          onClick={onDismiss}
          aria-label={t('common.dismissError')}
          className="shrink-0 opacity-70 hover:opacity-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-danger/30"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      )}
    </div>
  );
}

export function Spinner({ label }: { label?: string }) {
  const t = useT();
  return (
    <span role="status" className="label inline-flex items-center gap-2">
      <Loader2 className="h-3.5 w-3.5 animate-spin" />
      {label ?? t('common.loading')}
    </span>
  );
}

// Intentional empty state: a short statement and, when useful, what fills it.
export function EmptyState({
  title,
  hint,
  className,
}: {
  title: string;
  hint?: React.ReactNode;
  className?: string;
}) {
  return (
    <div className={cn('flex flex-col items-center justify-center gap-1 px-4 py-8 text-center', className)}>
      <p className="text-[12.5px] font-medium text-muted">{title}</p>
      {hint && <p className="max-w-sm text-[12px] leading-relaxed text-subtle">{hint}</p>}
    </div>
  );
}

// Loading / error / empty switch for a data panel; renders children when ready.
export function DataState({
  loading,
  error,
  empty,
  emptyTitle,
  emptyHint,
  children,
}: {
  loading: boolean;
  error: string | null;
  empty: boolean;
  emptyTitle?: string;
  emptyHint?: React.ReactNode;
  children: React.ReactNode;
}) {
  const t = useT();
  if (loading)
    return (
      <div className="flex justify-center px-4 py-8">
        <Spinner />
      </div>
    );
  if (error)
    return (
      <div className="p-3">
        <ErrorBanner compact message={error} />
      </div>
    );
  if (empty) return <EmptyState title={emptyTitle ?? t('common.nothingYet')} hint={emptyHint} />;
  return <>{children}</>;
}

// ---------------- controls ----------------

// Single-choice switch (time windows, filters): pill track, raised chip.
export function Segmented<T extends string | number>({
  options,
  value,
  onChange,
  label,
}: {
  options: { value: T; label: string; count?: number }[];
  value: T;
  onChange: (v: T) => void;
  label: string;
}) {
  return (
    <div role="radiogroup" aria-label={label} className="inline-flex max-w-full flex-wrap gap-0.5 rounded-md bg-surface-2 p-0.5">
      {options.map((o) => (
        <button
          key={String(o.value)}
          role="radio"
          aria-checked={o.value === value}
          onClick={() => onChange(o.value)}
          className={cn(
            'inline-flex h-6 items-center gap-1.5 whitespace-nowrap rounded px-2.5 text-[12px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30',
            o.value === value ? 'bg-surface text-text shadow-sm' : 'text-muted hover:text-text'
          )}
        >
          {o.label}
          {o.count != null && <span className="tabular-nums text-subtle">{o.count}</span>}
        </button>
      ))}
    </div>
  );
}

// On/off switch.
export function Toggle({
  checked,
  onChange,
  label,
  disabled,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  label: string;
  disabled?: boolean;
}) {
  return (
    <button
      role="switch"
      aria-checked={checked}
      aria-label={label}
      title={label}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className={cn(
        'inline-flex h-5 w-9 shrink-0 items-center rounded-full p-0.5 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30 disabled:opacity-40',
        checked ? 'bg-accent-fill' : 'bg-border-strong'
      )}
    >
      <span
        className={cn(
          'block h-4 w-4 rounded-full bg-surface shadow-sm transition-transform',
          checked ? 'translate-x-4' : 'translate-x-0'
        )}
      />
    </button>
  );
}

function CopyButton({ text }: { text: string }) {
  const t = useT();
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      // Purely visual reset of the "copied" tick — not data fetching.
      window.setTimeout(() => setCopied(false), 1200);
    } catch {
      /* clipboard unavailable (insecure context) — nothing to do */
    }
  };
  return (
    <Button variant="outline" size="sm" onClick={copy} aria-label={t('common.copy')}>
      {copied ? <Check /> : <Copy />}
      {copied ? t('common.copied') : t('common.copy')}
    </Button>
  );
}

// Inline confirm/cancel box for destructive row actions. Optional `children`
// render before the buttons (e.g. an "also delete files" checkbox).
export function ConfirmDelete({
  busy,
  onConfirm,
  onCancel,
  children,
}: {
  busy: boolean;
  onConfirm: () => void;
  onCancel: () => void;
  children?: React.ReactNode;
}) {
  const t = useT();
  return (
    <div className="inline-flex items-center gap-2 rounded-md border border-danger/30 bg-danger-soft px-2 py-0.5">
      {children}
      <button
        className="text-[12px] font-semibold text-danger hover:underline"
        disabled={busy}
        onClick={onConfirm}
      >
        {busy ? '…' : t('common.confirm')}
      </button>
      <button
        className="text-[12px] text-muted hover:underline"
        onClick={onCancel}
      >
        {t('common.cancel')}
      </button>
    </div>
  );
}

// ---------------- code inspector ----------------

// Splits `text` around case-insensitive matches of `q` and wraps them in <mark>.
function highlight(text: string, q: string): React.ReactNode {
  if (!q) return text;
  const lower = text.toLowerCase();
  const needle = q.toLowerCase();
  const out: React.ReactNode[] = [];
  let i = 0;
  let k = 0;
  for (;;) {
    const j = lower.indexOf(needle, i);
    if (j < 0) break;
    out.push(text.slice(i, j));
    out.push(
      <mark key={k++} className="rounded-sm bg-warning/30 text-text">
        {text.slice(j, j + needle.length)}
      </mark>
    );
    i = j + needle.length;
  }
  out.push(text.slice(i));
  return out;
}

// Monospace inspector: line-number gutter, search with match navigation
// (Enter / Shift+Enter), wrap toggle and copy.
export function MonoViewer({
  text,
  empty,
  maxHeight = 'max-h-[60vh]',
  title,
}: {
  text: string | null | undefined;
  empty?: string;
  maxHeight?: string;
  title?: string;
}) {
  const t = useT();
  const [q, setQ] = useState('');
  const [wrap, setWrap] = useState(true);
  const [cur, setCur] = useState(0);
  const bodyRef = useRef<HTMLDivElement>(null);
  const body = text ?? '';
  const lines = useMemo(() => body.split('\n'), [body]);

  // Line index of every match (a line with several matches appears once per match).
  const hits = useMemo(() => {
    if (!q) return [] as number[];
    const needle = q.toLowerCase();
    const out: number[] = [];
    lines.forEach((l, i) => {
      const lower = l.toLowerCase();
      for (let j = lower.indexOf(needle); j >= 0; j = lower.indexOf(needle, j + needle.length)) out.push(i);
    });
    return out;
  }, [lines, q]);
  const hitLines = useMemo(() => new Set(hits), [hits]);

  useEffect(() => setCur(0), [q]);
  useEffect(() => {
    if (!hits.length) return;
    const el = bodyRef.current?.querySelector(`[data-line="${hits[cur]}"]`);
    el?.scrollIntoView({ block: 'center' });
  }, [cur, hits]);

  if (!body) return <EmptyState title={empty ?? t('ui.notRecorded')} />;

  const step = (d: number) => hits.length && setCur((c) => (c + d + hits.length) % hits.length);
  const gutter = String(lines.length).length;

  return (
    <div className="flex min-w-0 flex-col overflow-hidden rounded-md border border-border bg-bg">
      <div className="flex flex-wrap items-center gap-2 border-b border-border bg-surface px-2 py-1.5">
        {title && <span className="label mr-1 font-mono text-text">{title}</span>}
        <label className="relative min-w-[160px] flex-1">
          <span className="sr-only">{t('common.search')}</span>
          <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-subtle" />
          <input
            className="input h-7 pl-7 font-mono text-[11.5px]"
            placeholder={t('common.searchPlaceholder')}
            value={q}
            onChange={(e) => setQ(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                step(e.shiftKey ? -1 : 1);
              }
            }}
          />
        </label>
        {q && (
          <span className="flex items-center gap-1">
            <span className="font-mono text-[11px] tabular-nums text-muted">
              {hits.length ? `${cur + 1}/${hits.length}` : '0/0'}
            </span>
            <Button variant="ghost" size="icon" onClick={() => step(-1)} aria-label={t('ui.prevMatch')} disabled={!hits.length}>
              <ArrowUp />
            </Button>
            <Button variant="ghost" size="icon" onClick={() => step(1)} aria-label={t('ui.nextMatch')} disabled={!hits.length}>
              <ArrowDown />
            </Button>
          </span>
        )}
        <span className="hidden font-mono text-[11.5px] tabular-nums text-subtle sm:inline">
          {t('ui.lines', { lines: formatNumber(lines.length), chars: formatNumber(body.length) })}
        </span>
        <Button
          variant={wrap ? 'outline' : 'ghost'}
          size="icon"
          onClick={() => setWrap((w) => !w)}
          aria-pressed={wrap}
          aria-label={t('ui.wrapLines')}
          title={t('ui.wrapLines')}
        >
          {wrap ? <WrapText /> : <CornerDownLeft />}
        </Button>
        <CopyButton text={body} />
      </div>
      <div ref={bodyRef} className={cn('overflow-auto font-mono text-[11.5px] leading-[1.65]', maxHeight)}>
        <div className="min-w-fit py-1">
          {lines.map((l, i) => (
            <div
              key={i}
              data-line={i}
              className={cn(
                'flex',
                hitLines.has(i) && 'bg-warning-soft/60',
                hits.length > 0 && hits[cur] === i && 'bg-warning-soft outline outline-1 -outline-offset-1 outline-warning/50'
              )}
            >
              <span
                className="sticky left-0 shrink-0 select-none border-r border-border bg-bg pl-2 pr-2.5 text-right tabular-nums text-subtle"
                style={{ width: `${gutter + 2.5}ch` }}
              >
                {i + 1}
              </span>
              <span className={cn('min-w-0 flex-1 pl-3 pr-3 text-text', wrap ? 'whitespace-pre-wrap break-words' : 'whitespace-pre')}>
                {l ? highlight(l, q) : ' '}
              </span>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}

// ---------------- markdown ----------------

// Inline markdown: `code`, **bold**, [text](url).
function inline(text: string): React.ReactNode[] {
  const out: React.ReactNode[] = [];
  const re = /(`[^`]+`|\*\*[^*]+\*\*|\[[^\]]+\]\([^)\s]+\))/g;
  let last = 0;
  let k = 0;
  for (let m = re.exec(text); m; m = re.exec(text)) {
    if (m.index > last) out.push(text.slice(last, m.index));
    const t = m[0];
    if (t.startsWith('`')) {
      out.push(
        <code key={k++} className="rounded border border-border bg-surface-2 px-1 font-mono text-[11.5px]">
          {t.slice(1, -1)}
        </code>
      );
    } else if (t.startsWith('**')) {
      out.push(
        <strong key={k++} className="font-semibold text-text">
          {t.slice(2, -2)}
        </strong>
      );
    } else {
      const lm = /^\[([^\]]+)\]\(([^)\s]+)\)$/.exec(t);
      if (lm && /^https?:\/\//.test(lm[2])) out.push(<ExtLink key={k++} href={lm[2]}>{lm[1]}</ExtLink>);
      else out.push(t);
    }
    last = m.index + t.length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

const cells = (row: string) =>
  row
    .trim()
    .replace(/^\|/, '')
    .replace(/\|$/, '')
    .split('|')
    .map((c) => c.trim());

const LIST_RE = /^\s*([-*]|\d+\.)\s+/;

// Minimal markdown: headings, lists, tables, fenced code, quotes, rules and
// paragraphs with inline code / bold / links. No package; the raw view is
// one toggle away for anything richer.
export function Markdown({ text }: { text: string }) {
  const blocks: React.ReactNode[] = [];
  const lines = text.split('\n');
  let i = 0;
  let k = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.startsWith('```')) {
      const body: string[] = [];
      i++;
      while (i < lines.length && !lines[i].startsWith('```')) body.push(lines[i++]);
      i++;
      blocks.push(
        <pre key={k++} className="overflow-x-auto rounded-md border border-border bg-bg p-3 font-mono text-[11.5px] leading-relaxed">
          {body.join('\n')}
        </pre>
      );
      continue;
    }
    const h = /^(#{1,4})\s+(.*)$/.exec(line);
    if (h) {
      const lvl = h[1].length;
      blocks.push(
        lvl <= 2 ? (
          <p
            key={k++}
            className={cn(
              'mt-3 border-b border-border pb-1.5 font-semibold text-text first:mt-0',
              lvl === 1 ? 'text-[17px]' : 'text-[14px]'
            )}
          >
            {inline(h[2])}
          </p>
        ) : (
          <p key={k++} className="mt-2 text-[12.5px] font-semibold text-text">
            {h[2]}
          </p>
        )
      );
      i++;
      continue;
    }
    if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
      const head = cells(line);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) rows.push(cells(lines[i++]));
      blocks.push(
        <div key={k++} className="overflow-x-auto rounded-md border border-border">
          <table className="w-full text-[12px]">
            <thead>
              <tr>
                {head.map((c, j) => (
                  <th key={j} className="th static">
                    {c}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((r, ri) => (
                <tr key={ri} className="hover:bg-surface-2/60">
                  {r.map((c, j) => (
                    <td key={j} className="td">
                      {inline(c)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
      continue;
    }
    if (/^\s*(-{3,}|\*{3,})\s*$/.test(line)) {
      blocks.push(<hr key={k++} className="border-border" />);
      i++;
      continue;
    }
    if (line.startsWith('>')) {
      const body: string[] = [];
      while (i < lines.length && lines[i].startsWith('>')) body.push(lines[i++].replace(/^>\s?/, ''));
      blocks.push(
        <blockquote key={k++} className="border-l-2 border-border-strong pl-3 text-muted">
          {inline(body.join(' '))}
        </blockquote>
      );
      continue;
    }
    if (LIST_RE.test(line)) {
      const items: { text: string; depth: number }[] = [];
      while (i < lines.length && LIST_RE.test(lines[i])) {
        const depth = Math.floor((lines[i].match(/^\s*/)?.[0].length ?? 0) / 2);
        items.push({ text: lines[i].replace(LIST_RE, ''), depth });
        i++;
      }
      blocks.push(
        <ul key={k++} className="flex flex-col gap-1">
          {items.map((it, j) => (
            <li key={j} className="flex gap-2" style={{ paddingLeft: `${it.depth * 16}px` }}>
              <span className="mt-[7px] h-[5px] w-[5px] shrink-0 rounded-full bg-subtle" aria-hidden />
              <span className="min-w-0">{inline(it.text)}</span>
            </li>
          ))}
        </ul>
      );
      continue;
    }
    if (!line.trim()) {
      i++;
      continue;
    }
    // The line itself always starts the paragraph: a line no block above took
    // (e.g. a pipe row without a separator under it) must still be consumed,
    // or the loop never advances.
    const para: string[] = [lines[i++]];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^(#{1,4}\s|```|>)/.test(lines[i]) &&
      !LIST_RE.test(lines[i]) &&
      !/^\s*\|.*\|\s*$/.test(lines[i])
    ) {
      para.push(lines[i++]);
    }
    blocks.push(
      <p key={k++} className="whitespace-pre-wrap">
        {para.map((p, j) => (
          <Fragment key={j}>
            {j > 0 && '\n'}
            {inline(p)}
          </Fragment>
        ))}
      </p>
    );
  }
  return <div className="flex flex-col gap-2.5 text-[12.5px] leading-relaxed text-text">{blocks}</div>;
}

// Markdown cut to its first `lines` lines until "show all".
export function ClampedMarkdown({ text, lines = 3 }: { text: string; lines?: number }) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const cut = useMemo(() => clip(text, lines), [text, lines]);
  return (
    <div className="flex min-w-0 flex-col gap-1">
      <Markdown text={open || cut === null ? text : cut} />
      {cut !== null && <TextButton onClick={() => setOpen((o) => !o)}>{t(open ? 'ui.showLess' : 'ui.showAll')}</TextButton>}
    </div>
  );
}

// Read-only document panel (harness files, nightly reports, knowledge):
// markdown (a `.md` name, or `markdown`) is rendered with a Raw toggle into
// the inspector; other text goes straight to the inspector.
export function DocViewer({
  name,
  content,
  error,
  meta,
  actions,
  markdown,
}: {
  name: string;
  content: string | null;
  error: string | null;
  meta?: React.ReactNode;
  actions?: React.ReactNode;
  markdown?: boolean;
}) {
  const t = useT();
  const [mode, setMode] = useState<'rendered' | 'raw'>('rendered');
  const isMd = markdown ?? name.endsWith('.md');
  return (
    <Panel
      title={<span className="font-mono text-[12px]">{name}</span>}
      meta={meta}
      actions={
        (isMd || actions) && (
          <>
            {isMd && (
              <Segmented
                label={t('ui.viewMode')}
                value={mode}
                onChange={setMode}
                options={[
                  { value: 'rendered', label: t('ui.rendered') },
                  { value: 'raw', label: t('ui.raw') },
                ]}
              />
            )}
            {actions}
          </>
        )
      }
    >
      <div className="p-3">
        <DataState loading={content === null && !error} error={error} empty={content === ''} emptyTitle={t('ui.emptyFile')}>
          {content != null &&
            (isMd && mode === 'rendered' ? (
              <div className="max-h-[70vh] overflow-y-auto px-1 py-1">
                <Markdown text={content} />
              </div>
            ) : (
              <MonoViewer text={content} maxHeight="max-h-[66vh]" />
            ))}
        </DataState>
      </div>
    </Panel>
  );
}

// ---------------- job page rows ----------------

// The planner's open questions, numbered, in a warning box.
export function QuestionList({ questions }: { questions: string[] }) {
  return (
    <ol className="flex flex-col gap-1.5 rounded-lg border border-warning/30 bg-warning-soft/40 px-4 py-3 text-[13px] leading-relaxed text-text">
      {questions.map((q, i) => (
        <li key={i} className="flex gap-2.5">
          <span className="shrink-0 tabular-nums text-warning">{i + 1}.</span>
          <span className="min-w-0 whitespace-pre-wrap break-words">{q}</span>
        </li>
      ))}
    </ol>
  );
}

const RUN_TONE: Record<RunOutcome, Tone> = { ok: 'success', error: 'danger', stuck: 'warning' };

// One agent run on a line: outcome, agent role, phase, model, duration,
// cost and when it ended; a failed one's error below.
export function RunLine({ run }: { run: Run }) {
  const outcome = runOutcome(run);
  return (
    <div className="flex min-w-0 flex-col gap-0.5 py-1.5 text-[12px]">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
        <StatusDot tone={RUN_TONE[outcome]} />
        <span className="font-medium text-text">{run.role ? tEnum('agents.role', run.role) : runPhaseLabel(run.phase)}</span>
        {run.role && <span className="text-muted">{runPhaseLabel(run.phase)}</span>}
        {run.model && <span className="font-mono text-[11px] text-muted">{run.model}</span>}
        {outcome !== 'ok' && <Badge tone={RUN_TONE[outcome]}>{tEnum('runOutcome', outcome)}</Badge>}
        <span className="ml-auto flex items-center gap-2 tabular-nums text-muted">
          {run.duration_ms ? <span>{formatDuration(run.duration_ms / 1000)}</span> : null}
          <span>{formatUsd(run.cost_usd)}</span>
          <TimeAgo iso={run.ts} className="text-subtle" />
        </span>
      </div>
      {outcome !== 'ok' && run.error && (
        <p className="truncate pl-3.5 font-mono text-[11px] text-danger" title={run.error}>
          {run.error}
        </p>
      )}
    </div>
  );
}

// One factory event on a line: its label, what it says (a link when it
// names one) and when.
export function EventLine({ event }: { event: FactoryEvent }) {
  const note = eventNote(event);
  return (
    <div className="flex min-w-0 items-center gap-2 py-1.5 text-[12px]">
      <StatusDot tone={eventTone(event.kind)} />
      <span className="shrink-0 font-medium text-text" title={event.kind}>
        {eventLabel(event.kind)}
      </span>
      {note &&
        (note.href ? (
          <ExtLink href={note.href} className="min-w-0">
            <span className="min-w-0 truncate">{note.text}</span>
          </ExtLink>
        ) : (
          <span className="min-w-0 truncate text-muted" title={note.text}>
            {note.text}
          </span>
        ))}
      <TimeAgo iso={event.ts} className="ml-auto shrink-0 text-subtle" />
    </div>
  );
}

// A tracker comment: author, time and the text, cut to `lines` lines until "show all".
export function CommentLine({
  user,
  at,
  body,
  lines = 3,
}: {
  user: string | null;
  at: string | null;
  body: string;
  lines?: number;
}) {
  const t = useT();
  return (
    <div className="flex min-w-0 flex-col gap-1 py-2">
      <div className="flex items-center gap-2 text-[12px]">
        <MessageSquare className="h-3.5 w-3.5 shrink-0 text-muted" />
        <span className="font-medium text-text">{user ?? t('jobPanel.unknownUser')}</span>
        {at && <TimeAgo iso={at} className="ml-auto text-subtle" />}
      </div>
      <div className="pl-5">
        <ClampedMarkdown text={body} lines={lines} />
      </div>
    </div>
  );
}

// ---------------- dialogs ----------------

// Centered modal with a title (thin wrapper over the Radix dialog).
export function Modal({
  open,
  onClose,
  title,
  description,
  children,
  className,
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  description?: string;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <Dialog open={open} onOpenChange={(o) => !o && onClose()}>
      <DialogContent className={className}>
        <div className="px-5 pb-1 pt-4 pr-12">
          <DialogTitle>{title}</DialogTitle>
          {description ? (
            <DialogDescription className="mt-0.5">{description}</DialogDescription>
          ) : (
            <DialogDescription className="sr-only">{title}</DialogDescription>
          )}
        </div>
        <div className="p-5 pt-3">{children}</div>
      </DialogContent>
    </Dialog>
  );
}

// Confirmation modal for consequential actions (stop a job, …).
export function ConfirmDialog({
  open,
  onClose,
  title,
  description,
  confirmLabel,
  onConfirm,
  busy,
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  description: string;
  confirmLabel: string;
  onConfirm: () => void;
  busy: boolean;
}) {
  const t = useT();
  return (
    <Modal open={open} onClose={onClose} title={title} description={description}>
      <div className="flex justify-end gap-2">
        <Button variant="outline" onClick={onClose} disabled={busy}>
          {t('common.cancel')}
        </Button>
        <Button variant="destructive" onClick={onConfirm} disabled={busy}>
          {busy && <Loader2 className="animate-spin" />}
          {confirmLabel}
        </Button>
      </div>
    </Modal>
  );
}
