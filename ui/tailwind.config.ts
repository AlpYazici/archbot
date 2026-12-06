import type { Config } from 'tailwindcss';

// Token colors are RGB channels (globals.css) so opacity modifiers work.
const c = (name: string) => `rgb(var(--${name}) / <alpha-value>)`;

// Semantic tone: `text-success` / `bg-success-soft` etc.
const tone = (name: string) => ({ DEFAULT: c(name), soft: c(`${name}-soft`) });

const config: Config = {
  content: [
    './app/**/*.{ts,tsx}',
    './components/**/*.{ts,tsx}',
    './lib/**/*.{ts,tsx}',
  ],
  theme: {
    borderRadius: {
      none: '0',
      sm: '3px',
      DEFAULT: '4px',
      md: '6px',
      lg: '8px',
      full: '9999px',
    },
    extend: {
      colors: {
        bg: c('bg'),
        surface: c('surface'),
        'surface-2': c('surface-2'),
        border: c('border'),
        'border-strong': c('border-strong'),
        text: c('text'),
        muted: c('muted'),
        subtle: c('subtle'),
        accent: { ...tone('accent'), fill: c('accent-fill'), fg: c('accent-fg') },
        success: tone('success'),
        warning: tone('warning'),
        danger: tone('danger'),
        info: tone('info'),
      },
      // Elevation only for floating layers (modal) and chips.
      boxShadow: {
        sm: '0 1px 2px rgb(0 0 0 / 0.06)',
        lg: '0 12px 32px -8px rgb(0 0 0 / 0.18)',
      },
      fontFamily: {
        sans: ['var(--font-geist-sans)', 'Inter', 'system-ui', 'sans-serif'],
        mono: ['var(--font-geist-mono)', 'JetBrains Mono', 'ui-monospace', 'SFMono-Regular', 'Menlo', 'monospace'],
      },
      transitionDuration: {
        DEFAULT: '100ms',
      },
    },
  },
  plugins: [],
};

export default config;
