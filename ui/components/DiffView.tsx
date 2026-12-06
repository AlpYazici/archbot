'use client';

import { useMemo, useRef, useState } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import type { DiffFile, JobDiff } from '@/lib/api';
import { parsePatch } from '@/lib/diff';
import { tEnum, useT } from '@/lib/i18n';
import { cn, type Tone } from '@/lib/utils';
import { Badge } from './ui/badge';
import { Button } from './ui/button';
import { Callout, EmptyState, ExtLink } from './ui';

// In-house PR diff viewer: a file list with +/− counts, then one collapsible
// unified diff per file with old / new line numbers. Large files start
// collapsed; very long patches render their first lines with a note.

const LARGE_FILE = 400; // changed lines from which a file starts collapsed
const MAX_LINES = 1500; // rendered lines per file

const STATUS: Record<string, { letter: string; tone: Tone }> = {
  added: { letter: 'A', tone: 'success' },
  removed: { letter: 'D', tone: 'danger' },
  modified: { letter: 'M', tone: 'warning' },
  renamed: { letter: 'R', tone: 'info' },
  copied: { letter: 'C', tone: 'info' },
};

function StatusMark({ status }: { status: string }) {
  const s = STATUS[status] ?? { letter: '•', tone: 'neutral' as Tone };
  return (
    <Badge tone={s.tone} className="w-5 justify-center px-0 font-mono" title={tEnum('diff.status', status)}>
      {s.letter}
    </Badge>
  );
}

function Counts({ add, del }: { add: number; del: number }) {
  return (
    <span className="space-x-2 whitespace-nowrap font-mono text-[11.5px] tabular-nums">
      <span className="text-success">+{add}</span>
      <span className="text-danger">−{del}</span>
    </span>
  );
}

const ROW: Record<string, string> = {
  add: 'bg-success-soft',
  del: 'bg-danger-soft',
  hunk: 'bg-info-soft/70 text-muted',
  meta: 'text-subtle italic',
  ctx: '',
};

function Patch({ patch, url }: { patch: string; url: string | null }) {
  const t = useT();
  const lines = useMemo(() => parsePatch(patch), [patch]);
  const shown = lines.length > MAX_LINES ? lines.slice(0, MAX_LINES) : lines;
  return (
    <div className="overflow-x-auto">
      <table className="min-w-full border-collapse font-mono text-[12px] leading-[1.6]">
        <tbody>
          {shown.map((l, i) =>
            l.kind === 'hunk' || l.kind === 'meta' ? (
              <tr key={i} className={ROW[l.kind]}>
                <td colSpan={3} className="whitespace-pre px-3 py-0.5">
                  {l.text}
                </td>
              </tr>
            ) : (
              <tr key={i} className={ROW[l.kind]}>
                <td className="w-[1%] select-none whitespace-nowrap border-r border-border/70 px-2 text-right tabular-nums text-subtle">
                  {l.old ?? ''}
                </td>
                <td className="w-[1%] select-none whitespace-nowrap border-r border-border/70 px-2 text-right tabular-nums text-subtle">
                  {l.new ?? ''}
                </td>
                <td className="whitespace-pre pl-2 pr-4 text-text">
                  <span className={cn('mr-2 select-none', l.kind === 'add' ? 'text-success' : l.kind === 'del' ? 'text-danger' : 'text-subtle')}>
                    {l.kind === 'add' ? '+' : l.kind === 'del' ? '−' : ' '}
                  </span>
                  {l.text}
                </td>
              </tr>
            )
          )}
        </tbody>
      </table>
      {shown.length < lines.length && (
        <p className="border-t border-border px-3 py-2 text-[12px] text-muted">
          {t('diff.linesCut', { count: lines.length - shown.length })}{' '}
          {url && <ExtLink href={url}>{t('diff.viewOnGithub')}</ExtLink>}
        </p>
      )}
    </div>
  );
}

