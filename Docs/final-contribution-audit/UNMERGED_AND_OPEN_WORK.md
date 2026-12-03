# Unmerged, Open, Partially Integrated, and Superseded Work Register

**Audit Date:** December 3, 2026  
**Repository:** `Meetvirugama/AI-Powered-Software-Development-Platform`  
**Audited `origin/main` Head:** `5b484a8`  
**Scope:** Internal repository evidence register documenting every meaningful open, closed-unmerged, partially integrated, and superseded PR, branch, and formal proposal across the project history so that non-main contributions are recognized accurately without misrepresenting them as merged functionality.

---

## Classification Key

| Classification | Definition |
|---|---|
| **Open / under review** | Implementation exists in an active open PR on GitHub (`git_on_main=False`). |
| **Closed without merge** | Work was submitted in a PR, branch, or issue proposal that did not land on `origin/main` (`git_on_main=False`). |
| **Partially integrated** | A compatible subset or evolved equivalent was incorporated into `origin/main`, while remaining code/UI/branch changes stayed unmerged. |
| **Superseded** | An earlier PR or set of individual PRs was intentionally replaced cleanly by a consolidated or redesigned implementation. |

---

## 1. Open / Under Review Work (`5` PRs)

### 1.1 Consolidated Performance & Scalability Hardening (`PR #312`)
- **Contributor:** Dharmraj Vaghela (`Dharmraj06`, Enrollment `202401236`)
- **Evidence Reference:** Open `PR #312` (`origin/Dharmraj06/performance-hardening`, head commit `f051b4f`), 60 changed files (`+4,491 / -1,018` lines), consolidating commits `bb9315c..4217b67` from individual tracks `PR #304`–`#311`.
- **Classification:** `Open / under review`
- **What Was Implemented:**
  - **Font Loading & Edge Cache Policy (`PERF-01`):** Self-hosts variable font packages, updates `frontend/src/index.css` and `frontend/src/main.tsx`, and adds immutable static asset `Cache-Control` rules in `vercel.json` and `frontend/vercel.json`.
  - **Repository Metrics Caching & SQL Pagination (`PERF-02`):** Adds database-level pagination in `TaskRepository` and `backend/app/api/routes/tasks.py`, plus Redis metrics caching and ETag bypass logic in `backend/app/api/routes/repositories.py`.
  - **Debounced Search, Bounded Pagination & Tie-Breaker Ordering (`PERF-03`):** Introduces debounced search in `frontend/src/pages/Tasks.tsx` and `frontend/src/components/ImportIssueForm.tsx`, enforces bounded pagination limits, and adds deterministic tie-breaker sorting (`7570969`).
  - **Skeletons, Request Cancellation & Optimistic Updates (`PERF-04`):** Adds `frontend/src/components/Skeletons.tsx`, `AbortController` cancellation for in-flight requests, and TanStack Query optimistic mutations in `useTasks.ts` and `useRepositoryChat.ts`.
  - **Bounded OpenTelemetry Tracing & Span Redaction (`PERF-05`):** Implements `RedactingSpanExporter` in `telemetry.py`, OTLP instrumentation wiring in `instrumentation.py`, lifecycle initialization in `lifespan.py`, and exporter bounds in `config.py`.
  - **Idle Web Vitals & Route Splitting (`PERF-06`):** Adds idle Web Vitals capture in `frontend/src/lib/webVitals.ts`, mobile performance script `perf:mobile`, and lazy route/layout loading for `AppLayout`.
  - **Windowed Rendering, Memoized Cards & SSE Backoff (`PERF-07`):** Adds `IntersectionObserver`-backed `WindowedRow.tsx`, `memo`-wrapped cards (`BugScannerView.tsx`, `CodeReviewView.tsx`, `RepositoryCard.tsx`), and exponential/polling backoff in `useRealtimeTasks.ts` and `useRealtimeRepositories.ts`.
  - **Shared HTTP Client Connection Reuse (`PERF-08`):** Introduces `get_shared_http_client()` across `integrations/github/service.py`, `health.py`, and HTTPS Debian runtime packages in `Dockerfile`.
