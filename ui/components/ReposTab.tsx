'use client';

import { useEffect, useState } from 'react';
import { DownloadCloud, Plus, Trash2 } from 'lucide-react';
import { api, type Project, type Repo, type UpdateRepoBody } from '@/lib/api';
import { useT, type TKey } from '@/lib/i18n';
import { errorMessage, truncate } from '@/lib/utils';
import { useLiveFetch } from '@/lib/useLiveFetch';
import { Badge } from './ui/badge';
import { Button } from './ui/button';
import {
  ConfirmDelete,
  DataState,
  ErrorBanner,
  HairGrid,
  Modal,
  Panel,
  StatTile,
  StatusLabel,
  Toggle,
  Toolbar,
} from './ui';
import { AddRepoDialog } from './AddRepoDialog';
import { RepoPage } from './RepoPage';

// Mandatory factory review of every non-bot PR. Optimistic: flips at once,
// reverts (and reports) if the PATCH fails; the `repos` event refetches.
function ReviewToggle({ repo, onError }: { repo: Repo; onError: (msg: string) => void }) {
  const t = useT();
  const actual = repo.review ?? true;
  const [shown, setShown] = useState(actual);
  const [busy, setBusy] = useState(false);
  useEffect(() => setShown(actual), [actual]);

  const change = async (v: boolean) => {
    setShown(v);
    setBusy(true);
    try {
      await api.updateRepo(repo.key, { review: v });
    } catch (e) {
      setShown(actual);
      onError(errorMessage(e, t(v ? 'repos.reviewOnFailed' : 'repos.reviewOffFailed', { repo: repo.key })));
    } finally {
      setBusy(false);
    }
  };

  return (
    <span className="inline-flex items-center gap-2">
      <Toggle checked={shown} onChange={change} disabled={busy} label={t('repos.reviewToggle', { repo: repo.key })} />
      <span className={shown ? 'text-[12px] text-text' : 'text-[12px] text-subtle'}>
        {t(shown ? 'repos.on' : 'repos.off')}
      </span>
    </span>
  );
}

