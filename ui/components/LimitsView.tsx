'use client';

import { useEffect, useState } from 'react';
import { RotateCcw } from 'lucide-react';
import { api, type LimitCap, type LimitUsage, type LimitsDoc, type LimitsUpdate } from '@/lib/api';
import { translate, useT, type TKey } from '@/lib/i18n';
import { useLiveFetch } from '@/lib/useLiveFetch';
import { cn, compactNumber, errorMessage } from '@/lib/utils';
import { Badge } from './ui/badge';
import { Button } from './ui/button';
import { CapMeter, DataState, ErrorBanner, Panel } from './ui';

// Display name and the usage counter each cap is checked against. Keys come
// from the API; an unknown key still renders (humanised, no meter).
const CAPS: Record<string, { label: TKey; counter?: keyof (LimitUsage & { tokens_today: number }) }> = {
  max_pending_agent_prs: { label: 'limits.cap.max_pending_agent_prs', counter: 'open_prs' },
  max_agent_prs_per_day: { label: 'limits.cap.max_agent_prs_per_day', counter: 'prs_today' },
  max_agent_prs_per_week: { label: 'limits.cap.max_agent_prs_per_week', counter: 'prs_week' },
  max_reviews_per_day: { label: 'limits.cap.max_reviews_per_day', counter: 'reviews_today' },
  max_reviews_per_week: { label: 'limits.cap.max_reviews_per_week', counter: 'reviews_week' },
  max_tokens_per_day: { label: 'limits.cap.max_tokens_per_day', counter: 'tokens_today' },
};
const capLabel = (key: string) =>
  CAPS[key] ? translate(CAPS[key].label) : key.replace(/^max_/, '').replace(/_/g, ' ');

type Save = (update: LimitsUpdate) => Promise<void>;

// One editable cap. Overrides are accent-bordered and can be reset; a value
// that comes from the policy file shows as the greyed placeholder. Empty
// input + Enter / blur clears the override (back to the file value).
function CapInput({
  cap,
  inheritLabel,
  onCommit,
  disabled,
}: {
  cap: LimitCap;
  inheritLabel?: string;
  onCommit: (value: number | null) => Promise<void>;
  disabled: boolean;
}) {
  const t = useT();
  const current = cap.override === null ? '' : String(cap.override);
  const [draft, setDraft] = useState(current);
  useEffect(() => setDraft(current), [current]);

  const commit = async () => {
    const text = draft.trim();
    if (text === current) return;
    if (text !== '' && !/^\d+$/.test(text)) {
      setDraft(current);
      return;
    }
    await onCommit(text === '' ? null : Number(text));
  };
  const overridden = cap.override !== null;
  const fileText = cap.file === null ? (inheritLabel ?? '—') : String(cap.file);

  return (
    <div className="flex items-center gap-1.5">
      <input
        inputMode="numeric"
        aria-label={t('limits.capInput')}
        className={cn('input h-7 w-20 text-right tabular-nums', overridden && 'border-accent bg-accent-soft/40')}
        placeholder={fileText}
        value={draft}
        disabled={disabled}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={commit}
        onKeyDown={(e) => {
          if (e.key === 'Enter') e.currentTarget.blur();
          if (e.key === 'Escape') {
            setDraft(current);
            e.currentTarget.blur();
          }
        }}
      />
      {overridden ? (
        <Button
          variant="ghost"
          size="icon"
          title={t('limits.resetTitle', { value: fileText })}
          aria-label={t('limits.resetLabel')}
          disabled={disabled}
          onClick={() => onCommit(null)}
        >
          <RotateCcw />
        </Button>
      ) : (
        <span className="w-7" />
      )}
    </div>
  );
}

function Source({ cap }: { cap: LimitCap }) {
  const t = useT();
  return cap.override !== null ? (
    <Badge tone="accent" title={t('limits.fileValue', { value: cap.file ?? t('limits.none') })}>
      {t('limits.override')}
    </Badge>
  ) : (
    <Badge tone="outline">{t('limits.fileDefault')}</Badge>
  );
}