- **What Remains Incomplete / Unverified:** Awaiting final review and merge onto `origin/main`; full CI execution on the consolidated head commit `f051b4f` is not yet merged into production deployment.
- **Why Classified:** Active open PR with complete implementation commits across all 8 tracks, not present on `origin/main`.
- **Whether Equivalent Functionality Was Integrated:** None of the 8 performance tracks exist on `origin/main` as of `5b484a8`.

---

### 1.2 Content Security Policy & Inline Script Removal (`PR #313` / `SEC-01`)
- **Contributor:** Sukun Hiren Dalal (`202401217-sketch`, Enrollment `202401217`)
- **Evidence Reference:** Open `PR #313` (`origin/sec/01-csp-security-headers`, commit `704acf9`, Git commit author `Sukun Dalal`), 5 changed files (`+83 / -18` lines).
- **Classification:** `Open / under review`
- **What Was Implemented:**
  - Moves early theme initialization out of inline `<script>` inside `frontend/index.html` into an external static script `frontend/public/theme-init.js`.
  - Aligns root `vercel.json` and `frontend/vercel.json` HTTP security headers with strict CSP directives (`script-src 'self'`, `object-src 'none'`, `base-uri 'self'`), HSTS, `Permissions-Policy`, scoped `connect-src`, and Google Fonts permissions.
  - Adds backend header verification suite `test_security_headers_and_csp.py`.
- **What Remains Incomplete / Unverified:** Not merged into `origin/main`; live Vercel preview CSP enforcement against production domains remains unmerged.
- **Why Classified:** Open security hardening PR targeting inline script removal and browser header enforcement.
- **Whether Equivalent Functionality Was Integrated:** Earlier Sprint security middleware exists on `main`, but strict `'self'` CSP via external `theme-init.js` and aligned `vercel.json` policies remain unmerged.

---

### 1.3 Source Route RBAC & Role-Aware Navigation/Action Guards (`PR #314` / `SEC-02`)
- **Contributor:** Sukun Hiren Dalal (`202401217-sketch`, Enrollment `202401217`)
- **Evidence Reference:** Open `PR #314` (`origin/sec/02-source-rbac-role-ui`, commit `c7ad334`, Git commit author `Sukun Dalal`), 7 changed files (`+213 / -8` lines).
- **Classification:** `Open / under review`
- **What Was Implemented:**
  - Enforces `require_min_role(UserRole.DEVELOPER)` on `/source/agent-branch`, `/commit`, and `/pr-metadata` in `backend/app/integrations/github/routes.py`.
  - Adds router-level write-guard assertions in `test_rbac_and_api_security.py`.
  - Updates frontend UI role guards to hide the Tools & MCP navigation link for viewers in `AppLayout.tsx` and disable the Ping control for non-`ADMIN` users in `ToolsIntegrationsAdminPage.tsx`, backed by unit test `sec02RoleGuards.test.tsx`.
- **What Remains Incomplete / Unverified:** Not merged onto `origin/main`.
- **Why Classified:** Open PR addressing privilege-boundary gaps on GitHub source mutation endpoints and admin controls.
- **Whether Equivalent Functionality Was Integrated:** No equivalent role guard exists on those specific `/source/*` mutation routes or admin ping controls on `origin/main`.

---

