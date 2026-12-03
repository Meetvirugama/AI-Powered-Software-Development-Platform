/**
 * CreateIssueModal — Week 3 Day 1 (F31) Modal for creating a GitHub Issue & Task
 * directly from an approved Bug Detection finding (`BugScannerView`) or AI Code Review finding (`CodeReviewView`).
 *
 * Owner: Dhramraj — Week 3 Day 1 Deliverable (Docs/daily_tasks.md & Docs/week3.md §6 F31)
 */

import { useState, useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  AlertCircle,
  CheckCircle2,
  ExternalLink,
  GitPullRequestDraft,
  Loader2,
  PlusCircle,
  TextSearch,
  Tag,
  X,
} from 'lucide-react';
import { createGitHubIssue } from '../../services/tasks';
import type { IssueImportResponse } from '../../types/task';
import type { SourceReference } from '../../types/analysis';
import { SafeExternalLink } from '../shared/SafeExternalLink';
import { useShake } from '../../hooks/useShake';
import { cn } from '../../lib/utils';
import { Button } from '../ui/Button';

export interface FindingForIssue {
  id: string;
  title: string;
  description: string;
  severity: string;
  category: string;
  evidence?: string | null;
  suggested_fix?: string | null;
  rule_id?: string | null;
  source_reference?: SourceReference | null;
}

export interface CreateIssueModalProps {
  isOpen: boolean;
  onClose: () => void;
  repositoryId: string;
  finding: FindingForIssue | null;
  sourceType?: 'BUG_FINDING' | 'REVIEW_FINDING';
  onCreated?: (result: IssueImportResponse) => void;
}

function buildDefaultIssueBody(finding: FindingForIssue): string {
  const filePath = finding.source_reference?.file_path ?? 'unknown';
  const startLine = finding.source_reference?.start_line;
  const endLine = finding.source_reference?.end_line;
  const lineRange =
    typeof startLine === 'number'
      ? ` (Lines ${startLine}–${endLine ?? startLine})`
      : '';

  const lines: string[] = [
    '## Automated Developer Intelligence Finding',
    `- **Finding ID:** \`${finding.id}\``,
    `- **Severity:** \`${finding.severity}\``,
    `- **Category:** \`${finding.category}\``,
    `- **Location:** \`${filePath}\`${lineRange}`,
  ];
  if (finding.rule_id) {
    lines.push(`- **Rule ID:** \`${finding.rule_id}\``);
  }
  lines.push('', '### Description', finding.description);

  if (finding.evidence) {
    lines.push('', '### Supporting Evidence', '```', finding.evidence, '```');
  }
  if (finding.suggested_fix) {
    lines.push('', '### Suggested Remediation', '```', finding.suggested_fix, '```');
  }
  return lines.join('\n');
}

export function CreateIssueModal({
  isOpen,
  onClose,
  repositoryId,
  finding,
  onCreated,
}: CreateIssueModalProps) {
  if (!isOpen || !finding) return null;

  return (
    <CreateIssueModalBody
      key={finding.id}
      isOpen={isOpen}
      onClose={onClose}
      repositoryId={repositoryId}
      finding={finding}
      onCreated={onCreated}
    />
  );
}

