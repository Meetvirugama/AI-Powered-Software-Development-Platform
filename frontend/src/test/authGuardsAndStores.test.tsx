import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter, Routes, Route, useLocation } from 'react-router-dom';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { ProtectedRoute } from '../layouts/ProtectedRoute';
import { AuthCallback } from '../pages/AuthCallback';
import { getCurrentUser, logout, devLogin } from '../services/auth';
import {
  getStoredToken,
  getStoredRefreshToken,
  setStoredRefreshToken,
  clearStoredToken,
} from '../services/api';
import { useAuthStore } from '../stores/useAuthStore';
import { useSyncProgressStore } from '../stores/useSyncProgressStore';

const mockUseAuth = vi.fn();
vi.mock('../hooks/useAuth', () => ({
  useAuth: () => mockUseAuth(),
}));

function LocationEcho() {
  const loc = useLocation();
  return <div data-testid="location-echo">{`${loc.pathname}${loc.search}`}</div>;
}

function createMemoryStorage(): Storage {
  const store = new Map<string, string>();
  return {
    get length() {
      return store.size;
    },
    clear: () => store.clear(),
    getItem: (key: string) => (store.has(key) ? store.get(key)! : null),
    key: (index: number) => Array.from(store.keys())[index] ?? null,
    removeItem: (key: string) => {
      store.delete(key);
    },
    setItem: (key: string, value: string) => {
      store.set(key, String(value));
    },
  };
}

