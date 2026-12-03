import { Toaster as SonnerToaster } from 'sonner';
import { useAppStore } from '../../stores/useAppStore';

/**
 * Global bottom-right notification stack wired cleanly to the active monochrome theme.
 */
export function Toaster() {
  const resolvedTheme = useAppStore((state) => state.resolvedTheme);

  return (
    <SonnerToaster
      theme={resolvedTheme}
      position="bottom-right"
      closeButton
      visibleToasts={4}
      toastOptions={{
        classNames: {
          toast:
            'font-sans bg-popover text-popover-foreground border border-border shadow-lg rounded-lg text-xs',
          title: 'font-medium text-foreground',
          description: 'text-muted-foreground text-[11px]',
          actionButton:
            'bg-cta text-cta-foreground font-medium rounded px-2.5 py-1 text-[11px]',
          cancelButton:
            'bg-muted text-muted-foreground rounded px-2 py-1 text-[11px]',
          closeButton:
            'bg-background border border-border text-muted-foreground hover:text-foreground',
        },
      }}
    />
  );
}
