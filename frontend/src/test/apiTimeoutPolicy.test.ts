// @vitest-environment jsdom
import { describe, it, expect, beforeEach } from 'vitest';
import { apiClient, clearStoredToken, getStoredToken, setStoredToken } from '../services/api';
import type { InternalAxiosRequestConfig } from 'axios';

describe('TST-19: Frontend Timeout Policy (OPT-02)', () => {
  // Extract the registered request interceptor
  // Axios stores handlers in apiClient.interceptors.request.handlers
  const requestInterceptor = (apiClient.interceptors.request as any).handlers[0]?.fulfilled;

  it('allocates 180s timeout to AI mutation operations (POST/PUT/PATCH)', () => {
    const aiEndpoints = [
      { method: 'post', url: '/api/v1/repositories/repo-1/explain' },
      { method: 'post', url: '/api/v1/repositories/repo-1/detect-bugs' },
      { method: 'post', url: '/api/v1/repositories/repo-1/generate-tests' },
      { method: 'post', url: '/api/v1/repositories/repo-1/review' },
      { method: 'post', url: '/api/v1/tasks/task-1/plan' },
      { method: 'post', url: '/api/v1/tasks/prompt-to-plan' },
      { method: 'post', url: '/api/v1/tasks/task-1/execute' },
      { method: 'post', url: '/api/v1/tasks/task-1/repair' },
      { method: 'post', url: '/api/v1/tasks/task-1/verify' },
      { method: 'post', url: '/api/v1/chat' },
      { method: 'post', url: '/api/v1/run-workflow' },
    ];

    for (const endpoint of aiEndpoints) {
      const config: InternalAxiosRequestConfig = {
        method: endpoint.method,
        url: endpoint.url,
        headers: {} as any,
        timeout: 30000,
      };

      const result = requestInterceptor(config);
      expect(result.timeout, `Endpoint ${endpoint.url} should receive 180s timeout`).toBe(180000);
    }
  });

  it('retains default 30s timeout for GET endpoints even if path contains AI keywords', () => {
    const getEndpoints = [
      '/api/v1/tasks/task-1/tests',
      '/api/v1/tasks/task-1/plan',
      '/api/v1/analysis/review/settings',
      '/api/v1/repositories/repo-1/chat/history',
      '/api/v1/repositories',
      '/api/v1/health/live',
    ];

    for (const url of getEndpoints) {
      const config: InternalAxiosRequestConfig = {
        method: 'get',
        url,
        headers: {} as any,
        timeout: 30000,
      };

      const result = requestInterceptor(config);
      expect(result.timeout, `GET ${url} must retain standard 30s timeout`).toBe(30000);
    }
  });

  it('preserves explicitly specified custom timeouts on AI requests', () => {
    const customConfig: InternalAxiosRequestConfig = {
      method: 'post',
      url: '/api/v1/repositories/repo-1/explain',
      headers: {} as any,
      timeout: 45000, // custom explicit timeout
    };

    const result = requestInterceptor(customConfig);
    expect(result.timeout).toBe(45000);
  });
});

describe('P1.1: In-Memory Token Fallback & Terminal 401 Cleanup', () => {
  beforeEach(() => {
    clearStoredToken();
  });

  it('keeps fallback bearer token in memory without persisting to localStorage or sessionStorage', () => {
    const storeWrites: string[] = [];
    const fakeStorage = {
      getItem: () => null,
      setItem: (k: string) => { storeWrites.push(k); },
      removeItem: () => {},
    };
    const prevWindow = (globalThis as any).window;
    const prevLocal = (globalThis as any).localStorage;
    const prevSession = (globalThis as any).sessionStorage;
    (globalThis as any).window = { location: { pathname: '/', search: '', href: '/' } };
    (globalThis as any).localStorage = fakeStorage;
    (globalThis as any).sessionStorage = fakeStorage;
    try {
      setStoredToken('mem-only-token');
      expect(getStoredToken()).toBe('mem-only-token');
      expect(storeWrites).toEqual([]);
    } finally {
      (globalThis as any).window = prevWindow;
      (globalThis as any).localStorage = prevLocal;
      (globalThis as any).sessionStorage = prevSession;
    }
  });

  it('clears stored token on terminal 401 when _retry is already true', async () => {
    const responseRejected = (apiClient.interceptors.response as any).handlers[0]?.rejected;
    setStoredToken('stale-token');

    const error = {
      response: { status: 401, data: {} },
      config: { url: '/api/v1/tasks', _retry: true, headers: {} },
    };

    await expect(responseRejected(error)).rejects.toBeDefined();
    expect(getStoredToken()).toBeNull();
  });
});
