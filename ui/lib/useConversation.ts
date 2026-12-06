'use client';

import { useEffect, useRef, useState } from 'react';
import { MESSAGE_PAGE, type Message } from './api';
import { subscribe } from './events';
import { errorMessage } from './utils';

// A conversation (a job's or an assistant thread's), pure SSE: the stored
// messages on mount, then every SSE `message` whose row `belongs` here, and
// on each (re)connect a catch-up from the last id seen (`load(after)`), so a
// gap in the stream loses nothing. A row that comes again (an action whose
// status changed) replaces the one with its id. A null key stays idle.
export type ConversationState = { messages: Message[]; error: string | null; loading: boolean };

export function useConversation(
  key: string | null,
  load: (after: number) => Promise<Message[]>,
  belongs: (m: Message) => boolean,
  fallback: string
): ConversationState {
  const [messages, setMessages] = useState<Message[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const last = useRef(0);
  // The latest callbacks, without re-subscribing on every render.
  const fns = useRef({ load, belongs });
  fns.current = { load, belongs };

  useEffect(() => {
    if (!key) return;
    let alive = true;
    last.current = 0;
    setMessages([]);
    setError(null);
    setLoading(true);

    const merge = (rows: Message[]) => {
      if (!alive || rows.length === 0) return;
      last.current = Math.max(last.current, ...rows.map((m) => m.id));
      setMessages((prev) => {
        const byId = new Map(prev.map((m) => [m.id, m]));
        for (const m of rows) byId.set(m.id, m);
        return Array.from(byId.values()).sort((a, b) => a.id - b.id);
      });
    };
    // Pages until a short one: everything after the last id seen.
    const catchUp = async () => {
      try {
        for (;;) {
          const page = await fns.current.load(last.current);
          merge(page);
          if (page.length < MESSAGE_PAGE) break;
        }
        if (alive) setError(null);
      } catch (e) {
        if (alive) setError(errorMessage(e, fallback));
      } finally {
        if (alive) setLoading(false);
      }
    };

    catchUp();
    const offOpen = subscribe('reopen', catchUp);
    const offMessage = subscribe('message', (p) => {
      const m = (p as { message?: Message } | undefined)?.message;
      if (m && fns.current.belongs(m)) merge([m]);
    });
    return () => {
      alive = false;
      offOpen();
      offMessage();
    };
    // `load` / `belongs` are read through the ref; a new key starts afresh.
  }, [key, fallback]);

  return { messages, error, loading };
}
