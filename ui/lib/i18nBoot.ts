// Server-safe locale constants (imported by the root layout and lib/i18n).
import * as registry from '@/locales';

export const LOCALE_KEY = 'archbot.locale';

// Inline <head> script: sets <html lang> from the saved choice, else from the
// browser language (matched against the registered codes), else en, before
// first paint.
export const LOCALE_BOOT = `var c=${JSON.stringify(Object.keys(registry))},l;try{l=localStorage.getItem('${LOCALE_KEY}')}catch(e){}if(c.indexOf(l)<0){l='en';for(var i=0;i<c.length;i++)if(navigator.language.toLowerCase().indexOf(c[i])===0)l=c[i]}document.documentElement.lang=l;`;
