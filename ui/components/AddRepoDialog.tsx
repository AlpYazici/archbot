'use client';

import { useEffect, useState } from 'react';
import { api, apiProject, type GithubRepo, type Project } from '@/lib/api';
import { useT } from '@/lib/i18n';
import { errorMessage } from '@/lib/utils';
import { Button } from './ui/button';
import { ErrorBanner, Modal } from './ui';

export function AddRepoDialog({
  open,
  projects,
  onClose,
  onCreated,
}: {
  open: boolean;
  projects: Project[];
  onClose: () => void;
  onCreated: () => void;
}) {
  const t = useT();
  const [ghRepos, setGhRepos] = useState<GithubRepo[]>([]);
  const [selected, setSelected] = useState<GithubRepo | null>(null);
  const [branches, setBranches] = useState<string[]>([]);
  const [baseBranch, setBaseBranch] = useState('');
  const [teams, setTeams] = useState('');
  const [verifyText, setVerifyText] = useState('');
  const [cloneNow, setCloneNow] = useState(true);
  const [project, setProject] = useState('');
  const [loadingRepos, setLoadingRepos] = useState(false);
  const [loadingBranches, setLoadingBranches] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Reset + load github repos when the dialog opens.
  useEffect(() => {
    if (!open) return;
    setSelected(null);
    setBranches([]);
    setBaseBranch('');
    setTeams('');
    setVerifyText('');
    setCloneNow(true);
    // The chosen project, else the first one.
    setProject(apiProject() ?? projects[0]?.key ?? '');
    setError(null);
    setLoadingRepos(true);
    api
      .getGithubRepos()
      .then((r) => setGhRepos(r))
      .catch((e) => setError(errorMessage(e, t('addRepo.loadGithub'))))
      .finally(() => setLoadingRepos(false));
  }, [open]);

  const onSelectRepo = async (fullName: string) => {
    const repo = ghRepos.find((r) => `${r.owner}/${r.name}` === fullName) ?? null;
    setSelected(repo);
    setBranches([]);
    setBaseBranch('');
    if (!repo) return;
    setLoadingBranches(true);
    setError(null);
    try {
      const b = await api.getGithubRepoBranches(repo.name, repo.owner);
      setBranches(b);
      setBaseBranch(b.includes('test') ? 'test' : repo.default_branch);
    } catch (e) {
      setError(errorMessage(e, t('addRepo.loadBranches')));
      setBaseBranch(repo.default_branch);
    } finally {
      setLoadingBranches(false);
    }
  };

  const submit = async () => {
    if (!selected) return;
    setSubmitting(true);
    setError(null);
    try {
      await api.createRepo({
        key: selected.name,
        remote: selected.clone_url,
        base_branch: baseBranch || selected.default_branch,
        teams: teams
          .split(',')
          .map((s) => s.trim())
          .filter(Boolean),
        verify: verifyText
          .split('\n')
          .map((s) => s.trim())
          .filter(Boolean),
        clone: cloneNow,
        project: project || undefined,
      });
      onCreated();
      onClose();
    } catch (e) {
      setError(errorMessage(e, t('addRepo.createFailed')));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal open={open} onClose={onClose} title={t('addRepo.title')}>
      <div className="flex flex-col gap-3">
        {error && <ErrorBanner message={error} onDismiss={() => setError(null)} />}

        <label className="flex flex-col gap-1">
          <span className="label">{t('addRepo.project')}</span>
          <select className="input cursor-pointer" value={project} onChange={(e) => setProject(e.target.value)}>
            {projects.map((p) => (
              <option key={p.key} value={p.key}>
                {p.name}
              </option>
            ))}
          </select>
        </label>

        <label className="flex flex-col gap-1">
          <span className="label">{t('addRepo.githubRepo')}</span>
          <select
            className="input cursor-pointer"
            value={selected ? `${selected.owner}/${selected.name}` : ''}
            disabled={loadingRepos}
            onChange={(e) => onSelectRepo(e.target.value)}
          >
            <option value="" disabled>
              {t(loadingRepos ? 'addRepo.loading' : 'addRepo.select')}
            </option>
            {ghRepos.map((r) => (
              <option key={`${r.owner}/${r.name}`} value={`${r.owner}/${r.name}`}>
                {r.owner}/{r.name} · {r.default_branch}
              </option>
            ))}
          </select>
        </label>

        <label className="flex flex-col gap-1">
          <span className="label">{t('addRepo.baseBranch')}</span>
          <select
            className="input cursor-pointer"
            value={baseBranch}
            disabled={!selected || loadingBranches}
            onChange={(e) => setBaseBranch(e.target.value)}
          >
            {loadingBranches && <option value="">{t('addRepo.loading')}</option>}
            {!loadingBranches && branches.length === 0 && selected && (
              <option value={selected.default_branch}>{selected.default_branch}</option>
            )}
            {branches.map((b) => (
              <option key={b} value={b}>
                {b}
              </option>
            ))}
          </select>
        </label>

        <label className="flex flex-col gap-1">
          <span className="label">{t('addRepo.teams')}</span>
          <input
            className="input"
            value={teams}
            placeholder={t('addRepo.teamsPlaceholder')}
            onChange={(e) => setTeams(e.target.value)}
          />
        </label>

        <label className="flex flex-col gap-1">
          <span className="label">{t('addRepo.verify')}</span>
          <textarea
            className="input h-20 w-full font-mono text-[11.5px]"
            placeholder={'npm run lint\nnpm test'}
            value={verifyText}
            onChange={(e) => setVerifyText(e.target.value)}
          />
        </label>

        <label className="flex items-center gap-2 text-[12.5px]">
          <input
            type="checkbox"
            checked={cloneNow}
            onChange={(e) => setCloneNow(e.target.checked)}
          />
          {t('addRepo.cloneNow')}
        </label>

        <div className="mt-1 flex justify-end gap-2">
          <Button variant="outline" onClick={onClose}>
            {t('common.cancel')}
          </Button>
          <Button disabled={!selected || submitting} onClick={submit}>
            {t(submitting ? 'addRepo.adding' : 'addRepo.title')}
          </Button>
        </div>
      </div>
    </Modal>
  );
}
