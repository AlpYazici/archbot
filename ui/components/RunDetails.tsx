'use client';

import { useState } from 'react';
import { api, type ContextManifest, type Job, type RunDetail } from '@/lib/api';
import { useT } from '@/lib/i18n';
import { runPhaseLabel } from '@/lib/pipeline';
import { useOnce } from '@/lib/useOnce';
import { absoluteTime } from '@/lib/utils';
import { Badge } from './ui/badge';
import { Tabs, TabsContent, TabsList, TabsTrigger } from './ui/tabs';
import {
  DataState,
  EmptyState,
  ErrorBanner,
  ExtLink,
  HairGrid,
  ListBlock,
  MetaRow,
  MonoViewer,
  Panel,
} from './ui';

// What one agent run was given and produced (system prompt, prompt, tools,
// context manifest, output) — opened from a run's header in the job's
// conversation.

function ToolsView({ tools }: { tools: string | null }) {
  const t = useT();
  if (!tools) return <EmptyState title={t('timeline.noTools')} />;
  const list = tools.split(',').map((s) => s.trim()).filter(Boolean);
  return (
    <div className="flex flex-col gap-3">
      <HairGrid className="grid-cols-2 sm:grid-cols-4">
        {list.map((tool) => (
          <code key={tool} className="bg-surface px-2.5 py-1.5 font-mono text-[11.5px] text-text">
            {tool}
          </code>
        ))}
      </HairGrid>
      <MonoViewer text={tools} maxHeight="max-h-40" title={t('timeline.raw')} />
    </div>
  );
}

