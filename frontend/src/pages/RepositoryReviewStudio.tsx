import { useState, useMemo, useCallback } from 'react';
import { useParams } from 'react-router-dom';
import {
  FileCheck,
  RefreshCw,
  ShieldCheck,
  PlusCircle,
} from 'lucide-react';
import { useRepositoryFiles } from '../hooks/useRepositories';
import { useReviewCode } from '../hooks/useAnalysis';
import { useStudioFile } from '../hooks/useStudioFile';
import { findMatchingRepositoryFile } from '../lib/sourceReference';
import { CodeViewer } from '../components/explorer/CodeViewer';
import { CodeReviewView } from '../components/explorer/CodeReviewView';
import { AnalysisHistoryDrawer } from '../components/explorer/AnalysisHistoryDrawer';
import { CreateIssueModal, type FindingForIssue } from '../components/explorer/CreateIssueModal';
import { StudioLayout } from '../components/studios/StudioLayout';
import { ErrorMessage } from '../components/shared/ErrorMessage';
import { Button } from '../components/ui/Button';
import { Badge } from '../components/ui/Badge';
import type { SourceReference, ReviewReportResponse } from '../types/analysis';

export function RepositoryReviewStudio() {
  const { id } = useParams<{ id: string }>();

  const repoId = id ?? '';
  const { data: filesData, isLoading: filesLoading } = useRepositoryFiles(repoId, 1, 500);
  const files = useMemo(() => filesData?.items ?? [], [filesData]);

  const [historyOpen, setHistoryOpen] = useState(false);
  const [activeSourceReference, setActiveSourceReference] = useState<SourceReference | null>(null);
  const [reviewResult, setReviewResult] = useState<ReviewReportResponse | null>(null);
  const [activeMobileTab, setActiveMobileTab] = useState<'source' | 'results'>('source');
  const [issueFinding, setIssueFinding] = useState<FindingForIssue | null>(null);

  const clearResults = useCallback(() => {
    setActiveSourceReference(null);
    setReviewResult(null);
  }, []);

  const {
    selectedFile,
    activeTarget,
    showFilePicker,
    setShowFilePicker,
    handleSelectFile,
    handleTargetChange,
  } = useStudioFile(files, clearResults);

  // Review mutation
  const reviewMutation = useReviewCode(repoId, {
    onSuccess: (data) => {
      setReviewResult(data);
      setActiveMobileTab('results');
    },
    onError: () => {
      setActiveMobileTab('results');
    },
  });

  const handleRunReview = useCallback(() => {
    if (!selectedFile || reviewMutation.isPending) return;
    setActiveMobileTab('results');

    reviewMutation.mutate({ target: { type: 'file', path: selectedFile.path } });
  }, [selectedFile, reviewMutation]);

  const handleSelectSourceReference = useCallback(
    (source: SourceReference) => {
      setActiveSourceReference(source);
      setActiveMobileTab('source');
      if (source.file_path) {
        const targetFile = findMatchingRepositoryFile(files, source.file_path);
        if (targetFile) {
          if (targetFile.path !== selectedFile?.path) {
            handleSelectFile(targetFile, { preserveResults: true });
          }
          handleTargetChange({
            type: 'range',
            path: targetFile.path,
            start_line: source.start_line ?? undefined,
            end_line: source.end_line ?? undefined,
          });
        }
      }
    },
    [files, selectedFile, handleSelectFile, handleTargetChange]
  );

  return (
    <>
      <StudioLayout
        files={files}
        filesLoading={filesLoading}
        selectedFile={selectedFile}
        onSelectFile={handleSelectFile}
        showFilePicker={showFilePicker}
        onToggleFilePicker={setShowFilePicker}
        activeTarget={activeTarget}
        activeMobileTab={activeMobileTab}
        onMobileTabChange={setActiveMobileTab}
        onOpenHistory={() => setHistoryOpen(true)}
        historyTitle="View review history"
        extraControls={
          reviewResult?.report ? (
            <div className="flex items-center gap-2">
              <Badge tone="success" className="hidden sm:inline-flex tabular-nums">
                <ShieldCheck className="h-3 w-3" aria-hidden="true" />
                <span>Risk: {reviewResult.report.risk_level}</span>
                <span aria-hidden="true">·</span>
                <span>{reviewResult.report.total_findings} findings</span>
              </Badge>
              {reviewResult.report.findings && reviewResult.report.findings.length > 0 && (
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  onClick={() => setIssueFinding(reviewResult.report.findings[0])}
                  title="Create GitHub Issue & Task from top finding"
                >
                  <PlusCircle className="h-3.5 w-3.5" aria-hidden="true" />
                  <span className="hidden sm:inline">Create Issue</span>
                </Button>
              )}
            </div>
          ) : undefined
        }
        actionButton={
          <Button
            type="button"
            variant="cta"
            size="sm"
            onClick={handleRunReview}
            disabled={!selectedFile || reviewMutation.isPending}
          >
            {reviewMutation.isPending ? (
              <>
                <RefreshCw className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                <span>Reviewing...</span>
              </>
            ) : (
              <>
                <FileCheck className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Review entire file</span>
              </>
            )}
          </Button>
        }
        sourcePanel={
          selectedFile ? (
            <CodeViewer
              key={selectedFile.id}
              repositoryId={repoId}
              file={selectedFile}
              activeTarget={activeTarget}
              onTargetChange={handleTargetChange}
              highlightedSource={activeSourceReference}
              onClearHighlightedSource={() => setActiveSourceReference(null)}
              action={{
                label: 'Review entire file',
                onClick: handleRunReview,
                isPending: reviewMutation.isPending,
              }}
              isAnalyzing={reviewMutation.isPending}
            />
          ) : (
            <div className="flex-1 flex items-center justify-center p-8 text-center text-muted-foreground text-xs">
              Select a file to inspect its source code.
            </div>
          )
        }
        resultsPanel={
          <div className="flex-1 min-w-0 h-full flex flex-col min-h-0 overflow-y-auto bg-card/30 p-4 lg:p-6">
            {reviewMutation.isPending ? (
              <div className="flex-1 flex flex-col items-center justify-center p-8 text-center space-y-3">
                <div className="h-11 w-11 rounded-lg bg-signal-secondary/70 dark:bg-muted border border-signal/30 flex items-center justify-center text-signal dark:text-signal-secondary">
                  <FileCheck className="h-5 w-5 animate-spin" aria-hidden="true" />
                </div>
                <h3 className="text-sm font-semibold text-foreground" aria-live="polite">
                  {reviewMutation.stageMessage || 'Analyzing code quality & patterns...'}
                </h3>
                <p className="text-xs text-muted-foreground max-w-sm leading-relaxed">
                  Synthesizing AST syntax metrics, complexity factors, and architectural patterns.
                </p>
              </div>
            ) : reviewMutation.isError ? (
              <div className="flex-1 flex flex-col items-center justify-center p-8 text-center">
                <ErrorMessage
                  message={reviewMutation.error instanceof Error ? reviewMutation.error.message : 'Code review failed.'}
                />
                <Button
                  type="button"
                  variant="cta"
                  size="sm"
                  onClick={handleRunReview}
                  className="mt-4"
                >
                  Retry Review
                </Button>
              </div>
            ) : reviewResult ? (
              <div className="max-w-4xl w-full mx-auto space-y-4">
                <CodeReviewView
                  result={reviewResult}
                  activeSourceReference={activeSourceReference}
                  onSelectSourceReference={handleSelectSourceReference}
                  repositoryId={repoId}
                />
              </div>
            ) : (
              <div className="flex-1 flex flex-col items-center justify-center p-8 text-center text-muted-foreground space-y-3">
                <FileCheck className="h-10 w-10 opacity-30 text-primary" />
                <h3 className="text-sm font-semibold text-foreground">Ready for Review</h3>
                <p className="text-xs max-w-sm">
                  Select a target file and trigger an intelligent architectural code review.
                </p>
              </div>
            )}
          </div>
        }
        historyDrawer={
          <AnalysisHistoryDrawer
            isOpen={historyOpen}
            onClose={() => setHistoryOpen(false)}
            repositoryId={repoId}
            initialFeature="review"
            currentFilePath={selectedFile?.path}
            onReopenReview={(review, target) => {
              const runPath = target?.path || (typeof review?.target?.path === 'string' ? review.target.path : undefined);
              const runFile = runPath ? findMatchingRepositoryFile(files, runPath) : null;
              if (runFile && runFile.path !== selectedFile?.path) {
                handleSelectFile(runFile, { preserveResults: true });
              }
              setReviewResult(review);
              if (target) handleTargetChange(target);
              setActiveMobileTab('results');
              setHistoryOpen(false);
            }}
          />
        }
      />

      {/* Week 3 Day 1 (F31): Create GitHub Issue & Task Modal */}
      <CreateIssueModal
        isOpen={Boolean(issueFinding)}
        onClose={() => setIssueFinding(null)}
        repositoryId={repoId}
        finding={issueFinding}
        sourceType="REVIEW_FINDING"
      />
    </>
  );
}

export default RepositoryReviewStudio;
