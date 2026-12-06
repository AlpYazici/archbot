'use client';

import { useCallback, useEffect, useState } from 'react';

// Route-less navigation for the static export: the project, the current
// view, its section (a page's tab), filter and repo context, the open
// assistant thread and the open job page — its tab and the stage whose
// detail is open — live in the URL hash
// (`#view=prs&job=ABC-1%3Arepo&tab=changes&stage=verify`), so every screen
// is linkable, survives reloads and works with back/forward. Opening a job
// pushes a history entry; switching a filter, a section, a job tab or a
// stage replaces the current one. (The view's `section` stays the view's
// while a job page is open: closing the job returns to it.)

export const VIEWS = ['overview', 'approvals', 'jobs', 'prs', 'assistant', 'agents', 'settings', 'reports'] as const;
export type View = (typeof VIEWS)[number];

export const JOB_TABS = ['summary', 'plan', 'changes', 'conversation', 'activity'] as const;
export type JobTab = (typeof JOB_TABS)[number];

export type Route = {
  // The chosen project (null = "All projects"); kept across views.
  project: string | null;
  view: View;
  // The page's tab (Agents, Settings, Reports).
  section: string | null;
  // The view's filter (Jobs: stage, PRs: state) and repo context (Settings ›
  // Repos: the open repo page, PRs: the repo filter).
  filter: string | null;
  repo: string | null;
  // The open assistant thread.
  thread: string | null;
  // The open job page, its tab and the stage whose detail is open.
  job: string | null;
  tab: JobTab;
  stage: string | null;
};

const HOME: Route = {
  project: null,
  view: 'overview',
  section: null,
  filter: null,
  repo: null,
  thread: null,
  job: null,
  tab: 'summary',
  stage: null,
};

function params(): URLSearchParams {
  return new URLSearchParams(window.location.hash.replace(/^#/, ''));
}

function parse(): Route {
  if (typeof window === 'undefined') return HOME;
  const p = params();
  const v = p.get('view') ?? '';
  const tab = p.get('tab') as JobTab | null;
  return {
    project: p.get('project'),
    view: VIEWS.includes(v as View) ? (v as View) : 'overview',
    section: p.get('section'),
    filter: p.get('filter'),
    repo: p.get('repo'),
    thread: p.get('thread'),
    job: p.get('job'),
    tab: tab && JOB_TABS.includes(tab) ? tab : 'summary',
    stage: p.get('stage'),
  };
}

function write(r: Route, replace = false) {
  const p = new URLSearchParams({ view: r.view });
  if (r.project) p.set('project', r.project);
  if (r.section) p.set('section', r.section);
  if (r.filter) p.set('filter', r.filter);
  if (r.repo) p.set('repo', r.repo);
  if (r.thread) p.set('thread', r.thread);
  if (r.job) {
    p.set('job', r.job);
    if (r.tab !== 'summary') p.set('tab', r.tab);
    if (r.stage) p.set('stage', r.stage);
  }
  const hash = `#${p.toString()}`;
  if (!replace) {
    window.location.hash = hash;
    return;
  }
  // replaceState fires no hashchange: announce it so every hook instance syncs.
  window.history.replaceState(window.history.state, '', hash);
  window.dispatchEvent(new HashChangeEvent('hashchange'));
}

type Context = { section?: string | null; filter?: string | null; repo?: string | null; thread?: string | null };

export function useHashRoute() {
  const [route, setRoute] = useState<Route>(HOME);

  useEffect(() => {
    const sync = () => setRoute(parse());
    sync();
    window.addEventListener('hashchange', sync);
    return () => window.removeEventListener('hashchange', sync);
  }, []);

  // A view, optionally with its section / filter / repo / thread; closes any job page.
  const go = useCallback(
    (view: View, ctx: Context = {}) =>
      write({
        ...HOME,
        project: parse().project,
        view,
        section: ctx.section ?? null,
        filter: ctx.filter ?? null,
        repo: ctx.repo ?? null,
        thread: ctx.thread ?? null,
      }),
    []
  );
  // Section / filter / repo / thread of the current view (no new history entry by default).
  const setContext = useCallback((ctx: Context, replace = true) => write({ ...parse(), ...ctx }, replace), []);
  const openJob = useCallback((job: string, tab: JobTab = 'summary') => write({ ...parse(), job, tab, stage: null }), []);
  const setTab = useCallback((tab: JobTab) => write({ ...parse(), tab }, true), []);
  // The job page's open stage detail (null closes it).
  const setStage = useCallback((stage: string | null) => write({ ...parse(), stage }, true), []);
  const closeJob = useCallback(() => write({ ...parse(), job: null, tab: 'summary', stage: null }), []);
  // Another project: the same view, without the job page and repo context of the old one.
  const setProject = useCallback(
    (project: string | null) => write({ ...parse(), project, repo: null, job: null, tab: 'summary', stage: null }),
    []
  );

  return { ...route, go, setContext, openJob, setTab, setStage, closeJob, setProject };
}
