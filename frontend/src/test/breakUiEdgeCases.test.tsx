import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { RepositoryCard } from '../components/shared/RepositoryCard';
import { TaskCard } from '../components/tasks/TaskCard';
import { TaskPipelineRail } from '../components/tasks/TaskPipelineRail';
import { TaskStatus, type TaskDetailResponse } from '../types/task';
import type { Repository } from '../types/api';

function renderWithProviders(ui: React.ReactElement) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>{ui}</MemoryRouter>
    </QueryClientProvider>
  );
}

describe('Break-UI Worst-Case Edge States (Step 5)', () => {
  it('renders unbreakable 120-char repository slugs, non-Latin CJK/emoji text, and missing counts safely', () => {
    const longSlug = 'very-long-unbreakable-repository-name-without-spaces-0123456789abcdef0123456789abcdef0123456789abcdef';
    const repo: Repository = {
      id: 'repo-edge-1',
      github_repo_id: '999999',
      owner: 'org_日本語テスト🚀_superlongorganizationnamewithoutbreakpoints',
      name: longSlug,
      full_name: `org/${longSlug}`,
      default_branch: 'main',
      language: 'TypeScript',
      sync_status: 'FAILED',
      index_status: 'FAILED',
      last_sync_error: 'https://unbreakable-error-url.example.com/a/b/c/d/e/f/g/h/i/j/k/l/m/n/o/p/q/r/s/t/u/v/w/x/y/z',
      last_synced_at: null,
      file_count: 0,
      symbol_count: 0,
      chunk_count: 0,
    };

    const { container } = renderWithProviders(<RepositoryCard repo={repo} />);

    const article = container.querySelector('article');
    expect(article).toHaveClass('min-w-0');
    expect(screen.getByText(longSlug)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: `Retry sync for ${longSlug}` })).toBeInTheDocument();
  });

  it('renders TaskCard safely with unbreakable strings, CJK + emoji titles, zero reqs, and huge repair counts', () => {
    const task: TaskDetailResponse = {
      task_id: 'task-edge-1',
      repository_id: 'unbreakable_org_identifier_with_zero_spaces_000111222333444555',
      title: '修正チェック: https://example.com/extremely_long_unbreakable_endpoint_segment_that_must_wrap 🔥',
      description: 'unbreakabledescriptiontokenwithoutanyspacesorshylandbreakswhatsoevertoensurewordwrappingholds0123456789abcdef',
      status: TaskStatus.REPAIRING,
      source: {
        type: 'USER_PROMPT',
        repository_id: 'repo-1',
      },
      requirements: [],
      assumptions: [],
      constraints: [],
      base_revision: null,
      plan_version: 9999,
      approved_plan_version: 9998,
      repair_attempts_used: 99,
      repair_attempts_max: 100,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-02T00:00:00Z',
    };

    renderWithProviders(<TaskCard task={task} />);

    const card = screen.getByTestId('task-card-task-edge-1');
    expect(card).toHaveClass('min-w-0');
    expect(screen.getByText('0 reqs')).toBeInTheDocument();
    expect(screen.getByText('99/100')).toBeInTheDocument();
    expect(screen.getByText(/v9999 approved/i)).toBeInTheDocument();
  });

  it('renders TaskPipelineRail cleanly across empty requirements, extreme plan versions, and FAILED status', () => {
    const failedTask: TaskDetailResponse = {
      task_id: 'task-edge-2',
      repository_id: 'repo-1',
      title: 'Failed task with large telemetry counters',
      description: '',
      status: TaskStatus.FAILED,
      source: {
        type: 'USER_PROMPT',
        repository_id: 'repo-1',
      },
      requirements: [],
      assumptions: [],
      constraints: [],
      base_revision: null,
      plan_version: 9999,
      approved_plan_version: null,
      repair_attempts_used: 10,
      repair_attempts_max: 10,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-02T00:00:00Z',
    };

    renderWithProviders(
      <TaskPipelineRail
        task={failedTask}
        hasPlan={false}
        hasWorkspace={false}
        hasTests={true}
        testsPassed={false}
        verificationPassed={false}
        hasDraftPR={false}
      />
    );

    const nav = screen.getByRole('navigation', { name: 'Task detail sections' });
    expect(nav).toBeInTheDocument();
    expect(screen.getAllByRole('link', { name: /Intake & Scope/i })).toHaveLength(2);
    expect(screen.getByText('v9999')).toBeInTheDocument();
    expect(screen.getAllByText('10/10').length).toBeGreaterThanOrEqual(1);
  });
});
