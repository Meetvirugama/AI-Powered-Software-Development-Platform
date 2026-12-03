import { cn } from '../../lib/utils';

interface BrandMarkProps {
  className?: string;
  size?: number;
}

/** MoonLit mark: a flat vermilion crescent on an ink tile. No gradients, no glints. */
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
      <rect width="32" height="32" rx="7" fill="#15130F" />
      <path
        d="M21.8 6.4C14.1 6.7 8.4 11.4 8.4 16.5C8.4 21.8 14.3 25.9 22.8 24.9C16.6 23.6 13.4 20.1 13.4 15.8C13.4 11.4 16.5 7.9 21.8 6.4Z"
        fill="#FF5A36"
      />
    </svg>
  );
}
