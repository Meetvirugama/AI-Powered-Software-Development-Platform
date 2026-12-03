import { History, X } from 'lucide-react';
import type { TaskEvent } from '../../types/task';
import { ExecutionTimeline } from '../tasks/ExecutionTimeline';

export interface TaskStudioActivityDrawerProps {
  open: boolean;
  onClose: () => void;
  activeTaskId: string | null;
  events: TaskEvent[];
}

export function TaskStudioActivityDrawer({
  open,
  onClose,
  activeTaskId,
  events,
}: TaskStudioActivityDrawerProps) {
  if (!open) return null;

  return (
    <>
      <div
        className="absolute inset-0 z-30 bg-background/80 backdrop-blur-sm lg:hidden"
        aria-hidden="true"
        onClick={onClose}
      />
      <aside
        aria-label="Activity Feed"
        className="absolute inset-y-0 right-0 z-40 w-full max-w-xs sm:w-80 shrink-0 border-l border-border bg-card flex flex-col min-h-0 lg:static lg:z-auto lg:bg-card/50"
      >
        <div className="p-3 border-b border-border flex items-center justify-between">
          <div className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
            <History className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
            <span>Activity Feed</span>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-md text-muted-foreground hover:text-foreground hover:bg-accent cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            aria-label="Close activity feed"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>

        <div className="flex-1 min-h-0 overflow-y-auto p-3">
          {activeTaskId ? (
            <ExecutionTimeline taskId={activeTaskId} events={events} />
          ) : (
            <div className="p-6 text-center text-xs text-muted-foreground">
              Select a task to inspect timeline.
            </div>
          )}
        </div>
      </aside>
    </>
  );
}
