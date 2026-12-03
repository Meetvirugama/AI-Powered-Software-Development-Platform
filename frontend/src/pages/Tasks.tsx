import { useState, useEffect, useMemo, useTransition } from 'react';
import { Link } from 'react-router-dom';
import {
  Plus,
  Search,
  RefreshCw,
  X,
  ChevronLeft,
  ChevronRight,
} from 'lucide-react';
import { useTasks } from '../hooks/useTasks';
import { useRepositories } from '../hooks/useRepositories';
import { TaskStatus } from '../types/task';
import { TaskCard } from '../components/tasks/TaskCard';
import { TaskListSkeleton } from '../components/shared/Skeletons';
import { ErrorMessage } from '../components/shared/ErrorMessage';
import { Button } from '../components/ui/Button';

const ALL_STATUS_OPTIONS: TaskStatus[] = [
  TaskStatus.CREATED,
  TaskStatus.PLANNING,
  TaskStatus.PENDING_APPROVAL,
  TaskStatus.APPROVED,
  TaskStatus.REJECTED,
  TaskStatus.WORKSPACE_SETUP,
  TaskStatus.EXECUTING,
  TaskStatus.TESTING,
  TaskStatus.REPAIRING,
  TaskStatus.VERIFYING,
  TaskStatus.READY_FOR_PUBLICATION,
  TaskStatus.PUBLISHING,
  TaskStatus.DRAFT_PR_CREATED,
  TaskStatus.FAILED,
  TaskStatus.CANCELLED,
  TaskStatus.RECOVERY_REQUIRED,
  TaskStatus.BLOCKED,
];

