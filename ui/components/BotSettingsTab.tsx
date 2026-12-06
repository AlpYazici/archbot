'use client';

import { useEffect, useState } from 'react';
import { api, type BotSetting, type BotSettingValue } from '@/lib/api';
import { useT, type TKey } from '@/lib/i18n';
import { useLiveFetch } from '@/lib/useLiveFetch';
import { errorMessage } from '@/lib/utils';
import { DataState, ErrorBanner, Panel, Toggle } from './ui';

// The bot's switches (GET/PUT /api/factory/settings): each change is a new
// revision of its file — in the harness history, rollback-able.

const LABEL: Record<string, { label: TKey; hint: TKey }> = {
  'pr.draft': { label: 'botSettings.prDraft', hint: 'botSettings.prDraft.hint' },
  'pr.default_reviewers': { label: 'botSettings.reviewers', hint: 'botSettings.reviewers.hint' },
  'slack.merge_reminders_dm': { label: 'botSettings.remindBot', hint: 'botSettings.remindBot.hint' },
  'slack.merge_reminders_authors': { label: 'botSettings.remindAuthors', hint: 'botSettings.remindAuthors.hint' },
  'schedule.reminders_at': { label: 'botSettings.remindAt', hint: 'botSettings.remindAt.hint' },
  'slack.critical_channel': { label: 'botSettings.criticalChannel', hint: 'botSettings.criticalChannel.hint' },
};

// A text value saved on Enter or blur; `list` splits on commas.
function TextSetting({ s, list, onSave }: { s: BotSetting; list?: boolean; onSave: (v: BotSettingValue) => void }) {
  const shown = Array.isArray(s.value) ? s.value.join(', ') : String(s.value ?? '');
  const [draft, setDraft] = useState(shown);
  useEffect(() => setDraft(shown), [shown]);
  const commit = () => {
    if (draft.trim() === shown) return;
    onSave(list ? draft.split(',').map((x) => x.trim()).filter(Boolean) : draft.trim());
  };
  return (
    <input
      className="input h-8 w-56 text-[12.5px]"
      value={draft}
      onChange={(e) => setDraft(e.target.value)}
      onBlur={commit}
      onKeyDown={(e) => e.key === 'Enter' && commit()}
    />
  );
}

export function BotSettingsTab() {
  const t = useT();
  const { data, error, loading, refetch } = useLiveFetch(['factory'], api.getBotSettings, t('botSettings.load'));
  const [saveError, setSaveError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const save = async (s: BotSetting, value: BotSettingValue) => {
    setBusy(true);
    setSaveError(null);
    try {
      await api.putBotSetting(s, value);
      await refetch();
    } catch (e) {
      setSaveError(errorMessage(e, t('botSettings.saveFailed')));
    } finally {
      setBusy(false);
    }
  };

  const control = (s: BotSetting) => {
    const id = `${s.table}.${s.key}`;
    if (s.type === 'bool')
      return <Toggle checked={s.value === true} onChange={(v) => save(s, v)} label={t(LABEL[id]?.label ?? 'botSettings.load')} disabled={busy} />;
    if (id === 'slack.critical_channel')
      return (
        <select className="input h-8 w-56 text-[12.5px]" value={String(s.value)} disabled={busy} onChange={(e) => save(s, e.target.value)}>
          <option value="">{t('botSettings.off')}</option>
          {(data?.channels ?? []).map((c) => (
            <option key={c.id} value={c.id}>
              #{c.name}
            </option>
          ))}
        </select>
      );
    return <TextSetting s={s} list={s.type === 'list'} onSave={(v) => save(s, v)} />;
  };

  return (
    <DataState loading={loading && !data} error={data ? null : error} empty={false}>
      {data && (
        <Panel title={t('botSettings.title')} meta={data.project}>
          <div className="flex flex-col gap-3 p-4">
            <p className="text-[12.5px] text-muted">{t('botSettings.intro')}</p>
            {saveError && <ErrorBanner message={saveError} onDismiss={() => setSaveError(null)} compact />}
            <ul className="divide-y divide-border">
              {data.settings.map((s) => {
                const id = `${s.table}.${s.key}`;
                return (
                  <li key={`${s.file}:${id}`} className="flex items-center justify-between gap-6 py-3">
                    <div>
                      <p className="text-[13px] font-medium">{LABEL[id] ? t(LABEL[id].label) : id}</p>
                      {LABEL[id] && <p className="mt-0.5 text-[11.5px] text-muted">{t(LABEL[id].hint)}</p>}
                    </div>
                    {control(s)}
                  </li>
                );
              })}
            </ul>
          </div>
        </Panel>
      )}
    </DataState>
  );
}
