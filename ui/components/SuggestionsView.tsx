'use client';

import { useMemo, useState } from 'react';
import { FilePlus2, Loader2, Microscope, Newspaper, X } from 'lucide-react';
import { api, type Suggestion, type SuggestionStatus } from '@/lib/api';
import { tEnum, useT } from '@/lib/i18n';
import type { Live } from '@/lib/useLiveFetch';
import { absoluteTime, cn, elapsed, errorMessage, relativeTime, type Tone } from '@/lib/utils';
import { Badge } from './ui/badge';
import { Button } from './ui/button';
import {
  Callout,
  DataState,
  DocViewer,
  EmptyState,
  ErrorBanner,
  HairGrid,
  Markdown,
  Panel,
  Segmented,
  StatTile,
  StatusLabel,
  StatusDot,
} from './ui';

type Filter = 'open' | SuggestionStatus | 'all';

const STATUS_TONE: Record<SuggestionStatus, Tone> = {
  new: 'info',
  deep_dive: 'accent',
  reported: 'warning',
  accepted: 'success',
  dismissed: 'neutral',
};

const SEVERITY: Record<string, Tone> = { high: 'danger', medium: 'warning', low: 'neutral' };

// Waiting on a person: fresh findings and finished deep dives.
export const needsDecision = (s: Pick<Suggestion, 'status'>) => s.status === 'new' || s.status === 'reported';

function statusOf(s: Suggestion) {
  return { label: tEnum('suggestion', s.status), tone: STATUS_TONE[s.status] ?? ('neutral' as Tone) };
}

function EvidenceTags({ s, max }: { s: Suggestion; max?: number }) {
  const t = useT();
  const issues = s.evidence?.issues ?? [];
  const repos = s.evidence?.repos ?? [];
  const all = [...issues.map((k) => ['issue', k] as const), ...repos.map((k) => ['repo', k] as const)];
  const shown = max ? all.slice(0, max) : all;
  if (!all.length) return null;
  return (
    <span className="flex flex-wrap gap-1">
      {shown.map(([kind, k]) => (
        <Badge key={`${kind}:${k}`} tone="outline" title={t(kind === 'repo' ? 'inbox.evidenceRepo' : 'inbox.evidenceIssue')}>
          {kind === 'repo' ? '⌂ ' : ''}
          {k}
        </Badge>
      ))}
      {max && all.length > max && <span className="font-mono text-[11.5px] text-subtle">+{all.length - max}</span>}
    </span>
  );
}

function TagGroup({ label, items }: { label: string; items?: string[] }) {
  return (
    <div className="bg-surface px-3 py-2.5">
      <p className="label mb-1.5">{label}</p>
      {items?.length ? (
        <span className="flex flex-wrap gap-1">
          {items.map((k) => (
            <Badge key={k} tone="outline">
              {k}
            </Badge>
          ))}
        </span>
      ) : (
        <span className="text-[12px] text-subtle">—</span>
      )}
    </div>
  );
}

function Row({ s, on, onSelect }: { s: Suggestion; on: boolean; onSelect: () => void }) {
  const t = useT();
  const st = statusOf(s);
  return (
    <li>
      <button
        onClick={onSelect}
        aria-current={on ? 'true' : undefined}
        className={cn(
          'relative grid w-full grid-cols-[minmax(0,1fr)_auto] gap-3 border-b border-border/70 px-4 py-3 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/30',
          on ? 'bg-accent-soft/50' : 'hover:bg-surface-2'
        )}
      >
        {on && <span className="absolute inset-y-0 left-0 w-[2px] bg-accent" aria-hidden />}
        <span className="min-w-0">
          <span className="flex items-center gap-1.5">
            <StatusDot tone={SEVERITY[s.severity] ?? 'neutral'} title={t('inbox.severityTitle', { severity: tEnum('severity', s.severity) })} />
            <span className="text-[11.5px] capitalize text-muted">{tEnum('severity', s.severity)}</span>
            <Badge tone="outline">{s.source}</Badge>
            <Badge tone="neutral">{s.kind}</Badge>
          </span>
          <span className="mt-1 block truncate text-[12.5px] font-medium text-text">{s.title}</span>
          <span className="mt-1 block">
            <EvidenceTags s={s} max={4} />
          </span>
        </span>
        <span className="flex flex-col items-end gap-1.5">
          <StatusLabel tone={st.tone} live={s.status === 'deep_dive'}>
            {st.label}
          </StatusLabel>
          <span className="text-[11.5px] tabular-nums text-subtle" title={absoluteTime(s.ts)}>
            {elapsed(s.ts)}
          </span>
        </span>
      </button>
    </li>
  );
}

