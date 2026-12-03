import { cn } from '../../lib/utils';

interface BrandMarkProps {
  className?: string;
  size?: number;
}

/** MoonLit mark: a vermilion crescent inside a soft round ink disc. */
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
      <circle cx="16" cy="16" r="16" fill="#15130F" />
      <path
        d="M19.6 8.2C14.6 8.6 11 12 11 16.1C11 20.3 14.8 23.6 20.4 23.2C16.6 22.1 14.6 19.4 14.6 16C14.6 12.6 16.5 9.6 19.6 8.2Z"
        fill="#FF5A36"
      />
    </svg>
  );
}
