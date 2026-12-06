'use client';

import { useCallback, useMemo, useState } from 'react';
import { Globe, Hash, type LucideIcon, Plus, Sparkles, Terminal } from 'lucide-react';
import { api, INSTANCE, type AssistantThread, type Job, type Message } from '@/lib/api';
import { tEnum, useT, type TKey } from '@/lib/i18n';
import { useConversation } from '@/lib/useConversation';
import { useLiveFetch } from '@/lib/useLiveFetch';
import { absoluteTime, cn, errorMessage, relativeTime } from '@/lib/utils';
import { Button } from './ui/button';
import { Composer, Conversation, type ActionHandlers } from './Conversation';
import { DataState, EmptyState, ErrorBanner, Panel, Segmented, StatusDot } from './ui';

// The Assistant: questions about the work, the code and the documents,
// answered read-only. It may prepare an action (approve, request changes,
// stop, send a message); nothing happens until a person confirms it. Left the
// threads (from the dashboard, the CLI or Slack), right the open one; the
// open thread lives in the URL.

const ORIGIN_ICON: Record<string, LucideIcon> = { web: Globe, cli: Terminal, slack: Hash };

const EXAMPLES: TKey[] = ['assistant.example1', 'assistant.example2', 'assistant.example3'];

// The `assistant` role is the installation's, whatever project is chosen.
const instanceAgents = () => api.getAgents(INSTANCE);

// The model the next question is answered with, from the runtime's list; none
// shown when the role's model is not one of them (nothing is sent then, the
// role's answers) and no picker when there is nothing to choose between.
function ModelPicker({ models, value, onChange }: { models: string[]; value: string | null; onChange: (m: string) => void }) {
  const t = useT();
  if (models.length < 2) return null;
  return (
    <Segmented<string>
      label={t('assistant.model')}
      options={models.map((m) => ({ value: m, label: tEnum('assistant.model', m) }))}
      value={value ?? ''}
      onChange={(m) => m && onChange(m)}
    />
  );
}

