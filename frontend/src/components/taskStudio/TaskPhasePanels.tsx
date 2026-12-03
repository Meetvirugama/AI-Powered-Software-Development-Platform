import React, { memo } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  Clock,
  ExternalLink,
  FileCode,
  FlaskConical,
  GitBranch,
  GitCommit,
  GitPullRequest,
  Loader2,
  Pause,
  Play,
  RotateCcw,
  ShieldCheck,
  Terminal,
  Wrench,
} from 'lucide-react';
import { cn } from '../../lib/utils';
import { Button } from '../ui/Button';
import { Badge } from '../ui/Badge';
import type { PlanStep, TaskPlan } from '../../types/task';
import { CodeChangesPanel } from '../tasks/CodeChangesPanel';
import { TestExecutionPanel } from '../tasks/TestExecutionPanel';
import { VerificationPanel } from '../tasks/VerificationPanel';
import { SafeExternalLink } from '../shared/SafeExternalLink';

export interface RepositoryTaskPlanTabProps {
  taskDetail: any;
  latestPlan: TaskPlan | null | any;
  showRevisionInput: boolean;
  setShowRevisionInput: (v: boolean) => void;
  showRejectionInput: boolean;
  setShowRejectionInput: (v: boolean) => void;
  revisionNotes: string;
  setRevisionNotes: (v: string) => void;
  rejectionReason: string;
  setRejectionReason: (v: string) => void;
  approvalComment: string;
  approvalBlocked: boolean;
  setApprovalComment: (v: string) => void;
  actionBusy: string | null;
  handleGenerateOrRevisePlan: () => void;
  handleRejectPlan: () => void;
  handleApprovePlan: () => void;
}