function GlobalCaps({ doc, save, busy }: { doc: LimitsDoc; save: Save; busy: boolean }) {
  const t = useT();
  return (
    <Panel title={t('limits.globalCaps')} meta={t('limits.unlimited')} actions={<span className="text-[11.5px] text-subtle">{t('limits.timezone', { tz: doc.timezone })}</span>}>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[640px] text-left text-[12.5px]">
          <thead>
            <tr>
              <th className="th">{t('limits.col.limit')}</th>
              <th className="th">{t('limits.col.usage')}</th>
              <th className="th">{t('limits.col.cap')}</th>
              <th className="th">{t('limits.col.source')}</th>
            </tr>
          </thead>
          <tbody>
            {doc.keys.map((key) => {
              const cap = doc.global[key];
              if (!cap) return null;
              const counter = CAPS[key]?.counter;
              return (
                <tr key={key} className="hover:bg-surface-2/60">
                  <td className="td font-medium">{capLabel(key)}</td>
                  <td className="td">
                    {counter ? (
                      <CapMeter
                        used={doc.usage.global[counter]}
                        cap={cap.value}
                        format={key === 'max_tokens_per_day' ? compactNumber : undefined}
                      />
                    ) : (
                      <span className="text-subtle">—</span>
                    )}
                  </td>
                  <td className="td">
                    <CapInput cap={cap} disabled={busy} onCommit={(v) => save({ global: { [key]: v } })} />
                  </td>
                  <td className="td">
                    <Source cap={cap} />
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </Panel>
  );
}

function RepoCaps({ doc, save, busy }: { doc: LimitsDoc; save: Save; busy: boolean }) {
  const t = useT();
  // Per-repo caps cover every key except the global-only ones.
  const keys = doc.keys.filter((k) => Object.values(doc.repos).some((r) => k in r));
  const repos = Object.keys(doc.repos).sort();
  return (
    <Panel
      title={t('limits.perRepo')}
      meta={repos.length || undefined}
      actions={<span className="text-[11.5px] text-subtle">{t('limits.perRepoHint')}</span>}
    >
      <DataState loading={false} error={null} empty={repos.length === 0} emptyTitle={t('limits.noRepos')}>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-[12.5px]" style={{ minWidth: 160 + keys.length * 190 }}>
            <thead>
              <tr>
                <th className="th">{t('limits.col.repo')}</th>
                {keys.map((k) => (
                  <th key={k} className="th">
                    {capLabel(k)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {repos.map((repo) => (
                <tr key={repo} className="hover:bg-surface-2/60">
                  <td className="td whitespace-nowrap font-mono text-[12px] font-medium">{repo}</td>
                  {keys.map((key) => {
                    const cap = doc.repos[repo][key];
                    const counter = CAPS[key]?.counter as keyof LimitUsage | undefined;
                    return (
                      <td key={key} className="td">
                        {cap ? (
                          <div className="flex flex-col gap-1.5">
                            <CapInput cap={cap} inheritLabel={t('limits.inheritGlobal')} disabled={busy} onCommit={(v) => save({ repos: { [repo]: { [key]: v } } })} />
                            {counter && <CapMeter used={doc.usage.repos[repo]?.[counter] ?? 0} cap={cap.value} />}
                          </div>
                        ) : (
                          <span className="text-subtle">—</span>
                        )}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </DataState>
    </Panel>
  );
}

// Work caps: how many agent PRs and factory reviews may be produced,
// globally and per repo, against live usage. Edits are runtime overrides.
export function LimitsView() {
  const t = useT();
  // Usage moves with jobs and recorded events as well as with the caps.
  const { data, error, loading, refetch } = useLiveFetch(['limits', 'jobs', 'factory'], api.getLimits, t('limits.loadLimits'));
  const [busy, setBusy] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  const save: Save = async (update) => {
    setBusy(true);
    setSaveError(null);
    try {
      await api.putLimits(update);
    } catch (e) {
      setSaveError(errorMessage(e, t('limits.saveFailed')));
    } finally {
      setBusy(false);
      await refetch();
    }
  };

  return (
    <>
      {saveError && <ErrorBanner message={saveError} onDismiss={() => setSaveError(null)} />}
      <DataState loading={loading && !data} error={data ? null : error} empty={false}>
        {data && (
          <>
            <GlobalCaps doc={data} save={save} busy={busy} />
            <RepoCaps doc={data} save={save} busy={busy} />
          </>
        )}
      </DataState>
    </>
  );
}
