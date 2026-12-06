'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { translate } from '@/lib/i18n';
import { subscribe, type Channel } from '@/lib/events';
import { errorMessage } from '@/lib/utils';

// Shared "fetch on mount + refetch on SSE events + refetch on reconnect"
// pattern (pure SSE, no polling). 'reopen' is always subscribed so any
// reconnect refetches (not the first connect: the mount fetched already); the alive flag prevents setState after unmount.
// Pass a STABLE `fetcher` (an `api.*` method or a useCallback) — a new
// fetcher identity re-runs the effect and refetches.
export type Live<T> = {
  data: T | null;
  error: string | null;
  loading: boolean;
  refetch: () => Promise<void>;
};

export function useLiveFetch<T>(
  channels: Channel[],
  fetcher: () => Promise<T>,
  errorFallback = translate('common.requestFailed')
): Live<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const aliveRef = useRef(true);

  const refetch = useCallback(async () => {
    try {
      const d = await fetcher();
      if (!aliveRef.current) return;
      setData(d);
      setError(null);
    } catch (e) {
      if (!aliveRef.current) return;
      setError(errorMessage(e, errorFallback));
    } finally {
      if (aliveRef.current) setLoading(false);
    }
  }, [fetcher, errorFallback]);

  // Channels join to a stable key so an inline array literal does not re-run
  // the effect on every render.
  const key = channels.join(',');
  useEffect(() => {
    aliveRef.current = true;
    refetch();
    const chans = key ? (key.split(',') as Channel[]) : [];
    const unsubs = [subscribe('reopen', refetch), ...chans.map((c) => subscribe(c, refetch))];
    return () => {
      aliveRef.current = false;
      unsubs.forEach((u) => u());
    };
  }, [key, refetch]);

  return { data, error, loading, refetch };
}
