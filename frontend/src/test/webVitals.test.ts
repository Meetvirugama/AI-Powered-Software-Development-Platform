import { afterEach, describe, expect, it, vi } from 'vitest';
import { onCLS, onFCP, onINP, onLCP, onTTFB, type LCPMetric } from 'web-vitals';
import { startWebVitals } from '../lib/webVitals';

vi.mock('web-vitals', () => ({
  onCLS: vi.fn(), onFCP: vi.fn(), onINP: vi.fn(), onLCP: vi.fn(), onTTFB: vi.fn(),
}));

const registrations = [onCLS, onFCP, onINP, onLCP, onTTFB];

afterEach(() => {
  vi.clearAllMocks();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

describe('Web Vitals reporting', () => {
  it('registers all five metrics and sends only numeric readings, name, and rating', () => {
    vi.stubEnv('DEV', false);
    vi.stubEnv('VITE_RUM_ENDPOINT', '/api/v1/rum');
    const send = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('fetch', send);
    startWebVitals();

    for (const register of registrations) {
      expect(register).toHaveBeenCalledOnce();
    }
    const report = vi.mocked(onLCP).mock.calls[0][0];
    report({ name: 'LCP', value: 1200, delta: 200, rating: 'good',
      id: 'private-id', entries: [{ name: 'private-url' }] } as LCPMetric);
    expect(send).toHaveBeenCalledWith('/api/v1/rum', {
      method: 'POST',
      body: JSON.stringify({ name: 'LCP', value: 1200, delta: 200, rating: 'good' }),
      keepalive: true,
      mode: 'same-origin',
      credentials: 'omit',
      redirect: 'error',
      referrerPolicy: 'no-referrer',
    });
  });

  it.each(['', 'https://collector.invalid/vitals', '/rum?session=private', `${window.location.origin}//offsite.invalid`])(
    'does not send to an unconfigured or unsafe endpoint (%s)', (endpoint) => {
      vi.stubEnv('DEV', false);
      vi.stubEnv('VITE_RUM_ENDPOINT', endpoint);
      const send = vi.fn().mockResolvedValue(undefined);
      vi.stubGlobal('fetch', send);
      startWebVitals();
      vi.mocked(onFCP).mock.calls[0][0]({
        name: 'FCP', value: 1, delta: 1, rating: 'good',
        id: 'private-id', entries: [], navigationType: 'navigate', navigationId: 17,
      });
      expect(send).not.toHaveBeenCalled();
    }
  );
});
