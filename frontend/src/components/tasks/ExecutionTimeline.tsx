import type { ReactNode } from 'react';
import {
  CircleDot,
  Brain,
  RefreshCw,
  CheckCircle2,
  XCircle,
  FolderGit2,
  Play,
  Pause,
  TestTube2,
  Wrench,
  ShieldCheck,
  ShieldAlert,
  Send,
  UploadCloud,
  GitPullRequest,
  AlertTriangle,
  Slash,
  Clock,
  Activity,
  GitBranch,
  GitCommit,
  Terminal,
} from 'lucide-react';
import { useTaskEvents } from '../../hooks/useTasks';
import type { TaskEvent } from '../../types/task';
import { LoadingSpinner } from '../shared/LoadingSpinner';
import { ErrorMessage } from '../shared/ErrorMessage';
import { cn } from '../../lib/utils';

export interface ExecutionTimelineProps {
  taskId: string;
  events?: TaskEvent[];
  className?: string;
}

function formatDate(dateStr: string): string {
  try {
    return new Date(dateStr).toLocaleString(undefined, {
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
  } catch {
    return dateStr;
  }
}

function getEventIcon(eventType: string): { icon: ReactNode; bgClass: string; textClass: string } {
  switch (eventType) {
    case 'TASK_CREATED':
      return {
        icon: <CircleDot className="h-3.5 w-3.5" />,
        bgClass: 'bg-slate-500/10 border-slate-500/20',
        textClass: 'text-slate-700 dark:text-slate-400',
      };
    case 'PLAN_GENERATED':
      return {
        icon: <Brain className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-orange-700 dark:text-signal-secondary',
      };
    case 'PLAN_REVISED':
      return {
        icon: <RefreshCw className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-orange-700 dark:text-signal-secondary',
      };
    case 'PLAN_APPROVED':
      return {
        icon: <CheckCircle2 className="h-3.5 w-3.5" />,
        bgClass: 'bg-emerald-500/10 border-emerald-500/20',
        textClass: 'text-emerald-700 dark:text-emerald-400',
      };
    case 'PLAN_REJECTED':
      return {
        icon: <XCircle className="h-3.5 w-3.5" />,
        bgClass: 'bg-rose-500/10 border-rose-500/20',
        textClass: 'text-rose-700 dark:text-rose-400',
      };
    case 'WORKSPACE_SETUP':
    case 'WORKSPACE_ALLOCATED':
    case 'WORKSPACE_CREATED':
      return {
        icon: <FolderGit2 className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-orange-700 dark:text-signal-secondary',
      };
    case 'WORKSPACE_CREATION_FAILED':
      return {
        icon: <AlertTriangle className="h-3.5 w-3.5" />,
        bgClass: 'bg-red-500/10 border-red-500/20',
        textClass: 'text-red-700 dark:text-red-400',
      };
    case 'BASE_REVISION_VERIFIED':
      return {
        icon: <GitCommit className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-orange-700 dark:text-signal-secondary',
      };
    case 'BRANCH_SETUP':
      return {
        icon: <GitBranch className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-orange-700 dark:text-signal-secondary',
      };
    case 'EXECUTION_STARTED':
    case 'EXECUTING':
    case 'CODE_MODIFICATION':
      return {
        icon: <Play className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-orange-700 dark:text-signal-secondary',
      };
    case 'EXECUTION_PAUSED':
      return {
        icon: <Pause className="h-3.5 w-3.5" />,
        bgClass: 'bg-amber-500/10 border-amber-500/20',
        textClass: 'text-amber-700 dark:text-amber-400',
      };
    case 'EXECUTION_RESUMED':
      return {
        icon: <Play className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-orange-700 dark:text-signal-secondary',
      };
    case 'EXECUTION_STOPPED':
      return {
        icon: <Slash className="h-3.5 w-3.5" />,
        bgClass: 'bg-zinc-500/10 border-zinc-500/20',
        textClass: 'text-zinc-700 dark:text-zinc-400',
      };
    case 'EXECUTION_BLOCKED':
      return {
        icon: <ShieldAlert className="h-3.5 w-3.5" />,
        bgClass: 'bg-amber-500/10 border-amber-500/20',
        textClass: 'text-amber-700 dark:text-amber-400',
      };
    case 'EXECUTION_TIMED_OUT':
    case 'TEST_TIMEOUT':
      return {
        icon: <Clock className="h-3.5 w-3.5" />,
        bgClass: 'bg-orange-500/10 border-orange-500/20',
        textClass: 'text-orange-700 dark:text-orange-400',
      };
    case 'TOOL_INVOCATION':
      return {
        icon: <Terminal className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-foreground',
      };
    case 'TESTS_STARTED':
    case 'TESTING':
    case 'TESTS_EXECUTED':
      return {
        icon: <TestTube2 className="h-3.5 w-3.5" />,
        bgClass: 'bg-cyan-500/10 border-cyan-500/20',
        textClass: 'text-cyan-700 dark:text-cyan-400',
      };
    case 'TESTS_PASSED':
      return {
        icon: <CheckCircle2 className="h-3.5 w-3.5" />,
        bgClass: 'bg-emerald-500/10 border-emerald-500/20',
        textClass: 'text-emerald-700 dark:text-emerald-400',
      };
    case 'TESTS_FAILED':
      return {
        icon: <XCircle className="h-3.5 w-3.5" />,
        bgClass: 'bg-rose-500/10 border-rose-500/20',
        textClass: 'text-rose-700 dark:text-rose-400',
      };
    case 'TEST_INFRASTRUCTURE_FAILURE':
      return {
        icon: <AlertTriangle className="h-3.5 w-3.5" />,
        bgClass: 'bg-amber-500/10 border-amber-500/20',
        textClass: 'text-amber-700 dark:text-amber-400',
      };
    case 'REPAIRING':
    case 'REPAIR_ATTEMPT':
    case 'REPAIR_ATTEMPT_STARTED':
    case 'REPAIR_ATTEMPT_COMPLETED':
      return {
        icon: <Wrench className="h-3.5 w-3.5" />,
        bgClass: 'bg-orange-500/10 border-orange-500/20',
        textClass: 'text-orange-700 dark:text-orange-400',
      };
    case 'RETRY_BUDGET_EXHAUSTED':
      return {
        icon: <ShieldAlert className="h-3.5 w-3.5" />,
        bgClass: 'bg-rose-500/10 border-rose-500/20',
        textClass: 'text-rose-700 dark:text-rose-400',
      };
    case 'TASK_CANCELLED':
    case 'CANCELLED':
      return {
        icon: <Slash className="h-3.5 w-3.5" />,
        bgClass: 'bg-zinc-500/10 border-zinc-500/20',
        textClass: 'text-zinc-700 dark:text-zinc-400',
      };
    case 'DIFF_INSPECTED':
    case 'DIFF_VALIDATED':
      return {
        icon: <GitCommit className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-orange-700 dark:text-signal-secondary',
      };
    case 'DIFF_VALIDATION_FAILED':
      return {
        icon: <AlertTriangle className="h-3.5 w-3.5" />,
        bgClass: 'bg-rose-500/10 border-rose-500/20',
        textClass: 'text-rose-700 dark:text-rose-400',
      };
    case 'CHANGES_COMMITTED':
      return {
        icon: <GitCommit className="h-3.5 w-3.5" />,
        bgClass: 'bg-emerald-500/10 border-emerald-500/20',
        textClass: 'text-emerald-700 dark:text-emerald-400',
      };
    case 'BRANCH_PUSHED':
      return {
        icon: <GitBranch className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-orange-700 dark:text-signal-secondary',
      };
    case 'VERIFYING':
    case 'VERIFICATION_STARTED':
      return {
        icon: <ShieldCheck className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-orange-700 dark:text-signal-secondary',
      };
    case 'VERIFICATION_COMPLETED':
    case 'VERIFICATION_PASSED':
      return {
        icon: <ShieldCheck className="h-3.5 w-3.5" />,
        bgClass: 'bg-emerald-500/10 border-emerald-500/20',
        textClass: 'text-emerald-700 dark:text-emerald-400',
      };
    case 'VERIFICATION_FAILED':
      return {
        icon: <ShieldAlert className="h-3.5 w-3.5" />,
        bgClass: 'bg-rose-500/10 border-rose-500/20',
        textClass: 'text-rose-700 dark:text-rose-400',
      };
    case 'PUBLICATION_AUTHORIZED':
      return {
        icon: <CheckCircle2 className="h-3.5 w-3.5" />,
        bgClass: 'bg-emerald-500/10 border-emerald-500/20',
        textClass: 'text-emerald-700 dark:text-emerald-400',
      };
    case 'READY_FOR_PUBLICATION':
      return {
        icon: <Send className="h-3.5 w-3.5" />,
        bgClass: 'bg-emerald-500/10 border-emerald-500/20',
        textClass: 'text-emerald-700 dark:text-emerald-400',
      };
    case 'PUBLISHING':
      return {
        icon: <UploadCloud className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-orange-700 dark:text-signal-secondary',
      };
    case 'DRAFT_PR_CREATED':
    case 'DRAFT_PR_PUBLISHED':
    case 'PR_CREATED':
      return {
        icon: <GitPullRequest className="h-3.5 w-3.5" />,
        bgClass: 'bg-emerald-500/10 border-emerald-500/20',
        textClass: 'text-emerald-700 dark:text-emerald-400',
      };
    case 'SECURITY_POLICY_VIOLATION':
    case 'POLICY_VIOLATION':
    case 'COMMAND_BLOCKED':
    case 'SECRET_LEAK_DETECTED':
      return {
        icon: <ShieldAlert className="h-3.5 w-3.5" />,
        bgClass: 'bg-red-500/10 border-red-500/20',
        textClass: 'text-red-700 dark:text-red-400',
      };
    case 'RECOVERY_REQUIRED':
    case 'EXECUTION_INTERRUPTED':
      return {
        icon: <AlertTriangle className="h-3.5 w-3.5" />,
        bgClass: 'bg-amber-500/10 border-amber-500/20',
        textClass: 'text-amber-700 dark:text-amber-400',
      };
    case 'TASK_RECOVERED':
    case 'WORKER_CRASH_RECOVERED':
      return {
        icon: <RefreshCw className="h-3.5 w-3.5" />,
        bgClass: 'bg-emerald-500/10 border-emerald-500/20',
        textClass: 'text-emerald-700 dark:text-emerald-400',
      };
    case 'STALE_REVISION_DETECTED':
    case 'DISK_QUOTA_EXCEEDED':
    case 'PUBLICATION_FAILED':
    case 'EXECUTION_FAILED':
    case 'FAILED':
      return {
        icon: <AlertTriangle className="h-3.5 w-3.5" />,
        bgClass: 'bg-red-500/10 border-red-500/20',
        textClass: 'text-red-700 dark:text-red-400',
      };
    case 'POST_VERIFICATION_MUTATION_DETECTED':
    case 'INVARIANT_VALIDATION_FAILED':
      return {
        icon: <ShieldAlert className="h-3.5 w-3.5" />,
        bgClass: 'bg-red-500/10 border-red-500/20',
        textClass: 'text-red-700 dark:text-red-400',
      };
    case 'CODE_MODIFIED':
      return {
        icon: <Play className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-orange-700 dark:text-signal-secondary',
      };
    case 'COMMAND_EXECUTED':
      return {
        icon: <Terminal className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-foreground',
      };
    case 'WORKSPACE_CLEANED':
    case 'ORPHANED_WORKSPACES_CLEANED':
      return {
        icon: <FolderGit2 className="h-3.5 w-3.5" />,
        bgClass: 'bg-muted border-border',
        textClass: 'text-muted-foreground',
      };
    default:
      return {
        icon: <Activity className="h-3.5 w-3.5" />,
        bgClass: 'bg-accent border-border',
        textClass: 'text-muted-foreground',
      };
  }
}

export function ExecutionTimeline({ taskId, events: passedEvents, className }: ExecutionTimelineProps) {
  const { data: eventsData, isLoading, isError, error, refetch } = useTaskEvents(taskId, undefined, {
    enabled: passedEvents === undefined,
  });

  const rawEvents: TaskEvent[] = passedEvents !== undefined ? passedEvents : (eventsData?.items || []);

  // Strict chronological ordering by timestamp / created_at
  const events = [...rawEvents].sort((a, b) => {
    const timeA = new Date(a.created_at || (a as any).timestamp || 0).getTime();
    const timeB = new Date(b.created_at || (b as any).timestamp || 0).getTime();
    return timeA - timeB;
  });

  return (
    <div
      className={cn(
        'ci-card-surface p-5 space-y-4',
        className
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/80 pb-3">
        <h3 className="text-base font-semibold text-foreground flex items-center gap-2">
          <Activity className="h-4 w-4 text-muted-foreground shrink-0" aria-hidden="true" />
          Lifecycle & Event Timeline
        </h3>
        <span className="text-xs font-mono text-muted-foreground tabular-nums">
          {isError ? 'Error' : `${events.length} event(s)`}
        </span>
      </div>

      {isError ? (
        <div className="space-y-3 py-2">
          <ErrorMessage error={error} message="Failed to load timeline events." />
          <div className="flex justify-end">
            <button
              type="button"
              onClick={() => refetch()}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md border border-border bg-card text-muted-foreground hover:text-foreground hover:bg-accent transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <RefreshCw className="h-3.5 w-3.5" />
              <span>Retry</span>
            </button>
          </div>
        </div>
      ) : isLoading ? (
        <div className="py-8 text-center">
          <LoadingSpinner size="sm" label="Loading timeline events..." />
        </div>
      ) : events.length === 0 ? (
        <div className="py-8 text-center text-muted-foreground">
          <p className="text-xs italic">No lifecycle events recorded for this task yet.</p>
        </div>
      ) : (
        <div className="relative pl-6 space-y-6 before:absolute before:left-2.5 before:top-2 before:bottom-2 before:w-0.5 before:bg-border">
          {events.map((evt, idx) => {
            const { icon, bgClass, textClass } = getEventIcon(evt.event_type);
            const eventKey = evt.id || evt.event_id || `${evt.event_type}-${evt.created_at || (evt as any).timestamp || idx}-${idx}`;

            return (
              <div key={eventKey} className="relative group">
                {/* Event node badge */}
                <div
                  className={cn(
                    'absolute -left-6 mt-0.5 flex h-5 w-5 items-center justify-center rounded-full border bg-card transition-colors',
                    bgClass,
                    textClass
                  )}
                  title={evt.event_type}
                >
                  {icon}
                </div>

                {/* Event card */}
                <div className="rounded-md border border-border bg-muted/20 p-3 text-xs space-y-1.5 hover:border-border transition-colors">
                  <div className="flex flex-wrap items-center justify-between gap-1">
                    <span className="font-mono font-semibold text-foreground text-[11px]">
                      {evt.event_type.replace(/_/g, ' ')}
                    </span>
                    <span className="text-[10px] text-muted-foreground font-mono tabular-nums">
                      {formatDate(evt.created_at)}
                    </span>
                  </div>

                  <p className="text-muted-foreground">{evt.description}</p>

                  {/* Metadata / Details */}
                  {evt.details && Object.keys(evt.details).length > 0 && (
                    <div className="mt-2 pt-2 border-t border-border/60 flex flex-wrap gap-x-4 gap-y-1 text-[11px] font-mono text-muted-foreground/90">
                      {Object.entries(evt.details).map(([k, v]) => (
                        <div key={k} className="truncate max-w-full sm:max-w-xs">
                          <span className="text-muted-foreground mr-1">{k}:</span>
                          <span className="text-foreground">
                            {typeof v === 'object' ? JSON.stringify(v) : String(v)}
                          </span>
                        </div>
                      ))}
                    </div>
                  )}

                  {/* User / Actor */}
                  {evt.user_id && (
                    <div className="text-[10px] text-muted-foreground pt-1">
                      Actor: <span className="text-foreground font-mono">{evt.user_id}</span>
                    </div>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
