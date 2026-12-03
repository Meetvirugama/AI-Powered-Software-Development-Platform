import { useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { AlertCircle, Check, Wrench } from 'lucide-react';
import { API_BASE_URL } from '../services/api';
import { devLogin } from '../services/auth';
import { useAuthStore } from '../stores/useAuthStore';
import { getSafeRedirectPath } from '../lib/authRedirect';
import { BrandMark } from '../components/shared/BrandMark';
import { ThemeToggle } from '../components/shared/ThemeToggle';
import { Button } from '../components/ui/Button';
import { useShake } from '../hooks/useShake';
import { cn } from '../lib/utils';

function getAuthErrorMessage(err: unknown, fallback: string): string {
  if (err && typeof err === 'object' && 'message' in err) {
    const msg = (err as { message?: unknown }).message;
    if (typeof msg === 'string' && msg.trim()) {
      return msg.trim();
    }
  }
  return fallback;
}

export function Login() {
  const [isRedirecting, setIsRedirecting] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const [patchApplied, setPatchApplied] = useState(false);
  const [searchParams] = useSearchParams();
  const errorParam = searchParams.get('error');
  const redirectParam = searchParams.get('redirect');
  const displayError = authError ?? errorParam;
  const { shakeClassName, triggerShake } = useShake(Boolean(errorParam));

  function handleGitHubLogin() {
    setAuthError(null);
    setIsRedirecting(true);
    if (redirectParam && typeof sessionStorage !== 'undefined') {
      sessionStorage.setItem('auth_redirect', redirectParam);
    }
    const currentOrigin = typeof window !== 'undefined' ? window.location.origin : '';
    const callbackUrl = currentOrigin ? `${currentOrigin}/auth/callback` : '';
    const loginUrl = callbackUrl
      ? `${API_BASE_URL}/auth/github/login?redirect_url=${encodeURIComponent(callbackUrl)}`
      : `${API_BASE_URL}/auth/github/login`;
    window.location.href = loginUrl;
  }

  const devLoginTarget = (import.meta.env.VITE_DEV_LOGIN as string) || '';

  async function handleDevLogin() {
    if (!devLoginTarget) return;
    setAuthError(null);
    setIsRedirecting(true);
    try {
      const user = await devLogin(devLoginTarget);
      useAuthStore.getState().setUser(user);
      const rawDest =
        redirectParam ||
        (typeof sessionStorage !== 'undefined' ? sessionStorage.getItem('auth_redirect') : null);
      if (typeof sessionStorage !== 'undefined') {
        sessionStorage.removeItem('auth_redirect');
      }
      window.location.href = getSafeRedirectPath(rawDest);
    } catch (err) {
      setIsRedirecting(false);
      setAuthError(
        getAuthErrorMessage(err, 'Quick dev sign-in failed. Please verify the backend is running.')
      );
      triggerShake();
      console.error('Dev login failed:', err);
    }
  }

  return (
    <div className="flex min-h-svh flex-col bg-background text-foreground">
      {/* Minimal header aligned cleanly with content column edges */}
      <header className="mx-auto flex h-16 w-full max-w-[1320px] items-center justify-between px-6 lg:px-12">
        <a
          href="#login-main"
          className="sr-only focus:not-sr-only focus:fixed focus:left-4 focus:top-4 focus:z-50 focus:rounded-md focus:bg-cta focus:px-3 focus:py-2 focus:text-sm focus:font-medium focus:text-cta-foreground"
        >
          Skip to main content
        </a>
        <div className="flex items-center gap-2.5">
          <BrandMark />
          <span className="text-[15px] font-medium tracking-tight text-foreground">
            MoonLit
          </span>
        </div>
        <ThemeToggle showLabel />
      </header>

      {/* Precision Split Hero: plain copy left, true-size cropped diff review panel right */}
      <main id="login-main" className="mx-auto flex w-full max-w-[1320px] flex-1 items-center px-6 py-8 lg:px-12">
        <section className="grid w-full grid-cols-1 items-center gap-8 lg:grid-cols-12 lg:gap-12">
          <div className="min-w-0 space-y-6 lg:col-span-5">
            <div className="space-y-4">
              <h1 className="text-[2.125rem] sm:text-[2.75rem] font-medium tracking-[-0.03em] leading-[1.06] text-foreground">
                Code intelligence for GitHub repositories
              </h1>
              <p className="max-w-[44ch] text-base leading-[1.6] text-foreground/85">
                Index callers across 7 Tree-sitter languages, inspect security findings, and approve isolated git worktree changes before opening a draft pull request.
              </p>
            </div>

            {displayError && (
              <div
                role="alert"
                className={cn(
                  'flex items-start gap-2.5 rounded-md border border-destructive/40 border-l-2 border-l-destructive bg-destructive/8 p-3 text-[13px]',
                  shakeClassName
                )}
              >
                <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-destructive" aria-hidden="true" />
                <div className="min-w-0">
                  <p className="font-semibold text-destructive">Authentication failed</p>
                  <p className="mt-0.5 break-words text-muted-foreground">{displayError}</p>
                </div>
              </div>
            )}

            <div className="space-y-3 pt-1">
              <div className="flex flex-col gap-2.5 sm:flex-row sm:flex-wrap sm:items-center">
                <Button
                  variant="cta"
                  size="lg"
                  onClick={handleGitHubLogin}
                  isLoading={isRedirecting}
                  className="w-full sm:w-auto font-medium"
                >
                  {!isRedirecting && <GitHubIcon />}
                  <span>{isRedirecting ? 'Connecting to GitHub…' : 'Continue with GitHub'}</span>
                </Button>

                {import.meta.env.DEV && Boolean(devLoginTarget) && (
                  <Button
                    variant="secondary"
                    size="lg"
                    onClick={handleDevLogin}
                    disabled={isRedirecting}
                    className="w-full sm:w-auto"
                  >
                    <Wrench className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
                    <span>Quick Dev Sign-In (Local Workspace)</span>
                  </Button>
                )}
              </div>

              <p className="text-[13px] text-muted-foreground">
                HTTP-only GitHub OAuth session · Read-only repository metadata until approved
              </p>
            </div>
          </div>

          {/* True-size cropped product frame inside lit panel (no tabs, no generic toolbar) */}
          <div className="ci-stage-enter min-w-0 lg:col-span-7" aria-label="Task diff review preview">
            <div className="ci-studio-stage ci-card-surface overflow-hidden rounded-xl border border-border pt-5 pl-5 sm:pt-8 sm:pl-8">
              <div className="overflow-hidden rounded-tl-lg border-t border-l border-border bg-card shadow-lg">
                {/* Diff file header */}
                <div className="flex h-10 items-center justify-between gap-3 border-b border-border bg-muted/40 px-3.5 font-mono text-[12px]">
                  <div className="flex min-w-0 items-center gap-1.5">
                    <span className="text-muted-foreground hidden sm:inline">services /</span>
                    <span className="truncate font-medium text-foreground">task_executor.py</span>
                  </div>
                  <div className="flex shrink-0 items-center gap-2 tabular-nums">
                    <span className="text-emerald-600 dark:text-emerald-400">
                      {patchApplied ? '+4' : '+3'}
                    </span>
                    <span className="text-destructive">−1</span>
                  </div>
                </div>

                {/* Hunk header */}
                <div className="border-b border-border bg-muted/20 px-4 py-1.5 font-mono text-[12px] text-muted-foreground truncate">
                  @@ -142,6 +142,7 @@ async def run_worktree_step(step)
                </div>

                {/* Unified diff lines with old | new tabular gutters */}
                <div className="font-mono text-[12px] leading-6 tabular-nums">
                  <DiffRow oldNum="142" newNum="142" code="  if step.requires_approval:" />
                  <DiffRow
                    oldNum="143"
                    newNum=""
                    kind="del"
                    code="    return await sandbox.apply(step)"
                  />
                  {patchApplied && (
                    <DiffRow
                      oldNum=""
                      newNum="143"
                      kind="add"
                      code="    await approval_gate.wait_for_human(step.id)"
                    />
                  )}
                  <DiffRow
                    oldNum="144"
                    newNum={patchApplied ? '144' : '143'}
                    kind={patchApplied ? 'ctx' : 'focus'}
                    code="  return await sandbox.execute(step, max_repairs=3)"
                  />

                  {/* Inline review suggestion anchored to L144 with single 2px accent edge */}
                  <div className="relative border-y border-border bg-muted/30 py-3 pl-5 pr-3.5 sm:pl-[84px] sm:pr-4 font-sans">
                    <span
                      aria-hidden="true"
                      className="absolute left-3 sm:left-[70px] top-3 bottom-3 w-[2px] rounded-full bg-signal"
                    />
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2 text-[13px]">
                        <span className="font-medium text-foreground">Worktree Gate</span>
                        <span className="text-muted-foreground">Plan policy</span>
                      </div>
                      <button
                        type="button"
                        aria-pressed={patchApplied}
                        onClick={() => setPatchApplied((prev) => !prev)}
                        className={cn(
                          'inline-flex min-h-[44px] sm:min-h-0 sm:h-7 items-center gap-1.5 rounded-md px-3 sm:px-2.5 text-[12px] font-medium cursor-pointer',
                          patchApplied
                            ? 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-300 border border-emerald-500/25'
                            : 'bg-primary text-primary-foreground hover:opacity-90'
                        )}
                      >
                        {patchApplied && <Check className="h-3 w-3" aria-hidden="true" />}
                        <span>{patchApplied ? 'Applied' : 'Apply guard'}</span>
                      </button>
                    </div>
                    <p className="mt-1 text-[13px] leading-relaxed text-foreground/80 max-w-[54ch]">
                      Enforce explicit approval via{' '}
                      <code className="inline-block rounded bg-muted px-1 py-0.5 font-mono text-[12px] text-foreground break-words max-w-full align-baseline">
                        approval_gate.wait_for_human
                      </code>{' '}
                      prior to sandbox writes.
                    </p>
                  </div>

                  <DiffRow
                    oldNum="145"
                    newNum={patchApplied ? '145' : '144'}
                    code="  await verification.run_suite(step.tests)"
                  />
                  <DiffRow
                    oldNum="146"
                    newNum={patchApplied ? '146' : '145'}
                    code="  return await github_app.open_draft_pr(step.branch)"
                  />
                </div>
              </div>
            </div>
          </div>
        </section>
      </main>
    </div>
  );
}

function DiffRow({
  oldNum,
  newNum,
  code,
  kind = 'ctx',
}: {
  oldNum: string;
  newNum: string;
  code: string;
  kind?: 'ctx' | 'del' | 'add' | 'focus';
}) {
  return (
    <div
      className={cn(
        'grid grid-cols-[34px_34px_minmax(0,1fr)] items-center',
        kind === 'add' && 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-300',
        kind === 'del' && 'bg-destructive/10 text-destructive',
        kind === 'focus' && 'bg-accent/55'
      )}
    >
      <span className="select-none bg-muted/25 pr-2 text-right text-[11px] text-muted-foreground">
        {oldNum}
      </span>
      <span className="select-none bg-muted/25 pr-2 text-right text-[11px] text-muted-foreground">
        {newNum}
      </span>
      <pre className="truncate px-3">
        <span className="mr-2 select-none opacity-90">
          {kind === 'add' ? '+' : kind === 'del' ? '−' : ' '}
        </span>
        {code}
      </pre>
    </div>
  );
}

function GitHubIcon() {
  return (
    <svg height="16" width="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
      <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z" />
    </svg>
  );
}