export const RepositoryTaskPlanTab: React.FC<RepositoryTaskPlanTabProps> = memo(
  ({
    taskDetail,
    latestPlan,
    showRevisionInput,
    setShowRevisionInput,
    showRejectionInput,
    setShowRejectionInput,
    revisionNotes,
    setRevisionNotes,
    rejectionReason,
    setRejectionReason,
    approvalComment,
    approvalBlocked,
    setApprovalComment,
    actionBusy,
    handleGenerateOrRevisePlan,
    handleRejectPlan,
    handleApprovePlan,
  }) => (
    <div className="space-y-4 animate-in fade-in duration-150">
      {taskDetail.status === 'PENDING_APPROVAL' && latestPlan && (
        <div className="rounded-xl border border-emerald-500/40 bg-emerald-500/5 p-4.5 space-y-3">
          <div className="flex items-center justify-between gap-2 flex-wrap">
            <div className="flex items-center gap-2">
              <CheckCircle2 className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />
              <span className="text-xs font-bold text-foreground">
                Plan v{latestPlan.plan_version} {approvalBlocked ? 'Needs Attention' : 'Ready for Approval'}
              </span>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => setShowRevisionInput(!showRevisionInput)}
                className="text-xs text-muted-foreground hover:text-foreground underline cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
              >
                {showRevisionInput ? 'Hide Revision Notes' : 'Request Revision'}
              </button>
              <button
                type="button"
                onClick={() => setShowRejectionInput(!showRejectionInput)}
                className="text-xs text-rose-700 hover:text-rose-800 dark:text-rose-400 dark:hover:text-rose-300 underline cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
              >
                {showRejectionInput ? 'Hide Rejection' : 'Reject'}
              </button>
            </div>
          </div>

          {showRevisionInput && (
            <div className="flex flex-col sm:flex-row sm:items-center gap-2 pt-2 border-t border-border/40">
              <input
                type="text"
                aria-label="Revision notes"
                placeholder="Provide feedback to refine the plan..."
                value={revisionNotes}
                onChange={(e) => setRevisionNotes(e.target.value)}
                className="flex-1 min-w-0 px-3 py-1.5 text-xs rounded-lg border border-border bg-background text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              />
              <button
                type="button"
                disabled={actionBusy !== null || !revisionNotes.trim()}
                onClick={handleGenerateOrRevisePlan}
                className="px-3 py-1.5 text-xs font-semibold rounded-lg bg-card border border-border hover:bg-accent cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                Synthesize v{latestPlan.plan_version + 1}
              </button>
            </div>
          )}

          {showRejectionInput && (
            <div className="flex flex-col sm:flex-row sm:items-center gap-2 pt-2 border-t border-border/40">
              <input
                type="text"
                aria-label="Rejection reason"
                placeholder="Reason for rejecting plan..."
                value={rejectionReason}
                onChange={(e) => setRejectionReason(e.target.value)}
                className="flex-1 min-w-0 px-3 py-1.5 text-xs rounded-lg border border-rose-500/40 bg-background text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              />
              <button
                type="button"
                disabled={actionBusy !== null}
                onClick={handleRejectPlan}
                className="px-3 py-1.5 text-xs font-semibold rounded-lg bg-rose-700 text-white hover:bg-rose-600 cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                Reject Plan
              </button>
            </div>
          )}

          <div className="flex flex-col sm:flex-row sm:items-center gap-2.5 pt-1">
            <input
              type="text"
              aria-label="Optional approval comment"
              placeholder="Optional approval comment..."
              value={approvalComment}
              onChange={(e) => setApprovalComment(e.target.value)}
              className="flex-1 min-w-0 px-3 py-1.5 text-xs rounded-lg border border-border bg-background text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
            <button
              type="button"
              disabled={actionBusy !== null || approvalBlocked}
              onClick={handleApprovePlan}
              className="px-4 py-1.5 text-xs font-bold rounded-lg bg-emerald-700 hover:bg-emerald-600 text-white transition-colors cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              Approve Plan
            </button>
          </div>
        </div>
      )}

      {latestPlan ? (
        <div className="ci-card-surface p-5 space-y-4">
          <div className="space-y-2">
            <div className="flex items-center justify-between gap-2 flex-wrap">
              <div className="text-[11px] font-mono uppercase tracking-[0.06em] text-muted-foreground font-semibold">
                AI Implementation Plan (v{latestPlan.plan_version})
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {latestPlan.intent && (
                  <Badge tone="signal">
                    <Wrench className="h-3 w-3" aria-hidden="true" />
                    <span>Intent: {latestPlan.intent.toUpperCase()}</span>
                  </Badge>
                )}
                {latestPlan.critic_score !== undefined && (
                  <Badge tone={latestPlan.critic_score >= 80 ? 'success' : 'warning'} className="tabular-nums">
                    <ShieldCheck className="h-3 w-3" aria-hidden="true" />
                    <span>Critic Score: {latestPlan.critic_score}/100</span>
                  </Badge>
                )}
              </div>
            </div>
            <p className="text-sm font-medium text-foreground leading-snug break-words max-w-[65ch]">
              {latestPlan.summary}
            </p>
            {latestPlan.problem_statement && (
              <p className="text-xs text-muted-foreground break-words pt-1 max-w-[65ch]">
                {latestPlan.problem_statement}
              </p>
            )}
            {latestPlan.critic_notes && latestPlan.critic_notes.length > 0 && (
              <div className="mt-2 p-2.5 rounded-md bg-amber-500/[0.06] border border-amber-500/25 border-l-[3px] border-l-amber-500 text-xs text-amber-800 dark:text-amber-300 space-y-1">
                <div className="font-semibold text-[11px] uppercase tracking-wider flex items-center gap-1.5">
                  <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Adversarial Critic Notes:</span>
                </div>
                <ul className="list-disc list-inside space-y-0.5 text-[11px] text-muted-foreground">
                  {latestPlan.critic_notes.map((note: string, idx: number) => (
                    <li key={idx}>{note}</li>
                  ))}
                </ul>
              </div>
            )}
          </div>

          <div className="space-y-2">
            <div className="text-[11px] font-mono uppercase tracking-[0.06em] text-muted-foreground font-semibold tabular-nums">
              Ordered Execution Steps ({latestPlan.steps?.length ?? 0})
            </div>
            <div className="space-y-2">
              {latestPlan.steps?.map((s: PlanStep, idx: number) => (
                <div
                  key={s.step_id || idx}
                  className="p-3 rounded-md bg-muted/20 border border-border space-y-1.5 text-xs"
                >
                  <div className="flex items-center justify-between gap-2 flex-wrap">
                    <div className="flex flex-wrap items-center gap-2 min-w-0">
                      <span className="font-mono text-[10px] text-foreground font-semibold px-1.5 py-0.5 rounded bg-background border border-border shrink-0 tabular-nums">
                        Step {idx + 1}
                      </span>
                      <span className="font-mono text-[10px] uppercase font-semibold text-muted-foreground px-1.5 py-0.5 rounded bg-muted shrink-0">
                        {s.action_type || s.step_type || 'modify'}
                      </span>
                      <span className="font-semibold text-foreground break-words">{s.description}</span>
                    </div>
                    {s.risk_level && (
                      <Badge
                        tone={s.risk_level === 'low' ? 'neutral' : 'warning'}
                        className="shrink-0 uppercase"
                      >
                        Risk: {s.risk_level}
                      </Badge>
                    )}
                  </div>

                  {s.expected_files && s.expected_files.length > 0 && (
                    <div className="text-[11px] font-mono text-muted-foreground flex items-center gap-1.5 flex-wrap pt-0.5">
                      <FileCode className="h-3 w-3 text-primary/70 shrink-0" />
                      <span>Target Files:</span>
                      {s.expected_files.map((f: string) => (
                        <span
                          key={f}
                          className="px-1.5 py-0.5 rounded bg-background border border-border text-[10px] break-all"
                        >
                          {f}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              ))}
            </div>
          </div>
        </div>
      ) : (
        <div className="p-8 text-center text-xs text-muted-foreground space-y-3 ci-card-surface">
          <p>No implementation plan generated yet.</p>
          <Button
            type="button"
            variant="cta"
            size="sm"
            onClick={handleGenerateOrRevisePlan}
          >
            Synthesize Plan
          </Button>
        </div>
      )}

      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div className="ci-card-surface p-4 space-y-2">
          <div className="text-[11px] font-mono uppercase tracking-[0.06em] text-muted-foreground font-semibold tabular-nums">
            Requirements ({taskDetail.requirements?.length ?? 0})
          </div>
          <div className="space-y-1 text-xs">
            {taskDetail.requirements && taskDetail.requirements.length > 0 ? (
              taskDetail.requirements.map((r: any) => (
                <div key={r.id} className="text-foreground/90 break-words">
                  • {r.description}
                </div>
              ))
            ) : (
              <div className="text-muted-foreground">Autonomous functional repair.</div>
            )}
          </div>
        </div>

        <div className="ci-card-surface p-4 space-y-2">
          <div className="text-[11px] font-mono uppercase tracking-[0.06em] text-rose-700 dark:text-rose-400 font-semibold">
            Protected Safety Boundaries
          </div>
          <div className="space-y-1 text-xs text-muted-foreground">
            <p>Strictly shielded from modification:</p>
            <div className="flex flex-wrap items-center gap-1.5 font-mono text-[11px] text-rose-700 dark:text-rose-300 pt-1">
              {(() => {
                const dynamicForbidden = Array.from(
                  new Set<string>(
                    (taskDetail?.constraints ?? []).flatMap((c: any) =>
                      Array.isArray(c?.forbidden_files) ? c.forbidden_files.map(String) : []
                    )
                  )
                );
                const boundaries =
                  dynamicForbidden.length > 0 ? dynamicForbidden : ['.env', '.github/workflows/deploy.yml'];
                return boundaries.map((item) => (
                  <span
                    key={item}
                    className="px-2 py-0.5 rounded bg-rose-500/[0.08] border border-rose-500/30 break-all"
                  >
                    {item}
                  </span>
                ));
              })()}
            </div>
          </div>
        </div>
      </div>
    </div>
  )
);
RepositoryTaskPlanTab.displayName = 'RepositoryTaskPlanTab';

export interface WorkflowStepStatusSnapshot {
  status?: string;
  current_step?: string | null;
  completed_steps?: string[];
  step_records?: Record<string, { status?: string }>;
}

function resolvePlanStepStatus(
  step: PlanStep,
  index: number,
  taskStatus?: string,
  workflowStatus?: WorkflowStepStatusSnapshot | null
): 'COMPLETED' | 'IN_PROGRESS' | 'FAILED' | 'PENDING' {
  const stepKey = step.step_id || `step-${index + 1}`;
  const normalizedKeys = new Set([stepKey, `step_${index + 1}`, `step-${index + 1}`]);

  const directRecord = workflowStatus?.step_records?.[stepKey]?.status;
  if (directRecord) {
    const upper = directRecord.toUpperCase();
    if (upper === 'COMPLETED') return 'COMPLETED';
    if (upper === 'FAILED') return 'FAILED';
    if (upper === 'RUNNING' || upper === 'IN_PROGRESS') return 'IN_PROGRESS';
  }

  if (workflowStatus?.completed_steps?.some((k) => normalizedKeys.has(k))) {
    return 'COMPLETED';
  }
  if (workflowStatus?.current_step && normalizedKeys.has(workflowStatus.current_step)) {
    return workflowStatus.status === 'FAILED' ? 'FAILED' : 'IN_PROGRESS';
  }

  if (['READY_FOR_PUBLICATION', 'DRAFT_PR_CREATED', 'COMPLETED', 'VERIFYING', 'TESTING'].includes(taskStatus || '')) {
    return 'COMPLETED';
  }
  if (taskStatus === 'EXECUTING' && index === 0 && !workflowStatus?.completed_steps?.length && !workflowStatus?.current_step) {
    return 'IN_PROGRESS';
  }
  if ((taskStatus === 'FAILED' || taskStatus === 'RECOVERY_REQUIRED') && index === 0 && !workflowStatus?.current_step) {
    return 'FAILED';
  }
  return 'PENDING';
}

export interface RepositoryTaskWorkspaceTabProps {
  hasWorkspace: boolean;
  workspaceMeta: any;
  latestPlan: any;
  actionBusy: string | null;
  handlePauseTask: () => void;
  handleResumeTask: () => void;
  handleCommitChanges: () => void;
  handleExecuteTask: (runSteps?: boolean) => void;
  taskStatus?: string;
  workflowStatus?: WorkflowStepStatusSnapshot | null;
  handleRecoverTask?: () => void;
}

export const RepositoryTaskWorkspaceTab: React.FC<RepositoryTaskWorkspaceTabProps> = memo(
  ({
    hasWorkspace,
    workspaceMeta,
    latestPlan,
    actionBusy,
    handlePauseTask,
    handleResumeTask,
    handleCommitChanges,
    handleExecuteTask,
    taskStatus,
    workflowStatus,
    handleRecoverTask,
  }) => {
    const isFailedOrRecover = taskStatus === 'FAILED' || taskStatus === 'RECOVERY_REQUIRED';

    return (
      <div className="space-y-4">
        {isFailedOrRecover && (
          <div className="flex flex-wrap items-center justify-between gap-2 p-3 rounded-lg bg-rose-500/[0.06] border border-rose-500/25 border-l-[3px] border-l-rose-600 text-rose-800 dark:text-rose-200 text-xs">
            <div className="flex items-center gap-2 min-w-0">
              <AlertCircle className="h-4 w-4 shrink-0" aria-hidden="true" />
              <span>
                Task execution interrupted. Click <strong>Recover Task</strong> to reconcile state and resume safely.
              </span>
            </div>
            {handleRecoverTask && (
              <Button
                type="button"
                variant="destructive"
                size="sm"
                disabled={actionBusy !== null}
                onClick={handleRecoverTask}
                className="shrink-0"
              >
                <RotateCcw className="h-3 w-3" aria-hidden="true" />
                <span>Recover Task</span>
              </Button>
            )}
          </div>
        )}

        {hasWorkspace && workspaceMeta ? (
          <div className="ci-card-surface p-4 sm:p-5 space-y-4">
            <div className="flex items-center justify-between gap-3 flex-wrap">
              <div className="flex flex-wrap items-center gap-2 min-w-0">
                <Terminal className="h-4 w-4 text-muted-foreground shrink-0" aria-hidden="true" />
                <h3 className="text-[11px] font-mono font-semibold uppercase tracking-[0.06em] text-muted-foreground">
                  Isolated Sandbox Status
                </h3>
                <Badge tone="neutral">{workspaceMeta.status}</Badge>
              </div>

              <div className="flex flex-wrap items-center gap-2">
                {isFailedOrRecover ? (
                  handleRecoverTask && (
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      disabled={actionBusy !== null}
                      onClick={handleRecoverTask}
                    >
                      <RotateCcw className="h-3 w-3" aria-hidden="true" />
                      <span>Recover</span>
                    </Button>
                  )
                ) : (
                  <>
                    {workspaceMeta.status === 'IN_USE' && (
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        disabled={actionBusy !== null}
                        onClick={handlePauseTask}
                      >
                        <Pause className="h-3 w-3" aria-hidden="true" />
                        <span>Pause</span>
                      </Button>
                    )}
                    {workspaceMeta.status === 'STOPPED' && (
                      <Button
                        type="button"
                        variant="cta"
                        size="sm"
                        disabled={actionBusy !== null}
                        onClick={handleResumeTask}
                      >
                        <Play className="h-3 w-3" aria-hidden="true" />
                        <span>Resume</span>
                      </Button>
                    )}
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      disabled={actionBusy !== null}
                      onClick={handleCommitChanges}
                    >
                      <GitCommit className="h-3 w-3" aria-hidden="true" />
                      <span>Commit</span>
                    </Button>
                  </>
                )}
              </div>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
              <div className="p-2.5 rounded-md bg-muted/20 border border-border space-y-1 min-w-0">
                <span className="text-[10px] font-mono text-muted-foreground uppercase">Isolated Branch</span>
                <div className="font-mono text-xs text-foreground font-semibold flex items-center gap-1.5 min-w-0">
                  <GitBranch className="h-3.5 w-3.5 text-signal dark:text-signal-secondary shrink-0" aria-hidden="true" />
                  <span className="truncate">{workspaceMeta.branch_name}</span>
                </div>
              </div>

              <div className="p-2.5 rounded-md bg-muted/20 border border-border space-y-1 min-w-0">
                <span className="text-[10px] font-mono text-muted-foreground uppercase">Sandbox Location</span>
                <div
                  className="font-mono text-[11px] text-muted-foreground truncate"
                  title={workspaceMeta.workspace_path}
                >
                  {workspaceMeta.workspace_path}
                </div>
              </div>
            </div>

            <div className="p-3 rounded-md bg-muted/20 border border-border space-y-2">
              <div className="text-[10px] font-mono uppercase text-muted-foreground font-semibold tracking-[0.06em]">
                Step Execution Progress
              </div>
              <div className="space-y-1.5">
                {latestPlan?.steps?.map((s: PlanStep, i: number) => {
                  const stepStatus = resolvePlanStepStatus(s, i, taskStatus, workflowStatus);

                  return (
                    <div
                      key={s.step_id || i}
                      className="flex flex-wrap items-center justify-between gap-2 text-xs py-1.5 px-2.5 rounded bg-background/70 border border-border/60"
                    >
                      <div className="flex items-center gap-2 min-w-0">
                        {stepStatus === 'COMPLETED' && (
                          <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400 shrink-0" aria-hidden="true" />
                        )}
                        {stepStatus === 'IN_PROGRESS' && (
                          <Loader2 className="h-3.5 w-3.5 text-signal dark:text-signal-secondary animate-spin shrink-0" aria-hidden="true" />
                        )}
                        {stepStatus === 'FAILED' && (
                          <AlertCircle className="h-3.5 w-3.5 text-rose-600 dark:text-rose-400 shrink-0" aria-hidden="true" />
                        )}
                        {stepStatus === 'PENDING' && (
                          <Clock className="h-3.5 w-3.5 text-muted-foreground shrink-0" aria-hidden="true" />
                        )}
                        <span className="font-semibold text-foreground break-words">
                          Step {i + 1}: {s.description}
                        </span>
                      </div>
                      <span
                        className={cn(
                          'font-mono text-[10px] font-semibold uppercase shrink-0',
                          stepStatus === 'COMPLETED'
                            ? 'text-emerald-700 dark:text-emerald-400'
                            : stepStatus === 'FAILED'
                            ? 'text-rose-700 dark:text-rose-400'
                            : stepStatus === 'IN_PROGRESS'
                            ? 'text-orange-700 dark:text-signal-secondary'
                            : 'text-muted-foreground'
                        )}
                      >
                        {stepStatus}
                      </span>
                    </div>
                  );
                })}
              </div>
            </div>
          </div>
        ) : (
          <div className="p-8 text-center text-xs text-muted-foreground space-y-3 ci-card-surface">
            <Terminal className="h-8 w-8 text-muted-foreground/40 mx-auto" aria-hidden="true" />
            <p>Workspace has not been provisioned yet.</p>
            <Button
              type="button"
              variant="cta"
              size="sm"
              onClick={() => handleExecuteTask(true)}
            >
              Start Workspace Execution
            </Button>
          </div>
        )}
      </div>
    );
  }
);
RepositoryTaskWorkspaceTab.displayName = 'RepositoryTaskWorkspaceTab';

export interface RepositoryTaskTestsTabProps {
  taskId: string;
  testResults: any;
  actionBusy: string | null;
  repairAttemptsUsed: number;
  repairAttemptsMax: number;
  handleRunTests: () => void;
  handleRunRepair: () => void;
  testRunnerLabel?: string;
}

export const RepositoryTaskTestsTab: React.FC<RepositoryTaskTestsTabProps> = memo(
  ({
    taskId,
    testResults,
    actionBusy,
    repairAttemptsUsed,
    repairAttemptsMax,
    handleRunTests,
    handleRunRepair,
    testRunnerLabel,
  }) => (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div>
          <h3 className="text-[11px] font-mono font-semibold uppercase tracking-[0.06em] text-muted-foreground">
            Automated Test Suite &amp; Bounded Self-Repair
          </h3>
          <p className="text-xs text-muted-foreground pt-0.5">
            Validates repository functionality on the isolated sandbox branch.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="cta"
            size="sm"
            disabled={actionBusy !== null}
            onClick={handleRunTests}
          >
            <FlaskConical className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{testRunnerLabel || 'Run Tests'}</span>
          </Button>

          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={actionBusy !== null || repairAttemptsUsed >= repairAttemptsMax}
            onClick={handleRunRepair}
            className="tabular-nums"
          >
            <Wrench className="h-3.5 w-3.5" aria-hidden="true" />
            <span>
              Self-Repair ({repairAttemptsUsed}/{repairAttemptsMax})
            </span>
          </Button>
        </div>
      </div>

      <TestExecutionPanel taskId={taskId} testResults={testResults} />
    </div>
  )
);
RepositoryTaskTestsTab.displayName = 'RepositoryTaskTestsTab';

export interface RepositoryTaskChangesTabProps {
  taskId: string;
  repositoryId: string;
  plannedTargetFiles: string[];
  canRevert?: boolean;
}

export const RepositoryTaskChangesTab: React.FC<RepositoryTaskChangesTabProps> = memo(
  ({ taskId, repositoryId, plannedTargetFiles, canRevert }) => (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-3">
        <div>
          <h3 className="text-[11px] font-mono font-semibold uppercase tracking-[0.06em] text-muted-foreground">
            Workspace Code Changes
          </h3>
          <p className="text-xs text-muted-foreground pt-0.5">
            Inspect modifications made on the sandbox branch before committing.
          </p>
        </div>
      </div>

      <CodeChangesPanel
        taskId={taskId}
        repositoryId={repositoryId}
        plannedTargetFiles={plannedTargetFiles}
        canRevert={canRevert}
      />
    </div>
  )
);
RepositoryTaskChangesTab.displayName = 'RepositoryTaskChangesTab';

export interface RepositoryTaskVerificationTabProps {
  taskId: string;
  currentRevision?: string | null;
  actionBusy: string | null;
  handleRunVerification: () => void;
}

export const RepositoryTaskVerificationTab: React.FC<RepositoryTaskVerificationTabProps> = memo(
  ({ taskId, currentRevision, actionBusy, handleRunVerification }) => (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div>
          <h3 className="text-[11px] font-mono font-semibold uppercase tracking-[0.06em] text-muted-foreground">
            Independent Quality &amp; Security Verification
          </h3>
          <p className="text-xs text-muted-foreground pt-0.5">
            5-point validation across tests, diff scope, secret detection, static analysis, and review.
          </p>
        </div>

        <Button
          type="button"
          variant="cta"
          size="sm"
          disabled={actionBusy !== null}
          onClick={handleRunVerification}
        >
          <ShieldCheck className="h-3.5 w-3.5" aria-hidden="true" />
          <span>Run Verification</span>
        </Button>
      </div>

      <VerificationPanel taskId={taskId} currentRevision={currentRevision} />
    </div>
  )
);
RepositoryTaskVerificationTab.displayName = 'RepositoryTaskVerificationTab';

export interface RepositoryTaskPrTabProps {
  draftPR: any;
  verificationResult: any;
  publicationAuthorized: boolean;
  setPublicationAuthorized: (v: boolean) => void;
  actionBusy: string | null;
  handleCreateDraftPR: () => void;
}

export const RepositoryTaskPrTab: React.FC<RepositoryTaskPrTabProps> = memo(
  ({
    draftPR,
    verificationResult,
    publicationAuthorized,
    setPublicationAuthorized,
    actionBusy,
    handleCreateDraftPR,
  }) => (
    <div className="space-y-4">
      {draftPR ? (
        <div className="ci-card-surface border-l-[3px] border-l-emerald-600 p-5 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <GitPullRequest className="h-5 w-5 text-emerald-700 dark:text-emerald-400 shrink-0" aria-hidden="true" />
              <h3 className="text-sm font-semibold text-foreground tabular-nums">
                Draft Pull Request #{draftPR.pr_number} Active
              </h3>
            </div>
            <SafeExternalLink
              href={draftPR.pr_url}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-md bg-cta text-cta-foreground hover:brightness-95 text-xs font-semibold transition-[filter,transform] shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <span>Open on GitHub</span>
              <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
            </SafeExternalLink>
          </div>
          <p className="text-xs text-muted-foreground leading-relaxed max-w-[65ch]">
            The draft pull request has been published to GitHub. Changes are verified and ready for human review.
          </p>
          <div className="text-[11px] font-mono text-muted-foreground flex flex-wrap items-center gap-2 sm:gap-3 pt-1">
            <span className="break-all">Branch: {draftPR.head_branch || draftPR.pr_id}</span>
            <span>→</span>
            <span className="break-all">Target: {draftPR.base_branch}</span>
          </div>
        </div>
      ) : (
        <div className="ci-card-surface p-5 space-y-4">
          <div>
            <h3 className="text-[11px] font-mono font-semibold uppercase tracking-[0.06em] text-muted-foreground">
              Publish GitHub Draft Pull Request
            </h3>
            <p className="text-xs text-muted-foreground pt-1">
              Push isolated task branch and open a review-ready Draft PR on GitHub.
            </p>
          </div>

          <div className="p-3.5 rounded-md bg-muted/30 border border-border space-y-2 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-semibold text-foreground">Verification Requirement</span>
              <Badge tone={verificationResult?.status === 'PASS' ? 'success' : 'neutral'}>
                {verificationResult?.status || 'REQUIRES VERIFICATION'}
              </Badge>
            </div>
            <p className="text-muted-foreground text-[11px]">
              The branch can be published after independent verification and approval of its commit.
            </p>
            {verificationResult?.status === 'PASS' && (
              <code className="block font-mono text-[11px] text-foreground break-all">
                {verificationResult.verified_revision}
              </code>
            )}
          </div>

          {(() => {
            const canAuthorize = Boolean(
              verificationResult?.status === 'PASS' && verificationResult?.verified_revision
            );
            return (
              <>
                <label
                  className={cn(
                    'flex items-start gap-2.5 text-xs pt-1',
                    canAuthorize ? 'text-foreground cursor-pointer' : 'text-muted-foreground opacity-60 cursor-not-allowed'
                  )}
                >
                  <input
                    type="checkbox"
                    checked={publicationAuthorized}
                    disabled={!canAuthorize}
                    onChange={(e) => setPublicationAuthorized(e.target.checked)}
                    className="mt-0.5 rounded border-border accent-cta text-signal focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
                  />
                  <span>
                    I authorize pushing the isolated task branch to remote GitHub and creating a Draft Pull Request.
                  </span>
                </label>

                <Button
                  type="button"
                  variant={publicationAuthorized && canAuthorize ? 'cta' : 'secondary'}
                  disabled={actionBusy !== null || !publicationAuthorized || !canAuthorize}
                  onClick={handleCreateDraftPR}
                >
                  <GitPullRequest className="h-4 w-4" aria-hidden="true" />
                  <span>Publish Draft Pull Request</span>
                </Button>
              </>
            );
          })()}
        </div>
      )}
    </div>
  )
);
RepositoryTaskPrTab.displayName = 'RepositoryTaskPrTab';