function RepoRow({
  repo,
  projects,
  onChanged,
  onError,
  onOpen,
}: {
  repo: Repo;
  projects: Project[];
  onChanged: () => void;
  onError: (msg: string) => void;
  onOpen: (repo: Repo) => void;
}) {
  const t = useT();
  const [branches, setBranches] = useState<string[]>([]);
  const [loadedBranches, setLoadedBranches] = useState(false);
  const [cloning, setCloning] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [deleteFiles, setDeleteFiles] = useState(false);
  const [busy, setBusy] = useState(false);
  const [verifyOpen, setVerifyOpen] = useState(false);
  const [verifyText, setVerifyText] = useState('');
  const [savingVerify, setSavingVerify] = useState(false);

  const loadBranches = async () => {
    if (loadedBranches || !repo.cloned) return;
    try {
      const b = await api.getRepoBranches(repo.key);
      setBranches(b);
      setLoadedBranches(true);
    } catch (e) {
      onError(errorMessage(e, t('repos.loadBranchesFailed')));
    }
  };

  const change = async (body: UpdateRepoBody, failed: TKey) => {
    try {
      await api.updateRepo(repo.key, body);
      onChanged();
    } catch (e) {
      onError(errorMessage(e, t(failed)));
    }
  };

  const clone = async () => {
    setCloning(true);
    try {
      await api.cloneRepo(repo.key);
      onChanged();
    } catch (e) {
      onError(errorMessage(e, t('repos.cloneFailed')));
    } finally {
      setCloning(false);
    }
  };

  const openVerify = () => {
    setVerifyText(repo.verify.join('\n'));
    setVerifyOpen(true);
  };

  const saveVerify = async () => {
    setSavingVerify(true);
    try {
      await api.updateRepo(repo.key, {
        verify: verifyText
          .split('\n')
          .map((s) => s.trim())
          .filter(Boolean),
      });
      setVerifyOpen(false);
      onChanged();
    } catch (e) {
      onError(errorMessage(e, t('repos.verifyFailed')));
    } finally {
      setSavingVerify(false);
    }
  };

  const doDelete = async () => {
    setBusy(true);
    try {
      await api.deleteRepo(repo.key, deleteFiles);
      onChanged();
    } catch (e) {
      onError(errorMessage(e, t('repos.deleteFailed')));
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  };

  const options = branches.length ? branches : repo.base_branch ? [repo.base_branch] : [];
  const stop = (e: React.MouseEvent) => e.stopPropagation();

  return (
    <tr className="group cursor-pointer hover:bg-surface-2" onClick={() => onOpen(repo)}>
      <td className="td">
        <button
          className="font-mono text-[12px] font-medium text-text hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30"
          onClick={(e) => {
            e.stopPropagation();
            onOpen(repo);
          }}
        >
          {repo.key}
        </button>
        {(repo.related ?? []).length > 0 && (
          <div className="mt-1 flex flex-wrap gap-1" title={t('repos.related')}>
            {(repo.related ?? []).map((r) => (
              <Badge key={r} tone="outline">
                ↔ {r}
              </Badge>
            ))}
          </div>
        )}
      </td>
      <td className="td" onClick={stop}>
        <select
          className="select"
          aria-label={t('repos.projectLabel', { repo: repo.key })}
          value={repo.project ?? ''}
          onChange={(e) => change({ project: e.target.value }, 'repos.projectFailed')}
        >
          {!repo.project && <option value="">—</option>}
          {projects.map((p) => (
            <option key={p.key} value={p.key}>
              {p.key}
            </option>
          ))}
        </select>
      </td>
      <td className="td font-mono text-[11px] text-muted" title={repo.remote}>
        {truncate(repo.remote.replace(/^https:\/\/github\.com\//, ''), 40)}
      </td>
      <td className="td whitespace-nowrap" onClick={stop}>
        <select
          className="select"
          aria-label={t('repos.baseLabel', { repo: repo.key })}
          value={repo.base_branch}
          disabled={!repo.cloned}
          onFocus={loadBranches}
          onChange={(e) => change({ base_branch: e.target.value }, 'repos.baseFailed')}
        >
          {options.map((b) => (
            <option key={b} value={b}>
              {b}
            </option>
          ))}
        </select>
        {repo.pr_base !== repo.base_branch && (
          <span className="ml-1.5 font-mono text-[11.5px] text-muted" title={t('repos.prInto', { branch: repo.pr_base })}>
            → {repo.pr_base}
          </span>
        )}
      </td>
      <td className="td font-mono text-[11px] text-muted">{repo.teams.length ? repo.teams.join(', ') : '—'}</td>
      <td className="td" onClick={stop}>
        <button
          className="focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30"
          title={repo.verify.length ? repo.verify.join('\n') : t('repos.noVerifyTitle')}
          onClick={openVerify}
        >
          {repo.verify.length ? (
            <Badge tone="success">
              {t('repos.cmds', { count: repo.verify.length })}
            </Badge>
          ) : (
            <Badge tone="outline">{t('repos.none')}</Badge>
          )}
        </button>
        <Modal open={verifyOpen} onClose={() => setVerifyOpen(false)} title={t('repos.verifyTitle', { repo: repo.key })}>
          <div className="flex flex-col gap-3">
            <p className="text-[11.5px] text-muted">
              {t('repos.verifyHelp')}
            </p>
            <textarea
              aria-label={t('repos.verifyLabel')}
              className="input h-28 w-full font-mono text-[11.5px]"
              placeholder={'npm run lint\nnpm test'}
              value={verifyText}
              onChange={(e) => setVerifyText(e.target.value)}
            />
            <div className="flex justify-end gap-2">
              <Button variant="outline" onClick={() => setVerifyOpen(false)}>
                {t('common.cancel')}
              </Button>
              <Button disabled={savingVerify} onClick={saveVerify}>
                {savingVerify ? t('repos.saving') : t('common.save')}
              </Button>
            </div>
          </div>
        </Modal>
      </td>
      <td className="td" onClick={stop}>
        <ReviewToggle repo={repo} onError={onError} />
      </td>
      <td className="td">
        <StatusLabel tone={repo.cloned ? 'success' : 'neutral'}>{t(repo.cloned ? 'repos.cloned' : 'repos.missing')}</StatusLabel>
      </td>
      <td className="td py-1.5" onClick={stop}>
        <div className="flex items-center justify-end gap-2">
          {!repo.cloned && (
            <Button variant="outline" size="sm" disabled={cloning} onClick={clone}>
              <DownloadCloud />
              {cloning ? t('repos.cloning') : t('repos.clone')}
            </Button>
          )}
          {confirming ? (
            <ConfirmDelete busy={busy} onConfirm={doDelete} onCancel={() => setConfirming(false)}>
              <label className="flex items-center gap-1 text-[11px] text-muted">
                <input type="checkbox" checked={deleteFiles} onChange={(e) => setDeleteFiles(e.target.checked)} />
                {t('repos.alsoDeleteFiles')}
              </label>
            </ConfirmDelete>
          ) : (
            <Button
              variant="ghost"
              size="icon"
              className="opacity-0 group-hover:opacity-100 focus-visible:opacity-100"
              aria-label={t('repos.deleteLabel', { repo: repo.key })}
              title={t('repos.deleteTitle')}
              onClick={() => {
                setDeleteFiles(false);
                setConfirming(true);
              }}
            >
              <Trash2 />
            </Button>
          )}
        </div>
      </td>
    </tr>
  );
}

// The repo registry; the open repo page (`openKey`) lives in the URL.
export function ReposTab({
  openKey,
  projects,
  onOpenRepo,
  onError,
  onOpenJob,
}: {
  openKey: string | null;
  projects: Project[];
  onOpenRepo: (key: string | null) => void;
  onError: (msg: string | null) => void;
  onOpenJob: (id: string) => void;
}) {
  const t = useT();
  const [dialogOpen, setDialogOpen] = useState(false);
  const [rowError, setRowError] = useState<string | null>(null);

  const { data: repos, error, loading, refetch: load } = useLiveFetch(['repos'], api.getRepos, t('repos.loadRepos'));
  useEffect(() => {
    onError(repos ? error : null);
  }, [repos, error, onError]);

  const openRepo = openKey ? repos?.find((r) => r.key === openKey) : null;
  if (openRepo) {
    return <RepoPage repo={openRepo} onBack={() => onOpenRepo(null)} onOpenJob={onOpenJob} />;
  }

  const list = repos ?? [];
  return (
    <>
      <Toolbar>
        <Button onClick={() => setDialogOpen(true)}>
          <Plus />
          {t('repos.add')}
        </Button>
      </Toolbar>

      <HairGrid className="grid-cols-2 md:grid-cols-4">
        <StatTile label={t('repos.statRepos')} value={repos ? list.length : '—'} />
        <StatTile label={t('repos.statCloned')} value={repos ? list.filter((r) => r.cloned).length : '—'} hint={t('repos.statClonedHint')} />
        <StatTile label={t('repos.statVerify')} value={repos ? list.filter((r) => r.verify.length).length : '—'} hint={t('repos.statVerifyHint')} />
        <StatTile label={t('repos.statReview')} value={repos ? list.filter((r) => r.review ?? true).length : '—'} hint={t('repos.statReviewHint')} />
      </HairGrid>

      {rowError && <ErrorBanner message={rowError} onDismiss={() => setRowError(null)} />}

      <Panel title={t('repos.registry')} meta={repos ? list.length : undefined}>
        <DataState
          loading={loading && !repos}
          error={repos ? null : error}
          empty={list.length === 0}
          emptyTitle={t('repos.noRepos')}
          emptyHint={t('repos.noReposHint')}
        >
          <div className="overflow-x-auto">
            <table className="w-full min-w-[1080px] text-left text-[12.5px]">
              <thead>
                <tr>
                  <th className="th">{t('repos.col.key')}</th>
                  <th className="th">{t('repos.col.project')}</th>
                  <th className="th">{t('repos.col.remote')}</th>
                  <th className="th">{t('repos.col.base')}</th>
                  <th className="th">{t('repos.col.teams')}</th>
                  <th className="th">{t('repos.col.verify')}</th>
                  <th className="th">{t('repos.col.review')}</th>
                  <th className="th">{t('repos.col.clone')}</th>
                  <th className="th">
                    <span className="sr-only">{t('repos.col.actions')}</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {list.map((repo) => (
                  <RepoRow
                    key={repo.key}
                    repo={repo}
                    projects={projects}
                    onChanged={load}
                    onError={setRowError}
                    onOpen={(r) => onOpenRepo(r.key)}
                  />
                ))}
              </tbody>
            </table>
          </div>
        </DataState>
      </Panel>

      <AddRepoDialog open={dialogOpen} projects={projects} onClose={() => setDialogOpen(false)} onCreated={load} />
    </>
  );
}
