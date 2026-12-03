import { cn } from '../../lib/utils';

interface BrandMarkProps {
  className?: string;
  size?: number;
}

/** Crisp geometric code-bracket brand glyph shared across login and app shell headers. */
export function BrandMark({ className, size = 24 }: BrandMarkProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 32 32"
      fill="none"
      className={cn('shrink-0', className)}
      aria-hidden="true"
    >
      <rect width="32" height="32" rx="7" className="fill-card stroke-border" />
      <path
        d="M12.25 10.5L7.25 16L12.25 21.5"
        stroke="currentColor"
        strokeWidth="2.2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <path
        d="M19.75 10.5L24.75 16L19.75 21.5"
        stroke="hsl(var(--cta))"
        strokeWidth="2.2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <line
        x1="17.2"
        y1="9.5"
        x2="14.8"
        y2="22.5"
        stroke="hsl(var(--signal))"
        strokeWidth="1.9"
        strokeLinecap="round"
      />
    </svg>
  );
}
