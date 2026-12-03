import { useEffect, useMemo, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useRepositories } from '../hooks/useRepositories';
import { useTasks } from '../hooks/useTasks';
import { TaskStatusBadge } from '../components/tasks/TaskStatusBadge';
import { TaskStatus } from '../types/task';
import { RepositoryCard } from '../components/shared/RepositoryCard';
import { LoadingSpinner } from '../components/shared/LoadingSpinner';
import { DashboardTasksSkeleton, RepositoryGridSkeleton } from '../components/shared/Skeletons';
import { useSseConnectionStatus } from '../hooks/useSseConnectionStatus';
import { ErrorMessage } from '../components/shared/ErrorMessage';
import { Button } from '../components/ui/Button';
import type { PaginatedRepositoryResponse, Repository } from '../types/api';
import { PlusCircle, ChevronLeft, ChevronRight, RefreshCw, ListTodo, ArrowRight } from 'lucide-react';
import { cn } from '../lib/utils';

const PAGE_SIZE = 6;
const RECENT_TASKS = 5;

const ATTENTION_STATUSES = new Set<string>([
  TaskStatus.PENDING_APPROVAL,
  TaskStatus.FAILED,
  TaskStatus.RECOVERY_REQUIRED,
  TaskStatus.BLOCKED,
]);
const DONE_STATUSES = new Set<string>([TaskStatus.DRAFT_PR_CREATED, TaskStatus.CANCELLED, TaskStatus.REJECTED]);

