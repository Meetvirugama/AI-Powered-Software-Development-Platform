import { Link, useNavigate } from 'react-router-dom';
import { Home, FolderGit2, ArrowLeft } from 'lucide-react';

interface NotFoundProps {
  /** Rendered inside the app shell (sidebar/header present) instead of full screen. */
  embedded?: boolean;
}

export function NotFound({ embedded = false }: NotFoundProps) {
  const navigate = useNavigate();

  function goBack() {
    // history.back() from a deep link would leave the app; fall back to the dashboard.
    if (window.history.length > 1) {
      navigate(-1);
    } else {
      navigate('/app/dashboard', { replace: true });
    }
  }

  return (
    <div
      className={
        embedded
          ? 'flex h-full flex-col items-center justify-center px-4 py-12 text-foreground'
          : 'flex min-h-screen flex-col items-center justify-center bg-background px-4 py-12 text-foreground'
      }
    >
      <div className="w-full max-w-md text-center">
        <div className="mb-4 inline-flex h-14 w-14 items-center justify-center rounded-lg bg-muted border border-border">
          <span className="font-mono text-xl font-bold tracking-tight text-foreground tabular-nums">404</span>
        </div>
        <h1 className="text-2xl font-bold tracking-tight sm:text-3xl">Page not found</h1>
        <p className="mt-2 text-sm text-muted-foreground leading-relaxed">
          The page you are looking for doesn't exist, has been moved, or is temporarily unavailable.
        </p>

        <div className="mt-6 flex flex-col sm:flex-row items-center justify-center gap-3">
          <Link
            to="/app/dashboard"
            className="inline-flex w-full sm:w-auto items-center justify-center gap-2 rounded-md bg-cta px-4 py-2.5 text-xs font-semibold text-cta-foreground hover:brightness-95 transition-[filter,transform] min-h-[40px]"
          >
            <Home className="h-4 w-4" aria-hidden="true" />
            Back to Dashboard
          </Link>
          <Link
            to="/app/repositories"
            className="inline-flex w-full sm:w-auto items-center justify-center gap-2 rounded-md border border-border bg-card px-4 py-2.5 text-xs font-medium text-foreground hover:bg-accent transition-colors min-h-[40px]"
          >
            <FolderGit2 className="h-4 w-4" aria-hidden="true" />
            Repositories
          </Link>
        </div>

        <div className="mt-8 pt-6 border-t border-border/60">
          <button
            type="button"
            onClick={goBack}
            className="inline-flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground transition-colors cursor-pointer"
          >
            <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
            Go back to previous page
          </button>
        </div>
      </div>
    </div>
  );
}

export default NotFound;