type Action = 'deep' | 'issue' | 'page' | 'dismiss';

function Detail({ s, onChanged }: { s: Suggestion; onChanged: () => Promise<void> }) {
  const t = useT();
  const [busy, setBusy] = useState<Action | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const st = statusOf(s);
  const draft = s.evidence?.draft;
  const closed =s.status === 'accepted' || s.status === 'dismissed';
  const diving = s.status === 'deep_dive';

  const act = async (a: Action, fn: () => Promise<string>) => {
    setBusy(a);
    setError(null);
    setNotice(null);
    try {
      setNotice(await fn());
      await onChanged();
    } catch (e) {
      setError(errorMessage(e, t('common.requestFailed')));
    } finally {
      setBusy(null);
    }
  };

  const spin = (a: Action, icon: React.ReactNode) => (busy === a ? <Loader2 className="animate-spin" /> : icon);
  const disabled = busy !== null || diving || closed;

  return (
    <div className="flex flex-col gap-4">
      <Panel
        title={t('inbox.suggestionNo', { id: s.id })}
        meta={`${s.source} · ${s.kind}`}
        tone={SEVERITY[s.severity] === 'danger' ? 'danger' : undefined}
        actions={
          <StatusLabel tone={st.tone} live={diving}>
            {st.label}
          </StatusLabel>
        }
      >
        <div className="flex flex-col gap-3 p-4">
          <div className="flex flex-wrap items-center gap-1.5">
            <Badge tone={SEVERITY[s.severity] ?? 'neutral'}>{tEnum('severity', s.severity)}</Badge>
            <Badge tone="outline">{s.source}</Badge>
            <Badge tone="neutral">{s.kind}</Badge>
            <span className="ml-auto text-[11.5px] text-subtle" title={absoluteTime(s.ts)}>
              {t('inbox.found', { time: relativeTime(s.ts) })}
              {s.updated && ` · ${t('inbox.updated', { time: relativeTime(s.updated) })}`}
            </span>
          </div>
          <h2 className="text-[17px] font-semibold leading-tight">{s.title}</h2>
          <Markdown text={s.summary || t('inbox.noSummary')} />

          <HairGrid className="sm:grid-cols-2">
            <TagGroup label={t('inbox.issues')} items={s.evidence?.issues} />
            <TagGroup label={t('inbox.repos')} items={s.evidence?.repos} />
          </HairGrid>

          {s.outcome && (
            <Callout tone="success">
              <span className="font-semibold">{t('inbox.outcome')}</span> · {s.outcome}
            </Callout>
          )}

          {draft && (
            <div className="flex flex-col gap-1.5 border-t border-border pt-3">
              <p className="label">{t('inbox.draftTitle')}</p>
              <p className="text-[13px] font-medium">{draft.title}</p>
              {draft.description.length > 400 ? (
                <details>
                  <summary className="cursor-pointer text-[12px] text-muted">{t('inbox.draftShowMore')}</summary>
                  <Markdown text={draft.description} />
                </details>
              ) : (
                <Markdown text={draft.description} />
              )}
              <p className="text-[11.5px] text-subtle">{t('inbox.draftHint')}</p>
            </div>
          )}

          <div className="flex flex-wrap items-center gap-2 border-t border-border pt-3">
            <Button
              variant={s.status === 'new' ? 'default' : 'outline'}
              disabled={disabled || s.status === 'reported'}
              onClick={() =>
                act('deep', async () => {
                  await api.deepDiveSuggestion(s.id);
                  return t('inbox.deepDiveStarted');
                })
              }
            >
              {spin('deep', <Microscope />)}
              {t('inbox.deepDive')}
            </Button>
            <Button
              variant={s.status === 'reported' ? 'default' : 'outline'}
              disabled={disabled}
              onClick={() => act('issue', async () => t('inbox.issueResult', { result: (await api.acceptSuggestion(s.id, 'issue')).result }))}
            >
              {spin('issue', <FilePlus2 />)}
              {t('inbox.createIssue')}
            </Button>
            <Button
              variant="outline"
              disabled={disabled}
              onClick={() => act('page', async () => t('inbox.pageResult', { result: (await api.acceptSuggestion(s.id, 'page')).result }))}
            >
              {spin('page', <Newspaper />)}
              {t('inbox.publishPage')}
            </Button>
            <Button
              variant="destructive-outline"
              disabled={disabled}
              onClick={() =>
                act('dismiss', async () => {
                  await api.dismissSuggestion(s.id);
                  return t('inbox.dismissed');
                })
              }
            >
              {spin('dismiss', <X />)}
              {t('inbox.dismiss')}
            </Button>
            {diving && (
              <StatusLabel tone="accent" live>
                {t('inbox.diveRunning')}
              </StatusLabel>
            )}
            {notice && <span className="text-[12px] text-muted">{notice}</span>}
          </div>
          {error && <ErrorBanner compact message={error} onDismiss={() => setError(null)} />}
        </div>
      </Panel>

      {s.report ? (
        <DocViewer name={`suggestion-${s.id}-report.md`} content={s.report} error={null} meta={t('inbox.reportMeta')} />
      ) : (
        <Panel title={t('inbox.reportTitle')}>
          <EmptyState
            title={t(diving ? 'inbox.diveRunningTitle' : 'inbox.noDive')}
            hint={t('inbox.noDiveHint')}
          />
        </Panel>
      )}
    </div>
  );
}

