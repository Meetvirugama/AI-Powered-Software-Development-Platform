/**
 * Validates URLs that come from the API or build config before they are used as link targets.
 *
 * Only absolute https: URLs are allowed (plus http: on localhost during development), so a value
 * such as `javascript:alert(1)`, `data:text/html,...` or `vbscript:` can never become a clickable link.
 */

const LOCAL_DEV_HOSTS = new Set(['localhost', '127.0.0.1', '[::1]']);

export function getSafeExternalUrl(raw?: string | null): string | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;

  let parsed: URL;
  try {
    // No base URL: relative or scheme-less values are rejected rather than resolved.
    parsed = new URL(trimmed);
  } catch {
    return null;
  }

  if (parsed.protocol === 'https:') return parsed.toString();
  if (parsed.protocol === 'http:' && import.meta.env.DEV && LOCAL_DEV_HOSTS.has(parsed.hostname)) {
    return parsed.toString();
  }
  return null;
}
