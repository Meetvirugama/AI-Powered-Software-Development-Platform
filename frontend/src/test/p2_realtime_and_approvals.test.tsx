import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { describe, it, expect, vi } from 'vitest';
import { server } from '../mocks/server';
import { RealtimeClient } from '../realtime/index';
import { TASK_STATUS_UPDATED, TASK_STEP_UPDATED } from '../realtime/events';
import { RepositoryTaskWorkspaceTab } from '../components/taskStudio/TaskPhasePanels';
import { ToolApprovalModal } from '../components/tasks/ToolApprovalModal';

describe('P2.1 Multiplexed RealtimeClient & TaskPhasePanels step status', () => {
  it('RealtimeClient.subscribe multiplexes events cleanly across independent subscribers', () => {
    const client = new RealtimeClient();
    const seenA: unknown[] = [];
    const seenB: unknown[] = [];

    const unsubA = client.subscribe({
      [TASK_STATUS_UPDATED]: (payload) => seenA.push(payload),
    });
    const unsubB = client.subscribe({
      [TASK_STATUS_UPDATED]: (payload) => seenB.push(payload),
      [TASK_STEP_UPDATED]: (payload) => seenB.push(payload),
    });

    (client as any).dispatchMessage(
      {
        lastEventId: '100-0',
        data: JSON.stringify({
          type: TASK_STATUS_UPDATED,
          data: { task_id: 't-1', status: 'EXECUTING' },
        }),
      } as MessageEvent,
      TASK_STATUS_UPDATED
    );

    expect(seenA).toEqual([{ task_id: 't-1', status: 'EXECUTING' }]);
    expect(seenB).toEqual([{ task_id: 't-1', status: 'EXECUTING' }]);

    unsubA();
    (client as any).dispatchMessage(
      {
        lastEventId: '101-0',
        data: JSON.stringify({
          type: TASK_STEP_UPDATED,
          data: { task_id: 't-1', step_name: 'step-2', step_status: 'RUNNING' },
        }),
      } as MessageEvent,
      TASK_STEP_UPDATED
    );

    expect(seenA).toHaveLength(1);
    expect(seenB).toHaveLength(2);
    unsubB();
    client.disconnect();
  });

  it('RepositoryTaskWorkspaceTab derives step statuses from workflowStatus instead of hardcoding index 0', () => {
    render(
      <RepositoryTaskWorkspaceTab
        hasWorkspace={true}
        workspaceMeta={{
          status: 'IN_USE',
          branch_name: 'agent/task-1',
          workspace_path: '/tmp/ws',
        }}
        latestPlan={{
          steps: [
            { step_id: 's1', description: 'First step', step_order: 1, target_files: [], verification_checks: [] },
            { step_id: 's2', description: 'Second step', step_order: 2, target_files: [], verification_checks: [] },
            { step_id: 's3', description: 'Third step', step_order: 3, target_files: [], verification_checks: [] },
          ],
        }}
        actionBusy={null}
        handlePauseTask={vi.fn()}
        handleResumeTask={vi.fn()}
        handleCommitChanges={vi.fn()}
        handleExecuteTask={vi.fn()}
        taskStatus="EXECUTING"
        workflowStatus={{
          status: 'RUNNING',
          completed_steps: ['s1'],
          current_step: 's2',
        }}
      />
    );

    const row1 = screen.getByText(/Step 1: First step/i).closest('div')?.parentElement;
    const row2 = screen.getByText(/Step 2: Second step/i).closest('div')?.parentElement;
    const row3 = screen.getByText(/Step 3: Third step/i).closest('div')?.parentElement;
    expect(row1?.textContent).toContain('COMPLETED');
    expect(row2?.textContent).toContain('IN_PROGRESS');
    expect(row3?.textContent).toContain('PENDING');
  });

  it('ToolApprovalModal renders pending tool request and dispatches approve & reject decisions', async () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const resolved: string[] = [];
    let approveCalled = false;
    let rejectCalled = false;

    server.use(
      http.post('*/api/v1/tasks/:taskId/tool-approvals/:approvalId/approve', async ({ params }) => {
        approveCalled = true;
        return HttpResponse.json({
          approval_id: String(params.approvalId),
          task_id: String(params.taskId),
          tool_name: 'execute_command',
          decision: 'APPROVED',
          status: 'approved',
          created_at: '2026-01-01T00:00:00Z',
        });
      }),
      http.post('*/api/v1/tasks/:taskId/tool-approvals/:approvalId/reject', async ({ params }) => {
        rejectCalled = true;
        return HttpResponse.json({
          approval_id: String(params.approvalId),
          task_id: String(params.taskId),
          tool_name: 'delete_file',
          decision: 'REJECTED',
          status: 'rejected',
          created_at: '2026-01-01T00:00:00Z',
        });
      })
    );

    const { rerender } = render(
      <QueryClientProvider client={qc}>
        <ToolApprovalModal
          taskId="task-apr-1"
          approvals={[
            {
              approval_id: 'apr-1',
              task_id: 'task-apr-1',
              tool_name: 'execute_command',
              risk_tier: 'high',
              arguments_preview: { command: 'pytest', arguments: ['-k', 'auth'] },
            },
          ]}
          onResolved={(id) => resolved.push(id)}
        />
      </QueryClientProvider>
    );

    expect(screen.getByText('execute_command')).toBeInTheDocument();
    expect(screen.getByText(/^high$/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Approve Tool/i }));
    await waitFor(() => expect(approveCalled).toBe(true));
    expect(resolved).toEqual(['apr-1']);

    rerender(
      <QueryClientProvider client={qc}>
        <ToolApprovalModal
          taskId="task-apr-1"
          approvals={[
            {
              approval_id: 'apr-2',
              task_id: 'task-apr-1',
              tool_name: 'delete_file',
              risk_tier: 'critical',
              arguments_preview: { path: 'app/secret.py' },
            },
          ]}
          onResolved={(id) => resolved.push(id)}
        />
      </QueryClientProvider>
    );

    fireEvent.click(screen.getByRole('button', { name: /Deny/i }));
    await waitFor(() => expect(rejectCalled).toBe(true));
    expect(resolved).toEqual(['apr-1', 'apr-2']);
  });

  it('useRealtimeTasks handles TASK_STATUS_UPDATED standalone without AppLayout', async () => {
    const { renderHook } = await import('@testing-library/react');
    const { useRealtimeTasks } = await import('../hooks/useRealtimeTasks');
    const { realtimeClient } = await import('../realtime/index');
    const { taskKeys } = await import('../hooks/useTasks');

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(qc, 'invalidateQueries');
    server.use(http.get('*/api/v1/tasks/:taskId/approvals', () => HttpResponse.json([])));

    const { unmount } = renderHook(() => useRealtimeTasks('task-standalone-1'), {
      wrapper: ({ children }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>,
    });

    (realtimeClient as any).dispatchMessage(
      {
        lastEventId: '200-0',
        data: JSON.stringify({
          type: TASK_STATUS_UPDATED,
          data: { task_id: 'task-standalone-1', status: 'EXECUTING' },
        }),
      } as MessageEvent,
      TASK_STATUS_UPDATED
    );

    expect(invalidateSpy).toHaveBeenCalledWith(
      expect.objectContaining({ queryKey: taskKeys.detail('task-standalone-1') })
    );
    unmount();
  });
});
