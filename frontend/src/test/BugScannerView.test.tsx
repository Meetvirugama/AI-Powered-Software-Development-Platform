import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { BugScannerView } from '../components/explorer/BugScannerView';
import type { BugDetectionResponse } from '../types/analysis';

function makeBaseResult(overrides: Partial<BugDetectionResponse> = {}): BugDetectionResponse {
  return {
    run_id: 'run-12345678-abcd',
    repository_id: 'repo-1',
    status: 'COMPLETED',
    target: { type: 'file', path: 'src/app.py' },
    findings: [],
    total_findings: 0,
    static_findings_count: 0,
    ai_findings_count: 0,
    missing_context: [],
    created_at: '2026-12-01T00:00:00Z',
    ...overrides,
  };
}

describe('BugScannerView — Clean Scan Gating & Insufficient Context (SYNC-014)', () => {
  it('renders Analysis Incomplete instead of Clean Scan when status is INSUFFICIENT_CONTEXT', () => {
    const result = makeBaseResult({
      status: 'INSUFFICIENT_CONTEXT',
      source_analyzed: false,
      source_provenance: 'none',
      analyzers_run: [],
      missing_context: ['Source file could not be retrieved from indexed chunks or GitHub.'],
      error_message: 'File not found in index or fallback',
    });

    render(<BugScannerView result={result} />);

    expect(screen.queryByText(/Clean Scan/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Verified with static analyzers and AI reasoning/i)).not.toBeInTheDocument();
    expect(screen.getByText('Analysis Incomplete — Source Unavailable')).toBeInTheDocument();
    expect(
      screen.getByText('Source file could not be retrieved from indexed chunks or GitHub.'),
    ).toBeInTheDocument();
    expect(screen.getByText('File not found in index or fallback')).toBeInTheDocument();
    expect(screen.getByText(/Re-sync the repository/i)).toBeInTheDocument();

    const statusBadge = screen.getByText('INSUFFICIENT_CONTEXT');
    expect(statusBadge).not.toHaveClass('text-emerald-400');
    expect(statusBadge).toHaveClass('text-amber-400');
  });

  it('never renders Clean Scan when COMPLETED has source_analyzed=false', () => {
    const result = makeBaseResult({
      status: 'COMPLETED',
      source_analyzed: false,
      source_provenance: 'none',
      analyzers_run: [],
      missing_context: ['Target source unavailable'],
    });

    render(<BugScannerView result={result} />);

    expect(screen.queryByText(/Clean Scan/i)).not.toBeInTheDocument();
    expect(screen.getByText('Analysis Incomplete — Source Unavailable')).toBeInTheDocument();
    expect(screen.getByText('Target source unavailable')).toBeInTheDocument();

    const statusBadge = screen.getByText('COMPLETED');
    expect(statusBadge).not.toHaveClass('text-emerald-400');
  });

  it('never renders Clean Scan when COMPLETED has source_provenance="none" even if source_analyzed is omitted', () => {
    const result = makeBaseResult({
      status: 'COMPLETED',
      source_provenance: 'none',
      analyzers_run: [],
      missing_context: [],
    });

    render(<BugScannerView result={result} />);

    expect(screen.queryByText(/Clean Scan/i)).not.toBeInTheDocument();
    expect(screen.getByText('Analysis Incomplete — Source Unavailable')).toBeInTheDocument();
  });

  it('never renders Clean Scan when legacy missing_context contains "No indexed code chunks"', () => {
    const result = makeBaseResult({
      status: 'COMPLETED',
      missing_context: ['No indexed code chunks found for src/app.py'],
    });

    render(<BugScannerView result={result} />);

    expect(screen.queryByText(/Clean Scan/i)).not.toBeInTheDocument();
    expect(screen.getByText('Analysis Incomplete — Source Unavailable')).toBeInTheDocument();
    expect(screen.getByText('No indexed code chunks found for src/app.py')).toBeInTheDocument();

    const statusBadge = screen.getByText('COMPLETED');
    expect(statusBadge).not.toHaveClass('text-emerald-400');
  });

  it('renders Analysis Failed for FAILED and CANCELLED statuses without emerald badge', () => {
    const { rerender } = render(
      <BugScannerView
        result={makeBaseResult({
          status: 'FAILED',
          source_analyzed: false,
          error_message: 'LLM gateway timed out',
        })}
      />,
    );

    expect(screen.queryByText(/Clean Scan/i)).not.toBeInTheDocument();
    expect(screen.getByText('Analysis Failed')).toBeInTheDocument();
    expect(screen.getByText('LLM gateway timed out')).toBeInTheDocument();
    const failedBadge = screen.getByText('FAILED');
    expect(failedBadge).not.toHaveClass('text-emerald-400');
    expect(failedBadge).toHaveClass('text-rose-400');

    rerender(
      <BugScannerView
        result={makeBaseResult({
          status: 'CANCELLED',
          source_analyzed: false,
        })}
      />,
    );

    expect(screen.queryByText(/Clean Scan/i)).not.toBeInTheDocument();
    expect(screen.getByText('Analysis Failed')).toBeInTheDocument();
    const cancelledBadge = screen.getByText('CANCELLED');
    expect(cancelledBadge).not.toHaveClass('text-emerald-400');
    expect(cancelledBadge).toHaveClass('text-rose-400');
  });

  it('renders Clean Scan with dynamic analyzers_run badge and separate scanner_notes on genuine clean scan', () => {
    const result = makeBaseResult({
      status: 'COMPLETED',
      source_analyzed: true,
      source_provenance: 'github_fallback',
      analyzers_run: ['static_ast', 'taint'],
      scanner_notes: ['Semgrep CLI not installed; skipped optional Semgrep rules.'],
    });

    render(<BugScannerView result={result} />);

    expect(screen.getByText('Clean Scan: No Bugs Detected')).toBeInTheDocument();
    expect(screen.getByText('Verified with: AST Rules, Taint Analysis')).toBeInTheDocument();
    expect(
      screen.queryByText(/Verified with static analyzers and AI reasoning/i),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText('Semgrep CLI not installed; skipped optional Semgrep rules.'),
    ).toBeInTheDocument();
    expect(screen.getByText('GitHub Fallback')).toBeInTheDocument();

    const statusBadge = screen.getByText('COMPLETED');
    expect(statusBadge).toHaveClass('text-emerald-400');
  });

  it('does not claim static analyzers or AI reasoning ran when analyzers_run is empty', () => {
    const result = makeBaseResult({
      status: 'COMPLETED',
      source_analyzed: true,
      analyzers_run: [],
    });

    render(<BugScannerView result={result} />);

    expect(screen.getByText('Clean Scan: No Bugs Detected')).toBeInTheDocument();
    expect(screen.getByText('Scan completed (no analyzers reported)')).toBeInTheDocument();
    expect(
      screen.queryByText(/Verified with static analyzers and AI reasoning/i),
    ).not.toBeInTheDocument();
  });

  it('hides refuted findings by default and reveals them when toggled (Phase 0)', async () => {
    const { fireEvent } = await import('@testing-library/react');
    const result = makeBaseResult({
      status: 'COMPLETED',
      source_analyzed: true,
      findings: [],
      total_findings: 0,
      refuted: [
        {
          id: 'ref-1',
          category: 'null_safety',
          severity: 'MEDIUM',
          title: 'Guarded null dereference',
          description: 'Guarded by explicit None check',
          source_reference: { file_path: 'src/app.py', start_line: 10, end_line: 12 },
          evidence: 'user.id',
          source_type: 'AI',
          evidence_level: 'REFUTED',
          counterevidence: ['Defensive guard detected in scope: `if user is None: return`'],
        },
      ],
    });

    render(<BugScannerView result={result} />);

    expect(screen.getByText(/Refuted Findings \(1\)/i)).toBeInTheDocument();
    expect(screen.queryByText('Guarded null dereference')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Show Refuted/i }));
    expect(screen.getByText('Guarded null dereference')).toBeInTheDocument();
    expect(screen.getByText('REFUTED')).toBeInTheDocument();
  });

  it('displays completeness percentage and per-analyzer status pills when AI degrades (Phase 1)', () => {
    const result = makeBaseResult({
      status: 'COMPLETED',
      source_analyzed: true,
      completeness: 0.75,
      analyzer_statuses: [
        { analyzer: 'BuiltinRules', status: 'SUCCEEDED', files_scanned: 1, duration_ms: 4 },
        { analyzer: 'ASTBugAnalyzer', status: 'SUCCEEDED', files_scanned: 1, duration_ms: 9 },
        { analyzer: 'Semgrep', status: 'SKIPPED', reason: 'Semgrep CLI not installed', files_scanned: 0, duration_ms: 0 },
        { analyzer: 'AIReasoning', status: 'FAILED', reason: 'rate_limited', files_scanned: 1, duration_ms: 120 },
      ],
    });

    render(<BugScannerView result={result} />);

    expect(screen.getByText('75% Complete')).toBeInTheDocument();
    expect(screen.getByText('Builtin Rules')).toBeInTheDocument();
    expect(screen.getByText('AI Reasoning')).toBeInTheDocument();
    expect(screen.getByText('· FAILED')).toBeInTheDocument();
  });
});
