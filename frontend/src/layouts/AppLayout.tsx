import { Suspense, useEffect, useState, type ReactNode } from 'react';
import { Outlet, NavLink, useNavigate, useLocation, matchPath } from 'react-router-dom';
import { MotionConfig } from 'motion/react';
import { useAppStore } from '../stores/useAppStore';
import { useAuth } from '../hooks/useAuth';
import { useRealtimeRepositories } from '../hooks/useRealtimeRepositories';
import { RepoHeaderPortalContext } from '../contexts/RepoHeaderPortalContext';
import { ErrorBoundary } from '../components/shared/ErrorBoundary';
import { BrandMark } from '../components/shared/BrandMark';
import { LoadingSpinner } from '../components/shared/LoadingSpinner';
import { ThemeToggle } from '../components/shared/ThemeToggle';
import { Tooltip } from '../components/ui/Tooltip';
import { CommandPalette } from '../components/studios/CommandPalette';
import {
  PanelLeft,
  LayoutDashboard,
  FolderGit2,
  LogOut,
  ListTodo,
  Wrench,
  Search,
  Menu,
  X,
} from 'lucide-react';
import { cn } from '../lib/utils';

function getSectionTitle(pathname: string): string {
  if (pathname.startsWith('/app/dashboard')) return 'Dashboard';
  if (pathname.startsWith('/app/repositories/')) return 'Repository';
  if (pathname.startsWith('/app/repositories')) return 'Repositories';
  if (pathname.startsWith('/app/tasks/new')) return 'New Task';
  if (pathname.startsWith('/app/tasks')) return 'Tasks';
  if (pathname.startsWith('/app/tools')) return 'Tools & MCP';
  return 'Workspace';
}

