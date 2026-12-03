import {
  Wrench,
  AlertTriangle,
  CheckCircle2,
  XCircle,
  Clock,
  GitCommit,
  ShieldAlert,
} from 'lucide-react';
import { useTaskRepairBudget } from '../../hooks/useTasks';
import type { RepairAttemptRecord, WorkspaceRepairBudgetStatus } from '../../types/task';
import { cn } from '../../lib/utils';
import { LoadingSpinner } from '../shared/LoadingSpinner';
import { ErrorMessage } from '../shared/ErrorMessage';
import { Badge } from '../ui/Badge';

export interface RepairBudgetTrackerProps {
  taskId?: string;
  budget?: WorkspaceRepairBudgetStatus | null;
  repairAttemptsUsed?: number | null;
  repairAttemptsMax?: number | null;
  history?: RepairAttemptRecord[];
  isEligibleForRepair?: boolean;
  isLoading?: boolean;
  error?: any;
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

export function RepairBudgetTracker({
  taskId,
  budget: propBudget,
  repairAttemptsUsed,
  repairAttemptsMax,
  history: propHistory,
  isEligibleForRepair: propEligible,
  isLoading: propLoading = false,
  error: propError = null,
  className,
}: RepairBudgetTrackerProps) {
  const {
    data: fetchedBudget,
    isLoading: queryLoading,
    error: queryError,
  } = useTaskRepairBudget(taskId, {
    enabled: Boolean(taskId) && propBudget === undefined,
  });

  const budget = propBudget !== undefined ? propBudget : fetchedBudget;
  const isLoading = propLoading || (queryLoading && repairAttemptsUsed === undefined && repairAttemptsMax === undefined);
  const error = propError || (queryError && repairAttemptsUsed === undefined && repairAttemptsMax === undefined ? queryError : null);
  if (isLoading) {
    return (
      <div
        data-testid="repair-budget-tracker"
        className={cn(
          'ci-card-surface p-5 space-y-3',
          className
        )}
      >
        <div className="flex items-center gap-2 border-b border-border/80 pb-3">
          <Wrench className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
          <h3 className="text-base font-semibold text-foreground">Bounded Repair Budget</h3>
        </div>
        <div className="py-6 text-center space-y-2">
          <LoadingSpinner size="sm" label="Loading repair budget..." />
          <p className="text-xs text-muted-foreground">Fetching repair attempt limits...</p>
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <div
        data-testid="repair-budget-tracker"
        className={cn(
          'ci-card-surface p-5 space-y-3',
          className
        )}
      >
        <div className="flex items-center gap-2 border-b border-border/80 pb-3">
          <Wrench className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
          <h3 className="text-base font-semibold text-foreground">Bounded Repair Budget</h3>
        </div>
        <ErrorMessage error={error} message="Failed to load repair budget telemetry." />
      </div>
    );
  }

  const effectiveUsed = budget !== undefined && budget !== null
    ? budget.repair_attempts_used
    : repairAttemptsUsed;
  const effectiveMax = budget !== undefined && budget !== null
    ? budget.repair_attempts_max
    : repairAttemptsMax;
  const history = budget?.history ?? propHistory ?? [];
  const isEligibleForRepair = budget?.is_eligible_for_repair ?? propEligible ?? true;

  // Gracefully handle missing server telemetry: never fabricate values
  const hasTelemetry =
    effectiveUsed !== undefined &&
    effectiveUsed !== null &&
    effectiveMax !== undefined &&
    effectiveMax !== null;

  if (!hasTelemetry) {
    return (
      <div
        data-testid="repair-budget-tracker"
        className={cn(
          'ci-card-surface p-5 space-y-3',
          className
        )}
      >
        <div className="flex items-center gap-2 border-b border-border/80 pb-3">
          <Wrench className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
          <h3 className="text-base font-semibold text-foreground">Bounded Repair Budget</h3>
        </div>
        <div className="p-4 text-center border border-dashed border-border rounded-md bg-muted/20">
          <p className="text-xs text-muted-foreground italic">
            Repair telemetry not available yet from the server.
          </p>
        </div>
      </div>
    );
  }

  const used = effectiveUsed;
  const max = effectiveMax;
  const remaining = Math.max(0, max - used);
  const isExhausted = budget?.is_budget_exhausted ?? used >= max;

  // Render slots for each attempt up to max
  const slotCount = Math.max(0, max);
  const slots = Array.from({ length: slotCount }, (_, idx) => idx + 1);

  return (
    <div
      data-testid="repair-budget-tracker"
      className={cn(
        'ci-card-surface p-5 space-y-4',
        className
      )}
    >
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/80 pb-3">
        <div className="flex items-center gap-2">
          <Wrench className="h-4 w-4 text-muted-foreground shrink-0" aria-hidden="true" />
          <h3 className="text-base font-semibold text-foreground">Bounded Repair Budget</h3>
        </div>

        <div className="flex items-center gap-2">
          <Badge
            data-testid="repair-attempts-count"
            tone={isExhausted ? 'danger' : used > 0 ? 'warning' : 'success'}
            className="tabular-nums"
          >
            {used} / {max} Attempts Used
          </Badge>
        </div>
      </div>

      {/* Visual Attempt Slots */}
      <div className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
          <span>Attempt Allocation (Max {max}):</span>
          <span className="font-mono text-[11px] tabular-nums">
            {remaining} attempt{remaining === 1 ? '' : 's'} remaining
          </span>
        </div>

        <div
          className={cn(
            'grid gap-2.5',
            slotCount <= 1
              ? 'grid-cols-1'
              : slotCount === 2
              ? 'grid-cols-2'
              : 'grid-cols-2 sm:grid-cols-3 md:grid-cols-[repeat(auto-fit,minmax(105px,1fr))]'
          )}
        >
          {slots.map((slotNum) => {
            const isUsedSlot = slotNum <= used;
            const slotHistory = history.find((h) => h.attempt_number === slotNum);

            return (
              <div
                key={slotNum}
                data-testid={`repair-slot-${slotNum}`}
                className={cn(
                  'min-w-0 rounded-md border p-3 flex flex-col items-center justify-center text-center space-y-1 transition-colors',
                  isUsedSlot
                    ? isExhausted
                      ? 'bg-rose-500/[0.06] border-rose-500/30 text-rose-800 dark:text-rose-300'
                      : 'bg-amber-500/[0.06] border-amber-500/30 text-amber-800 dark:text-amber-300'
                    : 'bg-muted/20 border-border text-muted-foreground'
                )}
              >
                <div className="flex items-center gap-1 font-mono text-xs font-semibold tabular-nums">
                  {isUsedSlot ? (
                    slotHistory?.success ? (
                      <CheckCircle2 className="h-3.5 w-3.5 text-emerald-700 dark:text-emerald-400 shrink-0" aria-hidden="true" />
                    ) : (
                      <XCircle className="h-3.5 w-3.5 text-rose-700 dark:text-rose-400 shrink-0" aria-hidden="true" />
                    )
                  ) : (
                    <Clock className="h-3.5 w-3.5 text-muted-foreground/60 shrink-0" aria-hidden="true" />
                  )}
                  <span>Attempt {slotNum}</span>
                </div>

                <span className="text-[10px] font-mono uppercase">
                  {isUsedSlot
                    ? slotHistory?.success
                      ? 'Success'
                      : 'Used / Failed'
                    : 'Available'}
                </span>
              </div>
            );
          })}
        </div>
      </div>

      {/* Retry Budget Exhaustion Warning Banner */}
      {isExhausted && (
        <div
          data-testid="repair-budget-exhausted-banner"
          className="rounded-md border border-rose-500/30 border-l-[3px] border-l-rose-600 bg-rose-500/[0.06] p-3.5 text-xs text-rose-900 dark:text-rose-200 space-y-1.5"
        >
          <div className="flex items-center gap-1.5 font-semibold text-rose-700 dark:text-rose-400">
            <ShieldAlert className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>Repair Budget Exhausted — Auto-Repair Terminated</span>
          </div>
          <p className="pl-5.5 text-rose-800 dark:text-rose-200/90 leading-relaxed tabular-nums">
            Maximum repair budget limit reached ({max}/{max}). Automatic repair cannot continue. The hard limit of {max} task-level repair attempts has been exhausted in accordance with platform safety constraints. Review test failures and inspect diffs manually.
          </p>
        </div>
      )}

      {/* Repair Eligibility Note */}
      {!isEligibleForRepair && !isExhausted && (
        <div className="rounded-md border border-amber-500/30 border-l-[3px] border-l-amber-500 bg-amber-500/[0.06] p-3 text-xs text-amber-800 dark:text-amber-300 flex items-start gap-2">
          <AlertTriangle className="h-4 w-4 shrink-0 text-amber-700 dark:text-amber-400 mt-0.5" aria-hidden="true" />
          <p className="leading-relaxed">
            The latest test failure was classified as non-repairable (e.g. infrastructure error, timeout, or security policy violation). Auto-repair will not consume budget for this run.
          </p>
        </div>
      )}

      {/* Repair Attempt History */}
      {history.length > 0 && (
        <div className="space-y-2 pt-2 border-t border-border/80">
          <h4 className="text-[11px] font-mono font-semibold uppercase text-muted-foreground tracking-[0.06em]">
            Repair History ({history.length})
          </h4>

          <div className="space-y-2">
            {history.map((record) => (
              <div
                key={record.attempt_number}
                data-testid={`repair-history-item-${record.attempt_number}`}
                className="rounded-md border border-border bg-muted/20 p-3 text-xs space-y-1.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-mono font-semibold text-foreground tabular-nums">
                    Attempt #{record.attempt_number}
                  </span>
                  <span className="text-[10px] text-muted-foreground font-mono tabular-nums">
                    {formatDate(record.timestamp)}
                  </span>
                </div>

                <p className="text-foreground/90 font-medium break-words">{record.patch_summary}</p>

                <div className="flex items-center gap-3 font-mono text-[11px] text-muted-foreground flex-wrap pt-0.5">
                  {record.workspace_revision && (
                    <span className="flex items-center gap-1">
                      <GitCommit className="h-3 w-3 text-muted-foreground" aria-hidden="true" />
                      Revision: {record.workspace_revision.substring(0, 8)}
                    </span>
                  )}
                  {record.test_status_before && record.test_status_after && (
                    <span>
                      Outcome: {record.test_status_before} → {record.test_status_after}
                    </span>
                  )}
                  <Badge tone={record.success ? 'success' : 'danger'}>
                    {record.success ? 'Resolved' : 'Failed'}
                  </Badge>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