function ManifestView({ manifest, job }: { manifest: ContextManifest | null; job: Job }) {
  const t = useT();
  const [raw, setRaw] = useState(false);
  if (!manifest) return <EmptyState title={t('timeline.noManifest')} />;
  const pages = Object.entries(manifest.pages ?? {});
  const prs = (manifest.dynamic?.recent_prs ?? []).filter((u): u is string => !!u);
  // Harness the agent saw (skills / rules).
  const harness: [string, string[]][] = manifest.harness ? [[t('timeline.harnessSeen'), manifest.harness]] : [];
  return (
    <div className="flex flex-col gap-3">
      <div className="flex items-center justify-between gap-2">
        <span className="flex items-center gap-2">
          <span className="label">{t('timeline.role')}</span>
          {manifest.role ? <Badge tone="info">{manifest.role}</Badge> : <span className="font-mono text-[11px] text-subtle">—</span>}
        </span>
        <button className="label hover:text-text" onClick={() => setRaw((r) => !r)}>
          {t(raw ? 'timeline.structured' : 'timeline.rawJson')}
        </button>
      </div>
      {raw ? (
        <MonoViewer text={JSON.stringify(manifest, null, 2)} title="manifest.json" />
      ) : (
        <>
          <div className="overflow-hidden rounded-md border border-border">
            <h4 className="label border-b border-border bg-surface-2 px-3 py-1.5">
              {t('timeline.analysisPages')} <span className="text-subtle">· {pages.length}</span>
            </h4>
            {pages.length === 0 ? (
              <p className="px-3 py-2 text-[12px] text-subtle">{t('timeline.noPages')}</p>
            ) : (
              pages.map(([kind, p]) => (
                <div key={kind} className="border-b border-border/60 px-3 py-2 last:border-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <Badge tone="info">{kind}</Badge>
                    <span className="text-[12.5px] font-medium">{p.title}</span>
                    <span className="font-mono text-[11px] text-muted">
                      #{p.id} · v{p.version}
                    </span>
                  </div>
                  <div className="mt-1 flex flex-wrap gap-x-3 font-mono text-[11px] text-muted">
                    {p.criteria != null && <span>{t('timeline.criteriaCount', { count: p.criteria })}</span>}
                    {p.open_questions && <span className="text-warning">{t('timeline.openQuestions')}</span>}
                  </div>
                  {p.problems && p.problems.length > 0 && (
                    <ul className="mt-1.5 text-[11.5px] text-warning">
                      {p.problems.map((x, i) => (
                        <li key={i}>› {x}</li>
                      ))}
                    </ul>
                  )}
                </div>
              ))
            )}
          </div>
          <div className="grid gap-3 lg:grid-cols-2">
            <ListBlock
              title={t('timeline.acceptanceCriteria')}
              items={job.criteria_ids.map((c) => (
                <span key={c} className="flex items-center justify-between gap-2">
                  {c}
                  {job.criteria_covered.includes(c) && <Badge tone="success">{t('jobPanel.testedBadge')}</Badge>}
                </span>
              ))}
            />
            <ListBlock
              title={t('timeline.recentPrs')}
              items={prs.map((u) => (
                <ExtLink key={u} href={u}>
                  {u.replace(/^https:\/\/github\.com\//, '')}
                </ExtLink>
              ))}
            />
            <ListBlock title={t('timeline.pastFailures')} items={manifest.dynamic?.past_failures ?? []} />
            <ListBlock title={t('timeline.harnessFiles')} items={manifest.fixed ?? []} />
            {harness.map(([title, items]) => (
              <ListBlock key={title} title={title} items={items} />
            ))}
          </div>
          {(manifest.system?.last_deploy || manifest.system?.incidents) && (
            <div className="rounded-md border border-border px-3 py-1">
              {manifest.system.last_deploy && <MetaRow label={t('timeline.lastDeploy')} value={absoluteTime(manifest.system.last_deploy)} />}
              {manifest.system.incidents != null && <MetaRow label={t('timeline.incidents')} value={manifest.system.incidents} />}
            </div>
          )}
          {(manifest.notes ?? []).length > 0 && <ListBlock title={t('timeline.notes')} items={manifest.notes ?? []} mono={false} />}
        </>
      )}
    </div>
  );
}

// Runs are immutable once recorded, so a single fetch on opening is enough.
export function RunContext({ runId, job }: { runId: number; job: Job }) {
  const t = useT();
  const { data: run, error } = useOnce<RunDetail>(String(runId), () => api.getRun(runId), t('timeline.runLoadFailed'));

  return (
    <Panel
      title={t('timeline.runContext', { phase: run ? runPhaseLabel(run.phase) : '…' })}
      meta={`#${runId}`}
      actions={
        run?.session_id && (
          <span className="truncate font-mono text-[11.5px] text-subtle" title={t('timeline.sessionId')}>
            {run.session_id}
          </span>
        )
      }
    >
      <DataState loading={!run && !error} error={error} empty={false}>
        {run && (
          <Tabs defaultValue="prompt">
            <TabsList className="bg-surface-2/50">
              <TabsTrigger value="system">{t('timeline.tab.system')}</TabsTrigger>
              <TabsTrigger value="prompt">{t('timeline.tab.prompt')}</TabsTrigger>
              <TabsTrigger value="tools">{t('timeline.tab.tools')}</TabsTrigger>
              <TabsTrigger value="manifest">{t('timeline.tab.manifest')}</TabsTrigger>
              <TabsTrigger value="output">{t('timeline.tab.output')}</TabsTrigger>
            </TabsList>
            <div className="p-3">
              {run.error && (
                <div className="mb-3">
                  <ErrorBanner compact message={run.error} />
                </div>
              )}
              <TabsContent value="system">
                <MonoViewer text={run.system_prompt} title={t('timeline.tab.system')} />
              </TabsContent>
              <TabsContent value="prompt">
                <MonoViewer text={run.prompt} title={t('timeline.tab.prompt')} />
              </TabsContent>
              <TabsContent value="tools">
                <ToolsView tools={run.tools} />
              </TabsContent>
              <TabsContent value="manifest">
                <ManifestView manifest={run.context} job={job} />
              </TabsContent>
              <TabsContent value="output">
                <MonoViewer text={run.output} empty={t('timeline.noOutput')} title={t('timeline.tab.output')} />
              </TabsContent>
            </div>
          </Tabs>
        )}
      </DataState>
    </Panel>
  );
}
