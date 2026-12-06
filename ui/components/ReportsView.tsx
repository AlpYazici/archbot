'use client';

import { useCallback, useState } from 'react';
import dynamic from 'next/dynamic';
import { ArrowRight, ChevronDown, ChevronRight } from 'lucide-react';
import { api, type FactoryHealth, type FactoryLearning, type Job, type Suggestion } from '@/lib/api';
import { tEnum, useT } from '@/lib/i18n';
import { useLiveFetch, type Live } from '@/lib/useLiveFetch';
import { useOnce } from '@/lib/useOnce';
import { absoluteTime, cn, relativeTime, shortDate, type Tone } from '@/lib/utils';
import { Badge } from './ui/badge';
import { Button } from './ui/button';
import { ReplayBadge, ruleReady } from './AgentsView';
import { NightlyView } from './NightlyView';
import { needsDecision, SuggestionsView } from './SuggestionsView';
import {
  Callout,
  DataState,
  DocViewer,
  EmptyState,
  ExtLink,
  HairGrid,
  Markdown,
  PageTabs,
  Panel,
  Spinner,
  StatTile,
  StatusDot,
} from './ui';

// Reports: how the factory is doing (metrics, spend), what it does by itself
// at night, what it suggests and learns, the Slack notes and the knowledge
// it reads. The tab lives in the URL.

// The chart library only loads when Metrics or Usage is opened.
const MetricsView = dynamic(() => import('./MetricsView').then((m) => m.MetricsView), {
  ssr: false,
  loading: () => <Spinner />,
});
const UsageView = dynamic(() => import('./UsageView').then((m) => m.UsageView), {
  ssr: false,
  loading: () => <Spinner />,
});

const REPORT_TABS = ['metrics', 'usage', 'nightly', 'suggestions', 'learnings', 'slack', 'knowledge'] as const;
type Tab = (typeof REPORT_TABS)[number];

// ---------------- learnings ----------------

const LEARNING_TONE: Record<string, Tone> = { merged: 'success', rejected: 'neutral', proposed: 'info' };

function evidenceJobs(l: FactoryLearning): string[] {
  try {
    const v = JSON.parse(l.evidence ?? '[]');
    return Array.isArray(v) ? v.map(String) : [];
  } catch {
    return [];
  }
}

