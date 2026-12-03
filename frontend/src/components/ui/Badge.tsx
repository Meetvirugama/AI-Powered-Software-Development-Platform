import type { HTMLAttributes } from 'react';
import { cn } from '../../lib/utils';

export type BadgeTone = 'neutral' | 'success' | 'warning' | 'danger' | 'signal';

interface BadgeProps extends HTMLAttributes<HTMLSpanElement> {
  tone?: BadgeTone;
}

const TONE_CLASSES: Record<BadgeTone, string> = {
  neutral: 'border-border bg-muted/60 text-muted-foreground',
  success: 'border-emerald-600/25 bg-emerald-500/8 text-emerald-700 dark:text-emerald-400',
  warning: 'border-amber-600/25 bg-amber-500/8 text-amber-700 dark:text-amber-400',
  danger: 'border-destructive/25 bg-destructive/8 text-destructive',
  signal: 'border-signal/35 bg-signal-secondary/70 dark:bg-signal/15 text-orange-800 dark:text-signal-secondary',
};

/**
 * Compact hairline status indicator reserved strictly for semantic execution states.
 */
export function Badge({ tone = 'neutral', className, children, ...props }: BadgeProps) {
  return (
    <span
      className={cn(
        'inline-flex items-center gap-1 rounded-[4px] border px-1.5 py-0.5 text-[11px] font-medium leading-none tabular-nums',
        TONE_CLASSES[tone],
        className
      )}
      {...props}
    >
      {children}
    </span>
  );
}
