import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { CodeChangesPanel } from '../components/tasks/CodeChangesPanel';
import { ToolApprovalModal } from '../components/tasks/ToolApprovalModal';
import { RepositoryTaskPlanTab } from '../components/taskStudio/TaskPhasePanels';
import { useRealtimeTasks } from '../hooks/useRealtimeTasks';
import type { TaskDiffRanges } from '../types/task';

function createQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
}

describe('Phase 5 UI: Per-File Rollback', () => {
  beforeEach(() => {
    server.resetHandlers();
  });

  it('renders Revert File button and posts to /tasks/:id/workspace/revert-file', async () => {
    let revertedPayload: Record<string, unknown> | null = null;

    server.use(
      http.post('*/api/v1/tasks/:taskId/workspace/revert-file', async ({ request }) => {
        revertedPayload = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({
          task_id: 'task-p5-1',
          file_path: 'src/extra.py',
          reverted: true,
          verification_invalidated: true,
          status: 'RECOVERY_REQUIRED',
          message: 'Reverted src/extra.py and invalidated prior verification.',
        });
      })
    );

    const diffData: TaskDiffRanges = {
      task_id: 'task-p5-1',
      repository_id: 'repo-1',
      base_branch: 'main',
      head_branch: 'agent/task-p5-1',
      total_files_changed: 2,
      total_additions: 4,
      total_deletions: 1,
      files: [
        {
          file_path: 'src/main.py',
          status: 'modified',
          additions: 2,
          deletions: 1,
          patch: '+return 2',
        },
        {
          file_path: 'src/extra.py',
          status: 'modified',
          additions: 2,
          deletions: 0,
          patch: '+FLAG = True',
        },
      ],
    };

    const qc = createQueryClient();
    render(
      <QueryClientProvider client={qc}>
        <CodeChangesPanel taskId="task-p5-1" diffData={diffData} canRevert />
      </QueryClientProvider>
    );

    const revertBtn = screen.getByRole('button', { name: 'Revert src/extra.py' });
    fireEvent.click(revertBtn);

    await waitFor(() => {
      expect(revertedPayload).toEqual({ file_path: 'src/extra.py' });
    });

    expect(
      await screen.findByText(/Reverted src\/extra\.py.*invalidated/i)
    ).toBeInTheDocument();
  });
});

