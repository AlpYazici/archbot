'use client';

import { useCallback, useState } from 'react';
import { Check, Loader2, Pencil, RotateCcw, X } from 'lucide-react';
import { api, apiProject, type AgentRole, type AgentsDoc, type FactoryLearning, type Harness, type HarnessKind, type LearningReplay } from '@/lib/api';
import { harnessDiff } from '@/lib/diff';
import { tEnum, useT, type TKey } from '@/lib/i18n';
import { useLiveFetch } from '@/lib/useLiveFetch';
import { useOnce } from '@/lib/useOnce';
import { absoluteTime, cn, errorMessage, formatBytes, relativeTime, type Tone } from '@/lib/utils';
import { Badge } from './ui/badge';
import { Button } from './ui/button';
import { DiffView } from './DiffView';
import {
  Callout,
  ConfirmDialog,
  DataState,
  DocViewer,
  EmptyState,
  ErrorBanner,
  Fact,
  PageTabs,
  Panel,
} from './ui';

// Agents: who the agents are and what each one is told. One card per role
// (from the active revision's agents.toml and fixed facts in the backend),
// then the files themselves — view and edit every one (config files too),
// their history (diff, roll back) and the rule suggestions waiting for a
// person. A project shows its own roles and files; "All projects" the
// installation's (the Assistant and Slack roles, instance.toml).

const AGENT_TABS = ['files', 'history', 'rules'] as const;
type Tab = (typeof AGENT_TABS)[number];

// A proposed learning whose rule is drafted waits for a person.
export const ruleReady = (l: FactoryLearning) => l.status === 'proposed' && !!l.rule_text;

