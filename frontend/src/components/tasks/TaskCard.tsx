import { memo } from 'react';
import { Link } from 'react-router-dom';
import { ChevronRight, Wrench } from 'lucide-react';
import type { TaskDetailResponse } from '../../types/task';
import { isExecutionActive, TaskStatus } from '../../types/task';
import { TaskStatusBadge } from './TaskStatusBadge';
import { cn } from '../../lib/utils';

export interface TaskCardProps {
  task: TaskDetailResponse;
  className?: string;
}

function formatDate(dateStr: string): string {
  try {
    const d = new Date(dateStr);
    return d.toLocaleDateString(undefined, {
      month: 'short',
      day: 'numeric',
      year: 'numeric',
    });
  } catch {
    return dateStr;
  }
}

function formatRelativeTime(dateStr: string): string {
  try {
    const ms = Date.now() - new Date(dateStr).getTime();
    const minutes = Math.floor(ms / 60000);
    if (minutes < 1) return 'just now';
    if (minutes < 60) return `${minutes}m ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours}h ago`;
    const days = Math.floor(hours / 24);
    return `${days}d ago`;
  } catch {
    return dateStr;
  }
}

export const TaskCard = memo(function TaskCard({ task, className }: TaskCardProps) {
  const reqCount = task.requirements?.length ?? 0;

  const sourceLabel =
    task.source?.type === 'GITHUB_ISSUE'
      ? `Issue #${task.source.issue_number}`
      : task.source?.type === 'BUG_FINDING'
        ? task.source.finding_id || 'Bug Finding'
        : task.source?.type === 'USER_PROMPT'
          ? 'Prompt'
          : null;

  return (
    <div
      data-testid={`task-card-${task.task_id}`}
      className={cn(
        'group relative flex flex-col justify-between min-w-0 rounded-lg border border-border bg-card ci-card-surface p-4 transition-colors hover:border-foreground/20',
        className
      )}
    >
      <div className="min-w-0">
        {/* Plain inline context header instead of multi-pill clutter */}
        <div className="flex flex-wrap items-center justify-between gap-2 mb-2.5">
          <div className="inline-flex items-center gap-1.5 font-mono text-xs text-muted-foreground min-w-0 max-w-[60%]">
            <span className="truncate">{task.repository_id}</span>
            {sourceLabel && (
              <>
                <span aria-hidden="true">·</span>
                <span className="shrink-0">{sourceLabel}</span>
              </>
            )}
          </div>

          <div className="flex items-center gap-2 shrink-0">
            {isExecutionActive(task.status) && (
              <span
                data-testid={`active-execution-badge-${task.task_id}`}
                className="inline-flex items-center gap-1.5 text-[11px] font-mono text-emerald-700 dark:text-emerald-400"
                title="Task execution is active in workspace sandbox"
              >
                <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" aria-hidden="true" />
                <span>{task.status === TaskStatus.EXECUTING ? 'Executing' : task.status.replace(/_/g, ' ')}</span>
              </span>
            )}
            <TaskStatusBadge status={task.status} />
          </div>
        </div>

        <h3 className="text-[15px] font-medium text-foreground tracking-tight break-words [overflow-wrap:anywhere]">
          <Link
            to={`/app/tasks/${task.task_id}`}
            className="hover:underline rounded"
          >
            {task.title}
          </Link>
        </h3>

        {task.description && (
          <p className="mt-1.5 text-[13px] text-muted-foreground line-clamp-2 leading-relaxed [overflow-wrap:anywhere]">
            {task.description}
          </p>
        )}
      </div>

      <div className="mt-4 pt-3 border-t border-border/70 flex flex-wrap items-center justify-between gap-3 text-xs text-muted-foreground">
        <div className="flex items-center gap-2.5 flex-wrap tabular-nums">
          <span title={`${reqCount} requirement(s)`}>
            {reqCount} {reqCount === 1 ? 'req' : 'reqs'}
          </span>
          <span className="text-muted-foreground/40">·</span>
          <span className="font-mono">
            v{task.plan_version}
            {task.approved_plan_version ? ' approved' : ''}
          </span>

          {task.repair_attempts_used > 0 && (
            <>
              <span className="text-muted-foreground/40">·</span>
              <span
                data-testid={`repair-budget-indicator-${task.task_id}`}
                className={cn(
                  'inline-flex items-center gap-1 font-mono',
                  task.repair_attempts_used >= task.repair_attempts_max
                    ? 'text-destructive font-medium'
                    : 'text-amber-700 dark:text-amber-400'
                )}
                title={`Repair attempts: ${task.repair_attempts_used} of ${task.repair_attempts_max}`}
              >
                <Wrench className="h-3 w-3 shrink-0" />
                {task.repair_attempts_used}/{task.repair_attempts_max}
              </span>
            </>
          )}

          <span className="text-muted-foreground/40">·</span>
          <span title={`Created ${formatDate(task.created_at)}`}>
            {formatRelativeTime(task.updated_at || task.created_at)}
          </span>
        </div>

        <Link
          to={`/app/tasks/${task.task_id}`}
          className="inline-flex items-center gap-1 text-xs font-medium text-foreground hover:underline shrink-0"
        >
          View Plan
          <ChevronRight className="h-3.5 w-3.5 transition-transform group-hover:translate-x-0.5" />
        </Link>
      </div>
    </div>
  );
});