### 1.4 Production API Docs Disabling & Health Readiness Redaction (`PR #315` / `SEC-03`)
- **Contributor:** Sukun Hiren Dalal (`202401217-sketch`, Enrollment `202401217`)
- **Evidence Reference:** Open `PR #315` (`origin/sec/03-hide-docs-redact-health`, commit `fd8732f`, Git commit author `Sukun Dalal`), 4 changed files (`+138 / -7` lines).
- **Classification:** `Open / under review`
- **What Was Implemented:**
  - Adds `api_docs_urls()` in `backend/app/main.py` to disable `/docs`, `/redoc`, and `/openapi.json` when `APP_ENV=production`.
  - Redacts `operations=None` in `/health/ready` inside `health.py` unless the request presents a valid, non-revoked `ADMIN` token.
  - Updates the post-deploy workflow health probe in `.github/workflows/main_ai-powered-dev-platform-api.yml` and adds `test_sec03_docs_and_health_redaction.py`.
- **What Remains Incomplete / Unverified:** Awaiting review and merge onto `origin/main`; deployment pipeline compatibility is modified in the workflow file within the PR.
- **Why Classified:** Open PR hardening unauthenticated production metadata exposure.
- **Whether Equivalent Functionality Was Integrated:** Not yet present on `origin/main`.

---

### 1.5 Auth, Webhook, Events & Search Rate-Limit Coverage (`PR #316` / `SEC-04`)
- **Contributor:** Sukun Hiren Dalal (`202401217-sketch`, Enrollment `202401217`)
- **Evidence Reference:** Open `PR #316` (`origin/sec/04-rate-limit-coverage`, commit `2363496`, Git commit author `Sukun Dalal`), 2 changed files (`+168 / -4` lines).
- **Classification:** `Open / under review`
- **What Was Implemented:**
  - Adds anchored regex rate-limit rules (`^...$`) in `rate_limit.py` for `GET /auth/github/login` (`20/min`), `POST /auth/refresh` (`20/min`), `POST /auth/dev-login` (`10/min`), `/auth/users` (`30/min`), `POST /github/webhook` (`120/min`), `GET /events` (`30/min`), and `POST /repositories/{id}/search` (`30/min`).
  - Introduces `FAIL_SAFE_FALLBACK_RULES` so authentication endpoints fall back to in-memory rate limiting during Redis outages rather than failing open.
  - Adds test coverage in `test_sec04_rate_limit_coverage.py`.
- **What Remains Incomplete / Unverified:** Not merged onto `origin/main`.
- **Why Classified:** Open PR extending anchored throttling and Redis outage fail-safe protections to auth and search endpoints.
- **Whether Equivalent Functionality Was Integrated:** General API rate limiting exists on `main`, but these anchored auth/webhook rules and `FAIL_SAFE_FALLBACK_RULES` remain open in `PR #316`.

---

## 2. Closed Without Merge Work

### 2.1 RAG Prompt-Budget Accounting & Pre-Dispatch Validation (`PR #296`)
- **Contributor:** Dharmraj Vaghela (`Dharmraj06`, Enrollment `202401236`); branch sync commit by Yug Malaviya (`Yug9427`).
- **Evidence Reference:** Closed unmerged `PR #296` (`feature/rag-prompt-budget`), commits `eb46d68..94ace67` by Dharmraj + sync commit `ac292d9` by Yug (`git_on_main=False`).
- **Classification:** `Closed without merge`
- **What Was Implemented:**
  - Added RAG prompt-budget configuration parameters, `RequestTokenEstimate`, `compute_input_token_cap`, and `fit_inventory_files`.
  - Implemented pre-dispatch budget enforcement via `LLMGateway._validate_request_budget()` raising `PromptBudgetExceededError` before oversized requests leave the gateway.
  - Included 7 dedicated test files validating budget accounting and overflow rejection.
- **What Remains Incomplete / Unverified:** Closed without landing on `origin/main`; never active in production request routing.
- **Why Classified:** Complete branch diff exists in PR history (`git_on_main=False`), closed unmerged.
- **Whether Equivalent Functionality Was Integrated:** No equivalent `PromptBudgetExceededError` pre-dispatch gate was merged independently onto `main`.

---

