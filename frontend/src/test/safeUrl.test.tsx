import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { getSafeExternalUrl } from '../lib/safeUrl';
import { getGitHubAppInstallationUrl } from '../lib/utils';
import { SafeExternalLink } from '../components/shared/SafeExternalLink';

// SEC-05: URLs from the API or build config must never become javascript:/data: links.

describe('getSafeExternalUrl', () => {
  it.each([
    'https://github.com/org/repo/pull/12',
    'https://github.com/org/repo/issues/3?tab=comments#issuecomment-1',
    '  https://github.com/apps/x/installations/new  ',
  ])('allows https URL %s', (raw) => {
    expect(getSafeExternalUrl(raw)).toBe(new URL(raw.trim()).toString());
  });

  it.each([
    'javascript:alert(1)',
    'JavaScript:alert(document.cookie)',
    '  javascript:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'vbscript:msgbox(1)',
    'file:///etc/passwd',
    'ftp://example.com/file',
    '/issues/1',
    'github.com/org/repo',
    '//evil.example.com/x',
    'https://',
    'not a url',
    '',
    '   ',
  ])('rejects %s', (raw) => {
    expect(getSafeExternalUrl(raw)).toBeNull();
  });

  it('rejects missing values', () => {
    expect(getSafeExternalUrl(undefined)).toBeNull();
    expect(getSafeExternalUrl(null)).toBeNull();
  });

  it('allows http only for localhost during development', () => {
    // Vitest runs with import.meta.env.DEV = true.
    expect(getSafeExternalUrl('http://localhost:5173/x')).toBe('http://localhost:5173/x');
    expect(getSafeExternalUrl('http://127.0.0.1:8000/x')).toBe('http://127.0.0.1:8000/x');
    expect(getSafeExternalUrl('http://example.com/x')).toBeNull();
  });
});

describe('SafeExternalLink', () => {
  it('renders a new-tab link for a safe URL', () => {
    render(<SafeExternalLink href="https://github.com/org/repo/pull/1">View PR</SafeExternalLink>);
    const link = screen.getByRole('link', { name: 'View PR' });
    expect(link).toHaveAttribute('href', 'https://github.com/org/repo/pull/1');
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  });

  it('renders nothing for an unsafe URL', () => {
    render(<SafeExternalLink href="javascript:alert(1)">Click me</SafeExternalLink>);
    expect(screen.queryByText('Click me')).not.toBeInTheDocument();
  });

  it('cannot be talked out of noopener by callers', () => {
    render(
      <SafeExternalLink href="https://github.com/x" target="_self" rel="opener">
        Link
      </SafeExternalLink>
    );
    const link = screen.getByRole('link', { name: 'Link' });
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  });
});

describe('getGitHubAppInstallationUrl', () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('uses a configured https install URL', () => {
    vi.stubEnv('VITE_GITHUB_APP_INSTALLATION_URL', 'https://github.com/apps/custom/installations/new');
    expect(getGitHubAppInstallationUrl()).toBe('https://github.com/apps/custom/installations/new');
  });

  it('ignores an unsafe configured URL and falls back to the app slug', () => {
    vi.stubEnv('VITE_GITHUB_APP_INSTALLATION_URL', 'javascript:alert(1)');
    vi.stubEnv('VITE_GITHUB_APP_SLUG', 'my-app');
    expect(getGitHubAppInstallationUrl()).toBe('https://github.com/apps/my-app/installations/new');
  });

  it('rejects a slug that could change the URL path', () => {
    vi.stubEnv('VITE_GITHUB_APP_INSTALLATION_URL', '');
    vi.stubEnv('VITE_GITHUB_APP_SLUG', '../../evil');
    expect(getGitHubAppInstallationUrl()).toBe('https://github.com/apps/ai-dev-platform-local/installations/new');
  });
});
