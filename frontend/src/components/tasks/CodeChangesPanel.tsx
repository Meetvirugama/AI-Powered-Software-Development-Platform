import { useState } from 'react';
import {
  FileCode,
  FileDiff,
  Plus,
  Minus,
  ChevronDown,
  ChevronRight,
  Target,
  ListTodo,
  Layers,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
} from 'lucide-react';
import { useRevertTaskFile, useTaskDiff } from '../../hooks/useTasks';
import type { RevertWorkspaceFileResponse, TaskDiffRanges, VerificationFinding } from '../../types/task';
import type { ApiError } from '../../types/api';
import { LoadingSpinner } from '../shared/LoadingSpinner';
import { ErrorMessage } from '../shared/ErrorMessage';
import { cn } from '../../lib/utils';
import { tokenizeCodeLine, TOKEN_COLOR_CLASS } from '../../utils/virtualizationAndSyntax';

export interface CodeChangesPanelProps {
  taskId?: string;
  repositoryId?: string;
  plannedTargetFiles?: string[];
  plannedExpectedFiles?: string[];
  verificationFindings?: VerificationFinding[];
  diffData?: TaskDiffRanges | null;
  isLoading?: boolean;
  error?: ApiError | null;
  canRevert?: boolean;
  onFileReverted?: (result: RevertWorkspaceFileResponse) => void;
  className?: string;
}

function getFileStatusBadge(status: string) {
  switch (status.toLowerCase()) {
    case 'added':
      return {
        label: 'ADDED',
        className: 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border-emerald-500/30',
      };
    case 'removed':
    case 'deleted':
      return {
        label: 'REMOVED',
        className: 'bg-rose-500/10 text-rose-700 dark:text-rose-400 border-rose-500/30',
      };
    case 'renamed':
      return {
        label: 'RENAMED',
        className: 'bg-amber-500/10 text-amber-700 dark:text-amber-400 border-amber-500/25',
      };
    case 'modified':
    default:
      return {
        label: 'MODIFIED',
        className: 'bg-signal-secondary/70 dark:bg-muted text-orange-800 dark:text-signal-secondary border-signal/30',
      };
  }
}

