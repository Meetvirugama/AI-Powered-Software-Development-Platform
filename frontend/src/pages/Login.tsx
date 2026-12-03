import { useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { AlertCircle, Wrench } from 'lucide-react';
import { API_BASE_URL } from '../services/api';
import { devLogin } from '../services/auth';
import { useAuthStore } from '../stores/useAuthStore';
import { getSafeRedirectPath } from '../lib/authRedirect';
import { BrandMark } from '../components/shared/BrandMark';
import { ThemeToggle } from '../components/shared/ThemeToggle';
import { Button } from '../components/ui/Button';
import { CodeFrame, type CodeFrameLine } from '../components/ui/CodeFrame';
import { cn } from '../lib/utils';

type ProofTabId = 'diff' | 'ast' | 'pr';

interface ProofItem {
  id: ProofTabId;
  label: string;
  file: string;
  lineRange: string;
  symbol: string;
  footerNote: string;
  lines: readonly CodeFrameLine[];
}

const PROOF_TABS: readonly ProofItem[] = [
  {
    id: 'diff',
    label: 'Diff Gate',
    file: 'backend/app/services/task_executor.py',
    lineRange: 'L142–L147',
    symbol: 'run_worktree_step()',
    footerNote: 'Isolated git worktree · Human approval boundary · Pass <= 3',
    lines: [
      { num: '142', kind: 'ctx', code: 'async def run_worktree_step(self, step: PlanStep) -> StepResult:' },
      { num: '143', kind: 'del', code: '-   if step.tool_name in {"write_file", "apply_patch"}:' },
      { num: '144', kind: 'add', code: '+   if step.tool_name in APPROVAL_GATED_TOOLS:' },
      { num: '145', kind: 'add', code: '+       decision = await self.gate.wait_for_human(step.task_id, step.id)' },
      { num: '146', kind: 'add', code: '+       if not decision.approved: raise ToolApprovalRejected(step.tool_name)' },
      { num: '147', kind: 'ctx', code: '    return await self.sandbox.run_with_bounded_repair(step, max_repairs=3)' },
    ],
  },
  {
    id: 'ast',
    label: 'AST Query',
    file: 'backend/app/services/retrieval_service.py',
    lineRange: 'L88–L92',
    symbol: 'hybrid_rrf_search()',
    footerNote: '7 Tree-sitter parsers · pgvector HNSW + FTS + 1-hop graph',
    lines: [
      { num: '88', kind: 'ctx', code: 'async def hybrid_rrf_search(repo_id: UUID, query: str, top_k: int = 8):' },
      { num: '89', kind: 'focus', code: '    vec = await pgvector_hnsw_search(repo_id, embed_jina_768(query))' },
      { num: '90', kind: 'focus', code: '    fts = await postgres_tsvector_rank(repo_id, query)' },
      { num: '91', kind: 'ctx', code: '    fused = reciprocal_rank_fusion(vec, fts, k=60)' },
      { num: '92', kind: 'ctx', code: '    return await expand_1hop_callers_and_rerank(fused, limit=top_k)' },
    ],
  },
  {
    id: 'pr',
    label: 'Draft PR',
    file: 'backend/app/api/v1/endpoints/tasks.py',
    lineRange: 'L312–L316',
    symbol: 'publish_draft_pr()',
    footerNote: 'Verification checks required · Pushes branch with draft=True',
    lines: [
      { num: '312', kind: 'ctx', code: '@router.post("/tasks/{task_id}/publish-pr", response_model=DraftPRResponse)' },
      { num: '313', kind: 'ctx', code: 'async def publish_draft_pr(task_id: UUID, user: CurrentUser):' },
      { num: '314', kind: 'focus', code: '    task = await task_service.require_verified_completion(task_id, user.id)' },
      { num: '315', kind: 'add', code: '+   pr = await github_app.create_pull_request(branch=task.branch, draft=True)' },
      { num: '316', kind: 'ctx', code: '    return DraftPRResponse(url=pr.html_url, checks=task.verification_summary)' },
    ],
  },
] as const;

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
  const [activeTab, setActiveTab] = useState<ProofTabId>('diff');
  const [searchParams] = useSearchParams();
  const errorParam = searchParams.get('error');
  const redirectParam = searchParams.get('redirect');
  const displayError = authError ?? errorParam;
  const currentProof = PROOF_TABS.find((t) => t.id === activeTab) ?? PROOF_TABS[0];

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
      console.error('Dev login failed:', err);
    }
  }

  return (
    <div className="flex min-h-svh flex-col bg-background text-foreground">
      {/* Top bar */}
      <header className="mx-auto flex h-14 w-full max-w-6xl items-center justify-between px-6 lg:px-10">
        <div className="flex items-center gap-2.5">
          <BrandMark />
          <span className="text-sm font-semibold tracking-tight text-foreground">
            Code Intelligence
          </span>
        </div>
        <ThemeToggle showLabel />
      </header>

      {/* Asymmetric Precision Split Hero */}
      <main className="mx-auto flex w-full max-w-6xl flex-1 items-center px-6 py-8 lg:px-10">
        <div className="grid w-full items-center gap-10 lg:grid-cols-12 lg:gap-12">
          <section className="space-y-6 lg:col-span-5">
            <div className="space-y-3">
              <h1 className="text-[2rem] sm:text-[2.5rem] font-semibold tracking-[-0.025em] leading-[1.08] text-foreground">
                Search symbols. Review diffs. Ship PRs.
              </h1>
              <p className="max-w-[44ch] text-sm sm:text-[15px] leading-relaxed text-muted-foreground">
                Tree-sitter indexing across 7 languages, static bug scanning, unit test synthesis, and human-approved coding tasks.
              </p>
            </div>

            {displayError && (
              <div
                role="alert"
                className="flex items-start gap-2.5 rounded-md border border-destructive/30 border-l-2 border-l-destructive bg-destructive/8 p-3 text-xs"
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
                  className="w-full sm:w-auto font-semibold"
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

              <p className="text-xs text-muted-foreground">
                HTTP-only cookie session · Read-only repository metadata until approved
              </p>
            </div>
          </section>

          <section className="ci-proof-reveal lg:col-span-7" aria-label="Product workflow preview">
            <div className="mb-2.5 flex items-center gap-4 border-b border-border" role="tablist" aria-label="Workflow preview">
              {PROOF_TABS.map((tab) => {
                const selected = tab.id === activeTab;
                return (
                  <button
                    key={tab.id}
                    type="button"
                    role="tab"
                    aria-selected={selected}
                    onClick={() => setActiveTab(tab.id)}
                    className={cn(
                      '-mb-px border-b-2 pb-2 text-xs font-medium transition-colors cursor-pointer',
                      selected
                        ? 'border-foreground text-foreground'
                        : 'border-transparent text-muted-foreground hover:text-foreground'
                    )}
                  >
                    {tab.label}
                  </button>
                );
              })}
            </div>

            <CodeFrame
              file={currentProof.file}
              lineRange={currentProof.lineRange}
              symbol={currentProof.symbol}
              lines={currentProof.lines}
              footerNote={currentProof.footerNote}
            />
          </section>
        </div>
      </main>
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
