import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Activity,
  CheckCircle2,
  Clock,
  Play,
  RotateCcw,
  Square,
  XCircle,
  AlertTriangle,
} from 'lucide-react';
import { cn } from '../../lib/utils';
import { normaliseError } from '../../services/api';
import { useStartInvestigation } from '../../hooks/useInvestigation';
import type { SseConnectionStatus } from '../../realtime';
import type {
  InvestigationMode,
  InvestigationScopeKind,
  InvestigationStatusResponse,
} from '../../types/investigation';

const ACTIVE_STATUSES = new Set(['QUEUED', 'RUNNING', 'RETRY', 'CANCEL_REQUESTED']);
const RESUMABLE_STATUSES = new Set(['FAILED', 'COMPLETED_PARTIAL', 'CANCELLED']);

function statusBadgeClass(status: string): string {
  switch (status) {
    case 'COMPLETED':
      return 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30';
    case 'COMPLETED_PARTIAL':
      return 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30';
    case 'FAILED':
    case 'DEAD_LETTER':
      return 'bg-destructive/15 text-destructive border-destructive/30';
    case 'CANCELLED':
    case 'CANCEL_REQUESTED':
      return 'bg-muted text-muted-foreground border-border';
    default:
      return 'bg-primary/15 text-primary border-primary/30';
  }
}

interface InvestigationProgressProps {
  investigation: InvestigationStatusResponse;
  sseStatus: SseConnectionStatus;
  onCancel: () => void;
  onResume: () => void;
  isCancelling?: boolean;
  isResuming?: boolean;
}