### 2.2 Atomic Repository Index State & Evidence-Level RAG Evaluation (`PR #298`)
- **Contributor:** Dharmraj Vaghela (`Dharmraj06`, Enrollment `202401236`); branch sync commit by Yug Malaviya (`Yug9427`).
- **Evidence Reference:** Closed unmerged `PR #298` (`feature/rag-index-and-evidence-evaluation`), built atop `PR #296` with commit `c2d64f2` by Dharmraj and sync commit `4c059ed` by Yug; 38 changed files (`+5,881 / -341` lines; `git_on_main=False`).
- **Classification:** `Closed without merge`
- **What Was Implemented:**
  - Created `index_state.py` introducing `RepositoryIndexState` and `RepositoryIndexUnavailableError` to track atomic repository index readiness and prevent querying torn/partial index states.
  - Expanded `evaluation.py` by `+1,250` lines with `PinnedSourceLoader`, `EvidenceCase` / `EvidenceTarget`, SHA-256 fixture verification, and `evaluate_evidence_pipeline`.
  - Added `rag_evidence_cases.json` (`+1,030` lines) containing curated ground-truth evidence fixtures.
- **What Remains Incomplete / Unverified:** Closed alongside/following `PR #296`; never merged onto `origin/main`.
- **Why Classified:** Closed without merge (`git_on_main=False`) despite extensive code and test/fixture additions.
- **Whether Equivalent Functionality Was Integrated:** Not integrated into `origin/main` as of `5b484a8`.

---

### 2.3 Bug Detection Line Calibration, Static Fallback & AST Rule Deduplication (`origin/bug-detection-resolved`)
- **Contributors:** Om Vaghela (`OM202401238`, Enrollment `202401238`, commits `1685ce4..97e1245`); branch sync/merge prep by Yug Malaviya (`Yug9427`, commit `17aba86`).
- **Evidence Reference:** Deleted unmerged remote branch `origin/bug-detection-resolved` (`git_on_main=False`, preserved in git commit graph `1685ce4..97e1245` / `17aba86`).
- **Classification:** `Closed without merge`
- **What Was Implemented:**
  - Fixed `base_start_line` range offset calibration across `bugs.py`, `static_bug_scanner.py`, and `bug_candidate_discovery.py` so reported finding line numbers align accurately with multi-line slices.
  - Added static fallback initialization in `lifespan.py` and AST rule deduplication plus sanitizer confidence calibration in `bug_detection_orchestrator.py`.
  - Included regression suite `test_bug_detection_resolved_fixes.py` (`+223` lines).
- **What Remains Incomplete / Unverified:** Branch was deleted before merging onto `origin/main`; runtime behavior against live repositories was not merged.
- **Why Classified:** Substantive bug-detection fix branch verified `on_main=False`.
- **Whether Equivalent Functionality Was Integrated:** Specific `base_start_line` calibration and `test_bug_detection_resolved_fixes.py` from `1685ce4..97e1245` are not on `origin/main`.

---

### 2.4 Sandbox Backend Keyword Argument Test Isolation (`PR #267`)
- **Contributor:** Parth Solanki (`parths1409`, Enrollment `202401263`).
- **Evidence Reference:** Closed unmerged `PR #267`, commit `cf39ceb1` (`git_on_main=False`).
- **Classification:** `Closed without merge`
- **What Was Implemented:** Adjusted `sandbox_backend` keyword argument forwarding and isolated test expectations in runner tests.
- **What Remains Incomplete / Unverified:** Closed without merge.
- **Why Classified:** Minor test-isolation attempt not merged into `main`.
- **Whether Equivalent Functionality Was Integrated:** Task sandbox runner configuration and `sandbox_backend` handling landed through other merged Parth/team commits.

---

