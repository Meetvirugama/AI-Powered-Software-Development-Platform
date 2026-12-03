import { onCLS, onFCP, onINP, onLCP, onTTFB, type Metric } from 'web-vitals';

export function startWebVitals() {
  const configuredEndpoint = import.meta.env.VITE_RUM_ENDPOINT?.trim();
  let endpoint: string | undefined;
  if (configuredEndpoint) {
    try {
      const url = new URL(configuredEndpoint, window.location.origin);
      if (url.origin === window.location.origin && !url.pathname.startsWith('//') &&
          !url.search && !url.hash && !url.username && !url.password) {
        endpoint = url.pathname;
      }
    } catch {
      // Invalid telemetry configuration must never affect the application.
    }
  }

  const report = ({ name, value, delta, rating }: Metric) => {
    const payload = { name, value, delta, rating };
    if (import.meta.env.DEV) {
      console.debug('Web Vitals', payload);
    } else if (endpoint) {
      navigator.sendBeacon?.(endpoint, JSON.stringify(payload));
    }
  };

  onCLS(report);
  onFCP(report);
  onINP(report);
  onLCP(report);
  onTTFB(report);
}