export function Tasks() {
  const [searchInput, setSearchInput] = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [selectedStatus, setSelectedStatus] = useState<string>('ALL');
  const [selectedRepo, setSelectedRepo] = useState<string>('ALL');
  const [page, setPage] = useState(1);
  const pageSize = 12;

  const [, startTransition] = useTransition();
  const trimmedSearch = searchInput.trim();
  useEffect(() => {
    if (trimmedSearch === debouncedSearch) return;
    const timer = setTimeout(() => {
      setDebouncedSearch(trimmedSearch);
      setPage(1);
    }, 300);
    return () => clearTimeout(timer);
  }, [trimmedSearch, debouncedSearch]);

  const { data: repoData } = useRepositories(1, 100);

  const {
    data: taskData,
    isLoading,
    isError,
    error,
    refetch,
    isFetching,
  } = useTasks({
    repository_id: selectedRepo !== 'ALL' ? selectedRepo : undefined,
    status: selectedStatus !== 'ALL' ? (selectedStatus as TaskStatus) : undefined,
    search: debouncedSearch || undefined,
    page,
    page_size: pageSize,
  });

  const tasks = taskData?.items ?? [];
  const total = taskData?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / pageSize));

  const availableRepositories = useMemo(() => {
    const list: { id: string; name: string }[] = [];
    const seen = new Set<string>();

    if (repoData?.items) {
      for (const repo of repoData.items) {
        if (!seen.has(repo.id)) {
          seen.add(repo.id);
          list.push({ id: repo.id, name: repo.full_name || repo.name || repo.id });
        }
      }
    }

    if (taskData?.items) {
      for (const t of taskData.items) {
        if (!seen.has(t.repository_id)) {
          seen.add(t.repository_id);
          list.push({ id: t.repository_id, name: t.repository_id });
        }
      }
    }

    return list;
  }, [repoData, taskData]);

  const hasActiveFilters = searchInput.trim() !== '' || selectedStatus !== 'ALL' || selectedRepo !== 'ALL';

  function handleResetFilters() {
    startTransition(() => {
      setSearchInput('');
      setDebouncedSearch('');
      setSelectedStatus('ALL');
      setSelectedRepo('ALL');
      setPage(1);
    });
  }

  return (
    <div className="flex flex-col h-full min-h-0 min-w-0 overflow-y-auto space-y-5">
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4 border-b border-border pb-5">
        <div>
          <div className="flex items-center gap-2">
            <h1 className="text-xl font-medium tracking-tight text-foreground">Tasks</h1>
            {isFetching && !isLoading && (
              <RefreshCw className="h-3.5 w-3.5 animate-spin text-muted-foreground" />
            )}
          </div>
          <p className="text-[14px] text-muted-foreground mt-0.5">
            Plan review, approvals, and execution timelines across your repositories.
          </p>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          <Button
            size="sm"
            variant="ghost"
            onClick={() => refetch()}
            disabled={isFetching}
            title="Refresh tasks"
            className="h-8"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${isFetching ? 'animate-spin' : ''}`} />
            <span className="hidden sm:inline">Refresh</span>
          </Button>

          <Link
            to="/app/tasks/new"
            className="inline-flex h-8 items-center gap-1.5 px-3 text-xs font-medium rounded-md bg-cta text-cta-foreground border border-cta hover:opacity-90 transition-opacity"
          >
            <Plus className="h-3.5 w-3.5" />
            <span>New Task</span>
          </Link>
        </div>
      </div>

      {/* Flat inline filter controls */}
      <div className="flex flex-col md:flex-row items-stretch md:items-center gap-2.5">
        <div className="relative flex-1 min-w-0">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-muted-foreground" />
          <input
            type="text"
            role="searchbox"
            placeholder="Search tasks by title, description or ID..."
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            className="w-full h-9 pl-9 pr-8 text-base sm:text-[13px] bg-card border border-border rounded-md text-foreground placeholder:text-muted-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          />
          {searchInput && (
            <button
              type="button"
              onClick={() => setSearchInput('')}
              className="absolute right-2.5 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground cursor-pointer rounded"
              aria-label="Clear search"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          )}
        </div>

        <select
          aria-label="Filter by Status"
          value={selectedStatus}
          onChange={(e) => {
            setSelectedStatus(e.target.value);
            setPage(1);
          }}
          className="h-9 px-2.5 text-base sm:text-[13px] bg-card border border-border rounded-md text-foreground md:min-w-[180px] focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <option value="ALL">All Statuses</option>
          {ALL_STATUS_OPTIONS.map((status) => (
            <option key={status} value={status}>
              {status.replace(/_/g, ' ')}
            </option>
          ))}
        </select>

        <select
          aria-label="Filter by Repository"
          value={selectedRepo}
          onChange={(e) => {
            setSelectedRepo(e.target.value);
            setPage(1);
          }}
          className="h-9 px-2.5 text-base sm:text-[13px] bg-card border border-border rounded-md text-foreground md:min-w-[180px] focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <option value="ALL">All Repositories</option>
          {availableRepositories.map((repo) => (
            <option key={repo.id} value={repo.id}>
              {repo.name}
            </option>
          ))}
        </select>

        {hasActiveFilters && (
          <Button size="sm" variant="secondary" onClick={handleResetFilters} className="h-9 shrink-0">
            <X className="h-3.5 w-3.5" />
            <span>Reset</span>
          </Button>
        )}
      </div>

      <div className="flex-1 min-h-0">
        {isLoading ? (
          <TaskListSkeleton count={pageSize} />
        ) : isError ? (
          <div className="rounded-lg border border-destructive/30 border-l-2 border-l-destructive bg-destructive/8 p-6 text-center space-y-4">
            <ErrorMessage error={error} />
            <div>
              <Button size="sm" variant="destructive" onClick={() => refetch()}>
                <RefreshCw className="h-3.5 w-3.5" />
                <span>Retry</span>
              </Button>
            </div>
          </div>
        ) : tasks.length === 0 ? (
          <div className="rounded-lg border border-dashed border-border p-12 text-center flex flex-col items-center justify-center">
            <h3 className="text-[15px] font-medium text-foreground">No tasks found</h3>
            <p className="mt-1 text-[13px] text-muted-foreground max-w-sm">
              {hasActiveFilters
                ? 'No tasks match your active filter criteria. Try resetting your search or filter options.'
                : 'Get started by creating your first automated planning and implementation task.'}
            </p>
            <div className="mt-5 flex items-center gap-3">
              {hasActiveFilters ? (
                <Button size="sm" variant="secondary" onClick={handleResetFilters}>
                  Clear Filters
                </Button>
              ) : (
                <Link
                  to="/app/tasks/new"
                  className="inline-flex h-8 items-center gap-1.5 px-3.5 text-xs font-medium rounded-md bg-cta text-cta-foreground border border-cta hover:opacity-90 transition-opacity"
                >
                  <Plus className="h-3.5 w-3.5" />
                  <span>Create Task</span>
                </Link>
              )}
            </div>
          </div>
        ) : (
          <div className="space-y-6 pb-4">
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
              {tasks.map((task, i) => (
                <TaskCard key={task.task_id} task={task} index={i} />
              ))}
            </div>

            {totalPages > 1 && (
              <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4 text-xs text-muted-foreground">
                <span className="tabular-nums">
                  Showing {(page - 1) * pageSize + 1}–{Math.min(page * pageSize, total)} of {total} tasks
                </span>

                <div className="flex items-center gap-2">
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => setPage((p) => Math.max(1, p - 1))}
                    disabled={page <= 1}
                    aria-label="Previous Page"
                    className="h-8 px-2"
                  >
                    <ChevronLeft className="h-4 w-4" />
                  </Button>
                  <span className="font-mono tabular-nums">
                    Page {page} of {totalPages}
                  </span>
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                    disabled={page >= totalPages}
                    aria-label="Next Page"
                    className="h-8 px-2"
                  >
                    <ChevronRight className="h-4 w-4" />
                  </Button>
                </div>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
