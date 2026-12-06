'use client';

import { createContext, Fragment, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import type { Key } from '@/locales/en';
import * as registry from '@/locales';
import { LOCALE_KEY } from './i18nBoot';

// In-house i18n: typed flat dictionaries (locales/), `{name}` interpolation,
// plurals through Intl.PluralRules (`key.one` / `key.other` + a `count`
// param) and Intl-based formatting. The active locale is also kept at module
// level so plain helpers (lib/utils.ts) format without a hook. The provider
// renders nothing until the locale is resolved (no flash of the wrong
// language) and remounts the tree on a switch so every cached string updates.

// Every language comes from the registry (locales/index.ts).
export type Locale = keyof typeof registry;
export const DICTS: Record<string, Record<string, string>> = registry;
export const LOCALES = Object.keys(DICTS) as Locale[];
const INTL = (l: string) => DICTS[l]['locale.intl'];

let active: Locale = 'en';

// Plural variants collapse onto their base key (`runs.one` -> `runs`).
type Base<K extends string> = K extends `${infer B}.${'one' | 'other'}` ? B : K;
export type TKey = Base<Key>;
export type Params = Record<string, string | number>;

export function translate(key: TKey, params?: Params): string {
  const dict = DICTS[active];
  let raw: string | undefined;
  if (typeof params?.count === 'number') {
    const rule = new Intl.PluralRules(INTL(active)).select(params.count);
    raw = dict[`${key}.${rule}`] ?? dict[`${key}.other`];
  }
  raw ??= dict[key];
  if (raw === undefined) return key;
  return params ? raw.replace(/\{(\w+)\}/g, (m, n: string) => String(params[n] ?? m)) : raw;
}

// Label of a known enum value (`prefix.value`, matched case-insensitively);
// unknown values show as-is.
export function tEnum(prefix: string, value: string): string {
  const dict = DICTS[active];
  return dict[`${prefix}.${value}`] ?? dict[`${prefix}.${value.toLowerCase()}`] ?? value;
}

export const intlLocale = (): string => INTL(active);

const formatters = new Map<string, Intl.NumberFormat>();

export function formatNumber(n: number, opts: Intl.NumberFormatOptions = {}): string {
  const k = intlLocale() + JSON.stringify(opts);
  let f = formatters.get(k);
  if (!f) formatters.set(k, (f = new Intl.NumberFormat(intlLocale(), opts)));
  return f.format(n);
}

type Ctx = { locale: Locale; setLocale: (l: Locale) => void };
const I18nContext = createContext<Ctx>({ locale: 'en', setLocale: () => {} });

export function I18nProvider({ children }: { children: React.ReactNode }) {
  const [locale, setState] = useState<Locale>('en');
  const [ready, setReady] = useState(false);
  active = locale;

  // The boot script (lib/i18nBoot.ts) already resolved <html lang>.
  useEffect(() => {
    const lang = document.documentElement.lang as Locale;
    setState(lang in DICTS ? lang : 'en');
    setReady(true);
  }, []);

  const setLocale = useCallback((l: Locale) => {
    setState(l);
    document.documentElement.lang = l;
    try {
      localStorage.setItem(LOCALE_KEY, l);
    } catch {
      /* storage unavailable — the choice still applies for this page */
    }
  }, []);

  const value = useMemo(() => ({ locale, setLocale }), [locale, setLocale]);
  return (
    <I18nContext.Provider value={value}>
      {ready && <Fragment key={locale}>{children}</Fragment>}
    </I18nContext.Provider>
  );
}

export const useLocale = () => useContext(I18nContext);

// Subscribes the component to locale changes and returns `t`.
export function useT(): typeof translate {
  useContext(I18nContext);
  return translate;
}
