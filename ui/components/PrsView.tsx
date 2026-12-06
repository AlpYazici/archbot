'use client';

import { useMemo } from 'react';
import { api, type BotPr } from '@/lib/api';
import { tEnum, useT } from '@/lib/i18n';
import { useLiveFetch } from '@/lib/useLiveFetch';
import { absoluteTime, relativeTime, type Tone } from '@/lib/utils';
import { Badge } from './ui/badge';
import { Callout, DataState, ExtLink, Panel, PrStateBadge, Segmented, StatusLabel, Toolbar } from './ui';

// Every PR the bot opened, across repos, with its live GitHub state (read
// when the page loads and on SSE job events — no timer). A row opens the
// job page on its Changes tab.

const STATES = ['open', 'merged', 'closed', 'all'] as const;
type StateFilter = (typeof STATES)[number];

const CI_TONE: Record<string, Tone> = { success: 'success', failure: 'danger', pending: 'warning' };
const REVIEW_TONE: Record<string, Tone> = { approved: 'success', changes_requested: 'danger', review_required: 'warning' };

const matches = (p: BotPr, f: StateFilter) => f === 'all' || p.github?.state === f;

export function PrsView({
  filter,
  repo,
  onContext,
  onOpenJob,
}: {
  filter: string | null;
  repo: string | null;
  onContext: (ctx: { filter?: string | null; repo?: string | null }) => void;
  onOpenJob: (id: string) => void;
}) {
  const t = useT();
  const { data, error, loading } = useLiveFetch(['jobs'], api.getPrs, t('prs.loadFailed'));
  const state: StateFilter = STATES.includes(filter as StateFilter) ? (filter as StateFilter) : 'open';
  const all = useMemo(() => data?.prs ?? [], [data]);
  const repos = useMemo(() => Array.from(new Set(all.map((p) => p.repo_key).filter((r): r is string => !!r))).sort(), [all]);
  const inRepo = all.filter((p) => !repo || p.repo_key === repo);
  const rows = inRepo.filter((p) => matches(p, state));

  return (
    <>
      <Toolbar className="justify-between">
        <Segmented
          label={t('prs.stateLabel')}
          value={state}
          onChange={(v) => onContext({ filter: v === 'open' ? null : v })}
          options={STATES.map((s) => ({ value: s, label: t(`prs.state.${s}`), count: inRepo.filter((p) => matches(p, s)).length }))}
        />
        <label className="flex items-center gap-2 text-[12px] text-muted">
          {t('prs.repo')}
          <select className="select" value={repo ?? ''} onChange={(e) => onContext({ repo: e.target.value || null })}>
            <option value="">{t('prs.allRepos')}</option>
            {repos.map((r) => (
              <option key={r} value={r}>
                {r}
              </option>
            ))}
          </select>
        </label>
      </Toolbar>

      {data && data.errors.length > 0 && (
        <Callout tone="warning">
          <span className="mr-2 font-semibold">{t('prs.githubPartial')}</span>
          {data.errors.join(' · ')}
        </Callout>
      )}

      <Panel title={t('prs.title')} meta={data ? t('prs.meta', { shown: rows.length, total: all.length }) : undefined}>
        <DataState
          loading={loading && !data}
          error={data ? null : error}
          empty={rows.length === 0}
          emptyTitle={t(all.length ? 'prs.noMatch' : 'prs.none')}
          emptyHint={all.length ? undefined : t('prs.noneHint')}
        >
          <div className="overflow-x-auto">
            <table className="w-full min-w-[980px] text-left text-[12.5px]">
              <thead>
                <tr>
                  <th className="th">{t('prs.col.pr')}</th>
                  <th className="th">{t('prs.col.issue')}</th>
                  <th className="th">{t('prs.col.title')}</th>
                  <th className="th">{t('prs.col.repo')}</th>
                  <th className="th">{t('prs.col.ci')}</th>
                  <th className="th">{t('prs.col.review')}</th>
                  <th className="th text-right">{t('prs.col.size')}</th>
                  <th className="th text-right">{t('prs.col.updated')}</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((p) => {
                  const g = p.github;
                  const updated = g?.updated_at ?? p.updated_at;
                  return (
                    <tr key={p.job_id} className="cursor-pointer hover:bg-surface-2" onClick={() => onOpenJob(p.job_id)}>
                      <td className="td whitespace-nowrap">
                        <span className="flex items-center gap-2">
                          <ExtLink href={p.pr_url} onClick={(e) => e.stopPropagation()} className="font-mono text-[12px]">
                            #{p.number ?? '?'}
                          </ExtLink>
                          {g ? <PrStateBadge state={g.state} draft={g.draft} /> : <span className="text-subtle">—</span>}
                        </span>
                      </td>
                      <td className="td whitespace-nowrap font-mono text-[12px] font-medium">{p.issue_identifier}</td>
                      <td className="td max-w-[380px]">
                        <p className="truncate text-text" title={p.title}>
                          {p.title || '—'}
                        </p>
                      </td>
                      <td className="td whitespace-nowrap font-mono text-[11.5px] text-muted">{p.repo_key ?? '—'}</td>
                      <td className="td whitespace-nowrap">
                        {g?.ci ? <StatusLabel tone={CI_TONE[g.ci] ?? 'neutral'}>{tEnum('prCi', g.ci)}</StatusLabel> : <span className="text-subtle">—</span>}
                      </td>
                      <td className="td whitespace-nowrap">
                        {g?.review ? <Badge tone={REVIEW_TONE[g.review] ?? 'neutral'}>{tEnum('prReview', g.review)}</Badge> : <span className="text-subtle">—</span>}
                      </td>
                      <td className="td num whitespace-nowrap font-mono text-[11.5px]">
                        {g?.additions != null ? (
                          <span className="space-x-2">
                            <span className="text-success">+{g.additions}</span>
                            <span className="text-danger">−{g.deletions ?? 0}</span>
                          </span>
                        ) : (
                          <span className="text-subtle">—</span>
                        )}
                      </td>
                      <td className="td num whitespace-nowrap text-[11.5px] text-muted" title={absoluteTime(updated)}>
                        {relativeTime(updated)}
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
