'use client';

import { useEffect, useState } from 'react';
import type { Job, Step } from './api';
import { subscribe } from './events';

type StepFrame = { job?: string; issue?: string; step?: Step } | undefined;

// Job ids are `issue` or `issue:repo` — a steer frame names the issue.
const steersJob = (jobId: string, issue?: string) =>
  !!issue && (jobId === issue || jobId.startsWith(`${issue}:`));

// One job's steps: persisted (authoritative, refetched on `jobs` events)
// plus the ones streamed since over SSE `step` frames. A `steer` frame for
// the job's issue flags "processing your message" until the next step.
export function useLiveSteps(job: Job | null): { steps: Step[]; steering: boolean } {
  const [extra, setExtra] = useState<Step[]>([]);
  const [steering, setSteering] = useState(false);
  const jobId = job?.id ?? null;

  // A fresh job payload already contains everything streamed so far.
  useEffect(() => {
    setExtra([]);
  }, [job]);

  useEffect(() => {
    if (!jobId) return;
    setSteering(false);
    const offStep = subscribe('step', (p) => {
      const d = p as StepFrame;
      if (d?.job === jobId && d.step) {
        setSteering(false);
        setExtra((prev) => [...prev, d.step as Step]);
      }
    });
    const offSteer = subscribe('steer', (p) => {
      if (steersJob(jobId, (p as StepFrame)?.issue)) setSteering(true);
    });
    return () => {
      offStep();
      offSteer();
    };
  }, [jobId]);

  return { steps: job ? [...job.steps, ...extra] : [], steering };
}

// Latest streamed step per job id (all jobs), for the live-runs panel.
// Falls back to the job's persisted last step where nothing streamed yet.
export function useLatestSteps(): Record<string, Step> {
  const [latest, setLatest] = useState<Record<string, Step>>({});
  useEffect(
    () =>
      subscribe('step', (p) => {
        const d = p as StepFrame;
        if (d?.job && d.step) setLatest((m) => ({ ...m, [d.job as string]: d.step as Step }));
      }),
    []
  );
  return latest;
}
