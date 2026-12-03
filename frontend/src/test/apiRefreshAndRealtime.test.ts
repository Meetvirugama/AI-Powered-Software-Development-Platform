import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import axios from 'axios';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import {
  apiClient,
  clearStoredToken,
  setStoredToken,
  getStoredToken,
  setStoredRefreshToken,
  getStoredRefreshToken,
  normaliseError,
  DEFAULT_TIMEOUT_MS,
  AI_ANALYSIS_TIMEOUT_MS,
} from '../services/api';
import { RealtimeClient } from '../realtime';
import { getSafeRedirectPath } from '../lib/authRedirect';
import { checkProposedTestPath } from '../lib/testPath';
import {
  normalizeFilePath,
  findMatchingRepositoryFile,
  isSourceReferenceEqual,
  formatSourceRange,
} from '../lib/sourceReference';
import type { RepositoryFile } from '../types/api';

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

describe('API 401 Refresh, Realtime SSE & Lib Boundary Contracts', () => {
  beforeEach(() => {
    vi.stubGlobal('localStorage', createMemoryStorage());
    clearStoredToken();
    localStorage.clear();
    sessionStorage.clear();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    clearStoredToken();
    window.history.replaceState(null, '', '/');
  });

  describe('services/api token storage, timeouts, 401 refresh & normaliseError', () => {
    it('manages in-memory access token and localStorage/sessionStorage refresh token fallbacks', () => {
      setStoredToken('  trimmed-tok  ');
      expect(getStoredToken()).toBe('trimmed-tok');
      setStoredToken('   ');
      expect(getStoredToken()).toBeNull();
      setStoredToken(123 as unknown as string);
      expect(getStoredToken()).toBeNull();

      // Normal localStorage storage & retrieval
      setStoredRefreshToken('rt-local');
      expect(getStoredRefreshToken()).toBe('rt-local');
      expect(localStorage.getItem('app_rtok')).toBe('rt-local');

      // Fallback to sessionStorage on read when localStorage lacks key
      localStorage.removeItem('app_rtok');
      sessionStorage.setItem('app_rtok', 'rt-session');
      expect(getStoredRefreshToken()).toBe('rt-session');

      // Fallback to sessionStorage on write when localStorage.setItem throws
      const setItemSpy = vi.spyOn(localStorage, 'setItem').mockImplementation(() => {
        throw new Error('QuotaExceeded');
      });
      setStoredRefreshToken('rt-fallback');
      expect(setItemSpy).toHaveBeenCalledTimes(1);
      expect(sessionStorage.getItem('app_rtok')).toBe('rt-fallback');
      setItemSpy.mockRestore();

      // getStoredRefreshToken returns null if storage throws
      const getItemSpy = vi.spyOn(localStorage, 'getItem').mockImplementation(() => {
        throw new Error('SecurityError');
      });
      expect(getStoredRefreshToken()).toBeNull();
      getItemSpy.mockRestore();

      // clearStoredToken clears all legacy & current keys from both storages
      localStorage.setItem('app_tok', 'a');
      sessionStorage.setItem('app_tok', 'b');
      localStorage.setItem('app_rtok', 'c');
      sessionStorage.setItem('app_rtok', 'd');
      localStorage.setItem('auth_token', 'e');
      sessionStorage.setItem('auth_token', 'f');
      setStoredToken('mem');
      clearStoredToken();
      expect(getStoredToken()).toBeNull();
      expect(localStorage.getItem('app_tok')).toBeNull();
      expect(sessionStorage.getItem('app_tok')).toBeNull();
      expect(localStorage.getItem('app_rtok')).toBeNull();
      expect(sessionStorage.getItem('app_rtok')).toBeNull();
      expect(localStorage.getItem('auth_token')).toBeNull();
      expect(sessionStorage.getItem('auth_token')).toBeNull();
    });

    it('attaches Bearer token without clobbering existing Authorization and applies AI long timeout to all AI mutation routes', async () => {
      setStoredToken('initial-jwt');
      const seenAuthHeaders: Array<string | null> = [];

      server.use(
        http.get('*/api/v1/repositories/r1/*', ({ request }) => {
          seenAuthHeaders.push(request.headers.get('authorization'));
          return HttpResponse.json({ status: 'ok' });
        }),
        http.post('*/api/v1/repositories/r1/*', ({ request }) => {
          seenAuthHeaders.push(request.headers.get('authorization'));
          return HttpResponse.json({ ok: true });
        })
      );

      // GET does not get AI timeout even on AI path
      const getAiPath = await apiClient.get('/repositories/r1/review');
      expect(getAiPath.config.timeout).toBe(DEFAULT_TIMEOUT_MS);
      expect(seenAuthHeaders[0]).toBe('Bearer initial-jwt');

      // Explicit Authorization header is preserved
      await apiClient.get('/repositories/r1/status', {
        headers: { Authorization: 'Bearer custom-jwt' },
      });
      expect(seenAuthHeaders[1]).toBe('Bearer custom-jwt');

      // Custom non-default timeout is NOT overwritten on AI mutation
      const customTimeoutRes = await apiClient.post('/repositories/r1/review', {}, { timeout: 5000 });
      expect(customTimeoutRes.config.timeout).toBe(5000);

      // Non-AI POST keeps default timeout
      const nonAiPost = await apiClient.post('/repositories/r1/sync', {});
      expect(nonAiPost.config.timeout).toBe(DEFAULT_TIMEOUT_MS);

      // Every AI mutation path receives AI_ANALYSIS_TIMEOUT_MS
      const aiPaths = [
        '/repositories/r1/explain',
        '/repositories/r1/detect-bugs',
        '/repositories/r1/generate-tests',
        '/repositories/r1/review',
        '/repositories/r1/plan',
        '/repositories/r1/prompt-to-plan',
        '/repositories/r1/chat',
        '/repositories/r1/execute',
        '/repositories/r1/repair',
        '/repositories/r1/verify',
        '/repositories/r1/run-workflow',
      ];
      for (const path of aiPaths) {
        const res = await apiClient.post(path, {});
        expect(res.config.timeout, `Expected AI timeout for ${path}`).toBe(AI_ANALYSIS_TIMEOUT_MS);
      }
    });

    it('deduplicates concurrent 401 responses via /auth/refresh, sends refresh Bearer, and stores rotated tokens', async () => {
      setStoredToken('expired-jwt');
      setStoredRefreshToken('stored-rt');
      let refreshCalls = 0;
      let seenRefreshAuth: string | null = null;
      let endpointCalls = 0;

      server.use(
        http.get('*/api/v1/repositories/protected', ({ request }) => {
          endpointCalls += 1;
          if (request.headers.get('authorization') === 'Bearer fresh-jwt') {
            return HttpResponse.json({ ok: true, attempt: endpointCalls });
          }
          return HttpResponse.json({ error: { code: 'UNAUTHORIZED', message: 'Expired' } }, { status: 401 });
        }),
        http.post('*/api/v1/auth/refresh', ({ request }) => {
          refreshCalls += 1;
          seenRefreshAuth = request.headers.get('authorization');
          return HttpResponse.json({ access_token: 'fresh-jwt', refresh_token: 'rotated-rt' });
        })
      );

      const [r1, r2] = await Promise.all([
        apiClient.get('/repositories/protected'),
        apiClient.get('/repositories/protected'),
      ]);

      expect(r1.data.ok).toBe(true);
      expect(r2.data.ok).toBe(true);
      expect(refreshCalls).toBe(1);
      expect(seenRefreshAuth).toBe('Bearer stored-rt');
      expect(getStoredToken()).toBe('fresh-jwt');
      expect(getStoredRefreshToken()).toBe('rotated-rt');
    });

    it('retries stale 401 directly with newer in-memory token without calling /auth/refresh', async () => {
      setStoredToken('old-jwt');
      let refreshCalls = 0;

      server.use(
        http.get('*/api/v1/repositories/stale-check', ({ request }) => {
          if (request.headers.get('authorization') === 'Bearer newer-jwt') {
            return HttpResponse.json({ ok: true });
          }
          // Simulate concurrent AuthCallback storing a newer token while request was in flight
          setStoredToken('newer-jwt');
          return HttpResponse.json({ error: { code: 'UNAUTHORIZED', message: 'Stale' } }, { status: 401 });
        }),
        http.post('*/api/v1/auth/refresh', () => {
          refreshCalls += 1;
          return HttpResponse.json({ access_token: 'should-not-happen' });
        })
      );

      const res = await apiClient.get('/repositories/stale-check');
      expect(res.data.ok).toBe(true);
      expect(refreshCalls).toBe(0);
      expect(getStoredToken()).toBe('newer-jwt');
    });

    it('preserves stored token on transient 500 refresh error and clears token on 401/403 refresh rejection', async () => {
      setStoredToken('keep-me');
      server.use(
        http.get('*/api/v1/repositories/transient', () =>
          HttpResponse.json({ error: { code: 'UNAUTHORIZED', message: 'Expired' } }, { status: 401 })
        ),
        http.post('*/api/v1/auth/refresh', () =>
          HttpResponse.json({ error: { code: 'SERVER_ERROR', message: 'Upstream down' } }, { status: 503 })
        )
      );

      await expect(apiClient.get('/repositories/transient')).rejects.toMatchObject({
        status: 503,
        code: 'SERVER_ERROR',
      });
      expect(getStoredToken()).toBe('keep-me');

      // 403 refresh failure clears token
      server.use(
        http.post('*/api/v1/auth/refresh', () =>
          HttpResponse.json({ error: { code: 'FORBIDDEN', message: 'Revoked' } }, { status: 403 })
        )
      );
      window.history.replaceState(null, '', '/auth/callback');
      await expect(apiClient.get('/repositories/transient')).rejects.toMatchObject({
        status: 401,
        code: 'UNAUTHORIZED',
      });
      expect(getStoredToken()).toBeNull();
    });

    it('skips refresh on auth endpoints (/auth/refresh, /auth/login, /auth/github, /auth/dev-login) and handles repeated 401 after retry', async () => {
      setStoredToken('bad-token');
      let refreshCalls = 0;

      server.use(
        http.post('*/api/v1/auth/refresh', () => {
          refreshCalls += 1;
          return HttpResponse.json({ error: { code: 'UNAUTHORIZED', message: 'Bad' } }, { status: 401 });
        }),
        http.post('*/api/v1/auth/login', () =>
          HttpResponse.json({ error: { code: 'UNAUTHORIZED', message: 'Bad' } }, { status: 401 })
        ),
        http.get('*/api/v1/auth/github', () =>
          HttpResponse.json({ error: { code: 'UNAUTHORIZED', message: 'Bad' } }, { status: 401 })
        ),
        http.post('*/api/v1/auth/dev-login', () =>
          HttpResponse.json({ error: { code: 'UNAUTHORIZED', message: 'Bad' } }, { status: 401 })
        )
      );

      window.history.replaceState(null, '', '/login');
      await expect(apiClient.post('/auth/login', {})).rejects.toMatchObject({ status: 401 });
      await expect(apiClient.get('/auth/github')).rejects.toMatchObject({ status: 401 });
      await expect(apiClient.post('/auth/dev-login', {})).rejects.toMatchObject({ status: 401 });
      expect(refreshCalls).toBe(0);
      // Auth endpoints do not clear token in fallback branch
      expect(getStoredToken()).toBe('bad-token');

      // If retry after successful refresh STILL returns 401, clears token and rejects without looping
      let protectedCalls = 0;
      server.use(
        http.get('*/api/v1/repositories/always-401', () => {
          protectedCalls += 1;
          return HttpResponse.json({ error: { code: 'UNAUTHORIZED', message: 'Still bad' } }, { status: 401 });
        }),
        http.post('*/api/v1/auth/refresh', () => {
          refreshCalls += 1;
          return HttpResponse.json({ access_token: 'still-bad-jwt' });
        })
      );

      await expect(apiClient.get('/repositories/always-401')).rejects.toBeDefined();
      expect(refreshCalls).toBe(1);
      expect(protectedCalls).toBe(2);
      expect(getStoredToken()).toBeNull();
    });

    it('normaliseError handles cancellation, timeouts, requestId sources, Week 3 codes, envelopes, status fallbacks, and network errors', () => {
      // Cancellation (axios.isCancel and ERR_CANCELED)
      const cancelErr = normaliseError(new axios.CanceledError('aborted'));
      expect(cancelErr).toEqual({
        code: 'REQUEST_CANCELLED',
        message: 'Request was cancelled.',
        retryable: false,
        status: 0,
      });
      expect(normaliseError({ code: 'ERR_CANCELED' }).code).toBe('REQUEST_CANCELLED');

      // Timeouts (ECONNABORTED and message containing timeout)
      const timeoutErr = normaliseError({ code: 'ECONNABORTED' });
      expect(timeoutErr).toEqual({
        code: 'REQUEST_TIMEOUT',
        message: 'Analysis request timed out — please check Analysis History before retrying.',
        retryable: true,
        status: 408,
      });
      expect(normaliseError({ message: 'Request TIMEOUT exceeded' }).code).toBe('REQUEST_TIMEOUT');

      // Request ID precedence: header -> data.request_id -> envelope.requestId
      expect(
        normaliseError({
          response: { status: 400, headers: { 'x-request-id': 'hdr-1' }, data: { request_id: 'data-1' } },
        }).requestId
      ).toBe('hdr-1');
      expect(
        normaliseError({
          response: { status: 400, data: { request_id: 'data-2', error: { requestId: 'env-2' } } },
        }).requestId
      ).toBe('data-2');
      expect(
        normaliseError({
          response: { status: 400, data: { error: { requestId: 'env-3' } } },
        }).requestId
      ).toBe('env-3');

      // All Week 3 domain codes (defaults, data.code, data.detail, and overrides)
      const week3Expectations: Array<[string, number, boolean]> = [
        ['APPROVAL_REQUIRED', 409, false],
        ['PLAN_VERSION_MISMATCH', 409, false],
        ['INVALID_STATE_TRANSITION', 409, false],
        ['TASK_NOT_FOUND', 404, false],
        ['POLICY_VIOLATION', 403, false],
        ['COMMAND_NOT_ALLOWED', 403, false],
        ['RETRY_BUDGET_EXHAUSTED', 400, false],
        ['EXECUTION_TIMEOUT', 408, true],
        ['WORKSPACE_CREATION_FAILED', 500, true],
        ['RECOVERY_REQUIRED', 500, false],
        ['GITHUB_API_ERROR', 502, true],
      ];
      for (const [code, expectedStatus, expectedRetryable] of week3Expectations) {
        const res = normaliseError({ response: { data: { detail: code, details: { info: 1 } } } });
        expect(res.code).toBe(code);
        expect(res.status).toBe(expectedStatus);
        expect(res.retryable).toBe(expectedRetryable);
        expect(res.message.length).toBeGreaterThan(10);
        expect(res.details).toEqual({ info: 1 });
      }
      const week3Override = normaliseError({
        response: {
          status: 418,
          data: { code: 'TASK_NOT_FOUND', message: 'Custom msg', error: { retryable: true, details: ['d1'] } },
        },
      });
      expect(week3Override.message).toBe('Custom msg');
      expect(week3Override.retryable).toBe(true);
      expect(week3Override.status).toBe(418);
      expect(week3Override.details).toEqual(['d1']);

      // Structured envelope retryable inference
      expect(
        normaliseError({ response: { status: 502, data: { error: { code: 'CUSTOM', message: 'Boom' } } } })
      ).toMatchObject({ code: 'CUSTOM', message: 'Boom', retryable: true, status: 502 });
      expect(
        normaliseError({ response: { status: 400, data: { error: { code: 'CUSTOM', message: 'Bad' } } } })
      ).toMatchObject({ code: 'CUSTOM', message: 'Bad', retryable: false, status: 400 });
      expect(
        normaliseError({ response: { data: { error: { code: 'CUSTOM', message: 'NoStatus' } } } })
      ).toMatchObject({ code: 'CUSTOM', message: 'NoStatus', retryable: false });

      // Status fallbacks with and without detailMessage
      expect(normaliseError({ response: { status: 400, data: { detail: 'Bad input' } } })).toMatchObject({
        code: 'BAD_REQUEST',
        message: 'Bad input',
        retryable: false,
      });
      expect(normaliseError({ response: { status: 400, data: { detail: '   ' } } })).toMatchObject({
        code: 'BAD_REQUEST',
        message: 'Bad request.',
      });
      expect(normaliseError({ response: { status: 401, data: {} } })).toMatchObject({
        code: 'UNAUTHORIZED',
        message: 'Not authenticated.',
        retryable: false,
      });
      expect(normaliseError({ response: { status: 403, data: {} } })).toMatchObject({
        code: 'FORBIDDEN',
        message: 'Access denied.',
        retryable: false,
      });
      expect(normaliseError({ response: { status: 404, data: {} } })).toMatchObject({
        code: 'NOT_FOUND',
        message: 'Resource not found.',
        retryable: false,
      });
      expect(normaliseError({ response: { status: 409, data: {} } })).toMatchObject({
        code: 'CONFLICT',
        message: 'Resource conflict occurred.',
        retryable: false,
      });
      expect(normaliseError({ response: { status: 422, data: { detail: [{ loc: ['body'] }] } } })).toMatchObject({
        code: 'INVALID_REQUEST',
        message: 'Request validation failed.',
        retryable: false,
        details: [{ loc: ['body'] }],
      });
      expect(normaliseError({ response: { status: 429, data: {} } })).toMatchObject({
        code: 'RATE_LIMITED',
        message: 'Rate limit exceeded. Please wait a moment before trying again.',
        retryable: true,
      });
      expect(normaliseError({ response: { status: 503, data: {} } })).toMatchObject({
        code: 'SERVICE_UNAVAILABLE',
        message: 'Service is temporarily unavailable. Please try again later.',
        retryable: true,
      });
      expect(normaliseError({ response: { status: 500, data: {} } })).toMatchObject({
        code: 'SERVER_ERROR',
        message: 'An unexpected server error occurred.',
        retryable: true,
      });
      expect(normaliseError({ code: 'ERR_NETWORK' })).toEqual({
        code: 'NETWORK_ERROR',
        message: 'Network error. Please check your connection.',
        retryable: true,
        status: 0,
      });
      expect(normaliseError({ message: 'Weird failure' })).toMatchObject({
        code: 'UNKNOWN_ERROR',
        message: 'Weird failure',
        retryable: false,
      });
      expect(normaliseError({})).toMatchObject({
        code: 'UNKNOWN_ERROR',
        message: 'An unknown error occurred.',
        retryable: false,
      });
    });
  });

  describe('realtime/RealtimeClient', () => {
    class MockEventSource {
      static instances: MockEventSource[] = [];
      url: string;
      withCredentials?: boolean;
      onopen: (() => void) | null = null;
      onmessage: ((e: MessageEvent) => void) | null = null;
      onerror: ((e: Event) => void) | null = null;
      listeners: Record<string, Array<(e: Event) => void>> = {};
      closed = false;

      constructor(url: string, opts?: { withCredentials?: boolean }) {
        this.url = url;
        this.withCredentials = opts?.withCredentials;
        MockEventSource.instances.push(this);
      }
      addEventListener(name: string, fn: (e: Event) => void) {
        this.listeners[name] = this.listeners[name] || [];
        this.listeners[name].push(fn);
      }
      close() {
        this.closed = true;
      }
    }

    it('connects with channel & cursor params, multiplexes subscribers safely, handles ticket auth, and reconnects with backoff up to maxRetries', async () => {
      vi.useFakeTimers();
      MockEventSource.instances = [];
      vi.stubGlobal('EventSource', MockEventSource as unknown as typeof EventSource);

      const client = new RealtimeClient();
      const statuses: string[] = [];
      const throwingListener = vi.fn((s: string) => {
        if (s !== 'DISCONNECTED') {
          throw new Error('listener boom');
        }
      });
      const unsubStatus = client.onStatusChange((s) => statuses.push(s));
      const unsubThrowing = client.onStatusChange(throwingListener);
      expect(statuses).toEqual(['DISCONNECTED']);

      // setLastEventId trims and accepts null
      client.setLastEventId('  10-0  ');
      expect(client.getLastEventId()).toBe('10-0');
      client.setLastEventId(null);
      expect(client.getLastEventId()).toBeNull();

      const received: unknown[] = [];
      const subReceived: unknown[] = [];
      const onErrorCb = vi.fn();

      // Connect with options
      client.connect(
        {
          'repository.sync.progress': (data) => {
            received.push(data);
            throw new Error('handler boom');
          },
        },
        onErrorCb,
        { lastEventId: '42-0', channel: 'repo:1' }
      );
      // Second connect while open is a no-op for EventSource creation
      client.connect({ 'repository.sync.progress': (data) => received.push(data) }, onErrorCb);
      expect(MockEventSource.instances).toHaveLength(1);

      const es1 = MockEventSource.instances[0];
      expect(es1.url).toContain('?last_event_id=42-0&channel=repo%3A1');
      expect(es1.withCredentials).toBe(true);

      // Multiplexed subscribers: one throws, second still receives
      const unsub1 = client.subscribe({
        'repository.sync.progress': () => {
          throw new Error('sub boom');
        },
      });
      const unsub2 = client.subscribe({
        'repository.sync.progress': (data) => subReceived.push(data),
      });
      expect(MockEventSource.instances).toHaveLength(1);

      es1.onopen?.();
      expect(client.isConnected).toBe(true);
      expect(client.connectionStatus).toBe('CONNECTED');

      // Named event with fallbackEventType (no envelope.type) and whitespace lastEventId
      const namedHandler = es1.listeners['repository.sync.progress']?.[0];
      expect(namedHandler).toBeDefined();
      namedHandler(
        new MessageEvent('repository.sync.progress', {
          data: JSON.stringify({ id: '  99-1  ', data: { progress_pct: 80 } }),
          lastEventId: '  98-0  ',
        })
      );
      expect(client.getLastEventId()).toBe('99-1');
      expect(received).toEqual([{ progress_pct: 80 }]);
      expect(subReceived).toEqual([{ progress_pct: 80 }]);

      // Message without envelope.id preserves trimmed event.lastEventId
      es1.onmessage?.(
        new MessageEvent('message', {
          data: JSON.stringify({ type: 'repository.sync.progress', data: { progress_pct: 90 } }),
          lastEventId: ' 100-0 ',
        })
      );
      expect(client.getLastEventId()).toBe('100-0');

      // Malformed JSON ignored safely
      es1.onmessage?.(new MessageEvent('message', { data: '{invalid json' }));

      // Unsubscribing both subscribers does NOT disconnect because hasConnectOwner is true
      unsub1();
      unsub2();
      expect(client.connectionStatus).toBe('CONNECTED');

      // Error transitions to RECONNECTING, invokes onErrorCb, and reconnects with cursor
      vi.spyOn(Math, 'random').mockReturnValue(0.5);
      es1.onerror?.(new Event('error'));
      expect(onErrorCb).toHaveBeenCalledTimes(1);
      expect(es1.closed).toBe(true);
      expect(client.connectionStatus).toBe('RECONNECTING');

      vi.advanceTimersByTime(1000);
      expect(MockEventSource.instances).toHaveLength(2);
      expect(MockEventSource.instances[1].url).toContain('last_event_id=100-0');

      // Exhaust maxRetries (7 more retries -> 8 total retries -> next error hits ERROR)
      for (let i = 0; i < 7; i += 1) {
        MockEventSource.instances[MockEventSource.instances.length - 1].onerror?.(new Event('error'));
        expect(client.connectionStatus).toBe('RECONNECTING');
        vi.advanceTimersByTime(25000);
      }
      MockEventSource.instances[MockEventSource.instances.length - 1].onerror?.(new Event('error'));
      expect(client.connectionStatus).toBe('ERROR');

      // Disconnect cancels pending timer and updates status
      client.disconnect();
      expect(client.connectionStatus).toBe('DISCONNECTED');
      expect(client.isConnected).toBe(false);
      unsubStatus();
      unsubThrowing();

      // After unsubscribe, status listener is no longer invoked
      const statusLenBefore = statuses.length;
      client.connect({});
      expect(statuses.length).toBe(statusLenBefore);
      client.disconnect();
    });

    it('handles subscribe-only lifecycle, ticket auth, missing EventSource, and disconnect during pending reconnect', async () => {
      vi.useFakeTimers();
      MockEventSource.instances = [];
      vi.stubGlobal('EventSource', MockEventSource as unknown as typeof EventSource);

      // Subscribe without connect opens connection and disconnects when last subscriber leaves
      const subClient = new RealtimeClient();
      const u1 = subClient.subscribe({});
      const u2 = subClient.subscribe({});
      expect(MockEventSource.instances).toHaveLength(1);
      expect(MockEventSource.instances[0].url).not.toContain('?');
      u1();
      expect(subClient.connectionStatus).toBe('CONNECTING');
      u2();
      expect(subClient.connectionStatus).toBe('DISCONNECTED');

      // Disconnect while reconnect timer is pending prevents reconnect
      subClient.connect({});
      const esPending = MockEventSource.instances[MockEventSource.instances.length - 1];
      esPending.onerror?.(new Event('error'));
      expect(subClient.connectionStatus).toBe('RECONNECTING');
      const countBeforeDisconnect = MockEventSource.instances.length;
      subClient.disconnect();
      vi.advanceTimersByTime(5000);
      expect(MockEventSource.instances.length).toBe(countBeforeDisconnect);

      // Ticket auth path when in-memory token exists
      vi.useRealTimers();
      setStoredToken('sse-jwt');
      server.use(
        http.post('*/api/v1/events/ticket', () => HttpResponse.json({ ticket: 'one-time-ticket' }))
      );
      const ticketClient = new RealtimeClient();
      ticketClient.connect({});
      await vi.waitFor(() => {
        expect(MockEventSource.instances[MockEventSource.instances.length - 1].url).toContain('ticket=one-time-ticket');
      });
      ticketClient.disconnect();

      // Ticket request failure falls back to cookie auth (no ticket param)
      server.use(
        http.post('*/api/v1/events/ticket', () => HttpResponse.json({ error: { code: 'SERVER_ERROR', message: 'fail' } }, { status: 500 }))
      );
      const fallbackClient = new RealtimeClient();
      const beforeFallback = MockEventSource.instances.length;
      fallbackClient.connect({});
      await vi.waitFor(() => {
        expect(MockEventSource.instances.length).toBe(beforeFallback + 1);
      });
      expect(MockEventSource.instances[MockEventSource.instances.length - 1].url).not.toContain('ticket=');
      fallbackClient.disconnect();

      // Missing EventSource sets status to ERROR
      vi.stubGlobal('EventSource', undefined);
      const noEsClient = new RealtimeClient();
      noEsClient.connect({});
      expect(noEsClient.connectionStatus).toBe('ERROR');
    });
  });

  describe('lib boundary helpers', () => {
    it('authRedirect validates types, whitespace, schemes, backslashes, traversal, and custom fallback', () => {
      expect(getSafeRedirectPath('  /app/tasks?tab=1  ')).toBe('/app/tasks?tab=1');
      expect(getSafeRedirectPath(null)).toBe('/app/dashboard');
      expect(getSafeRedirectPath(undefined, '/app/custom')).toBe('/app/custom');
      expect(getSafeRedirectPath(123 as unknown as string)).toBe('/app/dashboard');
      expect(getSafeRedirectPath('')).toBe('/app/dashboard');
      expect(getSafeRedirectPath('   ')).toBe('/app/dashboard');
      expect(getSafeRedirectPath('//app/dashboard')).toBe('/app/dashboard');
      expect(getSafeRedirectPath('/app\\evil')).toBe('/app/dashboard');
      expect(getSafeRedirectPath('/app:evil')).toBe('/app/dashboard');
      expect(getSafeRedirectPath('/app/dir/..')).toBe('/app/dashboard');
      expect(getSafeRedirectPath('/app/../secret')).toBe('/app/dashboard');
      expect(getSafeRedirectPath('../app')).toBe('/app/dashboard');
      expect(getSafeRedirectPath('/login')).toBe('/app/dashboard');
    });

    it('testPath handles empty/whitespace, bare leading slash, ./ only, loading/error/null files, and incomplete list', () => {
      const files = [{ path: 'tests/foo.test.ts' }];
      expect(checkProposedTestPath(null, files)).toBe('UNKNOWN');
      expect(checkProposedTestPath('', files)).toBe('UNKNOWN');
      expect(checkProposedTestPath('   ', files)).toBe('UNKNOWN');
      expect(checkProposedTestPath('./', files)).toBe('UNKNOWN');
      expect(checkProposedTestPath('/', files)).toBe('UNKNOWN');
      expect(checkProposedTestPath('tests/foo.test.ts', files, true, false, true)).toBe('UNKNOWN');
      expect(checkProposedTestPath('tests/foo.test.ts', files, false, true, true)).toBe('UNKNOWN');
      expect(checkProposedTestPath('tests/foo.test.ts', null, false, false, true)).toBe('UNKNOWN');

      expect(checkProposedTestPath('/tests/foo.test.ts', files)).toBe('EXISTS');
      expect(checkProposedTestPath('./TESTS\\Foo.test.ts   ', files)).toBe('EXISTS');
      expect(checkProposedTestPath('Tests/Foo.test.ts', [{ path: 'TESTS/foo.test.ts' }])).toBe('EXISTS');
      expect(checkProposedTestPath('src/new.test.ts', [{ path: 'src/other.test.ts' }], false, false, true)).toBe('NEW');
      expect(checkProposedTestPath('src/new.test.ts', [{ path: 'src/other.test.ts' }], false, false, false)).toBe('UNKNOWN');
    });

    it('sourceReference covers normalization, exact vs boundary suffix matching, equality, and range formatting', () => {
      const makeFile = (path: string): RepositoryFile => ({
        id: path,
        path,
        language: 'python',
        size_bytes: 10,
        line_count: 5,
        content_hash: 'h1',
        last_indexed_at: null,
      });

      expect(normalizeFilePath(null)).toBe('');
      expect(normalizeFilePath(undefined)).toBe('');
      expect(normalizeFilePath('  ./SRC\\App.PY  ')).toBe('src/app.py');
      expect(normalizeFilePath('/app.py')).toBe('app.py');

      const files = [makeFile('src/app.py'), makeFile('src/myapp.py')];
      expect(findMatchingRepositoryFile(files, '')).toBeUndefined();
      expect(findMatchingRepositoryFile(files, '   ')).toBeUndefined();
      expect(findMatchingRepositoryFile(files, './')).toBeUndefined();
      expect(findMatchingRepositoryFile([], 'src/app.py')).toBeUndefined();
      expect(findMatchingRepositoryFile(null as unknown as RepositoryFile[], 'src/app.py')).toBeUndefined();

      // Exact match wins over suffix match
      const exactAndSuffix = [makeFile('pkg/app.py'), makeFile('app.py')];
      expect(findMatchingRepositoryFile(exactAndSuffix, 'app.py')?.path).toBe('app.py');

      // Suffix match in both directions at '/' boundary
      expect(findMatchingRepositoryFile([makeFile('src/app.py')], 'app.py')?.path).toBe('src/app.py');
      expect(findMatchingRepositoryFile([makeFile('app.py')], 'repo/src/app.py')?.path).toBe('app.py');

      // Non-boundary suffix MUST NOT match
      expect(findMatchingRepositoryFile([makeFile('src/myapp.py')], 'app.py')).toBeUndefined();
      expect(findMatchingRepositoryFile([makeFile('app.py')], 'myapp.py')).toBeUndefined();

      // isSourceReferenceEqual
      expect(isSourceReferenceEqual(null, null)).toBe(false);
      expect(isSourceReferenceEqual({ file_path: 'a.py', start_line: 1 }, null)).toBe(false);
      expect(isSourceReferenceEqual(null, { file_path: 'a.py', start_line: 1 })).toBe(false);
      expect(isSourceReferenceEqual({ file_path: 'a.py', start_line: 10 }, { file_path: 'b.py', start_line: 10 })).toBe(false);
      expect(isSourceReferenceEqual({ file_path: 'a.py', start_line: 10 }, { file_path: 'a.py', start_line: 11 })).toBe(false);
      expect(isSourceReferenceEqual({ file_path: 'a.py', start_line: 10, end_line: 12 }, { file_path: 'a.py', start_line: 10 })).toBe(true);
      expect(isSourceReferenceEqual({ file_path: 'a.py', start_line: 10 }, { file_path: 'a.py', start_line: 10, end_line: 12 })).toBe(true);
      expect(isSourceReferenceEqual({ file_path: 'a.py', start_line: 10, end_line: 12 }, { file_path: 'a.py', start_line: 10, end_line: 12 })).toBe(true);
      expect(isSourceReferenceEqual({ file_path: 'a.py', start_line: 10, end_line: 12 }, { file_path: 'a.py', start_line: 10, end_line: 13 })).toBe(false);

      // formatSourceRange
      expect(formatSourceRange(null)).toBe('');
      expect(formatSourceRange(undefined)).toBe('');
      expect(formatSourceRange({ file_path: '' })).toBe('');
      expect(formatSourceRange({ file_path: 'a.py' })).toBe('a.py');
      expect(formatSourceRange({ file_path: 'a.py', start_line: 10 })).toBe('a.py:10');
      expect(formatSourceRange({ file_path: 'a.py', start_line: 10, end_line: 10 })).toBe('a.py:10');
      expect(formatSourceRange({ file_path: 'a.py', start_line: 10, end_line: 15 })).toBe('a.py:10-15');
    });
  });
});