export function Dashboard() {
  const [page, setPage] = useState(1);
  const navigate = useNavigate();
  const { isConnected: isSseConnected } = useSseConnectionStatus();

  const { data, isLoading, isFetching, isError, error, refetch } = useRepositories(
    page,
    PAGE_SIZE,
    {
      refetchInterval: (query: { state: { data?: PaginatedRepositoryResponse } }) => {
        if (isSseConnected) return false;
        const items = query.state.data?.items;
        const hasSyncing = items?.some((r: Repository) => r.sync_status === 'SYNCING');
        return hasSyncing ? 20_000 : false;
      },
    },
  );

  const totalPages = data ? Math.max(1, Math.ceil(data.total / PAGE_SIZE)) : 1;
  const effectivePage = data ? Math.min(page, totalPages) : page;
  const hasPrev = effectivePage > 1;
  const hasNext = effectivePage < totalPages;

  useEffect(() => {
    if (!data || page <= totalPages) return;
    const timer = window.setTimeout(() => {
      setPage(totalPages);
    }, 0);
    return () => window.clearTimeout(timer);
  }, [data, page, totalPages]);

  return (
    <div className="h-full flex flex-col min-h-0 overflow-hidden">
      {/* Page header */}
      <div className="shrink-0 pb-5 border-b border-border flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
        <div>
          <h1 className="text-xl font-medium text-foreground tracking-tight">Dashboard</h1>
          <p className="text-[14px] text-muted-foreground mt-0.5">
            Connected repositories and active engineering tasks.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2 self-start sm:self-auto">
          <Button
            size="sm"
            variant="ghost"
            onClick={() => refetch()}
            disabled={isFetching}
            title="Refresh repository list"
            aria-label="Refresh repositories"
            className="h-8"
          >
            <RefreshCw className={cn('h-3.5 w-3.5', isFetching && 'animate-spin')} />
            <span className="hidden sm:inline">Refresh</span>
          </Button>
          <Button
            size="sm"
            variant="secondary"
            onClick={() => navigate('/app/tasks/new')}
            aria-label="Create a new task"
            className="h-8"
          >
            <ListTodo className="h-3.5 w-3.5 text-muted-foreground" />
            <span>New Task</span>
          </Button>
          <Button
            size="sm"
            variant="cta"
            onClick={() => navigate('/app/repositories')}
            aria-label="Connect a repository"
            className="h-8"
          >
            <PlusCircle className="h-3.5 w-3.5" />
            <span>Add Repository</span>
          </Button>
        </div>
      </div>

      {/* Scrollable content */}
      <div className="flex-1 min-h-0 overflow-y-auto pr-1 pt-5 space-y-7 pb-4">
        <section aria-label="Repositories" className="space-y-3">
          <div className="flex items-center justify-between">
            <h2 className="text-xs font-medium text-muted-foreground">
              Repositories
              {data && data.total > 0 && (
                <span className="ml-2 font-mono tabular-nums text-foreground/70">{data.total}</span>
              )}
            </h2>
            {isFetching && !isLoading && (
              <div className="flex items-center gap-1.5 text-xs text-muted-foreground" aria-live="polite">
                <LoadingSpinner size="sm" label="Refreshing…" />
                <span>Refreshing…</span>
              </div>
            )}
          </div>

          {isLoading && <RepositoryGridSkeleton count={PAGE_SIZE} label="Loading repositories…" />}

          {isError && !isLoading && (
            <div className="flex flex-col items-center gap-4 py-12">
              <ErrorMessage
                message={error instanceof Error ? error.message : 'Could not load repositories.'}
                className="max-w-md"
              />
              <div className="flex items-center gap-2">
                <Button size="sm" variant="secondary" onClick={() => refetch()}>
                  Retry
                </Button>
                <Button size="sm" variant="primary" onClick={() => navigate('/login')}>
                  Log in again
                </Button>
              </div>
            </div>
          )}

          {!isLoading && !isError && data && data.total === 0 && (
            <EmptyState onAddRepository={() => navigate('/app/repositories')} />
          )}

          {!isLoading && !isError && data && data.items.length > 0 && (
            <div
              className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3"
              aria-label="Repository list"
            >
              {data.items.map((repo, i) => (
                <RepositoryCard key={repo.id} repo={repo} index={i} />
              ))}
            </div>
          )}
        </section>

        <TaskOverview
          hasRepositories={Boolean(data && data.total > 0)}
          onCreateTask={() => navigate('/app/tasks/new')}
        />
      </div>

      {!isLoading && !isError && data && data.items.length > 0 && totalPages > 1 && (
        <div className="shrink-0 pt-3 border-t border-border">
          <Pagination
            page={effectivePage}
            totalPages={totalPages}
            total={data.total}
            pageSize={PAGE_SIZE}
            hasPrev={hasPrev}
            hasNext={hasNext}
            onPrev={() => setPage(Math.max(1, effectivePage - 1))}
            onNext={() => setPage(Math.min(totalPages, effectivePage + 1))}
          />
        </div>
      )}
    </div>
  );
}

