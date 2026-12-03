import { useState } from 'react';
import {
  CheckCircle2,
  XCircle,
  Shield,
  Clock,
  RefreshCw,
  Wrench,
  FileCode2,
  ExternalLink,
  AlertTriangle,
} from 'lucide-react';
import {
  useTaskEvents,
  useTaskApprovals,
  useApproveTool,
  useRejectTool,
} from '../../hooks/useTasks';
import type { TaskDetailResponse, TaskApproval } from '../../types/task';
import { LoadingSpinner } from '../shared/LoadingSpinner';
import { ErrorMessage } from '../shared/ErrorMessage';
import { getDecisionPlanVersion } from '../../lib/taskUtils';
import { Badge } from '../ui/Badge';
import { Button } from '../ui/Button';
import { cn } from '../../lib/utils';

export interface ApprovalHistoryPanelProps {
  taskId: string;
  task: TaskDetailResponse;
  className?: string;
}

function formatDate(dateStr?: string | null): string {
  if (!dateStr) return '';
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

export function ApprovalHistoryPanel({
  taskId,
  task,
  className,
}: ApprovalHistoryPanelProps) {
  const {
    data: eventsData,
    isLoading: isEventsLoading,
    isError: isEventsError,
    error: eventsError,
    refetch: refetchEvents,
  } = useTaskEvents(taskId);

  const {
    data: approvalsData,
    isLoading: isApprovalsLoading,
    isError: isApprovalsError,
    error: approvalsError,
    refetch: refetchApprovals,
  } = useTaskApprovals(taskId);

  const approveToolMutation = useApproveTool(taskId);
  const rejectToolMutation = useRejectTool(taskId);

  const [activeTab, setActiveTab] = useState<'all' | 'execution' | 'tools' | 'mcp'>('all');

  const isError = isEventsError || isApprovalsError;
  const error = eventsError || approvalsError;
  const isLoading = isEventsLoading || (isApprovalsLoading && !approvalsData);

  const refetch = () => {
    refetchEvents();
    refetchApprovals();
  };

  const planApprovalEvents = (eventsData?.items || []).filter(
    (e) => e.event_type === 'PLAN_APPROVED' || e.event_type === 'PLAN_REJECTED'
  );

  const toolApprovals: TaskApproval[] = (approvalsData || []).filter(
    (a) => a.approval_type === 'tool'
  );

  const mcpElicitations: TaskApproval[] = (approvalsData || []).filter(
    (a) => a.approval_type === 'mcp_elicitation'
  );

  const totalDecisions = planApprovalEvents.length + toolApprovals.length + mcpElicitations.length;

  return (
    <div
      className={cn(
        'ci-card-surface p-5 space-y-4',
        className
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/80 pb-3">
        <h3 className="text-base font-semibold text-foreground flex items-center gap-2">
          <Shield className="h-4 w-4 text-muted-foreground shrink-0" aria-hidden="true" />
          Approval & Rejection History
        </h3>
        <span className="text-xs font-mono text-muted-foreground tabular-nums">
          {isError ? 'Error' : `${totalDecisions} decision(s)`}
        </span>
      </div>

      {/* Category Filter Tabs when multiple types present */}
      {(toolApprovals.length > 0 || mcpElicitations.length > 0) && !isError && (
        <div className="flex flex-wrap items-center gap-1.5 border-b border-border/60 pb-2 text-xs">
          <button
            type="button"
            aria-pressed={activeTab === 'all'}
            onClick={() => setActiveTab('all')}
            className={cn(
              'px-2.5 py-1 rounded-md font-medium transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring tabular-nums',
              activeTab === 'all'
                ? 'bg-accent text-foreground border border-border'
                : 'text-muted-foreground hover:text-foreground hover:bg-muted/60 border border-transparent'
            )}
          >
            All ({totalDecisions})
          </button>
          <button
            type="button"
            aria-pressed={activeTab === 'execution'}
            onClick={() => setActiveTab('execution')}
            className={cn(
              'px-2.5 py-1 rounded-md font-medium transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring tabular-nums',
              activeTab === 'execution'
                ? 'bg-accent text-foreground border border-border'
                : 'text-muted-foreground hover:text-foreground hover:bg-muted/60 border border-transparent'
            )}
          >
            Execution ({planApprovalEvents.length})
          </button>
          <button
            type="button"
            aria-pressed={activeTab === 'tools'}
            onClick={() => setActiveTab('tools')}
            className={cn(
              'px-2.5 py-1 rounded-md font-medium transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring tabular-nums',
              activeTab === 'tools'
                ? 'bg-accent text-foreground border border-border'
                : 'text-muted-foreground hover:text-foreground hover:bg-muted/60 border border-transparent'
            )}
          >
            Tools ({toolApprovals.length})
          </button>
          <button
            type="button"
            aria-pressed={activeTab === 'mcp'}
            onClick={() => setActiveTab('mcp')}
            className={cn(
              'px-2.5 py-1 rounded-md font-medium transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring tabular-nums',
              activeTab === 'mcp'
                ? 'bg-accent text-foreground border border-border'
                : 'text-muted-foreground hover:text-foreground hover:bg-muted/60 border border-transparent'
            )}
          >
            MCP ({mcpElicitations.length})
          </button>
        </div>
      )}

      {isError ? (
        <div className="space-y-3 py-2">
          <ErrorMessage error={error} message="Failed to load approval history." />
          <div className="flex justify-end">
            <Button
              type="button"
              variant="secondary"
              size="sm"
              onClick={refetch}
            >
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Retry</span>
            </Button>
          </div>
        </div>
      ) : isLoading ? (
        <div className="py-8 text-center">
          <LoadingSpinner size="sm" label="Loading approval records..." />
        </div>
      ) : totalDecisions === 0 ? (
        <div className="py-6 text-center text-muted-foreground space-y-1">
          <p className="text-xs italic">No approval or rejection decisions recorded yet.</p>
          {task.status === 'PENDING_APPROVAL' && (
            <p className="text-[11px] text-amber-700 dark:text-amber-400">
              Awaiting human sign-off on implementation plan v{task.plan_version}.
            </p>
          )}
        </div>
      ) : (
        <div className="space-y-3">
          {/* 1. Plan / Execution Approvals */}
          {(activeTab === 'all' || activeTab === 'execution') &&
            planApprovalEvents.map((evt, idx) => {
              const isApproved = evt.event_type === 'PLAN_APPROVED';
              const notes =
                (evt.details?.notes as string) ||
                (evt.details?.reason as string) ||
                evt.description;
              const decisionVersion = getDecisionPlanVersion(evt, task);

              return (
                <div
                  key={evt.id || idx}
                  className={cn(
                    'p-3.5 rounded-md border text-xs space-y-2',
                    isApproved
                      ? 'border-emerald-500/25 bg-emerald-500/[0.04]'
                      : 'border-rose-500/25 bg-rose-500/[0.04]'
                  )}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge tone="neutral">EXECUTION APPROVAL</Badge>
                      <Badge tone={isApproved ? 'success' : 'danger'}>
                        {isApproved ? (
                          <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
                        ) : (
                          <XCircle className="h-3 w-3" aria-hidden="true" />
                        )}
                        {isApproved ? 'APPROVED' : 'REJECTED'}
                      </Badge>

                      <span
                        className="font-mono text-muted-foreground text-[11px] tabular-nums"
                        data-testid="decision-plan-version"
                      >
                        Plan v{decisionVersion}
                      </span>
                    </div>

                    <div className="flex items-center gap-1 text-[11px] text-muted-foreground tabular-nums">
                      <Clock className="h-3 w-3" aria-hidden="true" />
                      <span>{formatDate(evt.created_at)}</span>
                    </div>
                  </div>

                  {/* Reviewer */}
                  <div className="text-[11px] text-muted-foreground">
                    Decision by:{' '}
                    <span className="font-medium text-foreground">
                      {evt.user_id || 'Human Reviewer'}
                    </span>
                  </div>

                  {/* Decision notes/reason */}
                  {notes && (
                    <div className="p-2.5 rounded-md bg-background/70 border border-border/80 text-foreground/90 font-sans">
                      <span className="font-medium text-muted-foreground mr-1">
                        {isApproved ? 'Notes:' : 'Reason:'}
                      </span>
                      {notes}
                    </div>
                  )}
                </div>
              );
            })}

          {/* 2. Tool Approvals */}
          {(activeTab === 'all' || activeTab === 'tools') &&
            toolApprovals.map((appr) => {
              const isPending = appr.status === 'pending';
              const isApproved = appr.status === 'approved' || appr.status === 'consumed';

              return (
                <div
                  key={appr.id || appr.approval_id}
                  className={cn(
                    'p-3.5 rounded-md border text-xs space-y-2.5',
                    isPending
                      ? 'border-amber-500/30 bg-amber-500/[0.04]'
                      : isApproved
                      ? 'border-emerald-500/25 bg-emerald-500/[0.04]'
                      : 'border-rose-500/25 bg-rose-500/[0.04]'
                  )}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge tone="neutral">
                        <Wrench className="h-3 w-3" aria-hidden="true" />
                        TOOL APPROVAL
                      </Badge>
                      <span className="font-mono font-semibold text-foreground text-xs break-all">
                        {appr.tool_name}
                      </span>
                      {appr.risk_level && (
                        <Badge
                          tone={
                            appr.risk_level === 'critical' || appr.risk_level === 'high'
                              ? 'danger'
                              : 'warning'
                          }
                        >
                          {appr.risk_level}
                        </Badge>
                      )}
                      <Badge tone={isApproved ? 'success' : isPending ? 'warning' : 'danger'}>
                        {appr.status}
                      </Badge>
                    </div>

                    <div className="flex items-center gap-1 text-[11px] text-muted-foreground tabular-nums">
                      <Clock className="h-3 w-3" aria-hidden="true" />
                      <span>{formatDate(appr.created_at)}</span>
                    </div>
                  </div>

                  {/* Canonical Argument Hash */}
                  {appr.argument_hash && (
                    <div className="text-[11px] font-mono text-muted-foreground flex flex-wrap items-center gap-1">
                      <span className="text-foreground/70 font-semibold">Arg Hash:</span>
                      <code className="bg-muted px-1 rounded text-[10px] break-all">{appr.argument_hash}</code>
                    </div>
                  )}

                  {/* Sanitized Arguments with [REDACTED] */}
                  {appr.sanitized_arguments && Object.keys(appr.sanitized_arguments).length > 0 && (
                    <div className="space-y-1">
                      <span className="text-[10px] font-semibold text-muted-foreground uppercase">
                        Sanitized Arguments
                      </span>
                      <pre className="p-2 rounded bg-background/80 border border-border/80 text-[11px] font-mono text-foreground/90 overflow-x-auto max-h-32">
                        {JSON.stringify(appr.sanitized_arguments, null, 2)}
                      </pre>
                    </div>
                  )}

                  {/* Pending Action Controls */}
                  {isPending && appr.id && (
                    <div className="flex flex-wrap items-center justify-end gap-2 pt-2 border-t border-border/60">
                      <Button
                        type="button"
                        variant="destructive"
                        size="sm"
                        disabled={rejectToolMutation.isPending}
                        onClick={() => rejectToolMutation.mutate({ approvalId: appr.id! })}
                      >
                        Reject Tool
                      </Button>
                      <Button
                        type="button"
                        variant="cta"
                        size="sm"
                        disabled={approveToolMutation.isPending}
                        onClick={() => approveToolMutation.mutate({ approvalId: appr.id! })}
                      >
                        Approve Tool
                      </Button>
                    </div>
                  )}
                </div>
              );
            })}

          {/* 3. MCP Elicitations */}
          {(activeTab === 'all' || activeTab === 'mcp') &&
            mcpElicitations.map((elic) => {
              const isPending = elic.status === 'pending';
              const isSubmitted = elic.status === 'approved' || elic.status === 'consumed';

              return (
                <div
                  key={elic.id || elic.approval_id}
                  className={cn(
                    'p-3.5 rounded-md border text-xs space-y-2.5',
                    isPending
                      ? 'border-signal/45 bg-signal-secondary/35 dark:bg-muted/30'
                      : isSubmitted
                      ? 'border-emerald-500/25 bg-emerald-500/[0.04]'
                      : 'border-rose-500/25 bg-rose-500/[0.04]'
                  )}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge tone="signal">
                        {elic.elicitation_type === 'url' ? (
                          <ExternalLink className="h-3 w-3" aria-hidden="true" />
                        ) : (
                          <FileCode2 className="h-3 w-3" aria-hidden="true" />
                        )}
                        MCP {elic.elicitation_type?.toUpperCase() || 'ELICITATION'}
                      </Badge>
                      <span className="font-mono text-muted-foreground text-[11px]">
                        Session: {elic.session_id || 'active'}
                      </span>
                      <Badge tone={isSubmitted ? 'success' : isPending ? 'signal' : 'danger'}>
                        {elic.status}
                      </Badge>
                    </div>

                    <div className="flex items-center gap-1 text-[11px] text-muted-foreground tabular-nums">
                      <Clock className="h-3 w-3" aria-hidden="true" />
                      <span>{formatDate(elic.created_at)}</span>
                    </div>
                  </div>

                  {/* Elicitation Payload / Details */}
                  {elic.elicitation_payload && (
                    <div className="space-y-1">
                      <span className="text-[10px] font-semibold text-muted-foreground uppercase">
                        Request Details
                      </span>
                      <pre className="p-2 rounded bg-background/80 border border-border/80 text-[11px] font-mono text-foreground/90 overflow-x-auto max-h-32">
                        {JSON.stringify(elic.elicitation_payload, null, 2)}
                      </pre>
                    </div>
                  )}

                  {/* Response Summary if responded */}
                  {elic.elicitation_response && Object.keys(elic.elicitation_response).length > 0 && (
                    <div className="space-y-1">
                      <span className="text-[10px] font-semibold text-emerald-700 dark:text-emerald-400 uppercase">
                        Submitted Response
                      </span>
                      <pre className="p-2 rounded bg-background/80 border border-emerald-500/20 text-[11px] font-mono text-emerald-800 dark:text-emerald-300 overflow-x-auto max-h-32">
                        {JSON.stringify(elic.elicitation_response, null, 2)}
                      </pre>
                    </div>
                  )}

                  {/* Non-equivalence Notice */}
                  {isPending && (
                    <div className="flex items-center gap-1 text-[11px] text-amber-800 dark:text-amber-400 bg-amber-500/[0.06] p-2 rounded border border-amber-500/20">
                      <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                      <span>
                        An elicitation response provides required parameters only. It does not authorize tool execution.
                      </span>
                    </div>
                  )}
                </div>
              );
            })}
        </div>
      )}
    </div>
  );
}
