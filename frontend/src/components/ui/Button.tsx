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
  cta: 'bg-cta text-cta-foreground border border-cta hover:opacity-90',
  primary: 'bg-primary text-primary-foreground border border-primary hover:opacity-90',
  secondary: 'bg-background text-foreground border border-border hover:bg-accent',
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
 * Shared accessible button implementing crisp 1px step on hover and tactile press settlement.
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
        'transition-[background-color,border-color,color,opacity,transform] duration-150 ease-[cubic-bezier(.2,.8,.2,1)]',
        'hover:-translate-y-px active:translate-y-px active:scale-[0.985]',
        'disabled:opacity-45 disabled:pointer-events-none disabled:hover:translate-y-0 disabled:active:translate-y-0 disabled:active:scale-100',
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
