import type { ButtonHTMLAttributes, Ref } from 'react';
import { Loader2 } from 'lucide-react';
import { cn } from '../../lib/utils';

export type ButtonVariant = 'cta' | 'primary' | 'secondary' | 'ghost' | 'destructive';
export type ButtonSize = 'sm' | 'md' | 'lg' | 'icon';

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  size?: ButtonSize;
  isLoading?: boolean;
  ref?: Ref<HTMLButtonElement>;
}

const VARIANT_CLASSES: Record<ButtonVariant, string> = {
  cta: 'bg-cta text-cta-foreground border border-cta shadow-[0_1px_0_rgb(255_255_255/0.18)_inset,0_1px_2px_rgb(0_0_0/0.18)] hover:brightness-[0.94] hover:shadow-[0_1px_0_rgb(255_255_255/0.18)_inset,0_4px_12px_-4px_hsl(var(--cta)/0.55)]',
  primary: 'bg-primary text-primary-foreground border border-primary shadow-[0_1px_2px_rgb(0_0_0/0.15)] hover:opacity-90',
  secondary: 'bg-card text-foreground border border-border shadow-[0_1px_2px_rgb(0_0_0/0.05)] hover:bg-accent hover:border-foreground/20',
  ghost: 'bg-transparent text-muted-foreground border border-transparent hover:text-foreground hover:bg-accent/70',
  destructive: 'bg-background text-destructive border border-border hover:bg-destructive/10 hover:border-destructive/40',
};

const SIZE_CLASSES: Record<ButtonSize, string> = {
  sm: 'h-7 px-2.5 text-xs gap-1.5 rounded-md',
  md: 'h-9 px-3.5 text-[13px] gap-2 rounded-md',
  lg: 'min-h-[44px] px-5 text-[15px] gap-2.5 rounded-md',
  icon: 'h-8 w-8 p-0 rounded-md',
};

/**
 * Shared accessible button. Flat, no hover lift; slight press settle.
 */
export function Button({
  variant = 'secondary',
  size = 'md',
  isLoading = false,
  disabled,
  className,
  children,
  type = 'button',
  ref,
  ...props
}: ButtonProps) {
  return (
    <button
      ref={ref}
      type={type}
      disabled={disabled || isLoading}
      aria-busy={isLoading || undefined}
      className={cn(
        'inline-flex items-center justify-center font-medium whitespace-nowrap select-none cursor-pointer',
        'transition-[background-color,border-color,color,opacity,box-shadow,filter,scale] duration-150 ease-[cubic-bezier(.2,.8,.2,1)]',
        'active:scale-[0.97] [&_svg]:transition-transform [&_svg]:duration-150',
        'disabled:opacity-45 disabled:pointer-events-none disabled:active:scale-100',
        'focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring',
        VARIANT_CLASSES[variant],
        SIZE_CLASSES[size],
        className
      )}
      {...props}
    >
      {isLoading && <Loader2 className="h-3.5 w-3.5 animate-spin shrink-0" aria-hidden="true" />}
      {children}
    </button>
  );
}
