import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { syncProgressFromStatus } from '../hooks/useRepositories';
import { RepositoryCard } from '../components/shared/RepositoryCard';
import { StudioSubNav } from '../components/studios/StudioSubNav';
import * as repositoriesService from '../services/repositories';
import type { Repository } from '../types/api';

function makeRepo(overrides: Partial<Repository> = {}): Repository {
  return {
    id: 'repo-1',
    github_repo_id: 'gh-1',
    owner: 'octo',
    name: 'demo',
    full_name: 'octo/demo',
    default_branch: 'main',
    language: 'Python',
    sync_status: 'SYNCED',
    index_status: 'READY',
    index_readiness_reason: 'Repository index is ready for AI retrieval.',
    last_synced_at: '2026-12-01T00:00:00Z',
    file_count: 10,
    symbol_count: 25,
    chunk_count: 40,
    ...overrides,
  };
}

function makeQueryClient() {
  return new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
}

describe('IndexReadiness UI & syncProgressFromStatus (SYNC-005)', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  describe('syncProgressFromStatus', () => {
    it('never displays SYNCED with EMPTY index_status as Ready', () => {
      const progress = syncProgressFromStatus('SYNCED', null, 'EMPTY');
      expect(progress.stage).toBe('EMPTY');
      expect(progress.label).not.toBe('Ready');
      expect(progress.isComplete).toBe(false);
    });

    it('surfaces PARTIAL, READY, NOT_INDEXED, and FAILED distinctly when indexStatus is provided', () => {
      expect(syncProgressFromStatus('SYNCED', null, 'PARTIAL')).toMatchObject({
        stage: 'PARTIAL',
        label: 'Partial index',
        isComplete: false,
        isFailed: false,
      });
      expect(syncProgressFromStatus('SYNCED', null, 'READY')).toMatchObject({
        stage: 'READY',
        label: 'Ready',
        isComplete: true,
        isFailed: false,
      });
      expect(syncProgressFromStatus('NOT_SYNCED', null, 'NOT_INDEXED')).toMatchObject({
        stage: 'NOT_STARTED',
        label: 'Not indexed',
        isComplete: false,
        isFailed: false,
      });
      expect(syncProgressFromStatus('FAILED', null, 'FAILED')).toMatchObject({
        stage: 'FAILED',
        label: 'Failed',
        isComplete: false,
        isFailed: true,
      });
    });
  });

  describe('RepositoryCard', () => {
    it('renders EMPTY index_status distinctly with reason and triggers force=true on Re-sync click', async () => {
      const syncSpy = vi
        .spyOn(repositoriesService, 'syncRepository')
        .mockResolvedValue({ job_id: 'job-force-1' });
      const repo = makeRepo({
        sync_status: 'SYNCED',
        index_status: 'EMPTY',
        index_readiness_reason: 'Repository has 0 persisted code chunks and requires re-indexing.',
        chunk_count: 0,
      });

      render(
        <QueryClientProvider client={makeQueryClient()}>
          <MemoryRouter>
            <RepositoryCard repo={repo} />
          </MemoryRouter>
        </QueryClientProvider>,
      );

      expect(screen.getByText('Empty Index')).toBeInTheDocument();
      expect(screen.queryByText('Ready')).not.toBeInTheDocument();
      expect(
        screen.getByText('Repository has 0 persisted code chunks and requires re-indexing.'),
      ).toBeInTheDocument();

      const resyncBtn = screen.getByRole('button', { name: /Re-sync demo/i });
      fireEvent.click(resyncBtn);

      await waitFor(() => {
        expect(syncSpy).toHaveBeenCalledWith('repo-1', true);
      });
    });

    it('renders PARTIAL index_status with reason and triggers force=true on Re-sync click', async () => {
      const syncSpy = vi
        .spyOn(repositoriesService, 'syncRepository')
        .mockResolvedValue({ job_id: 'job-force-2' });
      const repo = makeRepo({
        sync_status: 'SYNCED',
        index_status: 'PARTIAL',
        index_readiness_reason: '5/10 files have persisted chunks.',
      });

      render(
        <QueryClientProvider client={makeQueryClient()}>
          <MemoryRouter>
            <RepositoryCard repo={repo} />
          </MemoryRouter>
        </QueryClientProvider>,
      );

      expect(screen.getByText('Partial Index')).toBeInTheDocument();
      expect(screen.getByText('5/10 files have persisted chunks.')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: /Re-sync demo/i }));

      await waitFor(() => {
        expect(syncSpy).toHaveBeenCalledWith('repo-1', true);
      });
    });

    it('renders READY, NOT_INDEXED, and FAILED states accurately', async () => {
      const syncSpy = vi
        .spyOn(repositoriesService, 'syncRepository')
        .mockResolvedValue({ job_id: 'job-normal-1' });
      const client = makeQueryClient();

      const { rerender } = render(
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <RepositoryCard repo={makeRepo({ index_status: 'READY' })} />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      expect(screen.getByText('Ready')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: /Ask about demo/i })).toBeInTheDocument();

      rerender(
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <RepositoryCard
              repo={makeRepo({
                sync_status: 'NOT_SYNCED',
                index_status: 'NOT_INDEXED',
                index_readiness_reason: 'Repository has not been indexed yet.',
                chunk_count: 0,
              })}
            />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      expect(screen.getByText('Not Indexed')).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: /^Sync demo$/i }));
      await waitFor(() => {
        expect(syncSpy).toHaveBeenCalledWith('repo-1', false);
      });

      rerender(
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <RepositoryCard
              repo={makeRepo({
                sync_status: 'FAILED',
                index_status: 'FAILED',
                last_sync_error: 'Embedding quota exhausted',
                chunk_count: 0,
              })}
            />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      expect(screen.getByText('Failed')).toBeInTheDocument();
      expect(screen.getByText('Embedding quota exhausted')).toBeInTheDocument();
    });
  });

  describe('StudioSubNav', () => {
    function renderSubNav(repo: Repository) {
      return render(
        <QueryClientProvider client={makeQueryClient()}>
          <MemoryRouter initialEntries={[`/app/repositories/${repo.id}`]}>
            <Routes>
              <Route path="/app/repositories/:id" element={<StudioSubNav repository={repo} />} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>,
      );
    }

    it('renders EMPTY and PARTIAL badges with reason tooltip and sends force=true on Sync', async () => {
      const syncSpy = vi
        .spyOn(repositoriesService, 'syncRepository')
        .mockResolvedValue({ job_id: 'job-subnav-1' });

      const emptyRepo = makeRepo({
        sync_status: 'SYNCED',
        index_status: 'EMPTY',
        index_readiness_reason: 'Repository has 0 persisted code chunks.',
        chunk_count: 0,
      });

      const { rerender } = renderSubNav(emptyRepo);
      const emptyBadge = screen.getByText('Empty Index');
      expect(emptyBadge).toBeInTheDocument();
      expect(emptyBadge.parentElement).toHaveAttribute(
        'title',
        'Repository has 0 persisted code chunks.',
      );
      expect(screen.queryByText('Indexed')).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: /Force re-index repository/i }));
      await waitFor(() => {
        expect(syncSpy).toHaveBeenCalledWith('repo-1', true);
      });

      syncSpy.mockClear();
      const partialRepo = makeRepo({
        sync_status: 'SYNCED',
        index_status: 'PARTIAL',
        index_readiness_reason: '3/10 files have persisted chunks.',
      });
      rerender(
        <QueryClientProvider client={makeQueryClient()}>
          <MemoryRouter initialEntries={['/app/repositories/repo-1']}>
            <Routes>
              <Route path="/app/repositories/:id" element={<StudioSubNav repository={partialRepo} />} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>,
      );

      const partialBadge = screen.getByText('Partial Index');
      expect(partialBadge).toBeInTheDocument();
      expect(partialBadge.parentElement).toHaveAttribute(
        'title',
        '3/10 files have persisted chunks.',
      );
      fireEvent.click(screen.getByRole('button', { name: /Force re-index repository/i }));
      await waitFor(() => {
        expect(syncSpy).toHaveBeenCalledWith('repo-1', true);
      });
    });

    it('renders NOT_INDEXED and FAILED states cleanly', () => {
      const { rerender } = renderSubNav(
        makeRepo({
          sync_status: 'NOT_SYNCED',
          index_status: 'NOT_INDEXED',
          index_readiness_reason: 'Repository has not been indexed yet.',
          chunk_count: 0,
        }),
      );
      expect(screen.getByText('Not Indexed')).toBeInTheDocument();

      rerender(
        <QueryClientProvider client={makeQueryClient()}>
          <MemoryRouter initialEntries={['/app/repositories/repo-1']}>
            <Routes>
              <Route
                path="/app/repositories/:id"
                element={
                  <StudioSubNav
                    repository={makeRepo({
                      sync_status: 'FAILED',
                      index_status: 'FAILED',
                      last_sync_error: 'Clone failed',
                      chunk_count: 0,
                    })}
                  />
                }
              />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>,
      );
      expect(screen.getByText('Failed: Clone failed')).toBeInTheDocument();
    });
  });
});
