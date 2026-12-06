'use client';

import { useEffect, useState } from 'react';
import { api } from '@/lib/api';

// Single shared EventSource for the whole app. Components subscribe to event
// types plus a synthetic 'open' fired on
// (re)connect so they can refetch after any gap, and a synthetic 'down' fired
// when the stream drops. The 'step' channel carries live agent-progress frames
// ({ issue, job, step }) so views can stream the agent's actions without
// polling; 'steer' ({ issue }) signals that a user comment interrupted the
// issue's live run(s); 'message' ({ message }) carries a stored conversation
// row (a job's or an assistant thread's) and 'assistant_thread' ({ id,
// running }) an assistant thread starting or finishing an answer. The
// browser + the server's `retry` hint handle reconnection.

const BASE = process.env.NEXT_PUBLIC_API_BASE ?? '';

const EVENT_TYPES = [
  'jobs',
  'repos',
  'steer',
  'factory',
  'limits',
  'queue',
  'accounts',
  'step',
  'message',
  'assistant_thread',
] as const;
type EventType = (typeof EVENT_TYPES)[number];
// 'open' fires on every connect, 'reopen' only on a reconnect (the first
// connect follows the mount's own fetch: refetching then would double it).
export type Channel = EventType | 'open' | 'reopen' | 'down';

type Payload = { type: string; [k: string]: unknown };
type Callback = (payload?: Payload) => void;

const subscribers: Record<Channel, Set<Callback>> = {
  jobs: new Set(),
  repos: new Set(),
  steer: new Set(),
  factory: new Set(),
  limits: new Set(),
  queue: new Set(),
  accounts: new Set(),
  step: new Set(),
  message: new Set(),
  assistant_thread: new Set(),
  open: new Set(),
  reopen: new Set(),
  down: new Set(),
};

let source: EventSource | null = null;
let opened = false;

function dispatch(channel: Channel, payload?: Payload) {
  subscribers[channel].forEach((cb) => {
    try {
      cb(payload);
    } catch {
      /* ignore subscriber errors */
    }
  });
}

function ensureSource() {
  if (source || typeof window === 'undefined') return;
  source = new EventSource(`${BASE}/api/events`);

  source.onopen = () => {
    dispatch('open');
    if (opened) dispatch('reopen');
    opened = true;
  };
  // The browser retries on its own; onopen fires again on success. CLOSED
  // means it gave up (a non-200 answer, e.g. 401 after a token rotation):
  // the session check then raises the login gate if that is the cause.
  source.onerror = () => {
    dispatch('down');
    if (source?.readyState === EventSource.CLOSED) api.getSession().catch(() => {});
  };

  source.onmessage = (e) => {
    try {
      const data = JSON.parse(e.data) as Payload;
      if ((EVENT_TYPES as readonly string[]).includes(data?.type)) dispatch(data.type as EventType, data);
    } catch {
      /* ignore keepalive / malformed frames */
    }
  };
}

export function subscribe(channel: Channel, cb: Callback): () => void {
  ensureSource();
  subscribers[channel].add(cb);
  return () => {
    subscribers[channel].delete(cb);
  };
}

// Whether the event stream is currently connected (for the status strip).
export function useStreamConnected(): boolean {
  const [up, setUp] = useState(false);
  useEffect(() => {
    if (source?.readyState === EventSource.OPEN) setUp(true);
    const offOpen = subscribe('open', () => setUp(true));
    const offDown = subscribe('down', () => setUp(false));
    return () => {
      offOpen();
      offDown();
    };
  }, []);
  return up;
}
