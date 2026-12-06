'use client';

import { BookOpen, Bot, GitBranch, Hash, type LucideIcon, SquareKanban } from 'lucide-react';
import { api, type Account, type AccountState, type AccountWindow, type Project, type Service, type ServiceId } from '@/lib/api';
import { tEnum, useT, type TKey } from '@/lib/i18n';
import { useLiveFetch, type Live } from '@/lib/useLiveFetch';
import { absoluteTime, compactNumber, formatDuration, relativeTime, type Tone } from '@/lib/utils';
import { Badge } from './ui/badge';
import { BotSettingsTab } from './BotSettingsTab';
import { LimitsView } from './LimitsView';
import { ProjectsTab } from './ProjectsTab';
import { ReposTab } from './ReposTab';
import { CapMeter, Callout, DataState, Fact, PageTabs, Panel, StatusLabel } from './ui';

// Settings: the repositories, the projects, the work caps, the agent
// accounts and the outside services the bot talks to. The tab and an open repo page live in
// the URL.

const SETTINGS_TABS = ['repos', 'projects', 'bot', 'limits', 'accounts', 'connections'] as const;
type Tab = (typeof SETTINGS_TABS)[number];

// ---------------- Agent accounts ----------------

const ACCOUNT_TONE: Record<AccountState, Tone> = {
  ok: 'success',
  cooling: 'warning',
  over_threshold: 'danger',
};

// One subscription window: utilization against the switch point, its reset,
// and the bot's own tokens in it.
function WindowMeter({ w }: { w: AccountWindow }) {
  const t = useT();
  const own = <p className="mt-0.5 text-[11.5px] text-muted">{t('usage.ownTokens', { n: compactNumber(w.own_tokens) })}</p>;
  if (w.utilization === null)
    return (
      <div>
        <span className="text-[12px] text-subtle">{t('usage.notObserved')}</span>
        {own}
      </div>
    );
  const pct = (f: number) => `${Math.round(f * 100)}%`;
  return (
    <div>
      <CapMeter used={w.utilization} cap={w.switch_at} format={pct} />
      {w.resets_at && (
        <p className="mt-0.5 text-[11.5px] text-muted" title={absoluteTime(w.resets_at)}>
          {t('usage.resetsIn', { time: formatDuration((new Date(w.resets_at).getTime() - Date.now()) / 1000) })}
        </p>
      )}
      {own}
    </div>
  );
}

function AccountRow({ a }: { a: Account }) {
  const t = useT();
  return (
    <tr className="hover:bg-surface-2/60">
      <td className="td whitespace-nowrap">
        <span className="font-mono text-[12px] font-medium">{a.label}</span>
        {a.active && <span className="ml-2 text-[11.5px] font-medium text-accent">{t('usage.inUse')}</span>}
      </td>
      <td className="td">
        <StatusLabel tone={ACCOUNT_TONE[a.state] ?? 'neutral'} live={a.active && a.state === 'ok'}>
          {tEnum('accountState', a.state)}
        </StatusLabel>
        {a.until && (
          <p className="mt-0.5 text-[11.5px] text-muted" title={absoluteTime(a.until)}>
            {t('usage.until', { time: relativeTime(a.until) })}
          </p>
        )}
        {a.reason && <p className="mt-0.5 max-w-[240px] text-[11.5px] text-muted">{a.reason}</p>}
      </td>
      <td className="td">
        <WindowMeter w={a.five_hour} />
      </td>
      <td className="td">
        <WindowMeter w={a.seven_day} />
      </td>
    </tr>
  );
}

// The agent runtime's account pool: which one is in use, how full each is
// against its switch points, which ones rest.
function AccountsPanel() {
  const t = useT();
  const { data, error, loading } = useLiveFetch(['accounts', 'jobs'], api.getAccounts, t('usage.loadAccounts'));
  const accounts = data?.accounts ?? [];
  return (
    <Panel title={t('usage.accounts')} meta={accounts.length || undefined}>
      {/* The switch points are the claude runtime's: no other reports utilization. */}
      {data?.runtime === 'claude' && (
        <p className="border-b border-border px-4 py-2.5 text-[12px] text-muted">{t('usage.accountsHint')}</p>
      )}
      <DataState loading={loading && !data} error={data ? null : error} empty={accounts.length === 0} emptyTitle={t('usage.noAccounts')}>
        <div className="overflow-x-auto">
          <table className="w-full min-w-[640px] text-left text-[12.5px]">
            <thead>
              <tr>
                <th className="th">{t('usage.col.account')}</th>
                <th className="th">{t('usage.col.state')}</th>
                <th className="th">{t('usage.col.fiveHours')}</th>
                <th className="th">{t('usage.col.sevenDays')}</th>
              </tr>
            </thead>
            <tbody>
              {accounts.map((a) => (
                <AccountRow key={a.label} a={a} />
              ))}
            </tbody>
          </table>
        </div>
      </DataState>
    </Panel>
  );
}

