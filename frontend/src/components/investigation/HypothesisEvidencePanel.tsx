import { GitBranch, ShieldCheck, Ban } from 'lucide-react';
import { cn } from '../../lib/utils';
import { useHypothesisEvidence, useHypothesisFeedback } from '../../hooks/useInvestigation';
import { normaliseError } from '../../services/api';

function polarityBadge(polarity: string): string {
  switch (polarity) {
    case 'SUPPORTS':
      return 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30';
    case 'CONTRADICTS':
      return 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/30';
    default:
      return 'bg-muted text-muted-foreground border-border';
  }
}

export function HypothesisEvidencePanel({
  investigationId,
  hypothesisId,
}: {
  investigationId: string;
  hypothesisId: string;
}) {
  const evidenceQuery = useHypothesisEvidence(investigationId, hypothesisId, true);
  const feedbackMutation = useHypothesisFeedback(investigationId, hypothesisId);

  if (evidenceQuery.isLoading) {
    return <div className="pt-2 text-xs text-muted-foreground">Loading evidence &amp; path...</div>;
  }
  if (evidenceQuery.isError) {
    return (
      <div className="pt-2 text-xs text-destructive">
        {normaliseError(evidenceQuery.error).message}
      </div>
    );
  }
  const data = evidenceQuery.data;
  if (!data) return null;

  const execPath = data.evidence.find((e) => e.kind === 'EXECUTION_PATH');
  const pathNodes = Array.isArray(execPath?.payload?.nodes)
    ? (execPath.payload.nodes as Array<{ name?: string; file_path?: string; line?: number }>)
    : [];
  const entryPoint = execPath?.payload?.entry_point as { method?: string; route?: string } | undefined;

  return (
    <div className="mt-3 pt-3 border-t border-border space-y-3 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 font-mono text-[11px] text-muted-foreground">
          {data.oracle && typeof data.oracle.kind === 'string' && (
            <span className="px-2 py-0.5 rounded bg-muted">Oracle: {data.oracle.kind}</span>
          )}
          {data.priority_score != null && (
            <span className="px-2 py-0.5 rounded bg-muted">Priority: {data.priority_score}</span>
          )}
        </div>
        {data.state !== 'REFUTED' && (
          <button
            type="button"
            disabled={feedbackMutation.isPending}
            onClick={() => feedbackMutation.mutate({ verdict: 'FALSE_POSITIVE' })}
            className="inline-flex items-center gap-1 px-2 py-1 rounded border border-border hover:bg-muted text-[11px] disabled:opacity-50"
          >
            <Ban className="h-3 w-3" />
            <span>{feedbackMutation.isPending ? 'Submitting...' : 'Mark False Positive'}</span>
          </button>
        )}
      </div>

      {pathNodes.length > 0 && (
        <div className="rounded-lg border border-border/70 bg-muted/20 p-2.5 space-y-1.5">
          <div className="flex items-center gap-1.5 font-semibold text-[11px]">
            <GitBranch className="h-3.5 w-3.5 text-primary" />
            <span>Execution Path</span>
            {entryPoint?.route && (
              <span className="font-mono text-emerald-700 dark:text-emerald-300">
                ({entryPoint.method || 'ROUTE'} {entryPoint.route})
              </span>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-1 font-mono text-[11px] text-muted-foreground">
            {pathNodes.map((n, i) => (
              <span key={i} className="px-1.5 py-0.5 rounded bg-background border border-border/50">
                {n.name || 'fn'} @ {n.file_path}:{n.line ?? '?'}
              </span>
            ))}
          </div>
        </div>
      )}

      <div className="space-y-1.5">
        {data.evidence.map((ev) => (
          <div
            key={ev.evidence_id}
            className="rounded-lg border border-border/60 bg-background/60 p-2 space-y-1"
          >
            <div className="flex flex-wrap items-center gap-1.5 font-mono text-[11px]">
              <span className={cn('px-1.5 py-0.5 rounded border font-semibold', polarityBadge(ev.polarity))}>
                {ev.polarity}
              </span>
              <span className="font-semibold">{ev.kind}</span>
              <span className="text-muted-foreground">by {ev.producer}</span>
              {ev.decisive && <span className="text-amber-600 dark:text-amber-400">• decisive</span>}
              {ev.deterministic && <ShieldCheck className="h-3 w-3 text-emerald-500" />}
            </div>
            {ev.snippet && (
              <pre className="text-[11px] font-mono bg-muted/40 p-1.5 rounded overflow-x-auto">
                {ev.snippet}
              </pre>
            )}
          </div>
        ))}
      </div>

      {data.transitions.length > 0 && (
        <div className="text-[11px] font-mono text-muted-foreground flex flex-wrap gap-1.5">
          <span>Transitions:</span>
          {data.transitions.map((t) => (
            <span key={t.transition_id} className="px-1.5 py-0.5 rounded bg-muted/50">
              {t.from_state} → {t.to_state} [{t.rule_id}]
            </span>
          ))}
        </div>
      )}
    </div>
  );
}
