/**
 * Validate and sanitize external URLs before rendering them into links or opening them.
 *
 * Allows only `https:` URLs in production, plus `http:` on localhost in development mode.
 * Rejects dangerous or non-external schemes (`javascript:`, `data:`, `vbscript:`, etc.)
 * as well as relative or malformed URLs.
 */
export function getSafeExternalUrl(raw?: string | null): string | null {
  if (!raw || typeof raw !== 'string') {
    return null;
  }

  const trimmed = raw.trim();
  if (!trimmed) {
    return null;
  }

  try {
    const parsed = new URL(trimmed);

    if (parsed.protocol === 'https:') {
      return parsed.toString();
    }

    if (
      import.meta.env.DEV &&
      parsed.protocol === 'http:' &&
      (parsed.hostname === 'localhost' ||
        parsed.hostname === '127.0.0.1' ||
        parsed.hostname === '[::1]')
    ) {
      return parsed.toString();
    }

    return null;
  } catch {
    return null;
  }
}
