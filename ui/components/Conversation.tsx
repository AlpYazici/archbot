'use client';

import { useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Brain, Check, ChevronDown, ChevronRight, Loader2, Send, Wrench, X } from 'lucide-react';
import type { AssistantAction, Message, Run } from '@/lib/api';
import { tEnum, useT } from '@/lib/i18n';
import { runPhaseLabel } from '@/lib/pipeline';
import { absoluteTime, clockTime, cn, errorMessage, formatDuration, formatUsd, shortDate, type Tone } from '@/lib/utils';
import { Badge } from './ui/badge';
import { Button } from './ui/button';
import { DataState, ErrorBanner, Markdown, StatusDot, StatusLabel } from './ui';

// The chat timeline shared by the job page's Conversation tab and the
// Assistant: human messages on the right with where they came from, the
// agent's text as markdown, thinking folded away, each tool call one compact
// line (open it for input and result), prepared actions as confirm cards.
// With `runs`, the agent's messages are grouped per run under a small header
// (role · model · time · harness revision) whose details open below it.

type RunItem = { kind: 'run'; key: string; run: Run | null; messages: Message[]; ts: string; first: boolean };
type Single = { key: string; message: Message; ts: string };
type Item = RunItem | (Single & { kind: 'human' }) | (Single & { kind: 'note' });

// Messages in order, cut into runs by their run id; human messages and
// run-less status lines stand on their own. Runs without a message (none
// written, or pruned after the retention) join by time.
function timeline(messages: Message[], runs: Run[] | undefined): Item[] {
  const byRunId = new Map((runs ?? []).filter((r) => r.run_id).map((r) => [r.run_id as string, r]));
  const items: Item[] = [];
  const seen = new Set<string>();
  let cur: RunItem | null = null;
  for (const m of messages) {
    if (m.role === 'human' || (m.role === 'system' && !m.run_id)) {
      const single = { key: `m${m.id}`, message: m, ts: m.ts };
      items.push(m.role === 'human' ? { ...single, kind: 'human' } : { ...single, kind: 'note' });
      cur = null;
      continue;
    }
    const rid = m.run_id ?? '';
    if (cur && (cur.messages[0].run_id ?? '') === rid) {
      cur.messages.push(m);
      continue;
    }
    cur = { kind: 'run', key: `r${m.id}`, run: byRunId.get(rid) ?? null, messages: [m], ts: m.ts, first: !seen.has(rid) };
    seen.add(rid);
    items.push(cur);
  }
  if (runs) {
    for (const r of runs) {
      if (r.run_id && seen.has(r.run_id)) continue;
      items.push({ kind: 'run', key: `run${r.id}`, run: r, messages: [], ts: r.ts, first: true });
    }
  }
  const at = (i: Item) => new Date(i.ts).getTime();
  return items.sort((a, b) => at(a) - at(b));
}

function when(iso: string): string {
  return iso.slice(0, 10) === new Date().toISOString().slice(0, 10) ? clockTime(iso).slice(0, 5) : `${shortDate(iso)} ${clockTime(iso).slice(0, 5)}`;
}

// ---------------- pieces ----------------

function HumanMessage({ m }: { m: Message }) {
  const t = useT();
  const origin = typeof m.data.origin === 'string' ? m.data.origin : null;
  return (
    <li className="flex justify-end">
      <div className="max-w-[85%] rounded-lg border border-accent/15 bg-accent-soft/60 px-3.5 py-2.5">
        <div className="mb-1 flex items-center justify-end gap-2 text-[11.5px] text-muted">
          {m.data.approval === true && <Badge tone="success">{t('conversation.approval')}</Badge>}
          {m.kind === 'ask' && <Badge tone="info">{t('conversation.question')}</Badge>}
          {origin && <Badge tone="outline">{tEnum('conversation.origin', origin)}</Badge>}
          <span title={absoluteTime(m.ts)}>{when(m.ts)}</span>
        </div>
        {m.text ? <Markdown text={m.text} /> : <p className="text-[12.5px] text-muted">{t('conversation.noText')}</p>}
      </div>
    </li>
  );
}

function Note({ m }: { m: Message }) {
  return (
    <li className="text-center text-[11.5px] text-muted" title={absoluteTime(m.ts)}>
      {m.text}
    </li>
  );
}

