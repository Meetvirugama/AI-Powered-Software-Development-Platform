import { memo } from 'react';
import { Link } from 'react-router-dom';
import { ArrowUpRight, FolderGit2, Wrench } from 'lucide-react';
import type { TaskDetailResponse } from '../../types/task';
import { isExecutionActive, TaskStatus } from '../../types/task';
import { TaskStatusBadge } from './TaskStatusBadge';
import { cn } from '../../lib/utils';

export interface TaskCardProps {
  task: TaskDetailResponse;
  className?: string;
  /** Position in the grid, used to stagger the entrance animation. */
  index?: number;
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

export const TaskCard = memo(function TaskCard({ task, className, index = 0 }: TaskCardProps) {
  const reqCount = task.requirements?.length ?? 0;
  const active = isExecutionActive(task.status);

  const sourceLabel =
    task.source?.type === 'GITHUB_ISSUE'
      ? `Issue #${task.source.issue_number}`
      : task.source?.type === 'BUG_FINDING'
        ? task.source.finding_id || 'Bug finding'
        : task.source?.type === 'USER_PROMPT'
          ? 'From prompt'
          : null;

  return (
    <article
      data-testid={`task-card-${task.task_id}`}
      style={{ animationDelay: `${Math.min(index, 8) * 40}ms` }}
      className={cn(
        'ci-rise group relative flex flex-col min-w-0 rounded-lg border border-border bg-card p-4',
        'transition-[border-color,box-shadow,translate] duration-200 ease-out',
        'hover:-translate-y-0.5 hover:border-foreground/20 hover:shadow-[0_10px_24px_-16px_rgb(0_0_0/0.45)]',
        'focus-within:border-foreground/30',
        className
      )}
    >
      {/* Status first, source quietly on the right */}
      <div className="flex items-center justify-between gap-3 mb-3">
        <div className="flex items-center gap-2 min-w-0">
          {active && (
            <span
              data-testid={`active-execution-badge-${task.task_id}`}
              className="relative flex h-2 w-2 shrink-0"
              title="Running in the workspace sandbox"
            >
              <span className="absolute inline-flex h-full w-full rounded-full bg-emerald-500 opacity-60 animate-ping" aria-hidden="true" />
              <span className="relative inline-flex h-2 w-2 rounded-full bg-emerald-500" aria-hidden="true" />
              <span className="sr-only">{task.status === TaskStatus.EXECUTING ? 'Executing' : task.status.replace(/_/g, ' ')}</span>
            </span>
          )}
          <TaskStatusBadge status={task.status} />
        </div>
        <span className="flex min-w-0 items-center gap-1.5 text-xs text-muted-foreground tabular-nums">
          {sourceLabel && <span className="truncate">{sourceLabel}</span>}
          {sourceLabel && <span aria-hidden="true" className="text-muted-foreground/50">·</span>}
          <span className="shrink-0" title={`Created ${formatDate(task.created_at)}`}>
            {formatRelativeTime(task.updated_at || task.created_at)}
          </span>
        </span>
      </div>

      <h3 className="text-[15px] font-semibold leading-snug text-foreground line-clamp-2 [overflow-wrap:anywhere]">
        <Link
          to={`/app/tasks/${task.task_id}`}
          className="rounded-sm outline-none after:absolute after:inset-0 after:rounded-lg after:content-[''] focus-visible:underline"
        >
          {task.title}
        </Link>
      </h3>

      <p className="mt-1.5 flex-1 text-[13px] leading-relaxed text-muted-foreground line-clamp-2 [overflow-wrap:anywhere]">
        {task.description || 'No description'}
      </p>

      <div className="mt-4 flex items-center justify-between gap-3 text-xs text-muted-foreground">
        <div className="flex min-w-0 items-center gap-3 tabular-nums">
          <span className="inline-flex min-w-0 items-center gap-1.5" title="Repository">
            <FolderGit2 className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span className="truncate font-mono">{task.repository_id}</span>
          </span>
          <span title={`${reqCount} requirement(s)`} className="shrink-0">
            {reqCount} {reqCount === 1 ? 'req' : 'reqs'}
          </span>
          <span className="shrink-0" title="Plan version">
            {`v${task.plan_version}${task.approved_plan_version ? ' approved' : ''}`}
          </span>
          {task.repair_attempts_used > 0 && (
            <span
              data-testid={`repair-budget-indicator-${task.task_id}`}
              className={cn(
                'inline-flex shrink-0 items-center gap-1',
                task.repair_attempts_used >= task.repair_attempts_max
                  ? 'text-destructive font-medium'
                  : 'text-amber-700 dark:text-amber-400'
              )}
              title={`Repair attempts: ${task.repair_attempts_used} of ${task.repair_attempts_max}`}
            >
              <Wrench className="h-3 w-3 shrink-0" aria-hidden="true" />
              {task.repair_attempts_used}/{task.repair_attempts_max}
            </span>
          )}
        </div>

        <Link
          to={`/app/tasks/${task.task_id}`}
          tabIndex={-1}
          className="relative z-10 inline-flex shrink-0 items-center gap-0.5 font-medium text-foreground/80 transition-colors hover:text-foreground"
        >
          View plan
          <ArrowUpRight
            className="h-3.5 w-3.5 transition-transform duration-200 group-hover:-translate-y-px group-hover:translate-x-px"
            aria-hidden="true"
          />
        </Link>
      </div>
    </article>
  );
});
