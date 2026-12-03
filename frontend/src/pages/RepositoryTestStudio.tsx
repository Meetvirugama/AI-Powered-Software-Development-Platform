import { useState, useMemo, useCallback } from 'react';
import { useParams } from 'react-router-dom';
import {
  FlaskConical,
  RefreshCw,
  Terminal,
} from 'lucide-react';
import { useRepositoryFiles } from '../hooks/useRepositories';
import { useGenerateTests } from '../hooks/useAnalysis';
import { useStudioFile } from '../hooks/useStudioFile';
import { findMatchingRepositoryFile } from '../lib/sourceReference';
import { CodeViewer } from '../components/explorer/CodeViewer';
import { TestGenerationView } from '../components/explorer/TestGenerationView';
import { AnalysisHistoryDrawer } from '../components/explorer/AnalysisHistoryDrawer';
import { StudioLayout } from '../components/studios/StudioLayout';
import { ErrorMessage } from '../components/shared/ErrorMessage';
import { Button } from '../components/ui/Button';
import { Badge } from '../components/ui/Badge';
import { checkProposedTestPath } from '../lib/testPath';
import type {
  SourceReference,
  TestGenerationResponse,
  SupportedTestFramework,
} from '../types/analysis';

export function RepositoryTestStudio() {
  const { id } = useParams<{ id: string }>();

  const repoId = id ?? '';
  const { data: filesData, isLoading: filesLoading, isError: filesError } = useRepositoryFiles(repoId, 1, 500);
  const files = useMemo(() => filesData?.items ?? [], [filesData]);

  const [historyOpen, setHistoryOpen] = useState(false);
  const [activeSourceReference, setActiveSourceReference] = useState<SourceReference | null>(null);
  const [testResult, setTestResult] = useState<TestGenerationResponse | null>(null);
  const [frameworkOverride, setFrameworkOverride] = useState<SupportedTestFramework | null>(null);
  const [generationMode, setGenerationMode] = useState<'targeted' | 'full_repository' | 'change_based'>('targeted');
  const [changedFiles, setChangedFiles] = useState<string[]>([]);
  const [activeMobileTab, setActiveMobileTab] = useState<'source' | 'results'>('source');

  const {
    selectedFile,
    activeTarget,
    showFilePicker,
    setShowFilePicker,
    handleSelectFile,
    handleTargetChange,
  } = useStudioFile(files, () => {
    setActiveSourceReference(null);
    setTestResult(null);
  });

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
    [files, selectedFile?.path, handleSelectFile, handleTargetChange]
  );

  // Test generation mutation
  const testMutation = useGenerateTests(repoId, {
    onSuccess: (data) => {
      setTestResult(data);
      setActiveMobileTab('results');
    },
    onError: () => {
      setActiveMobileTab('results');
    },
  });

  const testableFiles = useMemo(() => {
    const codeExts = ['.py', '.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs'];
    return files.filter((f) => codeExts.some((ext) => f.path.toLowerCase().endsWith(ext)));
  }, [files]);

  const effectiveChangedFiles = useMemo(() => {
    if (changedFiles.length > 0) return changedFiles;
    return selectedFile ? [selectedFile.path] : [];
  }, [changedFiles, selectedFile]);

  const canGenerate = useMemo(() => {
    if (testMutation.isPending) return false;
    if (generationMode === 'full_repository') return files.length > 0;
    if (generationMode === 'change_based') return effectiveChangedFiles.length > 0;
    return Boolean(selectedFile);
  }, [testMutation.isPending, generationMode, files.length, effectiveChangedFiles.length, selectedFile]);

  const handleToggleChangedFile = useCallback((filePath: string) => {
    setChangedFiles((prev) =>
      prev.includes(filePath) ? prev.filter((p) => p !== filePath) : [...prev, filePath]
    );
  }, []);

  const handleRunGenerate = useCallback(() => {
    if (!canGenerate) return;
    setActiveMobileTab('results');

    const effectiveTarget =
      selectedFile
        ? activeTarget
        : {
            type: 'file' as const,
            path: (testableFiles[0] ?? files[0])?.path ?? '',
          };

    testMutation.mutate({
      target: effectiveTarget,
      framework: frameworkOverride ?? undefined,
      generation_mode: generationMode,
      changed_files: generationMode === 'change_based' ? effectiveChangedFiles : undefined,
    });
  }, [canGenerate, selectedFile, activeTarget, testableFiles, files, frameworkOverride, generationMode, effectiveChangedFiles, testMutation]);

  // Compute proposed test path status
  const proposedPathStatus = useMemo(() => {
    if (!testResult?.result?.proposed_test_path) return 'UNKNOWN';
    return checkProposedTestPath(
      testResult.result.proposed_test_path,
      files,
      filesLoading,
      filesError,
      files.length === filesData?.total
    );
  }, [testResult, files, filesLoading, filesError, filesData?.total]);

  return (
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
      historyTitle="View test generation history"
      extraControls={
        <div className="flex items-center gap-2">
          <div className="inline-flex items-center rounded-md border border-border bg-muted/40 p-0.5 text-xs">
            <button
              type="button"
              onClick={() => setGenerationMode('targeted')}
              className={`px-2 py-1 rounded-sm transition-colors cursor-pointer ${
                generationMode === 'targeted'
                  ? 'bg-background text-foreground font-semibold'
                  : 'text-muted-foreground hover:text-foreground'
              }`}
            >
              Targeted
            </button>
            <button
              type="button"
              onClick={() => setGenerationMode('full_repository')}
              className={`px-2 py-1 rounded-sm transition-colors cursor-pointer ${
                generationMode === 'full_repository'
                  ? 'bg-background text-foreground font-semibold'
                  : 'text-muted-foreground hover:text-foreground'
              }`}
            >
              Full Repo
            </button>
            <button
              type="button"
              onClick={() => setGenerationMode('change_based')}
              className={`px-2 py-1 rounded-sm transition-colors cursor-pointer ${
                generationMode === 'change_based'
                  ? 'bg-background text-foreground font-semibold'
                  : 'text-muted-foreground hover:text-foreground'
              }`}
            >
              Changes
            </button>
          </div>
          {testResult?.result?.quality_report?.quality_score !== undefined && (
            <Badge tone="success" className="hidden sm:inline-flex tabular-nums">
              Score: {testResult.result.quality_report.quality_score}/100
            </Badge>
          )}
          {(testResult?.result?.detected_framework || testResult?.result?.framework) && (
            <Badge tone="neutral" className="hidden sm:inline-flex">
              <Terminal className="h-3 w-3" aria-hidden="true" />
              <span>{testResult.result.detected_framework ?? testResult.result.framework}</span>
            </Badge>
          )}
        </div>
      }
      actionButton={
        <Button
          type="button"
          variant="cta"
          size="sm"
          onClick={handleRunGenerate}
          disabled={!canGenerate}
        >
          {testMutation.isPending ? (
            <>
              <RefreshCw className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
              <span>Generating...</span>
            </>
          ) : (
            <>
              <FlaskConical className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Generate Tests</span>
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
              label: 'Generate tests',
              onClick: handleRunGenerate,
              isPending: testMutation.isPending,
            }}
            isAnalyzing={testMutation.isPending}
          />
        ) : (
          <div className="flex-1 flex items-center justify-center p-8 text-center text-muted-foreground text-xs">
            Select a file to inspect its source code.
          </div>
        )
      }
      resultsPanel={
        <div className="flex-1 min-w-0 h-full flex flex-col min-h-0 overflow-y-auto bg-card/30 p-4 lg:p-6">
          {testMutation.isPending ? (
            <div className="flex-1 flex flex-col items-center justify-center p-8 text-center space-y-3">
              <div className="h-11 w-11 rounded-lg bg-signal-secondary/70 dark:bg-muted border border-signal/30 flex items-center justify-center text-signal dark:text-signal-secondary">
                <FlaskConical className="h-5 w-5 animate-spin" aria-hidden="true" />
              </div>
              <h3 className="text-sm font-semibold text-foreground" aria-live="polite">
                {testMutation.stageMessage || 'Generating framework-aware test suite...'}
              </h3>
              <p className="text-xs text-muted-foreground max-w-sm leading-relaxed">
                Synthesizing happy path, boundary condition, and exception test cases with syntax validation.
              </p>
            </div>
          ) : testMutation.isError ? (
            <div className="p-4">
              <ErrorMessage error={testMutation.error} />
            </div>
          ) : testResult?.result ? (
            <div className="space-y-4">
              <TestGenerationView
                result={testResult.result}
                proposedPathStatus={proposedPathStatus}
                activeSourceReference={activeSourceReference}
                onSelectSourceReference={handleSelectSourceReference}
                onSelectFramework={setFrameworkOverride}
                selectedFrameworkOverride={frameworkOverride}
              />
            </div>
          ) : (
            <div className="flex-1 flex flex-col items-center justify-center p-8 text-center max-w-md mx-auto space-y-4">
              <div className="h-11 w-11 rounded-lg bg-muted border border-border flex items-center justify-center text-foreground">
                <FlaskConical className="h-5 w-5" aria-hidden="true" />
              </div>
              <div>
                <h3 className="text-base font-semibold text-foreground tracking-tight">Test Generation Studio</h3>
                <p className="text-xs text-muted-foreground mt-1.5 leading-relaxed">
                  Generate unit and integration test suites adhering to project conventions (pytest, unittest, vitest, or jest) with automated syntax validation.
                </p>
              </div>

              {generationMode === 'change_based' && testableFiles.length > 0 && (
                <div className="w-full rounded-lg border border-border bg-background/70 p-3 text-left space-y-2">
                  <div className="text-[11px] font-semibold text-foreground">
                    Changed Files Scope ({effectiveChangedFiles.length} selected)
                  </div>
                  <div className="max-h-32 overflow-y-auto space-y-1">
                    {testableFiles.slice(0, 12).map((f) => {
                      const checked = effectiveChangedFiles.includes(f.path);
                      return (
                        <label
                          key={f.id}
                          className="flex items-center gap-2 text-[11px] font-mono text-muted-foreground hover:text-foreground cursor-pointer"
                        >
                          <input
                            type="checkbox"
                            checked={checked}
                            onChange={() => handleToggleChangedFile(f.path)}
                            className="rounded border-border h-3 w-3"
                          />
                          <span className="truncate">{f.path}</span>
                        </label>
                      );
                    })}
                  </div>
                </div>
              )}

              <div className="w-full pt-2">
                <Button
                  type="button"
                  variant="cta"
                  onClick={handleRunGenerate}
                  disabled={!canGenerate}
                  className="w-full"
                >
                  <FlaskConical className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>
                    {generationMode === 'full_repository'
                      ? 'Generate Tests for Full Repository'
                      : generationMode === 'change_based'
                      ? `Generate Tests for Changes (${effectiveChangedFiles.length} file${effectiveChangedFiles.length === 1 ? '' : 's'})`
                      : `Generate Tests for Current File (${selectedFile?.path.split('/').pop() ?? 'None'})`}
                  </span>
                </Button>
              </div>
            </div>
          )}
        </div>
      }
      historyDrawer={
        <AnalysisHistoryDrawer
          isOpen={historyOpen}
          onClose={() => setHistoryOpen(false)}
          repositoryId={repoId}
          initialFeature="tests"
          currentFilePath={selectedFile?.path}
          onReopenTests={(tests, target) => {
            const runFile = target?.path ? findMatchingRepositoryFile(files, target.path) : null;
            if (runFile && runFile.path !== selectedFile?.path) {
              handleSelectFile(runFile, { preserveResults: true });
            }
            setTestResult(tests);
            if (target) handleTargetChange(target);
            setActiveMobileTab('results');
            setHistoryOpen(false);
          }}
        />
      }
    />
  );
}

export default RepositoryTestStudio;
