import { useEffect, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { useAuth } from '../hooks/useAuth';
import { LoadingSpinner } from '../components/shared/LoadingSpinner';
import { getSafeRedirectPath } from '../lib/authRedirect';
import { setStoredRefreshToken, setStoredToken } from '../services/api';

function extractTokensFromCallbackUrl(searchParams: URLSearchParams): boolean {
  if (typeof window === 'undefined') return false;
  let accessToken: string | null = null;
  let refreshToken: string | null = null;

  const hash = window.location.hash;
  if (hash) {
    const hashParams = new URLSearchParams(hash.replace(/^#/, ''));
    accessToken = hashParams.get('token') || hashParams.get('access_token');
    refreshToken = hashParams.get('refresh_token');
  }
  if (!accessToken) {
    accessToken = searchParams.get('token') || searchParams.get('access_token');
  }
  if (!refreshToken) {
    refreshToken = searchParams.get('refresh_token');
  }

  if (accessToken) {
    setStoredToken(accessToken);
  }
  if (refreshToken) {
    setStoredRefreshToken(refreshToken);
  }
  return Boolean(accessToken || refreshToken);
}

export function AuthCallback() {
  const [searchParams] = useSearchParams();
  // Persist URL-fragment tokens synchronously BEFORE useAuth() fires GET /auth/me,
  // preventing an unauthenticated /auth/me -> 401 -> clearStoredToken() race condition.
  const [hasCallbackToken] = useState<boolean>(() => extractTokensFromCallbackUrl(searchParams));

  const { isAuthenticated, isLoading, sessionError, retrySessionCheck } = useAuth();
  const navigate = useNavigate();
  const errorParam = searchParams.get('error') || searchParams.get('error_description');

  useEffect(() => {
    if (hasCallbackToken && typeof window !== 'undefined') {
      // Clean URL immediately so tokens are not exposed in the address bar or browser history
      window.history.replaceState(null, '', window.location.pathname);
    }
  }, [hasCallbackToken]);

  useEffect(() => {
    if (errorParam) {
      navigate(`/login?error=${encodeURIComponent(errorParam)}`, { replace: true });
      return;
    }

    if (isLoading) return;

    if (isAuthenticated) {
      let targetPath = '/app/dashboard';
      if (typeof sessionStorage !== 'undefined') {
        const savedRedirect = sessionStorage.getItem('auth_redirect');
        targetPath = getSafeRedirectPath(savedRedirect);
        sessionStorage.removeItem('auth_redirect');
      }
      navigate(targetPath, { replace: true });
    }
  }, [isAuthenticated, isLoading, errorParam, navigate]);

  if (isLoading) {
    return (
      <div className="flex flex-col items-center justify-center min-h-screen gap-3 bg-background text-foreground">
        <LoadingSpinner size="lg" label="Completing GitHub authentication…" />
        <p className="text-xs text-muted-foreground font-mono">Verifying secure session cookie…</p>
      </div>
    );
  }

  if (sessionError) {
    return (
      <div className="flex flex-col items-center justify-center min-h-screen gap-4 bg-background p-6 text-center text-foreground">
        <div className="w-full max-w-sm ci-card-surface p-6 space-y-4">
          <h2 className="text-base font-semibold">Sign in Verification Delayed</h2>
          <p className="text-xs text-muted-foreground leading-relaxed">
            We could not verify your session with GitHub. Please check your network connection and try again.
          </p>
          <div className="flex items-center justify-center gap-3 pt-2">
            <button
              type="button"
              onClick={() => retrySessionCheck()}
              className="rounded-md bg-cta px-4 py-2 text-xs font-semibold text-cta-foreground hover:brightness-95 transition-[filter,transform] cursor-pointer min-h-[38px]"
            >
              Retry Check
            </button>
            <a
              href="/login"
              className="rounded-md border border-border bg-background px-4 py-2 text-xs font-medium text-foreground hover:bg-accent transition-colors min-h-[38px] inline-flex items-center"
            >
              Return to Login
            </a>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="flex flex-col items-center justify-center min-h-screen gap-4 bg-background p-6 text-center text-foreground">
      <div className="w-full max-w-sm rounded-xl border border-border bg-card p-6 shadow-sm space-y-3">
        <h2 className="text-base font-semibold">Authentication incomplete</h2>
        <p className="text-xs text-muted-foreground">Session could not be established. Please try logging in again.</p>
        <a
          href="/login"
          className="inline-block rounded-lg bg-primary px-4 py-2 text-xs font-medium text-primary-foreground hover:bg-primary/90 transition-colors"
        >
          Return to Login
        </a>
      </div>
    </div>
  );
}
