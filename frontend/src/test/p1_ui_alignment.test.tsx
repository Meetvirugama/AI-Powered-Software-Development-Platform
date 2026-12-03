import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { http, HttpResponse } from 'msw';
import { describe, it, expect } from 'vitest';
import { server } from '../mocks/server';
import { PublicationPanel } from '../components/tasks/PublicationPanel';
import { CreateIssueModal } from '../components/explorer/CreateIssueModal';
import { TaskDetail } from '../pages/TaskDetail';
import { TaskStatus, WorkspaceStatus, type TaskDetailResponse, type WorkspaceMetadata, type VerificationResult } from '../types/task';
import { taskKeys } from '../hooks/useTasks';
import { repositoryKeys } from '../hooks/useRepositories';

function renderWithQuery(ui: React.ReactElement, client?: QueryClient) {
  const qc =
    client ||
    new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>{ui}</MemoryRouter>
    </QueryClientProvider>
  );
}

describe('P1.2 UI Alignment Fixes', () => {
  it('PublicationPanel authorizes exact verified SHA via /authorize-publication before publishing', async () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });

    const task: TaskDetailResponse = {
      task_id: 'task-p12-auth',
      repository_id: 'repo-p12',
      title: 'Fix auth bug',
      description: 'Fix auth bug',
      status: TaskStatus.READY_FOR_PUBLICATION,
      source: { type: 'USER_PROMPT', repository_id: 'repo-p12', base_revision: 'abc1234' },
      base_revision: 'abc1234',
      requirements: [],
      constraints: [],
      assumptions: [],
      plan_version: 1,
      approved_plan_version: 1,
      repair_attempts_used: 0,
      repair_attempts_max: 3,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    };
    const workspace: WorkspaceMetadata = {
      workspace_id: 'ws-1',
      task_id: 'task-p12-auth',
      repository_id: 'repo-p12',
      branch_name: 'agent/task-p12-auth',
      base_revision: 'deadbeef1234',
      status: WorkspaceStatus.IN_USE,
      workspace_path: '/tmp/ws',
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    };
    const verification = {
      task_id: 'task-p12-auth',
      status: 'PASS',
      verified_revision: 'deadbeef1234',
      blocking_findings: [],
      blocking_findings_count: 0,
      warnings_count: 0,
      checks: [],
      verified_at: '2026-01-01T00:00:00Z',
    } as unknown as VerificationResult;

    qc.setQueryData(taskKeys.verification(task.task_id), verification);
    qc.setQueryData(taskKeys.workspace(task.task_id), workspace);
    qc.setQueryData(taskKeys.staleCheck(task.task_id), { is_stale: false, task_id: task.task_id });
    qc.setQueryData(repositoryKeys.detail(task.repository_id), {
      id: task.repository_id,
      full_name: 'org/repo',
      default_branch: 'main',
    });

    const callOrder: string[] = [];
    const captured: { payload: Record<string, unknown> | null } = { payload: null };

    server.use(
      http.get('*/api/v1/tasks/:taskId/verification', () => HttpResponse.json(verification)),
      http.get('*/api/v1/tasks/:taskId/stale-check', () =>
        HttpResponse.json({ is_stale: false, task_id: task.task_id })
      ),
      http.get('*/api/v1/tasks/:taskId/pull-request', () =>
        HttpResponse.json({ error: { code: 'NOT_FOUND', message: 'None' } }, { status: 404 })
      ),
      http.post('*/api/v1/tasks/:taskId/authorize-publication', async ({ request }) => {
        callOrder.push('authorize');
        captured.payload = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({
          task_id: task.task_id,
          status: 'PUBLISHING',
          head_sha: captured.payload.head_sha,
          authorized: true,
        });
      }),
      http.post('*/api/v1/tasks/:taskId/publish', () => {
        callOrder.push('publish');
        return HttpResponse.json({
          task_id: task.task_id,
          pr_number: 77,
          pr_url: 'https://github.com/org/repo/pull/77',
          head_branch: workspace.branch_name,
          base_branch: 'main',
          is_draft: true,
          created_at: '2026-01-01T00:00:00Z',
        });
      })
    );

    renderWithQuery(<PublicationPanel task={task} workspace={workspace} verification={verification} />, qc);

    fireEvent.click(await screen.findByTestId('authorize-publication-checkbox'));
    fireEvent.click(await screen.findByTestId('authorize-publish-button'));

    await waitFor(() => {
      expect(callOrder).toEqual(['authorize', 'publish']);
    });
    expect(captured.payload?.head_sha).toBe('deadbeef1234');
  });

  it('CreateIssueModal resets draft title and body when switching findings', () => {
    const findingA = {
      id: 'finding-a',
      title: 'SQL Injection',
      description: 'Desc A',
      severity: 'HIGH',
      category: 'security',
    };
    const findingB = {
      id: 'finding-b',
      title: 'Null Pointer',
      description: 'Desc B',
      severity: 'MEDIUM',
      category: 'bug',
    };

    const { rerender } = renderWithQuery(
      <CreateIssueModal isOpen={true} onClose={() => {}} repositoryId="repo-1" finding={findingA} />
    );
    expect((screen.getByLabelText(/Issue Title/i) as HTMLInputElement).value).toContain('SQL Injection');

    rerender(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <CreateIssueModal isOpen={true} onClose={() => {}} repositoryId="repo-1" finding={findingB} />
        </MemoryRouter>
      </QueryClientProvider>
    );
    expect((screen.getByLabelText(/Issue Title/i) as HTMLInputElement).value).toContain('Null Pointer');
    expect((screen.getByLabelText(/Issue Description/i) as HTMLTextAreaElement).value).toContain('Desc B');
  });

  it('TaskDetail renders explicit active banner headings for VERIFYING and PUBLISHING states', async () => {
    server.use(
      http.get('*/api/v1/tasks/task-verifying', () =>
        HttpResponse.json({
          task_id: 'task-verifying',
          repository_id: 'repo-1',
          title: 'Verifying task',
          description: 'Desc',
          status: TaskStatus.VERIFYING,
          source: { type: 'USER_PROMPT', repository_id: 'repo-1' },
          requirements: [],
          assumptions: [],
          plan_version: 1,
          repair_attempts_used: 0,
          repair_attempts_max: 3,
          created_at: '2026-01-01T00:00:00Z',
          updated_at: '2026-01-01T00:00:00Z',
        })
      ),
      http.get('*/api/v1/tasks/task-publishing', () =>
        HttpResponse.json({
          task_id: 'task-publishing',
          repository_id: 'repo-1',
          title: 'Publishing task',
          description: 'Desc',
          status: TaskStatus.PUBLISHING,
          source: { type: 'USER_PROMPT', repository_id: 'repo-1' },
          requirements: [],
          assumptions: [],
          plan_version: 1,
          repair_attempts_used: 0,
          repair_attempts_max: 3,
          created_at: '2026-01-01T00:00:00Z',
          updated_at: '2026-01-01T00:00:00Z',
        })
      )
    );

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/app/tasks/task-verifying']}>
          <Routes>
            <Route path="/app/tasks/:taskId" element={<TaskDetail />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );
    expect(await screen.findByText('Independent Verification in Progress')).toBeInTheDocument();

    const qc2 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc2}>
        <MemoryRouter initialEntries={['/app/tasks/task-publishing']}>
          <Routes>
            <Route path="/app/tasks/:taskId" element={<TaskDetail />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );
    expect(await screen.findByText('Publishing Draft Pull Request')).toBeInTheDocument();
  });

  it('PublicationPanel does not flag verified commit SHA as stale when base_revision matches workspace', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const baseSha = 'a'.repeat(40);
    const headCommitSha = 'b'.repeat(40);
    const task: TaskDetailResponse = {
      task_id: 'task-sha-base-match',
      repository_id: 'repo-1',
      title: 'Add helper',
      description: 'Add helper',
      status: TaskStatus.READY_FOR_PUBLICATION,
      source: { type: 'USER_PROMPT', repository_id: 'repo-1' },
      requirements: [],
      assumptions: [],
      constraints: [],
      base_revision: baseSha,
      plan_version: 1,
      approved_plan_version: 1,
      repair_attempts_used: 0,
      repair_attempts_max: 3,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    };
    const workspace: WorkspaceMetadata = {
      workspace_id: 'ws-1',
      task_id: task.task_id,
      repository_id: 'repo-1',
      base_revision: baseSha,
      branch_name: 'agent/task-sha-base-match',
      status: WorkspaceStatus.READY,
    };
    const verification: VerificationResult = {
      task_id: task.task_id,
      verified_revision: headCommitSha,
      base_revision: baseSha,
      status: 'PASS',
      checks: [{ name: 'tests', status: 'PASSED', duration_ms: 10, message: 'ok', findings_count: 0 }],
      blocking_findings: [],
      warnings: [],
      pr_summary: 'Verified',
      created_at: '2026-01-01T00:00:00Z',
    };

    qc.setQueryData(repositoryKeys.detail('repo-1'), {
      id: 'repo-1',
      name: 'demo',
      full_name: 'org/demo',
      default_branch: 'main',
    });
    server.use(
      http.get('*/api/v1/tasks/:taskId/verification', () => HttpResponse.json(verification)),
      http.get('*/api/v1/tasks/:taskId/stale-check', () =>
        HttpResponse.json({ is_stale: false, task_id: task.task_id })
      )
    );

    renderWithQuery(<PublicationPanel task={task} workspace={workspace} verification={verification} />, qc);

    const checkbox = await screen.findByTestId('authorize-publication-checkbox');
    await waitFor(() => expect(checkbox).not.toBeDisabled());
    expect(screen.queryByTestId('stale-revision-alert')).not.toBeInTheDocument();
  });

  it('PublicationPanel allows retry when task is PUBLISHING after a failed publish attempt', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const baseSha = 'c'.repeat(40);
    const task: TaskDetailResponse = {
      task_id: 'task-retry-pub',
      repository_id: 'repo-1',
      title: 'Retry PR',
      description: 'Retry PR',
      status: TaskStatus.READY_FOR_PUBLICATION,
      source: { type: 'USER_PROMPT', repository_id: 'repo-1' },
      requirements: [],
      assumptions: [],
      constraints: [],
      base_revision: baseSha,
      plan_version: 1,
      approved_plan_version: 1,
      repair_attempts_used: 0,
      repair_attempts_max: 3,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    };
    const workspace: WorkspaceMetadata = {
      workspace_id: 'ws-2',
      task_id: task.task_id,
      repository_id: 'repo-1',
      base_revision: baseSha,
      branch_name: 'agent/task-retry-pub',
      status: WorkspaceStatus.READY,
    };
    const verification: VerificationResult = {
      task_id: task.task_id,
      verified_revision: baseSha,
      base_revision: baseSha,
      status: 'PASS',
      checks: [{ name: 'tests', status: 'PASSED', duration_ms: 10, message: 'ok', findings_count: 0 }],
      blocking_findings: [],
      warnings: [],
      pr_summary: 'Verified',
      created_at: '2026-01-01T00:00:00Z',
    };

    let attempt = 0;
    qc.setQueryData(repositoryKeys.detail('repo-1'), {
      id: 'repo-1',
      name: 'demo',
      full_name: 'org/demo',
      default_branch: 'main',
    });
    server.use(
      http.get('*/api/v1/tasks/:taskId/verification', () => HttpResponse.json(verification)),
      http.get('*/api/v1/tasks/:taskId/stale-check', () =>
        HttpResponse.json({ is_stale: false, task_id: task.task_id })
      ),
      http.get('*/api/v1/tasks/:taskId/pull-request', () =>
        HttpResponse.json({ error: { code: 'NOT_FOUND', message: 'None' } }, { status: 404 })
      ),
      http.post('*/api/v1/tasks/:taskId/authorize-publication', () =>
        HttpResponse.json({ task_id: task.task_id, status: 'PUBLISHING', head_sha: baseSha, authorized: true })
      ),
      http.post('*/api/v1/tasks/:taskId/publish', () => {
        attempt += 1;
        if (attempt === 1) {
          return HttpResponse.json({ error: { message: 'GitHub 502' } }, { status: 502 });
        }
        return HttpResponse.json({
          task_id: task.task_id,
          pr_number: 88,
          pr_url: 'https://github.com/org/demo/pull/88',
          head_branch: workspace.branch_name,
          base_branch: 'main',
          is_draft: true,
          created_at: '2026-01-01T00:00:00Z',
        });
      })
    );

    const { rerender } = renderWithQuery(
      <PublicationPanel task={task} workspace={workspace} verification={verification} />,
      qc
    );

    const checkbox = await screen.findByTestId('authorize-publication-checkbox');
    await waitFor(() => expect(checkbox).not.toBeDisabled());
    fireEvent.click(checkbox);
    fireEvent.click(await screen.findByTestId('authorize-publish-button'));

    await waitFor(() => {
      expect(screen.getByTestId('publication-error-alert')).toBeInTheDocument();
    });

    // Even after task status moved to PUBLISHING on server before failure, user can click Retry
    rerender(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <PublicationPanel
            task={{ ...task, status: TaskStatus.PUBLISHING }}
            workspace={workspace}
            verification={verification}
          />
        </MemoryRouter>
      </QueryClientProvider>
    );
    const retryBtn = await screen.findByTestId('authorize-publish-button');
    expect(retryBtn).not.toBeDisabled();
    fireEvent.click(retryBtn);

    await waitFor(() => expect(attempt).toBe(2));
  });
});