function Thinking({ m }: { m: Message }) {
  const t = useT();
  const [open, setOpen] = useState(false);
  return (
    <div>
      <button
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="inline-flex items-center gap-1.5 text-[12px] text-subtle hover:text-muted"
      >
        {open ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
        <Brain className="h-3.5 w-3.5" />
        {t('conversation.thinking')}
      </button>
      {open && <p className="mt-1 whitespace-pre-wrap border-l-2 border-border pl-3 text-[12px] italic leading-relaxed text-muted">{m.text}</p>}
    </div>
  );
}

function Truncated({ m }: { m?: Message }) {
  const t = useT();
  return m?.data.truncated ? <p className="mt-1 text-[11px] text-subtle">{t('conversation.truncated')}</p> : null;
}

// One tool call (and its result, when it came back) on one line.
function ToolCall({ use, result, waiting }: { use?: Message; result?: Message; waiting: boolean }) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const name = (typeof use?.data.tool === 'string' && use.data.tool) || t('conversation.tool');
  const target = use ? use.text.replace(new RegExp(`^${name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*`), '') : '';
  const failed = result?.data.is_error === true;
  const input = use?.data.input;
  return (
    <div className="min-w-0">
      <button
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="flex w-full min-w-0 items-center gap-1.5 rounded px-1 py-0.5 text-left font-mono text-[11.5px] hover:bg-surface-2"
      >
        {open ? <ChevronDown className="h-3 w-3 shrink-0 text-subtle" /> : <ChevronRight className="h-3 w-3 shrink-0 text-subtle" />}
        <Wrench className="h-3 w-3 shrink-0 text-subtle" />
        <span className="shrink-0 font-medium text-text">{use ? name : t('conversation.toolResult')}</span>
        <span className="min-w-0 truncate text-muted">{target}</span>
        <span className="ml-auto shrink-0">
          {failed ? (
            <StatusDot tone="danger" title={t('conversation.toolFailed')} />
          ) : result ? (
            <StatusDot tone="success" title={t('conversation.toolDone')} />
          ) : waiting ? (
            <StatusDot tone="accent" live title={t('conversation.toolRunning')} />
          ) : null}
        </span>
      </button>
      {open && (
        <div className="ml-5 mt-1 flex flex-col gap-2">
          {input != null && (
            <div>
              <p className="label mb-0.5">{t('conversation.input')}</p>
              <pre className="max-h-56 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border bg-bg p-2 font-mono text-[11px] text-text">
                {JSON.stringify(input, null, 2)}
              </pre>
            </div>
          )}
          <div>
            <p className="label mb-0.5">{t('conversation.result')}</p>
            {result ? (
              <pre
                className={cn(
                  'max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-md border bg-bg p-2 font-mono text-[11px]',
                  failed ? 'border-danger/30 text-danger' : 'border-border text-text'
                )}
              >
                {result.text || t('conversation.emptyResult')}
              </pre>
            ) : (
              <p className="text-[11.5px] text-subtle">{t(waiting ? 'conversation.toolRunning' : 'conversation.noResult')}</p>
            )}
            <Truncated m={use} />
            <Truncated m={result} />
          </div>
        </div>
      )}
    </div>
  );
}

const ACTION_TONE: Record<string, Tone> = { pending: 'warning', confirmed: 'success', dismissed: 'neutral', failed: 'danger' };

export type ActionHandlers = {
  // `ok` false: the job control refused it (the action is then failed, `result` says why).
  confirm: (actionId: string) => Promise<{ ok: boolean; result?: string | null }>;
  dismiss: (actionId: string) => Promise<void>;
  // The job an action is about, as a short label (issue key and title).
  jobLabel: (jobId: string) => React.ReactNode;
};