describe('Phase 5 UI: Unified Tool Approval, MCP Elicitation & Dynamic Boundaries', () => {
  beforeEach(() => {
    server.resetHandlers();
  });

  it('renders dynamic form fields for MCP form elicitation and submits /respond', async () => {
    let submitted: Record<string, unknown> | null = null;
    server.use(
      http.post(
        '*/api/v1/tasks/:taskId/mcp/elicitations/:elicitationId/respond',
        async ({ request }) => {
          submitted = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({
            id: 'elicit-1',
            task_id: 'task-elicit',
            decision: 'APPROVED',
            status: 'approved',
            approval_type: 'mcp_elicitation',
            created_at: new Date().toISOString(),
          });
        }
      )
    );

    const qc = createQueryClient();
    const resolved = vi.fn();
    render(
      <QueryClientProvider client={qc}>
        <ToolApprovalModal
          taskId="task-elicit"
          approvals={[
            {
              approval_id: 'elicit-1',
              task_id: 'task-elicit',
              tool_name: 'mcp:deploy_preview',
              approval_type: 'mcp_elicitation',
              session_id: 'sess-99',
              elicitation_type: 'form',
              reason: 'Select deployment target parameters',
              elicitation_payload: {
                message: 'Provide target environment',
                requestedSchema: {
                  type: 'object',
                  properties: {
                    environment: { type: 'string', description: 'Deployment environment' },
                    dryRun: { type: 'boolean', description: 'Run without side effects' },
                  },
                  required: ['environment'],
                },
              },
            },
          ]}
          onResolved={resolved}
        />
      </QueryClientProvider>
    );

    const envInput = screen.getByLabelText(/environment/i);
    fireEvent.change(envInput, { target: { value: 'staging' } });

    const submitBtn = screen.getByRole('button', { name: /submit response/i });
    fireEvent.click(submitBtn);

    await waitFor(() => {
      expect(submitted).toEqual({
        session_id: 'sess-99',
        action: 'accept',
        data: { environment: 'staging', dryRun: false },
      });
    });
    expect(resolved).toHaveBeenCalledWith('elicit-1');
  });

  it('supports backend schema + prompt keys on MCP form elicitation (BUG-03)', () => {
    const qc = createQueryClient();
    render(
      <QueryClientProvider client={qc}>
        <ToolApprovalModal
          taskId="task-elicit-backend"
          approvals={[
            {
              approval_id: 'elicit-backend-1',
              task_id: 'task-elicit-backend',
              tool_name: 'mcp-platform-core',
              approval_type: 'mcp_elicitation',
              session_id: 'sess-backend',
              elicitation_type: 'form',
              elicitation_payload: {
                prompt: 'Provide API deployment scope',
                schema: {
                  type: 'object',
                  properties: {
                    scope: { type: 'string', title: 'OAuth Scope' },
                  },
                  required: ['scope'],
                },
              },
            },
          ]}
        />
      </QueryClientProvider>
    );

    expect(screen.getByText('Provide API deployment scope')).toBeInTheDocument();
    expect(screen.getByLabelText(/oauth scope/i)).toBeInTheDocument();
  });

  it('renders URL origin confirmation for MCP url elicitation', async () => {
    let submitted: Record<string, unknown> | null = null;
    server.use(
      http.post(
        '*/api/v1/tasks/:taskId/mcp/elicitations/:elicitationId/respond',
        async ({ request }) => {
          submitted = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({
            id: 'elicit-url-1',
            task_id: 'task-elicit',
            decision: 'APPROVED',
            status: 'approved',
            approval_type: 'mcp_elicitation',
            created_at: new Date().toISOString(),
          });
        }
      )
    );

    const qc = createQueryClient();
    render(
      <QueryClientProvider client={qc}>
        <ToolApprovalModal
          taskId="task-elicit"
          approvals={[
            {
              approval_id: 'elicit-url-1',
              task_id: 'task-elicit',
              tool_name: 'mcp:oauth_connect',
              approval_type: 'mcp_elicitation',
              session_id: 'sess-url',
              elicitation_type: 'url',
              elicitation_payload: {
                url: 'https://auth.example.com/oauth/authorize',
                message: 'Confirm external origin authorization',
              },
            },
          ]}
        />
      </QueryClientProvider>
    );

    expect(screen.getByText(/https:\/\/auth\.example\.com\/oauth\/authorize/)).toBeInTheDocument();
    const confirmBtn = screen.getByRole('button', { name: /confirm url/i });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(submitted).toEqual({
        session_id: 'sess-url',
        action: 'accept',
        data: { confirmed: true, url: 'https://auth.example.com/oauth/authorize' },
      });
    });
  });

  it('hydrates pending tool & elicitation records in useRealtimeTasks and shows dynamic constraints', async () => {
    server.use(
      http.get('*/api/v1/tasks/:taskId/approvals', () =>
        HttpResponse.json([
          {
            id: 'apr-hydrated-1',
            task_id: 'task-hydrate',
            decision: 'PENDING',
            status: 'pending',
            approval_type: 'mcp_elicitation',
            tool_name: 'mcp:token_prompt',
            session_id: 'sess-hyd',
            elicitation_type: 'form',
            elicitation_payload: {
              requestedSchema: { type: 'object', properties: { region: { type: 'string' } } },
            },
            created_at: new Date().toISOString(),
          },
        ])
      )
    );

    function Harness() {
      const { pendingApprovals } = useRealtimeTasks('task-hydrate');
      return (
        <div>
          <span data-testid="hydrated-count">{pendingApprovals.length}</span>
          {pendingApprovals.map((a) => (
            <span key={a.approval_id} data-testid="hydrated-item">
              {a.tool_name}:{a.approval_type}
            </span>
          ))}
        </div>
      );
    }

    const qc = createQueryClient();
    render(
      <QueryClientProvider client={qc}>
        <Harness />
        <RepositoryTaskPlanTab
          taskDetail={{
            requirements: [],
            constraints: [{ forbidden_files: ['secrets/prod.key', 'alembic/versions/*'] }],
          }}
          latestPlan={null}
          showRevisionInput={false}
          setShowRevisionInput={vi.fn()}
          showRejectionInput={false}
          setShowRejectionInput={vi.fn()}
          revisionNotes=""
          setRevisionNotes={vi.fn()}
          rejectionReason=""
          setRejectionReason={vi.fn()}
          approvalComment=""
          approvalBlocked={false}
          setApprovalComment={vi.fn()}
          actionBusy={null}
          handleGenerateOrRevisePlan={vi.fn()}
          handleRejectPlan={vi.fn()}
          handleApprovePlan={vi.fn()}
        />
      </QueryClientProvider>
    );

    expect(await screen.findByText('mcp:token_prompt:mcp_elicitation')).toBeInTheDocument();
    expect(screen.getByText('secrets/prod.key')).toBeInTheDocument();
    expect(screen.getByText('alembic/versions/*')).toBeInTheDocument();
    expect(screen.queryByText('.github/workflows/deploy.yml')).not.toBeInTheDocument();
  });
});

