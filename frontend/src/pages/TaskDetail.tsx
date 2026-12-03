import { useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { useQueryClient } from '@tanstack/react-query';
import {
  ChevronLeft,
  FolderGit2,
  ExternalLink,
  Layers,
  HelpCircle,
  ShieldAlert,
  FileCode2,
  Wrench,
  Clock,
  RefreshCw,
  Play,
  Slash,
  AlertTriangle,
} from 'lucide-react';
import {
  useTask,
  useExecuteTask,
  useCancelTask,
  useTaskPlan,
  useTaskEvents,
  useTaskWorkspace,
  useTaskVerification,
  useTaskApprovals,
  taskKeys,
} from '../hooks/useTasks';
import { useRealtimeTasks, type LiveToolApprovalItem } from '../hooks/useRealtimeTasks';
import { TaskStatus, isExecutionActive, canCancelTask } from '../types/task';
import type { ApiError } from '../types/api';
import { TaskStatusBadge } from '../components/tasks/TaskStatusBadge';
import { PlanReviewPanel } from '../components/tasks/PlanReviewPanel';
import { ApprovalHistoryPanel } from '../components/tasks/ApprovalHistoryPanel';
import { ExecutionTimeline } from '../components/tasks/ExecutionTimeline';
import { WorkspacePanel } from '../components/tasks/WorkspacePanel';
import { CodeChangesPanel } from '../components/tasks/CodeChangesPanel';
import { TestExecutionPanel } from '../components/tasks/TestExecutionPanel';
import { RepairBudgetTracker } from '../components/tasks/RepairBudgetTracker';
import { VerificationPanel } from '../components/tasks/VerificationPanel';
import { PublicationPanel } from '../components/tasks/PublicationPanel';
import { ToolApprovalModal } from '../components/tasks/ToolApprovalModal';
import { SecurityAlertBanner } from '../components/tasks/SecurityAlertBanner';
import { RecoveryPanel } from '../components/tasks/RecoveryPanel';
import { LoadingSpinner } from '../components/shared/LoadingSpinner';
import { ErrorMessage } from '../components/shared/ErrorMessage';
import { cn } from '../lib/utils';
import { SafeExternalLink } from '../components/shared/SafeExternalLink';

function formatDate(dateStr: string): string {
  try {
    return new Date(dateStr).toLocaleString(undefined, {
      month: 'short',
      day: 'numeric',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  } catch {
    return dateStr;
  }
}

export function TaskDetail() {
  const { taskId } = useParams<{ taskId: string }>();
  const { isRealtimeConnected, pendingApprovals, dismissApproval } = useRealtimeTasks(taskId);
  const { data: persistedApprovals = [] } = useTaskApprovals(taskId || '', undefined, 'pending');
  const [dismissedIds, setDismissedIds] = useState<string[]>([]);

  const mergedToolApprovals: LiveToolApprovalItem[] = [
    ...pendingApprovals,
    ...persistedApprovals
      .filter(
        (a) =>
          (a.approval_type === 'tool' || Boolean(a.tool_name)) &&
          (a.status === 'pending' || a.decision === 'PENDING')
      )
      .map((a) => ({
        approval_id: a.approval_id || a.id || '',
        task_id: a.task_id,
        tool_name: a.tool_name || 'tool',
        risk_tier: a.risk_level,
        arguments_preview: a.sanitized_arguments,
        reason: a.reason,
        timestamp: a.created_at,
      })),
  ].filter(
    (item, idx, arr) =>
      Boolean(item.approval_id) &&
      !dismissedIds.includes(item.approval_id) &&
      arr.findIndex((x) => x.approval_id === item.approval_id) === idx
  );

  const {
    data: task,
    isLoading,
    isError,
    error,
    refetch,
    isFetching,
  } = useTask(taskId, {
    refetchInterval: (query) =>
      isExecutionActive(query.state.data?.status ?? TaskStatus.CREATED)
        ? isRealtimeConnected
          ? 15000
          : 3000
        : false,
  });

  const queryClient = useQueryClient();

  const [executionError, setExecutionError] = useState<ApiError | null>(null);
  const [cancelError, setCancelError] = useState<ApiError | null>(null);

  const executeMutation = useExecuteTask(task?.task_id || '');
  const cancelMutation = useCancelTask(task?.task_id || '');
  const { data: plan } = useTaskPlan(task?.task_id, task?.plan_version);
  const { data: eventsData } = useTaskEvents(task?.task_id);
  const { data: workspace } = useTaskWorkspace(task?.task_id);
  const { data: verification } = useTaskVerification(task?.task_id);

  function handleManualRefresh() {
    if (task?.task_id) {
      // Invalidate unified detail key prefix to trigger refetch of task details and all child telemetry queries
      queryClient.invalidateQueries({ queryKey: taskKeys.detail(task.task_id) });
    } else {
      refetch();
    }
  }

  async function handleStartExecution() {
    if (!task || task.status !== TaskStatus.APPROVED) return;
    setExecutionError(null);
    setCancelError(null);
    try {
      await executeMutation.mutateAsync({});
    } catch (err) {
      setExecutionError(err as ApiError);
    }
  }

  async function handleCancelTask() {
    if (!task || !canCancelTask(task.status)) return;
    setExecutionError(null);
    setCancelError(null);
    try {
      await cancelMutation.mutateAsync();
    } catch (err) {
      setCancelError(err as ApiError);
    }
  }

  if (isLoading) {
    return (
      <div className="flex flex-col items-center justify-center py-28 space-y-4">
        <LoadingSpinner size="lg" label="Loading task details..." />
        <p className="text-sm text-muted-foreground">Loading task and lifecycle state...</p>
      </div>
    );
  }

  if (isError || !task) {
    return (
      <div className="flex flex-col h-full min-h-0 overflow-y-auto max-w-4xl mx-auto py-12 space-y-6">
        <Link
          to="/app/tasks"
          className="inline-flex items-center gap-1 text-xs font-medium text-muted-foreground hover:text-foreground transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded self-start"
        >
          <ChevronLeft className="h-3.5 w-3.5" />
          <span>Back to Tasks</span>
        </Link>

        <div className="rounded-lg border border-destructive/30 bg-destructive/10 p-6 space-y-4">
          <ErrorMessage
            error={error}
            message={`Task with ID '${taskId}' could not be loaded.`}
          />
          <div className="flex flex-wrap items-center gap-3">
            <button
              type="button"
              onClick={() => refetch()}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md bg-destructive text-destructive-foreground hover:bg-destructive/90 transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <RefreshCw className="h-3.5 w-3.5" />
              Retry
            </button>
            <Link
              to="/app/tasks"
              className="px-3 py-1.5 text-xs font-medium rounded-md border border-border bg-card text-foreground hover:bg-accent transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              Go to Task List
            </Link>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="flex flex-col h-full min-h-0 min-w-0 overflow-y-auto space-y-8 max-w-6xl mx-auto w-full pb-12">
      {/* ------------------------------------------------------------------ */}
      {/* 1. Header & Navigation                                              */}
      {/* ------------------------------------------------------------------ */}
      <div className="space-y-4">
        <div className="flex items-center justify-between gap-4 mb-2">
          <Link
            to="/app/tasks"
            className="inline-flex items-center gap-1 text-xs font-medium text-muted-foreground hover:text-foreground transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
          >
            <ChevronLeft className="h-3.5 w-3.5" />
            <span>Back to Tasks</span>
          </Link>

          <button
            type="button"
            onClick={handleManualRefresh}
            disabled={isFetching}
            className="inline-flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground p-1 rounded hover:bg-accent transition-colors cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            title="Refresh task"
          >
            <RefreshCw className={cn('h-3.5 w-3.5', isFetching && 'animate-spin')} />
            <span className="hidden sm:inline">Refresh</span>
          </button>
        </div>

        <div className="flex flex-col lg:flex-row lg:items-center lg:justify-between gap-4">
          <div className="space-y-1.5 min-w-0">
            <div className="flex items-center gap-2.5 flex-wrap">
              <span className="font-mono text-xs text-muted-foreground bg-muted px-2 py-0.5 rounded border border-border">
                {task.task_id}
              </span>
              <TaskStatusBadge status={task.status} size="md" />

              {task.source?.issue_url && (
                <SafeExternalLink
                  href={task.source.issue_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 text-xs text-primary hover:underline bg-primary/10 border border-primary/20 px-2 py-0.5 rounded-full focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  <span>Issue #{task.source.issue_number}</span>
                  <ExternalLink className="h-3 w-3" />
                </SafeExternalLink>
              )}
            </div>

            <h1 className="text-xl sm:text-2xl font-bold tracking-tight text-foreground break-words">
              {task.title}
            </h1>

            <p className="text-xs text-muted-foreground flex items-center gap-3 flex-wrap">
              <span className="inline-flex items-center gap-1 font-mono">
                <FolderGit2 className="h-3.5 w-3.5 text-primary" />
                {task.repository_id}
              </span>

              <span>•</span>

              <span className="inline-flex items-center gap-1">
                <Clock className="h-3.5 w-3.5 text-muted-foreground/70" />
                Created {formatDate(task.created_at)}
              </span>

              {task.repair_attempts_used > 0 && (
                <>
                  <span>•</span>
                  <span className="inline-flex items-center gap-1 text-amber-700 dark:text-amber-400 font-mono">
                    <Wrench className="h-3 w-3" />
                    Repair attempts: {task.repair_attempts_used}/{task.repair_attempts_max}
                  </span>
                </>
              )}
            </p>
          </div>

          {/* Execution & Lifecycle Controls Toolbar */}
          <div className="flex items-center gap-2.5 flex-wrap">
            {task.status === TaskStatus.APPROVED && (
              <button
                type="button"
                data-testid="start-execution-button"
                disabled={executeMutation.isPending}
                onClick={handleStartExecution}
                className="inline-flex items-center gap-1.5 px-4 py-2 text-xs font-semibold rounded-md bg-emerald-700 text-white hover:bg-emerald-600 transition-colors shadow-xs disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                {executeMutation.isPending ? (
                  <>
                    <LoadingSpinner size="sm" label="Starting execution..." />
                    <span>Starting Execution...</span>
                  </>
                ) : (
                  <>
                    <Play className="h-3.5 w-3.5" />
                    <span>Start Execution</span>
                  </>
                )}
              </button>
            )}

            {canCancelTask(task.status) && (
              <button
                type="button"
                data-testid="cancel-task-button"
                disabled={cancelMutation.isPending}
                onClick={handleCancelTask}
                className="inline-flex items-center gap-1.5 px-3.5 py-2 text-xs font-semibold rounded-md border border-rose-500/40 bg-rose-500/10 text-rose-700 dark:text-rose-400 hover:bg-rose-500/20 transition-colors disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                {cancelMutation.isPending ? (
                  <>
                    <LoadingSpinner size="sm" label="Cancelling task..." />
                    <span>Cancelling...</span>
                  </>
                ) : (
                  <>
                    <Slash className="h-3.5 w-3.5" />
                    <span>Cancel Task</span>
                  </>
                )}
              </button>
            )}
          </div>
        </div>

        {/* Server Error Alert for Execution or Cancellation */}
        {(executionError || cancelError) && (
          <div
            role="alert"
            data-testid="execution-error-alert"
            className="rounded-md border border-rose-500/30 bg-rose-500/10 p-3.5 text-xs text-rose-900 dark:text-rose-200 flex flex-wrap items-center justify-between gap-2"
          >
            <div className="flex items-center gap-2 min-w-0">
              <AlertTriangle className="h-4 w-4 text-rose-700 dark:text-rose-400 shrink-0" />
              <span className="break-words">
                {executionError?.message ||
                  cancelError?.message ||
                  'Action could not be executed due to server error.'}
              </span>
            </div>
            <button
              type="button"
              onClick={() => {
                setExecutionError(null);
                setCancelError(null);
              }}
              className="text-xs text-rose-700 hover:text-rose-950 dark:text-rose-400 dark:hover:text-rose-200 font-medium underline shrink-0 cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
            >
              Dismiss
            </button>
          </div>
        )}

        {/* Active Execution Indicator Banner */}
        {isExecutionActive(task.status) && (
          <div
            data-testid="active-execution-indicator"
            className="rounded-md border border-sky-500/30 bg-sky-500/10 p-3.5 text-xs text-sky-900 dark:text-sky-200 flex flex-col sm:flex-row sm:items-center justify-between gap-3"
          >
            <div className="flex items-center gap-2.5 min-w-0">
              <RefreshCw className="h-4 w-4 text-sky-700 dark:text-sky-400 animate-spin shrink-0" />
              <div className="min-w-0">
                <span className="font-semibold text-sky-800 dark:text-sky-300">
                  {task.status === TaskStatus.WORKSPACE_SETUP && 'Workspace Setup in Progress'}
                  {task.status === TaskStatus.EXECUTING && 'Task Execution Active'}
                  {task.status === TaskStatus.TESTING && 'Test Execution in Progress'}
                  {task.status === TaskStatus.REPAIRING && 'Bounded Self-Repair Active'}
                  {task.status === TaskStatus.VERIFYING && 'Independent Verification in Progress'}
                  {task.status === TaskStatus.PUBLISHING && 'Publishing Draft Pull Request'}
                </span>
                <p className="text-[11px] text-sky-800/90 dark:text-sky-300/80">
                  Task execution is actively in progress. Task status and event timeline refresh automatically.
                </p>
              </div>
            </div>
            <span className="font-mono text-[11px] bg-sky-500/20 px-2.5 py-0.5 rounded text-sky-900 dark:text-sky-200 uppercase font-bold border border-sky-500/30 self-start sm:self-auto shrink-0">
              {task.status.replace(/_/g, ' ')}
            </span>
          </div>
        )}

        {/* Security Policy Violation / Threat Alert Banner */}
        <SecurityAlertBanner events={eventsData?.items} />

        {/* Failure & Interrupt Recovery Panel */}
        <RecoveryPanel task={task} />
      </div>

      {/* ------------------------------------------------------------------ */}
      {/* Quick-Jump Section Navigation                                      */}
      {/* ------------------------------------------------------------------ */}
      <nav
        aria-label="Task detail sections"
        className="flex items-center gap-1.5 overflow-x-auto pb-1 text-xs border-b border-border/60 scrollbar-none"
      >
        <a
          href="#section-overview"
          className="px-3 py-1.5 rounded-md font-medium text-muted-foreground hover:text-foreground hover:bg-accent transition-colors shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          Overview
        </a>
        <a
          href="#section-plan"
          className="px-3 py-1.5 rounded-md font-medium text-muted-foreground hover:text-foreground hover:bg-accent transition-colors shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          Plan & Approvals
        </a>
        <a
          href="#section-workspace"
          className="px-3 py-1.5 rounded-md font-medium text-muted-foreground hover:text-foreground hover:bg-accent transition-colors shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          Workspace
        </a>
        <a
          href="#section-changes"
          className="px-3 py-1.5 rounded-md font-medium text-muted-foreground hover:text-foreground hover:bg-accent transition-colors shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          Changes
        </a>
        <a
          href="#section-tests"
          className="px-3 py-1.5 rounded-md font-medium text-muted-foreground hover:text-foreground hover:bg-accent transition-colors shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          Tests & Repairs
        </a>
        <a
          href="#section-verification"
          className="px-3 py-1.5 rounded-md font-medium text-muted-foreground hover:text-foreground hover:bg-accent transition-colors shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          Verification
        </a>
        <a
          href="#section-publication"
          className="px-3 py-1.5 rounded-md font-medium text-muted-foreground hover:text-foreground hover:bg-accent transition-colors shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          Publication & PR
        </a>
        <a
          href="#section-timeline"
          className="px-3 py-1.5 rounded-md font-medium text-muted-foreground hover:text-foreground hover:bg-accent transition-colors shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          Timeline
        </a>
      </nav>

      {/* ------------------------------------------------------------------ */}
      {/* 2. Overview & Segregated Intake Details                             */}
      {/* ------------------------------------------------------------------ */}
      <div id="section-overview" className="rounded-lg border border-border bg-card p-6 shadow-xs space-y-6">
        {/* Description */}
        <div>
          <h2 className="text-xs font-semibold uppercase text-muted-foreground tracking-wider mb-2">
            Task Description
          </h2>
          <p className="text-sm text-foreground/90 leading-relaxed whitespace-pre-wrap bg-background/50 p-4 rounded-md border border-border/80">
            {task.description || 'No description provided.'}
          </p>
        </div>

        {/* Segregated Requirements */}
        <div>
          <h2 className="text-xs font-semibold uppercase text-muted-foreground tracking-wider mb-3 flex items-center gap-1.5">
            <Layers className="h-4 w-4 text-primary" />
            Segregated Requirements ({task.requirements?.length || 0})
          </h2>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-3.5">
            {(task.requirements || []).map((req, idx) => (
              <div
                key={req.id || idx}
                className="p-4 rounded-md border border-border/80 bg-background/40 space-y-2.5 min-w-0"
              >
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/50 pb-2">
                  <span className="font-mono text-xs font-bold text-primary">
                    {req.id || `req-${idx + 1}`}
                  </span>
                  <span className="text-[10px] font-mono uppercase bg-accent text-accent-foreground px-2 py-0.5 rounded border border-border">
                    {req.category}
                  </span>
                </div>

                <p className="text-xs text-foreground/90 leading-relaxed font-medium break-words">
                  {req.description}
                </p>

                {req.target_files && req.target_files.length > 0 && (
                  <div className="pt-1">
                    <span className="text-[11px] text-muted-foreground flex items-center gap-1 mb-1">
                      <FileCode2 className="h-3 w-3" /> Target files:
                    </span>
                    <div className="flex flex-wrap gap-1">
                      {req.target_files.map((tf) => (
                        <span
                          key={tf}
                          className="font-mono text-[11px] bg-background px-1.5 py-0.5 rounded border border-border/80 text-foreground break-all"
                        >
                          {tf}
                        </span>
                      ))}
                    </div>
                  </div>
                )}

                {req.acceptance_criteria && req.acceptance_criteria.length > 0 && (
                  <div className="pt-1 text-[11px] text-muted-foreground">
                    <span className="font-medium">Acceptance criteria:</span>
                    <ul className="list-disc list-inside mt-0.5 space-y-0.5 text-foreground/80">
                      {req.acceptance_criteria.map((c, i) => (
                        <li key={i}>{c}</li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>
            ))}
          </div>
        </div>

        {/* Assumptions & Constraints Grid */}
        <div className="grid grid-cols-1 md:grid-cols-2 gap-6 pt-2">
          {/* Assumptions */}
          <div className="min-w-0">
            <h2 className="text-xs font-semibold uppercase text-muted-foreground tracking-wider mb-3 flex items-center gap-1.5">
              <HelpCircle className="h-4 w-4 text-muted-foreground" />
              Assumptions ({task.assumptions?.length || 0})
            </h2>

            {task.assumptions && task.assumptions.length > 0 ? (
              <div className="space-y-2.5">
                {task.assumptions.map((asm, idx) => (
                  <div
                    key={asm.id || idx}
                    className="p-3 rounded-md border border-border/80 bg-background/40 text-xs space-y-1.5"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-mono text-[11px] font-semibold text-foreground">
                        {asm.id || `asm-${idx + 1}`}
                      </span>
                      <div className="flex items-center gap-2">
                        <span className="font-mono text-[10px] uppercase text-muted-foreground">
                          {asm.risk_level} risk
                        </span>
                        {asm.unresolved && (
                          <span className="font-mono text-[10px] bg-amber-500/10 text-amber-700 dark:text-amber-400 px-1.5 py-0.5 rounded border border-amber-500/20">
                            Unresolved
                          </span>
                        )}
                      </div>
                    </div>
                    <p className="text-foreground/90 break-words">{asm.description}</p>
                  </div>
                ))}
              </div>
            ) : (
              <p className="text-xs text-muted-foreground italic">No assumptions specified.</p>
            )}
          </div>

          {/* Constraints */}
          <div className="min-w-0">
            <h2 className="text-xs font-semibold uppercase text-muted-foreground tracking-wider mb-3 flex items-center gap-1.5">
              <ShieldAlert className="h-4 w-4 text-amber-700 dark:text-amber-400" />
              Constraints ({task.constraints?.length || 0})
            </h2>

            {task.constraints && task.constraints.length > 0 ? (
              <div className="space-y-2.5">
                {task.constraints.map((cst, idx) => (
                  <div
                    key={cst.id || idx}
                    className="p-3 rounded-md border border-border/80 bg-background/40 text-xs space-y-1.5"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-mono text-[11px] font-semibold text-amber-700 dark:text-amber-400">
                        {cst.id || `cst-${idx + 1}`}
                      </span>
                      <span className="font-mono text-[10px] uppercase bg-muted px-1.5 py-0.5 rounded">
                        {cst.constraint_type}
                      </span>
                    </div>

                    <p className="text-foreground/90 break-words">{cst.description}</p>

                    {cst.forbidden_files && cst.forbidden_files.length > 0 && (
                      <div className="text-[11px] text-muted-foreground font-mono break-all">
                        Forbidden files: {cst.forbidden_files.join(', ')}
                      </div>
                    )}

                    {cst.max_budget_tokens && (
                      <div className="text-[11px] text-muted-foreground font-mono">
                        Max tokens: {cst.max_budget_tokens.toLocaleString()}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            ) : (
              <p className="text-xs text-muted-foreground italic">No constraints specified.</p>
            )}
          </div>
        </div>
      </div>

      {/* ------------------------------------------------------------------ */}
      {/* 3. Structured Plan Review & Approval Panel                         */}
      {/* ------------------------------------------------------------------ */}
      <div id="section-plan" className="space-y-6">
        <PlanReviewPanel task={task} />
        <ApprovalHistoryPanel taskId={task.task_id} task={task} />
      </div>

      {/* ------------------------------------------------------------------ */}
      {/* 4. Isolated Workspace Sandbox Panel                                */}
      {/* ------------------------------------------------------------------ */}
      <div id="section-workspace">
        <WorkspacePanel taskId={task.task_id} />
      </div>

      {/* ------------------------------------------------------------------ */}
      {/* 5. Code Changes & Diff Telemetry Panel                             */}
      {/* ------------------------------------------------------------------ */}
      <div id="section-changes" className="min-w-0">
        <CodeChangesPanel
          taskId={task.task_id}
          repositoryId={task.repository_id}
          plannedTargetFiles={task.requirements.flatMap((r) => r.target_files || [])}
          plannedExpectedFiles={plan?.expected_files_to_modify || []}
          verificationFindings={verification?.blocking_findings?.concat(verification?.warnings || [])}
          canRevert={!['DRAFT_PR_CREATED', 'CANCELLED', 'PUBLISHING'].includes(task.status)}
        />
      </div>

      {/* ------------------------------------------------------------------ */}
      {/* 6. Bounded Self-Repair Budget & Test Execution Telemetry           */}
      {/* ------------------------------------------------------------------ */}
      <div id="section-tests" className="space-y-6">
        <RepairBudgetTracker
          taskId={task.task_id}
          repairAttemptsUsed={task.repair_attempts_used}
          repairAttemptsMax={task.repair_attempts_max}
        />
        <TestExecutionPanel taskId={task.task_id} />
      </div>

      {/* ------------------------------------------------------------------ */}
      {/* 7. Independent Verification & Quality Review                       */}
      {/* ------------------------------------------------------------------ */}
      <div id="section-verification">
        <VerificationPanel
          taskId={task.task_id}
          currentRevision={workspace?.base_revision || task.base_revision}
        />
      </div>

      {/* ------------------------------------------------------------------ */}
      {/* 8. Publication Authorization & GitHub Draft PR                     */}
      {/* ------------------------------------------------------------------ */}
      <div id="section-publication">
        <PublicationPanel
          task={task}
          workspace={workspace}
        />
      </div>

      {/* ------------------------------------------------------------------ */}
      {/* 9. Chronological Event Timeline                                    */}
      {/* ------------------------------------------------------------------ */}
      <div id="section-timeline">
        <ExecutionTimeline taskId={task.task_id} />
      </div>

      <ToolApprovalModal
        taskId={task.task_id}
        approvals={mergedToolApprovals}
        onResolved={(id) => {
          dismissApproval(id);
          setDismissedIds((prev) => (prev.includes(id) ? prev : [...prev, id]));
        }}
        onDismiss={(id) => {
          dismissApproval(id);
          setDismissedIds((prev) => (prev.includes(id) ? prev : [...prev, id]));
        }}
      />
    </div>
  );
}
