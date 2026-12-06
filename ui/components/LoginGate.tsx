'use client';

import { useEffect, useState } from 'react';
import { Button } from '@/components/ui/button';
import { ErrorBanner, Panel } from '@/components/ui';
import { api, UNAUTHORIZED } from '@/lib/api';
import { useT } from '@/lib/i18n';

// The app, or a one-field login when the API answers 401 (ARCHBOT_API_TOKEN
// is set and this browser has no session). The session is an HttpOnly
// cookie, so the event stream carries it too; the reload after login starts
// every fetch and the stream afresh.
export function LoginGate({ children }: { children: React.ReactNode }) {
  const [state, setState] = useState<'checking' | 'open' | 'login'>('checking');

  useEffect(() => {
    const onUnauthorized = () => setState('login');
    window.addEventListener(UNAUTHORIZED, onUnauthorized);
    api.getSession().then(
      () => setState('open'),
      // A 401 already switched to login; any other failure is the app's to show.
      () => setState((s) => (s === 'login' ? s : 'open'))
    );
    return () => window.removeEventListener(UNAUTHORIZED, onUnauthorized);
  }, []);

  if (state === 'checking') return null;
  return state === 'login' ? <Login /> : <>{children}</>;
}

function Login() {
  const t = useT();
  const [token, setToken] = useState('');
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setFailed(false);
    try {
      await api.login(token);
      window.location.reload();
    } catch {
      setFailed(true);
      setBusy(false);
    }
  };

  return (
    <main className="flex min-h-screen items-center justify-center px-4">
      <Panel title={t('login.title')} className="w-full max-w-sm">
        <form onSubmit={submit} className="flex flex-col gap-3 p-4">
          <label className="flex flex-col gap-1">
            <span className="label">{t('login.token')}</span>
            <input
              className="input"
              type="password"
              autoFocus
              autoComplete="current-password"
              value={token}
              onChange={(e) => setToken(e.target.value)}
            />
          </label>
          <p className="text-[12px] text-muted">{t('login.hint')}</p>
          {failed && <ErrorBanner message={t('login.failed')} compact />}
          <Button type="submit" disabled={!token || busy}>
            {t(busy ? 'login.signingIn' : 'login.submit')}
          </Button>
        </form>
      </Panel>
    </main>
  );
}