const ruleName = (path: string) => path.replace(/^harness\//, '').replace(/^rules\//, '').replace(/\.md$/, '');

// ---------------- role cards ----------------

// A known enum label, or the backend's own words when there is none.
function label(prefix: string, value: string, fallback: string): string {
  const s = tEnum(prefix, value);
  return s === value ? fallback : s;
}

function Names({
  names,
  all,
  kind,
  onOpen,
}: {
  names: string[];
  all: boolean;
  kind: 'rules' | 'skills';
  onOpen: (path: string) => void;
}) {
  const t = useT();
  if (all) return <span className="text-muted">{t(kind === 'rules' ? 'agents.allRules' : 'agents.allSkills')}</span>;
  if (names.length === 0) return <span className="text-subtle">{t('agents.none')}</span>;
  return (
    <span className="flex flex-wrap gap-x-2 gap-y-0.5">
      {names.map((n) => (
        <button
          key={n}
          onClick={() => onOpen(kind === 'rules' ? `harness/rules/${n}.md` : `harness/skills/${n}/SKILL.md`)}
          className="font-mono text-[12px] text-accent hover:underline"
        >
          {n}
        </button>
      ))}
    </span>
  );
}

function RoleCard({ r, defaultModel, onOpen }: { r: AgentRole; defaultModel: string | null; onOpen: (path: string) => void }) {
  const t = useT();
  return (
    <Panel
      title={tEnum('agents.role', r.role)}
      actions={!r.configured && <Badge tone="outline">{t('agents.defaults')}</Badge>}
    >
      <div className="flex flex-col gap-3 p-4">
        <p className="text-[12.5px] leading-relaxed text-text">{label('agents.does', r.role, r.summary)}</p>
        <dl className="border-t border-border pt-1">
          <Fact label={t('agents.model')} wrap>
            <span className="font-mono text-[12px]">{r.model ?? defaultModel ?? t('agents.runtimeDefault')}</span>
            {r.escalate_model && <span className="text-muted"> · {t('agents.escalates', { model: r.escalate_model })}</span>}
            {r.effort && <span className="text-muted"> · {t('agents.effort', { effort: r.effort })}</span>}
          </Fact>
          <Fact label={t('agents.memory')} wrap>
            {label('agents.memory', r.memory, r.memory)}
          </Fact>
          <Fact label={t('agents.permissions')} wrap>
            <span className={r.access === 'write' ? 'text-warning' : undefined}>{tEnum('agents.access', r.access)}</span>
          </Fact>
          <Fact label={t('agents.sees')} wrap>
            <span className="flex flex-wrap gap-1">
              {r.sees
                .filter((s) => s !== 'rules' && s !== 'skills')
                .map((s) => (
                  <Badge key={s} tone="neutral" title={label('agents.seesHint', s, '')}>
                    {tEnum('agents.sees', s)}
                  </Badge>
                ))}
            </span>
          </Fact>
          {r.rules !== null && (
            <Fact label={t('agents.rules')} wrap>
              <Names names={r.rules} all={r.all_rules} kind="rules" onOpen={onOpen} />
            </Fact>
          )}
          {r.skills !== null && (
            <Fact label={t('agents.skills')} wrap>
              <Names names={r.skills} all={r.all_skills} kind="skills" onOpen={onOpen} />
            </Fact>
          )}
          {r.inputs.length > 0 && (
            <Fact label={t('agents.inputs')} wrap>
              <ul className="flex flex-col gap-1">
                {r.inputs.map((inp) => (
                  <li key={inp.kind} title={label('harness.sourceHint', inp.kind, '')}>
                    <span className="text-text">{tEnum('harness.source', inp.kind)}</span>
                    {inp.access === 'write' && <Badge tone="warning" className="ml-1.5">{t('agents.writes')}</Badge>}
                    {inp.location.length > 0 && (
                      <span className="block text-[11.5px] text-muted">
                        {inp.location.map((l) => `${tEnum('harness.loc', l.key)} ${l.value}`).join(' · ')}
                      </span>
                    )}
                  </li>
                ))}
              </ul>
            </Fact>
          )}
        </dl>
      </div>
    </Panel>
  );
}

function RoleCards({ doc, onOpen }: { doc: AgentsDoc; onOpen: (path: string) => void }) {
  const t = useT();
  // Roles that work on a task in its repository, then the helpers around them.
  const groups: [TKey, AgentRole[]][] = [
    ['agents.group.task', doc.roles.filter((r) => r.rules !== null)],
    ['agents.group.helpers', doc.roles.filter((r) => r.rules === null)],
  ];
  return (
    <>
      {groups.map(
        ([title, roles]) =>
          roles.length > 0 && (
            <section key={title} className="flex flex-col gap-3">
              <h3 className="text-[12.5px] font-semibold text-text">{t(title)}</h3>
              <div className="grid gap-6 md:grid-cols-2 2xl:grid-cols-3">
                {roles.map((r) => (
                  <RoleCard key={r.role} r={r} defaultModel={doc.default_model} onOpen={onOpen} />
                ))}
              </div>
            </section>
          )
      )}
    </>
  );
}

// ---------------- harness files ----------------

const GROUPS: { kind: HarnessKind; label: TKey; hint: TKey }[] = [
  { kind: 'guidance', label: 'harness.group.guidance', hint: 'harness.group.guidance.hint' },
  { kind: 'rule', label: 'harness.group.rule', hint: 'harness.group.rule.hint' },
  { kind: 'skill', label: 'harness.group.skill', hint: 'harness.group.skill.hint' },
  { kind: 'config', label: 'harness.group.config', hint: 'harness.group.config.hint' },
];

function FileList({ harness, selected, onSelect }: { harness: Harness; selected: string | null; onSelect: (p: string) => void }) {
  const t = useT();
  return (
    <nav aria-label={t('harness.files')}>
      {GROUPS.map((g) => {
        const files = harness.files.filter((f) => f.kind === g.kind);
        return (
          <div key={g.kind} className="border-b border-border last:border-0">
            <div className="flex items-baseline justify-between bg-surface-2 px-3 py-1.5" title={t(g.hint)}>
              <span className="label">{t(g.label)}</span>
              <span className="font-mono text-[11.5px] tabular-nums text-subtle">{files.length}</span>
            </div>
            {files.length === 0 ? (
              <p className="px-3 py-2 text-[12px] text-subtle">{t('harness.noneFiles')}</p>
            ) : (
              <ul>
                {files.map((f) => {
                  const on = selected === f.path;
                  return (
                    <li key={f.path}>
                      <button
                        onClick={() => onSelect(f.path)}
                        aria-current={on ? 'true' : undefined}
                        className={cn(
                          'relative flex w-full items-center gap-2 border-t border-border/60 px-3 py-1.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/30',
                          on ? 'bg-accent-soft/50 text-text' : 'text-muted hover:bg-surface-2 hover:text-text'
                        )}
                        title={f.path}
                      >
                        {on && <span className="absolute inset-y-0 left-0 w-[2px] bg-accent" aria-hidden />}
                        <span className="min-w-0 flex-1 truncate font-mono text-[11.5px]">{f.path.replace(/^harness\//, '')}</span>
                        <span className="shrink-0 font-mono text-[11px] tabular-nums text-subtle">{formatBytes(f.size)}</span>
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        );
      })}
    </nav>
  );
}

// Edit a harness file: the whole text and why — saved as a new revision,
// checked as a whole (a broken harness is refused with the reason).
function FileEditor({ path, initial, baseRev, onDone }: { path: string; initial: string; baseRev: number; onDone: (rev: number | null) => void }) {
  const t = useT();
  const [text, setText] = useState(initial);
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      const r = await api.putHarnessFile(path, text, reason.trim(), baseRev);
      onDone(r.changed ? r.rev : null);
    } catch (e) {
      setError(errorMessage(e, t('common.requestFailed')));
      setBusy(false);
    }
  };
  return (
    <Panel title={<span className="font-mono text-[12px]">{path}</span>} meta={t('harness.editing')}>
      <div className="flex flex-col gap-3 p-3">
        <label className="sr-only" htmlFor="harness-edit">
          {path}
        </label>
        <textarea
          id="harness-edit"
          className="input h-[56vh] resize-y font-mono text-[11.5px] leading-[1.6]"
          value={text}
          spellCheck={false}
          disabled={busy}
          onChange={(e) => setText(e.target.value)}
        />
        <label className="flex flex-col gap-1">
          <span className="label">{t('harness.reason')}</span>
          <input
            className="input"
            placeholder={t('harness.reasonPlaceholder')}
            value={reason}
            disabled={busy}
            onChange={(e) => setReason(e.target.value)}
          />
        </label>
        {error && <ErrorBanner compact message={error} onDismiss={() => setError(null)} />}
        <div className="flex items-center justify-end gap-2">
          <p className="mr-auto text-[11.5px] text-muted">{t('harness.saveHint')}</p>
          <Button variant="outline" size="sm" onClick={() => onDone(null)} disabled={busy}>
            <X />
            {t('common.cancel')}
          </Button>
          <Button size="sm" onClick={save} disabled={busy || !reason.trim() || text === initial}>
            {busy ? <Loader2 className="animate-spin" /> : <Check />}
            {t('harness.save')}
          </Button>
        </div>
      </div>
    </Panel>
  );
}

function FileView({ path, rev }: { path: string; rev: number }) {
  const t = useT();
  const { data, error } = useOnce(`${path}@${rev}`, () => api.getHarnessFile(path), t('harness.loadFile'));
  const [editing, setEditing] = useState(false);
  const [saved, setSaved] = useState<number | null>(null);
  if (editing && data)
    return (
      <FileEditor
        path={path}
        initial={data.content}
        baseRev={data.rev}
        onDone={(r) => {
          setEditing(false);
          setSaved(r);
        }}
      />
    );
  return (
    <div className="flex flex-col gap-3">
      {saved != null && <Callout tone="success">{t('harness.saved', { rev: saved })}</Callout>}
      <DocViewer
        name={path}
        content={data?.content ?? null}
        error={error}
        actions={
          data && (
            <Button variant="outline" size="sm" onClick={() => setEditing(true)}>
              <Pencil />
              {t('harness.edit')}
            </Button>
          )
        }
      />
    </div>
  );
}

function HarnessFiles({ selected, onSelect }: { selected: string | null; onSelect: (p: string) => void }) {
  const t = useT();
  const { data, error, loading } = useLiveFetch(['factory'], api.getHarness, t('harness.load'));
  const current = selected ?? data?.files[0]?.path ?? null;
  return (
    <DataState loading={loading && !data} error={data ? null : error} empty={!!data && data.files.length === 0} emptyTitle={t('harness.noFiles')}>
      {data && (
        <div className="grid gap-6 md:grid-cols-[300px_minmax(0,1fr)]">
          <Panel
            title={t('harness.profileFiles')}
            meta={t('harness.rev', { rev: data.rev })}
            className="h-fit md:sticky md:top-[72px] md:max-h-[calc(100vh-96px)] md:overflow-y-auto"
          >
            <FileList harness={data} selected={current} onSelect={onSelect} />
          </Panel>
          {current ? <FileView key={current} path={current} rev={data.rev} /> : <EmptyState title={t('harness.selectFile')} />}
        </div>
      )}
    </DataState>
  );
}

// ---------------- history ----------------

// Revision numbers run across every file set: a revision's predecessor is the
// next older one in its own history, not `rev - 1`.
function RevisionDiff({ from, rev }: { from: number; rev: number }) {
  const t = useT();
  const { data, error } = useOnce(`${from}:${rev}`, () => api.getHarnessDiff(from, rev), t('history.loadDiff'));
  return (
    <DataState loading={!data && !error} error={error} empty={false}>
      {data && <DiffView diff={harnessDiff(data)} />}
    </DataState>
  );
}

function History() {
  const t = useT();
  const { data, error, loading } = useLiveFetch(['factory'], api.getHarnessHistory, t('history.load'));
  const [picked, setPicked] = useState<number | null>(null);
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const list = data ?? [];
  const active = list[0]?.rev ?? null;
  const current = list.find((r) => r.rev === picked) ?? list[0] ?? null;
  const previous = current ? list[list.indexOf(current) + 1] : undefined;

  const rollback = async () => {
    if (!current) return;
    setBusy(true);
    setFailed(null);
    try {
      const r = await api.rollbackHarness(current.rev);
      setNotice(t(r.changed ? 'history.rolledBack' : 'history.nothingToRoll', { rev: current.rev, now: r.rev }));
      setConfirm(false);
      setPicked(null);
    } catch (e) {
      setFailed(errorMessage(e, t('common.requestFailed')));
    } finally {
      setBusy(false);
    }
  };

  return (
    <DataState loading={loading && !data} error={data ? null : error} empty={list.length === 0} emptyTitle={t('history.none')}>
      <div className="grid gap-6 xl:grid-cols-12">
        <Panel className="h-fit xl:col-span-4" title={t('history.revisions')} meta={list.length}>
          <ul className="max-h-[70vh] overflow-y-auto">
            {list.map((r) => {
              const on = current?.rev === r.rev;
              return (
                <li key={r.rev}>
                  <button
                    onClick={() => setPicked(r.rev)}
                    aria-current={on ? 'true' : undefined}
                    className={cn(
                      'relative grid w-full grid-cols-[48px_minmax(0,1fr)] gap-2 border-b border-border/70 px-3 py-2.5 text-left',
                      on ? 'bg-accent-soft/50' : 'hover:bg-surface-2'
                    )}
                  >
                    {on && <span className="absolute inset-y-0 left-0 w-[2px] bg-accent" aria-hidden />}
                    <span className="font-mono text-[12px] tabular-nums text-text">#{r.rev}</span>
                    <span className="min-w-0">
                      <span className="block truncate text-[12.5px] text-text">{r.reason}</span>
                      <span className="block text-[11.5px] text-muted" title={absoluteTime(r.ts)}>
                        {r.author} · {relativeTime(r.ts)}
                        {r.rev === active && <span className="ml-1.5 font-medium text-accent">· {t('history.active')}</span>}
                      </span>
                    </span>
                  </button>
                </li>
              );
            })}
          </ul>
        </Panel>
        <div className="flex min-w-0 flex-col gap-4 xl:col-span-8">
          {notice && <Callout tone="success">{notice}</Callout>}
          {failed && <ErrorBanner message={failed} onDismiss={() => setFailed(null)} />}
          {current && (
            <>
              <div className="flex flex-wrap items-start gap-3">
                <div className="min-w-0">
                  <p className="text-[15px] font-semibold text-text">
                    {t('history.revision', { rev: current.rev })} <span className="font-normal text-muted">· {current.reason}</span>
                  </p>
                  <p className="text-[12px] text-muted" title={absoluteTime(current.ts)}>
                    {t('history.by', { author: current.author, time: relativeTime(current.ts) })}
                  </p>
                </div>
                <Button variant="outline" size="sm" className="ml-auto" onClick={() => setConfirm(true)} disabled={current.rev === active}>
                  <RotateCcw />
                  {t('history.rollback')}
                </Button>
              </div>
              {previous ? (
                <RevisionDiff key={current.rev} from={previous.rev} rev={current.rev} />
              ) : (
                <EmptyState title={t('history.first')} hint={t('history.firstHint')} />
              )}
            </>
          )}
        </div>
      </div>
      <ConfirmDialog
        open={confirm}
        onClose={() => setConfirm(false)}
        title={t('history.confirmTitle', { rev: current?.rev ?? 0 })}
        description={t('history.confirmText', { rev: current?.rev ?? 0 })}
        confirmLabel={t('history.rollback')}
        onConfirm={rollback}
        busy={busy}
      />
    </DataState>
  );
}

// ---------------- rule suggestions ----------------

// A learning's last regression replay (null before one).
export function learningReplay(l: FactoryLearning): LearningReplay | null {
  try {
    return l.replay ? (JSON.parse(l.replay) as LearningReplay) : null;
  } catch {
    return null;
  }
}

const REPLAY_TONE: Record<LearningReplay['state'], Tone> = {
  running: 'info',
  passed: 'success',
  refused: 'warning',
  forced: 'neutral',
  failed: 'danger',
};

// The replay's state as a badge, its reason on hover (Reports › Learnings).
export function ReplayBadge({ l }: { l: FactoryLearning }) {
  const r = learningReplay(l);
  if (!r) return null;
  return (
    <Badge tone={REPLAY_TONE[r.state]} title={r.why}>
      {tEnum('learnings.replay', r.state)}
    </Badge>
  );
}

function RuleCard({ l, roles }: { l: FactoryLearning; roles: AgentRole[] }) {
  const t = useT();
  const [path, setPath] = useState(l.rule_path ?? '');
  const [text, setText] = useState(l.rule_text ?? '');
  const [chosen, setChosen] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);
  // The learning's replay field when this card started one: until it
  // changes, the replay counts as running.
  const [startedFrom, setStartedFrom] = useState<string | null | undefined>(undefined);
  const [confirmForce, setConfirmForce] = useState(false);
  const plan = useLiveFetch(['factory'], useCallback(() => api.getLearningReplay(l.id), [l.id]), t('common.requestFailed'));
  const replay = learningReplay(l);
  const running = replay?.state === 'running' || (startedFrom !== undefined && l.replay === startedFrom);
  const name = ruleName(path);
  const ruleOk = !!text.trim() && /^(harness\/)?rules\/[^/]+\.md$/.test(path.trim());
  // In-repo roles only: the others never get rules.
  const inRepo = roles.filter((r) => r.rules !== null);

  // Replay first (in the background; the learning carries the result), or
  // `force`: apply at once without it.
  const apply = async (force: boolean) => {
    setBusy(true);
    setError(null);
    try {
      const r = await api.applyLearning(l.id, { rule_path: path.trim(), rule_text: text.trim(), roles: chosen, force });
      if (r.replaying) setStartedFrom(l.replay);
      else
        setDone(
          t('rules.applied', {
            rev: r.rev ?? 0,
            roles: r.seen_by.map((x) => tEnum('agents.role', x)).join(', ') || t('agents.none'),
          })
        );
    } catch (e) {
      setError(errorMessage(e, t('common.requestFailed')));
    } finally {
      setBusy(false);
      setConfirmForce(false);
    }
  };

  if (done) return <Callout tone="success">{done}</Callout>;
  return (
    <Panel title={l.summary} meta={<span className="font-mono">{l.finding_class}</span>}>
      <div className="flex flex-col gap-3 p-4">
        <label className="flex flex-col gap-1">
          <span className="label">{t('rules.file')}</span>
          <input className="input font-mono text-[12px]" value={path} disabled={busy} onChange={(e) => setPath(e.target.value)} />
        </label>
        <label className="flex flex-col gap-1">
          <span className="label">{t('rules.text')}</span>
          <textarea className="input min-h-[96px] resize-y" value={text} disabled={busy} onChange={(e) => setText(e.target.value)} />
        </label>
        <fieldset className="flex flex-col gap-1.5">
          <legend className="label mb-1">{t('rules.who')}</legend>
          {inRepo.map((r) => {
            const always = r.all_rules;
            const already = !always && (r.rules ?? []).includes(name);
            const checked = always || already || chosen.includes(r.role);
            return (
              <label key={r.role} className={cn('flex items-center gap-2 text-[12.5px]', (always || already) && 'text-muted')}>
                <input
                  type="checkbox"
                  className="h-3.5 w-3.5 accent-[rgb(var(--accent))]"
                  checked={checked}
                  disabled={busy || always || already}
                  onChange={(e) => setChosen((c) => (e.target.checked ? [...c, r.role] : c.filter((x) => x !== r.role)))}
                />
                {tEnum('agents.role', r.role)}
                {always && <span className="text-[11.5px] text-subtle">· {t('rules.seesAll')}</span>}
                {already && <span className="text-[11.5px] text-subtle">· {t('rules.already')}</span>}
              </label>
            );
          })}
        </fieldset>
        {running ? (
          <Callout tone="info">{t('rules.replaying')}</Callout>
        ) : (
          replay &&
          (replay.state === 'refused' || replay.state === 'failed') && (
            <Callout tone="warning">{t('rules.refused', { why: replay.why ?? '' })}</Callout>
          )
        )}
        {plan.data && (
          <p className="text-[11.5px] text-muted">
            {plan.data.class_jobs
              ? t('rules.plan', {
                  jobs: plan.data.class_jobs,
                  others: plan.data.other_jobs,
                  min: plan.data.runs_min,
                  max: plan.data.runs_max,
                })
              : t('rules.planNone')}
          </p>
        )}
        {error && <ErrorBanner compact message={error} onDismiss={() => setError(null)} />}
        <div className="flex flex-wrap items-center justify-end gap-2 border-t border-border pt-3">
          <p className="mr-auto text-[11.5px] text-muted">{t('rules.applyHint')}</p>
          <Button size="sm" variant="outline" onClick={() => setConfirmForce(true)} disabled={busy || running || !ruleOk}>
            {t('rules.force')}
          </Button>
          <Button size="sm" onClick={() => apply(false)} disabled={busy || running || !ruleOk || !plan.data?.class_jobs}>
            {busy ? <Loader2 className="animate-spin" /> : <Check />}
            {t('rules.replayApply')}
          </Button>
        </div>
      </div>
      <ConfirmDialog
        open={confirmForce}
        onClose={() => setConfirmForce(false)}
        title={t('rules.forceTitle')}
        description={t('rules.forceText')}
        confirmLabel={t('rules.force')}
        onConfirm={() => apply(true)}
        busy={busy}
      />
    </Panel>
  );
}

function RuleSuggestions({ roles }: { roles: AgentRole[] }) {
  const t = useT();
  const { data, error, loading } = useLiveFetch(['factory'], api.getFactoryLearnings, t('monitor.loadLearnings'));
  const list = (data ?? []).filter(ruleReady);
  return (
    <>
      <p className="text-[12.5px] text-muted">{t('rules.intro')}</p>
      <DataState loading={loading && !data} error={data ? null : error} empty={list.length === 0} emptyTitle={t('rules.none')} emptyHint={t('rules.noneHint')}>
        <div className="grid gap-6 xl:grid-cols-2">
          {list.map((l) => (
            <RuleCard key={l.id} l={l} roles={roles} />
          ))}
        </div>
      </DataState>
    </>
  );
}

// ---------------- the screen ----------------

export function AgentsView({ section, onSection }: { section: string | null; onSection: (s: string) => void }) {
  const t = useT();
  const tab: Tab = (AGENT_TABS as readonly string[]).includes(section ?? '') ? (section as Tab) : 'files';
  const agents = useLiveFetch(['factory'], api.getAgents, t('agents.load'));
  const learnings = useLiveFetch(['factory'], api.getFactoryLearnings, t('monitor.loadLearnings'));
  const [file, setFile] = useState<string | null>(null);
  const ready = (learnings.data ?? []).filter(ruleReady).length;
  const openFile = useCallback(
    (path: string) => {
      setFile(path);
      onSection('files');
    },
    [onSection]
  );

  return (
    <>
      <p className="text-[12.5px] text-muted">{t(apiProject() ? 'agents.intro' : 'agents.introInstance')}</p>
      <DataState loading={agents.loading && !agents.data} error={agents.data ? null : agents.error} empty={false}>
        {agents.data && <RoleCards doc={agents.data} onOpen={openFile} />}
      </DataState>

      <section className="flex flex-col gap-4">
        <h3 className="text-[12.5px] font-semibold text-text">{t('agents.harness')}</h3>
        <PageTabs
          label={t('agents.harness')}
          value={tab}
          onChange={onSection}
          tabs={AGENT_TABS.map((v) => ({
            value: v,
            label: t(`agents.tab.${v}`),
            badge: v === 'rules' && ready > 0 ? <span className="tabular-nums text-subtle">{ready}</span> : undefined,
          }))}
        />
        {tab === 'files' ? (
          <HarnessFiles selected={file} onSelect={setFile} />
        ) : tab === 'history' ? (
          <History />
        ) : apiProject() ? (
          <RuleSuggestions roles={agents.data?.roles ?? []} />
        ) : (
          // A rule goes into a project's files, for that project's roles.
          <EmptyState title={t('rules.pickProject')} hint={t('rules.pickProjectHint')} />
        )}
      </section>
    </>
  );
}
