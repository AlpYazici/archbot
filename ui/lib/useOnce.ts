'use client';

import { useEffect, useState } from 'react';
import { errorMessage } from './utils';

// Fetch-once loader keyed by `key` (null = idle): for immutable or external
// lookups (a recorded file, a tracker issue, a PR diff) that are re-read only
// when the key changes, not on every SSE event.
export type Once<T> = { data: T | null; error: string | null; loading: boolean };

export function useOnce<T>(key: string | null, load: () => Promise<T>, fallback: string): Once<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  useEffect(() => {
    if (!key) return;
    let alive = true;
    setData(null);
    setError(null);
    setLoading(true);
    load()
      .then((d) => alive && setData(d))
      .catch((e) => alive && setError(errorMessage(e, fallback)))
      .finally(() => alive && setLoading(false));
    return () => {
      alive = false;
    };
    // `load` closes over `key`; re-running on key change is the intent.
  }, [key]);
  return { data, error, loading };
}
