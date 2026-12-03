/**
 * Auth service — thin wrapper around the authentication API endpoints.
 *
 * Dependency flow:
 *   useAuth()  →  auth.ts  →  api.ts  →  backend
 *
 * Uses the shared Axios instance from api.ts.
 * Supports both HTTP-only session cookies and stored access/refresh tokens
 * for cross-origin or reverse-proxy deployments.
 */
import {
  apiClient,
  clearStoredToken,
  getStoredRefreshToken,
  setStoredRefreshToken,
  setStoredToken,
} from './api';
import type { User } from '../types/api';

/**
 * Fetch the currently authenticated user.
 * Calls GET /api/v1/auth/me.
 * Returns the User if the session cookie or stored token is valid.
 * Throws an ApiError (normalised by the Axios interceptor) on 401 or other failures.
 */
export async function getCurrentUser(): Promise<User> {
  const response = await apiClient.get<User>('/auth/me');
  return response.data;
}

/**
 * Terminate the current session.
 * Calls POST /api/v1/auth/logout.
 * The backend revokes the JWT and refresh token and deletes auth cookies.
 * The frontend clears its local auth state after this resolves.
 */
export async function logout(): Promise<void> {
  const refreshToken = getStoredRefreshToken();
  try {
    await apiClient.post(
      '/auth/logout',
      undefined,
      refreshToken ? { headers: { 'X-Refresh-Token': refreshToken } } : undefined
    );
  } finally {
    clearStoredToken();
  }
}

/**
 * Developer quick login for local development mode.
 * Calls POST /api/v1/auth/dev-login.
 */
export async function devLogin(login?: string): Promise<User> {
  const response = await apiClient.post<{
    access_token: string;
    refresh_token?: string;
    expires_in: number;
    user: User;
  }>('/auth/dev-login', null, { params: login ? { login } : undefined });
  if (response.data.access_token) {
    setStoredToken(response.data.access_token);
  }
  if (response.data.refresh_token) {
    setStoredRefreshToken(response.data.refresh_token);
  }
  return response.data.user;
}
