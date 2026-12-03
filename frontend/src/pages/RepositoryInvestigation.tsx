import { useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { ArrowLeft, ShieldAlert, CheckCircle2, ChevronDown, ChevronRight } from 'lucide-react';
import { InvestigationProgress } from '../components/investigation/InvestigationProgress';
import { HypothesisEvidencePanel } from '../components/investigation/HypothesisEvidencePanel';
import {
  TERMINAL_INVESTIGATION_STATUSES,
  useInvestigationActions,
  useInvestigationEvents,
  useInvestigationResult,
  useInvestigationStatus,
} from '../hooks/useInvestigation';
import { normaliseError } from '../services/api';

const READY_FOR_RESULTS = new Set(['COMPLETED', 'COMPLETED_PARTIAL']);

export function RepositoryInvestigation() {
  const { id: repoId = '', investigationId = '' } = useParams<{
    id: string;
    investigationId: string;
  }>();
  const [includeRefuted, setIncludeRefuted] = useState(false);
  const [expandedId, setExpandedId] = useState<string | null>(null);

  const statusQuery = useInvestigationStatus(investigationId);
  const investigation = statusQuery.data;
  const isTerminal = investigation ? TERMINAL_INVESTIGATION_STATUSES.has(investigation.status) : false;
  const sseStatus = useInvestigationEvents(investigationId, Boolean(investigationId) && !isTerminal);

  const resultReady = investigation ? READY_FOR_RESULTS.has(investigation.status) : false;
  const resultQuery = useInvestigationResult(investigationId, resultReady, includeRefuted);
  const { cancelMutation, resumeMutation } = useInvestigationActions(investigationId);

  return (
    <div className="p-4 lg:p-6 max-w-6xl mx-auto space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <Link
            to={`/repositories/${repoId}/bugs`}
            className="inline-flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            <span>Back to Bug Studio</span>
          </Link>
          <h1 className="text-base font-semibold">Bug Investigation</h1>
          {investigation?.head_revision && (
            <span className="text-xs font-mono text-muted-foreground">
              @{investigation.head_revision.slice(0, 10)}
            </span>
          )}
        </div>
      </div>

      {statusQuery.isLoading && (
        <div className="rounded-xl border border-border bg-card p-6 text-xs text-muted-foreground">
          Loading investigation status...
        </div>
      )}

      {statusQuery.isError && (
        <div className="rounded-xl border border-destructive/30 bg-destructive/10 p-4 text-xs text-destructive">
          {normaliseError(statusQuery.error).message}
        </div>
      )}

      {investigation && (
        <InvestigationProgress
          investigation={investigation}
          sseStatus={sseStatus}
          onCancel={() => cancelMutation.mutate()}
          onResume={() => resumeMutation.mutate()}
          isCancelling={cancelMutation.isPending}
          isResuming={resumeMutation.isPending}
        />
      )}

      {resultReady && (
        <div className="space-y-3">
          <div className="flex items-center justify-between gap-2">
            <h2 className="text-sm font-semibold flex items-center gap-2">
              <ShieldAlert className="h-4 w-4 text-destructive" />
              <span>Hypotheses ({resultQuery.data?.hypotheses.length ?? 0})</span>
            </h2>
            <label className="inline-flex items-center gap-1.5 text-xs text-muted-foreground cursor-pointer">
              <input
                type="checkbox"
                checked={includeRefuted}
                onChange={(e) => setIncludeRefuted(e.target.checked)}
              />
              <span>Show refuted ({resultQuery.data?.refuted_count ?? 0})</span>
            </label>
          </div>

          {resultQuery.isLoading ? (
            <div className="rounded-xl border border-border bg-card p-4 text-xs text-muted-foreground">
              Loading hypotheses...
            </div>
          ) : resultQuery.data && resultQuery.data.hypotheses.length === 0 ? (
            <div className="rounded-xl border border-border bg-card p-6 text-center text-xs text-muted-foreground space-y-1">
              <CheckCircle2 className="h-6 w-6 text-emerald-500 mx-auto" />
              <p>No active bug hypotheses remained after static &amp; execution-path checks.</p>
            </div>
          ) : (
            <div className="space-y-2.5">
              {resultQuery.data?.hypotheses.map((h) => (
                <div
                  key={h.hypothesis_id}
                  className="rounded-xl border border-border bg-card p-4 space-y-2"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2 text-xs font-mono">
                      <span className="px-2 py-0.5 rounded bg-destructive/15 text-destructive font-semibold">
                        {h.severity}
                      </span>
                      <span className="px-2 py-0.5 rounded bg-muted text-foreground">
                        {h.state}
                      </span>
                      <span className="text-muted-foreground">{h.rule_family}</span>
                    </div>
                    <span className="text-xs font-mono text-muted-foreground">
                      Confidence: {Math.round(h.confidence * 100)}%
                    </span>
                  </div>
                  <p className="text-sm font-medium">{h.claim}</p>
                  {typeof h.location?.file_path === 'string' && (
                    <div className="flex items-center justify-between gap-2 text-xs font-mono text-muted-foreground">
                      <span>
                        {h.location.file_path}
                        {h.location.start_line ? `:L${String(h.location.start_line)}` : ''}
                      </span>
                      <button
                        type="button"
                        onClick={() =>
                          setExpandedId((prev) => (prev === h.hypothesis_id ? null : h.hypothesis_id))
                        }
                        className="inline-flex items-center gap-1 text-primary hover:underline"
                      >
                        {expandedId === h.hypothesis_id ? (
                          <ChevronDown className="h-3.5 w-3.5" />
                        ) : (
                          <ChevronRight className="h-3.5 w-3.5" />
                        )}
                        <span>Evidence &amp; Path</span>
                      </button>
                    </div>
                  )}
                  {expandedId === h.hypothesis_id && (
                    <HypothesisEvidencePanel
                      investigationId={investigationId}
                      hypothesisId={h.hypothesis_id}
                    />
                  )}
                </div>
              ))}
            </div>
          )}

          {resultQuery.data && resultQuery.data.scanner_notes.length > 0 && (
            <div className="rounded-xl border border-border bg-muted/20 p-3 text-xs text-muted-foreground space-y-1">
              {resultQuery.data.scanner_notes.map((note, idx) => (
                <div key={idx}>• {note}</div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
