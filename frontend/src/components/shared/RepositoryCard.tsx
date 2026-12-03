import { memo, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { cn } from '../../lib/utils';
import { useNavigate } from 'react-router-dom';
import { RefreshCw, MessageSquare, FolderOpen, Trash2 } from 'lucide-react';
import type { IndexStatus, Repository } from '../../types/api';
import { getRepository } from '../../services/repositories';
import { repositoryKeys, useSyncRepository, useDeleteRepository } from '../../hooks/useRepositories';
import { Button } from '../ui/Button';

interface StatusConfig {
  label: string;
  dotClass: string;
  textClass: string;
  defaultReason: string;
}

function resolveEffectiveIndexStatus(repo: Repository): IndexStatus {
  if (repo.index_status) return repo.index_status;
  const chunkCount = typeof repo.chunk_count === 'number' ? repo.chunk_count : undefined;
  const fileCount = typeof repo.file_count === 'number' ? repo.file_count : undefined;
  switch (repo.sync_status) {
    case 'SYNCED':
      if (chunkCount === 0 || fileCount === 0) return 'EMPTY';
      return 'READY';
    case 'FAILED':
      return (chunkCount ?? 0) > 0 ? 'PARTIAL' : 'FAILED';
    case 'SYNCING':
    case 'NOT_SYNCED':
    default:
      return (chunkCount ?? 0) > 0 ? 'PARTIAL' : 'NOT_INDEXED';
  }
}

function indexStatusConfig(status: IndexStatus | 'SYNCING'): StatusConfig {
  switch (status) {
    case 'SYNCING':
      return {
        label: 'Syncing…',
        dotClass: 'bg-amber-500',
        textClass: 'text-amber-700 dark:text-amber-400',
        defaultReason: 'Repository synchronization in progress.',
      };
    case 'READY':
      return {
        label: 'Ready',
        dotClass: 'bg-emerald-500',
        textClass: 'text-emerald-700 dark:text-emerald-400',
        defaultReason: 'Repository index is ready for AI retrieval.',
      };
    case 'EMPTY':
      return {
        label: 'Empty Index',
        dotClass: 'bg-amber-500',
        textClass: 'text-amber-700 dark:text-amber-400',
        defaultReason: 'Repository has 0 persisted code chunks and requires re-indexing.',
      };
    case 'PARTIAL':
      return {
        label: 'Partial Index',
        dotClass: 'bg-amber-500',
        textClass: 'text-amber-700 dark:text-amber-400',
        defaultReason: 'Repository is partially indexed; some files lack chunks.',
      };
    case 'FAILED':
      return {
        label: 'Failed',
        dotClass: 'bg-destructive',
        textClass: 'text-destructive',
        defaultReason: 'Repository synchronization failed.',
      };
    case 'NOT_INDEXED':
    default:
      return {
        label: 'Not Indexed',
        dotClass: 'bg-muted-foreground/60',
        textClass: 'text-muted-foreground',
        defaultReason: 'Repository has not been indexed yet.',
      };
  }
}

function formatLastSynced(isoString: string | null): string {
  if (!isoString) return 'Never';
  const date = new Date(isoString);
  const now = Date.now();
  const diffMs = now - date.getTime();
  const diffMins = Math.floor(diffMs / 60_000);
  if (diffMins < 1) return 'Just now';
  if (diffMins < 60) return `${diffMins}m ago`;
  const diffHours = Math.floor(diffMins / 60);
  if (diffHours < 24) return `${diffHours}h ago`;
  const diffDays = Math.floor(diffHours / 24);
  return `${diffDays}d ago`;
}

interface RepositoryCardProps {
  repo: Repository;
  /** Position in the grid, used to stagger the entrance animation. */
  index?: number;
}

export const RepositoryCard = memo(function RepositoryCard({ repo, index = 0 }: RepositoryCardProps) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [showConfirmDelete, setShowConfirmDelete] = useState(false);

  function handlePrefetch() {
    void queryClient.prefetchQuery({
      queryKey: repositoryKeys.detail(repo.id),
      queryFn: () => getRepository(repo.id),
      staleTime: 60_000,
    });
    void import('../../layouts/RepositoryStudioLayout');
  }

  const { mutate: triggerSync, isPending: isSyncPending } = useSyncRepository();
  const { mutate: deleteRepo, isPending: isDeletePending, error: deleteError } = useDeleteRepository();

  const isSyncing = repo.sync_status === 'SYNCING' || isSyncPending;
  const effectiveIndexStatus = resolveEffectiveIndexStatus(repo);
  const isFailed = effectiveIndexStatus === 'FAILED' || repo.sync_status === 'FAILED';
  const needsForceResync =
    isFailed || effectiveIndexStatus === 'EMPTY' || effectiveIndexStatus === 'PARTIAL';
  const isNotIndexed = effectiveIndexStatus === 'NOT_INDEXED';

  const status = indexStatusConfig(isSyncing ? 'SYNCING' : effectiveIndexStatus);
  const statusTooltip = repo.index_readiness_reason || status.defaultReason;

  function handleSync(e: React.MouseEvent) {
    e.stopPropagation();
    triggerSync({ id: repo.id, force: needsForceResync });
  }

  function handleDelete(e: React.MouseEvent) {
    e.stopPropagation();
    deleteRepo(repo.id, {
      onSuccess: () => {
        setShowConfirmDelete(false);
      },
    });
  }

  return (
    <article
      onMouseEnter={handlePrefetch}
      onFocus={handlePrefetch}
      style={{ animationDelay: `${Math.min(index, 8) * 40}ms` }}
      className="ci-rise group relative flex flex-col gap-3 min-w-0 rounded-lg border border-border bg-card p-4 transition-[border-color,box-shadow] duration-200 hover:border-foreground/20 hover:shadow-[0_10px_24px_-16px_rgb(0_0_0/0.45)]"
      aria-label={`Repository ${repo.full_name}`}
    >
      {/* Header row */}
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0 flex-1">
          <button
            type="button"
            onClick={() => navigate(`/app/repositories/${repo.id}`)}
            className="block max-w-full text-left font-medium text-foreground hover:underline rounded cursor-pointer"
            title={repo.full_name}
          >
            <h3 className="truncate text-[15px]">{repo.name}</h3>
          </button>
          <p className="truncate text-xs text-muted-foreground mt-0.5">
            {repo.owner}
            {repo.language ? ` · ${repo.language}` : ''}
          </p>
        </div>

        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            setShowConfirmDelete(true);
          }}
          className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-muted-foreground opacity-75 sm:opacity-55 sm:group-hover:opacity-100 focus-visible:opacity-100 hover:text-destructive hover:bg-destructive/10 transition-colors cursor-pointer"
          title="Disconnect repository"
          aria-label={`Disconnect ${repo.name}`}
        >
          <Trash2 className="h-3.5 w-3.5" />
        </button>
      </div>

      {/* Inline status + timestamp without pill soup */}
      <div className="flex items-center gap-2 text-xs">
        <span
          className={cn('inline-flex items-center gap-1.5 font-medium', status.textClass)}
          title={statusTooltip}
          aria-label={`Index status: ${status.label}`}
        >
          {isSyncing ? (
            <RefreshCw className="h-3 w-3 animate-spin" aria-hidden="true" />
          ) : (
            <span className={cn('h-1.5 w-1.5 rounded-full', status.dotClass)} aria-hidden="true" />
          )}
          <span>{status.label}</span>
        </span>
        <span className="text-muted-foreground/50">·</span>
        <span
          className="text-muted-foreground tabular-nums"
          aria-label={`Last synced: ${formatLastSynced(repo.last_synced_at)}`}
        >
          {formatLastSynced(repo.last_synced_at)}
        </span>
      </div>

      {/* Error / incomplete readiness reason */}
      {isFailed && (repo.last_sync_error || repo.index_readiness_reason) ? (
        <p
          className="border-l-2 border-l-destructive bg-destructive/6 px-2.5 py-1.5 text-xs text-destructive line-clamp-2 [overflow-wrap:anywhere]"
          title={repo.last_sync_error || repo.index_readiness_reason || undefined}
        >
          {repo.last_sync_error || repo.index_readiness_reason}
        </p>
      ) : !isSyncing &&
        (effectiveIndexStatus === 'EMPTY' || effectiveIndexStatus === 'PARTIAL') &&
        repo.index_readiness_reason ? (
        <p
          className="border-l-2 border-l-amber-500 bg-amber-500/6 px-2.5 py-1.5 text-xs text-amber-700 dark:text-amber-400 line-clamp-2 [overflow-wrap:anywhere]"
          title={repo.index_readiness_reason}
        >
          {repo.index_readiness_reason}
        </p>
      ) : null}

      {/* Inline delete confirmation */}
      {showConfirmDelete && (
        <div
          role="alert"
          className="rounded-md border border-destructive/30 border-l-2 border-l-destructive bg-destructive/6 p-3 text-xs space-y-2"
        >
          <p className="text-foreground font-medium">Disconnect this repository?</p>
          <p className="text-muted-foreground">Removes all indexed files and vector embeddings.</p>
          {deleteError && (
            <p className="text-destructive">{deleteError.message || 'Could not disconnect the repository.'}</p>
          )}
          <div className="flex items-center justify-between gap-2 pt-1">
            <Button size="sm" variant="secondary" onClick={() => setShowConfirmDelete(false)}>
              Cancel
            </Button>
            <Button
              size="sm"
              variant="destructive"
              isLoading={isDeletePending}
              onClick={handleDelete}
            >
              {isDeletePending ? 'Removing…' : 'Disconnect'}
            </Button>
          </div>
        </div>
      )}

      {/* Action footer */}
      <div className="mt-auto flex items-center gap-2 pt-1">
        <Button
          size="sm"
          variant="secondary"
          onClick={() => navigate(`/app/repositories/${repo.id}`)}
          aria-label={`View ${repo.name}`}
          className="flex-1 h-8"
        >
          <FolderOpen className="h-3.5 w-3.5" />
          <span>View</span>
        </Button>

        {isSyncing ? (
          <Button
            size="sm"
            variant="secondary"
            disabled
            aria-label={`Syncing ${repo.name}`}
            className="flex-1 h-8 text-amber-700 dark:text-amber-400"
          >
            <RefreshCw className="h-3.5 w-3.5 animate-spin" />
            <span>Syncing…</span>
          </Button>
        ) : isFailed ? (
          <Button
            size="sm"
            variant="destructive"
            onClick={handleSync}
            aria-label={`Retry sync for ${repo.name}`}
            className="flex-1 h-8"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>Retry Sync</span>
          </Button>
        ) : effectiveIndexStatus === 'EMPTY' || effectiveIndexStatus === 'PARTIAL' ? (
          <Button
            size="sm"
            variant="secondary"
            onClick={handleSync}
            title={statusTooltip}
            aria-label={`Re-sync ${repo.name}`}
            className="flex-1 h-8 border-amber-500/35 text-amber-700 dark:text-amber-300"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>Re-sync</span>
          </Button>
        ) : isNotIndexed ? (
          <Button
            size="sm"
            variant="cta"
            onClick={handleSync}
            aria-label={`Sync ${repo.name}`}
            className="flex-1 h-8"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            <span>Sync Now</span>
          </Button>
        ) : (
          <Button
            size="sm"
            variant="secondary"
            onClick={() => navigate(`/app/repositories/${repo.id}/chat`)}
            aria-label={`Ask about ${repo.name}`}
            className="flex-1 h-8"
          >
            <MessageSquare className="h-3.5 w-3.5" />
            <span>Ask AI</span>
          </Button>
        )}
      </div>
    </article>
  );
});
