import type { ReactNode } from 'react';
import { motion } from 'motion/react';

export interface DirectionalStepContentProps {
  stepKey: string | number;
  /** Positive slides incoming step in from the right; negative slides from the left. */
  direction: number;
  className?: string;
  children: ReactNode;
}

/**
 * Slides stepped views in along the direction of travel using transform and opacity only.
 */
export function DirectionalStepContent({
  stepKey,
  direction,
  className,
  children,
}: DirectionalStepContentProps) {
  const offsetX = direction >= 0 ? 20 : -20;

  return (
    <motion.div
      key={stepKey}
      initial={{ opacity: 0, x: offsetX }}
      animate={{ opacity: 1, x: 0 }}
      transition={{ duration: 0.18, ease: [0.22, 1, 0.36, 1] }}
      className={className}
    >
      {children}
    </motion.div>
  );
}