function FileDiff({
  file,
  open,
  onToggle,
  url,
  anchor,
}: {
  file: DiffFile;
  open: boolean;
  onToggle: () => void;
  url: string | null;
  anchor: (el: HTMLElement | null) => void;
}) {
  const t = useT();
  const Icon = open ? ChevronDown : ChevronRight;
  return (
    <section ref={anchor} className="scroll-mt-16 overflow-hidden rounded-lg border border-border bg-surface">
      <button
        onClick={onToggle}
        aria-expanded={open}
        className={cn(
          'flex w-full items-center gap-2.5 bg-surface px-3 py-2 text-left hover:bg-surface-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/30',
          open && 'border-b border-border'
        )}
      >
        <Icon className="h-3.5 w-3.5 shrink-0 text-subtle" />
        <StatusMark status={file.status} />
        <span className="min-w-0 flex-1 truncate font-mono text-[12px] text-text" title={file.path}>
          {file.previous_path && <span className="text-muted">{file.previous_path} → </span>}
          {file.path}
        </span>
        <Counts add={file.additions} del={file.deletions} />
      </button>
      {open &&
        (file.patch ? (
          <Patch patch={file.patch} url={url} />
        ) : (
          <EmptyState
            className="py-5"
            title={t(file.truncated ? 'diff.dropped' : file.status === 'renamed' && !file.additions && !file.deletions ? 'diff.renamedOnly' : 'diff.noPatch')}
            hint={url && <ExtLink href={url}>{t('diff.viewOnGithub')}</ExtLink>}
          />
        ))}
    </section>
  );
}

export function DiffView({ diff }: { diff: JobDiff }) {
  const t = useT();
  const files = diff.files;
  const url = diff.pr_url ? `${diff.pr_url}/files` : null;
  const [open, setOpen] = useState<Record<string, boolean>>(() =>
    Object.fromEntries(files.map((f) => [f.path, f.additions + f.deletions <= LARGE_FILE]))
  );
  const anchors = useRef<Record<string, HTMLElement | null>>({});
  const max = Math.max(1, ...files.map((f) => f.additions + f.deletions));
  const allOpen = files.every((f) => open[f.path]);

  const jump = (path: string) => {
    setOpen((o) => ({ ...o, [path]: true }));
    anchors.current[path]?.scrollIntoView({ block: 'start' });
  };

  if (files.length === 0) return <EmptyState title={t('diff.noFiles')} />;

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-3 text-[12.5px]">
        <span className="font-medium text-text">{t('diff.files', { count: diff.changed_files })}</span>
        <Counts add={diff.additions} del={diff.deletions} />
        <span className="ml-auto flex items-center gap-2">
          <Button variant="ghost" size="sm" onClick={() => setOpen(Object.fromEntries(files.map((f) => [f.path, !allOpen])))}>
            {t(allOpen ? 'diff.collapseAll' : 'diff.expandAll')}
          </Button>
          {url && <ExtLink href={url}>{t('diff.viewOnGithub')}</ExtLink>}
        </span>
      </div>

      {diff.truncated && <Callout tone="warning">{t('diff.truncated')}</Callout>}

      <ul className="overflow-hidden rounded-lg border border-border bg-surface">
        {files.map((f) => (
          <li key={f.path} className="border-b border-border/70 last:border-0">
            <button
              onClick={() => jump(f.path)}
              className="grid w-full grid-cols-[20px_minmax(0,1fr)_auto_72px] items-center gap-3 px-3 py-1.5 text-left hover:bg-surface-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/30"
            >
              <StatusMark status={f.status} />
              <span className="truncate font-mono text-[12px] text-text" title={f.path}>
                {f.path}
              </span>
              <Counts add={f.additions} del={f.deletions} />
              <span className="flex h-1 overflow-hidden rounded-full bg-border">
                <span className="bg-success" style={{ width: `${(f.additions / max) * 100}%` }} />
                <span className="bg-danger" style={{ width: `${(f.deletions / max) * 100}%` }} />
              </span>
            </button>
          </li>
        ))}
      </ul>

      {files.map((f) => (
        <FileDiff
          key={f.path}
          file={f}
          open={!!open[f.path]}
          onToggle={() => setOpen((o) => ({ ...o, [f.path]: !o[f.path] }))}
          url={url}
          anchor={(el) => {
            anchors.current[f.path] = el;
          }}
        />
      ))}
    </div>
  );
}
