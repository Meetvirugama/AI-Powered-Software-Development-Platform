import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ShieldAlert,
  AlertTriangle,
  AlertOctagon,
  Info,
  CheckCircle2,
  Filter,
  Search,
  Code2,
  Sparkles,
  Cpu,
  ChevronDown,
  ChevronUp,
  X,
  ShieldCheck,
  Check,
  HelpCircle,
  FileCode,
  ArrowRight,
  Copy,
  GitBranch,
} from 'lucide-react';
import { cn } from '../../lib/utils';
import { FindingsExportButtons } from './FindingsExportButtons';
import { WindowedRow } from '../shared/WindowedRow';
import type {
  BugDetectionResponse,
  BugFinding,
  FindingSeverity,
  FindingSourceType,
  SourceReference,
} from '../../types/analysis';

export interface BugScannerViewProps {
  result: BugDetectionResponse;
  onSelectSourceReference?: (source: SourceReference) => void;
  activeSourceReference?: SourceReference | null;
  className?: string;
}

const SEVERITY_CONFIG: Record<
  FindingSeverity,
  {
    label: string;
    icon: typeof AlertTriangle;
    badgeClass: string;
    pillClass: string;
    textClass: string;
    borderClass: string;
  }
> = {
  CRITICAL: {
    label: 'Critical',
    icon: AlertOctagon,
    badgeClass: 'bg-rose-500/15 text-rose-400 border-rose-500/30',
    pillClass: 'hover:bg-rose-500/20 data-[active=true]:bg-rose-500/25 data-[active=true]:text-rose-300 data-[active=true]:border-rose-500/50',
    textClass: 'text-rose-400',
    borderClass: 'border-l-rose-500',
  },
  HIGH: {
    label: 'High',
    icon: ShieldAlert,
    badgeClass: 'bg-amber-500/15 text-amber-400 border-amber-500/30',
    pillClass: 'hover:bg-amber-500/20 data-[active=true]:bg-amber-500/25 data-[active=true]:text-amber-300 data-[active=true]:border-amber-500/50',
    textClass: 'text-amber-400',
    borderClass: 'border-l-amber-500',
  },
  MEDIUM: {
    label: 'Medium',
    icon: AlertTriangle,
    badgeClass: 'bg-yellow-500/15 text-yellow-400 border-yellow-500/30',
    pillClass: 'hover:bg-yellow-500/20 data-[active=true]:bg-yellow-500/25 data-[active=true]:text-yellow-300 data-[active=true]:border-yellow-500/50',
    textClass: 'text-yellow-400',
    borderClass: 'border-l-yellow-500',
  },
  LOW: {
    label: 'Low',
    icon: Info,
    badgeClass: 'bg-signal-secondary/70 dark:bg-muted text-orange-800 dark:text-signal-secondary border-signal/30',
    pillClass: 'hover:bg-accent data-[active=true]:bg-accent data-[active=true]:text-orange-800 dark:data-[active=true]:text-signal-secondary data-[active=true]:border-foreground/30',
    textClass: 'text-orange-700 dark:text-signal-secondary',
    borderClass: 'border-l-signal',
  },
  INFO: {
    label: 'Info',
    icon: Info,
    badgeClass: 'bg-muted text-muted-foreground border-border',
    pillClass: 'hover:bg-accent data-[active=true]:bg-accent data-[active=true]:text-foreground data-[active=true]:border-border',
    textClass: 'text-muted-foreground',
    borderClass: 'border-l-border',
  },
};

const SOURCE_TYPE_CONFIG: Record<
  FindingSourceType,
  {
    label: string;
    icon: typeof Cpu;
    className: string;
    description: string;
  }
> = {
  STATIC: {
    label: 'Static Rule',
    icon: Cpu,
    className: 'bg-muted text-foreground border-border',
    description: 'Detected deterministically by static analyzer / AST pattern',
  },
  AI: {
    label: 'AI Reasoning',
    icon: Sparkles,
    className: 'bg-muted text-foreground border-border',
    description: 'Inferred via AI defect analysis and semantic reasoning',
  },
  COMBINED: {
    label: 'Static + AI',
    icon: ShieldAlert,
    className: 'bg-accent text-foreground border-border font-semibold',
    description: 'Corroborated by both static rules and AI validation (High Confidence)',
  },
  HYBRID: {
    label: 'Hybrid',
    icon: ShieldAlert,
    className: 'bg-accent text-foreground border-border',
    description: 'Static candidate investigated and confirmed by AI reasoning',
  },
};

/** Readable engine name from provenance like "static_rule:taint". */
const ENGINE_LABELS: Record<string, string> = {
  taint: 'Taint',
  config: 'Config',
  change_risk: 'Change Risk',
  semgrep: 'Semgrep',
  osv: 'OSV',
  gitleaks: 'Secrets',
};

function engineLabel(provenance?: string | null): string | null {
  const engine = provenance?.split(':')[1]?.toLowerCase();
  return engine ? ENGINE_LABELS[engine] ?? engine : null;
}

const EVIDENCE_LEVEL_CONFIG: Record<
  string,
  {
    label: string;
    icon: typeof ShieldCheck;
    className: string;
    description: string;
  }
> = {
  PROVEN: {
    label: 'PROVEN',
    icon: ShieldCheck,
    className: 'bg-emerald-500/15 text-emerald-400 border-emerald-500/30',
    description: 'Confirmed by reproducible test execution in an isolated sandbox',
  },
  STRONG: {
    label: 'STRONG',
    icon: CheckCircle2,
    className: 'bg-cyan-500/15 text-cyan-400 border-cyan-500/30',
    description: 'Deterministic rule or taint flow corroborated by execution-path evidence without a mitigating guard',
  },
  SUSPECTED: {
    label: 'SUSPECTED',
    icon: HelpCircle,
    className: 'bg-amber-500/15 text-amber-400 border-amber-500/30',
    description: 'Static pattern hit or AI defect hypothesis; execution path or runtime reproduction not yet verified',
  },
  NEEDS_CONTEXT: {
    label: 'NEEDS CONTEXT',
    icon: AlertTriangle,
    className: 'bg-muted text-muted-foreground border-border',
    description: 'External package or unindexed repository symbols prevent deterministic confirmation',
  },
  REFUTED: {
    label: 'REFUTED',
    icon: ShieldCheck,
    className: 'bg-muted/60 text-muted-foreground border-border',
    description: 'Refuted by a mitigating defensive guard or sanitizer counterevidence',
  },
};

