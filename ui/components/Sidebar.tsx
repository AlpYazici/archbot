'use client';

import { useEffect, useRef, useState } from 'react';
import {
  BarChart3,
  Bot,
  Check,
  ChevronsUpDown,
  CircleCheck,
  GitPullRequest,
  Layers,
  LayoutGrid,
  ListTree,
  type LucideIcon,
  MessagesSquare,
  Plus,
  Settings,
} from 'lucide-react';
import type { Project, Status } from '@/lib/api';
import { useT, type TKey } from '@/lib/i18n';
import { cn, type Tone } from '@/lib/utils';
import type { View } from '@/lib/useHashRoute';
import type { Live } from '@/lib/useLiveFetch';
import { NewProject } from './ProjectsTab';
import { StatusDot } from './ui';

type NavItem = { id: View; label: TKey; icon: LucideIcon };

// Grouped navigation: the daily work, then the system. A new screen is one
// entry here, one id in VIEWS (lib/useHashRoute.ts) and one branch in
// app/page.tsx.
const NAV: { group: TKey; items: NavItem[] }[] = [
  {
    group: 'nav.group.operate',
    items: [
      { id: 'overview', label: 'nav.overview', icon: LayoutGrid },
      { id: 'approvals', label: 'nav.approvals', icon: CircleCheck },
      { id: 'jobs', label: 'nav.jobs', icon: ListTree },
      { id: 'prs', label: 'nav.prs', icon: GitPullRequest },
      { id: 'assistant', label: 'nav.assistant', icon: MessagesSquare },
    ],
  },
  {
    group: 'nav.group.system',
    items: [
      { id: 'agents', label: 'nav.agents', icon: Bot },
      { id: 'settings', label: 'nav.settings', icon: Settings },
      { id: 'reports', label: 'nav.reports', icon: BarChart3 },
    ],
  },
];

export type NavBadge = { value: number; tone: Tone; live?: boolean };

const MENU_ITEM =
  'flex min-h-8 w-full shrink-0 items-center gap-2 rounded-md px-2 py-1.5 text-left text-[13px] hover:bg-surface-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/30';

