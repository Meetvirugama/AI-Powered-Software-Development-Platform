import { useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import {
  GitPullRequestDraft,
  GitBranch,
  GitCommit,
  FolderGit2,
  ExternalLink,
  ShieldAlert,
  AlertTriangle,
  CheckCircle2,
  Lock,
  UploadCloud,
  Clock,
} from 'lucide-react';
import {
  useTaskPullRequest,
  usePublishDraftPR,
  useTaskVerification,
  useCheckStaleRevision,
  taskKeys,
} from '../../hooks/useTasks';
import { useRepository } from '../../hooks/useRepositories';
import { authorizeTaskPublication, getTaskPullRequest } from '../../services/tasks';
import {
  TaskStatus,
  isPublicationEligible,
  type TaskDetailResponse,
  type WorkspaceMetadata,
  type TaskPullRequest,
  type VerificationResult,
} from '../../types/task';
import type { ApiError } from '../../types/api';
import { LoadingSpinner } from '../shared/LoadingSpinner';
import { Badge } from '../ui/Badge';
import { Button } from '../ui/Button';
import { cn } from '../../lib/utils';
import { SafeExternalLink } from '../shared/SafeExternalLink';

export interface PublicationPanelProps {
  task: TaskDetailResponse;
  workspace?: WorkspaceMetadata | null;
  verification?: VerificationResult | null;
  baseBranch?: string;
  className?: string;
  onPublished?: (pr: TaskPullRequest) => void;
}

function formatDate(dateStr: string): string {
  try {
    return new Date(dateStr).toLocaleString(undefined, {
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  } catch {
    return dateStr;
  }
}

export function PublicationPanel({
  task,
  workspace,
  baseBranch: explicitBaseBranch,
  className,
  onPublished,
}: PublicationPanelProps) {
  const queryClient = useQueryClient();
  const { data: prData } = useTaskPullRequest(task.task_id, { repositoryId: task.repository_id, enabled: task.status === 'DRAFT_PR_CREATED' });

  const {
    data: verification,
    isLoading: isVerificationLoading,
    isError: isVerificationError,
  } = useTaskVerification(task.task_id);

  const {
    data: staleCheck,
    isLoading: isStaleCheckLoading,
    isError: isStaleCheckError,
  } = useCheckStaleRevision(task.task_id);

  const {
    data: repository,
    isLoading: isRepoLoading,
  } = useRepository(task.repository_id);

  const publishMutation = usePublishDraftPR(task.task_id);

  const [authorizedChecked, setAuthorizedChecked] = useState(false);
  const [publishError, setPublishError] = useState<ApiError | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [publishedPR, setPublishedPR] = useState<TaskPullRequest | null>(null);

  const activePR = prData || publishedPR;

  // Canonical base branch resolution (no hardcoded 'main' assumption)
  const canonicalBaseBranch =
    explicitBaseBranch ||
    activePR?.base_branch ||
    (task as any).base_branch ||
    repository?.default_branch ||
    null;

  const baseBranch = canonicalBaseBranch;
  const targetRepo = repository?.full_name || repository?.name || null;
  const sourceBranch = workspace?.branch_name || null;
  const verifiedSha = verification?.verified_revision || null;
  const verifiedBaseRevision = verification?.base_revision || null;

  // Stale revision evaluation: canonical backend stale check + workspace base drift check.
  // When backend provides verification.base_revision, compare base-to-base (because verified_revision
  // is the committed branch HEAD SHA, which intentionally differs from workspace.base_revision).
  const isStale = Boolean(
    staleCheck?.is_stale ||
    (workspace?.base_revision &&
      (verifiedBaseRevision
        ? verifiedBaseRevision !== workspace.base_revision
        : verifiedSha && verifiedSha !== workspace.base_revision))
  );

  const isMetadataAvailable = Boolean(targetRepo && sourceBranch && baseBranch && verifiedSha);

  const rawEligible = isPublicationEligible({
    status: task.status,
    verification,
    isStale,
    isLoadingVerification: isVerificationLoading,
    hasVerificationError: isVerificationError,
    isStaleCheckLoading,
    hasStaleCheckError: isStaleCheckError,
    hasBranchMetadata: Boolean(sourceBranch && targetRepo),
    baseBranch,
  });

  const canRetryAfterPublishError = Boolean(
    publishError &&
    task.status === TaskStatus.PUBLISHING &&
    verification &&
    verification.status === 'PASS' &&
    (!verification.blocking_findings || verification.blocking_findings.length === 0) &&
    Boolean(verifiedSha) &&
    !isStale &&
    !isStaleCheckLoading &&
    !isStaleCheckError &&
    !isVerificationLoading &&
    !isVerificationError &&
    isMetadataAvailable
  );

  const eligible = rawEligible || canRetryAfterPublishError;

  const isPublishing =
    publishMutation.isPending ||
    isSubmitting ||
    (task.status === TaskStatus.PUBLISHING && !publishError);

  const isAlreadyPublished =
    task.status === TaskStatus.DRAFT_PR_CREATED ||
    Boolean(activePR);

  async function handlePublish() {
    if (!eligible || !authorizedChecked || isPublishing || !baseBranch || !sourceBranch) {
      return;
    }
    setPublishError(null);
    setIsSubmitting(true);
    try {
      if (task.status !== TaskStatus.PUBLISHING && verifiedSha) {
        await authorizeTaskPublication(task.task_id, {
          head_sha: verifiedSha,
          notes: 'User authorized Draft PR publication',
        });
      }
      const res = await publishMutation.mutateAsync({
        publication_authorized: true,
        title: `[AI Task] ${task.title}`,
        base_branch: baseBranch,
        target_repository: targetRepo || undefined,
      });
      if (res && res.pr_url) {
        const pr: TaskPullRequest = {
          task_id: task.task_id,
          pr_number: res.pr_number,
          pr_url: res.pr_url,
          title: `[AI Task] ${task.title}`,
          head_branch: res.head_branch || sourceBranch,
          base_branch: res.base_branch || baseBranch,
          is_draft: true,
          created_at: res.created_at || new Date().toISOString(),
          summary: res.summary,
        };
        queryClient.setQueryData(taskKeys.pullRequest(task.task_id), pr);
        setPublishedPR(pr);
        if (onPublished) {
          onPublished(pr);
        }
      } else {
        // Successful response without res.pr_url: treat as uncertain outcome and reconcile
        try {
          const existingPR = await getTaskPullRequest(task.task_id, task.repository_id);
          if (existingPR && existingPR.pr_url) {
            queryClient.setQueryData(taskKeys.pullRequest(task.task_id), existingPR);
            setPublishedPR(existingPR);
            queryClient.invalidateQueries({ queryKey: taskKeys.detail(task.task_id) });
            if (onPublished) {
              onPublished(existingPR);
            }
            return;
          }
        } catch {
          // Reconciliation failed
        }
        setPublishError({
          status_code: 500,
          error: 'Uncertain Publication Outcome',
          message: 'Publication request completed without returning a Pull Request URL, and reconciliation could not locate an existing Pull Request.',
        } as unknown as ApiError);
      }
    } catch (err) {
      // Uncertain network outcome: reconcile existing PR before prompting retry
      try {
        const existingPR = await getTaskPullRequest(task.task_id, task.repository_id);
        if (existingPR && existingPR.pr_url) {
          queryClient.setQueryData(taskKeys.pullRequest(task.task_id), existingPR);
          setPublishedPR(existingPR);
          queryClient.invalidateQueries({ queryKey: taskKeys.detail(task.task_id) });
          if (onPublished) {
            onPublished(existingPR);
          }
          return;
        }
      } catch {
        // Reconciliation failed, proceed to surface error
      }
      setPublishError(err as ApiError);
    } finally {
      setIsSubmitting(false);
    }
  }

  // When task is in READY_FOR_PUBLICATION, wait until initial verification data resolves
  const isInitialLoading =
    !isAlreadyPublished &&
    task.status === TaskStatus.READY_FOR_PUBLICATION &&
    isVerificationLoading &&
    !verification;

  if (isInitialLoading) {
    return (
      <div
        data-testid="publication-panel-loading"
        className={cn(
          'rounded-lg border border-border bg-card p-6 shadow-xs flex items-center justify-center min-h-[140px]',
          className
        )}
      >
        <LoadingSpinner size="md" label="Loading publication eligibility and verification state..." />
      </div>
    );
  }

  return (
    <div
      data-testid="publication-panel"
      className={cn(
        'ci-card-surface p-5 sm:p-6 space-y-6',
        className
      )}
    >
      {/* ------------------------------------------------------------------ */}
      {/* 1. Header with ADR-010 Compliance Notice                           */}
      {/* ------------------------------------------------------------------ */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 border-b border-border/80 pb-4">
        <div className="space-y-1">
          <div className="flex items-center gap-2.5 flex-wrap">
            <h3 className="text-base font-semibold text-foreground flex items-center gap-2">
              <GitPullRequestDraft className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
              Publication Authorization & GitHub Draft PR
            </h3>

            <Badge tone="signal">ADR-010 COMPLIANT</Badge>
          </div>

          <p className="text-xs text-muted-foreground leading-relaxed max-w-[65ch]">
            Human approval of the implementation plan authorized local code changes. Pushing to GitHub and opening a pull request requires explicit publication authorization.
          </p>
        </div>

        {isAlreadyPublished && (
          <Badge
            data-testid="published-badge"
            tone="success"
            className="shrink-0 self-start sm:self-auto"
          >
            <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
            DRAFT PR PUBLISHED
          </Badge>
        )}
      </div>

      {/* ------------------------------------------------------------------ */}
      {/* 2. Published Draft PR Result View                                  */}
      {/* ------------------------------------------------------------------ */}
      {isAlreadyPublished && activePR ? (
        <div
          data-testid="draft-pr-card"
          className="rounded-lg border border-emerald-500/30 border-l-[3px] border-l-emerald-600 bg-emerald-500/[0.04] p-5 space-y-4"
        >
          <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
            <div className="space-y-1 min-w-0">
              <div className="flex items-center gap-2 flex-wrap">
                <span className="font-mono text-xs bg-muted text-foreground px-2 py-0.5 rounded border border-border tabular-nums">
                  #{activePR.pr_number || 'Draft'}
                </span>
                <Badge tone="success">Draft Pull Request</Badge>
              </div>
              <h4 className="text-base font-semibold text-foreground break-words">{activePR.title}</h4>
              {activePR.created_at && (
                <p className="text-xs text-muted-foreground flex items-center gap-1 tabular-nums">
                  <Clock className="h-3 w-3 text-muted-foreground/70" aria-hidden="true" />
                  <span>Created {formatDate(activePR.created_at)}</span>
                </p>
              )}
            </div>

            <SafeExternalLink
              href={activePR.pr_url}
              target="_blank"
              rel="noopener noreferrer"
              data-testid="open-pr-link"
              className="inline-flex items-center gap-1.5 px-4 py-2 text-xs font-semibold rounded-md bg-cta text-cta-foreground hover:brightness-95 transition-[filter,transform] shrink-0 self-start sm:self-auto focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring min-h-[38px]"
            >
              <span>View PR on GitHub</span>
              <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
            </SafeExternalLink>
          </div>

          {/* Git Branch Details */}
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 pt-2 text-xs">
            <div className="p-3 rounded-md bg-background/70 border border-border space-y-1 min-w-0">
              <span className="text-[11px] text-muted-foreground flex items-center gap-1">
                <FolderGit2 className="h-3 w-3 shrink-0" aria-hidden="true" /> Target Repository
              </span>
              <p className="font-mono font-medium text-foreground break-all">{targetRepo}</p>
            </div>

            <div className="p-3 rounded-md bg-background/70 border border-border space-y-1 min-w-0">
              <span className="text-[11px] text-muted-foreground flex items-center gap-1">
                <GitBranch className="h-3 w-3 shrink-0" aria-hidden="true" /> Head Branch
              </span>
              <p className="font-mono font-medium text-foreground break-all">{activePR.head_branch || sourceBranch}</p>
            </div>

            <div className="p-3 rounded-md bg-background/70 border border-border space-y-1 min-w-0">
              <span className="text-[11px] text-muted-foreground flex items-center gap-1">
                <GitBranch className="h-3 w-3 shrink-0" aria-hidden="true" /> Base Branch
              </span>
              <p className="font-mono font-medium text-foreground break-all">{activePR.base_branch || baseBranch}</p>
            </div>
          </div>

          {/* ADR-010 Safety Guarantee Notice */}
          <div className="rounded-md p-3 bg-muted/40 border border-border text-[11px] text-muted-foreground space-y-1">
            <span className="font-semibold text-foreground flex items-center gap-1.5">
              <Lock className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
              ADR-010 Safety Guarantee
            </span>
            <p className="leading-relaxed">
              This pull request is unconditionally opened in Draft state (<code className="font-mono">draft: true</code>). Automated merging and production deployment are strictly prohibited by system policy.
            </p>
          </div>

          {activePR.summary && (
            <div className="p-3 rounded-md bg-background/60 border border-border text-xs space-y-1">
              <span className="text-[11px] font-mono font-semibold uppercase text-muted-foreground tracking-[0.06em]">
                Generated PR Summary
              </span>
              <p className="text-foreground/90 whitespace-pre-wrap leading-relaxed">
                {activePR.summary}
              </p>
            </div>
          )}
        </div>
      ) : isPublishing ? (
        <div
          data-testid="publishing-state"
          className="rounded-lg border border-border border-l-[3px] border-l-signal bg-muted/20 p-8 text-center space-y-3"
        >
          <LoadingSpinner size="md" label="Publishing to GitHub..." />
          <h4 className="text-sm font-semibold text-foreground">Publication in Progress</h4>
          <p className="text-xs text-muted-foreground max-w-md mx-auto">
            Verifying commit signatures, pushing task branch <code className="font-mono text-foreground">{sourceBranch}</code> to remote origin, and creating the GitHub Draft Pull Request...
          </p>
        </div>
      ) : (
        /* ---------------------------------------------------------------- */
        /* 3. Publication Authorization Gate Controls                       */
        /* ---------------------------------------------------------------- */
        <div className="space-y-5">
          {/* Target Git Metadata Table */}
          <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-4 gap-3 text-xs">
            <div className="p-3 rounded-md border border-border bg-muted/20 space-y-1">
              <span className="text-[11px] text-muted-foreground flex items-center gap-1">
                <FolderGit2 className="h-3 w-3" aria-hidden="true" /> Target Repo
              </span>
              <div className="font-mono font-medium text-foreground truncate" data-testid="target-repo-display">
                {isRepoLoading ? (
                  <span className="text-muted-foreground italic font-sans flex items-center gap-1">
                    <LoadingSpinner size="sm" label="Loading repository metadata..." /> Loading...
                  </span>
                ) : targetRepo ? (
                  targetRepo
                ) : (
                  <span className="text-rose-700 dark:text-rose-400 italic font-sans">Unavailable</span>
                )}
              </div>
            </div>

            <div className="p-3 rounded-md border border-border bg-muted/20 space-y-1">
              <span className="text-[11px] text-muted-foreground flex items-center gap-1">
                <GitBranch className="h-3 w-3" aria-hidden="true" /> Source Branch
              </span>
              <p className="font-mono font-medium text-foreground truncate">
                {sourceBranch || <span className="text-rose-700 dark:text-rose-400 italic font-sans">Unavailable</span>}
              </p>
            </div>

            <div className="p-3 rounded-md border border-border bg-muted/20 space-y-1">
              <span className="text-[11px] text-muted-foreground flex items-center gap-1">
                <GitBranch className="h-3 w-3" aria-hidden="true" /> Base Branch
              </span>
              <p className="font-mono font-medium text-foreground truncate">
                {baseBranch || <span className="text-rose-700 dark:text-rose-400 italic font-sans">Unavailable</span>}
              </p>
            </div>

            <div className="p-3 rounded-md border border-border bg-muted/20 space-y-1">
              <span className="text-[11px] text-muted-foreground flex items-center gap-1">
                <GitCommit className="h-3 w-3" aria-hidden="true" /> Verified Revision
              </span>
              <p className="font-mono font-medium text-foreground truncate tabular-nums">
                {verifiedSha ? verifiedSha.slice(0, 10) : <span className="text-rose-700 dark:text-rose-400 italic font-sans">Unavailable</span>}
              </p>
            </div>
          </div>

          {/* Missing Metadata Alert */}
          {!isMetadataAvailable && (
            <div
              data-testid="missing-metadata-alert"
              className="rounded-md border border-amber-500/35 border-l-[3px] border-l-amber-500 bg-amber-500/[0.06] p-3.5 text-xs text-amber-900 dark:text-amber-200 flex items-center gap-2.5"
            >
              <AlertTriangle className="h-4 w-4 text-amber-700 dark:text-amber-400 shrink-0" aria-hidden="true" />
              <span>
                Publication is blocked: Required repository, branch, or verified revision metadata is unavailable.
              </span>
            </div>
          )}

          {/* Stale Revision Alert */}
          {isStale && (
            <div
              data-testid="stale-revision-alert"
              className="rounded-md border border-amber-500/35 border-l-[3px] border-l-amber-500 bg-amber-500/[0.06] p-3.5 text-xs text-amber-900 dark:text-amber-200 flex items-center gap-2.5"
            >
              <AlertTriangle className="h-4 w-4 text-amber-700 dark:text-amber-400 shrink-0" aria-hidden="true" />
              <span>
                {`Publication is blocked: Workspace revision has drifted from the verified revision. ${staleCheck?.message || 'Re-run verification above before publishing.'}`}
              </span>
            </div>
          )}

          {/* Stale Check Error Alert */}
          {isStaleCheckError && (
            <div
              data-testid="stale-check-error-alert"
              className="rounded-md border border-rose-500/35 border-l-[3px] border-l-rose-600 bg-rose-500/[0.06] p-3.5 text-xs text-rose-900 dark:text-rose-200 flex items-center gap-2.5"
            >
              <AlertTriangle className="h-4 w-4 text-rose-700 dark:text-rose-400 shrink-0" aria-hidden="true" />
              <span>
                Publication is blocked: Remote revision stale-check API failed. Server state cannot be verified.
              </span>
            </div>
          )}

          {/* Verification Error Alert */}
          {isVerificationError && (
            <div
              data-testid="verification-error-alert"
              className="rounded-md border border-rose-500/35 border-l-[3px] border-l-rose-600 bg-rose-500/[0.06] p-3.5 text-xs text-rose-900 dark:text-rose-200 flex items-center gap-2.5"
            >
              <ShieldAlert className="h-4 w-4 text-rose-700 dark:text-rose-400 shrink-0" aria-hidden="true" />
              <span>
                Publication is blocked: Verification outcome check failed or is unavailable.
              </span>
            </div>
          )}

          {/* Blocking Findings Alert */}
          {verification?.blocking_findings && verification.blocking_findings.length > 0 && (
            <div
              data-testid="blocking-findings-alert"
              className="rounded-md border border-rose-500/35 border-l-[3px] border-l-rose-600 bg-rose-500/[0.06] p-3.5 text-xs text-rose-900 dark:text-rose-200 flex items-center gap-2.5"
            >
              <ShieldAlert className="h-4 w-4 text-rose-700 dark:text-rose-400 shrink-0" aria-hidden="true" />
              <span>
                Publication is blocked: {verification.blocking_findings.length} blocking finding(s) exist in the verification report. Resolve them before publishing.
              </span>
            </div>
          )}

          {/* Publication Error Banner */}
          {publishError && (
            <div
              role="alert"
              data-testid="publication-error-alert"
              className="rounded-md border border-rose-500/35 border-l-[3px] border-l-rose-600 bg-rose-500/[0.06] p-3.5 text-xs text-rose-900 dark:text-rose-200 flex flex-wrap items-center justify-between gap-2"
            >
              <div className="flex items-center gap-2 min-w-0">
                <AlertTriangle className="h-4 w-4 text-rose-700 dark:text-rose-400 shrink-0" aria-hidden="true" />
                <span className="break-words">
                  {publishError.message || 'Failed to publish task branch to GitHub.'}
                </span>
              </div>
              <button
                type="button"
                onClick={() => setPublishError(null)}
                className="text-xs text-rose-700 hover:text-rose-950 dark:text-rose-400 dark:hover:text-rose-200 underline shrink-0 cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
              >
                Dismiss
              </button>
            </div>
          )}

          {/* Publication Authorization Form */}
          <div className="p-4 rounded-md border border-border bg-muted/20 space-y-4">
            <div className="flex items-start gap-3">
              <input
                type="checkbox"
                id="authorize-publication-checkbox"
                data-testid="authorize-publication-checkbox"
                checked={authorizedChecked}
                onChange={(e) => setAuthorizedChecked(e.target.checked)}
                disabled={!eligible || isPublishing || !isMetadataAvailable}
                className="mt-1 h-4 w-4 rounded border-border accent-cta text-signal focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
              />
              <label
                htmlFor="authorize-publication-checkbox"
                className={cn(
                  'text-xs leading-relaxed select-none',
                  eligible && isMetadataAvailable ? 'text-foreground cursor-pointer' : 'text-muted-foreground opacity-60 cursor-not-allowed'
                )}
              >
                <span className="font-semibold">Explicit Human Publication Authorization</span>
                <p className="text-muted-foreground text-[11px] mt-0.5">
                  I have inspected the verified diff, test execution telemetry, and security checks. I explicitly authorize pushing branch{' '}
                  <code className="font-mono text-foreground font-semibold break-all">{sourceBranch || 'Not allocated'}</code> to GitHub and opening a Draft Pull Request. Server authorization enforcement is independently validated before publication.
                </p>
              </label>
            </div>

            <div className="flex items-center justify-between pt-3 border-t border-border/60 flex-wrap gap-3">
              <div className="text-[11px] text-muted-foreground">
                {!eligible ? (
                  <span className="text-rose-700 dark:text-rose-400 flex items-center gap-1 font-medium">
                    <ShieldAlert className="h-3 w-3 shrink-0" aria-hidden="true" /> Verification must pass before publication is unlocked.
                  </span>
                ) : !authorizedChecked ? (
                  <span>Check authorization above to unlock the publication trigger.</span>
                ) : (
                  <span className="text-emerald-700 dark:text-emerald-400 flex items-center gap-1 font-medium">
                    <CheckCircle2 className="h-3 w-3 shrink-0" aria-hidden="true" /> Publication authorization ready.
                  </span>
                )}
              </div>

              <Button
                type="button"
                variant={eligible && authorizedChecked && !isPublishing && isMetadataAvailable ? 'cta' : 'secondary'}
                data-testid="authorize-publish-button"
                disabled={!eligible || !authorizedChecked || isPublishing || !isMetadataAvailable}
                onClick={handlePublish}
              >
                {isPublishing ? (
                  <>
                    <LoadingSpinner size="sm" label="Publishing..." />
                    <span>Publishing to GitHub...</span>
                  </>
                ) : (
                  <>
                    <UploadCloud className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>Authorize & Publish Draft PR</span>
                  </>
                )}
              </Button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
