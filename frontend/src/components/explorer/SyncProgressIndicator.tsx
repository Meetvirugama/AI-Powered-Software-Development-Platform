import { CheckCircle2, RefreshCw, XCircle, Clock } from 'lucide-react';
import { cn } from '../../lib/utils';
import type { SyncProgressEntry } from '../../stores/useSyncProgressStore';
import type { SyncStage } from '../../types/api';

const STAGES: Array<{ id: SyncStage; label: string }> = [
  { id: 'CLONING', label: 'Cloning' },
  { id: 'SCANNING', label: 'Scanning' },
  { id: 'INDEXING', label: 'Indexing' },
  { id: 'READY', label: 'Ready' },
];

function computeEtaLabel(progress: SyncProgressEntry): string | null {
  if (progress.files_processed <= 0 || progress.files_total <= progress.files_processed) {
    return null;
  }
  const elapsedMs = progress.updatedAt - progress.startedAt;
  if (elapsedMs < 1000) return null;
  const remainingFiles = progress.files_total - progress.files_processed;
  const etaSeconds = Math.ceil(((elapsedMs / progress.files_processed) * remainingFiles) / 1000);
  if (etaSeconds < 60) return `~${etaSeconds}s left`;
  const mins = Math.ceil(etaSeconds / 60);
  return `~${mins}m left`;
}

export interface SyncProgressIndicatorProps {
  currentStage: SyncStage;
  isFailed: boolean;
  liveProgress?: SyncProgressEntry | null;
}

export function SyncProgressIndicator({
  currentStage,
  isFailed,
  liveProgress,
}: SyncProgressIndicatorProps) {
  const effectiveStage = (!isFailed && (liveProgress?.stage as SyncStage | undefined)) || currentStage;

  let currentIndex = STAGES.findIndex((s) => s.id === effectiveStage);
  if (currentIndex === -1) {
    if (effectiveStage === 'SYNCING') {
      currentIndex = 2; // Active indexing in progress
    } else {
      currentIndex = isFailed ? 0 : -1;
    }
  }

  const rawPct = liveProgress ? Number(liveProgress.progress_pct) : NaN;
  const pct =
    effectiveStage === 'READY'
      ? 100
      : Number.isFinite(rawPct)
      ? Math.min(100, Math.max(0, Math.round(rawPct)))
      : currentIndex > 0
      ? Math.round((currentIndex / (STAGES.length - 1)) * 100)
      : 0;
  const etaLabel = liveProgress ? computeEtaLabel(liveProgress) : null;

  return (
    <div className="space-y-6">
      <div className="relative">
        <div className="flex items-center justify-between">
          {STAGES.map((step, index) => {
            const isCompleted = index < currentIndex || effectiveStage === 'READY';
            const isCurrent = index === currentIndex && !isFailed;
            const isCurrentFailed = index === currentIndex && isFailed;

            return (
              <div key={step.id} className="relative z-10 flex flex-col items-center gap-2">
                <div
                  className={cn(
                    'flex h-9 w-9 items-center justify-center rounded-md border bg-background transition-colors',
                    isCompleted
                      ? 'border-emerald-600 text-emerald-700 dark:text-emerald-400'
                      : isCurrent
                      ? 'border-signal text-signal dark:text-signal-secondary'
                      : isCurrentFailed
                      ? 'border-rose-600 text-rose-700 dark:text-rose-400'
                      : 'border-border text-muted-foreground/50'
                  )}
                >
                  {isCompleted ? (
                    <CheckCircle2 className="h-4 w-4" aria-hidden="true" />
                  ) : isCurrent ? (
                    <RefreshCw className="h-4 w-4 animate-spin text-signal dark:text-signal-secondary" aria-hidden="true" />
                  ) : isCurrentFailed ? (
                    <XCircle className="h-4 w-4" aria-hidden="true" />
                  ) : (
                    <Clock className="h-4 w-4 opacity-40" aria-hidden="true" />
                  )}
                </div>

                <span
                  data-stage-state={
                    isCurrentFailed
                      ? 'failed'
                      : isCurrent
                      ? 'active'
                      : isCompleted
                      ? 'completed'
                      : 'pending'
                  }
                  className={cn(
                    'text-xs font-medium transition-colors',
                    isCompleted
                      ? 'text-foreground font-semibold'
                      : isCurrent
                      ? 'text-orange-700 dark:text-signal-secondary font-semibold'
                      : isCurrentFailed
                      ? 'text-rose-700 dark:text-rose-400 font-semibold'
                      : 'text-muted-foreground'
                  )}
                >
                  {step.label}
                </span>
              </div>
            );
          })}
        </div>

        {/* Track Line */}
        <div className="absolute left-0 top-4.5 -z-10 h-[2px] w-full -translate-y-1/2 bg-muted" />

        {/* Active Progress Line */}
        <div
          className="absolute left-0 top-4.5 -z-10 h-[2px] -translate-y-1/2 bg-signal transition-[width] duration-500 ease-in-out"
          style={{
            width:
              effectiveStage === 'READY'
                ? '100%'
                : currentIndex > 0
                ? `${(currentIndex / (STAGES.length - 1)) * 100}%`
                : '0%',
          }}
        />
      </div>

      {/* Real-time Granular Progress Bar & Counters */}
      {!isFailed && effectiveStage !== 'READY' && liveProgress ? (
        <div className="space-y-2 rounded-md border border-border bg-muted/20 px-3.5 py-3">
          <div className="flex items-center justify-between gap-2 text-xs">
            <span className="truncate font-medium text-foreground">
              {liveProgress.message || 'Indexing repository files and embeddings…'}
            </span>
            <span className="shrink-0 font-mono text-[11px] font-semibold text-orange-700 dark:text-signal-secondary tabular-nums">
              {pct}%
            </span>
          </div>
          <div
            role="progressbar"
            aria-valuenow={pct}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-label="Repository indexing progress"
            className="h-1.5 w-full overflow-hidden rounded-sm bg-muted"
          >
            <div
              className="h-full bg-signal transition-[width] duration-300 ease-out"
              style={{ width: `${pct}%` }}
            />
          </div>
          <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground font-mono tabular-nums">
            <span>
              {liveProgress.files_total > 0
                ? `${liveProgress.files_processed} / ${liveProgress.files_total} files`
                : 'Preparing repository workspace…'}
              {typeof liveProgress.chunks_embedded === 'number' && liveProgress.chunks_embedded > 0
                ? ` · ${liveProgress.chunks_embedded} chunks embedded`
                : ''}
            </span>
            {etaLabel && <span>{etaLabel}</span>}
          </div>
        </div>
      ) : (
        !isFailed &&
        effectiveStage !== 'READY' && (
          <div className="flex items-center gap-2.5 rounded-md border border-border bg-muted/20 px-3.5 py-2.5 text-xs text-muted-foreground">
            <RefreshCw className="h-3.5 w-3.5 animate-spin text-signal dark:text-signal-secondary shrink-0" aria-hidden="true" />
            <span className="truncate">
              Cloning files, extracting AST symbols, and generating 768-d semantic embeddings in the background.
            </span>
          </div>
        )
      )}
    </div>
  );
}

export default SyncProgressIndicator;