function CreateIssueModalBody({
  isOpen,
  onClose,
  repositoryId,
  finding,
  onCreated,
}: CreateIssueModalProps & { finding: NonNullable<CreateIssueModalProps['finding']> }) {
  const navigate = useNavigate();

  const defaultTitle = `[${finding.severity}] ${finding.title}`;
  const defaultBody = buildDefaultIssueBody(finding);
  const defaultLabels = [
    'ai-finding',
    finding.category.toLowerCase().includes('security') ? 'security' : 'bug',
    `severity:${finding.severity.toLowerCase()}`,
  ].join(', ');

  const [title, setTitle] = useState(defaultTitle);
  const [body, setBody] = useState(defaultBody);
  const [labelsInput, setLabelsInput] = useState(defaultLabels);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [createdResult, setCreatedResult] = useState<IssueImportResponse | null>(null);
  const { shakeClassName, triggerShake } = useShake();

  useEffect(() => {
    if (!isOpen) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        onClose();
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [isOpen, onClose]);

  // Older backends omit the flag; treat missing as published.
  const publishedToGitHub = createdResult?.issue?.published_to_github !== false;

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!finding || isSubmitting) return;

    const cleanTitle = title.trim() || defaultTitle;
    if (cleanTitle.length < 3) {
      setErrorMessage('Issue title must be at least 3 characters.');
      triggerShake();
      return;
    }

    const parsedLabels = labelsInput
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);

    setIsSubmitting(true);
    setErrorMessage(null);

    try {
      const uuidRegex = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
      const validFindingUuid = uuidRegex.test(finding.id) ? finding.id : undefined;

      const res = await createGitHubIssue(repositoryId, {
        finding_id: validFindingUuid,
        title: cleanTitle,
        body: body.trim() || defaultBody,
        labels: parsedLabels,
        create_task: true,
      });
      setCreatedResult(res);
      onCreated?.(res);
    } catch (err: any) {
      setErrorMessage(
        err?.message || 'Failed to create GitHub issue from finding.'
      );
      triggerShake();
    } finally {
      setIsSubmitting(false);
    }
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Create GitHub Issue from Finding"
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-background/80 backdrop-blur-xs animate-in fade-in duration-150"
      onClick={onClose}
    >
      <div
        className="ci-stage-enter w-full max-w-2xl rounded-lg border border-border bg-card shadow-lg overflow-hidden flex flex-col max-h-[85dvh]"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="px-5 py-3.5 border-b border-border flex items-center justify-between bg-muted/20">
          <div className="flex items-center gap-2">
            <div className="h-7 w-7 rounded-md bg-muted border border-border flex items-center justify-center text-foreground">
              <PlusCircle className="h-4 w-4" aria-hidden="true" />
            </div>
            <div>
              <h3 className="text-sm font-semibold text-foreground">
                Create GitHub Issue & Development Task
              </h3>
              <p className="text-[11px] text-muted-foreground font-mono">
                Source Finding: {finding.source_reference?.file_path ?? 'Repository Finding'}
              </p>
            </div>
          </div>

          <button
            type="button"
            onClick={onClose}
            className="text-muted-foreground hover:text-foreground p-1 rounded-md"
            aria-label="Close modal"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Body */}
        {createdResult ? (
          <div className="p-6 space-y-4">
            <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 p-4 flex items-start gap-3">
              <CheckCircle2 className="h-5 w-5 text-emerald-700 dark:text-emerald-400 shrink-0 mt-0.5" />
              <div className="space-y-1 text-xs">
                <h4 className="font-semibold text-emerald-800 dark:text-emerald-300 text-sm">
                  {publishedToGitHub
                    ? `GitHub Issue #${createdResult.issue?.issue_number} & Task Created`
                    : 'Task Created (saved locally)'}
                </h4>
                <p className="text-muted-foreground">
                  {publishedToGitHub
                    ? 'The finding has been published as an issue and normalized into task'
                    : 'GitHub could not be reached, so no GitHub issue was published. The finding was saved as task'}{' '}
                  <span className="font-mono text-foreground">
                    {createdResult.task_id.slice(0, 8)}
                  </span>{' '}
                  ({createdResult.status}).
                </p>
              </div>
            </div>

            <div className="flex items-center justify-between gap-3 pt-2">
              {publishedToGitHub && createdResult.issue?.html_url && (
                <SafeExternalLink
                  href={createdResult.issue.html_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1.5 text-xs font-mono text-primary hover:underline"
                >
                  <span>View Issue #{createdResult.issue.issue_number} on GitHub</span>
                  <ExternalLink className="h-3.5 w-3.5" />
                </SafeExternalLink>
              )}

              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={onClose}
                  className="px-3 py-1.5 rounded-lg border border-border bg-background text-xs font-medium text-foreground hover:bg-accent"
                >
                  Done
                </button>
                <Button
                  type="button"
                  variant="cta"
                  size="sm"
                  onClick={() => {
                    onClose();
                    navigate(
                      `/app/repositories/${repositoryId}/tasks?taskId=${createdResult.task_id}`
                    );
                  }}
                >
                  <GitPullRequestDraft className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Open in Task Planner Studio</span>
                </Button>
              </div>
            </div>
          </div>
        ) : (
          <form onSubmit={handleSubmit} className="p-5 space-y-4 overflow-y-auto">
            {errorMessage && (
              <div
                className={cn(
                  'rounded-md border border-destructive/40 border-l-[3px] border-l-destructive bg-destructive/10 p-3 text-xs text-destructive flex items-start gap-2',
                  shakeClassName
                )}
              >
                <AlertCircle className="h-4 w-4 shrink-0 mt-0.5" aria-hidden="true" />
                <span>{errorMessage}</span>
              </div>
            )}

            <div className="space-y-1.5">
              <label htmlFor="create-issue-title" className="text-xs font-semibold text-foreground block">
                Issue Title
              </label>
              <input
                id="create-issue-title"
                type="text"
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                required
                className={cn(
                  'w-full px-3 py-2 text-base sm:text-xs rounded-md border bg-background text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-ring font-mono',
                  errorMessage ? cn('border-destructive', shakeClassName) : 'border-border'
                )}
              />
            </div>

            <div className="space-y-1.5">
              <label htmlFor="create-issue-labels" className="text-xs font-semibold text-foreground flex items-center gap-1.5">
                <Tag className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
                <span>Labels (comma-separated)</span>
              </label>
              <input
                id="create-issue-labels"
                type="text"
                value={labelsInput}
                onChange={(e) => setLabelsInput(e.target.value)}
                className="w-full px-3 py-1.5 text-base sm:text-xs rounded-md border border-border bg-background text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-ring font-mono"
              />
            </div>

            <div className="space-y-1.5">
              <label htmlFor="create-issue-description" className="text-xs font-semibold text-foreground block">
                Issue Description & Evidence (Markdown)
              </label>
              <textarea
                id="create-issue-description"
                rows={9}
                value={body}
                onChange={(e) => setBody(e.target.value)}
                className="w-full px-3 py-2 text-base sm:text-xs rounded-md border border-border bg-background text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-ring font-mono leading-relaxed"
              />
            </div>

            <div className="flex items-center justify-end gap-2 pt-3 border-t border-border/80">
              <Button
                type="button"
                variant="secondary"
                size="sm"
                onClick={onClose}
              >
                Cancel
              </Button>
              <Button
                type="submit"
                variant="cta"
                size="sm"
                disabled={isSubmitting}
              >
                {isSubmitting ? (
                  <>
                    <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                    <span>Creating Issue & Task…</span>
                  </>
                ) : (
                  <>
                    <TextSearch className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>Create Issue & Task</span>
                  </>
                )}
              </Button>
            </div>
          </form>
        )}
      </div>
    </div>
  );
}