// A prepared action: nothing happens until a person confirms it. The stored
// row comes again (same id) once it is decided; until then the click's answer
// shows.
function ActionCard({ m, handlers }: { m: Message; handlers?: ActionHandlers }) {
  const t = useT();
  const a = m.data as unknown as AssistantAction;
  const [local, setLocal] = useState<{ status: string; result?: string | null } | null>(null);
  const [busy, setBusy] = useState<'confirm' | 'dismiss' | null>(null);
  const [error, setError] = useState<string | null>(null);
  // The stored row wins once it moved on; until then the click's answer.
  const status = a.status !== 'pending' || !local ? a.status : local.status;
  const result = a.status !== 'pending' ? a.result : local?.result ?? a.result;

  const act = async (kind: 'confirm' | 'dismiss') => {
    if (!handlers) return;
    setBusy(kind);
    setError(null);
    try {
      if (kind === 'confirm') {
        const r = await handlers.confirm(a.action_id);
        setLocal({ status: r.ok ? 'confirmed' : 'failed', result: r.result });
      } else {
        await handlers.dismiss(a.action_id);
        setLocal({ status: 'dismissed' });
      }
    } catch (e) {
      setError(errorMessage(e, t('common.requestFailed')));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="max-w-[560px] rounded-lg border border-warning/30 bg-surface p-3.5 shadow-sm">
      <div className="flex flex-wrap items-center gap-2">
        <p className="text-[13px] font-semibold text-text">
          {tEnum('conversation.action', a.kind)}{' '}
          {a.job_id && <span className="font-normal">{handlers?.jobLabel(a.job_id) ?? a.job_id}</span>}
        </p>
        <StatusLabel tone={ACTION_TONE[status] ?? 'neutral'} className="ml-auto">
          {tEnum('conversation.actionStatus', status)}
        </StatusLabel>
      </div>
      {a.text && <p className="mt-2 whitespace-pre-wrap border-l-2 border-border pl-3 text-[12.5px] text-muted">{a.text}</p>}
      {result && <p className={cn('mt-2 text-[12px]', status === 'failed' ? 'text-danger' : 'text-muted')}>{result}</p>}
      {status === 'pending' && handlers && (
        <div className="mt-3 flex items-center gap-2">
          <Button size="sm" onClick={() => act('confirm')} disabled={busy !== null}>
            {busy === 'confirm' ? <Loader2 className="animate-spin" /> : <Check />}
            {t('conversation.confirm')}
          </Button>
          <Button size="sm" variant="ghost" onClick={() => act('dismiss')} disabled={busy !== null}>
            {busy === 'dismiss' ? <Loader2 className="animate-spin" /> : <X />}
            {t('conversation.dismiss')}
          </Button>
          <span className="text-[11.5px] text-subtle">{t('conversation.actionHint')}</span>
        </div>
      )}
      {error && (
        <div className="mt-2">
          <ErrorBanner compact message={error} onDismiss={() => setError(null)} />
        </div>
      )}
    </div>
  );
}

function RunHeader({
  item,
  open,
  onToggle,
  live,
  canOpen,
}: {
  item: RunItem;
  open: boolean;
  onToggle: () => void;
  live: boolean;
  canOpen: boolean;
}) {
  const t = useT();
  const r = item.run;
  const first = item.messages[0];
  const role = r?.role ?? (typeof first?.data.agent === 'string' ? first.data.agent : null);
  const phase = r?.phase ?? (typeof first?.data.phase === 'string' ? first.data.phase : null);
  const start = first?.ts ?? r?.ts ?? item.ts;
  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1 border-b border-border pb-1.5 text-[11.5px] text-muted">
      {live ? <StatusDot tone="accent" live /> : r ? <StatusDot tone={r.ok ? 'success' : 'danger'} title={t(r.ok ? 'conversation.runOk' : 'conversation.runFailed')} /> : <StatusDot hollow />}
      <span className="font-medium text-text">{role ? tEnum('agents.role', role) : t('conversation.agent')}</span>
      {phase && <span>· {runPhaseLabel(phase)}</span>}
      {r?.model && <span className="font-mono">· {r.model}</span>}
      <span title={absoluteTime(start)}>· {when(start)}</span>
      {r?.harness_rev != null && <span title={t('conversation.revTitle')}>· {t('conversation.rev', { rev: r.harness_rev })}</span>}
      {r && <span className="tabular-nums">· {formatUsd(r.cost_usd)}</span>}
      {r?.duration_ms ? <span className="tabular-nums">· {formatDuration(r.duration_ms / 1000)}</span> : null}
      {canOpen && (
        <button onClick={onToggle} aria-expanded={open} className="ml-auto inline-flex items-center gap-1 text-muted hover:text-text">
          {open ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
          {t('conversation.runDetails')}
        </button>
      )}
      {r?.error && <p className="basis-full font-mono text-[11px] text-danger">{r.error}</p>}
    </div>
  );
}

function RunBlock({
  item,
  grouped,
  live,
  details,
  handlers,
}: {
  item: RunItem;
  grouped: boolean;
  live: boolean;
  details?: (run: Run) => React.ReactNode;
  handlers?: ActionHandlers;
}) {
  const t = useT();
  const [open, setOpen] = useState(false);
  // Tool results sit with their call.
  const results = new Map<string, Message>();
  for (const m of item.messages) {
    if (m.role === 'tool' && typeof m.data.tool_use_id === 'string') results.set(m.data.tool_use_id, m);
  }
  const calls = new Set(item.messages.filter((m) => m.kind === 'tool_use').map((m) => m.data.tool_use_id));
  return (
    <li className="flex flex-col gap-2">
      {grouped && item.first && (
        <RunHeader item={item} open={open} onToggle={() => setOpen((o) => !o)} live={live} canOpen={!!(item.run && details)} />
      )}
      {open && item.run && details?.(item.run)}
      {item.messages.length === 0 && grouped && item.first && <p className="text-[12px] text-subtle">{t('conversation.noMessages')}</p>}
      {item.messages.map((m) => {
        if (m.role === 'tool') {
          if (calls.has(m.data.tool_use_id)) return null;
          return <ToolCall key={m.id} result={m} waiting={false} />;
        }
        if (m.kind === 'tool_use') {
          const id = typeof m.data.tool_use_id === 'string' ? m.data.tool_use_id : '';
          return <ToolCall key={m.id} use={m} result={results.get(id)} waiting={live} />;
        }
        if (m.kind === 'thinking') return <Thinking key={m.id} m={m} />;
        if (m.kind === 'action') return <ActionCard key={m.id} m={m} handlers={handlers} />;
        if (m.role === 'system') return <p key={m.id} className="text-[11.5px] text-muted">{m.text}</p>;
        return (
          <div key={m.id} className="max-w-[92%]">
            <Markdown text={m.text} />
            <Truncated m={m} />
          </div>
        );
      })}
    </li>
  );
}

// ---------------- the timeline ----------------

export function Conversation({
  messages,
  loading,
  error,
  runs,
  details,
  live = false,
  liveLabel,
  handlers,
  emptyTitle,
  emptyHint,
  className,
}: {
  messages: Message[];
  loading: boolean;
  error: string | null;
  // Group the agent's messages per run (job conversations).
  runs?: Run[] | null;
  details?: (run: Run) => React.ReactNode;
  // An agent is working right now: the last run is live, a line says so.
  live?: boolean;
  liveLabel?: string;
  handlers?: ActionHandlers;
  emptyTitle?: string;
  emptyHint?: React.ReactNode;
  className?: string;
}) {
  const t = useT();
  const grouped = runs !== undefined;
  const items = useMemo(() => timeline(messages, grouped ? runs ?? [] : undefined), [messages, runs, grouped]);
  const box = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);

  // Stay at the newest message while the reader is there.
  useLayoutEffect(() => {
    const el = box.current;
    if (el && pinned.current) el.scrollTop = el.scrollHeight;
  }, [items, live]);

  const lastRun = [...items].reverse().find((i) => i.kind === 'run') as RunItem | undefined;
  const lastIsRun = items.length > 0 && items[items.length - 1].kind === 'run';
  return (
    <div
      ref={box}
      onScroll={(e) => {
        const el = e.currentTarget;
        pinned.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
      }}
      className={cn('overflow-y-auto', className)}
    >
      <DataState loading={loading && items.length === 0} error={items.length ? null : error} empty={items.length === 0 && !live} emptyTitle={emptyTitle} emptyHint={emptyHint}>
        <ol className="flex flex-col gap-4 py-1 pr-1">
          {items.map((it) =>
            it.kind === 'human' ? (
              <HumanMessage key={it.key} m={it.message} />
            ) : it.kind === 'note' ? (
              <Note key={it.key} m={it.message} />
            ) : (
              <RunBlock
                key={it.key}
                item={it}
                grouped={grouped}
                live={live && lastIsRun && it === lastRun && !it.run}
                details={details}
                handlers={handlers}
              />
            )
          )}
          {live && (
            <li className="flex items-center gap-2 text-[12px] font-medium text-accent">
              <StatusDot tone="accent" live />
              {liveLabel ?? t('conversation.working')}
            </li>
          )}
        </ol>
      </DataState>
    </div>
  );
}