// ---------------- connections ----------------

const SERVICE_ICON: Record<ServiceId, LucideIcon> = {
  jira: SquareKanban,
  confluence: BookOpen,
  github: GitBranch,
  claude: Bot,
  slack: Hash,
};

function state(s: Service): { label: TKey; tone: Tone } {
  if (!s.configured) return { label: 'connections.notSetUp', tone: 'neutral' };
  if (s.connected === true) return { label: 'connections.connected', tone: 'success' };
  if (s.connected === false) return { label: 'connections.problem', tone: 'danger' };
  return { label: 'connections.noContact', tone: 'warning' };
}

const str = (v: unknown): string | null => (typeof v === 'string' && v ? v : null);
const list = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : []);
const when = (v: unknown) => {
  const iso = str(v);
  return iso ? <span title={absoluteTime(iso)}>{relativeTime(iso)}</span> : <span className="text-subtle">—</span>;
};

// What the bot may do with the service, in plain words.
function MayDo({ s, dryRun }: { s: Service; dryRun: boolean }) {
  const t = useT();
  const d = s.details;
  const lines: string[] = [
    t(`connections.may.${s.id}`, { projects: list(d.projects).join(', ') || t('connections.noProjects') }),
  ];
  if (s.id === 'confluence' && d.writes_analysis === true) lines.push(t('connections.may.confluenceWrites'));
  if (dryRun && s.id !== 'claude') lines.push(t(s.id === 'slack' ? 'connections.dryRunSlack' : 'connections.dryRun'));
  return (
    <ul className="flex flex-col gap-1 text-[12.5px] leading-relaxed text-text">
      {lines.map((l) => (
        <li key={l}>{l}</li>
      ))}
    </ul>
  );
}