function ThreadList({
  threads,
  open,
  onOpen,
}: {
  threads: AssistantThread[];
  open: string | null;
  onOpen: (id: string | null) => void;
}) {
  const t = useT();
  return (
    <Panel
      title={t('assistant.threads')}
      meta={threads.length || undefined}
      className="h-fit lg:sticky lg:top-[72px]"
      actions={
        <Button size="sm" variant={open ? 'outline' : 'default'} onClick={() => onOpen(null)}>
          <Plus />
          {t('assistant.new')}
        </Button>
      }
    >
      {threads.length === 0 ? (
        <EmptyState title={t('assistant.noThreads')} />
      ) : (
        <ul className="max-h-[calc(100vh-180px)] overflow-y-auto">
          {threads.map((th) => {
            const Icon = ORIGIN_ICON[th.origin] ?? Globe;
            const on = th.id === open;
            return (
              <li key={th.id}>
                <button
                  onClick={() => onOpen(th.id)}
                  aria-current={on ? 'true' : undefined}
                  className={cn(
                    'relative grid w-full grid-cols-[16px_minmax(0,1fr)_auto] items-start gap-2.5 border-b border-border/70 px-3 py-2.5 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/30',
                    on ? 'bg-accent-soft/50' : 'hover:bg-surface-2'
                  )}
                >
                  {on && <span className="absolute inset-y-0 left-0 w-[2px] bg-accent" aria-hidden />}
                  <Icon className="mt-0.5 h-3.5 w-3.5 text-subtle" aria-label={tEnum('assistant.origin', th.origin)} />
                  <span className="min-w-0">
                    <span className="block truncate text-[12.5px] font-medium text-text">{th.title || t('assistant.untitled')}</span>
                    <span className="block text-[11.5px] text-muted" title={absoluteTime(th.updated_at)}>
                      {tEnum('assistant.origin', th.origin)} · {relativeTime(th.updated_at)}
                    </span>
                  </span>
                  {th.running && <StatusDot tone="accent" live title={t('assistant.answering')} className="mt-1.5" />}
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </Panel>
  );
}

// No thread open: what to ask, and the box to ask it. `roleModel`: the
// `assistant` role's, answering when nothing is picked.
function NewQuestion({ models, roleModel, onCreated }: { models: string[]; roleModel: string | null; onCreated: (id: string) => Promise<void> }) {
  const t = useT();
  const [error, setError] = useState<string | null>(null);
  const [model, setModel] = useState<string | null>(null);
  const ask = async (text: string) => onCreated((await api.createAssistantThread(text, model ?? undefined)).id);
  const example = (text: string) => ask(text).catch((e) => setError(errorMessage(e, t('common.requestFailed'))));
  return (
    <div className="flex flex-col gap-4">
      <div className="rounded-lg border border-border bg-surface px-5 py-6">
        <p className="flex items-center gap-2 text-[15px] font-semibold text-text">
          <Sparkles className="h-4 w-4 text-accent" />
          {t('assistant.welcome')}
        </p>
        <p className="mt-1.5 max-w-2xl text-[12.5px] leading-relaxed text-muted">{t('assistant.welcomeHint')}</p>
        <p className="label mt-4">{t('assistant.tryOne')}</p>
        <div className="mt-2 flex flex-col items-start gap-1.5">
          {EXAMPLES.map((k) => (
            <button
              key={k}
              onClick={() => example(t(k))}
              className="rounded-md border border-border-strong px-3 py-1.5 text-left text-[12.5px] text-text hover:border-accent hover:bg-accent-soft/40"
            >
              {t(k)}
            </button>
          ))}
        </div>
        {error && (
          <div className="mt-3">
            <ErrorBanner compact message={error} onDismiss={() => setError(null)} />
          </div>
        )}
      </div>
      <Composer
        label={t('assistant.askLabel')}
        placeholder={t('assistant.placeholder')}
        hint={t('assistant.composerHint')}
        sendLabel={t('assistant.send')}
        controls={<ModelPicker models={models} value={model ?? roleModel} onChange={setModel} />}
        onSend={ask}
      />
    </div>
  );
}

function Thread({
  thread,
  models,
  roleModel,
  jobs,
  onOpenJob,
}: {
  thread: AssistantThread;
  models: string[] | null;
  roleModel: string | null;
  jobs: Job[] | null;
  onOpenJob: (id: string) => void;
}) {
  const t = useT();
  const id = thread.id;
  // The thread's model until another is picked (none kept: the role's); one
  // the runtime no longer offers (a runtime switch) is not sent again.
  const [picked, setPicked] = useState<string | null>(null);
  const kept = thread.model && (models === null || models.includes(thread.model)) ? thread.model : null;
  const model = picked ?? kept;
  const load = useCallback((after: number) => api.getAssistantMessages(id, after), [id]);
  const belongs = useCallback((m: Message) => m.thread_id === id, [id]);
  const { messages, error, loading } = useConversation(id, load, belongs, t('assistant.loadMessages'));

  const handlers: ActionHandlers = useMemo(() => {
    const byId = new Map((jobs ?? []).map((j) => [j.id, j]));
    return {
      confirm: (actionId) => api.confirmAction(actionId),
      dismiss: async (actionId) => {
        await api.dismissAction(actionId);
      },
      jobLabel: (jobId) => {
        const j = byId.get(jobId);
        return (
          <button onClick={() => onOpenJob(jobId)} className="font-mono text-accent hover:underline" title={j?.title}>
            {j ? j.issue_identifier : jobId}
          </button>
        );
      },
    };
  }, [jobs, onOpenJob]);

  return (
    <div className="flex min-h-[60vh] flex-col gap-3">
      <div>
        <p className="text-[15px] font-semibold text-text">{thread.title || t('assistant.untitled')}</p>
        <p className="text-[12px] text-muted" title={absoluteTime(thread.created_at)}>
          {tEnum('assistant.origin', thread.origin)} · {t('assistant.started', { time: relativeTime(thread.created_at) })}
        </p>
      </div>
      <Conversation
        messages={messages}
        loading={loading}
        error={error}
        live={thread.running}
        liveLabel={t('assistant.answering')}
        handlers={handlers}
        emptyTitle={t('assistant.noMessages')}
        className="max-h-[calc(100vh-330px)] min-h-[240px] rounded-lg border border-border bg-surface px-4 py-3"
      />
      <Composer
        label={t('assistant.askLabel')}
        placeholder={t(thread.running ? 'assistant.waitPlaceholder' : 'assistant.followUp')}
        hint={t('assistant.composerHint')}
        sendLabel={t('assistant.send')}
        disabled={thread.running}
        controls={<ModelPicker models={models ?? []} value={model ?? roleModel} onChange={setPicked} />}
        onSend={async (text) => {
          await api.sendAssistantMessage(id, text, model ?? undefined);
        }}
      />
    </div>
  );
}

export function AssistantView({
  thread,
  jobs,
  onThread,
  onOpenJob,
}: {
  thread: string | null;
  jobs: Job[] | null;
  onThread: (id: string | null) => void;
  onOpenJob: (id: string) => void;
}) {
  const t = useT();
  // The list follows `assistant_thread` (running / done) and new threads.
  const { data, error, loading, refetch } = useLiveFetch(['assistant_thread'], api.getAssistantThreads, t('assistant.loadThreads'));
  const threads = data ?? [];
  const open = threads.find((th) => th.id === thread) ?? null;
  // The `assistant` role's model (the installation's agents.toml), shown when a question picks none.
  const agents = useLiveFetch(['factory'], instanceAgents, t('agents.load'));
  const configured = agents.data?.roles.find((r) => r.role === 'assistant')?.model ?? agents.data?.default_model;
  // The models the installation's runtime offers (null until read); read
  // again on a reconnect: a restart may have switched the runtime.
  const status = useLiveFetch([], api.getStatus, t('assistant.loadModels'));
  const models = status.data?.assistant_models ?? null;
  const roleModel = models?.find((m) => m === configured) ?? null;

  return (
    <DataState loading={loading && !data} error={data ? null : error} empty={false}>
      <div className="grid gap-6 lg:grid-cols-[300px_minmax(0,1fr)]">
        <ThreadList threads={threads} open={open?.id ?? null} onOpen={onThread} />
        <div className="min-w-0">
          {status.error && <ErrorBanner compact message={status.error} />}
          {open ? (
            <Thread key={open.id} thread={open} models={models} roleModel={roleModel} jobs={jobs} onOpenJob={onOpenJob} />
          ) : thread && data ? (
            <EmptyState title={t('assistant.notFound')} />
          ) : (
            <NewQuestion
              models={models ?? []}
              roleModel={roleModel}
              onCreated={async (id) => {
                await refetch();
                onThread(id);
              }}
            />
          )}
        </div>
      </div>
    </DataState>
  );
}