// ---------------- composer ----------------

// The box under a conversation: Enter with Cmd / Ctrl sends; a refusal (the
// server's reason) shows inline. `controls` sit next to the send button.
export function Composer({
  label,
  placeholder,
  hint,
  sendLabel,
  disabled = false,
  controls,
  onSend,
}: {
  label: string;
  placeholder: string;
  hint?: React.ReactNode;
  sendLabel: string;
  disabled?: boolean;
  controls?: React.ReactNode;
  onSend: (text: string) => Promise<void>;
}) {
  const t = useT();
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const value = text.trim();

  const send = async () => {
    if (!value || busy || disabled) return;
    setBusy(true);
    setError(null);
    try {
      await onSend(value);
      setText('');
    } catch (e) {
      setError(errorMessage(e, t('common.requestFailed')));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="flex flex-col gap-2 rounded-lg border border-border bg-surface p-3">
      <label className="sr-only" htmlFor="composer">
        {label}
      </label>
      <textarea
        id="composer"
        className="input min-h-[60px] resize-y"
        placeholder={placeholder}
        value={text}
        disabled={busy || disabled}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
            e.preventDefault();
            send();
          }
        }}
      />
      <div className="flex flex-wrap items-center gap-2">
        {hint && <p className="mr-auto min-w-[200px] flex-1 text-[11.5px] text-muted">{hint}</p>}
        {controls}
        <Button size="sm" className="ml-auto" onClick={send} disabled={!value || busy || disabled} title={t('conversation.sendHint')}>
          {busy ? <Loader2 className="animate-spin" /> : <Send />}
          {sendLabel}
        </Button>
      </div>
      {error && <ErrorBanner compact message={error} onDismiss={() => setError(null)} />}
    </div>
  );
}