function Details({ s }: { s: Service }) {
  const t = useT();
  const d = s.details;
  switch (s.id) {
    case 'jira':
      return (
        <>
          <Fact label={t('connections.site')}>{str(d.site) ?? '—'}</Fact>
          <Fact label={t('connections.projects')}>{list(d.projects).join(', ') || '—'}</Fact>
          <Fact label={t('connections.readingSince')}>{when(d.cursor)}</Fact>
          <Fact label={t('connections.botAccount')}>{t(d.bot_account === true ? 'connections.found' : 'connections.notFound')}</Fact>
        </>
      );
    case 'confluence': {
      const spaces = Array.isArray(d.spaces) ? (d.spaces as { key: string; pages: number | null; error: string | null }[]) : [];
      return (
        <>
          <Fact label={t('connections.lastSync')}>{when(d.last_sync)}</Fact>
          <Fact label={t('connections.spaces')} wrap>
            {spaces.length === 0 ? (
              <span className="text-subtle">{t('connections.noSpaces')}</span>
            ) : (
              <ul className="flex flex-col gap-1">
                {spaces.map((sp) => (
                  <li key={sp.key} className="flex flex-wrap items-baseline gap-2">
                    <span className="font-mono text-[12px]">{sp.key}</span>
                    {sp.error ? (
                      <span className="text-[12px] text-danger">{sp.error}</span>
                    ) : (
                      <span className="text-[12px] text-muted">{t('connections.pages', { count: sp.pages ?? 0 })}</span>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </Fact>
        </>
      );
    }
    case 'github':
      return (
        <>
          <Fact label={t('connections.signIn')}>
            {d.auth === 'app' ? t('connections.githubApp', { id: str(d.app_id) ?? '—' }) : t('connections.githubHost')}
          </Fact>
          <Fact label={t('connections.orgs')}>{list(d.orgs).join(', ') || '—'}</Fact>
          <Fact label={t('connections.repos')}>{typeof d.repos === 'number' ? d.repos : '—'}</Fact>
        </>
      );
    case 'claude': {
      const accounts = Array.isArray(d.accounts) ? (d.accounts as { label: string; state: string; active: boolean }[]) : [];
      return (
        <>
          <Fact label={t('connections.accounts')} wrap>
            <span className="flex flex-wrap gap-1.5">
              {accounts.map((a) => (
                <Badge key={a.label} tone={a.state === 'ok' ? (a.active ? 'accent' : 'success') : 'warning'}>
                  {a.label} · {tEnum('accountState', a.state)}
                </Badge>
              ))}
            </span>
          </Fact>
          <Fact label={t('connections.sandbox')}>{t(d.in_container === true ? 'connections.inContainer' : 'connections.onHost')}</Fact>
          <Fact label={t('connections.lastRun')}>{when(d.last_run)}</Fact>
        </>
      );
    }
    case 'slack':
      return (
        <>
          <Fact label={t('connections.channel')}>{str(d.channel) ?? '—'}</Fact>
          <Fact label={t('connections.socket')}>{t(d.socket === true ? 'connections.socketUp' : 'connections.socketDown')}</Fact>
          <Fact label={t('connections.channelsRecorded')}>{typeof d.channels_recorded === 'number' ? d.channels_recorded : '—'}</Fact>
          <Fact label={t('connections.lastEvent')}>{when(d.last_event)}</Fact>
        </>
      );
    default:
      return null;
  }
}

function ServiceCard({ s, dryRun }: { s: Service; dryRun: boolean }) {
  const t = useT();
  const st = state(s);
  const Icon = SERVICE_ICON[s.id] ?? Bot;
  return (
    <Panel
      title={
        <span className="inline-flex items-center gap-2">
          <Icon className="h-4 w-4 text-subtle" />
          {/* The agent service is named by its runtime (Claude, OpenAI-compatible). */}
          {(s.id === 'claude' && str(s.details.runtime)) || tEnum('connections.service', s.id)}
        </span>
      }
      tone={st.tone === 'danger' ? 'danger' : undefined}
      actions={<StatusLabel tone={st.tone}>{t(st.label)}</StatusLabel>}
    >
      <div className="flex flex-col gap-3 p-4">
        <div>
          <p className="label mb-1">{t('connections.mayDo')}</p>
          <MayDo s={s} dryRun={dryRun} />
        </div>
        <dl className="border-t border-border pt-1.5">
          <Fact label={t('connections.lastContact')}>{when(s.last_contact)}</Fact>
          <Details s={s} />
        </dl>
        {s.last_error && (
          <Callout tone="danger">
            <span className="mr-2 font-semibold">{t('connections.lastError')}</span>
            {s.last_error}
            {s.last_error_at && <span className="ml-2 text-[11.5px] opacity-80">· {relativeTime(s.last_error_at)}</span>}
          </Callout>
        )}
      </div>
    </Panel>
  );
}

function ConnectionsPanel() {
  const t = useT();
  const { data, error, loading } = useLiveFetch(['factory', 'accounts', 'repos'], api.getConnections, t('connections.load'));
  return (
    <DataState loading={loading && !data} error={data ? null : error} empty={false}>
      {data && (
        <>
          <p className="text-[12.5px] text-muted">{t('connections.intro')}</p>
          <div className="grid gap-6 xl:grid-cols-2">
            {data.services.map((s) => (
              <ServiceCard key={s.id} s={s} dryRun={data.dry_run} />
            ))}
          </div>
        </>
      )}
    </DataState>
  );
}

// ---------------- the screen ----------------

export function SettingsView({
  section,
  repo,
  projects,
  onContext,
  onError,
  onOpenJob,
}: {
  section: string | null;
  repo: string | null;
  projects: Live<Project[]>;
  onContext: (ctx: { section?: string | null; repo?: string | null }, replace?: boolean) => void;
  onError: (msg: string | null) => void;
  onOpenJob: (id: string) => void;
}) {
  const t = useT();
  const tab: Tab = (SETTINGS_TABS as readonly string[]).includes(section ?? '') ? (section as Tab) : 'repos';
  return (
    <>
      {!(tab === 'repos' && repo) && (
        <PageTabs
          label={t('nav.settings')}
          value={tab}
          onChange={(v) => onContext({ section: v, repo: null })}
          tabs={SETTINGS_TABS.map((v) => ({ value: v, label: t(`settings.tab.${v}`) }))}
        />
      )}
      {tab === 'repos' ? (
        <ReposTab
          openKey={repo}
          projects={projects.data ?? []}
          onOpenRepo={(key) => onContext({ repo: key }, false)}
          onError={onError}
          onOpenJob={onOpenJob}
        />
      ) : tab === 'projects' ? (
        <ProjectsTab projects={projects} />
      ) : tab === 'bot' ? (
        <BotSettingsTab />
      ) : tab === 'limits' ? (
        <LimitsView />
      ) : tab === 'accounts' ? (
        <AccountsPanel />
      ) : (
        <ConnectionsPanel />
      )}
    </>
  );
}
