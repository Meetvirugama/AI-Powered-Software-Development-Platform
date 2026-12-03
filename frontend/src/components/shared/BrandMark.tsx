import { cn } from '../../lib/utils';

interface BrandMarkProps {
  className?: string;
  size?: number;
}

/** Minimal geometric vertex mark avoiding cliché developer-tool angle brackets. */
export function BrandMark({ className, size = 22 }: BrandMarkProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 32 32"
      fill="none"
      className={cn('shrink-0', className)}
      aria-hidden="true"
    >
      <rect width="32" height="32" rx="6" className="fill-card stroke-border" />
      <rect x="8.5" y="8.5" width="15" height="15" rx="2" stroke="currentColor" strokeWidth="2" />
      <rect x="18.5" y="18.5" width="5" height="5" fill="hsl(var(--cta))" />
    </svg>
  );
}