function formatCategory(category: string): string {
  const map: Record<string, string> = {
    off_by_one: 'Off-by-One',
    null_safety: 'Null Safety',
    unhandled_exception: 'Unhandled Exception',
    boundary_condition: 'Boundary Condition',
    resource_leak: 'Resource Leak',
    race_condition: 'Race Condition',
    logic_error: 'Logic Error',
    security: 'Security',
    supply_chain: 'Supply Chain',
    secrets: 'Secrets',
    other: 'Code Smell',
  };
  return map[category] || category.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

const ANALYZER_LABELS: Record<string, string> = {
  static_ast: 'AST Rules',
  ast: 'AST Rules',
  astbuganalyzer: 'AST Rules',
  builtinrules: 'Builtin Rules',
  builtinstaticbugscanner: 'Builtin Rules',
  taint: 'Taint Analysis',
  taintanalyzer: 'Taint Analysis',
  config: 'Config Rules',
  configsecurityscanner: 'Config Rules',
  security: 'Security Scanner',
  multi_lang_security: 'Security Scanner',
  multilangsecurityscanner: 'Security Scanner',
  change_risk: 'Change Risk',
  changeriskanalyzer: 'Change Risk',
  ruff: 'Ruff',
  bandit: 'Bandit',
  semgrep: 'Semgrep',
  gitleaks: 'Gitleaks',
  gitleakscli: 'Gitleaks',
  gitleaksbuiltin: 'Gitleaks (Builtin)',
  osv: 'OSV',
  osvscanner: 'OSV',
  osvbuiltin: 'OSV (Builtin)',
  ai: 'AI Reasoning',
  ai_reasoning: 'AI Reasoning',
  aireasoning: 'AI Reasoning',
  llm: 'AI Reasoning',
};

function formatAnalyzerLabel(analyzer: string): string {
  const key = analyzer.trim().toLowerCase();
  return ANALYZER_LABELS[key] || analyzer;
}

function formatVerificationText(analyzersRun?: string[]): string {
  if (Array.isArray(analyzersRun) && analyzersRun.length > 0) {
    return `Verified with: ${analyzersRun.map(formatAnalyzerLabel).join(', ')}`;
  }
  if (Array.isArray(analyzersRun)) {
    return 'Scan completed (no analyzers reported)';
  }
  return 'Scan completed';
}

export function BugScannerView({
  result,
  onSelectSourceReference,
  activeSourceReference,
  className,
}: BugScannerViewProps) {
  const [selectedSeverity, setSelectedSeverity] = useState<FindingSeverity | 'ALL'>('ALL');
  const [selectedCategory, setSelectedCategory] = useState<string>('ALL');
  const [selectedFile, setSelectedFile] = useState<string>('ALL');
  const [searchQuery, setSearchQuery] = useState<string>('');
  const [showRefuted, setShowRefuted] = useState<boolean>(false);
  const [copiedFindingId, setCopiedFindingId] = useState<string | null>(null);
  const copyTimeoutRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(copyTimeoutRef.current), []);

  const handleCopyIssueMarkdown = useCallback((f: BugFinding) => {
    const lines = [
      `## Bug: ${f.title}`,
      `**Severity:** ${f.severity} | **Priority Score:** ${f.priority_score ?? 'N/A'}/100`,
      `**Evidence Level:** ${f.evidence_level ?? 'SUSPECTED'}`,
      `**Location:** \`${f.source_reference?.file_path || 'snippet'}\` (Lines ${f.source_reference?.start_line || 1}-${f.source_reference?.end_line || 1})`,
      '',
      '### Description',
      f.description,
      '',
      '### Supporting Evidence',
      '```',
      f.evidence || '',
      '```',
    ];
    if (f.dependency_trace && f.dependency_trace.length > 0) {
      lines.push('', '### Dependency Trace', f.dependency_trace.map((s: string) => `- ${s}`).join('\n'));
    }
    if (f.suggested_fix) {
      lines.push('', '### Suggested Fix', '```', f.suggested_fix, '```');
    }
    navigator.clipboard.writeText(lines.join('\n'));
    setCopiedFindingId(f.id);
    clearTimeout(copyTimeoutRef.current);
    copyTimeoutRef.current = setTimeout(() => setCopiedFindingId(null), 2500);
  }, []);
  const [expandedFindings, setExpandedFindings] = useState<Record<string, boolean>>(() => {
    // Default open first 3 findings
    const initial: Record<string, boolean> = {};
    (result.findings || []).slice(0, 3).forEach((f) => {
      initial[f.id] = true;
    });
    return initial;
  });

  const findings = useMemo(() => result.findings || [], [result.findings]);
  const refutedFindings = useMemo(() => result.refuted || [], [result.refuted]);

  // Severity counts based on full results
  const severityCounts = useMemo(() => {
    const counts: Record<FindingSeverity, number> = {
      CRITICAL: 0,
      HIGH: 0,
      MEDIUM: 0,
      LOW: 0,
      INFO: 0,
    };
    for (const f of findings) {
      if (counts[f.severity] !== undefined) {
        counts[f.severity]++;
      }
    }
    return counts;
  }, [findings]);

  // Unique categories in current findings
  const availableCategories = useMemo(() => {
    const cats = new Set<string>();
    for (const f of findings) {
      if (f.category) cats.add(f.category);
    }
    return Array.from(cats).sort();
  }, [findings]);

  // Unique files cited in current findings
  const availableFiles = useMemo(() => {
    const files = new Set<string>();
    for (const f of findings) {
      if (f.source_reference?.file_path) {
        files.add(f.source_reference.file_path);
      }
    }
    return Array.from(files).sort();
  }, [findings]);

  // Filtered findings based on user selection
  const filteredFindings = useMemo(() => {
    return findings.filter((f) => {
      if (selectedSeverity !== 'ALL' && f.severity !== selectedSeverity) {
        return false;
      }
      if (selectedCategory !== 'ALL' && f.category !== selectedCategory) {
        return false;
      }
      if (selectedFile !== 'ALL' && f.source_reference?.file_path !== selectedFile) {
        return false;
      }
      if (searchQuery.trim()) {
        const q = searchQuery.toLowerCase();
        const matchesTitle = f.title.toLowerCase().includes(q);
        const matchesDesc = f.description.toLowerCase().includes(q);
        const matchesEvidence = f.evidence?.toLowerCase().includes(q);
        const matchesRule = f.rule_id?.toLowerCase().includes(q);
        if (!matchesTitle && !matchesDesc && !matchesEvidence && !matchesRule) {
          return false;
        }
      }
      return true;
    });
  }, [findings, selectedSeverity, selectedCategory, selectedFile, searchQuery]);

  const toggleExpand = useCallback((id: string) => {
    setExpandedFindings((prev) => ({
      ...prev,
      [id]: !prev[id],
    }));
  }, []);

  function handleResetFilters() {
    setSelectedSeverity('ALL');
    setSelectedCategory('ALL');
    setSelectedFile('ALL');
    setSearchQuery('');
  }

  const hasActiveFilters =
    selectedSeverity !== 'ALL' ||
    selectedCategory !== 'ALL' ||
    selectedFile !== 'ALL' ||
    searchQuery.trim() !== '';

  const hasMissingSourceMarker = (result.missing_context || []).some((m) =>
    /no indexed code chunks|source code unavailable|insufficient context/i.test(m),
  );
  const isInsufficientContext =
    result.status === 'INSUFFICIENT_CONTEXT' ||
    (result.status === 'COMPLETED' &&
      (result.source_analyzed === false ||
        result.source_provenance === 'none' ||
        hasMissingSourceMarker) &&
      findings.length === 0 &&
      (result.total_findings ?? 0) === 0);
  const isFailedScan = result.status === 'FAILED' || result.status === 'CANCELLED';
  const isCleanScan =
    result.status === 'COMPLETED' &&
    result.source_analyzed !== false &&
    result.source_provenance !== 'none' &&
    !hasMissingSourceMarker &&
    findings.length === 0 &&
    (result.total_findings ?? 0) === 0;

  const statusTone: 'failed' | 'warning' | 'clean' = isFailedScan
    ? 'failed'
    : isInsufficientContext ||
      result.status === 'PENDING' ||
      result.status === 'RUNNING' ||
      result.status === 'IDLE' ||
      result.source_analyzed === false ||
      hasMissingSourceMarker
    ? 'warning'
    : 'clean';

  const statusTextClass =
    statusTone === 'failed'
      ? 'text-rose-700 dark:text-rose-400 font-semibold'
      : statusTone === 'warning'
      ? 'text-amber-700 dark:text-amber-400 font-semibold'
      : 'text-emerald-700 dark:text-emerald-400 font-semibold';

  return (
    <div className={cn('space-y-4', className)}>
      {/* -------------------------------------------------------------- */}
      {/* Top Banner: Metrics & Engine Origin Summary                     */}
      {/* -------------------------------------------------------------- */}
      <div className="ci-card-surface p-3.5 space-y-3">
        <div className="flex items-center justify-between gap-2 border-b border-border/80 pb-2.5">
          <div className="flex items-center gap-2">
            <div className="h-7 w-7 rounded-md bg-amber-500/15 border border-amber-500/30 flex items-center justify-center text-amber-700 dark:text-amber-400">
              <ShieldAlert className="h-4 w-4" aria-hidden="true" />
            </div>
            <div>
              <h3 className="text-xs font-semibold text-foreground">Defect Scanner Report</h3>
              <p className="text-[10px] text-muted-foreground font-mono">
                Run ID: {result.run_id.slice(0, 8)} · Status:{' '}
                <span data-status={result.status} data-status-tone={statusTone} className={statusTextClass}>
                  {result.status}
                </span>
                {result.source_provenance ? (
                  <>
                    {' '}
                    · Source:{' '}
                    <span className="text-foreground/80">
                      {result.source_provenance === 'db_chunk'
                        ? 'Indexed DB'
                        : result.source_provenance === 'github_fallback'
                        ? 'GitHub Fallback'
                        : 'Unavailable'}
                    </span>
                  </>
                ) : null}
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2 text-[10px] font-mono">
            <FindingsExportButtons
              input={{
                kind: 'Bug Detection',
                targetLabel: result.target.path || 'target',
                runId: result.run_id,
                findings,
                missingContext: result.missing_context,
              }}
            />
            {typeof result.completeness === 'number' && (
              <span
                className={cn(
                  'px-2 py-0.5 rounded-full border font-semibold',
                  result.completeness >= 1
                    ? 'bg-emerald-500/10 border-emerald-500/25 text-emerald-400'
                    : 'bg-amber-500/10 border-amber-500/30 text-amber-400'
                )}
                title="Share of requested analyzers that completed cleanly"
              >
                {Math.round(result.completeness * 100)}% Complete
              </span>
            )}
            <span className="px-2 py-0.5 rounded-full bg-primary/10 border border-primary/20 text-primary font-semibold">
              {result.total_findings} {result.total_findings === 1 ? 'Finding' : 'Findings'}
            </span>
          </div>
        </div>

        {/* Engine Origin Counts */}
        <div className="grid grid-cols-2 sm:grid-cols-3 gap-2 text-xs">
          <div className="rounded-md bg-muted/20 border border-border p-2 flex items-center gap-2">
            <Cpu className="h-3.5 w-3.5 text-signal dark:text-signal-secondary shrink-0" aria-hidden="true" />
            <div className="min-w-0">
              <div className="text-[10px] text-muted-foreground uppercase tracking-[0.06em] font-mono">Static Rules</div>
              <div className="font-bold text-foreground text-xs mt-0.5 tabular-nums">
                {result.static_findings_count} {result.static_findings_count === 1 ? 'rule' : 'rules'}
              </div>
            </div>
          </div>

          <div className="rounded-md bg-muted/20 border border-border p-2 flex items-center gap-2">
            <Sparkles className="h-3.5 w-3.5 text-foreground shrink-0" aria-hidden="true" />
            <div className="min-w-0">
              <div className="text-[10px] text-muted-foreground uppercase tracking-[0.06em] font-mono">AI Reasoning</div>
              <div className="font-bold text-foreground text-xs mt-0.5 tabular-nums">
                {result.ai_findings_count} {result.ai_findings_count === 1 ? 'defect' : 'defects'}
              </div>
            </div>
          </div>

          <div className="rounded-md bg-muted/20 border border-border p-2 flex items-center gap-2 col-span-2 sm:col-span-1">
            <Code2 className="h-3.5 w-3.5 text-emerald-700 dark:text-emerald-400 shrink-0" aria-hidden="true" />
            <div className="min-w-0">
              <div className="text-[10px] text-muted-foreground uppercase tracking-[0.06em] font-mono">Target Scope</div>
              <div className="font-bold text-foreground text-xs mt-0.5 truncate" title={result.target.path}>
                {result.target.type === 'symbol' && result.target.symbol
                  ? result.target.symbol
                  : result.target.type === 'range' && result.target.start_line
                  ? `L${result.target.start_line}–${result.target.end_line}`
                  : 'Full File'}
              </div>
            </div>
          </div>
        </div>

        {/* Per-Analyzer Status Telemetry */}
        {result.analyzer_statuses && result.analyzer_statuses.length > 0 && (
          <div className="flex items-center gap-1.5 flex-wrap pt-1 border-t border-border/40 text-[10px] font-mono">
            <span className="text-muted-foreground uppercase tracking-wider mr-1">Analyzers:</span>
            {result.analyzer_statuses.map((st, idx) => {
              const stClass =
                st.status === 'SUCCEEDED'
                  ? 'bg-emerald-500/10 text-emerald-400 border-emerald-500/25'
                  : st.status === 'SKIPPED'
                  ? 'bg-muted/30 text-muted-foreground border-border/50'
                  : st.status === 'TIMED_OUT'
                  ? 'bg-amber-500/15 text-amber-400 border-amber-500/30'
                  : 'bg-rose-500/15 text-rose-400 border-rose-500/30';
              return (
                <span
                  key={`${st.analyzer}-${idx}`}
                  className={cn('inline-flex items-center gap-1 px-1.5 py-0.5 rounded border', stClass)}
                  title={`${st.analyzer}: ${st.status}${st.reason ? ` (${st.reason})` : ''} · ${st.duration_ms}ms`}
                >
                  <span>{formatAnalyzerLabel(st.analyzer)}</span>
                  <span className="opacity-75">· {st.status}</span>
                </span>
              );
            })}
          </div>
        )}
      </div>

      {/* -------------------------------------------------------------- */}
      {/* Missing Context Warnings (if any on non-incomplete scans)      */}
      {/* -------------------------------------------------------------- */}
      {!isInsufficientContext && result.missing_context && result.missing_context.length > 0 && (
        <div className="rounded-xl border border-amber-500/30 bg-amber-500/10 p-3 space-y-1.5 text-xs text-amber-300">
          <div className="flex items-center gap-1.5 font-semibold text-[11px] uppercase tracking-wider">
            <Info className="h-3.5 w-3.5 text-amber-400 shrink-0" />
            <span>Analysis Scope Warnings ({result.missing_context.length}):</span>
          </div>
          <ul className="list-disc list-inside space-y-0.5 text-[11px] text-muted-foreground font-mono pl-1">
            {result.missing_context.map((msg, i) => (
              <li key={i}>{msg}</li>
            ))}
          </ul>
        </div>
      )}

      {/* -------------------------------------------------------------- */}
      {/* Advisory Scanner Notes (optional tools unavailable, etc.)      */}
      {/* -------------------------------------------------------------- */}
      {result.scanner_notes && result.scanner_notes.length > 0 && (
        <div className="rounded-xl border border-border/70 bg-muted/20 p-3 space-y-1 text-xs">
          <div className="flex items-center gap-1.5 font-semibold text-[11px] uppercase tracking-wider text-muted-foreground">
            <Info className="h-3.5 w-3.5 shrink-0" />
            <span>Scanner Notes ({result.scanner_notes.length}):</span>
          </div>
          <ul className="list-disc list-inside space-y-0.5 text-[11px] text-muted-foreground font-mono pl-1">
            {result.scanner_notes.map((note, i) => (
              <li key={i}>{note}</li>
            ))}
          </ul>
        </div>
      )}

      {/* -------------------------------------------------------------- */}
      {/* Insufficient Context / Source Unavailable State                */}
      {/* -------------------------------------------------------------- */}
      {isInsufficientContext && (
        <div className="rounded-xl border border-amber-500/35 bg-amber-500/10 p-6 text-center space-y-3">
          <div className="h-12 w-12 rounded-full bg-amber-500/20 border border-amber-500/40 text-amber-400 flex items-center justify-center mx-auto shadow-xs">
            <AlertTriangle className="h-6 w-6" />
          </div>
          <div className="space-y-1.5 max-w-md mx-auto">
            <h4 className="text-sm font-semibold text-amber-300">
              Analysis Incomplete — Source Unavailable
            </h4>
            <p className="text-xs text-muted-foreground leading-relaxed">
              Source code for{' '}
              <span className="font-mono text-foreground font-medium">
                {result.target.path || 'the selected target'}
              </span>{' '}
              could not be retrieved or analyzed, so no defect verification was performed.
            </p>
            {result.error_message && (
              <p className="text-[11px] font-mono text-amber-200/90 bg-amber-950/30 border border-amber-500/25 rounded-md px-2.5 py-1.5">
                {result.error_message}
              </p>
            )}
          </div>
          {result.missing_context && result.missing_context.length > 0 && (
            <ul className="text-left max-w-md mx-auto list-disc list-inside space-y-1 rounded-lg border border-amber-500/25 bg-background/40 p-3 text-[11px] text-muted-foreground font-mono">
              {result.missing_context.map((reason, idx) => (
                <li key={idx}>{reason}</li>
              ))}
            </ul>
          )}
          <p className="text-[11px] text-muted-foreground max-w-md mx-auto">
            Re-sync the repository or verify that the target file exists on the tracked branch, then retry the scan.
          </p>
        </div>
      )}

      {/* -------------------------------------------------------------- */}
      {/* Failed / Cancelled Scan State                                  */}
      {/* -------------------------------------------------------------- */}
      {isFailedScan && (
        <div className="rounded-xl border border-rose-500/35 bg-rose-500/10 p-6 text-center space-y-3">
          <div className="h-12 w-12 rounded-full bg-rose-500/20 border border-rose-500/40 text-rose-400 flex items-center justify-center mx-auto shadow-xs">
            <AlertOctagon className="h-6 w-6" />
          </div>
          <div className="space-y-1.5 max-w-md mx-auto">
            <h4 className="text-sm font-semibold text-rose-300">Analysis Failed</h4>
            <p className="text-xs text-muted-foreground leading-relaxed">
              {result.status === 'CANCELLED'
                ? 'The defect scan was cancelled before completion.'
                : 'The defect scan encountered an error before completing analysis.'}
            </p>
            {result.error_message && (
              <p className="text-[11px] font-mono text-rose-200/90 bg-rose-950/30 border border-rose-500/25 rounded-md px-2.5 py-1.5">
                {result.error_message}
              </p>
            )}
          </div>
          <p className="text-[11px] text-muted-foreground max-w-md mx-auto">
            Retry the scan or re-sync the repository if the problem persists.
          </p>
        </div>
      )}

      {/* -------------------------------------------------------------- */}
      {/* Zero Findings Success State (Strictly Gated Clean Scan)        */}
      {/* -------------------------------------------------------------- */}
      {isCleanScan && (
        <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 p-6 text-center space-y-3">
          <div className="h-12 w-12 rounded-full bg-emerald-500/20 border border-emerald-500/40 text-emerald-400 flex items-center justify-center mx-auto shadow-xs">
            <ShieldCheck className="h-6 w-6" />
          </div>
          <div className="space-y-1 max-w-sm mx-auto">
            <h4 className="text-sm font-semibold text-emerald-300">Clean Scan: No Bugs Detected</h4>
            <p className="text-xs text-muted-foreground leading-relaxed">
              No defect patterns, off-by-one errors, null dereferences, or dangerous patterns were identified in{' '}
              <span className="font-mono text-foreground font-medium">{result.target.path}</span>.
            </p>
          </div>
          <div className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md bg-emerald-500/15 border border-emerald-500/30 text-[10px] font-mono text-emerald-300">
            <Check className="h-3 w-3" />
            <span>{formatVerificationText(result.analyzers_run)}</span>
          </div>
        </div>
      )}

      {/* -------------------------------------------------------------- */}
      {/* Filters Bar (Only shown when findings exist)                   */}
      {/* -------------------------------------------------------------- */}
      {findings.length > 0 && (
        <div className="space-y-2.5">
          {/* Severity Pills */}
          <div className="flex items-center gap-1.5 overflow-x-auto pb-1 text-xs">
            <button
              type="button"
              data-active={selectedSeverity === 'ALL'}
              onClick={() => setSelectedSeverity('ALL')}
              className={cn(
                'inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border text-xs font-mono transition-all shrink-0',
                selectedSeverity === 'ALL'
                  ? 'bg-primary/20 text-primary border-primary font-semibold shadow-xs'
                  : 'bg-muted/20 border-border/60 text-muted-foreground hover:text-foreground hover:bg-muted/40'
              )}
            >
              <span>All</span>
              <span className="text-[10px] px-1 rounded bg-background/60 border border-border/40">
                {findings.length}
              </span>
            </button>

            {(['CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'INFO'] as FindingSeverity[]).map((sev) => {
              const cfg = SEVERITY_CONFIG[sev];
              const count = severityCounts[sev];
              const isActive = selectedSeverity === sev;
              const Icon = cfg.icon;

              return (
                <button
                  key={sev}
                  type="button"
                  data-active={isActive}
                  onClick={() => setSelectedSeverity((prev) => (prev === sev ? 'ALL' : sev))}
                  className={cn(
                    'inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border text-xs font-medium transition-all shrink-0 font-mono',
                    isActive
                      ? cfg.badgeClass + ' font-semibold shadow-xs ring-1 ring-ring/40'
                      : count > 0
                      ? 'border-border/60 bg-muted/20 text-muted-foreground hover:text-foreground hover:bg-muted/40'
                      : 'border-border/30 bg-muted/5 text-muted-foreground/50 opacity-60'
                  )}
                  title={`Filter by ${cfg.label} severity (${count} findings)`}
                >
                  <Icon className={cn('h-3 w-3', cfg.textClass)} />
                  <span>{cfg.label}</span>
                  <span className="text-[10px] px-1 rounded bg-background/50 border border-border/40">
                    {count}
                  </span>
                </button>
              );
            })}
          </div>

          {/* Search & Category / File Dropdowns */}
          <div className="grid grid-cols-1 sm:grid-cols-12 gap-2 text-xs">
            {/* Search Input */}
            <div className="sm:col-span-6 relative flex items-center">
              <Search className="h-3 w-3 absolute left-2.5 text-muted-foreground pointer-events-none" />
              <input
                type="text"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="Search findings, rules, evidence…"
                className="w-full pl-7 pr-7 py-1.5 text-xs rounded-lg bg-muted/20 border border-border text-foreground placeholder:text-muted-foreground focus:outline-none focus:border-primary transition-colors font-mono"
              />
              {searchQuery && (
                <button
                  type="button"
                  onClick={() => setSearchQuery('')}
                  className="absolute right-2 text-muted-foreground hover:text-foreground"
                  aria-label="Clear search"
                >
                  <X className="h-3 w-3" />
                </button>
              )}
            </div>

            {/* Category Dropdown */}
            <div className="sm:col-span-3">
              <select
                value={selectedCategory}
                onChange={(e) => setSelectedCategory(e.target.value)}
                className="w-full py-1.5 px-2 text-xs rounded-lg bg-muted/20 border border-border text-foreground focus:outline-none focus:border-primary transition-colors truncate font-mono"
                aria-label="Filter by category"
              >
                <option value="ALL">All Categories ({availableCategories.length})</option>
                {availableCategories.map((cat) => (
                  <option key={cat} value={cat}>
                    {formatCategory(cat)}
                  </option>
                ))}
              </select>
            </div>

            {/* File Dropdown */}
            <div className="sm:col-span-3">
              <select
                value={selectedFile}
                onChange={(e) => setSelectedFile(e.target.value)}
                className="w-full py-1.5 px-2 text-xs rounded-lg bg-muted/20 border border-border text-foreground focus:outline-none focus:border-primary transition-colors truncate font-mono"
                aria-label="Filter by file"
              >
                <option value="ALL">All Files ({availableFiles.length})</option>
                {availableFiles.map((f) => (
                  <option key={f} value={f}>
                    {f.split('/').pop() || f}
                  </option>
                ))}
              </select>
            </div>
          </div>

          {/* Active Filter Indicator & Reset */}
          {hasActiveFilters && (
            <div className="flex items-center justify-between text-[11px] text-muted-foreground px-1">
              <span>
                Showing <strong className="text-foreground">{filteredFindings.length}</strong> of{' '}
                {findings.length} findings
              </span>
              <button
                type="button"
                onClick={handleResetFilters}
                className="text-primary hover:underline inline-flex items-center gap-1 font-mono"
              >
                <Filter className="h-2.5 w-2.5" />
                <span>Reset filters</span>
              </button>
            </div>
          )}
        </div>
      )}

      {/* -------------------------------------------------------------- */}
      {/* Findings List                                                  */}
      {/* -------------------------------------------------------------- */}
      {findings.length > 0 && (
        <div className="space-y-3">
          {filteredFindings.length === 0 ? (
            <div className="rounded-xl border border-dashed border-border p-6 text-center space-y-2">
              <p className="text-xs text-muted-foreground">
                No findings match your active filters.
              </p>
              <button
                type="button"
                onClick={handleResetFilters}
                className="text-xs font-medium text-primary hover:underline font-mono"
              >
                Clear all filters
              </button>
            </div>
          ) : (
            filteredFindings.map((finding, index) => {
              const isCitedActive = Boolean(
                activeSourceReference &&
                activeSourceReference.file_path === finding.source_reference?.file_path &&
                activeSourceReference.start_line === finding.source_reference?.start_line
              );
              return (
                <WindowedRow
                  key={finding.id}
                  enabled={filteredFindings.length > 50}
                  estimatedHeight={148}
                  initiallyVisible={index < 8}
                  keepMounted={Boolean(expandedFindings[finding.id] || isCitedActive)}
                >
                  {() => (
                    <BugFindingCard
                      finding={finding}
                      isExpanded={Boolean(expandedFindings[finding.id])}
                      isCitedActive={isCitedActive}
                      copied={copiedFindingId === finding.id}
                      toggleExpand={toggleExpand}
                      handleCopyIssueMarkdown={handleCopyIssueMarkdown}
                      onSelectSourceReference={onSelectSourceReference}
                    />
                  )}
                </WindowedRow>
              );
            })
          )}
        </div>
      )}

      {/* -------------------------------------------------------------- */}
      {/* Refuted Findings (Collapsed / Hidden by Default)               */}
      {/* -------------------------------------------------------------- */}
      {refutedFindings.length > 0 && (
        <div className="rounded-xl border border-border/60 bg-muted/15 p-3 space-y-3">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 text-xs text-muted-foreground font-mono">
              <ShieldCheck className="h-3.5 w-3.5 text-muted-foreground" />
              <span>
                Refuted Findings ({refutedFindings.length}) — mitigated by defensive guards or sanitizers
              </span>
            </div>
            <button
              type="button"
              onClick={() => setShowRefuted((prev) => !prev)}
              className="inline-flex items-center gap-1 px-2 py-1 rounded-md border border-border/60 bg-background/60 hover:bg-muted text-[11px] font-mono text-foreground/80 hover:text-foreground transition-colors"
            >
              {showRefuted ? (
                <>
                  <ChevronUp className="h-3 w-3" />
                  <span>Hide Refuted</span>
                </>
              ) : (
                <>
                  <ChevronDown className="h-3 w-3" />
                  <span>Show Refuted</span>
                </>
              )}
            </button>
          </div>

          {showRefuted && (
            <div className="space-y-3">
              {refutedFindings.map((finding) => {
                const isCitedActive = Boolean(
                  activeSourceReference &&
                  activeSourceReference.file_path === finding.source_reference?.file_path &&
                  activeSourceReference.start_line === finding.source_reference?.start_line
                );
                return (
                  <BugFindingCard
                    key={finding.id}
                    finding={finding}
                    isExpanded={Boolean(expandedFindings[finding.id])}
                    isCitedActive={isCitedActive}
                    copied={copiedFindingId === finding.id}
                    toggleExpand={toggleExpand}
                    handleCopyIssueMarkdown={handleCopyIssueMarkdown}
                    onSelectSourceReference={onSelectSourceReference}
                  />
                );
              })}
            </div>
          )}
        </div>
      )}
    </div>
  );
}


