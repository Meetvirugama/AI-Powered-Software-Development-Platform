import { Moon, Sun } from 'lucide-react';
import { useAppStore } from '../../stores/useAppStore';
import { cn } from '../../lib/utils';

interface ThemeToggleProps {
  className?: string;
  showLabel?: boolean;
}

export function ThemeToggle({ className, showLabel = false }: ThemeToggleProps) {
  const resolvedTheme = useAppStore((state) => state.resolvedTheme);
  const toggleTheme = useAppStore((state) => state.toggleTheme);
  const isDark = resolvedTheme === 'dark';

  return (
    <button
      type="button"
      onClick={toggleTheme}
      aria-label={isDark ? 'Switch to light mode' : 'Switch to dark mode'}
      title={isDark ? 'Switch to light mode' : 'Switch to dark mode'}
      className={cn(
        'inline-flex items-center justify-center gap-1.5 rounded-md text-muted-foreground hover:text-foreground hover:bg-accent active:scale-[0.98] transition-colors cursor-pointer',
        showLabel
          ? 'min-h-[44px] sm:min-h-0 sm:h-8 px-3 sm:px-2.5 border border-border bg-background text-[13px] font-medium'
          : 'h-8 w-8',
        className
      )}
    >
      {isDark ? <Sun className="h-3.5 w-3.5" /> : <Moon className="h-3.5 w-3.5" />}
      {showLabel && <span>{isDark ? 'Light' : 'Dark'}</span>}
    </button>
  );
}
