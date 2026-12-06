import * as React from 'react';
import { cn } from '@/lib/utils';

// Panel shell: white card, hairline border, titled header. Higher-level
// `Panel` (ui.tsx) composes these; use them directly only for custom headers.

export function Card({ className, ...props }: React.HTMLAttributes<HTMLDivElement>) {
  return <div className={cn('min-w-0 rounded-lg border border-border bg-surface', className)} {...props} />;
}

export function CardHeader({
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement>) {
  return (
    <div
      className={cn(
        'flex min-h-11 items-center justify-between gap-3 rounded-t-lg border-b border-border px-4 py-2',
        className
      )}
      {...props}
    />
  );
}

export function CardTitle({
  className,
  ...props
}: React.HTMLAttributes<HTMLHeadingElement>) {
  return (
    <h3
      className={cn('flex min-w-0 items-center gap-2 text-[13px] font-semibold text-text', className)}
      {...props}
    />
  );
}