const BugFindingCard = memo(function BugFindingCard({
  finding,
  isExpanded,
  isCitedActive,
  copied,
  toggleExpand,
  handleCopyIssueMarkdown,
  onSelectSourceReference,
}: {
  finding: BugFinding;
  isExpanded: boolean;
  isCitedActive: boolean;
  copied: boolean;
  toggleExpand: (id: string) => void;
  handleCopyIssueMarkdown: (finding: BugFinding) => void;
  onSelectSourceReference?: (source: SourceReference) => void;
}) {
  const sevCfg = SEVERITY_CONFIG[finding.severity] || SEVERITY_CONFIG.LOW;
  const originCfg = SOURCE_TYPE_CONFIG[finding.source_type] || SOURCE_TYPE_CONFIG.AI;
                const SevIcon = sevCfg.icon;
  const OriginIcon = originCfg.icon;

  const hasLines =
    typeof finding.source_reference?.start_line === 'number' &&
    typeof finding.source_reference?.end_line === 'number';


  return (
    <div
      key={finding.id}
      className={cn(
        'rounded-xl border bg-card/60 backdrop-blur-xs transition-all overflow-hidden shadow-xs border-l-4',
        sevCfg.borderClass,
        isCitedActive
          ? 'border-cyan-400 ring-2 ring-cyan-500/30'
          : 'border-border/80 hover:border-border'
      )}
    >
      {/* Card Header (Clickable to toggle expand) */}
      <div
        onClick={() => toggleExpand(finding.id)}
        className="p-3 cursor-pointer hover:bg-muted/15 transition-colors space-y-2"
      >
        <div className="flex items-start justify-between gap-2">
          <div className="flex items-center gap-1.5 flex-wrap min-w-0">
            {/* Severity Badge */}
            <span
              className={cn(
                'inline-flex items-center gap-1 px-2 py-0.5 rounded-md border text-[10px] font-bold font-mono uppercase tracking-wider',
                sevCfg.badgeClass
              )}
            >
              <SevIcon className="h-3 w-3" />
              <span>{finding.severity}</span>
            </span>

            {/* Origin Badge */}
            <span
              className={cn(
                'inline-flex items-center gap-1 px-2 py-0.5 rounded-md border text-[10px] font-mono',
                originCfg.className
              )}
              title={originCfg.description}
            >
              <OriginIcon className="h-3 w-3" />
              <span>
                {originCfg.label}
                {engineLabel(finding.provenance) ? ` · ${engineLabel(finding.provenance)}` : ''}
              </span>
            </span>

            {/* Rule ID Tag (if available) */}
            {finding.rule_id && (
              <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-muted/40 border border-border/50 text-[10px] font-mono text-muted-foreground">
                <span>#{finding.rule_id}</span>
              </span>
            )}

            {/* Priority Score Badge */}
            {typeof finding.priority_score === 'number' && (
              <span
                className={cn(
                  'inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md border text-[10px] font-bold font-mono tracking-tight',
                  finding.priority_score >= 80
                    ? 'bg-rose-500/15 text-rose-300 border-rose-500/30'
                    : finding.priority_score >= 60
                    ? 'bg-amber-500/15 text-amber-300 border-amber-500/30'
                    : 'bg-signal-secondary/70 dark:bg-muted text-orange-800 dark:text-signal-secondary border-signal/30'
                )}
                title={`Calculated Priority Score: ${finding.priority_score}/100 (Formula: 0.35S + 0.25R + 0.20E + 0.10B + 0.10C)`}
              >
                <span>P:{finding.priority_score}</span>
              </span>
            )}

            {/* Evidence Level Badge */}
            {finding.evidence_level && EVIDENCE_LEVEL_CONFIG[finding.evidence_level] && (
              <span
                className={cn(
                  'inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md border text-[10px] font-mono font-medium',
                  EVIDENCE_LEVEL_CONFIG[finding.evidence_level].className
                )}
                title={EVIDENCE_LEVEL_CONFIG[finding.evidence_level].description}
              >
                {(() => {
                  const EvIcon = EVIDENCE_LEVEL_CONFIG[finding.evidence_level].icon;
                  return <EvIcon className="h-3 w-3" />;
                })()}
                <span>{EVIDENCE_LEVEL_CONFIG[finding.evidence_level].label}</span>
              </span>
            )}

            {/* Category */}
            <span className="text-[10px] text-muted-foreground font-mono bg-muted/20 px-1.5 py-0.5 rounded border border-border/40">
              {formatCategory(finding.category)}
            </span>

            {/* Uncertainty Badge */}
            {finding.is_uncertain && (
              <span
                className="inline-flex items-center gap-0.5 text-[9px] font-mono px-1.5 py-0.5 rounded bg-amber-500/10 text-amber-400 border border-amber-500/25"
                title="Conclusion is uncertain; runtime verification recommended."
              >
                <HelpCircle className="h-2.5 w-2.5" />
                <span>Uncertain</span>
              </span>
            )}
          </div>

          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              toggleExpand(finding.id);
            }}
            className="text-muted-foreground hover:text-foreground p-0.5 shrink-0"
            aria-label={isExpanded ? 'Collapse finding' : 'Expand finding'}
          >
            {isExpanded ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
          </button>
        </div>

        {/* Title */}
        <h4 className="text-xs font-semibold text-foreground tracking-tight leading-snug">
          {finding.title}
        </h4>

        {/* Source Reference & Line Range Navigation */}
        {finding.source_reference?.file_path && (
          <div className="flex items-center justify-between gap-2 pt-1 border-t border-border/40 text-[11px] font-mono">
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                if (finding.source_reference && onSelectSourceReference) {
                  onSelectSourceReference(finding.source_reference);
                }
              }}
              className={cn(
                'inline-flex items-center gap-1.5 text-left text-[11px] font-mono transition-colors rounded hover:underline cursor-pointer truncate max-w-full',
                hasLines ? 'text-primary hover:text-primary/90' : 'text-muted-foreground'
              )}
              title={
                hasLines
                  ? `Navigate to ${finding.source_reference.file_path}: Lines ${finding.source_reference.start_line}-${finding.source_reference.end_line}`
                  : `Source file: ${finding.source_reference.file_path}`
              }
            >
              <FileCode className="h-3 w-3 shrink-0" />
              <span className="truncate">{finding.source_reference.file_path}</span>
              {hasLines && (
                <span className="text-[10px] px-1 py-0.2 rounded bg-primary/10 border border-primary/20 shrink-0">
                  L{finding.source_reference.start_line}–{finding.source_reference.end_line}
                </span>
              )}
            </button>

            {finding.confidence && (
              <span className="text-[10px] text-muted-foreground font-mono shrink-0 hidden sm:inline">
                Confidence:{' '}
                <span className="text-foreground capitalize">{finding.confidence}</span>
              </span>
            )}
          </div>
        )}
      </div>

      {/* Card Body (Expanded Details) */}
      {isExpanded && (
        <div className="px-3.5 pb-3.5 pt-1 space-y-3 text-xs border-t border-border/50 bg-background/40">
          {/* Description */}
          <div className="space-y-1">
            <span className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider font-mono">
              Description & Impact:
            </span>
            <p className="text-xs text-foreground/90 leading-relaxed font-sans">
              {finding.description}
            </p>
          </div>

          {/* Code Evidence */}
          {finding.evidence && (
            <div className="space-y-1">
              <span className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider font-mono">
                Supporting Evidence:
              </span>
              <div className="rounded-lg bg-black/40 border border-border/70 p-2.5 font-mono text-[11px] overflow-x-auto text-amber-300 whitespace-pre leading-relaxed select-text">
                {finding.evidence}
              </div>
            </div>
          )}

          {/* Suggested Fix / Remediation */}
          {finding.suggested_fix ? (
            <div className="space-y-1">
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-semibold text-emerald-400 uppercase tracking-wider font-mono flex items-center gap-1">
                  <CheckCircle2 className="h-3 w-3" />
                  Suggested Remediation:
                </span>
                <span className="text-[9px] text-muted-foreground font-mono italic">
                  Review before applying
                </span>
              </div>
              <div className="rounded-lg bg-emerald-950/25 border border-emerald-500/30 p-2.5 font-mono text-[11px] overflow-x-auto text-emerald-300 whitespace-pre leading-relaxed select-text">
                {finding.suggested_fix}
              </div>
            </div>
          ) : (
            <p className="text-[10px] text-muted-foreground/80 italic font-mono">
              Remediation: No automated fix suggested. Manual code refactoring recommended.
            </p>
          )}

          {/* Uncertainty Note */}
          {finding.is_uncertain && (
            <div className="rounded-lg bg-amber-500/10 border border-amber-500/25 p-2 text-[11px] text-amber-300 flex items-start gap-1.5">
              <AlertTriangle className="h-3.5 w-3.5 shrink-0 mt-0.5 text-amber-400" />
              <span>
                This finding was identified based on pattern heuristics. Confirm whether surrounding runtime preconditions or framework guards mitigate this defect.
              </span>
            </div>
          )}

          {/* Cross-File Dependency & Data Flow Trace */}
          {finding.dependency_trace && finding.dependency_trace.length > 0 && (
            <div className="space-y-1.5">
              <span className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider font-mono flex items-center gap-1">
                <GitBranch className="h-3 w-3 text-cyan-400" />
                Cross-File Dependency & Data Flow Trace:
              </span>
              <div className="flex flex-wrap items-center gap-1.5 p-2 rounded-lg bg-black/30 border border-border/60 text-[11px] font-mono">
                {finding.dependency_trace.map((step, idx) => (
                  <span key={idx} className="inline-flex items-center gap-1.5">
                    <span className="px-2 py-0.5 rounded bg-cyan-950/40 text-cyan-300 border border-cyan-500/30">
                      {step}
                    </span>
                    {idx < (finding.dependency_trace?.length ?? 0) - 1 && (
                      <ArrowRight className="h-3 w-3 text-muted-foreground/60 shrink-0" />
                    )}
                  </span>
                ))}
              </div>
            </div>
          )}

          {/* Counterevidence & Protective Guards Inspected */}
          {finding.counterevidence && finding.counterevidence.length > 0 && (
            <div className="space-y-1">
              <span className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider font-mono flex items-center gap-1">
                <ShieldCheck className="h-3 w-3 text-emerald-400" />
                Counterevidence & Protective Guards Inspected:
              </span>
              <div className="rounded-lg bg-muted/20 border border-border/60 p-2 space-y-1 text-[11px] font-mono">
                {finding.counterevidence.map((ce, idx) => (
                  <div key={idx} className="flex items-start gap-1.5 text-muted-foreground">
                    <Check className="h-3 w-3 text-emerald-400 shrink-0 mt-0.5" />
                    <span>{ce}</span>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Footer Action: Copy GitHub Issue Markdown */}
          <div className="flex items-center justify-between pt-2 border-t border-border/40">
            <span className="text-[10px] text-muted-foreground font-mono">
              Reproduction: <span className="text-foreground">{finding.reproduction_status || 'NOT_TESTED'}</span>
            </span>
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                handleCopyIssueMarkdown(finding);
              }}
              className="inline-flex items-center gap-1 px-2 py-1 rounded bg-muted/40 hover:bg-muted text-[11px] font-mono text-foreground/80 hover:text-foreground transition-colors border border-border/50"
              title="Copy formatted markdown for GitHub Issue"
            >
              {copied ? (
                <>
                  <Check className="h-3 w-3 text-emerald-400" />
                  <span className="text-emerald-400">Copied to clipboard</span>
                </>
              ) : (
                <>
                  <Copy className="h-3 w-3 text-muted-foreground" />
                  <span>Copy as GitHub Issue</span>
                </>
              )}
            </button>
          </div>
        </div>
      )}
    </div>
  );
});
