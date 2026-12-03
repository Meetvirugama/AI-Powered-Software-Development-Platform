import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { clearStoredToken, getStoredToken } from '../services/api';
import { useAuthStore } from '../stores/useAuthStore';

describe('Step 8 Regression Tests: Chat SSE, Studio History, canRevert & AuthCallback', () => {
  beforeEach(() => {
    clearStoredToken();
    useAuthStore.getState().clearUser();
  });

  afterEach(() => {
    clearStoredToken();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('parses split CRLF boundaries and EOF trailing done event in streamRepositoryQuestion (BUG-16)', async () => {
    const { streamRepositoryQuestion } = await import('../services/chat');
    const encoder = new TextEncoder();
    const chunks = [
      encoder.encode('event: answer\r\ndata: {"text":"Hello "}\r\n\r'),
      encoder.encode('\nevent: done\r\ndata: {"answer":"Hello world","citations":[],"conversation_id":"c1","message_id":"m1"}'),
    ];
    let idx = 0;
    const mockFetch = vi.fn().mockResolvedValueOnce({
      ok: true,
      body: {
        getReader: () => ({
          read: async () => {
            if (idx < chunks.length) {
              return { value: chunks[idx++], done: false };
            }
            return { value: undefined, done: true };
          },
          releaseLock: vi.fn(),
        }),
      },
    });
    vi.stubGlobal('fetch', mockFetch);

    const streamedAnswers: string[] = [];
    const res = await streamRepositoryQuestion('repo-1', { question: 'Hi', history: [] }, {
      onAnswer: (t) => streamedAnswers.push(t),
    });
    expect(streamedAnswers).toEqual(['Hello ']);
    expect(res.answer).toBe('Hello world');
  });

  it('switches active file and preserves reopened results from HistoryDrawer in BugStudio (BUG-17)', async () => {
    const pathById: Record<string, string> = {
      f1: 'src/alpha.ts',
      f2: 'src/beta.ts',
    };
    server.use(
      http.get('*/api/v1/repositories/repo-studio-1/files', () =>
        HttpResponse.json({
          items: [
            { id: 'f1', path: 'src/alpha.ts', language: 'typescript', size_bytes: 120 },
            { id: 'f2', path: 'src/beta.ts', language: 'typescript', size_bytes: 150 },
          ],
          total: 2,
        })
      ),
      http.get('*/api/v1/repositories/repo-studio-1/files/:fileId/content', ({ params }) => {
        const filePath = pathById[String(params.fileId)] || 'src/alpha.ts';
        return HttpResponse.json({
          file_id: String(params.fileId),
          path: filePath,
          language: 'typescript',
          content: `// contents of ${filePath}\nexport const val = 1;\n`,
          size_bytes: 40,
          line_count: 2,
          chunk_count: 1,
        });
      }),
      http.get('*/api/v1/repositories/repo-studio-1/analysis-runs', () =>
        HttpResponse.json({
          items: [
            {
              id: 'run-beta-1',
              repository_id: 'repo-studio-1',
              feature_type: 'detect_bugs',
              target_type: 'file',
              target_path: 'src/beta.ts',
              status: 'COMPLETED',
              findings_count: 1,
              created_at: new Date().toISOString(),
            },
          ],
          total: 1,
          page: 1,
          page_size: 10,
        })
      ),
      http.get('*/api/v1/analysis-runs/run-beta-1', () =>
        HttpResponse.json({
          id: 'run-beta-1',
          repository_id: 'repo-studio-1',
          feature_type: 'detect_bugs',
          target_type: 'file',
          target_path: 'src/beta.ts',
          status: 'COMPLETED',
          findings_count: 1,
          findings: [
            {
              id: 'bf-1',
              title: 'Null check missing in beta',
              severity: 'MEDIUM',
              category: 'null_pointer',
              description: 'Missing null guard',
              source_type: 'AI',
              confidence: 'high',
              source_references: [{ file_path: 'src/beta.ts', start_line: 2, end_line: 2 }],
            },
          ],
          result_payload: {
            summary: 'Historical bug in beta.ts',
            risk_level: 'MEDIUM',
            findings: [
              {
                id: 'bf-1',
                title: 'Null check missing in beta',
                severity: 'MEDIUM',
                category: 'null_pointer',
                description: 'Missing null guard',
                source_type: 'AI',
                confidence: 'high',
                source_references: [{ file_path: 'src/beta.ts', start_line: 2, end_line: 2 }],
              },
            ],
          },
        })
      )
    );

    const { RepositoryBugStudio } = await import('../pages/RepositoryBugStudio');
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/repositories/repo-studio-1/bugs']}>
          <Routes>
            <Route path="/repositories/:id/bugs" element={<RepositoryBugStudio />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

    // Wait for alpha.ts to load initially
    await waitFor(() => {
      expect(screen.getByText(/contents of src\/alpha\.ts/i)).toBeInTheDocument();
    });

    // Open history drawer and reopen run for src/beta.ts
    const historyBtn = screen.getByRole('button', { name: /history/i });
    fireEvent.click(historyBtn);

    await screen.findByText(/src\/beta\.ts/i);
    const reopenBtn = await screen.findByRole('button', { name: /reopen/i });
    fireEvent.click(reopenBtn);

    // Must switch displayed file to src/beta.ts AND keep the historical bug result visible
    await waitFor(() => {
      expect(screen.getByText(/contents of src\/beta\.ts/i)).toBeInTheDocument();
    });
    expect(screen.getByText('Null check missing in beta')).toBeInTheDocument();
  });

  it('hides Revert button in RepositoryTaskChangesTab when canRevert is false (BUG-20)', async () => {
    server.use(
      http.get('*/api/v1/tasks/task-immutable/diff', () =>
        HttpResponse.json({
          task_id: 'task-immutable',
          status: 'DRAFT_PR_CREATED',
          is_empty: false,
          files: [
            {
              file_path: 'src/app.ts',
              status: 'modified',
              additions: 2,
              deletions: 1,
              patch: '@@ -1,1 +1,2 @@\n+export const ok = true;\n',
            },
          ],
          total_files_changed: 1,
          total_additions: 2,
          total_deletions: 1,
        })
      )
    );

    const { RepositoryTaskChangesTab } = await import('../components/taskStudio/TaskPhasePanels');
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    render(
      <QueryClientProvider client={qc}>
        <RepositoryTaskChangesTab
          taskId="task-immutable"
          repositoryId="repo-1"
          plannedTargetFiles={['src/app.ts']}
          canRevert={false}
        />
      </QueryClientProvider>
    );

    await screen.findByTestId('diff-file-src/app.ts');
    expect(screen.queryByRole('button', { name: /revert src\/app\.ts/i })).not.toBeInTheDocument();
  });

  it('extracts #token synchronously in AuthCallback before initial /auth/me fires (POLISH-02)', async () => {
    const seenAuthHeaders: (string | null)[] = [];
    server.use(
      http.get('*/api/v1/auth/me', ({ request }) => {
        const authHdr = request.headers.get('authorization');
        seenAuthHeaders.push(authHdr);
        if (authHdr === 'Bearer sync-oauth-jwt-token') {
          return HttpResponse.json({
            id: 'user-1',
            username: 'alice',
            email: 'alice@example.com',
            role: 'DEVELOPER',
          });
        }
        return HttpResponse.json({ detail: 'Unauthorized' }, { status: 401 });
      })
    );

    window.history.replaceState(null, '', '/auth/callback#token=sync-oauth-jwt-token');
    const { AuthCallback } = await import('../pages/AuthCallback');
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/auth/callback']}>
          <Routes>
            <Route path="/auth/callback" element={<AuthCallback />} />
            <Route path="/app/dashboard" element={<div>Dashboard Ready</div>} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

    await waitFor(() => {
      expect(screen.getByText('Dashboard Ready')).toBeInTheDocument();
    });
    expect(seenAuthHeaders[0]).toBe('Bearer sync-oauth-jwt-token');
    expect(seenAuthHeaders.length).toBe(1);
    expect(getStoredToken()).toBe('sync-oauth-jwt-token');
  });

  it('RepositoryTestStudio preserves results when clicking a cross-file source reference', async () => {
    const pathById: Record<string, string> = {
      f1: 'src/a.ts',
      f2: 'src/b.ts',
    };
    server.use(
      http.get('*/api/v1/repositories/repo-test-1/files', () =>
        HttpResponse.json({
          items: [
            { id: 'f1', path: 'src/a.ts', language: 'typescript', size_bytes: 120 },
            { id: 'f2', path: 'src/b.ts', language: 'typescript', size_bytes: 150 },
          ],
          total: 2,
        })
      ),
      http.get('*/api/v1/repositories/repo-test-1/files/:fileId/content', ({ params }) => {
        const filePath = pathById[String(params.fileId)] || 'src/a.ts';
        return HttpResponse.json({
          file_id: String(params.fileId),
          path: filePath,
          language: 'typescript',
          content: `// contents of ${filePath}\nexport const val = 1;\nexport const two = 2;\nexport const three = 3;\n`,
          size_bytes: 90,
          line_count: 4,
          chunk_count: 1,
        });
      }),
      http.post('*/api/v1/repositories/repo-test-1/generate-tests/stream', () =>
        HttpResponse.json({ fallback: true })
      ),
      http.post('*/api/v1/repositories/repo-test-1/generate-tests', () =>
        HttpResponse.json({
          run_id: 'run-test-1',
          status: 'COMPLETED',
          repository_id: 'repo-test-1',
          target: { type: 'file', path: 'src/a.ts' },
          created_at: new Date().toISOString(),
          result: {
            detected_framework: 'vitest',
            framework: 'vitest',
            proposed_test_path: 'src/__tests__/a.test.ts',
            test_content: 'test("cross-file suite works", () => {});',
            covered_scenarios: [
              { name: 'cross-file suite works', category: 'happy_path', description: 'happy path' },
            ],
            assumptions_and_warnings: [],
            syntax_valid: true,
            validation_errors: [],
            sources: [{ file_path: 'src/b.ts', start_line: 2, end_line: 3 }],
          },
        })
      )
    );

    const { RepositoryTestStudio } = await import('../pages/RepositoryTestStudio');
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/repositories/repo-test-1/tests']}>
          <Routes>
            <Route path="/repositories/:id/tests" element={<RepositoryTestStudio />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

    await waitFor(() => {
      expect(screen.getByText(/contents of src\/a\.ts/i)).toBeInTheDocument();
    });

    const generateBtns = screen.getAllByRole('button', { name: /Generate Tests/i });
    fireEvent.click(generateBtns[0]);

    const sourceLink = await screen.findByText(/src\/b\.ts/i);
    expect(screen.getByText('src/__tests__/a.test.ts')).toBeInTheDocument();

    fireEvent.click(sourceLink);

    await waitFor(() => {
      expect(screen.getByText(/contents of src\/b\.ts/i)).toBeInTheDocument();
      expect(screen.getByText('src/__tests__/a.test.ts')).toBeInTheDocument();
    });
  });
});
