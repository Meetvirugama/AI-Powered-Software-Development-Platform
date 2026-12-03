import { createPortal } from 'react-dom';
import { useParams, Outlet } from 'react-router-dom';
import { useRepository } from '../hooks/useRepositories';
import { useSseConnectionStatus } from '../hooks/useSseConnectionStatus';
import { useRepoHeaderPortal } from '../contexts/RepoHeaderPortalContext';
import { RepoHeaderControls, StudioActivityRail } from '../components/studios/StudioSubNav';
import { StudioLayoutSkeleton } from '../components/shared/Skeletons';
import { ErrorMessage } from '../components/shared/ErrorMessage';

export function RepositoryStudioLayout() {
  const { id } = useParams<{ id: string }>();
  const { isConnected: isSseConnected } = useSseConnectionStatus();
  const portalTarget = useRepoHeaderPortal();

  // Fall back to 20s polling only when SSE is disconnected and a sync is running.
  const { data: repo, isLoading, isError, error, refetch } = useRepository(id, {
    refetchInterval: (query) =>
      isSseConnected ? false : query.state.data?.sync_status === 'SYNCING' ? 20_000 : false,
  });

  if (isLoading) {
    return <StudioLayoutSkeleton />;
  }

  if (isError || !repo) {
    return (
      <div className="flex h-full w-full items-center justify-center p-6">
        <div className="max-w-md w-full">
          <ErrorMessage message={error?.message ?? 'Failed to load repository workspace.'} />
          <button
            onClick={() => refetch()}
            className="mt-3 w-full inline-flex items-center justify-center px-4 py-2 text-xs font-medium rounded-md bg-cta text-cta-foreground hover:opacity-90 transition-opacity cursor-pointer"
          >
            Retry
          </button>
        </div>
      </div>
    );
  }

  const headerControls = <RepoHeaderControls repository={repo} isLoading={isLoading} />;

  return (
    <div className="flex flex-col h-full w-full overflow-hidden bg-background">
      {/* When mounted inside AppLayout, portal repository breadcrumb/branch/sync into the single 48px topbar.
          When rendered standalone in unit tests, render inline as a fallback header row. */}
      {portalTarget ? (
        createPortal(headerControls, portalTarget)
      ) : (
        <header className="h-12 shrink-0 border-b border-border bg-card px-4 flex items-center">
          {headerControls}
        </header>
      )}

      {/* IDE Activity Rail on left (md+) / compact horizontal rail (< md) + studio workspace */}
      <div className="flex flex-1 flex-col md:flex-row min-h-0 overflow-hidden">
        <StudioActivityRail repoId={repo.id} fileCount={repo.file_count} />
        <div className="flex-1 min-w-0 min-h-0 overflow-hidden relative flex flex-col">
          <Outlet key={id} context={{ repository: repo, id }} />
        </div>
      </div>
    </div>
  );
}

export default RepositoryStudioLayout;
