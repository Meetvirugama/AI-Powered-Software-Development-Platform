import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { InvestigationProgress, InvestigationLauncher } from '../components/investigation/InvestigationProgress';
import { RealtimeClient } from '../realtime';
import type { InvestigationStatusResponse } from '../types/investigation';

describe('Phase 3 Background Investigations Frontend', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('renders stages, completeness, and wires cancel/resume actions', () => {
    const onCancel = vi.fn();
    const onResume = vi.fn();

    const runningInv: InvestigationStatusResponse = {
      investigation_id: 'inv-1',
      analysis_run_id: 'run-1',
      repository_id: 'repo-1',
      mode: 'hybrid',
      status: 'RUNNING',
      current_stage: 'static',
      iteration: 0,
      completeness: 0.45,
      head_revision: 'abcdef1234',
      budget: { tokens_used: 1200, token_budget: 20000 },
      stages: [
        { stage: 'recon', iteration: 0, status: 'SUCCEEDED', duration_ms: 42 },
        { stage: 'static', iteration: 0, status: 'RUNNING' },
      ],
      counts: {},
    };

    const { rerender } = render(
      <InvestigationProgress
        investigation={runningInv}
        sseStatus="CONNECTED"
        onCancel={onCancel}
        onResume={onResume}
      />
    );

    expect(screen.getByText('RUNNING')).toBeInTheDocument();
    expect(screen.getByText('45% complete', { exact: false })).toBeInTheDocument();
    expect(screen.getByText('recon')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /cancel/i }));
    expect(onCancel).toHaveBeenCalledTimes(1);

    rerender(
      <InvestigationProgress
        investigation={{ ...runningInv, status: 'FAILED', error_message: 'Stage timed out' }}
        sseStatus="DISCONNECTED"
        onCancel={onCancel}
        onResume={onResume}
      />
    );

    expect(screen.getByText('Stage timed out')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /resume/i }));
    expect(onResume).toHaveBeenCalledTimes(1);
  });

  it('renders InvestigationLauncher with mode and scope controls', () => {
    const qc = new QueryClient();
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <InvestigationLauncher repositoryId="repo-1" selectedFilePath="src/app.py" />
        </MemoryRouter>
      </QueryClientProvider>
    );

    expect(screen.getByLabelText('Investigation mode')).toBeInTheDocument();
    expect(screen.getByLabelText('Investigation scope')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /investigate/i })).toBeEnabled();
  });

  it('RealtimeClient supports custom endpointPath with last_event_id and direct stage payload', () => {
    const openedUrls: string[] = [];
    const listeners: Record<string, (e: Event) => void> = {};

    class MockEventSource {
      onopen: (() => void) | null = null;
      onmessage: ((e: MessageEvent) => void) | null = null;
      onerror: ((e: Event) => void) | null = null;
      close = vi.fn();
      constructor(url: string) {
        openedUrls.push(url);
      }
      addEventListener(name: string, cb: (e: Event) => void) {
        listeners[name] = cb;
      }
    }
    vi.stubGlobal('EventSource', MockEventSource);

    const stageHandler = vi.fn();
    const client = new RealtimeClient();
    client.connect(
      { stage: stageHandler },
      undefined,
      { lastEventId: '1700-0', endpointPath: '/bug-investigations/inv-9/events' }
    );

    expect(openedUrls[0]).toContain('/api/v1/bug-investigations/inv-9/events');
    expect(openedUrls[0]).toContain('last_event_id=1700-0');

    listeners.stage(
      new MessageEvent('stage', {
        data: JSON.stringify({ stage: 'recon', status: 'SUCCEEDED' }),
        lastEventId: '1700-1',
      })
    );
    expect(stageHandler).toHaveBeenCalledWith({ stage: 'recon', status: 'SUCCEEDED' });
    client.disconnect();
  });
});