function TaskOverview({
  hasRepositories,
  onCreateTask,
}: {
  hasRepositories: boolean;
  onCreateTask: () => void;
}) {
  const { data, isLoading, isError, refetch } = useTasks({ page: 1, page_size: 20 });
  const tasks = useMemo(() => data?.items ?? [], [data]);

  const counts = useMemo(() => {
    let attention = 0;
    let done = 0;
    for (const t of tasks) {
      const status = String(t.status);
      if (ATTENTION_STATUSES.has(status)) attention += 1;
      else if (DONE_STATUSES.has(status)) done += 1;
    }
    return { attention, done, active: tasks.length - attention - done };
  }, [tasks]);

  return (
    <section aria-labelledby="dashboard-tasks-heading" className="space-y-3">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-3">
          <h2 id="dashboard-tasks-heading" className="text-xs font-medium text-muted-foreground">
            Development tasks
          </h2>
          {data && tasks.length > 0 && (
            <div className="hidden sm:flex items-center gap-2 text-xs text-muted-foreground tabular-nums">
              <span>{counts.active} active</span>
              <span className="text-border">·</span>
              <span className={cn(counts.attention > 0 && 'text-amber-700 dark:text-amber-400 font-medium')}>
                {counts.attention} need attention
              </span>
              <span className="text-border">·</span>
              <span>{counts.done} finished</span>
            </div>
          )}
        </div>
        <Link
          to="/app/tasks"
          className="inline-flex items-center gap-1 rounded text-xs text-muted-foreground hover:text-foreground transition-colors"
        >
          View all <ArrowRight className="h-3 w-3" />
        </Link>
      </div>

      <div className="rounded-lg border border-border bg-card ci-card-surface overflow-hidden">
        {isLoading && <DashboardTasksSkeleton />}

        {isError && !isLoading && (
          <div className="flex items-center gap-3 p-4 text-xs text-muted-foreground">
            <span>Could not load tasks.</span>
            <button type="button" onClick={() => refetch()} className="underline hover:text-foreground cursor-pointer">
              Retry
            </button>
          </div>
        )}

        {!isLoading && !isError && tasks.length === 0 && (
          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 p-4">
            <p className="text-[14px] text-muted-foreground">
              {hasRepositories
                ? 'No tasks yet. Describe a change and review the generated plan before execution.'
                : 'Connect a repository first to create your first task.'}
            </p>
            {hasRepositories && (
              <Button size="sm" variant="secondary" onClick={onCreateTask} className="self-start shrink-0">
                <PlusCircle className="h-3.5 w-3.5" />
                <span>Create first task</span>
              </Button>
            )}
          </div>
        )}

        {!isLoading && !isError && tasks.length > 0 && (
          <ul className="divide-y divide-border" aria-label="Recent tasks">
            {tasks.slice(0, RECENT_TASKS).map((task) => (
              <li key={task.task_id}>
                <Link
                  to={`/app/tasks/${task.task_id}`}
                  className="flex items-center justify-between gap-4 px-4 py-3 text-[13px] hover:bg-accent/50 transition-colors"
                >
                  <span className="truncate font-medium text-foreground">{task.title || task.task_id}</span>
                  <TaskStatusBadge status={task.status} size="sm" />
                </Link>
              </li>
            ))}
          </ul>
        )}
      </div>
    </section>
  );
}

function EmptyState({ onAddRepository }: { onAddRepository: () => void }) {
  return (
    <div className="flex flex-col items-center justify-center gap-3 rounded-lg border border-dashed border-border bg-card/40 py-14 text-center px-4">
      <div className="space-y-1">
        <p className="text-[15px] font-medium text-foreground">No repositories connected</p>
        <p className="text-[13px] text-muted-foreground">
          Connect a GitHub repository to start indexing and exploring code.
        </p>
      </div>
      <Button size="sm" variant="cta" onClick={onAddRepository}>
        <PlusCircle className="h-3.5 w-3.5" />
        <span>Add Repository</span>
      </Button>
    </div>
  );
}

interface PaginationProps {
  page: number;
  totalPages: number;
  total: number;
  pageSize: number;
  hasPrev: boolean;
  hasNext: boolean;
  onPrev: () => void;
  onNext: () => void;
}

function Pagination({
  page,
  totalPages,
  total,
  pageSize,
  hasPrev,
  hasNext,
  onPrev,
  onNext,
}: PaginationProps) {
  const from = (page - 1) * pageSize + 1;
  const to = Math.min(page * pageSize, total);

  return (
    <nav className="flex flex-wrap items-center justify-between gap-2" aria-label="Pagination">
      <p className="text-xs text-muted-foreground tabular-nums">
        Showing {from}–{to} of {total}
      </p>
      <div className="flex items-center gap-2">
        <Button size="sm" variant="secondary" onClick={onPrev} disabled={!hasPrev} aria-label="Previous page">
          <ChevronLeft className="h-3.5 w-3.5" />
          <span>Previous</span>
        </Button>
        <span className="text-xs text-muted-foreground tabular-nums px-1 font-mono" aria-current="page">
          {page} / {totalPages}
        </span>
        <Button size="sm" variant="secondary" onClick={onNext} disabled={!hasNext} aria-label="Next page">
          <span>Next</span>
          <ChevronRight className="h-3.5 w-3.5" />
        </Button>
      </div>
    </nav>
  );
}
