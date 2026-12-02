import { useEffect, useState } from 'react';
import { ShieldAlert, Check, X, Loader2 } from 'lucide-react';
import { useApproveTool, useRejectTool } from '../../hooks/useTasks';
import type { LiveToolApprovalItem } from '../../hooks/useRealtimeTasks';

export interface ToolApprovalModalProps {
  taskId: string;
  approvals: LiveToolApprovalItem[];
  onResolved?: (approvalId: string) => void;
  onDismiss?: (approvalId: string) => void;
}

export function ToolApprovalModal({
  taskId,
  approvals,
  onResolved,
  onDismiss,
}: ToolApprovalModalProps) {
  if (!taskId || approvals.length === 0) return null;

  const current = approvals[0];
  return (
    <ToolApprovalModalBody
      key={current.approval_id}
      taskId={taskId}
      approval={current}
      remainingCount={approvals.length - 1}
      onResolved={onResolved}
      onDismiss={onDismiss}
    />
  );
}

interface ToolApprovalModalBodyProps {
  taskId: string;
  approval: LiveToolApprovalItem;
  remainingCount: number;
  onResolved?: (approvalId: string) => void;
  onDismiss?: (approvalId: string) => void;
}

function ToolApprovalModalBody({
  taskId,
  approval,
  remainingCount,
  onResolved,
  onDismiss,
}: ToolApprovalModalBodyProps) {
  const approveMutation = useApproveTool(taskId);
  const rejectMutation = useRejectTool(taskId);
  const [notes, setNotes] = useState('');
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const isBusy = approveMutation.isPending || rejectMutation.isPending;

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !isBusy) {
        onDismiss?.(approval.approval_id);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [approval.approval_id, isBusy, onDismiss]);

  async function handleApprove() {
    setErrorMsg(null);
    try {
      await approveMutation.mutateAsync({
        approvalId: approval.approval_id,
        feedback: notes.trim() || undefined,
      });
      onResolved?.(approval.approval_id);
    } catch (err: any) {
      setErrorMsg(err?.message || 'Failed to approve tool execution.');
    }
  }

  async function handleReject() {
    setErrorMsg(null);
    try {
      await rejectMutation.mutateAsync({
        approvalId: approval.approval_id,
        reason: notes.trim() || 'Denied by human operator.',
      });
      onResolved?.(approval.approval_id);
    } catch (err: any) {
      setErrorMsg(err?.message || 'Failed to reject tool execution.');
    }
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="tool-approval-modal-title"
      data-testid="tool-approval-modal"
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
    >
      <div className="w-full max-w-lg rounded-xl border border-amber-500/40 bg-card shadow-2xl p-5 space-y-4">
        <div className="flex items-start justify-between gap-3">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="h-9 w-9 rounded-lg bg-amber-500/15 border border-amber-500/30 flex items-center justify-center text-amber-600 dark:text-amber-400 shrink-0">
              <ShieldAlert className="h-5 w-5" />
            </div>
            <div className="min-w-0">
              <h3 id="tool-approval-modal-title" className="text-sm font-bold text-foreground">
                Tool Execution Approval Required
              </h3>
              <p className="text-[11px] text-muted-foreground">
                High-risk or policy-gated action awaiting operator decision.
                {remainingCount > 0 ? ` (${remainingCount} more pending)` : ''}
              </p>
            </div>
          </div>
          {onDismiss && (
            <button
              type="button"
              disabled={isBusy}
              onClick={() => onDismiss(approval.approval_id)}
              aria-label="Dismiss approval dialog"
              className="p-1 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted cursor-pointer disabled:opacity-50"
            >
              <X className="h-4 w-4" />
            </button>
          )}
        </div>

        <div className="space-y-2 rounded-lg border border-border bg-background/60 p-3 text-xs">
          <div className="flex items-center justify-between gap-2">
            <span className="font-mono font-bold text-foreground">{approval.tool_name}</span>
            {approval.risk_tier && (
              <span className="px-2 py-0.5 rounded bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-500/30 font-mono text-[10px] uppercase font-bold">
                {approval.risk_tier}
              </span>
            )}
          </div>
          {approval.reason && (
            <p className="text-muted-foreground text-[11px]">{approval.reason}</p>
          )}
          <pre className="max-h-40 overflow-auto rounded bg-muted/40 p-2 font-mono text-[11px] text-foreground whitespace-pre-wrap break-all">
            {JSON.stringify(approval.arguments_preview ?? {}, null, 2)}
          </pre>
        </div>

        <div className="space-y-1.5">
          <label htmlFor="tool-approval-notes" className="text-xs font-semibold text-foreground block">
            Operator Notes / Reason (optional)
          </label>
          <input
            id="tool-approval-notes"
            type="text"
            value={notes}
            onChange={(e) => setNotes(e.target.value)}
            placeholder="Add justification or rejection reason..."
            className="w-full px-3 py-1.5 text-xs rounded-lg border border-border bg-background text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          />
        </div>

        {errorMsg && (
          <div className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
            {errorMsg}
          </div>
        )}

        <div className="flex items-center justify-end gap-2 pt-2 border-t border-border/60">
          <button
            type="button"
            disabled={isBusy}
            onClick={handleReject}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-rose-500/40 bg-rose-500/10 text-rose-700 dark:text-rose-300 text-xs font-semibold hover:bg-rose-500/20 cursor-pointer disabled:opacity-50"
          >
            {rejectMutation.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <X className="h-3.5 w-3.5" />}
            <span>Deny</span>
          </button>
          <button
            type="button"
            disabled={isBusy}
            onClick={handleApprove}
            className="inline-flex items-center gap-1.5 px-4 py-1.5 rounded-lg bg-emerald-700 hover:bg-emerald-600 text-white text-xs font-semibold cursor-pointer disabled:opacity-50"
          >
            {approveMutation.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5" />}
            <span>Approve Tool</span>
          </button>
        </div>
      </div>
    </div>
  );
}
