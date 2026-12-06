import type { Metadata } from 'next';
import { GeistSans } from 'geist/font/sans';
import { GeistMono } from 'geist/font/mono';
import { LoginGate } from '@/components/LoginGate';
import { I18nProvider } from '@/lib/i18n';
import { LOCALE_BOOT } from '@/lib/i18nBoot';
import './globals.css';

export const metadata: Metadata = {
  title: 'archbot',
  description: 'Operations console for archbot.',
  icons: { icon: '/icon.svg' },
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="en" className={`${GeistSans.variable} ${GeistMono.variable}`} suppressHydrationWarning>
      <head>
        {/* Applies the saved language before first paint (no flash). */}
        <script dangerouslySetInnerHTML={{ __html: LOCALE_BOOT }} />
      </head>
      <body className="font-sans">
        <I18nProvider>
          <LoginGate>{children}</LoginGate>
        </I18nProvider>
      </body>
    </html>
  );
}
