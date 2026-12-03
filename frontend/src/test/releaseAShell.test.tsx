import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Login } from '../pages/Login';
import { AppLayout } from '../layouts/AppLayout';
import { RepositoryStudioLayout } from '../layouts/RepositoryStudioLayout';
import { repositoryKeys } from '../hooks/useRepositories';
import { Button } from '../components/ui/Button';
import { ConfirmDialog } from '../components/ui/ConfirmDialog';
import { ResponsiveTable } from '../components/ui/ResponsiveTable';
import { useAppStore } from '../stores/useAppStore';

vi.mock('../hooks/useAuth', () => ({
  useAuth: () => ({
    user: { id: 'u1', login: 'octodev', email: 'octo@example.com', avatar_url: null },
    isAuthenticated: true,
    isLoading: false,
    logout: vi.fn().mockResolvedValue(undefined),
  }),
}));

vi.mock('../hooks/useRealtimeRepositories', () => ({
  useRealtimeRepositories: vi.fn(),
}));

describe('Release A Shell, Precision Split Login & Primitives', () => {
  beforeEach(() => {
    useAppStore.setState({
      sidebarOpen: true,
      mobileNavOpen: false,
      commandPaletteOpen: false,
    });
  });

  it('renders Precision Split Login with interactive workflow preview tabs and copy action', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });

    render(
      <MemoryRouter initialEntries={['/login']}>
        <Routes>
          <Route path="/login" element={<Login />} />
        </Routes>
      </MemoryRouter>
    );

    expect(screen.getByRole('heading', { name: /Search symbols\. Review diffs\. Ship PRs\./i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Continue with GitHub/i })).toBeInTheDocument();
    expect(screen.getByText('backend/app/services/task_executor.py')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: 'AST Query' }));
    expect(screen.getByText('backend/app/services/retrieval_service.py')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: 'Draft PR' }));
    expect(screen.getByText('backend/app/api/v1/endpoints/tasks.py')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Copy publish_draft_pr/i }));
    expect(await screen.findByText('Copied')).toBeInTheDocument();
    expect(writeText).toHaveBeenCalledOnce();
  });

  it('consolidates AppLayout and RepositoryStudioLayout into a single header with portal and IDE Activity Rail', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(repositoryKeys.detail('repo-portal-1'), {
      id: 'repo-portal-1',
      github_repo_id: 'gh-p1',
      owner: 'octo',
      name: 'precision-app',
      full_name: 'octo/precision-app',
      default_branch: 'main',
      language: 'TypeScript',
      sync_status: 'SYNCED',
      index_status: 'READY',
      file_count: 18,
    });

    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/app/repositories/repo-portal-1']}>
          <Routes>
            <Route path="/app" element={<AppLayout />}>
              <Route path="repositories/:id" element={<RepositoryStudioLayout />}>
                <Route index element={<div>Explorer Canvas</div>} />
              </Route>
            </Route>
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

    expect(await screen.findByText('Explorer Canvas')).toBeInTheDocument();
    // Portaled repo header controls render inside AppLayout's single top header bar cleanly
    expect(screen.getByText('precision-app')).toBeInTheDocument();
    expect(screen.getByText('Indexed')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Switch branch \(current: main\)/i })).toBeInTheDocument();

    // Only one global Command Palette launcher exists (no duplicated header Cmd-K)
    expect(screen.getAllByRole('button', { name: /Open command palette/i })).toHaveLength(1);

    // IDE Activity Rail exposes all 7 studios via ARIA labels
    const studioNav = screen.getByRole('navigation', { name: 'Repository studios' });
    expect(studioNav).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Explorer' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Chat' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Task Planner' })).toBeInTheDocument();
  });

  it('supports ConfirmDialog confirmation, cancellation, Escape key, Button loading state, and ResponsiveTable', () => {
    const onConfirm = vi.fn();
    const onCancel = vi.fn();

    render(
      <div>
        <Button variant="cta" isLoading>
          Submitting
        </Button>
        <ConfirmDialog
          open
          destructive
          title="Discard task?"
          description="Removes isolated worktree cleanly."
          confirmLabel="Discard"
          onConfirm={onConfirm}
          onCancel={onCancel}
        />
        <ResponsiveTable
          items={[{ id: '1', path: 'src/app.ts' }]}
          getRowKey={(r) => r.id}
          columns={[
            { key: 'path', header: 'Path', renderCell: (r) => <code>{r.path}</code> },
          ]}
        />
      </div>
    );

    expect(screen.getByRole('button', { name: /Submitting/i })).toHaveAttribute('aria-busy', 'true');
    expect(screen.getByRole('dialog')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
    expect(onConfirm).toHaveBeenCalledOnce();

    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onCancel).toHaveBeenCalledOnce();

    expect(screen.getAllByText('src/app.ts').length).toBeGreaterThanOrEqual(1);
  });
});