describe('Phase 5 MSW Handler Sync: Duplicate Intake, Inconclusive Verify, Commit & Rollback', () => {
  it('reuses duplicate finding task with HTTP 200 duplicate_reused and handles inconclusive/commit/revert-file', async () => {
    // 1. Seed initial task for finding-sync-1 -> 201
    const firstResp = await fetch('http://localhost/api/v1/tasks', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        repository_id: 'repo-1',
        title: 'Fix finding sync issue',
        description: 'Deduplicate test',
        source: { type: 'BUG_FINDING', finding_id: 'finding-sync-1', repository_id: 'repo-1' },
        requirements: [{ id: 'r1', description: 'Fix bug', category: 'bugfix', target_files: ['src/a.ts'], acceptance_criteria: ['passes'] }],
      }),
    });
    expect(firstResp.status).toBe(201);
    const created = await firstResp.json();

    // 2. Duplicate intake for same finding_id -> HTTP 200 duplicate_reused=true
    const dupResp = await fetch('http://localhost/api/v1/tasks', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        repository_id: 'repo-1',
        title: 'Fix finding sync issue',
        description: 'Deduplicate test',
        source: { type: 'BUG_FINDING', finding_id: 'finding-sync-1', repository_id: 'repo-1' },
        requirements: [{ id: 'r1', description: 'Fix bug', category: 'bugfix', target_files: ['src/a.ts'], acceptance_criteria: ['passes'] }],
      }),
    });
    expect(dupResp.status).toBe(200);
    const dupBody = await dupResp.json();
    expect(dupBody.duplicate_reused).toBe(true);
    expect(dupBody.task_id).toBe(created.task_id);

    // 3. Verification supports INCONCLUSIVE -> 200
    const incResp = await fetch(`http://localhost/api/v1/tasks/${created.task_id}/verify`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ verification_types: ['inconclusive'] }),
    });
    expect(incResp.status).toBe(200);
    const incBody = await incResp.json();
    expect(incBody.status).toBe('INCONCLUSIVE');

    // 4. Commit endpoint works -> 200 with commit_sha
    const commitResp = await fetch(`http://localhost/api/v1/tasks/${created.task_id}/commit`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ commit_message: 'feat: apply verified fix' }),
    });
    expect(commitResp.status).toBe(200);
    const commitBody = await commitResp.json();
    expect(commitBody.commit_sha).toBeTruthy();

    // 5. Default MSW workspace/revert-file works without custom server.use
    const revertResp = await fetch(`http://localhost/api/v1/tasks/${created.task_id}/workspace/revert-file`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ file_path: 'src/a.ts' }),
    });
    expect(revertResp.status).toBe(200);
    const revertBody = await revertResp.json();
    expect(revertBody.reverted).toBe(true);
    expect(revertBody.verification_invalidated).toBe(true);
  });
});
