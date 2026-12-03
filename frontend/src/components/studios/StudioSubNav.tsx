import { useEffect, useMemo, useRef, useState } from 'react';
import { NavLink, useParams, Link } from 'react-router-dom';
import { motion } from 'motion/react';
import { Tooltip } from '../ui/Tooltip';
import { useRubberBandScroll } from '../../hooks/useRubberBandScroll';
import {
  FolderGit2,
  MessageSquare,
  TextSearch,
  ShieldAlert,
  FlaskConical,
  FileCheck,
  ListChecks,
  ArrowLeft,
  RefreshCw,
  GitBranch,
  Search,
  ChevronDown,
  Check,
  Lock,
} from 'lucide-react';
import { cn } from '../../lib/utils';
import type { IndexStatus, Repository } from '../../types/api';
import {
  useRepositoryBranches,
  useSwitchRepositoryBranch,
  useSyncRepository,
} from '../../hooks/useRepositories';

interface StudioSubNavProps {
  repository?: Repository;
  isLoading?: boolean;
  onOpenCommandPalette?: () => void;
}

function resolveEffectiveIndexStatus(repository?: Repository): IndexStatus | undefined {
  if (!repository) return undefined;
  if (repository.index_status) return repository.index_status;
  const chunkCount = typeof repository.chunk_count === 'number' ? repository.chunk_count : undefined;
  const fileCount = typeof repository.file_count === 'number' ? repository.file_count : undefined;
  switch (repository.sync_status) {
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

interface RepoHeaderControlsProps {
  repository?: Repository;
  isLoading?: boolean;
  onOpenCommandPalette?: () => void;
}

/**
 * Compact repository breadcrumb, branch switcher, index readiness status, and sync action
 * designed to mount seamlessly inside AppLayout's single 48px header or standalone fallbacks.
 */
export function RepoHeaderControls({
  repository,
  isLoading,
  onOpenCommandPalette,
}: RepoHeaderControlsProps) {
  const { id } = useParams<{ id: string }>();
  const repoId = id ?? repository?.id ?? '';
  const syncMutation = useSyncRepository();
  const switchBranchMutation = useSwitchRepositoryBranch();

  const [isBranchMenuOpen, setIsBranchMenuOpen] = useState(false);
  const [branchSearch, setBranchSearch] = useState('');
  const branchMenuRef = useRef<HTMLDivElement>(null);

  const {
    data: branches = [],
    isLoading: branchesLoading,
    isError: branchesError,
    refetch: refetchBranches,
  } = useRepositoryBranches(repoId || undefined, { enabled: isBranchMenuOpen && Boolean(repoId) });

  const filteredBranches = useMemo(() => {
    const q = branchSearch.trim().toLowerCase();
    if (!q) return branches;
    return branches.filter((b) => b.name.toLowerCase().includes(q));
  }, [branches, branchSearch]);

  useEffect(() => {
    if (!isBranchMenuOpen) return;
    function handleOutsideClick(event: MouseEvent) {
      if (branchMenuRef.current && !branchMenuRef.current.contains(event.target as Node)) {
        setIsBranchMenuOpen(false);
      }
    }
    function handleEscape(event: KeyboardEvent) {
      if (event.key === 'Escape') {
        setIsBranchMenuOpen(false);
      }
    }
    document.addEventListener('mousedown', handleOutsideClick);
    document.addEventListener('keydown', handleEscape);
    return () => {
      document.removeEventListener('mousedown', handleOutsideClick);
      document.removeEventListener('keydown', handleEscape);
    };
  }, [isBranchMenuOpen]);

  const syncStatus = repository?.sync_status;
  const effectiveIndexStatus = resolveEffectiveIndexStatus(repository);
  const isSyncing = syncStatus === 'SYNCING' || syncMutation.isPending || switchBranchMutation.isPending;

  const repoName = repository?.name ?? repository?.full_name?.split('/')[1] ?? (isLoading ? 'Loading...' : 'Repository');
  const repoOrg = repository?.full_name?.split('/')[0] ?? '';

  function handleSelectBranch(branchName: string) {
    setIsBranchMenuOpen(false);
    setBranchSearch('');
    if (!repoId || branchName === repository?.default_branch) return;
    switchBranchMutation.mutate({ id: repoId, branch: branchName });
  }

  return (
    <div className="flex w-full min-w-0 items-center justify-between gap-2 select-none">
      {/* Left: Back arrow, repo slug, branch selector */}
      <div className="flex items-center gap-1.5 sm:gap-2 min-w-0 flex-1">
        <Link
          to="/app/repositories"
          className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-muted-foreground hover:text-foreground hover:bg-accent transition-colors"
          title="Back to all repositories"
          aria-label="Back to repositories"
        >
          <ArrowLeft className="h-3.5 w-3.5" />
        </Link>

        <div className="flex items-center gap-1 min-w-0 shrink-0 text-[13px] font-medium">
          {repoOrg && (
            <>
              <span className="hidden sm:inline text-muted-foreground truncate">{repoOrg}</span>
              <span className="hidden sm:inline text-muted-foreground/60">/</span>
            </>
          )}
          <span className="text-foreground font-semibold truncate max-w-[38vw] sm:max-w-[200px]">
            {repoName}
          </span>
        </div>

        {repository?.default_branch && (
          <div ref={branchMenuRef} className="relative min-w-0">
            <button
              type="button"
              onClick={() => setIsBranchMenuOpen((prev) => !prev)}
              disabled={switchBranchMutation.isPending}
              aria-haspopup="listbox"
              aria-expanded={isBranchMenuOpen}
              aria-label={`Switch branch (current: ${repository.default_branch})`}
              title="Switch active repository branch"
              className="inline-flex h-7 items-center gap-1 px-2 rounded-md bg-background hover:bg-accent text-[11px] font-mono text-muted-foreground hover:text-foreground border border-border transition-colors cursor-pointer disabled:opacity-60"
            >
              {switchBranchMutation.isPending ? (
                <RefreshCw className="h-3 w-3 animate-spin" />
              ) : (
                <GitBranch className="h-3 w-3" />
              )}
              <span className="max-w-[56px] sm:max-w-[140px] truncate">{repository.default_branch}</span>
              <ChevronDown className="h-3 w-3 opacity-70" />
            </button>

            {isBranchMenuOpen && (
              <div
                role="listbox"
                aria-label="Repository branches"
                className="absolute left-0 mt-1.5 w-64 rounded-lg border border-border bg-popover shadow-xl z-50 overflow-hidden"
              >
                <div className="px-3 py-2 border-b border-border flex items-center justify-between">
                  <span className="text-[11px] font-semibold text-foreground">Switch branch</span>
                  <span className="text-[10px] text-muted-foreground">Re-indexes workspace</span>
                </div>

                {branches.length > 6 && (
                  <div className="p-2 border-b border-border">
                    <input
                      type="search"
                      value={branchSearch}
                      onChange={(e) => setBranchSearch(e.target.value)}
                      placeholder="Filter branches…"
                      aria-label="Filter branches"
                      autoFocus
                      className="w-full rounded-md border border-border bg-background px-2.5 py-1 text-base sm:text-xs text-foreground placeholder:text-muted-foreground focus:outline-none focus:ring-2 focus:ring-ring"
                    />
                  </div>
                )}

                {switchBranchMutation.isError && (
                  <div className="px-3 py-2 text-[11px] text-destructive bg-destructive/8 border-b border-destructive/20">
                    {switchBranchMutation.error?.message || 'Failed to switch branch.'}
                  </div>
                )}

                <div className="max-h-60 overflow-y-auto py-1">
                  {branchesLoading ? (
                    <div className="flex items-center gap-2 px-3 py-3 text-xs text-muted-foreground">
                      <RefreshCw className="h-3.5 w-3.5 animate-spin" />
                      <span>Loading branches…</span>
                    </div>
                  ) : branchesError ? (
                    <div className="px-3 py-2.5 space-y-2 text-xs text-muted-foreground">
                      <p>Could not fetch branches from GitHub.</p>
                      <button
                        type="button"
                        onClick={() => refetchBranches()}
                        className="inline-flex items-center gap-1 text-foreground hover:underline font-medium cursor-pointer"
                      >
                        <RefreshCw className="h-3 w-3" />
                        Retry
                      </button>
                    </div>
                  ) : filteredBranches.length === 0 ? (
                    <div className="px-3 py-3 text-xs text-muted-foreground">
                      No matching branches found.
                    </div>
                  ) : (
                    filteredBranches.map((branch) => {
                      const isCurrent = branch.name === repository.default_branch;
                      return (
                        <button
                          key={branch.name}
                          type="button"
                          role="option"
                          aria-selected={isCurrent}
                          onClick={() => handleSelectBranch(branch.name)}
                          className={cn(
                            'w-full flex items-center justify-between gap-2 px-3 py-1.5 text-left text-xs transition-colors cursor-pointer',
                            isCurrent
                              ? 'bg-accent text-foreground font-medium'
                              : 'text-foreground hover:bg-accent/60',
                          )}
                        >
                          <span className="flex items-center gap-1.5 min-w-0 font-mono">
                            <Check
                              className={cn(
                                'h-3.5 w-3.5 shrink-0',
                                isCurrent ? 'opacity-100 text-emerald-500' : 'opacity-0',
                              )}
                            />
                            <span className="truncate">{branch.name}</span>
                          </span>
                          {branch.protected && (
                            <Lock
                              className="h-3 w-3 shrink-0 text-muted-foreground"
                              aria-label="Protected branch"
                            />
                          )}
                        </button>
                      );
                    })
                  )}
                </div>
              </div>
            )}
          </div>
        )}
      </div>

      {/* Right: Optional standalone Cmd-K, understated status indicator, Sync button */}
      <div className="flex items-center gap-2 shrink-0">
        {onOpenCommandPalette && (
          <button
            type="button"
            onClick={onOpenCommandPalette}
            className="hidden sm:inline-flex h-7 items-center gap-2 px-2.5 text-xs text-muted-foreground bg-background hover:bg-accent hover:text-foreground border border-border rounded-md transition-colors cursor-pointer"
            title="Open Command Palette (Cmd/Ctrl + K)"
          >
            <Search className="h-3.5 w-3.5" />
            <span className="text-[11px]">Jump to...</span>
            <kbd className="inline-flex items-center px-1 rounded bg-muted text-[10px] font-mono border border-border text-muted-foreground">
              ⌘K
            </kbd>
          </button>
        )}

        {isSyncing ? (
          <span
            className="inline-flex items-center gap-1.5 px-2 text-xs text-amber-600 dark:text-amber-400 font-medium"
            title="Repository synchronization in progress"
          >
            <RefreshCw className="h-3.5 w-3.5 animate-spin" />
            <span className="hidden sm:inline">Syncing…</span>
          </span>
        ) : effectiveIndexStatus === 'READY' ? (
          <div className="flex items-center gap-2">
            <span
              className="hidden lg:inline-flex items-center gap-1.5 text-[11px] font-medium text-muted-foreground"
              title={repository?.index_readiness_reason ?? 'Repository index is ready for AI retrieval.'}
            >
              <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" aria-hidden="true" />
              <span>Indexed</span>
            </span>
            <button
              type="button"
              onClick={() => syncMutation.mutate(repoId)}
              className="inline-flex h-7 items-center gap-1.5 px-2.5 text-xs font-medium rounded-md border border-border bg-background hover:bg-accent text-foreground transition-colors cursor-pointer"
              title="Trigger repository re-index"
              aria-label="Re-index repository"
            >
              <RefreshCw className="h-3 w-3" />
              <span className="hidden sm:inline">Sync</span>
            </button>
          </div>
        ) : effectiveIndexStatus === 'EMPTY' || effectiveIndexStatus === 'PARTIAL' ? (
          <div className="flex items-center gap-2">
            <span
              className="hidden sm:inline-flex items-center gap-1.5 text-[11px] font-medium text-amber-600 dark:text-amber-400 max-w-[220px]"
              title={
                repository?.index_readiness_reason ??
                (effectiveIndexStatus === 'EMPTY'
                  ? 'Repository has 0 persisted code chunks and requires re-indexing.'
                  : 'Repository is partially indexed; some files lack chunks.')
              }
            >
              <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-amber-500" aria-hidden="true" />
              <span className="truncate">
                {effectiveIndexStatus === 'EMPTY' ? 'Empty Index' : 'Partial Index'}
              </span>
            </span>
            <button
              type="button"
              onClick={() => syncMutation.mutate({ id: repoId, force: true })}
              className="inline-flex h-7 items-center gap-1.5 px-2.5 text-xs font-medium rounded-md border border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300 hover:bg-amber-500/20 transition-colors cursor-pointer"
              title={repository?.index_readiness_reason ?? 'Force re-index repository'}
              aria-label="Force re-index repository"
            >
              <RefreshCw className="h-3 w-3" />
              <span className="hidden sm:inline">Sync</span>
            </button>
          </div>
        ) : effectiveIndexStatus === 'FAILED' ? (
          <div className="flex items-center gap-2">
            <span
              className="hidden sm:inline-flex items-center gap-1.5 text-[11px] font-medium text-destructive max-w-[240px]"
              title={
                repository?.last_sync_error ??
                repository?.index_readiness_reason ??
                'The last synchronization failed.'
              }
            >
              <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-destructive" aria-hidden="true" />
              <span className="truncate">
                {repository?.last_sync_error
                  ? `Failed: ${repository.last_sync_error}`
                  : repository?.index_readiness_reason
                  ? `Failed: ${repository.index_readiness_reason}`
                  : 'Failed'}
              </span>
            </span>
            <button
              type="button"
              onClick={() => syncMutation.mutate({ id: repoId, force: true })}
              className="inline-flex h-7 items-center gap-1.5 px-2.5 text-xs font-medium rounded-md bg-destructive text-destructive-foreground hover:bg-destructive/90 transition-colors cursor-pointer"
              title="Retry repository sync"
              aria-label="Retry sync"
            >
              <RefreshCw className="h-3 w-3" />
              <span>Retry</span>
            </button>
          </div>
        ) : (
          <div className="flex items-center gap-2">
            {effectiveIndexStatus === 'NOT_INDEXED' && (
              <span
                className="hidden sm:inline-flex items-center gap-1.5 text-[11px] font-medium text-muted-foreground"
                title={repository?.index_readiness_reason ?? 'Repository has not been indexed yet.'}
              >
                <span className="h-1.5 w-1.5 rounded-full bg-muted-foreground/60" aria-hidden="true" />
                <span>Not Indexed</span>
              </span>
            )}
            <button
              type="button"
              onClick={() => syncMutation.mutate(repoId)}
              className="inline-flex h-7 items-center gap-1.5 px-2.5 text-xs font-medium rounded-md bg-cta text-cta-foreground hover:opacity-90 transition-opacity cursor-pointer"
              title={repository?.index_readiness_reason ?? 'Start repository indexing'}
            >
              <RefreshCw className="h-3 w-3" />
              <span>Sync</span>
            </button>
          </div>
        )}
      </div>
    </div>
  );
}

interface StudioActivityRailProps {
  repoId: string;
  fileCount?: number;
}

/**
 * IDE Activity Rail: vertical 48px icon rail on md+ viewports recovering vertical code height,
 * paired with a horizontal touch-safe rail on compact mobile viewports.
 */
export function StudioActivityRail({ repoId, fileCount }: StudioActivityRailProps) {
  const { containerRef: railRef, x: railX } = useRubberBandScroll<HTMLElement>();
  const navItems = [
    {
      to: `/app/repositories/${repoId}`,
      end: true,
      label: 'Explorer',
      icon: FolderGit2,
      title: fileCount ? `Explorer (${fileCount} files)` : 'Explorer',
    },
    { to: `/app/repositories/${repoId}/chat`, end: false, label: 'Chat', icon: MessageSquare, title: 'Chat Studio' },
    { to: `/app/repositories/${repoId}/explain`, end: false, label: 'Explain', icon: TextSearch, title: 'Explain Studio' },
    { to: `/app/repositories/${repoId}/bugs`, end: false, label: 'Bug Hunter', icon: ShieldAlert, title: 'Bug Hunter' },
    { to: `/app/repositories/${repoId}/tests`, end: false, label: 'Test Studio', icon: FlaskConical, title: 'Test Studio' },
    { to: `/app/repositories/${repoId}/review`, end: false, label: 'Code Review', icon: FileCheck, title: 'Code Review Studio' },
    { to: `/app/repositories/${repoId}/tasks`, end: false, label: 'Task Planner', icon: ListChecks, title: 'Task Planner' },
  ];

  return (
    <motion.nav
      ref={railRef}
      style={{ x: railX }}
      aria-label="Repository studios"
      className="flex md:flex-col shrink-0 items-center md:w-12 border-b md:border-b-0 md:border-r border-border bg-card/60 px-2 md:px-0 py-1 md:py-2.5 gap-1 overflow-x-auto md:overflow-x-visible no-scrollbar"
    >
      {navItems.map((item) => {
        const Icon = item.icon;
        return (
          <Tooltip key={item.to} content={item.title} side="right" className="shrink-0">
            <NavLink
              to={item.to}
              end={item.end}
              aria-label={item.label}
              className={({ isActive }) =>
                cn(
                  'relative flex shrink-0 items-center justify-center gap-1.5 rounded-md transition-colors',
                  'min-h-[38px] px-2.5 md:px-0 md:h-9 md:w-9',
                  isActive
                    ? 'bg-accent text-foreground'
                    : 'text-muted-foreground hover:text-foreground hover:bg-accent/55'
                )
              }
            >
              {({ isActive }) => (
                <>
                  {isActive && (
                    <span
                      aria-hidden="true"
                      className="hidden md:block absolute -left-[6px] top-1.5 bottom-1.5 w-[2px] rounded-r bg-ring"
                    />
                  )}
                  <Icon className="h-[17px] w-[17px] shrink-0" />
                  <span className="md:hidden text-xs font-medium whitespace-nowrap">{item.label}</span>
                </>
              )}
            </NavLink>
          </Tooltip>
        );
      })}
    </motion.nav>
  );
}

/**
 * Standalone backward-compatible studio navigation header used by direct tests and fallback mounts.
 */
export function StudioSubNav({ repository, isLoading, onOpenCommandPalette }: StudioSubNavProps) {
  const { id } = useParams<{ id: string }>();
  const repoId = id ?? repository?.id ?? '';

  return (
    <header className="flex-shrink-0 bg-card border-b border-border z-10 select-none">
      <div className="h-12 px-4 flex items-center">
        <RepoHeaderControls
          repository={repository}
          isLoading={isLoading}
          onOpenCommandPalette={onOpenCommandPalette}
        />
      </div>
      <div className="border-t border-border/60">
        <StudioActivityRail repoId={repoId} fileCount={repository?.file_count} />
      </div>
    </header>
  );
}
