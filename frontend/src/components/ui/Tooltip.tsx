import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import {
  TOOLTIP_FIRST_OPEN_DELAY_MS,
  isTooltipGroupWarm,
  markTooltipGroupWarm,
  scheduleTooltipGroupCooldown,
} from '../../lib/tooltipWarmup';
import { cn } from '../../lib/utils';

export type TooltipSide = 'top' | 'bottom' | 'left' | 'right';

export interface TooltipProps {
  content: string;
  children: ReactNode;
  side?: TooltipSide;
  disabled?: boolean;
  className?: string;
}

const POSITION_CLASSES: Record<TooltipSide, string> = {
  right: 'left-full top-1/2 ml-2 -translate-y-1/2',
  left: 'right-full top-1/2 mr-2 -translate-y-1/2',
  top: 'bottom-full left-1/2 mb-2 -translate-x-1/2',
  bottom: 'top-full left-1/2 mt-2 -translate-x-1/2',
};

const ORIGIN_CLASSES: Record<TooltipSide, string> = {
  right: 'origin-left',
  left: 'origin-right',
  top: 'origin-bottom',
  bottom: 'origin-top',
};

/**
 * Warm-up tooltip: delays only the initial hover; sibling tooltips open immediately while warm.
 */
export function Tooltip({
  content,
  children,
  side = 'right',
  disabled = false,
  className,
}: TooltipProps) {
  const [open, setOpen] = useState(false);
  const openTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const tooltipId = useId();

  const clearOpenTimer = useCallback(() => {
    if (openTimerRef.current !== null) {
      clearTimeout(openTimerRef.current);
      openTimerRef.current = null;
    }
  }, []);

  const handleOpen = useCallback(() => {
    if (disabled) return;
    clearOpenTimer();
    if (isTooltipGroupWarm()) {
      markTooltipGroupWarm();
      setOpen(true);
      return;
    }
    openTimerRef.current = setTimeout(() => {
      openTimerRef.current = null;
      markTooltipGroupWarm();
      setOpen(true);
    }, TOOLTIP_FIRST_OPEN_DELAY_MS);
  }, [disabled, clearOpenTimer]);

  const handleClose = useCallback(() => {
    clearOpenTimer();
    if (open) {
      scheduleTooltipGroupCooldown();
    }
    setOpen(false);
  }, [clearOpenTimer, open]);

  useEffect(() => clearOpenTimer, [clearOpenTimer]);

  if (disabled) {
    return <>{children}</>;
  }

  return (
    <span
      className={cn('relative inline-flex items-center', className)}
      onPointerEnter={handleOpen}
      onPointerLeave={handleClose}
      onFocus={handleOpen}
      onBlur={handleClose}
    >
      {children}
      <AnimatePresence>
        {open && (
          <motion.span
            id={tooltipId}
            role="tooltip"
            initial={{ opacity: 0, scale: 0.97 }}
            animate={{ opacity: 1, scale: 1 }}
            exit={{ opacity: 0, scale: 0.97 }}
            transition={{ duration: 0.12, ease: [0.22, 1, 0.36, 1] }}
            className={cn(
              'pointer-events-none absolute z-50 whitespace-nowrap rounded-md border border-border bg-popover px-2 py-1 text-[11px] font-medium text-popover-foreground shadow-md',
              POSITION_CLASSES[side],
              ORIGIN_CLASSES[side]
            )}
          >
            {content}
          </motion.span>
        )}
      </AnimatePresence>
    </span>
  );
}