function LearningsView({ onOpenJob, onOpenRules }: { onOpenJob: (id: string) => void; onOpenRules: () => void }) {
  const t = useT();
  const { data, error, loading } = useLiveFetch(['factory'], api.getFactoryLearnings, t('monitor.loadLearnings'));
  const list = [...(data ?? [])].reverse();
  const ready = list.filter(ruleReady).length;
  return (
    <>
      <p className="text-[12.5px] text-muted">{t('learnings.intro')}</p>
      {ready > 0 && (
        <Callout tone="info" className="flex flex-wrap items-center gap-3">
          <span>{t('learnings.ready', { count: ready })}</span>
          <Button size="sm" variant="outline" className="ml-auto" onClick={onOpenRules}>
            {t('learnings.openRules')}
            <ArrowRight />
          </Button>
        </Callout>
      )}
      <Panel title={t('monitor.learnings')} meta={list.length || undefined}>
        <DataState
          loading={loading && !data}
          error={data ? null : error}
          empty={list.length === 0}
          emptyTitle={t('monitor.noLearnings')}
          emptyHint={t('monitor.noLearningsHint')}
        >
          <div className="overflow-x-auto">
            <table className="w-full min-w-[760px] text-[12px]">
              <thead>
                <tr>
                  <th className="th">{t('monitor.col.when')}</th>
                  <th className="th">{t('monitor.col.class')}</th>
                  <th className="th">{t('monitor.col.summary')}</th>
                  <th className="th">{t('monitor.col.evidence')}</th>
                  <th className="th">{t('monitor.col.status')}</th>
                  <th className="th">{t('learnings.col.rule')}</th>
                </tr>
              </thead>
              <tbody>
                {list.map((l) => {
                  const jobs = evidenceJobs(l);
                  return (
                    <tr key={l.id} className="hover:bg-surface-2">
                      <td className="td whitespace-nowrap text-[11.5px] text-muted" title={absoluteTime(l.ts)}>
                        {shortDate(l.ts)}
                      </td>
                      <td className="td whitespace-nowrap font-mono text-[11.5px] text-text">{l.finding_class}</td>
                      <td className="td text-muted">{l.summary}</td>
                      <td className="td font-mono text-[11.5px]">
                        {jobs.slice(0, 3).map((j) => (
                          <button
                            key={j}
                            className="mr-2 text-muted underline decoration-border-strong underline-offset-2 hover:text-accent"
                            onClick={() => onOpenJob(j)}
                          >
                            {j}
                          </button>
                        ))}
                        {jobs.length > 3 && <span className="text-subtle">+{jobs.length - 3}</span>}
                      </td>
                      <td className="td whitespace-nowrap">
                        <span className="flex items-center gap-2">
                          <Badge tone={LEARNING_TONE[l.status] ?? 'neutral'}>{tEnum('monitor.learningStatus', l.status)}</Badge>
                          {l.pr_url && <ExtLink href={l.pr_url}>PR</ExtLink>}
                        </span>
                      </td>
                      <td className="td whitespace-nowrap text-[12px]">
                        <span className="flex items-center gap-2">
                          {l.applied_rev != null ? (
                            <span className="text-muted">{t('learnings.applied', { rev: l.applied_rev })}</span>
                          ) : ruleReady(l) ? (
                            <button onClick={onOpenRules} className="text-accent hover:underline">
                              {t('learnings.review')}
                            </button>
                          ) : (
                            <span className="text-subtle">{t(l.status === 'proposed' ? 'learnings.drafting' : 'learnings.none')}</span>
                          )}
                          <ReplayBadge l={l} />
                        </span>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </DataState>
      </Panel>
    </>
  );
}

// ---------------- Slack notes ----------------

function SlackNotesView() {
  const t = useT();
  const [day, setDay] = useState<string | null>(null);
  const fetchNotes = useCallback(() => api.getSlackNotes(day ?? undefined), [day]);
  const { data, error, loading } = useLiveFetch(['factory'], fetchNotes, t('slackNotes.load'));
  const notes = data?.notes ?? [];
  return (
    <>
      <div className="flex flex-wrap items-center gap-3">
        <p className="mr-auto text-[12.5px] text-muted">{t('slackNotes.intro')}</p>
        {data && data.days.length > 0 && (
          <label className="flex items-center gap-2 text-[12px] text-muted">
            {t('slackNotes.day')}
            <select className="select" value={data.day ?? ''} onChange={(e) => setDay(e.target.value)}>
              {data.days.map((d) => (
                <option key={d} value={d}>
                  {shortDate(d)} · {d}
                </option>
              ))}
            </select>
          </label>
        )}
      </div>
      <DataState
        loading={loading && !data}
        error={data ? null : error}
        empty={notes.length === 0}
        emptyTitle={t(data?.days.length ? 'slackNotes.noneThatDay' : 'slackNotes.none')}
        emptyHint={t('slackNotes.noneHint')}
      >
        <div className="grid gap-6 xl:grid-cols-2">
          {notes.map((n) => (
            <Panel key={n.channel} title={<span className="font-mono">#{n.name ?? n.channel}</span>} meta={relativeTime(n.ts)}>
              <div className="p-4">
                <Markdown text={n.text} />
              </div>
            </Panel>
          ))}
        </div>
      </DataState>
    </>
  );
}

// ---------------- knowledge ----------------

type OpenItem = { source: 'repo' | 'confluence'; key: string; title: string };

// A repo map or a Confluence page copy, read-only.
function ItemReader({ item }: { item: OpenItem }) {
  const t = useT();
  const { data, error } = useOnce(`${item.source}:${item.key}`, () => api.getKnowledgeItem(item.source, item.key), t('knowledge.loadItem'));
  return (
    <DocViewer
      name={item.source === 'repo' ? `${item.key}.md` : item.title}
      markdown
      content={data ? data.content ?? '' : null}
      error={error}
      meta={data?.version ? <span className="font-mono">{data.version.slice(0, 10)}</span> : undefined}
      actions={data?.url && <ExtLink href={data.url}>{t('knowledge.original')}</ExtLink>}
    />
  );
}

// The copied pages of one space, in tree order (indented by depth).
function SpacePages({ space, open, onOpen }: { space: string; open: OpenItem | null; onOpen: (i: OpenItem) => void }) {
  const t = useT();
  const fetchPages = useCallback(() => api.getKnowledgeItems('confluence', space), [space]);
  const { data, error, loading } = useLiveFetch(['factory'], fetchPages, t('knowledge.loadPages'));
  return (
    <DataState loading={loading && !data} error={data ? null : error} empty={(data ?? []).length === 0} emptyTitle={t('knowledge.noPages')}>
      <ul className="max-h-[420px] overflow-y-auto border-t border-border/70 bg-bg/60">
        {(data ?? []).map((pg) => {
          const on = open?.source === 'confluence' && open.key === pg.key;
          return (
            <li key={pg.key}>
              <button
                onClick={() => onOpen({ source: 'confluence', key: pg.key, title: pg.title })}
                aria-current={on ? 'true' : undefined}
                title={[...pg.path, pg.title].join(' › ')}
                className={cn('block w-full truncate py-1.5 pr-4 text-left text-[12px]', on ? 'bg-accent-soft/50 text-text' : 'text-muted hover:bg-surface-2 hover:text-text')}
                style={{ paddingLeft: `${28 + pg.path.length * 14}px` }}
              >
                {pg.title}
              </button>
            </li>
          );
        })}
      </ul>
    </DataState>
  );
}

function KnowledgeView() {
  const t = useT();
  const { data, error, loading } = useLiveFetch(['factory', 'repos'], api.getKnowledge, t('knowledge.load'));
  const [open, setOpen] = useState<OpenItem | null>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  const errors = data?.last_sync?.result.confluence?.errors ?? [];
  const spaces = data ? Array.from(new Set([...data.sources.confluence.configured, ...Object.keys(data.sources.confluence.spaces)])) : [];
  // "<KEY>: …" is the space's error, "<KEY>/<page>: …" one of its pages'.
  const ofSpace = (key: string, e: string) => e.startsWith(`${key}:`) || e.startsWith(`${key}/`);
  const spaceError = (key: string) => errors.find((e) => ofSpace(key, e))?.slice(key.length + 1).trim() ?? null;
  const general = errors.filter((e) => !spaces.some((k) => ofSpace(k, e)));
  const mapped = (data?.repos ?? []).filter((r) => r.version).length;

  return (
    <>
      <p className="text-[12.5px] text-muted">{t('knowledge.intro')}</p>
      <DataState loading={loading && !data} error={data ? null : error} empty={false}>
        {data && (
          <>
            <HairGrid className="grid-cols-2 xl:grid-cols-4">
              <StatTile
                label={t('knowledge.folder')}
                value={t(data.rendered ? 'knowledge.ready' : 'knowledge.notYet')}
                tone={data.rendered ? 'success' : 'warning'}
                hint={<span className="font-mono">{data.dir}</span>}
              />
              <StatTile
                label={t('knowledge.lastSync')}
                value={data.last_sync ? relativeTime(data.last_sync.ts) : '—'}
                hint={data.last_sync ? absoluteTime(data.last_sync.ts) : t('knowledge.neverSynced')}
              />
              <StatTile label={t('knowledge.pages')} value={data.sources.confluence.items} hint={t('knowledge.pagesHint', { count: spaces.length })} />
              <StatTile label={t('knowledge.maps')} value={`${mapped}/${data.repos.length}`} hint={t('knowledge.mapsHint')} />
            </HairGrid>

            {general.length > 0 && <Callout tone="danger">{general.join(' · ')}</Callout>}

            <div className="grid gap-6 xl:grid-cols-12">
              <div className="flex min-w-0 flex-col gap-6 xl:col-span-5">
                <Panel title={t('knowledge.spaces')} meta={spaces.length || undefined}>
                  {spaces.length === 0 ? (
                    <EmptyState title={t('knowledge.noSpaces')} hint={t('knowledge.noSpacesHint')} />
                  ) : (
                    <ul>
                      {spaces.map((key) => {
                        const err = spaceError(key);
                        const count = data.sources.confluence.spaces[key] ?? 0;
                        const isOpen = expanded === key;
                        return (
                          <li key={key} className="border-b border-border/70 last:border-0">
                            <button
                              onClick={() => setExpanded(isOpen ? null : key)}
                              disabled={count === 0}
                              aria-expanded={isOpen}
                              className="flex w-full items-baseline gap-2 px-4 py-2.5 text-left enabled:hover:bg-surface-2 disabled:cursor-default"
                            >
                              {isOpen ? <ChevronDown className="h-3 w-3 self-center text-subtle" /> : <ChevronRight className="h-3 w-3 self-center text-subtle" />}
                              <StatusDot tone={err ? 'danger' : key in data.sources.confluence.spaces ? 'success' : 'neutral'} />
                              <span className="font-mono text-[12px] text-text">{key}</span>
                              {err ? (
                                <span className="ml-auto text-right text-[12px] text-danger">{err}</span>
                              ) : (
                                <span className="ml-auto text-[12px] tabular-nums text-muted">{t('connections.pages', { count })}</span>
                              )}
                            </button>
                            {isOpen && <SpacePages space={key} open={open} onOpen={setOpen} />}
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </Panel>
                <Panel title={t('knowledge.repos')} meta={data.repos.length || undefined}>
                  <ul>
                    {data.repos.map((r) => (
                      <li key={r.key}>
                        <button
                          onClick={() => setOpen({ source: 'repo', key: r.key, title: r.key })}
                          disabled={!r.version}
                          aria-current={open?.source === 'repo' && open.key === r.key ? 'true' : undefined}
                          className={cn(
                            'grid w-full grid-cols-[minmax(0,1fr)_auto] gap-3 border-b border-border/70 px-4 py-2.5 text-left disabled:cursor-default',
                            open?.source === 'repo' && open.key === r.key ? 'bg-accent-soft/50' : 'enabled:hover:bg-surface-2'
                          )}
                        >
                          <span className="min-w-0">
                            <span className="block font-mono text-[12px] text-text">{r.key}</span>
                            <span className="block truncate text-[12px] text-muted">{r.purpose || t('knowledge.noMap')}</span>
                          </span>
                          <span className="text-right text-[11.5px] tabular-nums text-subtle">
                            {r.version ? (
                              <>
                                <span className="block font-mono">{r.version.slice(0, 7)}</span>
                                {r.updated_at && <span className="block">{relativeTime(r.updated_at)}</span>}
                              </>
                            ) : (
                              '—'
                            )}
                          </span>
                        </button>
                      </li>
                    ))}
                  </ul>
                </Panel>
              </div>
              <div className="min-w-0 xl:col-span-7">
                {open ? (
                  <ItemReader key={`${open.source}:${open.key}`} item={open} />
                ) : (
                  <Panel title={t('knowledge.reader')}>
                    <EmptyState title={t('knowledge.pick')} hint={t('knowledge.pickHint')} />
                  </Panel>
                )}
              </div>
            </div>
          </>
        )}
      </DataState>
    </>
  );
}

// ---------------- the screen ----------------

export function ReportsView({
  section,
  onSection,
  jobs,
  health,
  suggestions,
  onOpenJob,
  onOpenRules,
}: {
  section: string | null;
  onSection: (s: string) => void;
  jobs: Job[] | null;
  health: FactoryHealth | null;
  suggestions: Live<Suggestion[]>;
  onOpenJob: (id: string) => void;
  onOpenRules: () => void;
}) {
  const t = useT();
  const tab: Tab = (REPORT_TABS as readonly string[]).includes(section ?? '') ? (section as Tab) : 'metrics';
  const decide = (suggestions.data ?? []).filter(needsDecision).length;
  const stale = !!(health?.observer_stale && health.last_observer);
  return (
    <>
      <PageTabs
        label={t('nav.reports')}
        value={tab}
        onChange={onSection}
        tabs={REPORT_TABS.map((v) => ({
          value: v,
          label: t(`reports.tab.${v}`),
          badge:
            v === 'suggestions' && decide > 0 ? (
              <span className="tabular-nums text-subtle">{decide}</span>
            ) : v === 'nightly' && stale ? (
              <StatusDot tone="danger" />
            ) : undefined,
        }))}
      />
      {tab === 'metrics' ? (
        <MetricsView />
      ) : tab === 'usage' ? (
        <UsageView jobs={jobs} />
      ) : tab === 'nightly' ? (
        <NightlyView health={health} jobs={jobs} onOpenJob={onOpenJob} />
      ) : tab === 'suggestions' ? (
        <SuggestionsView suggestions={suggestions} />
      ) : tab === 'learnings' ? (
        <LearningsView onOpenJob={onOpenJob} onOpenRules={onOpenRules} />
      ) : tab === 'slack' ? (
        <SlackNotesView />
      ) : (
        <KnowledgeView />
      )}
    </>
  );
}
