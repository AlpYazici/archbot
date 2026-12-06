'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import { Sidebar, type NavBadge } from '@/components/Sidebar';
import { StatusBar } from '@/components/StatusBar';
import { OverviewView } from '@/components/OverviewView';
import { ApprovalsView } from '@/components/ApprovalsView';
import { JobsView } from '@/components/JobsView';
import { PrsView } from '@/components/PrsView';
import { JobPage } from '@/components/JobPage';
import { AssistantView } from '@/components/AssistantView';
import { AgentsView } from '@/components/AgentsView';
import { SettingsView } from '@/components/SettingsView';
import { ReportsView } from '@/components/ReportsView';
import { needsDecision } from '@/components/SuggestionsView';
import { ErrorBanner, type Crumb } from '@/components/ui';
import { api, setApiProject } from '@/lib/api';
import { useT } from '@/lib/i18n';
import { isLive, jobKind } from '@/lib/pipeline';
import { useHashRoute, type View } from '@/lib/useHashRoute';
import { useLiveFetch } from '@/lib/useLiveFetch';

export default function Page() {
  const route = useHashRoute();
  // Every api call below carries the chosen project; a switch remounts the
  // shell, so every view refetches.
  setApiProject(route.project);
  return <Shell key={route.project ?? ''} route={route} />;
}

function Shell({ route }: { route: ReturnType<typeof useHashRoute> }) {
  const t = useT();
  const { project, view, section, filter, repo, thread, job, tab, stage, go, setContext, openJob, setTab, setStage, closeJob, setProject } =
    route;
  const [error, setError] = useState<string | null>(null);
  const [navOpen, setNavOpen] = useState(false);
  const handleError = useCallback((msg: string | null) => setError(msg), []);

  // Shared by the status strip, the rail counters and the job views.
  const jobs = useLiveFetch(['jobs', 'steer'], api.getJobs, t('page.loadJobs'));
  // The work pages list the tracker's work; the factory's own loop runs
  // (nightly scans, repo maps, Slack answers) are under Reports › Nightly.
  const work = useMemo(() => ({ ...jobs, data: jobs.data?.filter((j) => jobKind(j) !== 'insight') ?? null }), [jobs]);
  const status = useLiveFetch(['jobs', 'repos'], api.getStatus, t('page.loadStatus'));
  const health = useLiveFetch(['factory'], api.getFactoryHealth, t('page.loadHealth'));
  // The work queues (Jobs › Queued and its count).
  const queue = useLiveFetch(['queue'], api.getQueue, t('page.loadQueue'));
  // Suggestion errors render inside Reports › Suggestions, not in the shell banner.
  const suggestions = useLiveFetch(['factory'], api.getSuggestions, t('page.loadInbox'));
  // The project switcher and Settings › Projects / Repositories.
  const projects = useLiveFetch(['factory'], api.getProjects, t('page.loadProjects'));

  const shellError = status.error ?? health.error;
  useEffect(() => {
    if (shellError) setError(shellError);
  }, [shellError]);
  const name = status.data?.name;
  useEffect(() => {
    if (name) document.title = name;
  }, [name]);
  // A new screen starts at the top.
  // Block body: newer browsers return a promise from scrollTo, which React
  // would call as the effect's cleanup.
  useEffect(() => {
    window.scrollTo(0, 0);
  }, [view, job]);

  const list = work.data ?? [];
  const badges: Partial<Record<View, NavBadge>> = {
    approvals: { value: list.filter((j) => j.phase === 'awaiting_approval').length, tone: 'warning' },
    jobs: { value: list.filter(isLive).length, tone: 'accent', live: true },
    prs: { value: list.filter((j) => j.phase === 'pr_open').length, tone: 'info' },
    reports: { value: (suggestions.data ?? []).filter(needsDecision).length, tone: 'info' },
  };

  // Where a job page sits: the screen it was opened from (and its repo page).
  const parents: Crumb[] =
    view === 'settings' && repo
      ? [{ label: t('nav.settings'), onClick: () => go('settings', { section: 'repos' }) }, { label: repo, onClick: closeJob }]
      : [{ label: t(`nav.${view}`), onClick: closeJob }];

  return (
    <div className="min-h-screen overflow-x-hidden">
      <StatusBar
        status={status.data}
        health={health.data}
        jobs={work.data}
        onMenu={() => setNavOpen(true)}
        onConnections={() => go('settings', { section: 'connections' })}
      />
      <Sidebar
        active={view}
        onSelect={go}
        badges={badges}
        status={status.data}
        projects={projects}
        project={project}
        onProject={setProject}
        onManageProjects={() => go('settings', { section: 'projects' })}
        open={navOpen}
        onClose={() => setNavOpen(false)}
      />

      <main className="min-h-[calc(100vh-48px)] px-4 py-6 sm:px-8 md:ml-[208px]">
        <div className="mx-auto flex max-w-[1600px] flex-col gap-6">
          {error && <ErrorBanner message={error} onDismiss={() => setError(null)} />}

          {job ? (
            <JobPage key={job} jobId={job} tab={tab} stage={stage} parents={parents} onTab={setTab} onStage={setStage} />
          ) : view === 'overview' ? (
            <OverviewView
              jobs={work}
              health={health.data}
              onHealthChanged={health.refetch}
              onError={handleError}
              onOpenJob={openJob}
              onNavigate={go}
            />
          ) : view === 'approvals' ? (
            <ApprovalsView jobs={work} onOpenJob={(id) => openJob(id, 'plan')} />
          ) : view === 'jobs' ? (
            <JobsView jobs={work} queue={queue} filter={filter} onFilter={(f) => setContext({ filter: f })} onOpenJob={openJob} />
          ) : view === 'prs' ? (
            <PrsView filter={filter} repo={repo} onContext={setContext} onOpenJob={(id) => openJob(id, 'changes')} />
          ) : view === 'assistant' ? (
            <AssistantView thread={thread} jobs={jobs.data} onThread={(id) => setContext({ thread: id }, false)} onOpenJob={openJob} />
          ) : view === 'agents' ? (
            <AgentsView section={section} onSection={(s) => setContext({ section: s })} />
          ) : view === 'settings' ? (
            <SettingsView
              section={section}
              repo={repo}
              projects={projects}
              onContext={setContext}
              onError={handleError}
              onOpenJob={openJob}
            />
          ) : (
            <ReportsView
              section={section}
              onSection={(s) => setContext({ section: s })}
              jobs={jobs.data}
              health={health.data}
              suggestions={suggestions}
              onOpenJob={openJob}
              onOpenRules={() => go('agents', { section: 'rules' })}
            />
          )}
        </div>
      </main>
    </div>
  );
}
