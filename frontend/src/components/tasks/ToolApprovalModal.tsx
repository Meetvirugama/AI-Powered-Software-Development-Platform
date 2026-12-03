import { useEffect, useState } from 'react';
import { ShieldAlert, Check, X, Loader2, ExternalLink } from 'lucide-react';
import { useApproveTool, useRejectTool, useRespondMCPElicitation } from '../../hooks/useTasks';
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

function buildInitialFormData(properties?: Record<string, any>): Record<string, unknown> {
  if (!properties) return {};
  const init: Record<string, unknown> = {};
  for (const [key, prop] of Object.entries(properties)) {
    if (prop?.default !== undefined) {
      init[key] = prop.default;
    } else if (prop?.type === 'boolean') {
      init[key] = false;
    } else {
      init[key] = '';
    }
  }
  return init;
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
  const elicitationMutation = useRespondMCPElicitation(taskId);

  const isElicitation = approval.approval_type === 'mcp_elicitation';
  const elicitationType = approval.elicitation_type || (approval.elicitation_payload?.url ? 'url' : 'form');
  const schemaObj = (approval.elicitation_payload?.requestedSchema ||
    approval.elicitation_payload?.schema ||
    {}) as {
    properties?: Record<string, { type?: string; title?: string; description?: string; default?: unknown }>;
    required?: string[];
  };
  const schemaProps = schemaObj.properties || {};
  const requiredFields = new Set(schemaObj.required || []);
  const elicitationUrl = typeof approval.elicitation_payload?.url === 'string' ? approval.elicitation_payload.url : '';
  const displayReason =
    approval.reason ||
    (typeof approval.elicitation_payload?.prompt === 'string'
      ? approval.elicitation_payload.prompt
      : typeof approval.elicitation_payload?.purpose === 'string'
        ? approval.elicitation_payload.purpose
        : typeof approval.elicitation_payload?.message === 'string'
          ? approval.elicitation_payload.message
          : null);

  const [notes, setNotes] = useState('');
  const [formData, setFormData] = useState<Record<string, unknown>>(() => buildInitialFormData(schemaProps));
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const isBusy = approveMutation.isPending || rejectMutation.isPending || elicitationMutation.isPending;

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
      if (isElicitation) {
        const data =
          elicitationType === 'url'
            ? { confirmed: true, url: elicitationUrl }
            : formData;
        await elicitationMutation.mutateAsync({
          elicitationId: approval.approval_id,
          sessionId: approval.session_id || 'default-session',
          action: 'accept',
          data,
        });
      } else {
        await approveMutation.mutateAsync({
          approvalId: approval.approval_id,
          feedback: notes.trim() || undefined,
        });
      }
      onResolved?.(approval.approval_id);
    } catch (err: any) {
      setErrorMsg(err?.message || 'Failed to approve action.');
    }
  }

  async function handleReject() {
    setErrorMsg(null);
    try {
      if (isElicitation) {
        await elicitationMutation.mutateAsync({
          elicitationId: approval.approval_id,
          sessionId: approval.session_id || 'default-session',
          action: 'decline',
          data: notes.trim() ? { reason: notes.trim() } : undefined,
        });
      } else {
        await rejectMutation.mutateAsync({
          approvalId: approval.approval_id,
          reason: notes.trim() || 'Denied by human operator.',
        });
      }
      onResolved?.(approval.approval_id);
    } catch (err: any) {
      setErrorMsg(err?.message || 'Failed to reject action.');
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
      <div className="ci-stage-enter w-full max-w-lg rounded-lg border border-amber-500/40 border-l-[3px] border-l-amber-500 bg-card shadow-lg p-5 space-y-4">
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
          {displayReason && (
            <p className="text-muted-foreground text-[11px]">{displayReason}</p>
          )}
          {isElicitation && elicitationType === 'url' && elicitationUrl ? (
            <div className="rounded border border-amber-500/30 bg-amber-500/10 p-2.5 space-y-1">
              <div className="text-[11px] font-semibold text-amber-800 dark:text-amber-200 flex items-center gap-1.5">
                <ExternalLink className="h-3.5 w-3.5 shrink-0" />
                <span>External Origin Confirmation Required</span>
              </div>
              <div className="font-mono text-[11px] break-all text-foreground">{elicitationUrl}</div>
            </div>
          ) : isElicitation && Object.keys(schemaProps).length > 0 ? (
            <div className="space-y-2.5 pt-1">
              {Object.entries(schemaProps).map(([fieldKey, prop]) => {
                const inputId = `mcp-elicit-${fieldKey}`;
                const labelText = prop?.title || prop?.description || fieldKey;
                const isBool = prop?.type === 'boolean';
                const isNum = prop?.type === 'number' || prop?.type === 'integer';
                return (
                  <div key={fieldKey} className="space-y-1">
                    <label htmlFor={inputId} className="text-[11px] font-medium text-foreground block">
                      {labelText} ({fieldKey})
                      {requiredFields.has(fieldKey) && <span className="text-rose-600 ml-0.5">*</span>}
                    </label>
                    {isBool ? (
                      <input
                        id={inputId}
                        type="checkbox"
                        checked={Boolean(formData[fieldKey])}
                        onChange={(e) => setFormData((prev) => ({ ...prev, [fieldKey]: e.target.checked }))}
                        className="h-4 w-4 rounded border-border"
                      />
                    ) : (
                      <input
                        id={inputId}
                        type={isNum ? 'number' : 'text'}
                        value={String(formData[fieldKey] ?? '')}
                        onChange={(e) =>
                          setFormData((prev) => ({
                            ...prev,
                            [fieldKey]: isNum ? Number(e.target.value) : e.target.value,
                          }))
                        }
                        className="w-full px-3 py-2 text-base sm:text-xs rounded-md border border-border bg-background text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                      />
                    )}
                  </div>
                );
              })}
            </div>
          ) : (
            <pre className="max-h-40 overflow-auto rounded-md border border-border bg-muted/30 p-2.5 font-mono text-[11px] text-foreground whitespace-pre-wrap break-all">
              {JSON.stringify(approval.arguments_preview ?? approval.elicitation_payload ?? {}, null, 2)}
            </pre>
          )}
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
            className="w-full px-3 py-2 text-base sm:text-xs rounded-md border border-border bg-background text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          />
        </div>

        {errorMsg && (
          <div className="rounded-md border border-rose-500/30 border-l-[3px] border-l-rose-600 bg-rose-500/[0.06] px-3 py-2 text-xs text-rose-800 dark:text-rose-200">
            {errorMsg}
          </div>
        )}

        <div className="flex items-center justify-end gap-2 pt-3 border-t border-border/80">
          <button
            type="button"
            disabled={isBusy}
            onClick={handleReject}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-md border border-rose-500/40 bg-rose-500/10 text-rose-700 dark:text-rose-300 text-xs font-semibold hover:bg-rose-500/20 cursor-pointer disabled:opacity-50 min-h-[38px] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {rejectMutation.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <X className="h-3.5 w-3.5" />}
            <span>{isElicitation ? 'Decline' : 'Deny'}</span>
          </button>
          <button
            type="button"
            disabled={isBusy}
            onClick={handleApprove}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-md bg-cta hover:brightness-95 text-cta-foreground text-xs font-semibold cursor-pointer disabled:opacity-50 min-h-[38px] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {approveMutation.isPending || elicitationMutation.isPending ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Check className="h-3.5 w-3.5" />
            )}
            <span>
              {isElicitation
                ? elicitationType === 'url'
                  ? 'Confirm URL'
                  : 'Submit Response'
                : 'Approve Tool'}
            </span>
          </button>
        </div>
      </div>
    </div>
  );
}