// Suggestions (Reports): what the nightly technical scan and the weekly insights
// found; a person decides what happens to each.
export function SuggestionsView({ suggestions }: { suggestions: Live<Suggestion[]> }) {
  const t = useT();
  const { data, error, loading, refetch } = suggestions;
  const [filter, setFilter] = useState<Filter>('open');
  const [picked, setPicked] = useState<number | null>(null);
  const all = useMemo(() => [...(data ?? [])].sort((a, b) => b.ts.localeCompare(a.ts)), [data]);

  const count = (f: Filter) =>
    all.filter((s) => (f === 'all' ? true : f === 'open' ? needsDecision(s) || s.status === 'deep_dive' : s.status === f)).length;
  const list = all.filter((s) =>
    filter === 'all' ? true : filter === 'open' ? needsDecision(s) || s.status === 'deep_dive' : s.status === filter
  );
  const current = list.find((s) => s.id === picked) ?? list[0] ?? null;
  const high = all.filter((s) => s.severity === 'high' && needsDecision(s)).length;

  return (
    <>
      <HairGrid className="grid-cols-2 md:grid-cols-3 xl:grid-cols-6">
        <StatTile label={t('inbox.needsDecision')} value={data ? all.filter(needsDecision).length : '—'} tone={all.some(needsDecision) ? 'warning' : undefined} hint={t('inbox.needsDecisionHint')} />
        <StatTile label={t('inbox.highSeverity')} value={data ? high : '—'} tone={high ? 'danger' : undefined} hint={t('inbox.highSeverityHint')} />
        <StatTile label={t('inbox.divesRunning')} value={data ? count('deep_dive') : '—'} live={count('deep_dive') > 0} />
        <StatTile label={tEnum('suggestion', 'reported')} value={data ? count('reported') : '—'} hint={t('inbox.reportedHint')} />
        <StatTile label={tEnum('suggestion', 'accepted')} value={data ? count('accepted') : '—'} hint={t('inbox.acceptedHint')} />
        <StatTile label={tEnum('suggestion', 'dismissed')} value={data ? count('dismissed') : '—'} />
      </HairGrid>

      <Segmented
        label={t('inbox.filterLabel')}
        value={filter}
        onChange={setFilter}
        options={(['open', 'new', 'deep_dive', 'reported', 'accepted', 'dismissed', 'all'] as Filter[]).map((f) => ({
          value: f,
          label: f === 'open' ? t('inbox.filterOpen') : f === 'all' ? t('inbox.filterAll') : tEnum('suggestion', f),
          count: count(f),
        }))}
      />

      <DataState
        loading={loading && !data}
        error={data ? null : error}
        empty={all.length === 0}
        emptyTitle={t('inbox.empty')}
        emptyHint={t('inbox.emptyHint')}
      >
        <div className="grid gap-6 xl:grid-cols-12">
          <Panel className="h-fit xl:col-span-5" title={t('inbox.suggestions')} meta={list.length}>
            {list.length === 0 ? (
              <EmptyState title={t('inbox.nothingInView')} />
            ) : (
              <ul className="max-h-[calc(100vh-300px)] overflow-y-auto">
                {list.map((s) => (
                  <Row key={s.id} s={s} on={current?.id === s.id} onSelect={() => setPicked(s.id)} />
                ))}
              </ul>
            )}
          </Panel>
          <div className="min-w-0 xl:col-span-7">
            {current ? <Detail key={current.id} s={current} onChanged={refetch} /> : <Panel title={t('inbox.detail')}><EmptyState title={t('inbox.select')} /></Panel>}
          </div>
        </div>
      </DataState>
    </>
  );
}
