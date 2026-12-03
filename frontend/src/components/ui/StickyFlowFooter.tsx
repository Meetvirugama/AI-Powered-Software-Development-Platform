import type { ReactNode } from 'react';
import { cn } from '../../lib/utils';

interface StickyFlowFooterProps {
  left?: ReactNode;
  right: ReactNode;
  className?: string;
}

/**
 * Sticky bottom workflow footer placing secondary/cancel controls left and primary progression right.
 */
export function StickyFlowFooter({ left, right, className }: StickyFlowFooterProps) {
  return (
    <div
      className={cn(
        'sticky bottom-0 z-10 flex flex-wrap items-center justify-between gap-3 border-t border-border bg-background/95 backdrop-blur-sm px-4 py-3',
        'pb-[max(0.75rem,env(safe-area-inset-bottom))]',
        className
      )}
    >
      <div className="flex flex-wrap items-center gap-2">{left}</div>
      <div className="ml-auto flex flex-wrap items-center gap-2">{right}</div>
    </div>
  );
}
