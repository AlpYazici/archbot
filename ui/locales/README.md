# Adding a UI language

1. Copy `en.ts` to `<code>.ts` (e.g. `de.ts`). Rename the export to the code
   and type it like `tr.ts` (`import type { Key } from './en'` and
   `export const de: Record<Key, string> = { … }`).
2. Translate the values (keep the keys and `{param}` placeholders).
3. Set `"locale.name"` (the language's own name, shown in the picker) and
   `"locale.intl"` (the Intl tag, e.g. `de-DE`).
4. Add one line to `index.ts`: `export { de } from './de';`
5. Build (`docker build --target ui .`). The type check reports every missing
   or extra key.

`en.ts` is the key set and the fallback; the picker, the boot script and the
Intl formatting all derive from `index.ts`.
