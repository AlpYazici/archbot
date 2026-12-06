// Unified-diff parsing for the job page's Changes tab (GitHub's per-file
// `patch`: hunks only, no file headers) and the harness history. Pure, kept
// out of JSX.

import type { DiffFile, HarnessDiff, JobDiff } from './api';

export type DiffLine = {
  kind: 'add' | 'del' | 'ctx' | 'hunk' | 'meta';
  text: string;
  // Line numbers in the old / new file (null where the side has no line).
  old: number | null;
  new: number | null;
};

const HUNK_RE = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/;

export function parsePatch(patch: string): DiffLine[] {
  const out: DiffLine[] = [];
  let o = 0;
  let n = 0;
  const lines = patch.split('\n');
  if (lines[lines.length - 1] === '') lines.pop();
  for (const raw of lines) {
    const h = HUNK_RE.exec(raw);
    if (h) {
      o = Number(h[1]);
      n = Number(h[2]);
      out.push({ kind: 'hunk', text: raw, old: null, new: null });
    } else if (raw.startsWith('+')) {
      out.push({ kind: 'add', text: raw.slice(1), old: null, new: n++ });
    } else if (raw.startsWith('-')) {
      out.push({ kind: 'del', text: raw.slice(1), old: o++, new: null });
    } else if (raw.startsWith('\\')) {
      out.push({ kind: 'meta', text: raw, old: null, new: null });
    } else {
      out.push({ kind: 'ctx', text: raw.slice(1), old: o++, new: n++ });
    }
  }
  return out;
}

const HARNESS_STATUS = { added: 'added', deleted: 'removed', modified: 'modified' } as const;

// A harness revision diff (unified diffs with file headers) in the PR diff
// shape, so the same viewer shows it.
export function harnessDiff(d: HarnessDiff): JobDiff {
  const files: DiffFile[] = d.files.map((f) => {
    // Only the leading `--- a/…` / `+++ b/…` header goes; hunks start at `@@`.
    const raw = f.diff.split('\n');
    const start = raw.findIndex((l) => l.startsWith('@@'));
    const patch = start < 0 ? '' : raw.slice(start).join('\n');
    const lines = parsePatch(patch);
    return {
      path: f.path,
      previous_path: null,
      status: HARNESS_STATUS[f.status] ?? 'modified',
      additions: lines.filter((l) => l.kind === 'add').length,
      deletions: lines.filter((l) => l.kind === 'del').length,
      patch: patch || null,
      truncated: false,
    };
  });
  return {
    pr_url: null,
    additions: files.reduce((n, f) => n + f.additions, 0),
    deletions: files.reduce((n, f) => n + f.deletions, 0),
    changed_files: files.length,
    files,
    truncated: false,
  };
}
