import { useState } from 'react';
import {
  AlertTriangle,
  RefreshCw,
  RotateCcw,
  Play,
  CheckCircle2,
} from 'lucide-react';
import { useRecoverTask, useTaskRepairBudget } from '../../hooks/useTasks';
import { TaskStatus, canRecoverTask, type TaskDetailResponse } from '../../types/task';
import type { ApiError } from '../../types/api';
import { LoadingSpinner } from '../shared/LoadingSpinner';
import { Badge } from '../ui/Badge';
import { Button } from '../ui/Button';
import { cn } from '../../lib/utils';

export interface RecoveryPanelProps {
  task: TaskDetailResponse;
  className?: string;
  onRecovered?: () => void;
}

export function RecoveryPanel({ task, className, onRecovered }: RecoveryPanelProps) {
  const recoverMutation = useRecoverTask(task.task_id);
  const { data: repairBudget } = useTaskRepairBudget(task.task_id);
  const [error, setError] = useState<ApiError | null>(null);
  const [successMessage, setSuccessMessage] = useState<string | null>(null);

  if (!canRecoverTask(task.status)) {
    return null;
  }

  const isPending = recoverMutation.isPending;
  const attemptsUsed =
    repairBudget?.repair_attempts_used !== undefined
      ? repairBudget.repair_attempts_used
      : task.repair_attempts_used;
  const attemptsMax =
    repairBudget?.repair_attempts_max !== undefined
      ? repairBudget.repair_attempts_max
      : task.repair_attempts_max;
  const isBudgetExhausted =
    attemptsUsed >= attemptsMax ||
    Boolean(repairBudget?.is_budget_exhausted) ||
    (repairBudget && repairBudget.is_eligible_for_repair === false);

  // Permitted recovery actions strictly governed by backend state contracts:
  // - FAILED: reconcile, reset_to_plan, and retry (ONLY when repair budget remains)
  // - RECOVERY_REQUIRED: reconcile, reset_to_plan (retry is invalid for crash/interruption recovery)
  // - BLOCKED: reconcile (reset_to_plan and retry are invalid for policy/resource blocks)
  const allowRetry = task.status === TaskStatus.FAILED && !isBudgetExhausted;
  const allowReconcile =
    task.status === TaskStatus.RECOVERY_REQUIRED ||
    task.status === TaskStatus.FAILED ||
    task.status === TaskStatus.BLOCKED;
  const allowResetToPlan =
    task.status === TaskStatus.RECOVERY_REQUIRED || task.status === TaskStatus.FAILED;

  async function handleAction(action: 'retry' | 'reconcile' | 'reset_to_plan') {
    setError(null);
    setSuccessMessage(null);
    try {
      const res = await recoverMutation.mutateAsync({
        action,
        reason: `User requested recovery via ${action}`,
      });
      // Only set success after confirmed backend response
      setSuccessMessage(res.details || `Task recovered successfully (${res.current_status}).`);
      if (onRecovered) {
        onRecovered();
      }
    } catch (err) {
      setError(err as ApiError);
    }
  }

  return (
    <div
      data-testid="recovery-panel"
      className={cn(
        'ci-card-surface border-l-[3px] border-l-amber-500 p-5 space-y-4 text-xs',
        className
      )}
    >
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 border-b border-border/80 pb-3">
        <div className="flex items-start gap-2.5 min-w-0">
          <AlertTriangle className="h-4 w-4 text-amber-700 dark:text-amber-400 shrink-0 mt-0.5" aria-hidden="true" />
          <div className="min-w-0 space-y-0.5">
            <h4 className="text-sm font-semibold text-foreground">
              {task.status === TaskStatus.RECOVERY_REQUIRED && 'State Recovery Required'}
              {task.status === TaskStatus.FAILED && 'Task Execution Halted — Recovery Available'}
              {task.status === TaskStatus.BLOCKED && 'Task Operation Blocked — Intervention Required'}
            </h4>
            <p className="text-xs text-muted-foreground leading-relaxed">
              {task.status === TaskStatus.RECOVERY_REQUIRED &&
                'A worker crash or process interruption was detected. Reconcile workspace state to resume safely.'}
              {task.status === TaskStatus.FAILED &&
                'The previous execution run terminated with failure. Review logs and dispatch state reconciliation or retry.'}
              {task.status === TaskStatus.BLOCKED &&
                'Execution is held pending external resource resolution or policy unblocking.'}
            </p>
          </div>
        </div>

        <Badge tone="warning" className="shrink-0 self-start sm:self-auto">
          {task.status}
        </Badge>
      </div>

      {isBudgetExhausted && task.status === TaskStatus.FAILED && (
        <div
          data-testid="recovery-budget-exhausted-banner"
          className="rounded-md border border-rose-500/30 bg-rose-500/[0.06] px-3 py-2.5 text-rose-800 dark:text-rose-300 text-xs flex items-center gap-2"
        >
          <AlertTriangle className="h-3.5 w-3.5 text-rose-700 dark:text-rose-400 shrink-0" aria-hidden="true" />
          <span className="tabular-nums">
            Automated repair attempts limit reached ({attemptsUsed}/{attemptsMax}). Retrying is unavailable.
          </span>
        </div>
      )}

      {error && (
        <div
          role="alert"
          data-testid="recovery-error-alert"
          className="rounded-md border border-rose-500/30 bg-rose-500/[0.06] px-3 py-2.5 text-rose-900 dark:text-rose-200 text-xs flex flex-wrap items-center justify-between gap-2"
        >
          <span className="break-words">{error.message || 'Recovery operation failed.'}</span>
          <button
            type="button"
            onClick={() => setError(null)}
            className="text-xs text-rose-700 hover:text-rose-950 dark:text-rose-400 dark:hover:text-rose-200 underline shrink-0 cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
          >
            Dismiss
          </button>
        </div>
      )}

      {successMessage && (
        <div
          data-testid="recovery-success-alert"
          className="rounded-md border border-emerald-500/30 bg-emerald-500/[0.06] px-3 py-2.5 text-emerald-900 dark:text-emerald-200 text-xs flex items-center gap-2"
        >
          <CheckCircle2 className="h-4 w-4 text-emerald-700 dark:text-emerald-400 shrink-0" aria-hidden="true" />
          <span>{successMessage}</span>
        </div>
      )}

      <div className="flex items-center justify-between flex-wrap gap-3 pt-1">
        <span className="text-[11px] text-muted-foreground">
          Only backend-authorized lifecycle state reconciliations are permitted.
        </span>

        <div className="flex flex-wrap items-center gap-2">
          {allowReconcile && (
            <Button
              type="button"
              variant="secondary"
              size="sm"
              data-testid="reconcile-state-button"
              disabled={isPending}
              onClick={() => handleAction('reconcile')}
            >
              {isPending ? (
                <LoadingSpinner size="sm" label="Reconciling..." />
              ) : (
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              )}
              <span>Reconcile State</span>
            </Button>
          )}

          {allowRetry && (
            <Button
              type="button"
              variant="cta"
              size="sm"
              data-testid="retry-execution-button"
              disabled={isPending}
              onClick={() => handleAction('retry')}
            >
              {isPending ? (
                <LoadingSpinner size="sm" label="Retrying..." />
              ) : (
                <Play className="h-3.5 w-3.5" aria-hidden="true" />
              )}
              <span>Retry Execution</span>
            </Button>
          )}

          {allowResetToPlan && (
            <Button
              type="button"
              variant="secondary"
              size="sm"
              data-testid="reset-plan-button"
              disabled={isPending}
              onClick={() => handleAction('reset_to_plan')}
            >
              <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Reset to Plan</span>
            </Button>
          )}
        </div>
      </div>
    </div>
  );
}