// The project switcher on top of the rail: the current choice ("All
// projects" or one project) and a list to change it, create one or manage
// them in Settings › Projects. A choice changes every screen.
function ProjectSwitcher({
  projects,
  project,
  onProject,
  onManage,
}: {
  projects: Live<Project[]>;
  project: string | null;
  onProject: (key: string | null) => void;
  onManage: () => void;
}) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  // The route's project before the list arrives (or one it lacks) shows its key.
  const name = project ? (projects.data?.find((p) => p.key === project)?.name ?? project) : t('status.allProjects');

  // A press outside the switcher closes the list.
  useEffect(() => {
    if (!open) return;
    const close = (e: PointerEvent) => {
      if (!ref.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener('pointerdown', close);
    return () => document.removeEventListener('pointerdown', close);
  }, [open]);

  const pick = (key: string | null) => {
    setOpen(false);
    if (key !== project) onProject(key);
  };

  return (
    <div ref={ref} className="relative px-3 pt-3" onKeyDown={(e) => e.key === 'Escape' && setOpen(false)}>
      <button
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="flex w-full items-center gap-2.5 rounded-lg border border-border bg-surface px-2.5 py-2 text-left shadow-sm transition-colors hover:border-border-strong focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30"
      >
        <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md bg-accent-soft text-[13px] font-semibold text-accent">
          {project ? name.charAt(0).toUpperCase() : <Layers className="h-4 w-4" />}
        </span>
        <span className="min-w-0 flex-1">
          <span className="block text-[11px] text-subtle">{t('status.project')}</span>
          <span className="line-clamp-2 break-words text-[14px] font-semibold leading-tight text-text">{name}</span>
        </span>
        <ChevronsUpDown className="h-3.5 w-3.5 shrink-0 text-subtle" />
      </button>

      {open && (
        <div className="absolute inset-x-3 top-full z-20 mt-1 flex max-h-[60vh] flex-col overflow-y-auto rounded-lg border border-border bg-surface p-1 shadow-lg">
          {[{ key: null, name: t('status.allProjects') }, ...(projects.data ?? [])].map((p) => (
            <button key={p.key ?? ''} onClick={() => pick(p.key)} className={cn(MENU_ITEM, 'text-text')}>
              <span className="min-w-0 flex-1 break-words">{p.name}</span>
              <Check className={cn('h-3.5 w-3.5 shrink-0 text-accent', p.key !== project && 'invisible')} />
            </button>
          ))}
          <div className="my-1 shrink-0 border-t border-border" />
          <button
            onClick={() => {
              setOpen(false);
              setCreating(true);
            }}
            className={cn(MENU_ITEM, 'text-muted hover:text-text')}
          >
            <Plus className="h-3.5 w-3.5" />
            {t('projects.new')}
          </button>
          <button
            onClick={() => {
              setOpen(false);
              onManage();
            }}
            className={cn(MENU_ITEM, 'text-muted hover:text-text')}
          >
            <Settings className="h-3.5 w-3.5" />
            {t('nav.manageProjects')}
          </button>
        </div>
      )}

      {creating && <NewProject onClose={() => setCreating(false)} onCreated={projects.refetch} />}
    </div>
  );
}

// Left rail: the project switcher, grouped views with optional live
// counters, and the instance basics in the footer.
export function Sidebar({
  active,
  onSelect,
  badges,
  status,
  projects,
  project,
  onProject,
  onManageProjects,
  open,
  onClose,
}: {
  active: View;
  onSelect: (v: View) => void;
  badges: Partial<Record<View, NavBadge>>;
  status: Status | null;
  projects: Live<Project[]>;
  project: string | null;
  onProject: (key: string | null) => void;
  onManageProjects: () => void;
  open: boolean;
  onClose: () => void;
}) {
  const t = useT();
  return (
    <>
      {open && <div className="fixed inset-0 z-30 bg-black/30 md:hidden" onClick={onClose} aria-hidden />}

      <aside
        className={cn(
          'fixed bottom-0 left-0 top-12 z-40 flex w-[208px] flex-col border-r border-border bg-surface transition-transform md:translate-x-0',
          open ? 'translate-x-0' : '-translate-x-full md:translate-x-0'
        )}
      >
        <ProjectSwitcher
          projects={projects}
          project={project}
          onProject={onProject}
          onManage={() => {
            onManageProjects();
            onClose();
          }}
        />

        <nav aria-label={t('nav.main')} className="flex flex-1 flex-col gap-5 overflow-y-auto px-3 py-4">
          {NAV.map(({ group, items }) => (
            <div key={group} className="flex flex-col gap-0.5">
              <p className="px-2 pb-1 text-[11px] font-medium text-subtle">{t(group)}</p>
              {items.map(({ id, label, icon: Icon }) => {
                const isActive = active === id;
                const b = badges[id];
                return (
                  <button
                    key={id}
                    onClick={() => {
                      onSelect(id);
                      onClose();
                    }}
                    aria-current={isActive ? 'page' : undefined}
                    className={cn(
                      'flex h-8 items-center gap-2.5 rounded-md px-2 text-left text-[13px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30',
                      isActive ? 'bg-surface-2 text-text' : 'text-muted hover:bg-surface-2/70 hover:text-text'
                    )}
                  >
                    <Icon className={cn('h-4 w-4', isActive ? 'text-accent' : 'text-subtle')} />
                    <span className="flex-1">{t(label)}</span>
                    {b && b.value > 0 && (
                      <span className="inline-flex items-center gap-1.5 text-[11.5px] tabular-nums text-muted">
                        <StatusDot tone={b.tone} live={b.live} />
                        {b.value}
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
          ))}
        </nav>

        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 border-t border-border px-5 py-3 text-[11.5px]">
          <dt className="text-subtle">{t('nav.backend')}</dt>
          <dd className="truncate text-right text-muted">{status?.backend ?? '—'}</dd>
          <dt className="text-subtle">{t('nav.repos')}</dt>
          <dd className="text-right tabular-nums text-muted">{status?.repos ?? '—'}</dd>
          <dt className="text-subtle">{t('nav.jobs')}</dt>
          <dd className="text-right tabular-nums text-muted">{status?.jobs ?? '—'}</dd>
        </dl>
      </aside>
    </>
  );
}
