import { afterEach, describe, expect, it, vi } from 'vitest';
import { getSafeExternalUrl } from '../lib/safeUrl';
import { getGitHubAppInstallationUrl } from '../lib/utils';

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('getSafeExternalUrl', () => {
  it('allows valid https URLs and normalizes them', () => {
    expect(getSafeExternalUrl('https://github.com/org/repo/issues/1')).toBe(
      'https://github.com/org/repo/issues/1'
    );
    expect(getSafeExternalUrl('https://github.com/org/repo/pull/42?w=1#diff-0')).toBe(
      'https://github.com/org/repo/pull/42?w=1#diff-0'
    );
    expect(getSafeExternalUrl('  HTTPS://github.com/apps/my-app/installations/new  ')).toBe(
      'https://github.com/apps/my-app/installations/new'
    );
  });

  it('rejects javascript:, data:, vbscript:, and other dangerous or non-http schemes', () => {
    expect(getSafeExternalUrl('javascript:alert(1)')).toBeNull();
    expect(getSafeExternalUrl('JAVASCRIPT:alert(1)')).toBeNull();
    expect(getSafeExternalUrl('  javascript:alert(document.cookie)  ')).toBeNull();
    expect(getSafeExternalUrl('data:text/html,<script>alert(1)</script>')).toBeNull();
    expect(getSafeExternalUrl('vbscript:msgbox(1)')).toBeNull();
    expect(getSafeExternalUrl('file:///etc/passwd')).toBeNull();
    expect(getSafeExternalUrl('ftp://example.com/file')).toBeNull();
    expect(getSafeExternalUrl('mailto:user@example.com')).toBeNull();
  });

  it('rejects malformed URLs, relative paths, and empty or nullish inputs', () => {
    expect(getSafeExternalUrl(null)).toBeNull();
    expect(getSafeExternalUrl(undefined)).toBeNull();
    expect(getSafeExternalUrl('')).toBeNull();
    expect(getSafeExternalUrl('   ')).toBeNull();
    expect(getSafeExternalUrl('not a valid url')).toBeNull();
    expect(getSafeExternalUrl('https://')).toBeNull();
    expect(getSafeExternalUrl('/issues/1')).toBeNull();
    expect(getSafeExternalUrl('//evil.com/phish')).toBeNull();
    expect(getSafeExternalUrl('github.com/org/repo')).toBeNull();
  });

  it('rejects non-localhost http URLs even in development', () => {
    vi.stubEnv('DEV', true);
    expect(getSafeExternalUrl('http://github.com/org/repo')).toBeNull();
    expect(getSafeExternalUrl('http://example.com')).toBeNull();
  });

  it('allows localhost http URLs only in development mode', () => {
    vi.stubEnv('DEV', true);
    expect(getSafeExternalUrl('http://localhost:8000/callback')).toBe(
      'http://localhost:8000/callback'
    );
    expect(getSafeExternalUrl('http://127.0.0.1:5173/app')).toBe(
      'http://127.0.0.1:5173/app'
    );
    expect(getSafeExternalUrl('http://[::1]:3000/test')).toBe(
      'http://[::1]:3000/test'
    );

    vi.stubEnv('DEV', false);
    expect(getSafeExternalUrl('http://localhost:8000/callback')).toBeNull();
    expect(getSafeExternalUrl('http://127.0.0.1:5173/app')).toBeNull();
    expect(getSafeExternalUrl('http://[::1]:3000/test')).toBeNull();
  });
});

describe('getGitHubAppInstallationUrl', () => {
  it('returns the default GitHub App installation URL when no custom env is set', () => {
    vi.stubEnv('VITE_GITHUB_APP_INSTALLATION_URL', '');
    vi.stubEnv('VITE_GITHUB_APP_SLUG', '');
    expect(getGitHubAppInstallationUrl()).toBe(
      'https://github.com/apps/ai-dev-platform-local/installations/new'
    );
  });

  it('uses a valid https custom installation URL', () => {
    vi.stubEnv(
      'VITE_GITHUB_APP_INSTALLATION_URL',
      'https://github.com/organizations/acme/settings/installations/123'
    );
    expect(getGitHubAppInstallationUrl()).toBe(
      'https://github.com/organizations/acme/settings/installations/123'
    );
  });

  it('rejects unsafe custom installation URLs and falls back to a safe https URL', () => {
    vi.stubEnv('VITE_GITHUB_APP_INSTALLATION_URL', 'javascript:alert(1)');
    vi.stubEnv('VITE_GITHUB_APP_SLUG', 'my-org-app');
    expect(getGitHubAppInstallationUrl()).toBe(
      'https://github.com/apps/my-org-app/installations/new'
    );

    vi.stubEnv('VITE_GITHUB_APP_INSTALLATION_URL', 'data:text/html,<script>alert(1)</script>');
    expect(getGitHubAppInstallationUrl()).toBe(
      'https://github.com/apps/my-org-app/installations/new'
    );

    vi.stubEnv('VITE_GITHUB_APP_INSTALLATION_URL', 'http://evil.example.com/install');
    expect(getGitHubAppInstallationUrl()).toBe(
      'https://github.com/apps/my-org-app/installations/new'
    );
  });
});
