'use client';

import { useCallback } from 'react';
import { api, type Repo } from '@/lib/api';
import { useT } from '@/lib/i18n';
import { isLive } from '@/lib/pipeline';
import { byNewestFirst, formatUsd, phaseTone, relativeTime } from '@/lib/utils';
import { useLiveFetch } from '@/lib/useLiveFetch';
import { Badge } from './ui/badge';
import { Breadcrumb, DataState, HairGrid, JobBadges, Panel, PhaseBadge, StatTile, StatusLabel, StatusDot } from './ui';

// Full-page repo view (`#view=settings&section=repos&repo=<key>`): stats
// and every job on a repo. Clicking a job opens its job page.
export function RepoPage({
  repo,
  onBack,
  onOpenJob,
}: {
  repo: Repo;
  onBack: () => void;
  onOpenJob: (id: string) => void;
}) {
  const t = useT();
  const repoKey = repo.key;
  const fetchJobs = useCallback(() => api.getRepoJobs(repoKey), [repoKey]);
  const { data, error, loading } = useLiveFetch(['jobs', 'steer'], fetchJobs, t('repoPage.loadFailed'));

  const jobs = [...(data?.jobs ?? [])].sort(byNewestFirst);
  const byPhase = Object.entries(data?.stats.by_phase ?? {});

  return (
    <>
      <Breadcrumb items={[{ label: t('nav.repos'), onClick: onBack }, { label: <span className="font-mono">{repo.key}</span> }]} />

      <div className="-mt-3 flex flex-wrap items-center gap-2 text-[12px] text-muted">
        <StatusLabel tone={repo.cloned ? 'success' : 'neutral'}>{t(repo.cloned ? 'repos.cloned' : 'repos.missing')}</StatusLabel>
        <Badge tone="outline">{t('repoPage.base', { branch: repo.base_branch })}</Badge>
        {repo.pr_base !== repo.base_branch && <Badge tone="outline">{t('repoPage.prsInto', { branch: repo.pr_base })}</Badge>}
        <Badge tone={repo.review ?? true ? 'info' : 'outline'}>{t(repo.review ?? true ? 'repoPage.reviewOn' : 'repoPage.reviewOff')}</Badge>
        {(repo.related ?? []).map((r) => (
          <Badge key={r} tone="outline">
            ↔ {r}
          </Badge>
        ))}
        <span className="break-all font-mono text-[11px]">{repo.remote}</span>
      </div>

      <DataState loading={loading && !data} error={data ? null : error} empty={false}>
        <HairGrid className="grid-cols-3 md:grid-cols-6">
          <StatTile label={t('repoPage.jobs')} value={data?.stats.total ?? 0} />
          <StatTile label={t('repoPage.prsOpened')} value={data?.stats.prs_opened ?? 0} />
          <StatTile label={t('repoPage.filesChanged')} value={data?.stats.files_changed ?? 0} />
          <StatTile label={t('repoPage.verifyCmds')} value={repo.verify.length} hint={repo.verify[0] ?? t('repoPage.stageSkipped')} />
          <div className="col-span-2 flex flex-col gap-1.5 bg-surface px-4 py-3.5">
            <span className="label">{t('repoPage.byPhase')}</span>
            <div className="flex flex-wrap gap-1.5">
              {byPhase.length === 0 ? (
                <span className="text-[12px] text-subtle">—</span>
              ) : (
                byPhase.map(([phase, count]) => (
                  <span key={phase} className="inline-flex items-center gap-1 font-mono text-[11px] tabular-nums text-muted">
                    <PhaseBadge phase={phase} />
                    {count}
                  </span>
                ))
              )}
            </div>
          </div>
        </HairGrid>

        <Panel title={t('repoPage.jobs')} meta={jobs.length}>
          <DataState loading={false} error={null} empty={jobs.length === 0} emptyTitle={t('repoPage.noJobs')}>
            <div className="overflow-x-auto">
              <table className="w-full min-w-[760px] text-[12.5px]">
                <thead>
                  <tr>
                    <th className="th">{t('repoPage.col.issue')}</th>
                    <th className="th">{t('repoPage.col.title')}</th>
                    <th className="th">{t('repoPage.col.stage')}</th>
                    <th className="th text-right">{t('repoPage.col.cost')}</th>
                    <th className="th text-right">{t('repoPage.col.updated')}</th>
                  </tr>
                </thead>
                <tbody>
                  {jobs.map((j) => (
                    <tr key={j.id} className="cursor-pointer hover:bg-surface-2" onClick={() => onOpenJob(j.id)}>
                      <td className="td whitespace-nowrap">
                        <span className="inline-flex items-center gap-2 font-mono text-[11.5px] font-medium">
                          <StatusDot tone={phaseTone(j.phase)} live={isLive(j)} />
                          {j.issue_identifier}
                        </span>
                      </td>
                      <td className="td">
                        <span className="flex flex-wrap items-center gap-1.5">
                          <span className="truncate" title={j.title}>
                            {j.title}
                          </span>
                          <JobBadges job={j} />
                        </span>
                      </td>
                      <td className="td">
                        <PhaseBadge phase={j.phase} />
                      </td>
                      <td className="td num text-[11.5px]">{formatUsd(j.usage_total.cost_usd)}</td>
                      <td className="td num text-[11px] text-muted">{relativeTime(j.updated_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </DataState>
        </Panel>
      </DataState>
    </>
  );
}
