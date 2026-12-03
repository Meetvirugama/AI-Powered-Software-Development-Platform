import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, render, renderHook, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { BugScannerView } from '../components/explorer/BugScannerView';
import { WindowedRow } from '../components/shared/WindowedRow';
import { useTasks } from '../hooks/useTasks';
import { useSseConnectionStatus } from '../hooks/useSseConnectionStatus';
import { listTasks } from '../services/tasks';
import { TaskStatus } from '../types/task';
import type { BugDetectionResponse } from '../types/analysis';

vi.mock('../hooks/useSseConnectionStatus');
vi.mock('../services/tasks', async (importOriginal) => ({
  ...await importOriginal<typeof import('../services/tasks')>(),
  listTasks: vi.fn(),
}));

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it('backs off active polling when SSE connects and resumes on disconnect', async () => {
  vi.useFakeTimers();
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  const status = vi.mocked(useSseConnectionStatus);
  status.mockReturnValue({ status: 'CONNECTED', isConnected: true });
  const requests = vi.mocked(listTasks);
  requests.mockResolvedValue({
    items: [{ task_id: 'task-1', status: TaskStatus.EXECUTING }] as Awaited<ReturnType<typeof listTasks>>['items'],
    total: 1, page: 1, page_size: 20,
  });
  const { rerender, unmount } = renderHook(() => useTasks(), {
    wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
  });
  await act(() => vi.advanceTimersByTimeAsync(0));
  expect(requests).toHaveBeenCalledTimes(1);
  await act(() => vi.advanceTimersByTimeAsync(14999));
  expect(requests).toHaveBeenCalledTimes(1);
  await act(() => vi.advanceTimersByTimeAsync(1));
  expect(requests).toHaveBeenCalledTimes(2);

  status.mockReturnValue({ status: 'DISCONNECTED', isConnected: false });
  rerender();
  await act(() => vi.advanceTimersByTimeAsync(3000));
  expect(requests).toHaveBeenCalledTimes(3);
  unmount();
});

it('mounts only visible row content and preserves the measured scroll footprint', () => {
  let onIntersection!: IntersectionObserverCallback;
  const tracked: Element[] = [];
  class TestObserver {
    constructor(callback: IntersectionObserverCallback) { onIntersection = callback; }
    observe(element: Element) { tracked.push(element); }
    unobserve() {}
  }
  vi.stubGlobal('IntersectionObserver', TestObserver);

  render(<>{Array.from({ length: 60 }, (_, index) => (
    <WindowedRow key={index} enabled estimatedHeight={100} initiallyVisible={index < 8}>
      {() => <button>Row {index}</button>}
    </WindowedRow>
  ))}</>);
  expect(screen.getAllByRole('button')).toHaveLength(8);
  expect(tracked).toHaveLength(60);

  function update(index: number, isIntersecting: boolean, height: number) {
    act(() => onIntersection([{
      target: tracked[index], isIntersecting, boundingClientRect: new DOMRect(0, 0, 100, height),
    } as IntersectionObserverEntry], {} as IntersectionObserver));
  }
  update(0, false, 124);
  expect(tracked[0]).toHaveStyle({ height: '124px' });
  expect(screen.queryByRole('button', { name: 'Row 0' })).toBeNull();
  update(58, true, 100);
  expect(screen.getByRole('button', { name: 'Row 58' })).toBeInTheDocument();
  expect(screen.getAllByRole('button')).toHaveLength(8);
  const focused = screen.getByRole('button', { name: 'Row 58' });
  act(() => focused.focus());
  update(58, false, 106);
  expect(focused).toHaveFocus();
  act(() => focused.blur());
  expect(screen.queryByRole('button', { name: 'Row 58' })).toBeNull();
});

it('keeps an offscreen cited finding mounted inside WindowedRow when activeSourceReference targets it', () => {
  class TestObserver {
    observe() {}
    unobserve() {}
  }
  vi.stubGlobal('IntersectionObserver', TestObserver);

  const findings = Array.from({ length: 55 }, (_, i) => ({
    id: `bug-${i}`,
    title: `Bug Finding #${i}`,
    severity: 'MEDIUM' as const,
    category: 'logic_error' as const,
    source_type: 'AI' as const,
    description: `Desc ${i}`,
    confidence: 'medium' as const,
    reproduction_status: 'NOT_TESTED' as const,
    source_reference: { file_path: 'src/app.py', start_line: i + 1, end_line: i + 1 },
  }));

  const result = {
    run_id: 'run-1',
    repository_id: 'repo-1',
    target: { type: 'file', path: 'src/app.py' },
    scan_mode: 'standard',
    summary: '55 findings',
    findings,
    total_findings: findings.length,
    severity_breakdown: { critical: 0, high: 0, medium: findings.length, low: 0 },
    metadata: {},
  } as unknown as BugDetectionResponse;

  render(
    <BugScannerView
      result={result}
      activeSourceReference={{ file_path: 'src/app.py', start_line: 53, end_line: 53 }}
    />
  );

  expect(screen.getByText('Bug Finding #52')).toBeInTheDocument();
});
