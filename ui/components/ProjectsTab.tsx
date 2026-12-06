'use client';

import { useState } from 'react';
import { Loader2, Plus } from 'lucide-react';
import { api, type Project } from '@/lib/api';
import { useT } from '@/lib/i18n';
import type { Live } from '@/lib/useLiveFetch';
import { errorMessage } from '@/lib/utils';
import { Button } from './ui/button';
import { DataState, ErrorBanner, Modal, Panel, Toolbar } from './ui';

// A new project: key and name; it starts from the default files, which are
// then edited on the Agents page. Mounted per opening, so it starts empty.
// Also opened from the project switcher in the rail.
export function NewProject({ onClose, onCreated }: { onClose: () => void; onCreated: () => Promise<void> }) {
  const t = useT();
  const [key, setKey] = useState('');
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const create = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.createProject(key.trim(), name.trim());
      await onCreated();
      onClose();
    } catch (e) {
      setError(errorMessage(e, t('projects.createFailed')));
      setBusy(false);
    }
  };

  return (
    <Modal open onClose={onClose} title={t('projects.new')} description={t('projects.newHint')}>
      <div className="flex flex-col gap-3">
        {error && <ErrorBanner message={error} onDismiss={() => setError(null)} />}
        <label className="flex flex-col gap-1">
          <span className="label">{t('projects.col.key')}</span>
          <input className="input font-mono" value={key} placeholder="acme" disabled={busy} onChange={(e) => setKey(e.target.value)} />
          <span className="text-[11.5px] text-muted">{t('projects.keyHint')}</span>
        </label>
        <label className="flex flex-col gap-1">
          <span className="label">{t('projects.col.name')}</span>
          <input className="input" value={name} placeholder="Acme" disabled={busy} onChange={(e) => setName(e.target.value)} />
        </label>
        <div className="mt-1 flex justify-end gap-2">
          <Button variant="outline" onClick={onClose} disabled={busy}>
            {t('common.cancel')}
          </Button>
          <Button onClick={create} disabled={busy || !key.trim() || !name.trim()}>
            {busy && <Loader2 className="animate-spin" />}
            {t('projects.create')}
          </Button>
        </div>
      </div>
    </Modal>
  );
}

// Settings › Projects: every project and its active revision.
export function ProjectsTab({ projects }: { projects: Live<Project[]> }) {
  const t = useT();
  const [creating, setCreating] = useState(false);
  const list = projects.data ?? [];
  return (
    <>
      <Toolbar>
        <Button onClick={() => setCreating(true)}>
          <Plus />
          {t('projects.new')}
        </Button>
      </Toolbar>

      <Panel title={t('projects.title')} meta={projects.data ? list.length : undefined}>
        <DataState
          loading={projects.loading && !projects.data}
          error={projects.data ? null : projects.error}
          empty={list.length === 0}
          emptyTitle={t('projects.none')}
        >
          <div className="overflow-x-auto">
            <table className="w-full text-left text-[12.5px]">
              <thead>
                <tr>
                  <th className="th">{t('projects.col.key')}</th>
                  <th className="th">{t('projects.col.name')}</th>
                  <th className="th">{t('projects.col.rev')}</th>
                </tr>
              </thead>
              <tbody>
                {list.map((p) => (
                  <tr key={p.key} className="hover:bg-surface-2/60">
                    <td className="td font-mono text-[12px] font-medium">{p.key}</td>
                    <td className="td">{p.name}</td>
                    <td className="td font-mono text-[12px] tabular-nums text-muted">#{p.rev}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </DataState>
      </Panel>

      {creating && <NewProject onClose={() => setCreating(false)} onCreated={projects.refetch} />}
    </>
  );
}
