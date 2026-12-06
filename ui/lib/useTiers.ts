'use client';

import { useMemo } from 'react';
import { api } from './api';
import { useT } from './i18n';
import { useLiveFetch } from './useLiveFetch';

// job id -> tier (chore / standard / hotfix), from recorded job outcomes.
// Tier is resolved per run and not persisted on the Job itself.
export function useTiers(): Record<string, string> {
  const t = useT();
  const { data } = useLiveFetch(['factory'], api.getFactoryOutcomes, t('metrics.loadOutcomes'));
  return useMemo(() => {
    const m: Record<string, string> = {};
    for (const o of data ?? []) if (o.tier) m[o.job_id] = o.tier;
    return m;
  }, [data]);
}
