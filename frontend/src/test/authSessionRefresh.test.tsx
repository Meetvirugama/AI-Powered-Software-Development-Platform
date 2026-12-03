import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import axios from 'axios';
import { AuthCallback } from '../pages/AuthCallback';
import {
  apiClient,
  clearStoredToken,
  getStoredRefreshToken,
  getStoredToken,
  setStoredRefreshToken,
  setStoredToken,
} from '../services/api';
import { useAuthStore } from '../stores/useAuthStore';

function createMemoryStorage(): Storage {
  const store = new Map<string, string>();
  return {
    get length() {
      return store.size;
    },
    clear() {
      store.clear();
    },
    getItem(key: string) {
      return store.has(key) ? store.get(key)! : null;
    },
    key(index: number) {
      return Array.from(store.keys())[index] ?? null;
    },
    removeItem(key: string) {
      store.delete(key);
    },
    setItem(key: string, value: string) {
      store.set(key, String(value));
    },
  };
}

describe('Auth session persistence across page refresh', () => {
  beforeEach(() => {
    if (typeof window.localStorage?.setItem !== 'function') {
      Object.defineProperty(window, 'localStorage', {
        value: createMemoryStorage(),
        configurable: true,
        writable: true,
      });
    }
    if (typeof window.sessionStorage?.setItem !== 'function') {
      Object.defineProperty(window, 'sessionStorage', {
        value: createMemoryStorage(),
        configurable: true,
        writable: true,
      });
    }
    clearStoredToken();
    useAuthStore.getState().clearUser();
    window.history.replaceState(null, '', '/');
    vi.restoreAllMocks();
  });

  it('AuthCallback stores fragment access and refresh tokens before /auth/me runs', async () => {
    window.history.replaceState(
      null,
      '',
      '/auth/callback#token=fresh-access-token&refresh_token=fresh-refresh-token'
    );

    const seenAuthHeaders: Array<string | undefined> = [];
    const getSpy = vi.spyOn(apiClient, 'get').mockImplementation(async (_url, config) => {
      const token = getStoredToken();
      seenAuthHeaders.push(
        (config?.headers as Record<string, string> | undefined)?.Authorization ??
          (token ? `Bearer ${token}` : undefined)
      );
      return {
        data: {
          id: 'u-1',
          login: 'octocat',
          email: 'octo@example.com',
          avatar_url: null,
          role: 'developer',
        },
      };
    });

    render(
      <MemoryRouter initialEntries={['/auth/callback']}>
        <Routes>
          <Route path="/auth/callback" element={<AuthCallback />} />
          <Route path="/app/dashboard" element={<div>Dashboard</div>} />
        </Routes>
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(getSpy).toHaveBeenCalledWith('/auth/me');
    });

    expect(seenAuthHeaders[0]).toBe('Bearer fresh-access-token');
    expect(getStoredToken()).toBe('fresh-access-token');
    expect(getStoredRefreshToken()).toBe('fresh-refresh-token');
    expect(window.location.hash).toBe('');
  });

  it('401 interceptor refreshes using stored refresh_token (never access_token) and rotates both', async () => {
    setStoredToken('expired-access-token');
    setStoredRefreshToken('valid-refresh-token');

    let meCalls = 0;
    const origAdapter = apiClient.defaults.adapter;
    apiClient.defaults.adapter = async (config) => {
      meCalls += 1;
      const authHeader =
        typeof config.headers?.Authorization === 'string'
          ? config.headers.Authorization
          : undefined;

      if (meCalls === 1) {
        expect(authHeader).toBe('Bearer expired-access-token');
        throw new axios.AxiosError('Unauthorized', 'ERR_BAD_REQUEST', config, undefined, {
          status: 401,
          statusText: 'Unauthorized',
          headers: {},
          config,
          data: { error: { code: 'UNAUTHORIZED', message: 'Expired access token' } },
        });
      }

      expect(authHeader).toBe('Bearer rotated-access-token');
      return {
        status: 200,
        statusText: 'OK',
        headers: {},
        config,
        data: { id: 'u-1', login: 'octocat', role: 'developer' },
      };
    };

    const postSpy = vi.spyOn(axios, 'post').mockImplementation(async (_url, _data, config) => {
      const headers = (config?.headers ?? {}) as Record<string, string>;
      expect(headers.Authorization).toBe('Bearer valid-refresh-token');
      return {
        data: {
          access_token: 'rotated-access-token',
          refresh_token: 'rotated-refresh-token',
        },
      };
    });

    try {
      const res = await apiClient.get('/auth/me');
      expect(res.data.login).toBe('octocat');
      expect(postSpy).toHaveBeenCalledTimes(1);
      expect(getStoredToken()).toBe('rotated-access-token');
      expect(getStoredRefreshToken()).toBe('rotated-refresh-token');
    } finally {
      apiClient.defaults.adapter = origAdapter;
    }
  });

  it('transient 503 on /auth/refresh preserves stored tokens instead of forcing logout', async () => {
    setStoredToken('expired-access-token');
    setStoredRefreshToken('valid-refresh-token');

    const origAdapter = apiClient.defaults.adapter;
    apiClient.defaults.adapter = async (config) => {
      throw new axios.AxiosError('Unauthorized', 'ERR_BAD_REQUEST', config, undefined, {
        status: 401,
        statusText: 'Unauthorized',
        headers: {},
        config,
        data: { error: { code: 'UNAUTHORIZED', message: 'Expired access token' } },
      });
    };

    vi.spyOn(axios, 'post').mockRejectedValue(
      new axios.AxiosError('Service Unavailable', 'ERR_BAD_RESPONSE', undefined, undefined, {
        status: 503,
        statusText: 'Service Unavailable',
        headers: {},
        config: {} as never,
        data: { error: { code: 'SERVICE_UNAVAILABLE', message: 'Redis temporarily unavailable' } },
      })
    );

    try {
      await expect(apiClient.get('/auth/me')).rejects.toMatchObject({
        code: 'SERVICE_UNAVAILABLE',
        status: 503,
      });
      expect(getStoredToken()).toBe('expired-access-token');
      expect(getStoredRefreshToken()).toBe('valid-refresh-token');
    } finally {
      apiClient.defaults.adapter = origAdapter;
    }
  });
});
