import { clsx, type ClassValue } from 'clsx';
import { twMerge } from 'tailwind-merge';
import { formatNumber, intlLocale, tEnum, translate } from './i18n';

// Class composition used by every component (shadcn convention).
export function cn(...inputs: ClassValue[]): string {
  return twMerge(clsx(inputs));
}

export function relativeTime(iso: string): string {
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return '—';
  const sec = Math.round((Date.now() - then) / 1000);
  const rtf = new Intl.RelativeTimeFormat(intlLocale(), { numeric: 'auto', style: 'narrow' });
  if (sec < 5) return rtf.format(0, 'second');
  if (sec < 60) return rtf.format(-sec, 'second');
  const min = Math.round(sec / 60);
  if (min < 60) return rtf.format(-min, 'minute');
  const hr = Math.round(min / 60);
  if (hr < 24) return rtf.format(-hr, 'hour');
  const day = Math.round(hr / 24);
  if (day < 30) return rtf.format(-day, 'day');
  const mo = Math.round(day / 30);
  if (mo < 12) return rtf.format(-mo, 'month');
  return rtf.format(-Math.round(mo / 12), 'year');
}

// Elapsed time since `iso` as a compact span ("4m", "2h 5m", "3d").
export function elapsed(iso: string): string {
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return '—';
  const s = Math.max(0, (Date.now() - then) / 1000);
  if (s >= 86400) return `${Math.floor(s / 86400)}${translate('time.d')}`;
  return formatDuration(s) === '—' ? `0${translate('time.s')}` : formatDuration(s);
}

export function formatDuration(seconds: number): string {
  if (!seconds || seconds < 0) return '—';
  const sec = translate('time.s');
  const min = translate('time.m');
  const hour = translate('time.h');
  const s = Math.round(seconds);
  if (s < 60) return `${s}${sec}`;
  const m = Math.floor(s / 60);
  const rs = s % 60;
  if (m < 60) return rs ? `${m}${min} ${rs}${sec}` : `${m}${min}`;
  const h = Math.floor(m / 60);
  const rm = m % 60;
  return rm ? `${h}${hour} ${rm}${min}` : `${h}${hour}`;
}

export function absoluteTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleString(intlLocale());
}

// 24h wall-clock time ("14:05:09") for log lines.
export function clockTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '--:--:--';
  return d.toLocaleTimeString(intlLocale(), { hour12: false });
}

// A coming moment as "14:00" (today) or "Mon 00:00" (a later day), local time.
export function upcomingTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '—';
  const sameDay = d.toDateString() === new Date().toDateString();
  return d.toLocaleString(intlLocale(), {
    ...(sameDay ? {} : { weekday: 'short' }),
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}

// The last `days` calendar days as UTC dates (YYYY-MM-DD), oldest first.
export function dayKeys(days: number, now = new Date()): string[] {
  const out: string[] = [];
  for (let i = days - 1; i >= 0; i--) {
    const d = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() - i));
    out.push(d.toISOString().slice(0, 10));
  }
  return out;
}

// "2026-10-09" -> "9 Oct" / "9 Eki" (the ISO date is UTC).
export function shortDate(iso: string): string {
  const d = new Date(`${iso.slice(0, 10)}T00:00:00Z`);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
  return d.toLocaleDateString(intlLocale(), { day: 'numeric', month: 'short', timeZone: 'UTC' });
}

// Compacted counts for token readouts (42000 -> "42K", 1.2e6 -> "1.2M"). The
// suffixes are fixed, not locale-compacted: Turkish's "B" (bin) reads as bytes.
export function compactNumber(n: number): string {
  if (!Number.isFinite(n)) return '0';
  const abs = Math.abs(n);
  if (abs < 1000) return formatNumber(Math.round(n));
  const [div, unit] = abs < 1_000_000 ? [1000, 'K'] : [1_000_000, 'M'];
  const scaled = n / div;
  return `${formatNumber(scaled, { maximumFractionDigits: Math.abs(scaled) < 10 ? 1 : 0 })}${unit}`;
}

// USD cost. Sub-cent amounts keep extra digits so a cheap run isn't just "$0.00".
export function formatUsd(n: number | null | undefined): string {
  if (!n) return formatNumber(0, { style: 'currency', currency: 'USD', maximumFractionDigits: 0 });
  const digits = Math.abs(n) < 0.01 ? 4 : 2;
  return formatNumber(n, {
    style: 'currency',
    currency: 'USD',
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

// Metric value with its unit; null = not enough data.
export function formatMetric(v: number | null | undefined, unit = ''): string {
  if (v === null || v === undefined) return '—';
  if (unit === 'share') return formatNumber(v, { style: 'percent', maximumFractionDigits: 0 });
  const n = formatNumber(Math.abs(v) >= 100 ? Math.round(v) : Math.round(v * 100) / 100);
  if (!unit || unit === 'count') return n;
  return unit === '%' ? `${n}%` : `${n} ${tEnum('unit', unit)}`;
}

export function formatBytes(n: number): string {
  const one = { minimumFractionDigits: 1, maximumFractionDigits: 1 };
  if (n < 1024) return `${formatNumber(n)} B`;
  if (n < 1024 * 1024) return `${formatNumber(n / 1024, one)} KB`;
  return `${formatNumber(n / 1024 / 1024, one)} MB`;
}

export function truncate(s: string, n: number): string {
  if (!s) return '';
  return s.length > n ? s.slice(0, n - 1) + '…' : s;
}

// The start of a text that runs past `lines` lines (or `lines` × 100
// characters), ending in "…"; null when the whole text fits.
export function clip(text: string, lines: number): string | null {
  const body = text.trim();
  const max = lines * 100;
  const rows = body.split('\n');
  if (rows.length <= lines && body.length <= max) return null;
  const head = rows.slice(0, lines).join('\n').trimEnd();
  return `${head.length > max ? head.slice(0, max).trimEnd() : head}…`;
}

// Human-readable message from a caught error.
export function errorMessage(e: unknown, fallback: string): string {
  return e instanceof Error ? e.message : fallback;
}

// Newest-first ordering for job lists.
export function byNewestFirst(
  a: { updated_at: string },
  b: { updated_at: string }
): number {
  return new Date(b.updated_at).getTime() - new Date(a.updated_at).getTime();
}

// Phase badge tone (see components/ui/badge variants).
export type Tone = 'neutral' | 'accent' | 'success' | 'warning' | 'danger' | 'info';

const PHASE_TONES: Record<string, Tone> = {
  // Accent is reserved for live (agent running) phases.
  planning: 'accent',
  awaiting_approval: 'warning',
  implementing: 'accent',
  pr_open: 'info',
  done: 'success',
  error: 'danger',
};

export function phaseTone(phase: string): Tone {
  return PHASE_TONES[phase] ?? 'neutral';
}

// Job phase name; an unknown phase shows its raw value.
export function phaseLabel(phase: string): string {
  return tEnum('phase', phase ?? '');
}

// Risk class (policy.py) and verdict tones.
export function riskTone(risk: string | null | undefined): Tone {
  if (!risk) return 'neutral';
  const r = risk.toLowerCase();
  if (r === 'high' || r === 'critical') return 'danger';
  if (r === 'medium') return 'warning';
  return 'neutral';
}

export function verdictTone(v: string | null | undefined): Tone {
  if (!v) return 'neutral';
  const s = v.toLowerCase();
  if (['pass', 'ok', 'met', 'yes', 'covered', 'success'].includes(s)) return 'success';
  if (['fail', 'fix', 'not_met', 'no', 'failed', 'error'].includes(s)) return 'danger';
  return 'warning';
}
