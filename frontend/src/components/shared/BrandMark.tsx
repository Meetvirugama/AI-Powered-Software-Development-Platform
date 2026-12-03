import { useId } from 'react';
import { cn } from '../../lib/utils';

interface BrandMarkProps {
  className?: string;
  size?: number;
}

/** MoonLit geometric crescent mark rendered cleanly across light and dark surfaces. */
export function BrandMark({ className, size = 24 }: BrandMarkProps) {
  const uid = useId();
  const gradientId = `moonlit-crescent-${uid}`;
  const glowId = `moonlit-glint-${uid}`;

  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 32 32"
      fill="none"
      className={cn('shrink-0', className)}
      aria-hidden="true"
    >
      <defs>
        <linearGradient id={gradientId} x1="8" y1="6" x2="23" y2="25" gradientUnits="userSpaceOnUse">
          <stop offset="0%" stopColor="#FFF7ED" />
          <stop offset="60%" stopColor="#FB923C" />
          <stop offset="100%" stopColor="#EA580C" />
        </linearGradient>
        <radialGradient id={glowId} cx="0.5" cy="0.5" r="0.5">
          <stop offset="0%" stopColor="#FFF7ED" stopOpacity="1" />
          <stop offset="50%" stopColor="#FB923C" stopOpacity="0.55" />
          <stop offset="100%" stopColor="#EA580C" stopOpacity="0" />
        </radialGradient>
      </defs>
      <rect width="32" height="32" rx="7" fill="#0A0A0A" />
      <rect x="0.5" y="0.5" width="31" height="31" rx="6.5" stroke="#FFF7ED" strokeOpacity="0.16" />
      <path
        d="M21.8 6.4C14.1 6.7 8.4 11.4 8.4 16.5C8.4 21.8 14.3 25.9 22.8 24.9C16.6 23.6 13.4 20.1 13.4 15.8C13.4 11.4 16.5 7.9 21.8 6.4Z"
        fill={`url(#${gradientId})`}
      />
      <circle cx="21.2" cy="24.2" r="2.6" fill={`url(#${glowId})`} />
      <path
        d="M21.2 22.3L21.55 23.85L23.1 24.2L21.55 24.55L21.2 26.1L20.85 24.55L19.3 24.2L20.85 23.85Z"
        fill="#FFF7ED"
      />
    </svg>
  );
}
