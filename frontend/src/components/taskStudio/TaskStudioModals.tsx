import type { FormEvent } from 'react';
import { Bot, Loader2, ShieldCheck, X } from 'lucide-react';
import type { PromptToPlanResponse } from '../../services/tasks';
import { useShake } from '../../hooks/useShake';
import { cn } from '../../lib/utils';
import { Button } from '../ui/Button';

const STUDIO_STARTER_PROMPTS = [
  { label: 'Refine theme & styling', text: 'Update page background colors and refine light/dark mode styling' },
  { label: 'Fix validation bug', text: 'Fix negative amount validation in checkout and add unit test coverage' },
  { label: 'Add rate limiting', text: 'Add token bucket rate limiting middleware for public endpoints' },
  { label: 'Generate unit tests', text: 'Generate comprehensive unit tests for core validation services' },
];

export interface NewTaskModalProps {
  open: boolean;
  prompt: string;
  onPromptChange: (value: string) => void;
  onClose: () => void;
  onSubmit: (e: FormEvent) => void;
  actionBusy: string | null;
  promptReview: PromptToPlanResponse | null;
}

export function NewTaskModal({
  open,
  prompt,
  onPromptChange,
  onClose,
  onSubmit,
  actionBusy,
  promptReview,
}: NewTaskModalProps) {
  const { shakeClassName, triggerShake } = useShake();
  if (!open) return null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="new-task-modal-title"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-background/80 backdrop-blur-sm"
    >
      <div className="ci-stage-enter w-full max-w-lg rounded-lg border border-border bg-card p-6 space-y-4">
        <div className="flex items-center justify-between gap-2 border-b border-border/80 pb-3">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="h-8 w-8 rounded-md bg-muted border border-border flex items-center justify-center text-foreground shrink-0">
              <Bot className="h-4 w-4" aria-hidden="true" />
            </div>
            <div className="min-w-0">
              <h3 id="new-task-modal-title" className="text-sm font-semibold text-foreground">
                Launch Autonomous Task
              </h3>
              <p className="text-[11px] text-muted-foreground">
                Describe the target behavior. You review the implementation plan before any code changes apply.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close new task modal"
            className="p-1.5 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted cursor-pointer shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        <form
          onSubmit={(e) => {
            if (prompt.trim().length < 3) {
              triggerShake();
            }
            onSubmit(e);
          }}
          onInvalid={() => triggerShake()}
          className="space-y-4"
        >
          <div>
            <label htmlFor="new-task-prompt" className="text-xs font-semibold text-foreground block mb-1.5">
              What do you want the AI to build or fix?
            </label>
            <textarea
              id="new-task-prompt"
              rows={4}
              minLength={3}
              maxLength={10000}
              required
              autoFocus
              value={prompt}
              onChange={(e) => onPromptChange(e.target.value)}
              placeholder="e.g. Fix negative amount validation in checkout and add regression test coverage..."
              className={cn(
                'w-full px-3.5 py-2.5 text-base sm:text-xs rounded-md border bg-background text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring leading-relaxed font-normal',
                shakeClassName ? cn('border-destructive', shakeClassName) : 'border-border'
              )}
            />
          </div>

          {promptReview?.ambiguity_detected && (
            <ul aria-label="Clarification questions" className="list-disc pl-4 text-xs text-amber-700 dark:text-amber-300 space-y-1">
              {promptReview.clarifications.map((question) => (
                <li key={question}>{question}</li>
              ))}
            </ul>
          )}

          {/* Starter Quick Tags */}
          <div className="space-y-1.5">
            <span className="text-[10px] font-mono text-muted-foreground uppercase font-semibold tracking-[0.06em]">
              Quick Starter Examples
            </span>
            <div className="flex items-center gap-1.5 flex-wrap">
              {STUDIO_STARTER_PROMPTS.map((starter) => (
                <button
                  key={starter.label}
                  type="button"
                  onClick={() => onPromptChange(starter.text)}
                  className="px-2.5 py-1 rounded-md bg-muted/40 hover:bg-accent hover:text-foreground text-[11px] text-muted-foreground border border-border transition-colors cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  {starter.label}
                </button>
              ))}
            </div>
          </div>

          <div className="pt-3 border-t border-border/80 flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
              <ShieldCheck className="h-3.5 w-3.5 text-emerald-700 dark:text-emerald-400 shrink-0" aria-hidden="true" />
              <span>Plan approval gate required before edits run</span>
            </div>

            <div className="flex items-center gap-2 ml-auto">
              <Button type="button" variant="secondary" size="sm" onClick={onClose}>
                Cancel
              </Button>
              <Button
                type="submit"
                variant="cta"
                size="sm"
                disabled={actionBusy !== null || !prompt.trim()}
              >
                {actionBusy === 'create' ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                ) : (
                  <span>Launch Agent</span>
                )}
              </Button>
            </div>
          </div>
        </form>
      </div>
    </div>
  );
}

export interface ImportIssueModalProps {
  open: boolean;
  issueNumber: string;
  onIssueNumberChange: (value: string) => void;
  onClose: () => void;
  onSubmit: (e: FormEvent) => void;
  actionBusy: string | null;
}

export function ImportIssueModal({
  open,
  issueNumber,
  onIssueNumberChange,
  onClose,
  onSubmit,
  actionBusy,
}: ImportIssueModalProps) {
  const { shakeClassName, triggerShake } = useShake();
  if (!open) return null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="import-issue-modal-title"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-background/80 backdrop-blur-sm"
    >
      <div className="ci-stage-enter w-full max-w-sm rounded-lg border border-border bg-card p-5 space-y-4">
        <div className="flex items-center justify-between gap-2 border-b border-border/80 pb-3">
          <h3 id="import-issue-modal-title" className="text-sm font-semibold text-foreground">
            Import GitHub Issue
          </h3>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close import issue modal"
            className="p-1.5 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        <form
          onSubmit={(e) => {
            if (!issueNumber.trim() || Number(issueNumber) < 1) {
              triggerShake();
            }
            onSubmit(e);
          }}
          onInvalid={() => triggerShake()}
          className="space-y-4"
        >
          <div>
            <label htmlFor="import-issue-number" className="text-xs font-semibold text-foreground block mb-1.5">
              GitHub Issue Number
            </label>
            <input
              id="import-issue-number"
              type="number"
              min={1}
              required
              autoFocus
              placeholder="e.g. 42"
              value={issueNumber}
              onChange={(e) => onIssueNumberChange(e.target.value)}
              className={cn(
                'w-full px-3 py-2 text-base sm:text-xs rounded-md border bg-background text-foreground font-mono tabular-nums focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                shakeClassName ? cn('border-destructive', shakeClassName) : 'border-border'
              )}
            />
          </div>

          <div className="flex items-center justify-end gap-2 pt-3 border-t border-border/80">
            <Button type="button" variant="secondary" size="sm" onClick={onClose}>
              Cancel
            </Button>
            <Button
              type="submit"
              variant="cta"
              size="sm"
              disabled={actionBusy !== null || !issueNumber.trim()}
            >
              {actionBusy === 'import' ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
              ) : (
                <span>Import &amp; Plan</span>
              )}
            </Button>
          </div>
        </form>
      </div>
    </div>
  );
}