export function AppLayout() {
  const sidebarOpen = useAppStore((state) => state.sidebarOpen);
  const toggleSidebar = useAppStore((state) => state.toggleSidebar);
  const mobileNavOpen = useAppStore((state) => state.mobileNavOpen);
  const setMobileNavOpen = useAppStore((state) => state.setMobileNavOpen);
  const toggleMobileNav = useAppStore((state) => state.toggleMobileNav);
  const commandPaletteOpen = useAppStore((state) => state.commandPaletteOpen);
  const setCommandPaletteOpen = useAppStore((state) => state.setCommandPaletteOpen);
  const toggleCommandPalette = useAppStore((state) => state.toggleCommandPalette);
  const { user, logout } = useAuth();
  // The MCP tool catalog requires at least DEVELOPER on the backend; viewers would only get 403s there.
  const canSeeTools = user?.role !== 'viewer';
  const navigate = useNavigate();
  const location = useLocation();
  const [repoHeaderEl, setRepoHeaderEl] = useState<HTMLDivElement | null>(null);

  // Maintain the SSE connection for the duration of the authenticated session.
  useRealtimeRepositories();

  // Repository workspace (and its id) — used for portal chrome consolidation and repo-aware palette.
  const repoMatch = matchPath({ path: '/app/repositories/:id/*' }, location.pathname);
  const activeRepoId = repoMatch?.params.id;
  const isRepositoryWorkspace = Boolean(activeRepoId);
  const sectionTitle = getSectionTitle(location.pathname);

  // Global Ctrl/Cmd+K: command-based navigation from every page, not only inside a repository.
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && !e.altKey && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        toggleCommandPalette();
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [toggleCommandPalette]);

  // Close the palette and mobile drawer whenever the route changes (e.g. browser back button).
  useEffect(() => {
    setCommandPaletteOpen(false);
    setMobileNavOpen(false);
  }, [location.pathname, setCommandPaletteOpen, setMobileNavOpen]);

  // Close the mobile drawer on Escape (CommandPalette takes precedence if open).
  useEffect(() => {
    if (!mobileNavOpen || commandPaletteOpen) return;
    const handleEscape = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        setMobileNavOpen(false);
      }
    };
    window.addEventListener('keydown', handleEscape);
    return () => window.removeEventListener('keydown', handleEscape);
  }, [mobileNavOpen, commandPaletteOpen, setMobileNavOpen]);

  async function handleLogout() {
    try {
      await logout();
    } finally {
      navigate('/login', { replace: true });
    }
  }

  return (
    <MotionConfig reducedMotion="user">
    <div className="flex h-dvh overflow-hidden bg-background text-foreground">
      {/* Mobile backdrop */}
      {mobileNavOpen && (
        <div
          data-testid="mobile-nav-backdrop"
          aria-hidden="true"
          onClick={() => setMobileNavOpen(false)}
          className="fixed inset-0 z-30 bg-black/50 backdrop-blur-[1px] md:hidden"
        />
      )}

      {/* Primary navigation sidebar */}
      <aside
        id="app-sidebar"
        aria-label="Sidebar navigation"
        className={cn(
          'fixed inset-y-0 left-0 z-40 flex flex-col flex-shrink-0 w-56 bg-card border-r border-border transition-[transform,width] duration-200 ease-[cubic-bezier(0.22,1,0.36,1)]',
          'md:relative md:inset-auto md:z-20 md:translate-x-0',
          mobileNavOpen ? 'translate-x-0 shadow-xl md:shadow-none' : '-translate-x-full',
          sidebarOpen ? 'md:w-56' : 'md:w-14'
        )}
      >
        <div
          className={cn(
            'h-12 flex items-center justify-between px-3 border-b border-border gap-2',
            !sidebarOpen && 'md:justify-center md:px-2'
          )}
        >
          <div className="flex items-center gap-2.5 min-w-0">
            <BrandMark />
            <span
              className={cn(
                'font-semibold text-[13px] text-foreground tracking-tight truncate',
                !sidebarOpen && 'md:hidden'
              )}
            >
              MoonLit
            </span>
          </div>
          <button
            type="button"
            onClick={() => setMobileNavOpen(false)}
            aria-label="Close navigation menu"
            className="md:hidden p-1.5 rounded-md text-muted-foreground hover:text-foreground hover:bg-accent transition-colors cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <nav className="flex-1 overflow-y-auto py-2.5 px-2 space-y-0.5" aria-label="Primary">
          <SidebarLink
            to="/app/dashboard"
            icon={<LayoutDashboard className="h-4 w-4 flex-shrink-0" />}
            label="Dashboard"
            collapsed={!sidebarOpen}
            onNavigate={() => setMobileNavOpen(false)}
          />
          <SidebarLink
            to="/app/repositories"
            icon={<FolderGit2 className="h-4 w-4 flex-shrink-0" />}
            label="Repositories"
            collapsed={!sidebarOpen}
            onNavigate={() => setMobileNavOpen(false)}
          />
          <SidebarLink
            to="/app/tasks"
            icon={<ListTodo className="h-4 w-4 flex-shrink-0" />}
            label="Tasks"
            collapsed={!sidebarOpen}
            onNavigate={() => setMobileNavOpen(false)}
          />
          {canSeeTools && (
            <SidebarLink
              to="/app/tools"
              icon={<Wrench className="h-4 w-4 flex-shrink-0" />}
              label="Tools & MCP"
              collapsed={!sidebarOpen}
              onNavigate={() => setMobileNavOpen(false)}
            />
          )}
        </nav>

        <div
          className={cn(
            'p-2.5 border-t border-border flex items-center gap-2.5',
            !sidebarOpen && 'md:justify-center md:px-2'
          )}
        >
          <div
            title={!sidebarOpen ? (user?.login ?? 'Developer') : undefined}
            className="h-7 w-7 rounded-md bg-muted border border-border text-foreground flex items-center justify-center text-xs font-mono font-medium shrink-0"
          >
            {user?.login ? user.login[0].toUpperCase() : 'U'}
          </div>
          <div className={cn('min-w-0 flex-1', !sidebarOpen && 'md:hidden')}>
            <p className="text-xs font-medium text-foreground truncate">{user?.login ?? 'Developer'}</p>
            <p className="text-[11px] text-muted-foreground truncate">GitHub</p>
          </div>
        </div>
      </aside>

      {/* Main viewport column */}
      <div className="flex flex-1 flex-col overflow-hidden min-w-0">
        {/* Single consolidated 48px top header bar */}
        <header className="h-12 flex-shrink-0 bg-card border-b border-border flex items-center gap-2 px-3 sm:px-4">
          <button
            type="button"
            onClick={toggleMobileNav}
            aria-label="Toggle navigation menu"
            aria-expanded={mobileNavOpen}
            aria-controls="app-sidebar"
            className="md:hidden inline-flex h-8 w-8 items-center justify-center rounded-md text-muted-foreground hover:text-foreground hover:bg-accent transition-colors cursor-pointer shrink-0"
          >
            <Menu className="w-4 h-4" />
          </button>

          <button
            type="button"
            onClick={toggleSidebar}
            aria-label={sidebarOpen ? 'Collapse sidebar' : 'Expand sidebar'}
            aria-expanded={sidebarOpen}
            aria-controls="app-sidebar"
            className="hidden md:inline-flex h-8 w-8 items-center justify-center rounded-md text-muted-foreground hover:text-foreground hover:bg-accent transition-colors cursor-pointer shrink-0"
          >
            <PanelLeft className="w-4 h-4" />
          </button>

          {isRepositoryWorkspace ? (
            <div ref={setRepoHeaderEl} className="flex flex-1 min-w-0 items-center" />
          ) : (
            <span className="text-xs font-medium text-muted-foreground truncate flex-1">
              {sectionTitle}
            </span>
          )}

          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              onClick={() => {
                setMobileNavOpen(false);
                setCommandPaletteOpen(true);
              }}
              title="Open Command Palette (Ctrl/Cmd + K)"
              aria-label="Open command palette"
              className="inline-flex items-center justify-center gap-2 h-8 w-8 sm:w-auto sm:px-2.5 text-[13px] rounded-md border border-border bg-background/70 text-muted-foreground hover:text-foreground hover:bg-accent transition-colors cursor-pointer"
            >
              <Search className="w-3.5 h-3.5" />
              <span className="hidden md:inline">Search…</span>
              <kbd className="hidden sm:inline font-mono text-[11px] px-1 py-0.5 rounded bg-muted text-muted-foreground leading-none">
                ⌘K
              </kbd>
            </button>

            <ThemeToggle />

            {!sidebarOpen && !isRepositoryWorkspace && user?.login && (
              <span className="text-[13px] text-muted-foreground font-mono hidden md:inline px-1">
                {user.login}
              </span>
            )}

            <button
              type="button"
              onClick={handleLogout}
              aria-label="Sign out"
              title="Sign out"
              className="inline-flex items-center justify-center gap-1.5 h-8 w-8 sm:w-auto sm:px-2 text-[13px] rounded-md text-muted-foreground hover:text-foreground hover:bg-accent transition-colors cursor-pointer"
            >
              <LogOut className="w-3.5 h-3.5" />
              <span className="hidden sm:inline">Sign out</span>
            </button>
          </div>
        </header>

        {/* Content area */}
        <main className="flex-1 bg-background min-w-0 overflow-hidden flex flex-col h-full">
          <RepoHeaderPortalContext.Provider value={repoHeaderEl}>
            <ErrorBoundary resetKeys={[location.pathname]}>
              <Suspense
                fallback={
                  <div className="flex h-full w-full items-center justify-center">
                    <LoadingSpinner size="lg" label="Loading page..." />
                  </div>
                }
              >
                {isRepositoryWorkspace ? (
                  <div className="h-full flex flex-col min-h-0 overflow-hidden">
                    <Outlet />
                  </div>
                ) : (
                  <div className="h-full flex flex-col min-h-0 max-w-6xl w-full mx-auto px-4 py-5 sm:px-8 sm:py-6 overflow-hidden">
                    <Outlet />
                  </div>
                )}
              </Suspense>
            </ErrorBoundary>
          </RepoHeaderPortalContext.Provider>
        </main>
      </div>

      <CommandPalette
        repoId={activeRepoId}
        isOpen={commandPaletteOpen}
        onClose={() => setCommandPaletteOpen(false)}
      />
    </div>
    </MotionConfig>
  );
}

interface SidebarLinkProps {
  to: string;
  icon: ReactNode;
  label: string;
  collapsed: boolean;
  onNavigate?: () => void;
}

function SidebarLink({ to, icon, label, collapsed, onNavigate }: SidebarLinkProps) {
  return (
    <Tooltip content={label} side="right" disabled={!collapsed} className="w-full">
      <NavLink
        to={to}
        aria-label={label}
        onClick={onNavigate}
        className={({ isActive }) =>
          cn(
            'relative flex w-full items-center gap-2.5 rounded-md px-2.5 py-2 text-[13px] font-medium transition-colors cursor-pointer',
            collapsed && 'md:justify-center md:px-0',
            isActive
              ? 'bg-accent text-foreground'
              : 'text-muted-foreground hover:text-foreground hover:bg-accent/55'
          )
        }
      >
        {icon}
        <span className={cn('truncate', collapsed && 'md:hidden')}>{label}</span>
      </NavLink>
    </Tooltip>
  );
}