describe('Auth Guards, Auth Service & Zustand Stores', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('localStorage', createMemoryStorage());
    clearStoredToken();
    sessionStorage.clear();
    localStorage.clear();
    useAuthStore.getState().clearUser();
    useSyncProgressStore.setState({ progressByRepo: {} });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    window.history.replaceState(null, '', '/');
  });

  describe('ProtectedRoute', () => {
    it('renders loading spinner while verifying session', () => {
      mockUseAuth.mockReturnValue({
        isAuthenticated: false,
        isLoading: true,
        sessionError: false,
        retrySessionCheck: vi.fn(),
      });

      render(
        <MemoryRouter initialEntries={['/app/dashboard']}>
          <Routes>
            <Route element={<ProtectedRoute />}>
              <Route path="/app/dashboard" element={<div>Protected Content</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      );

      expect(screen.getByText('Verifying session…')).toBeInTheDocument();
      expect(screen.queryByText('Protected Content')).not.toBeInTheDocument();
    });

    it('renders session verification error panel when unauthenticated and retries on click', () => {
      const retry = vi.fn();
      mockUseAuth.mockReturnValue({
        isAuthenticated: false,
        isLoading: false,
        sessionError: true,
        retrySessionCheck: retry,
      });

      render(
        <MemoryRouter initialEntries={['/app/tasks']}>
          <Routes>
            <Route element={<ProtectedRoute />}>
              <Route path="/app/tasks" element={<div>Tasks</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      );

      expect(screen.getByText('Session Verification Failed')).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Retry Connection' }));
      expect(retry).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('link', { name: 'Sign In Again' })).toHaveAttribute('href', '/login');
    });

    it('renders outlet even when sessionError is true if user is already authenticated', () => {
      mockUseAuth.mockReturnValue({
        isAuthenticated: true,
        isLoading: false,
        sessionError: true,
        retrySessionCheck: vi.fn(),
      });

      render(
        <MemoryRouter initialEntries={['/app/dashboard']}>
          <Routes>
            <Route element={<ProtectedRoute />}>
              <Route path="/app/dashboard" element={<div>Protected Content</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      );

      expect(screen.getByText('Protected Content')).toBeInTheDocument();
      expect(screen.queryByText('Session Verification Failed')).not.toBeInTheDocument();
    });

    it('stores /app redirect path (with search) and redirects unauthenticated user to /login', () => {
      mockUseAuth.mockReturnValue({
        isAuthenticated: false,
        isLoading: false,
        sessionError: false,
        retrySessionCheck: vi.fn(),
      });

      render(
        <MemoryRouter initialEntries={['/app/tasks?tab=active']}>
          <Routes>
            <Route element={<ProtectedRoute />}>
              <Route path="/app/tasks" element={<div>Tasks</div>} />
            </Route>
            <Route path="/login" element={<div>Login Page</div>} />
          </Routes>
        </MemoryRouter>
      );

      expect(screen.getByText('Login Page')).toBeInTheDocument();
      expect(sessionStorage.getItem('auth_redirect')).toBe('/app/tasks?tab=active');
    });

    it('does not save non-/app path into sessionStorage on redirect', () => {
      mockUseAuth.mockReturnValue({
        isAuthenticated: false,
        isLoading: false,
        sessionError: false,
        retrySessionCheck: vi.fn(),
      });

      render(
        <MemoryRouter initialEntries={['/other/place']}>
          <Routes>
            <Route element={<ProtectedRoute />}>
              <Route path="/other/place" element={<div>Other</div>} />
            </Route>
            <Route path="/login" element={<div>Login Page</div>} />
          </Routes>
        </MemoryRouter>
      );

      expect(screen.getByText('Login Page')).toBeInTheDocument();
      expect(sessionStorage.getItem('auth_redirect')).toBeNull();
    });

    it('redirects cleanly when sessionStorage is undefined', () => {
      vi.stubGlobal('sessionStorage', undefined);
      mockUseAuth.mockReturnValue({
        isAuthenticated: false,
        isLoading: false,
        sessionError: false,
        retrySessionCheck: vi.fn(),
      });

      render(
        <MemoryRouter initialEntries={['/app/dashboard']}>
          <Routes>
            <Route element={<ProtectedRoute />}>
              <Route path="/app/dashboard" element={<div>Protected Content</div>} />
            </Route>
            <Route path="/login" element={<div>Login Page</div>} />
          </Routes>
        </MemoryRouter>
      );

      expect(screen.getByText('Login Page')).toBeInTheDocument();
    });

    it('renders outlet children when authenticated', () => {
      mockUseAuth.mockReturnValue({
        isAuthenticated: true,
        isLoading: false,
        sessionError: false,
        retrySessionCheck: vi.fn(),
      });

      render(
        <MemoryRouter initialEntries={['/app/dashboard']}>
          <Routes>
            <Route element={<ProtectedRoute />}>
              <Route path="/app/dashboard" element={<div>Protected Content</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      );

      expect(screen.getByText('Protected Content')).toBeInTheDocument();
    });
  });

  describe('AuthCallback', () => {
    it('extracts hash token and refresh_token synchronously before useAuth and scrubs URL', () => {
      let tokenSeenByUseAuth: string | null = null;
      let refreshSeenByUseAuth: string | null = null;
      mockUseAuth.mockImplementation(() => {
        tokenSeenByUseAuth = getStoredToken();
        refreshSeenByUseAuth = getStoredRefreshToken();
        return {
          isAuthenticated: false,
          isLoading: true,
          sessionError: false,
          retrySessionCheck: vi.fn(),
        };
      });

      window.history.replaceState(null, '', '/auth/callback#token=hash-jwt-123&refresh_token=hash-rt-456');

      render(
        <MemoryRouter initialEntries={['/auth/callback']}>
          <Routes>
            <Route path="/auth/callback" element={<AuthCallback />} />
          </Routes>
        </MemoryRouter>
      );

      expect(tokenSeenByUseAuth).toBe('hash-jwt-123');
      expect(refreshSeenByUseAuth).toBe('hash-rt-456');
      expect(getStoredToken()).toBe('hash-jwt-123');
      expect(getStoredRefreshToken()).toBe('hash-rt-456');
      expect(window.location.hash).toBe('');
      expect(window.location.pathname).toBe('/auth/callback');
      expect(screen.getByText('Completing GitHub authentication…')).toBeInTheDocument();
    });

    it('extracts access_token from hash and falls back to query refresh_token', () => {
      mockUseAuth.mockReturnValue({
        isAuthenticated: false,
        isLoading: true,
        sessionError: false,
        retrySessionCheck: vi.fn(),
      });

      window.history.replaceState(null, '', '/auth/callback#access_token=hash-access-789');

      render(
        <MemoryRouter initialEntries={['/auth/callback?refresh_token=query-rt-111&token=ignored-query']}>
          <Routes>
            <Route path="/auth/callback" element={<AuthCallback />} />
          </Routes>
        </MemoryRouter>
      );

      expect(getStoredToken()).toBe('hash-access-789');
      expect(getStoredRefreshToken()).toBe('query-rt-111');
      expect(window.location.hash).toBe('');
    });

    it('extracts query token and access_token when hash is absent', () => {
      mockUseAuth.mockReturnValue({
        isAuthenticated: false,
        isLoading: true,
        sessionError: false,
        retrySessionCheck: vi.fn(),
      });

      window.history.replaceState(null, '', '/auth/callback?token=query-tok-1');
      const { unmount } = render(
        <MemoryRouter initialEntries={['/auth/callback?token=query-tok-1']}>
          <Routes>
            <Route path="/auth/callback" element={<AuthCallback />} />
          </Routes>
        </MemoryRouter>
      );
      expect(getStoredToken()).toBe('query-tok-1');
      expect(window.location.search).toBe('');
      unmount();

      clearStoredToken();
      window.history.replaceState(null, '', '/auth/callback?access_token=query-at-2');
      render(
        <MemoryRouter initialEntries={['/auth/callback?access_token=query-at-2']}>
          <Routes>
            <Route path="/auth/callback" element={<AuthCallback />} />
          </Routes>
        </MemoryRouter>
      );
      expect(getStoredToken()).toBe('query-at-2');
      expect(window.location.search).toBe('');
    });

    it('does not scrub URL when neither access nor refresh token is present', () => {
      const replaceSpy = vi.spyOn(window.history, 'replaceState');
      mockUseAuth.mockReturnValue({
        isAuthenticated: false,
        isLoading: true,
        sessionError: false,
        retrySessionCheck: vi.fn(),
      });

      render(
        <MemoryRouter initialEntries={['/auth/callback']}>
          <Routes>
            <Route path="/auth/callback" element={<AuthCallback />} />
          </Routes>
        </MemoryRouter>
      );

      expect(replaceSpy).not.toHaveBeenCalled();
    });

    it('navigates to safe saved redirect and clears auth_redirect when authenticated', async () => {
      sessionStorage.setItem('auth_redirect', '/app/repositories/r-1');
      mockUseAuth.mockReturnValue({
        isAuthenticated: true,
        isLoading: false,
        sessionError: false,
        retrySessionCheck: vi.fn(),
      });

      render(
        <MemoryRouter initialEntries={['/auth/callback']}>
          <Routes>
            <Route path="/auth/callback" element={<AuthCallback />} />
            <Route path="/app/repositories/r-1" element={<div>Repo Target</div>} />
          </Routes>
        </MemoryRouter>
      );

      await waitFor(() => {
        expect(screen.getByText('Repo Target')).toBeInTheDocument();
      });
      expect(sessionStorage.getItem('auth_redirect')).toBeNull();
    });

    it('navigates to /app/dashboard when sessionStorage is undefined and authenticated', async () => {
      vi.stubGlobal('sessionStorage', undefined);
      mockUseAuth.mockReturnValue({
        isAuthenticated: true,
        isLoading: false,
        sessionError: false,
        retrySessionCheck: vi.fn(),
      });

      render(
        <MemoryRouter initialEntries={['/auth/callback']}>
          <Routes>
            <Route path="/auth/callback" element={<AuthCallback />} />
            <Route path="/app/dashboard" element={<div>Dashboard Target</div>} />
          </Routes>
        </MemoryRouter>
      );

      await waitFor(() => {
        expect(screen.getByText('Dashboard Target')).toBeInTheDocument();
      });
    });

    it('does not navigate while still loading even if isAuthenticated is true', () => {
      mockUseAuth.mockReturnValue({
        isAuthenticated: true,
        isLoading: true,
        sessionError: false,
        retrySessionCheck: vi.fn(),
      });

      render(
        <MemoryRouter initialEntries={['/auth/callback']}>
          <Routes>
            <Route path="/auth/callback" element={<AuthCallback />} />
            <Route path="/app/dashboard" element={<div>Dashboard Target</div>} />
          </Routes>
        </MemoryRouter>
      );

      expect(screen.getByText('Completing GitHub authentication…')).toBeInTheDocument();
      expect(screen.queryByText('Dashboard Target')).not.toBeInTheDocument();
    });

    it('forwards OAuth error and error_description query params (URL-encoded) to /login', async () => {
      mockUseAuth.mockReturnValue({
        isAuthenticated: false,
        isLoading: false,
        sessionError: false,
        retrySessionCheck: vi.fn(),
      });

      const { unmount } = render(
        <MemoryRouter initialEntries={['/auth/callback?error=access%20denied']}>
          <Routes>
            <Route path="/auth/callback" element={<AuthCallback />} />
            <Route path="/login" element={<LocationEcho />} />
          </Routes>
        </MemoryRouter>
      );

      await waitFor(() => {
        expect(screen.getByTestId('location-echo')).toHaveTextContent('/login?error=access%20denied');
      });
      unmount();

      render(
        <MemoryRouter initialEntries={['/auth/callback?error_description=token+expired']}>
          <Routes>
            <Route path="/auth/callback" element={<AuthCallback />} />
            <Route path="/login" element={<LocationEcho />} />
          </Routes>
        </MemoryRouter>
      );

      await waitFor(() => {
        expect(screen.getByTestId('location-echo')).toHaveTextContent('/login?error=token%20expired');
      });
    });

    it('renders delayed retry card on sessionError and incomplete fallback otherwise', () => {
      const retry = vi.fn();
      mockUseAuth.mockReturnValue({
        isAuthenticated: false,
        isLoading: false,
        sessionError: true,
        retrySessionCheck: retry,
      });

      const { rerender } = render(
        <MemoryRouter initialEntries={['/auth/callback']}>
          <AuthCallback />
        </MemoryRouter>
      );

      expect(screen.getByText('Sign in Verification Delayed')).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Retry Check' }));
      expect(retry).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('link', { name: 'Return to Login' })).toHaveAttribute('href', '/login');

      mockUseAuth.mockReturnValue({
        isAuthenticated: false,
        isLoading: false,
        sessionError: false,
        retrySessionCheck: retry,
      });

      rerender(
        <MemoryRouter initialEntries={['/auth/callback']}>
          <AuthCallback />
        </MemoryRouter>
      );
      expect(screen.getByText('Authentication incomplete')).toBeInTheDocument();
      expect(screen.getByRole('link', { name: 'Return to Login' })).toHaveAttribute('href', '/login');
    });
  });

  describe('auth service and stores', () => {
    it('getCurrentUser, devLogin, and logout handle refresh headers, optional params, and finally cleanup', async () => {
      const seenLogoutHeaders: Array<string | null> = [];
      const seenDevLoginParams: Array<string | null> = [];

      server.use(
        http.get('*/api/v1/auth/me', () =>
          HttpResponse.json({ id: 'u1', github_id: 'g1', login: 'alice', email: null, avatar_url: null })
        ),
        http.post('*/api/v1/auth/dev-login', ({ request }) => {
          const url = new URL(request.url);
          seenDevLoginParams.push(url.searchParams.get('login'));
          if (url.searchParams.get('login') === 'alice') {
            return HttpResponse.json({
              access_token: 'dev-jwt-token',
              refresh_token: 'dev-rt-token',
              expires_in: 3600,
              user: { id: 'u1', github_id: 'g1', login: 'alice', email: null, avatar_url: null },
            });
          }
          return HttpResponse.json({
            access_token: '',
            expires_in: 3600,
            user: { id: 'u2', github_id: 'g2', login: 'default-dev', email: null, avatar_url: null },
          });
        }),
        http.post('*/api/v1/auth/logout', ({ request }) => {
          seenLogoutHeaders.push(request.headers.get('x-refresh-token'));
          if (seenLogoutHeaders.length === 1) {
            return HttpResponse.json({ ok: true });
          }
          return HttpResponse.json({ error: { code: 'SERVER_ERROR', message: 'fail' } }, { status: 500 });
        })
      );

      const me = await getCurrentUser();
      expect(me.login).toBe('alice');

      // devLogin with login stores both access and refresh tokens
      const devUser = await devLogin('alice');
      expect(devUser.login).toBe('alice');
      expect(getStoredToken()).toBe('dev-jwt-token');
      expect(getStoredRefreshToken()).toBe('dev-rt-token');

      // logout sends X-Refresh-Token header when refresh token exists and clears tokens
      await logout();
      expect(seenLogoutHeaders[0]).toBe('dev-rt-token');
      expect(getStoredToken()).toBeNull();
      expect(getStoredRefreshToken()).toBeNull();

      // devLogin without login param omits query param and skips empty access/refresh tokens
      const defaultUser = await devLogin();
      expect(defaultUser.login).toBe('default-dev');
      expect(seenDevLoginParams).toEqual(['alice', null]);
      expect(getStoredToken()).toBeNull();
      expect(getStoredRefreshToken()).toBeNull();

      // logout without refresh token omits X-Refresh-Token header and still clears token on 500 error
      setStoredRefreshToken('');
      clearStoredToken();
      await expect(logout()).rejects.toBeDefined();
      expect(seenLogoutHeaders[1]).toBeNull();
      expect(getStoredToken()).toBeNull();
    });

    it('useAuthStore manages user and isAuthenticated symmetrically', () => {
      const store = useAuthStore.getState();
      expect(store.user).toBeNull();
      expect(store.isAuthenticated).toBe(false);

      store.setUser({ id: 'u1', login: 'bob', name: 'Bob', email: null, avatar_url: null });
      expect(useAuthStore.getState().isAuthenticated).toBe(true);
      expect(useAuthStore.getState().user?.login).toBe('bob');

      useAuthStore.getState().clearUser();
      expect(useAuthStore.getState().isAuthenticated).toBe(false);
      expect(useAuthStore.getState().user).toBeNull();
    });

    it('useSyncProgressStore tracks monotonic runs, NaN fallbacks, job_id matching, and clears safely', () => {
      vi.useFakeTimers();
      vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
      const { clearProgress, setProgress } = useSyncProgressStore.getState();

      // Clearing missing repo returns identical state reference
      const beforeMissing = useSyncProgressStore.getState().progressByRepo;
      clearProgress('missing-repo');
      expect(useSyncProgressStore.getState().progressByRepo).toBe(beforeMissing);

      // Initial call with NaN fields falls back to 0 / undefined when prev is absent
      setProgress({
        repository_id: 'repo-nan',
        job_id: 'job-nan',
        stage: 'parsing',
        files_processed: Number.NaN,
        files_total: Number.NaN,
        chunks_embedded: Number.NaN,
        progress_pct: Number.NaN,
      });
      const nanEntry = useSyncProgressStore.getState().progressByRepo['repo-nan'];
      expect(nanEntry.files_processed).toBe(0);
      expect(nanEntry.files_total).toBe(0);
      expect(nanEntry.progress_pct).toBe(0);
      expect(nanEntry.chunks_embedded).toBeUndefined();

      // Normal initial entry
      setProgress({
        repository_id: 'repo-1',
        job_id: 'job-a',
        stage: 'parsing',
        files_processed: 5,
        files_total: 20,
        chunks_embedded: 12,
        progress_pct: 25,
      });
      const first = useSyncProgressStore.getState().progressByRepo['repo-1'];
      expect(first.startedAt).toBe(Date.now());
      expect(first.updatedAt).toBe(Date.now());

      // Advance time: equal files_processed in same job preserves startedAt (boundary >=) and inherits NaN fields from prev
      vi.advanceTimersByTime(5000);
      setProgress({
        repository_id: 'repo-1',
        job_id: 'job-a',
        stage: 'embedding',
        files_processed: Number.NaN,
        files_total: Number.NaN,
        chunks_embedded: Number.NaN,
        progress_pct: Number.NaN,
      });
      const second = useSyncProgressStore.getState().progressByRepo['repo-1'];
      expect(second.startedAt).toBe(first.startedAt);
      expect(second.updatedAt).toBe(first.startedAt + 5000);
      expect(second.files_processed).toBe(5);
      expect(second.files_total).toBe(20);
      expect(second.chunks_embedded).toBe(12);
      expect(second.progress_pct).toBe(25);

      // Missing payload.job_id with monotonic progress still counts as sameRun
      vi.advanceTimersByTime(5000);
      setProgress({
        repository_id: 'repo-1',
        job_id: '',
        stage: 'embedding',
        files_processed: 8,
        files_total: 20,
        chunks_embedded: 20,
        progress_pct: 40,
      });
      const third = useSyncProgressStore.getState().progressByRepo['repo-1'];
      expect(third.startedAt).toBe(first.startedAt);

      // Missing prev.job_id with new payload.job_id still counts as sameRun if monotonic
      vi.advanceTimersByTime(5000);
      setProgress({
        repository_id: 'repo-1',
        job_id: 'job-c',
        stage: 'embedding',
        files_processed: 10,
        files_total: 20,
        chunks_embedded: 25,
        progress_pct: 50,
      });
      const fourth = useSyncProgressStore.getState().progressByRepo['repo-1'];
      expect(fourth.startedAt).toBe(first.startedAt);

      // Decreased files_processed in same job resets startedAt
      vi.advanceTimersByTime(5000);
      const resetTime1 = Date.now();
      setProgress({
        repository_id: 'repo-1',
        job_id: 'job-c',
        stage: 'parsing',
        files_processed: 2,
        files_total: 20,
        chunks_embedded: 0,
        progress_pct: 10,
      });
      const fifth = useSyncProgressStore.getState().progressByRepo['repo-1'];
      expect(fifth.startedAt).toBe(resetTime1);

      // Different job_id with higher files_processed STILL resets startedAt
      vi.advanceTimersByTime(5000);
      const resetTime2 = Date.now();
      setProgress({
        repository_id: 'repo-1',
        job_id: 'job-d',
        stage: 'parsing',
        files_processed: 10,
        files_total: 20,
        chunks_embedded: 30,
        progress_pct: 50,
      });
      const sixth = useSyncProgressStore.getState().progressByRepo['repo-1'];
      expect(sixth.startedAt).toBe(resetTime2);

      // Clear repo-1 leaves repo-nan intact
      clearProgress('repo-1');
      expect(useSyncProgressStore.getState().progressByRepo['repo-1']).toBeUndefined();
      expect(useSyncProgressStore.getState().progressByRepo['repo-nan']).toBeDefined();
    });
  });
});