export function InvestigationProgress({
  investigation,
  sseStatus,
  onCancel,
  onResume,
  isCancelling = false,
  isResuming = false,
}: InvestigationProgressProps) {
  const isActive = ACTIVE_STATUSES.has(investigation.status);
  const canResume = RESUMABLE_STATUSES.has(investigation.status);
  const completenessPct = Math.round((investigation.completeness ?? 0) * 100);
  const tokensUsed = Number(investigation.budget?.tokens_used ?? 0);
  const tokenBudget = Number(investigation.budget?.token_budget ?? 0);

  return (
    <div className="rounded-xl border border-border bg-card p-4 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <span
            className={cn(
              'inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full border text-xs font-mono font-semibold',
              statusBadgeClass(investigation.status)
            )}
          >
            <Activity className="h-3.5 w-3.5" />
            {investigation.status}
          </span>
          <span className="text-xs font-mono text-muted-foreground uppercase">
            {investigation.mode} mode
          </span>
          <span className="text-xs font-mono text-muted-foreground">
            • {completenessPct}% complete
          </span>
          {tokenBudget > 0 && (
            <span className="text-xs font-mono text-muted-foreground">
              • Tokens: {tokensUsed}/{tokenBudget}
            </span>
          )}
          {isActive && (
            <span className="text-[11px] font-mono text-muted-foreground">
              (Stream: {sseStatus.toLowerCase()})
            </span>
          )}
        </div>

        <div className="flex items-center gap-2">
          {isActive && investigation.status !== 'CANCEL_REQUESTED' && (
            <button
              type="button"
              onClick={onCancel}
              disabled={isCancelling}
              className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md border border-border text-xs font-medium hover:bg-muted disabled:opacity-50"
            >
              <Square className="h-3 w-3" />
              <span>{isCancelling ? 'Cancelling...' : 'Cancel'}</span>
            </button>
          )}
          {canResume && (
            <button
              type="button"
              onClick={onResume}
              disabled={isResuming}
              className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md bg-primary text-primary-foreground text-xs font-medium hover:bg-primary/90 disabled:opacity-50"
            >
              <RotateCcw className="h-3 w-3" />
              <span>{isResuming ? 'Resuming...' : 'Resume'}</span>
            </button>
          )}
        </div>
      </div>

      {investigation.error_message && (
        <div className="flex items-start gap-2 rounded-lg border border-destructive/30 bg-destructive/10 p-2.5 text-xs text-destructive">
          <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" />
          <span>{investigation.error_message}</span>
        </div>
      )}

      <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-6 gap-2">
        {investigation.stages.map((stage) => {
          const ok = stage.status === 'SUCCEEDED';
          const failed = stage.status === 'FAILED';
          const running = stage.status === 'RUNNING';
          return (
            <div
              key={`${stage.stage}-${stage.iteration}`}
              className="rounded-lg border border-border/70 bg-muted/20 px-2.5 py-2 text-xs font-mono flex flex-col gap-1"
              title={stage.reason || stage.status}
            >
              <div className="flex items-center justify-between gap-1">
                <span className="truncate font-semibold">{stage.stage}</span>
                {ok ? (
                  <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500 shrink-0" />
                ) : failed ? (
                  <XCircle className="h-3.5 w-3.5 text-destructive shrink-0" />
                ) : (
                  <Clock
                    className={cn(
                      'h-3.5 w-3.5 shrink-0',
                      running ? 'text-primary animate-pulse' : 'text-muted-foreground'
                    )}
                  />
                )}
              </div>
              <span className="text-[10px] text-muted-foreground truncate">
                {stage.status}
                {stage.duration_ms != null ? ` · ${stage.duration_ms}ms` : ''}
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

interface InvestigationLauncherProps {
  repositoryId: string;
  selectedFilePath?: string | null;
}

export function InvestigationLauncher({
  repositoryId,
  selectedFilePath,
}: InvestigationLauncherProps) {
  const navigate = useNavigate();
  const [mode, setMode] = useState<InvestigationMode>('offline');
  const [scopeKind, setScopeKind] = useState<InvestigationScopeKind>('repository');
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const startMutation = useStartInvestigation(repositoryId);

  const handleLaunch = async () => {
    if (!repositoryId) return;
    setErrorMsg(null);
    const idempotencyKey =
      typeof crypto !== 'undefined' && 'randomUUID' in crypto
        ? crypto.randomUUID()
        : undefined;
    try {
      const resp = await startMutation.mutateAsync({
        payload: {
          mode,
          scope:
            scopeKind === 'paths' && selectedFilePath
              ? { kind: 'paths', paths: [selectedFilePath] }
              : { kind: scopeKind },
        },
        idempotencyKey,
      });
      navigate(`/repositories/${repositoryId}/investigations/${resp.investigation_id}`);
    } catch (err) {
      setErrorMsg(normaliseError(err).message);
    }
  };

  return (
    <div className="inline-flex items-center gap-1.5 flex-wrap">
      <select
        aria-label="Investigation mode"
        value={mode}
        onChange={(e) => setMode(e.target.value as InvestigationMode)}
        className="h-7 rounded-md border border-border bg-background px-1.5 text-[11px] font-mono"
      >
        <option value="offline">Offline</option>
        <option value="hybrid">Hybrid</option>
        <option value="deep">Deep</option>
      </select>
      <select
        aria-label="Investigation scope"
        value={scopeKind}
        onChange={(e) => setScopeKind(e.target.value as InvestigationScopeKind)}
        className="h-7 rounded-md border border-border bg-background px-1.5 text-[11px] font-mono"
      >
        <option value="repository">Whole Repo</option>
        <option value="paths" disabled={!selectedFilePath}>
          Current File
        </option>
        <option value="diff">Diff</option>
      </select>
      <button
        type="button"
        onClick={handleLaunch}
        disabled={!repositoryId || startMutation.isPending}
        title="Launch durable background investigation"
        className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md border border-primary/40 bg-primary/10 hover:bg-primary/20 text-primary text-xs font-medium disabled:opacity-50"
      >
        <Play className="h-3 w-3" />
        <span>{startMutation.isPending ? 'Starting...' : 'Investigate'}</span>
      </button>
      {errorMsg && (
        <span className="text-[11px] text-destructive" role="alert">
          {errorMsg}
        </span>
      )}
    </div>
  );
}