export function CodeChangesPanel({
  taskId,
  repositoryId,
  plannedTargetFiles = [],
  plannedExpectedFiles = [],
  verificationFindings = [],
  diffData: initialDiff,
  isLoading: initialLoading,
  error: initialError,
  canRevert = Boolean(taskId),
  onFileReverted,
  className,
}: CodeChangesPanelProps) {
  const {
    data: fetchedDiff,
    isLoading: queryLoading,
    isError: queryIsError,
    error: queryError,
    refetch,
    isFetching,
  } = useTaskDiff(taskId, repositoryId, {
    enabled: initialDiff === undefined,
  });

  const revertMutation = useRevertTaskFile(taskId || '');
  const [revertNotice, setRevertNotice] = useState<RevertWorkspaceFileResponse | null>(null);
  const [revertingFile, setRevertingFile] = useState<string | null>(null);

  const handleRevertFile = async (filePath: string) => {
    if (!taskId || revertMutation.isPending) return;
    setRevertingFile(filePath);
    try {
      const res = await revertMutation.mutateAsync(filePath);
      setRevertNotice(res);
      onFileReverted?.(res);
    } catch {
      // Error surfaced via revertMutation.error
    } finally {
      setRevertingFile(null);
    }
  };

  const diffData = initialDiff !== undefined ? initialDiff : fetchedDiff;
  const isLoading = initialLoading !== undefined ? initialLoading : queryLoading;
  const error = initialError !== undefined ? initialError : (queryIsError ? queryError : null);

  // Expanded file patches state
  const [expandedFiles, setExpandedFiles] = useState<Record<string, boolean>>({});

  function toggleFile(filePath: string) {
    setExpandedFiles((prev) => ({
      ...prev,
      [filePath]: !prev[filePath],
    }));
  }

  // Deduplicate planned files
  const uniqueTargetFiles = Array.from(new Set(plannedTargetFiles));
  const uniqueExpectedFiles = Array.from(new Set(plannedExpectedFiles));

  return (
    <div
      data-testid="code-changes-panel"
      className={cn(
        'min-w-0 rounded-lg border border-border bg-card p-5 shadow-xs space-y-6',
        className
      )}
    >
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-3">
        <div className="flex items-center gap-2 min-w-0">
          <FileDiff className="h-4 w-4 text-primary shrink-0" />
          <h3 className="text-base font-semibold text-foreground">Code Changes & Diff Telemetry</h3>
        </div>

        <button
          type="button"
          onClick={() => refetch()}
          disabled={isFetching || isLoading}
          aria-label="Refresh diff telemetry"
          className="inline-flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground p-1 rounded hover:bg-accent transition-colors disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          title="Refresh diff telemetry"
        >
          <RefreshCw className={cn('h-3.5 w-3.5', (isFetching || isLoading) && 'animate-spin')} />
        </button>
      </div>

      {/* ------------------------------------------------------------------ */}
      {/* Section 1: Planned Changes (Pre-Execution Forecast)                */}
      {/* ------------------------------------------------------------------ */}
      <div className="rounded-md border border-border/80 bg-background/40 p-4 space-y-3 min-w-0">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h4 className="text-xs font-semibold uppercase text-muted-foreground tracking-wider flex items-center gap-1.5">
            <Layers className="h-3.5 w-3.5 text-primary shrink-0" />
            Planned Changes (Pre-Execution Forecast)
          </h4>
          <span className="text-[11px] text-muted-foreground/80 italic">
            Not actual modifications
          </span>
        </div>

        <p className="text-xs text-muted-foreground">
          Files forecasted by task requirements and implementation plan steps. These reflect planned scope, not verified workspace modifications.
        </p>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-3 pt-1">
          {/* Requirement Target Files */}
          <div className="space-y-1.5 min-w-0">
            <span className="text-[11px] font-medium text-foreground flex items-center gap-1">
              <Target className="h-3 w-3 text-primary shrink-0" />
              Requirement Target Files ({uniqueTargetFiles.length})
            </span>
            {uniqueTargetFiles.length > 0 ? (
              <div className="flex flex-wrap gap-1.5">
                {uniqueTargetFiles.map((file) => (
                  <span
                    key={file}
                    className="font-mono text-[11px] bg-background px-2 py-0.5 rounded border border-border/80 text-foreground/90 break-all"
                  >
                    {file}
                  </span>
                ))}
              </div>
            ) : (
              <p className="text-xs text-muted-foreground italic">No requirement targets specified.</p>
            )}
          </div>

          {/* Plan Expected Files */}
          <div className="space-y-1.5 min-w-0">
            <span className="text-[11px] font-medium text-foreground flex items-center gap-1">
              <ListTodo className="h-3 w-3 text-sky-700 dark:text-sky-400 shrink-0" />
              Plan Expected Files ({uniqueExpectedFiles.length})
            </span>
            {uniqueExpectedFiles.length > 0 ? (
              <div className="flex flex-wrap gap-1.5">
                {uniqueExpectedFiles.map((file) => (
                  <span
                    key={file}
                    className="font-mono text-[11px] bg-background px-2 py-0.5 rounded border border-border/80 text-foreground/90 break-all"
                  >
                    {file}
                  </span>
                ))}
              </div>
            ) : (
              <p className="text-xs text-muted-foreground italic">No plan files specified.</p>
            )}
          </div>
        </div>
      </div>

      {/* ------------------------------------------------------------------ */}
      {/* Section 2: Actual Workspace Modifications (Git Diff Telemetry)     */}
      {/* ------------------------------------------------------------------ */}
      <div className="space-y-3 min-w-0">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h4 className="text-xs font-semibold uppercase text-muted-foreground tracking-wider flex items-center gap-1.5">
            <FileCode className="h-3.5 w-3.5 text-emerald-700 dark:text-emerald-400 shrink-0" />
            Actual Workspace Modifications
          </h4>

          {diffData && (
            <div className="flex flex-wrap items-center gap-3 font-mono text-xs">
              <span className="text-muted-foreground">
                {diffData.total_files_changed} file{diffData.total_files_changed === 1 ? '' : 's'} changed
              </span>
              <span className="text-emerald-700 dark:text-emerald-400 font-semibold flex items-center">
                <Plus className="h-3 w-3 inline" />
                {diffData.total_additions}
              </span>
              <span className="text-rose-700 dark:text-rose-400 font-semibold flex items-center">
                <Minus className="h-3 w-3 inline" />
                {diffData.total_deletions}
              </span>
            </div>
          )}
        </div>

        {revertNotice && (
          <div
            role="status"
            data-testid="file-revert-notice"
            className={cn(
              'rounded-md border px-3 py-2 text-xs',
              revertNotice.verification_invalidated
                ? 'border-amber-500/40 bg-amber-500/10 text-amber-900 dark:text-amber-200'
                : 'border-emerald-500/40 bg-emerald-500/10 text-emerald-900 dark:text-emerald-200'
            )}
          >
            {revertNotice.message}
          </div>
        )}

        {revertMutation.isError && revertMutation.error && (
          <div role="alert" data-testid="file-revert-error">
            <ErrorMessage error={revertMutation.error} message="Failed to revert file cleanly." />
          </div>
        )}

        {isLoading ? (
          <div className="py-8 text-center space-y-2">
            <LoadingSpinner size="sm" label="Loading git diff..." />
            <p className="text-xs text-muted-foreground">Inspecting workspace branch diff...</p>
          </div>
        ) : error ? (
          <div data-testid="diff-error-state" className="space-y-3 py-1">
            <ErrorMessage error={error} message="Failed to load git diff telemetry." />
            <div className="flex justify-end">
              <button
                type="button"
                onClick={() => refetch()}
                className="inline-flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground px-2.5 py-1 rounded border border-border hover:bg-accent transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <RefreshCw className="h-3 w-3" />
                Retry Loading Diff
              </button>
            </div>
          </div>
        ) : !diffData || !diffData.files ? (
          <div data-testid="diff-unavailable-state" className="p-4 border border-dashed border-border rounded-md bg-background/50 text-center space-y-1.5">
            <p className="text-xs font-medium text-foreground">Diff Telemetry Unavailable</p>
            <p className="text-xs text-muted-foreground">
              Workspace git diff has not been generated or execution has not modified files yet.
            </p>
          </div>
        ) : diffData.files.length === 0 ? (
          <div data-testid="empty-diff-state" className="p-6 text-center border border-dashed border-border rounded-md bg-background/50 space-y-1.5">
            <FileDiff className="h-6 w-6 mx-auto text-muted-foreground/60" />
            <p className="text-xs font-medium text-foreground">No Actual Changes Detected</p>
            <p className="text-xs text-muted-foreground">
              The isolated workspace currently has zero modified files relative to the base revision.
            </p>
          </div>
        ) : (
          <div className="space-y-2.5 min-w-0">
            {diffData.files.map((file) => {
              const badge = getFileStatusBadge(file.status);
              const isExpanded = expandedFiles[file.file_path] ?? true;
              const fileFindings = verificationFindings.filter(
                (f) =>
                  f.file_path &&
                  (f.file_path === file.file_path ||
                    file.file_path.endsWith(f.file_path) ||
                    f.file_path.endsWith(file.file_path))
              );

              return (
                <div
                  key={file.file_path}
                  data-testid={`diff-file-${file.file_path}`}
                  className="min-w-0 rounded-md border border-border bg-muted/15 overflow-hidden"
                >
                  {/* File Header */}
                  <div className="w-full flex flex-wrap items-center justify-between gap-2 p-3 hover:bg-accent/40 transition-colors">
                    <button
                      type="button"
                      aria-expanded={isExpanded}
                      onClick={() => toggleFile(file.file_path)}
                      className="flex flex-wrap items-center gap-2 min-w-0 flex-1 text-left cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
                    >
                      {isExpanded ? (
                        <ChevronDown className="h-4 w-4 text-muted-foreground shrink-0" aria-hidden="true" />
                      ) : (
                        <ChevronRight className="h-4 w-4 text-muted-foreground shrink-0" aria-hidden="true" />
                      )}
                      <span className="font-mono text-xs font-semibold text-foreground truncate">
                        {file.file_path}
                      </span>
                      <span
                        className={cn(
                          'font-mono text-[10px] font-semibold px-1.5 py-0.5 rounded border shrink-0',
                          badge.className
                        )}
                      >
                        {badge.label}
                      </span>
                      {fileFindings.length > 0 && (
                        <span className="inline-flex items-center gap-1 font-mono text-[10px] font-bold bg-rose-500/10 text-rose-800 dark:text-rose-300 border border-rose-500/30 px-1.5 py-0.5 rounded shrink-0 tabular-nums">
                          <ShieldAlert className="h-3 w-3" aria-hidden="true" />
                          {fileFindings.length} finding{fileFindings.length === 1 ? '' : 's'}
                        </span>
                      )}
                    </button>

                    <div className="flex items-center gap-3 font-mono text-xs shrink-0 tabular-nums">
                      <span className="text-emerald-700 dark:text-emerald-400 font-medium">+{file.additions}</span>
                      <span className="text-rose-700 dark:text-rose-400 font-medium">-{file.deletions}</span>
                      {canRevert && taskId && (
                        <button
                          type="button"
                          aria-label={`Revert ${file.file_path}`}
                          disabled={revertMutation.isPending}
                          onClick={() => void handleRevertFile(file.file_path)}
                          className="inline-flex items-center gap-1 font-sans text-[11px] font-medium px-2 py-1 rounded-md border border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300 hover:bg-rose-500/20 transition-colors disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        >
                          <RotateCcw className={cn('h-3 w-3', revertingFile === file.file_path && 'animate-spin')} aria-hidden="true" />
                          {revertingFile === file.file_path ? 'Reverting...' : 'Revert File'}
                        </button>
                      )}
                    </div>
                  </div>

                  {/* Inline File Verification Findings */}
                  {fileFindings.length > 0 && (
                    <div className="mx-3 mb-2 p-2.5 rounded-md bg-rose-500/[0.06] border border-rose-500/25 border-l-[3px] border-l-rose-600 text-[11px] text-rose-900 dark:text-rose-200 space-y-1">
                      <div className="flex items-center gap-1.5 font-semibold text-rose-800 dark:text-rose-300">
                        <ShieldAlert className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                        <span>Associated Verification Findings:</span>
                      </div>
                      {fileFindings.map((f) => (
                        <div key={f.id} className="pl-5 text-rose-800/90 dark:text-rose-200/90 font-mono text-[10px] flex flex-wrap items-center gap-2 min-w-0">
                          <span className="uppercase font-bold text-[9px] bg-rose-500/20 px-1 rounded shrink-0">{f.severity}</span>
                          <span className="break-words">{f.message}</span>
                          {f.line_number && <span className="text-muted-foreground shrink-0">(Line {f.line_number})</span>}
                        </div>
                      ))}
                    </div>
                  )}

                  {/* Diff Hunk Content */}
                  {isExpanded && (
                    <div className="border-t border-border/80 bg-background/80 p-3 font-mono text-xs overflow-x-auto max-h-72 overflow-y-auto">
                      {file.patch ? (
                        <pre className="min-w-full w-max space-y-0.5 leading-relaxed">
                          {file.patch.split('\n').map((line, idx) => {
                            let lineStyle = 'text-foreground/85 block px-1.5';
                            if (line.startsWith('+') && !line.startsWith('+++')) {
                              lineStyle = 'text-emerald-800 dark:text-emerald-300 bg-emerald-500/[0.08] border-l-2 border-l-emerald-600 block px-1.5';
                            } else if (line.startsWith('-') && !line.startsWith('---')) {
                              lineStyle = 'text-rose-800 dark:text-rose-300 bg-rose-500/[0.08] border-l-2 border-l-rose-600 block px-1.5';
                            } else if (line.startsWith('@@')) {
                              lineStyle = 'text-muted-foreground bg-muted/60 border-y border-border/60 block px-1.5 py-0.5 my-0.5 font-semibold';
                            }

                            const isHeaderOrHunk = line.startsWith('+++') || line.startsWith('---') || line.startsWith('@@');
                            const prefixChar = !isHeaderOrHunk && (line.startsWith('+') || line.startsWith('-') || line.startsWith(' ')) ? line[0] : '';
                            const codeBody = prefixChar ? line.slice(1) : line;
                            const syntaxTokens = isHeaderOrHunk ? null : tokenizeCodeLine(codeBody);

                            return (
                              <span key={idx} className={lineStyle}>
                                {line ? (
                                  syntaxTokens ? (
                                    <>
                                      {prefixChar}
                                      {syntaxTokens.map((tok, tIdx) => (
                                        <span key={tIdx} className={tok.kind === 'plain' ? undefined : TOKEN_COLOR_CLASS[tok.kind]}>
                                          {tok.text}
                                        </span>
                                      ))}
                                    </>
                                  ) : (
                                    line
                                  )
                                ) : (
                                  ' '
                                )}
                              </span>
                            );
                          })}
                        </pre>
                      ) : file.diff_ranges && file.diff_ranges.length > 0 ? (
                        <div className="space-y-1">
                          <p className="text-muted-foreground text-[11px] mb-1">Modified Line Ranges:</p>
                          {file.diff_ranges.map((rng, rIdx) => (
                            <div key={rIdx} className="text-foreground/90 pl-2">
                              • Lines {rng.start_line} – {rng.end_line} ({rng.change_type || 'modified'})
                            </div>
                          ))}
                        </div>
                      ) : (
                        <p className="text-muted-foreground italic text-xs">
                          Diff hunks not captured for this file.
                        </p>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
