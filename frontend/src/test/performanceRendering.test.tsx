import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, render, renderHook, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { WindowedRow } from '../components/shared/WindowedRow';
import { useTasks } from '../hooks/useTasks';
import { useSseConnectionStatus } from '../hooks/useSseConnectionStatus';
import { listTasks } from '../services/tasks';
import { TaskStatus } from '../types/task';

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