### 2.5 Sprint 03 Early Verification & Polish Suite (`PR #136`)
- **Contributor:** Yug Malaviya (`Yug9427`, Enrollment `202401256`).
- **Evidence Reference:** Closed unmerged `PR #136`, commit `4170fd6e` (`git_on_main=False`).
- **Classification:** `Closed without merge`
- **What Was Implemented:** Bundled early Sprint 03 API polish and verification test adjustments.
- **What Remains Incomplete / Unverified:** Closed unmerged as Sprint 03–04 features evolved on other branches.
- **Why Classified:** Closed without direct merge onto `origin/main`.
- **Whether Equivalent Functionality Was Integrated:** API and SSE verification coverage was delivered incrementally across subsequent merged Sprint 04–07 PRs.

---

### 2.6 Tree-sitter Singleton Grammar Registry Proposal (`Issue #260` / `F-42`)
- **Contributor:** Dev Fultariya (`DevFultariya`, Enrollment `202401254`).
- **Evidence Reference:** Closed GitHub `Issue #260` (`F-42`); no backing PR implemented it (`self._parser_cache` remains per-instance in `backend/scanner/parser.py` on `origin/main`).
- **Classification:** `Closed without merge` (Design proposal only; unimplemented)
- **What Was Implemented:** Issue specification proposing a process-wide singleton grammar registry and LRU cache for Tree-sitter parsers. No code PR was authored or merged.
- **What Remains Incomplete / Unverified:** Entire implementation — `backend/scanner/parser.py` on `main` still instantiates `self._parser_cache` per scanner instance.
- **Why Classified:** Formal issue proposal closed without an accompanying code implementation.
- **Whether Equivalent Functionality Was Integrated:** No; only per-instance `self._parser_cache` exists on `main`.

---

## 3. Partially Integrated Work

### 3.1 Planner Stabilization, Fail-Closed Guards, ToolRouter Pooling & MCP Elicitation UI (`PR #297` & Subset `3accec2`)
- **Contributor:** Dev Fultariya (`DevFultariya`, Enrollment `202401254`); compatible integration subset committed by Yug Malaviya (`Yug9427`, Enrollment `202401256`).
- **Evidence Reference:** Closed `PR #297` (`dev/solving`, 11 commits `3e616a2..cde2016` by Dev + sync commit `25471c1` by Yug, `git_on_main=False` as a whole) vs. merged commit `3accec2` integrated via `PR #295` (`git_on_main=True`).
- **Classification:** `Partially integrated`
- **What Was Implemented Across the Full Branch (`dev/solving`):**
  - Task Planner stabilization and blocking safety checks in Plan Critic.
  - `ToolRouter` thread pooling and tool-dispatch routing refinements.
  - Fail-closed gVisor sandbox checks and strict GitHub token validation guards.
  - `BoundedRepairLoop` fallback refinements and interactive frontend MCP elicitation UI components.
- **What Was Integrated (`3accec2` via `PR #295`) vs. What Remained Unmerged:**
  - **Integrated onto `origin/main`:** Compatible backend stabilization, schema compatibility guards, and fail-closed safety checks extracted into commit `3accec2` (merged in `PR #295`).
  - **Unmerged (`PR #297` remainder):** Raw frontend interactive MCP elicitation UI widgets and conflicting workflow/router edits that conflicted with `main`'s evolved state.
- **Why Classified:** Concrete portion landed in `origin/main` via `PR #295` (`3accec2`), while the parent branch `PR #297` was closed without full merge.

---

## 4. Superseded Work

| Track / PR(s) | Author(s) | Classification | What It Contained | Replaced / Consolidated By |
|---|---|---|---|---|
| `PR #304`–`#311` (`perf/perf-01`..`perf/perf-08`) | Dharmraj Vaghela (`Dharmraj06`) | `Superseded` (consolidated into open `PR #312`) | 8 standalone performance tracks covering font caching, SQL task pagination, search debounce, skeletons/AbortController, OTLP tracing, Web Vitals, windowed UI/SSE backoff, and shared HTTP client pooling. | Consolidated cleanly into open `PR #312` (`Dharmraj06/performance-hardening`). |
| `PR #2` | Dharmraj Vaghela (`Dharmraj06`) | `Superseded` | Initial React frontend foundation scaffold. | Replaced by full platform frontend & workflow implementation starting in `PR #8` and later UI architecture (`PR #300`). |
| `PR #167` | Sukun Hiren Dalal (`202401217-sketch`) | `Superseded` | Initial draft of Sprint 05 security hardening architecture. | Replaced cleanly by merged `PR #168`. |
| `PR #276`, `PR #277` | Dev Fultariya (`DevFultariya`) | `Superseded` | Temporary Gemini model-name alias compatibility patches. | Rendered obsolete and superseded by unified Groq/Jina provider migration in merged `PR #299`. |
| `PR #77`, `PR #78`, `PR #83` | Prit Zania (`Prit-Zania`) | `Superseded` | Overlapping incremental slices of Sprint 02–03 scanner and symbol-indexing work. | Unified and merged cleanly via `PR #84`. |
| `PR #87` | Meet Virugama (`Meetvirugama`) | `Superseded` | Duplicate integration/merge branch attempt. | Superseded by active merged integration PRs on `main`. |

---

## 5. Summary Cross-Check Against Official Roster

| # | Official Member | Enrollment No. | GitHub Username | Non-Main / Special Status Items |
|---|---|---|---|---|
| 1 | Dharmraj Vaghela (Team Leader) | `202401236` | `Dharmraj06` | **Open:** `PR #312` (consolidating `PERF-01`–`08`); **Closed-unmerged:** `PR #296`, `PR #298`; **Superseded:** `PR #2`, `PR #304`–`#311`. |
| 2 | Meet Virugama | `202401243` | `Meetvirugama` | **Superseded:** `PR #87` (duplicate merge branch). |
| 3 | Om Vaghela | `202401238` | `OM202401238` | **Closed-unmerged:** Deleted remote branch `origin/bug-detection-resolved` (`1685ce4..97e1245`, `base_start_line` & AST rule dedup). |
| 4 | Yug Malaviya | `202401256` | `Yug9427` | **Closed-unmerged:** `PR #136`; **Integration Support on Non-Main Branches:** Sync/prep commits on `#296` (`ac292d9`), `#298` (`4c059ed`), `#297` (`25471c1`), and `bug-detection-resolved` (`17aba86`); extracted compatible subset `3accec2` into merged `PR #295`. (Note: `PR #302` moved from Open -> **Completed and merged** at `5b484a8`.) |
| 5 | Parth Solanki | `202401263` | `parths1409` | **Closed-unmerged:** `PR #267` (`sandbox_backend` test isolation). |
| 6 | Dev Fultariya | `202401254` | `DevFultariya` | **Partially integrated:** `PR #297` (`dev/solving`, subset `3accec2` merged via `#295`); **Closed-unmerged design proposal:** `Issue #260` (`F-42`, unimplemented); **Superseded:** `PR #276`, `PR #277`. |
| 7 | Divya Patel | `202401446` | `DivuPatel03` | All substantive tracks completed and merged on `origin/main` (no standalone unmerged PRs). |
| 8 | Sukun Hiren Dalal | `202401217` | `202401217-sketch` | **Open (`4` PRs):** `PR #313` (`SEC-01`), `PR #314` (`SEC-02`), `PR #315` (`SEC-03`), `PR #316` (`SEC-04`); **Superseded:** `PR #167` (replaced by merged `PR #168`). |
| 9 | Prit Zania | `202401495` | `Prit-Zania` | **Superseded:** `PR #77`, `PR #78`, `PR #83` (consolidated into merged `PR #84`). |
| 10 | Keval Shah | `202401470` | `Keval-Shah15` | All assigned tracks completed and merged on `origin/main` (no standalone unmerged PRs). |
