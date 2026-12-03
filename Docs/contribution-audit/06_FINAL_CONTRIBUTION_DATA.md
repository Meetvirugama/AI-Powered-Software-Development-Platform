# Project Contribution Data

## 1. Brief Team Overview

- **Project name:** AI-Powered Software Development Platform
- **Repository:** https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform
- **Audited `main` head:** `05eb5bb292dbed7e9fa3ca0fae96490b26e22ff1` (1,042 commits on `origin/main`; 43 additional unmerged commits across open/closed PRs and feature branches)
- **Identifiable team members:**
  1. Meet Virugama (`@Meetvirugama`) — Enrollment number: Not available
  2. Parth Solanki (`@parths1409`) — Enrollment number: `202401263`
  3. Yug Malaviya (`@Yug9427`) — Enrollment number: Not available
  4. Dharmraj Vaghela (`@Dharmraj06`) — Enrollment number: Not available
  5. Dev Fultariya (`@DevFultariya`) — Enrollment number: Not available
  6. Sukun Hiren Dalal (`@202401217-sketch`) — Enrollment number: `202401217`
  7. Om Vaghela (`@OM202401238`) — Enrollment number: `202401238`
  8. Prit Zania (`@Prit-Zania`) — Enrollment number: `202401495`
  9. Divya Patel (`@DivuPatel03`) — Enrollment number: `202401446`
  10. Keval (`@Keval-Shah15`) — Enrollment number: `202401470`
  11. Madhav Thesiya (`@madhavthesiya`) — Enrollment number: Not available *(comment-only GitHub account; no verified code or PR contributions)*
- **Implemented system areas on `main`:**
  - **Backend API & Durable Workers (`backend/app/`):** FastAPI REST/SSE APIs, GitHub OAuth + JWT/RBAC authentication, durable webhook worker, Redis-backed repository sync and autonomous workflow workers (`sync_worker.py`, `workflow_worker.py`), and PostgreSQL + `pgvector` SQLAlchemy/Alembic persistence.
  - **Repository Engine & Indexer (`backend/scanner/`, `backend/indexer/`):** Multi-language file walker, Tree-sitter (`tree-sitter-language-pack`) + SCIP fallback AST symbol extraction, dependency graph/PageRank importance scoring, cAST symbol-aware chunking, incremental indexing, and static security/lint runners (Semgrep, OSV, Gitleaks).
  - **AI & RAG Layer (`backend/ai/`, `backend/agent/`, `backend/sandbox/`, `backend/runner/`):** Groq LLM gateway & Jina embeddings provider, hybrid vector/lexical/RRF/reranker retrieval, fail-closed citation grounding, specialized Code Explanation / Bug Detection / Test Generation / Code Review / Task Planning / Bounded Repair engines, tool policy router, sandboxed execution runner, and Mini SWE-bench evaluation fixtures.
  - **Frontend Workbench (`frontend/src/`):** React 19 + TypeScript + Tailwind v4 SPA featuring Dashboard, Repository Explorer, Chat, Code Intelligence Studios, and Autonomous Task Workflow/Approval UI.
  - **CI/CD & Cloud Deployment (`.github/workflows/`, `Dockerfile`, `startup.sh`, `vercel.json`):** GitHub Actions pipelines for API tests, PostgreSQL persistence, security scanning (`ruff`, `bandit`, `pip-audit`, `gitleaks`, `security_gate`), Azure App Service deployment, and Vercel SPA hosting.

---

## 2. Individual Contribution Data

# Meet Virugama

- Enrollment number: Not available
- GitHub username: `@Meetvirugama`

### A. Major Contributions

**LLM Gateway, Multi-Provider Abstraction & Grounded RAG Pipeline**

- Description of actual work: Designed the `backend/ai/` package architecture, unified `LLMGateway` with structured JSON repair and fallback, embedding service interfaces, hybrid retrieval pipeline (`VectorRetriever`, `LexicalRetriever`, RRF fusion, cross-encoder reranking, distributed two-level query cache), bounded agentic repository chat orchestrator, and OpenTelemetry/Langfuse tracing integration.
- Technical implementation details: Implemented retry/failover gateway contracts (`F28`), repository overview injection in prompts, adaptive HNSW + Redis-cached hybrid search (`F07`), bounded multi-tool agentic chat loop (`F08`), two-level query cache invalidation (`F37`), and GenAI telemetry instrumentation (`F31`).
- Relevant modules/files: `backend/ai/pipeline.py`, `backend/ai/llm/client.py`, `backend/ai/llm/provider.py`, `backend/ai/llm/schemas.py`, `backend/ai/retrieval/vector.py`, `backend/ai/retrieval/lexical.py`, `backend/ai/retrieval/fusion.py`, `backend/ai/retrieval/reranker.py`, `backend/ai/retrieval/cache.py`, `backend/ai/agent/orchestrator.py`, `backend/ai/prompts/README.md` (PRs `#1, #4, #9, #20, #28, #42, #50, #71, #72, #74, #95, #140, #220, #241, #257`).
- Implementation status: Verified

**Shared Developer Intelligence Context System (Week 2)**

- Description of actual work: Built the shared `IntelligenceContext` facade (`IntelligenceContextService`) and feature-specific context builders feeding caller/callee resolution, AST guards, test conventions, blast radius, and deep explanation analysis into all four Week 2 developer intelligence workflows.
- Technical implementation details: Implemented `ExplanationContextBuilder`, `BugContextBuilder`, `TestContextBuilder`, `ReviewContextBuilder`, shared caching/revision validation, and enriched deep explanation context.
- Relevant modules/files: `backend/ai/context/builder.py`, `backend/ai/context/service.py`, `backend/ai/context/explanation.py`, `backend/ai/context/bug_context.py`, `backend/ai/context/test_context.py`, `backend/ai/context/review_context.py`, `backend/ai/context/intelligence_context.py` (PRs `#73, #85, #92, #93, #180`).
- Implementation status: Verified

**Autonomous Agent Execution Loop, Tool Registry, Code Synthesis & Sandbox Execution**

- Description of actual work: Implemented the Week 3 / Prompt-to-PR autonomous agent execution engine, plan-bound `EditSynthesizer`, unified `ToolRegistry` & MCP tool bridge, specialized sub-agent dispatcher, isolated Docker/gVisor runner service architecture, and durable task workflow scaffolding.
- Technical implementation details: Implemented `agent_execution_loop.py`, `edit_synthesizer.py`, `autonomous_task_workflow.py`, built-in/MCP tool adapters with rate limiting and provenance/taint policy enforcement (`F20`, `F21`, `F22`), plus isolated HTTP runner endpoints (`backend/runner/main.py`) and container sandbox backends (`F20`).
- Relevant modules/files: `backend/ai/services/agent_execution_loop.py`, `backend/ai/services/edit_synthesizer.py`, `backend/ai/workflows/autonomous_task_workflow.py`, `backend/ai/workflows/workflow_models.py`, `backend/agent/tools/registry.py`, `backend/agent/tools/adapters/builtin.py`, `backend/agent/tools/adapters/mcp.py`, `backend/agent/specialized/dispatcher.py`, `backend/runner/main.py`, `backend/sandbox/container_backend.py` (PRs `#158, #175, #178, #179, #224, #227, #228, #268`).
- Implementation status: Verified

**Execution-Verified Test Generation, AI Code Review & Quality / Mini SWE-bench Evaluation**

- Description of actual work: Implemented execution-verified coverage-guided test generation (`F13`), incremental GitHub PR inline code review and finding deduplication (`F14`), provenance-aware indirect prompt injection defense, and the Mini SWE-bench benchmark & nightly quality gating framework (`F29`).
- Technical implementation details: Added `incremental_review_service.py`, `review_deduplication_service.py`, `provenance.py`, `taint_policy.py`, `backend/ai/evaluation/` benchmark loader/runner and 5 benchmark task fixtures, plus strict security/quality checklist remediations across Phases 1–5 (`PR #256, #257`).
- Relevant modules/files: `backend/ai/evaluation/fixture_loader.py`, `backend/ai/evaluation/mini_swebench/runner.py`, `backend/ai/security/taint_policy.py`, `backend/ai/security/provenance.py`, `backend/app/services/incremental_review_service.py`, `backend/app/services/review_deduplication_service.py`, `.github/workflows/nightly-quality-evaluation.yml` (PRs `#221, #241, #256, #257`).
- Implementation status: Verified *(Note: `.github/workflows/nightly-quality-evaluation.yml` failed 19/19 CI runs in observed workflow history.)*

**Studio Workbench UI Foundation & Explorer Component Decomposition**

- Description of actual work: Led frontend-backend live API integration, removed mock data dependency, decomposed `RepositoryDetail` into modular explorer components, and introduced the multi-studio layout (`RepositoryStudioLayout`, `StudioSubNav`, `CommandPalette`, `TargetFilePicker`).
- Technical implementation details: Added `useStudioFile` state coordination, responsive studio shell, Playwright/Vitest/TypeScript alignment, and Task Studio visual pipeline improvements.
- Relevant modules/files: `frontend/src/App.tsx`, `frontend/src/layouts/AppLayout.tsx`, `frontend/src/layouts/RepositoryStudioLayout.tsx`, `frontend/src/components/studios/CommandPalette.tsx`, `frontend/src/components/studios/StudioSubNav.tsx`, `frontend/src/components/studios/TargetFilePicker.tsx`, `frontend/src/hooks/useStudioFile.ts` (PRs `#72, #126, #141, #147, #178`).
- Implementation status: Verified

### B. Other Repository Contributions

- Authored cross-PR review remediations and integration fixes across teammate PRs (`#80, #89, #94, #102, #105, #177, #202, #219, #222, #223, #225, #226, #230, #231, #232, #234, #248, #249, #250`) and follow-up performance PRs for issues authored by Dev (`#251, #252, #253`).
- Built initial cloud deployment assets and local run tooling (`Dockerfile`, `Makefile`, `run_local.sh`, `startup.sh`, `frontend/vercel.json`, `.github/workflows/main_ai-powered-dev-platform-api.yml`, `.github/workflows/azure-sync-worker.yml`), plus repository cleanup (`5aa4b352`) and master engineering documentation (`documentation/`).
- Conducted code reviews on sampled PRs (`#2`, `#224` [11 review comments], `#225` [3], `#226` [10]) and acted as repository maintainer creating/merging 20 PRs whose commits were authored by Parth Solanki (`#269–#275, #278–#282, #284–#287, #299–#301, #303`).

### C. Attribution Limitations

- Five large merged PRs (`#180, #220, #221, #241, #257`) were opened by `ai-dev-platform-local[bot]`, with all underlying Git commits authored by `meetvirugama`.
- Meet opened 20 PRs (`#269–#275, #278–#282, #284–#287, #299–#301, #303`) whose non-merge commits in Git were authored by Parth Solanki (`202401263@dau.ac.in`); code implementation in those PRs is credited to Parth Solanki, and Meet is credited with PR creation/merging.
- Git commits in `PR #10` (`DEV Day 1-3` schemas) and `PR #131` (`feature/W2-day1-7-keval-qa-acceptance`, naming Keval as QA Lead) were authored by `meetvirugama`; both are recorded under Meet's Git authorship with teammate attribution ambiguity noted.
- `PR #87` closed unmerged and is excluded from completed work.

---

# Parth Solanki

- Enrollment number: `202401263`
- GitHub username: `@parths1409`

### A. Major Contributions

**GitHub App Integration, Installation Tokens, Revision-Safe Source Caching & Branch/PR Lifecycle**

- Description of actual work: Implemented the core GitHub App integration (`GitHubAppClient`, JWT/installation token manager, `GitHubService`), revision-safe source file caching and commit/diff retrieval (`GitHubSourceService`), git branch staging (`GitBranchService`), `PullRequest` persistence model/repository, and automated Draft PR lifecycle endpoints.
- Technical implementation details: Delivered end-to-end authorized GitHub browsing (`F16`), commit SHA pinning, git diff line-range extraction feeding symbol blast radius, task branch isolation, and base revision validation.
- Relevant modules/files: `backend/app/integrations/github/base.py`, `backend/app/integrations/github/client.py`, `backend/app/integrations/github/token_manager.py`, `backend/app/integrations/github/service.py`, `backend/app/integrations/github/source_service.py`, `backend/app/integrations/github/cache.py`, `backend/app/integrations/github/routes.py`, `backend/app/services/git_branch.py`, `backend/app/models/pull_request.py`, `backend/app/repositories/pull_request_repository.py` (PRs `#30, #79, #88, #94, #127, #139, #142, #149, #173, #231`).
- Implementation status: Verified

**Production Groq LLM & Jina Embeddings Migration (Gemini Removal)**

- Description of actual work: Executed the complete provider migration removing Gemini LLM/embedding dependencies and standardizing the platform on Groq LLM (`llama-3.3-70b-versatile` / Groq provider) and Jina AI embeddings (`jina_provider.py`, factory routing, and fail-closed startup credential validation).
- Technical implementation details: Replaced Gemini provider wiring across pipeline, agent orchestrator, intelligence services, Docker Compose profiles, CI environments, migration tests, and Jina index reset tooling (`PR #299`, `PR #300`).
- Relevant modules/files: `backend/ai/embeddings/jina_provider.py`, `backend/ai/embeddings/client.py`, `backend/ai/embeddings/service.py`, `backend/ai/llm/groq_provider.py`, `backend/ai/llm/client.py`, `backend/app/core/config.py`, `backend/app/api/v1/health.py`, `AZURE_MANUAL_ACTIONS.md` (PRs `#299, #300`).
- Implementation status: Verified

**Production Task Planner VM, Durable Redis Workflow Queue & Sandbox Security Hardening**

- Description of actual work: Hardened the end-to-end Prompt-to-Draft-PR Task Planner pipeline (`#281, #286, #287`), removed simulated dynamic external MCP server CRUD controls (`#285`), and implemented the durable Redis-backed workflow background worker (`workflow_worker.py`) with container/sandbox hardening (`#303`).
- Technical implementation details: Added `LMOVE`/`RPOPLPUSH` queue claiming, TTL lease heartbeats, per-task locks, retry/dead-letter queues, `plan_replanner.py` coverage checks, runner allowlist/gVisor hardening, and production Task Planner VM documentation.
- Relevant modules/files: `backend/app/workers/workflow_worker.py`, `backend/ai/workflows/autonomous_task_workflow.py`, `backend/ai/services/plan_replanner.py`, `backend/ai/services/task_planner.py`, `backend/app/api/v1/tasks.py`, `backend/app/api/v1/mcp_registry.py`, `backend/sandbox/container_backend.py`, `backend/sandbox/local_backend.py`, `backend/runner/main.py`, `Docs/production_task_planner_vm_implementation.md`, `TASK_PLANNER_ARCHITECTURE.md` (PRs `#281, #284, #285, #286, #287, #303`).
- Implementation status: Verified

**Indexing Sync Reliability, Project Memory Semantic Retrieval & Repository Aggregates**

- Description of actual work: Decomposed monolithic persistence repositories into domain aggregate modules (`F32`), implemented analysis history Langfuse/JSONL export (`F15`), activated pgvector semantic Project Memory retrieval (`F36`), and hardened background indexing reliability (`sync_worker.py`, `incremental.py`, shared source resolver `_source_resolution.py`).
- Technical implementation details: Fixed retry-safe rate limiting, job deduplication/supersession locks, false-positive sync completion bugs, worker/scanner readiness health exposure, and progressive chunking performance (`#294`, `#301`).
- Relevant modules/files: `backend/app/services/sync_worker.py`, `backend/indexer/incremental.py`, `backend/ai/agent/tools/_source_resolution.py`, `backend/app/services/memory_service.py`, `backend/app/repositories/memory_repository.py`, `backend/app/repositories/task_repository.py`, `backend/app/repositories/analysis_run_repository.py`, `backend/app/services/analysis_run_history_service.py`, `Docs/INDEXING_RELIABILITY_IMPLEMENTATION.md` (PRs `#230, #232, #238, #269, #275, #294, #301`).
- Implementation status: Verified

**CI/CD Quality Gates, Multi-Stage Docker, Azure App Service & Supabase Deployment Operations**

- Description of actual work: Hardened GitHub Actions CI pipelines (`F35`), added PostgreSQL 16 + pgvector service-container CI, built multi-stage digest-pinned Docker containerization, configured PyTorch CPU wheel builds for Azure disk limits, and resolved Azure App Service cold-start, OIDC, venv activation, and Supabase SSL deployment failures.
- Technical implementation details: Enforced Ruff, Bandit, pip-audit, Gitleaks, `security_gate`, and coverage gates across workflows plus direct deployment fixes in `startup.sh`, `Procfile`, and `vercel.json`.
- Relevant modules/files: `.github/workflows/main_ai-powered-dev-platform-api.yml`, `.github/workflows/postgres-persistence-ci.yml`, `.github/workflows/azure-sync-worker.yml`, `Dockerfile`, `startup.sh`, `Procfile`, `vercel.json`, `backend/app/core/database.py`, `documentation/07-deployment/DEPLOYMENT_GUIDE.md` (PRs `#239, #240, #271, #272` + direct `main` deployment commits `147cb5cb..bb6d5a54`).
- Implementation status: Verified

### B. Other Repository Contributions

- Applied full-stack module audit fixes across chat streaming/server-side history, explanation depth levels, markdown exports, bug/test/code-review calibration, and PostgreSQL grouping queries (`#270, #273, #274, #278–#280`).
- Consolidated fragmented backend test suites by feature domain (`#282`), fixed refresh-token rotation across page refreshes (`d4caf4d9`), and resolved Pyrefly typing/CI flakiness (`856d0a0b`, `706c6b4b`).

### C. Attribution Limitations

- Twenty merged PRs containing Parth Solanki's Git commits (`#269–#275, #278–#282, #284–#287, #299–#301, #303`) were opened on GitHub by `@Meetvirugama`, and `PR #294` was opened by `ai-dev-platform-local[bot]`; code implementation is credited strictly to Parth's Git commits.
- Shared PRs `#94, #230, #231, #232` include follow-up integration/fix commits authored by Meet Virugama.
- `PR #267` (`cf39ceb1` on `fix/ci-sandbox-backend-for-azure-deploy`) closed unmerged and is excluded from completed `main` work.

---

# Yug Malaviya

- Enrollment number: Not available
- GitHub username: `@Yug9427`

### A. Major Contributions

**FastAPI Backend Architecture, Core Auth/Config/Errors & Repository/Search/Chat APIs**

- Description of actual work: Bootstrapped the FastAPI backend skeleton (`backend/app/`), core configuration, Redis/auth/error utilities, repository synchronization orchestration (`repository_sync.py`), hybrid-search and chat API endpoints, and later ASGI middleware, async DB offloading, and SSE chat streaming improvements.
- Technical implementation details: Implemented initial Week 1 routing and service layers (`#3, #16, #25, #33, #38`), followed by conditional caching, pooled GitHub HTTP, async DB thread offloading, pure ASGI middleware, and studio branch switching endpoints (`#291`, `a0056f11`).
- Relevant modules/files: `backend/app/main.py`, `backend/app/api/v1/router.py`, `backend/app/api/v1/auth.py`, `backend/app/api/v1/repositories.py`, `backend/app/api/v1/chat.py`, `backend/app/services/repository_sync.py`, `backend/app/core/config.py`, `backend/app/core/auth.py`, `backend/app/core/errors.py`, `backend/app/core/redis.py` (PRs `#3, #16, #25, #33, #38, #291`).
- Implementation status: Verified

**Week 2 Developer Intelligence APIs & Orchestration Services**

- Description of actual work: Implemented the Week 2 analysis REST API contracts, schemas, rate-limited endpoints, and service-layer orchestrators (`ExplanationOrchestrator`, `BugDetectionOrchestrator`, `TestGenerationOrchestrator`, `CodeReviewOrchestrator`) connecting frontend studios to backend AI engines.
- Technical implementation details: Built deduplication/ranking orchestration across bug detection, grounding verification wrappers in explanation orchestration, and end-to-end Week 2 backend integration (`#76, #91, #96, #106, #119, #135`).
- Relevant modules/files: `backend/app/schemas/analysis.py`, `backend/app/services/explanation_orchestrator.py`, `backend/app/services/bug_detection_orchestrator.py`, `backend/app/services/test_generation_orchestrator.py`, `backend/app/services/code_review_orchestrator.py` (PRs `#76, #91, #96, #106, #119`, commit `c2aa0862` in `#135`).
- Implementation status: Verified

**Week 3 & Production Task Workflow APIs, Redis Streams SSE Replay & Workflow Worker**

- Description of actual work: Built Week 3 issues & tasks APIs (`issues.py`, `tasks.py`), task execution orchestration (`task_execution_orchestrator.py`), Redis Streams `Last-Event-ID` SSE replay (`F27`), JSON-RPC `PlatformMCPServer` / VCR contract tests (`F34`), AST `CodeEditor`, and Phase 3–5 autonomous execution upgrades (`PR #295`).
- Technical implementation details: Delivered diff-targeted testing, root-cause repair diagnosis, adaptive recovery, 5D verification, pre-PR file rollback, unified approvals, and initial Redis workflow worker / SSE task event delivery (`fdafaa93`, `65a2d0fb`, `507a2eaa`, `661f288f`).
- Relevant modules/files: `backend/app/api/v1/tasks.py`, `backend/app/api/v1/issues.py`, `backend/app/api/v1/events.py`, `backend/app/services/task_execution_orchestrator.py`, `backend/app/services/sse_redis_streams.py`, `backend/app/workers/workflow_worker.py`, `backend/agent/tools/code_editor.py`, `backend/agent/specialized/dispatcher.py`, `backend/ai/services/task_planner.py` (PRs `#143, #159, #165, #249, #295`).
- Implementation status: Verified

**Code Intelligence Modernization (8-Language Tree-sitter, PageRank, SCIP, cAST & Co-Change)**

- Description of actual work: Upgraded the repository code intelligence pipeline (`F05`, `F06`, `F10`, `F11`, `F18`) with `tree-sitter-language-pack` 8-language AST extraction, symbol edge provenance, weighted symbol PageRank importance ranking, optional sandboxed SCIP indexer fallback, cAST AST chunking, git co-change coupling, and Agentless 3-stage hierarchical localization.
- Technical implementation details: Added DB schema support for `importance_score` and edge resolution (`23facb1f`), PageRank retrieval signals (`b5ce18ea`), `co_change.py` (`F10`), 1-hop call-graph explain depth (`F11`), and `hierarchical_localizer.py` (`F18`).
- Relevant modules/files: `backend/scanner/parser.py`, `backend/scanner/scip_runner.py`, `backend/indexer/chunker.py`, `backend/ai/intelligence/co_change.py`, `backend/ai/intelligence/impact.py`, `backend/ai/services/hierarchical_localizer.py` (PRs `#234, #235, #237`).
- Implementation status: Verified

**Frontend Design System, Studio UX Overhaul, Branch Selector & Tool Approval Controls**

- Description of actual work: Overhauled the frontend shell, studio sub-navigation, code/tree/diff virtualization, neutral light/dark design tokens, file-language detection, per-repo branch selector, and live tool-approval / in-memory JWT + cookie auth alignment (`F33`, `#289, #290, #291, #295`).
- Technical implementation details: Decomposed `RepositoryTaskStudio`, wired MCP admin UI (`f0366c4e`), persisted selected files across studios (`b6205b5e`), and updated frontend API client session/timeout handling (`af6378b1`).
- Relevant modules/files: `frontend/src/components/explorer/CodeViewer.tsx`, `frontend/src/components/studios/StudioSubNav.tsx`, `frontend/src/pages/RepositoryTaskStudio.tsx`, `frontend/src/services/api.ts`, `frontend/src/index.css` (PRs `#249, #289, #290, #291, #295`).
- Implementation status: Verified

### B. Other Repository Contributions

- Implemented pre-commit security hooks (`.pre-commit-config.yaml`, `.secrets.baseline`), Redis API key pool latency optimization (`31563ecc`), taint/command-runner hardening (`#177`, `133794c0`, `9b93a464`), and startup worker/offline reranker defaults (`a0056f11`).
- Audited closed PRs `#296, #297, #298`, closing superseded branches and selectively integrating compatible hardening/schema fixes from `#297` (`3accec2c`).

### C. Attribution Limitations

- Authored commit `c2aa0862` inside `@Meetvirugama`-opened `PR #135`; Meet Virugama contributed follow-up/audit commits inside Yug's PRs `#177, #234, #249`.
- Open `PR #302` on `origin/yug` contains 7 unmerged commits (`c0721268..0ea49193`: private/SHA-256 repository sync, vector purge on disconnect, Groq 400/413 explain fixes, studio/elicitation UX); `PR #136` (`4170fd6e`) closed unmerged. Neither is counted as completed on `main`.
- Also recorded merge commit `17aba862` on unmerged branch `origin/bug-detection-resolved` alongside Om Vaghela's commits.

---

# Dharmraj Vaghela

- Enrollment number: Not available
- GitHub username: `@Dharmraj06`

### A. Major Contributions

**React/TypeScript/Tailwind SPA Foundation, OAuth Auth Flow, Dashboard & Explorer/Chat UI**

- Description of actual work: Built the initial frontend SPA architecture (`frontend/`), protected routing, GitHub OAuth login/callback flow, MSW mock handlers, SSE real-time event client, Dashboard, Repository Selector, Repository Explorer, and Repository Chat views (`Week 1`).
- Technical implementation details: Configured React + TypeScript + Tailwind v4, Zustand auth store, typed API client services, repository discovery hooks, and chat streaming UI foundation.
- Relevant modules/files: `frontend/src/App.tsx`, `frontend/src/layouts/AppLayout.tsx`, `frontend/src/layouts/ProtectedRoute.tsx`, `frontend/src/pages/Login.tsx`, `frontend/src/pages/AuthCallback.tsx`, `frontend/src/pages/Dashboard.tsx`, `frontend/src/pages/Repositories.tsx`, `frontend/src/pages/RepositoryDetail.tsx`, `frontend/src/pages/RepositoryChat.tsx`, `frontend/src/realtime/events.ts` (PRs `#8, #17, #26, #46, #49, #67, #68`).
- Implementation status: Verified

**Developer Intelligence Frontend Workbench (Explain, Bug Scanner, Test Gen & Code Review Views)**

- Description of actual work: Implemented the interactive analysis views, file tree/code viewer, and typed service hooks (`useAnalysis.ts`, `services/analysis.ts`) for all four Week 2 Developer Intelligence workflows.
- Technical implementation details: Delivered `ExplanationResultView`, `BugScannerView`, `TestGenerationView`, `CodeReviewView`, and hardened repository chat integration.
- Relevant modules/files: `frontend/src/components/explorer/CodeViewer.tsx`, `frontend/src/components/explorer/FileTree.tsx`, `frontend/src/components/explorer/ExplanationResultView.tsx`, `frontend/src/components/explorer/BugScannerView.tsx`, `frontend/src/components/explorer/TestGenerationView.tsx`, `frontend/src/components/explorer/CodeReviewView.tsx`, `frontend/src/hooks/useAnalysis.ts`, `frontend/src/services/analysis.ts`, `frontend/src/types/analysis.ts` (PRs `#82, #89, #104, #105, #120, #123`).
- Implementation status: Verified

**Frontend Task Workflow, Approval, Verification & Publication Panels (Week 3)**

- Description of actual work: Built the Week 3 task management frontend components covering task creation, issue import, plan review/approval, execution timeline, repair budget tracking, workspace status, fail-closed verification results, recovery actions, and Draft PR publication panels.
- Technical implementation details: Delivered `TaskDetail.tsx` and 10+ modular task UI components backed by `services/tasks.ts` and `hooks/useTasks.ts`.
- Relevant modules/files: `frontend/src/pages/TaskDetail.tsx`, `frontend/src/components/tasks/PlanReviewPanel.tsx`, `frontend/src/components/tasks/ExecutionTimeline.tsx`, `frontend/src/components/tasks/VerificationPanel.tsx`, `frontend/src/components/tasks/PublicationPanel.tsx`, `frontend/src/components/tasks/WorkspacePanel.tsx`, `frontend/src/services/tasks.ts`, `frontend/src/hooks/useTasks.ts` (PRs `#154, #161`).
- Implementation status: Verified

**Backend Platform Reliability & Security (JWT/OAuth, Durable Webhooks, Workers, Deletion Cascades, Budgets, SCA & Approval Gate)**

- Description of actual work: Implemented major backend reliability and security features across Issues `F01–F04`, `F09`, `F12`, and `F19`: hardened JWT/OAuth validation (`#202`), durable GitHub webhook storage/worker (`#219`), standalone sync worker process separation & embedding rate-limiter (`#222`), cascade deletion hardening (`#223`), provider-aware token budget calibration (`#225`), Semgrep/OSV/Gitleaks/taint security scanning expansion (`#226`), and human-in-the-loop tool approval / MCP elicitation gates (`#229`).
- Technical implementation details: Added Alembic migrations `e1f2a3b4c5d6`, `f3c4d5e6a7b8`, `h5e6f7a8b9c0`, dedicated webhook/worker services, multi-language security rules (`semgrep_rules.yaml`, `osv_runner.py`, `multilang_security_scanner.py`), and `tool_approval_gate.py` + `mcp_elicitation_service.py`.
- Relevant modules/files: `backend/app/api/v1/auth.py`, `backend/app/models/webhook_event.py`, `backend/app/services/webhook_worker.py`, `backend/app/workers/sync_worker.py`, `backend/ai/context/token_budget.py`, `backend/scanner/multilang_security_scanner.py`, `backend/scanner/osv_runner.py`, `backend/scanner/semgrep_runner.py`, `backend/app/services/tool_approval_gate.py`, `backend/app/services/mcp_elicitation_service.py`, `backend/migrations/versions/h5e6f7a8b9c0_extend_task_approvals_for_tool_and_mcp.py` (PRs `#202, #219, #222, #223, #225, #226, #229`).
- Implementation status: Verified

**Source Retrieval Optimization & Fail-Closed RAG Citation Span Grounding**

- Description of actual work: Optimized indexing/retrieval latency, added JS/TS chunking and source retrieval telemetry (`PR #292`), and enforced strict interval-overlap span citation grounding and fail-closed validation across Normal and Agentic RAG chat (`PR #293`).
- Technical implementation details: Added normalized path and span-overlap validation in `GroundingValidator`, tool-read evidence accumulation in `agent/orchestrator.py`, and end-to-end grounding/latency regression tests (`test_grounding_regression.py`).
- Relevant modules/files: `backend/ai/schemas/grounding.py`, `backend/ai/retrieval/pipeline.py`, `backend/ai/agent/orchestrator.py`, `backend/ai/agent/tools/_source_resolution.py`, `backend/ai/context/builder.py`, `backend/tests/test_grounding_regression.py` (PRs `#292, #293`).
- Implementation status: Verified

### B. Other Repository Contributions

- Authored F01 authentication architecture audit (`1ef65fbd`) and durable webhook deployment/operations runbook (`6f0b3d22`), plus an initial direct academic poster upload (`55c80d1a`, subsequently removed in later cleanup).

### C. Attribution Limitations

- Several PRs opened and primarily committed by Dharmraj (`#89, #105, #148, #154, #202, #219, #222, #223, #225, #226`) contain CodeRabbit review remediation commits by Meet Virugama, and `PR #123` includes an automated doc commit (`309a604b`) by `coderabbitai[bot]`.
- Closed unmerged PRs (`#2` superseded by `#8`; `#296` containing 4 prompt-budget commits `af9c4280..94ace67e`; `#298` containing `c2d64f2f`) and ahead frontend performance branches (`origin/perf/perf-01-self-host-fonts-cache` `bb9315c6`, `origin/perf/perf-06-web-vitals` `b0d3373b`) did not merge to `main` and are excluded from completed work.

---

# Dev Fultariya

- Enrollment number: Not available
- GitHub username: `@DevFultariya`

### A. Major Contributions

**RAG GroundingValidator, Pipeline Error Handling, JSON Repair & Quality Benchmark (Week 1)**

- Description of actual work: Connected `GroundingValidator` to repository/symbol DB checks to prevent hallucinated references, built the 10-question RAG quality benchmark (`benchmark_rag.py`) and Python sample fixture, implemented graceful AI error degradation + JSON repair loops in `RAGPipeline`, and wired `IncrementalIndexer` end-to-end.
- Technical implementation details: Delivered `PR #21, #36, #47, #51` establishing schema grounding checks, DB seeding, and error-handling test coverage (`test_ai_errors.py`).
- Relevant modules/files: `backend/ai/schemas/grounding.py`, `backend/ai/pipeline.py`, `backend/indexer/incremental.py`, `backend/scripts/benchmark_rag.py`, `backend/scripts/seed_database.py`, `backend/tests/test_ai_errors.py` (PRs `#21, #36, #47, #51`).
- Implementation status: Verified

**Week 2 Dedicated AI Engines (Contracts, Explanation, Bug Detection, Test Gen, Code Review)**

- Description of actual work: Authored Week 2 AI service protocols (`backend/ai/interfaces.py`), hardened `OutputValidator` fence stripping, and built the four dedicated Week 2 AI analysis engines and prompt templates: `CodeExplanationService`, `BugDetectionEngine`, `TestGenerationService`, and `AICodeReviewEngine`.
- Technical implementation details: Implemented structured 5-dimension code review, framework-aware test generation prompts, provider policy enforcement, and milestone acceptance test suites across PRs `#124, #125, #128, #130, #133, #134`.
- Relevant modules/files: `backend/ai/interfaces.py`, `backend/ai/schemas/validator.py`, `backend/ai/services/explanation_service.py`, `backend/ai/services/bug_detection_engine.py`, `backend/ai/services/test_generation_service.py`, `backend/ai/services/code_review_engine.py`, `backend/ai/prompts/explanation_system.txt`, `backend/ai/prompts/bug_detection_system.txt`, `backend/ai/prompts/test_generation_system.txt`, `backend/ai/prompts/code_review_system.txt` (PRs `#124, #125, #128, #130, #133, #134`).
- Implementation status: Verified

**Week 3 Task Intake, DAG Plan Validation, Traceback Repair & Independent Verifier / AI Quality Evaluator**

- Description of actual work: Designed Week 3 core governance and verification schemas (`TaskStatus` 16-state machine, `TaskIntakePayload`, `StructuredPlan` DAG cycle/topological sort validation, `RepairLoopState`, `VerificationResult`, `AIQualityReport`), `FailureTracebackAnalyzer` & `RepairPatchValidator`, the 12-check `IndependentVerifier` + Markdown PR generator, and `AIQualityEvaluator` (`#138, #148, #153, #162, #164`).
- Technical implementation details: Enforced disjoint requirement/assumption constraints, path-traversal and SHA-256 repeat-patch guards, Pytest/Unittest/Jest traceback classification, strict fail-closed verification rules, and clean-code false-positive benchmarking.
- Relevant modules/files: `backend/app/schemas/task.py`, `backend/app/schemas/plan.py`, `backend/app/schemas/verification.py`, `backend/app/schemas/repair.py`, `backend/app/schemas/ai_quality.py`, `backend/app/services/repair_service.py`, `backend/app/services/independent_verifier.py`, `backend/ai/services/ai_quality_evaluator.py` (PRs `#138, #148, #153, #162, #164`).
- Implementation status: Verified

**Backend Performance & Scalability Track (F38, F41, F43, F44, F45)**

- Description of actual work: Authored and implemented five production database, caching, and streaming optimizations across the backend (`#246, #259, #262, #264, #266`).
- Technical implementation details: Added multi-row batch `create_batch` symbol/chunk/vector inserts (`F38`), replaced full ORM repository table scans with O(1) indexed target resolution (`F41`), converted SSE streaming from 500ms polling to an event-driven async queue (`F43`), implemented thread-safe LRU eviction + TTL pruning in GitHub cache (`F44`), and added composite PostgreSQL indexes (`m1a2b3c4d5e6`, `F45`).
- Relevant modules/files: `backend/indexer/incremental.py`, `backend/app/repositories/chunk_repository.py`, `backend/app/repositories/code_symbol_repository.py`, `backend/app/services/bug_detection_orchestrator.py`, `backend/app/services/explanation_orchestrator.py`, `backend/app/api/v1/events.py`, `backend/app/integrations/github/cache.py`, `backend/migrations/versions/m1a2b3c4d5e6_add_composite_indexes_for_polling_and_graph.py` (PRs `#246, #259, #262, #264, #266`).
- Implementation status: Verified

### B. Other Repository Contributions

- Authored GitHub Issues `#242–#245, #258, #260, #261, #263, #265` specifying backend performance optimizations (`F38–F45`).
- Updated Gemini model defaults (`#276, #277`), later superseded when Gemini providers were removed in `PR #299`.

### C. Attribution Limitations

- Git commits in `PR #10` (`DEV Day 1-3` Week 1 schemas) were committed by `meetvirugama`, not Dev's Git identity.
- Issues `#243, #244, #245` authored by Dev were implemented in `PRs #251, #252, #253` authored in Git by `meetvirugama`.
- Issue `#260` (`F-42` singleton grammar registry & LRU cache for `Parser`) was closed with no linked PR and remains unimplemented in `backend/scanner/parser.py` (which still uses per-instance `self._parser_cache`).
- Closed unmerged `PR #297` (`dev/solving`, 11 unique commits) did not merge directly; only a small compatible subset of fixes was integrated by Yug Malaviya in commit `3accec2c` (`PR #295`).

---

# Sukun Hiren Dalal

- Enrollment number: `202401217`
- GitHub username: `@202401217-sketch`

### A. Major Contributions

**API Input Security, Rate Limiting, Security Headers & Secret-Scanning CI Gate (Week 1)**

- Description of actual work: Implemented Week 1 security baseline modules including path-traversal/input sanitization (`input_security.py`), Redis/in-memory rate limiting (`rate_limit.py`), HTTP security headers (`security_headers.py`), automated secret/vulnerability scanning script (`security_gate.py`), prompt-builder boundary hardening, and repository isolation tests (`PRs #22, #43, #44, #53–#66`).
- Technical implementation details: Enforced tenant repository isolation assertions, ignored binary/sensitive paths in `walker.py`, and wired security middleware and configuration flags into `main.py` and `config.py`.
- Relevant modules/files: `backend/app/core/input_security.py`, `backend/app/core/rate_limit.py`, `backend/app/core/security_headers.py`, `backend/scripts/security_gate.py`, `backend/ai/schemas/prompt_builder.py`, `backend/scanner/walker.py`, `backend/tests/test_repository_isolation.py`, `backend/tests/security/test_security_day5.py`, `backend/tests/security/test_security_day6.py` (PRs `#22, #43–#44, #53–#66`).
- Implementation status: Verified

**Prompt-Injection Defenses, Secret Redaction & Feature Security Enforcement (Week 2)**

- Description of actual work: Implemented secret redaction (`secret_redaction.py`), indirect prompt-injection test fixtures (`backend/tests/fixtures/security/prompt_injection/`), and trust-boundary enforcement + adversarial security test suites across Explanation, Bug Detection, Test Generation, and Code Review orchestrators (`PRs #107–#111, #114–#118`).
- Technical implementation details: Added structural boundary/injection hardening in `prompt_builder.py` and `explanation_orchestrator.py`, `bug_detection_orchestrator.py`, `test_generation_orchestrator.py`, and `code_review_orchestrator.py`.
- Relevant modules/files: `backend/app/core/secret_redaction.py`, `backend/app/services/explanation_orchestrator.py`, `backend/app/services/bug_detection_orchestrator.py`, `backend/app/services/test_generation_orchestrator.py`, `backend/app/services/code_review_orchestrator.py`, `backend/tests/fixtures/security/prompt_injection/README.md`, `backend/tests/test_security_explain.py`, `backend/tests/test_security_bugs.py`, `backend/tests/test_security_testgen.py`, `backend/tests/test_security_review.py` (PRs `#107–#111, #114–#118`).
- Implementation status: Verified

**Tool API Security Policy, Repair Patch Guards, Git Push Hardening & Week 3 Security Tests**

- Description of actual work: Implemented `tool_api_policy.py`, added forbidden-target & unsafe-path blocking in `repair_service.py`, hardened git push argument construction and recovery limits (`PRs #168–#171`), and delivered Week 3 security regression suites covering approvals, tools, workspace runner, and publication (`backend/tests/security/test_security_w3_*.py`).
- Technical implementation details: Guarded `task_execution_orchestrator.py` and `integrations/github/service.py` against git argument injection, enforced approval gate security invariants, and produced Week 3 threat model and release sign-off reports.
- Relevant modules/files: `backend/app/core/tool_api_policy.py`, `backend/app/services/task_execution_orchestrator.py`, `backend/app/services/repair_service.py`, `backend/app/integrations/github/service.py`, `backend/tests/security/test_security_w3_approval.py`, `backend/tests/security/test_security_w3_runner.py`, `backend/tests/security/test_security_w3_tools.py`, `backend/tests/security/test_security_w3_publish.py` (PRs `#166, #168–#172`, direct commits `deb883d7, ba5a17ec`).
- Implementation status: Verified

### B. Other Repository Contributions

- Uploaded Week 1 & Week 3 security reports (`Docs/security/week1_security_report.md`, `Docs/security/week3_threat_model.md`, `Docs/security/week3_release_checklist.md` — historical documents later removed from `main`), and updated `.env.example` baseline security defaults (`#22, #62`).

### C. Attribution Limitations

- Commits `f1ab565f` (`PR #107`) and `5e1fb8cc` (`PR #108`) were authored under `sukun.h.dalal@gmail.com` (rather than the institutional `202401217@dau.ac.in` email linked to GitHub) with `Co-authored-by: Claude Opus 5.5` trailers (`5e1fb8cc`). Both map consistently by full name ("Sukun Hiren Dalal") and PR ownership (`@202401217-sketch`).
- `PR #167` closed unmerged (`ca817a88`), superseded by `PR #168`. Several security test modules originally placed in `backend/tests/` were later moved to `backend/tests/security/` during test reorganization.

---

# Om Vaghela

- Enrollment number: `202401238`
- GitHub username: `@OM202401238`

### A. Major Contributions

**PostgreSQL + pgvector Schema, Identity/Content/RAG/Memory ORM Models & Repository Isolation (Week 1)**

- Description of actual work: Set up Alembic migrations and PostgreSQL + `pgvector` extension, defined core SQLAlchemy ORM models (`User`, `GitHubInstallation`, `Repository`, `RepositoryFile`, `CodeSymbol`, `SymbolEdge`, `CodeChunk`, `MemoryEntry`), and enforced repository-scoped isolation across data repositories (`PRs #11, #13, #14, #18, #19, #27, #52`).
- Technical implementation details: Created initial migrations `24498ac67b3e`, `5f6dc031921b`, `aef3bb17eb34`, `repository_files.py` (`get_file_by_path` lookup for grounding), and scoped query methods in `chunk_repository.py`, `code_symbol_repository.py`, `symbol_edge_repository.py`, and `memory_repository.py`.
- Relevant modules/files: `backend/alembic.ini`, `backend/migrations/env.py`, `backend/migrations/versions/24498ac67b3e_add_pgvector_extension.py`, `backend/migrations/versions/5f6dc031921b_identity_schema.py`, `backend/migrations/versions/aef3bb17eb34_content_tables.py`, `backend/app/models/user.py`, `backend/app/models/repository.py`, `backend/app/models/code_symbol.py`, `backend/app/models/code_chunk.py`, `backend/app/models/memory_entry.py`, `backend/app/repositories/chunk_repository.py`, `backend/app/repositories/code_symbol_repository.py` (PRs `#11, #13, #14, #18, #19, #27, #52`).
- Implementation status: Verified

**Analysis Run & Finding Persistence and History Services (Week 2)**

- Description of actual work: Implemented `AnalysisRun` and `AnalysisFinding` persistence models, migration `f1c2d3e4b5a6`, `AnalysisRunRepository`, and dedicated history services across all four Week 2 workflows (`explanation_history_service.py`, `bug_scan_history_service.py`, `test_generation_history_service.py`, `review_history_service.py`, `analysis_run_history_service.py`) (`PRs #100–#102, #112, #121, #122, #129`).
- Technical implementation details: Persisted run metadata, findings, and regression-tested query optimization / audit consistency across orchestrators and frontend analysis history types.
- Relevant modules/files: `backend/app/models/analysis_run.py`, `backend/app/models/analysis_finding.py`, `backend/migrations/versions/f1c2d3e4b5a6_add_analysis_runs_and_findings.py`, `backend/app/repositories/analysis_run_repository.py`, `backend/app/services/analysis_run_history_service.py`, `backend/app/services/explanation_history_service.py`, `backend/app/services/bug_scan_history_service.py`, `backend/app/services/test_generation_history_service.py`, `backend/app/services/review_history_service.py` (PRs `#100–#102, #112, #121, #122, #129`).
- Implementation status: Verified

**Workflow Task Persistence, Checkpoints, Audit History & Recovery Schema (Week 3)**

- Description of actual work: Implemented Week 3 autonomous workflow persistence models (tasks, plans, approvals, executions, verification/publication audit tables in `task.py`), migration `b3c4d5e6f7a8`, `TaskRepository`, and `task_history_service.py` with crash-recovery and audit-consistency tests (`PRs #132, #160, #174`).
- Technical implementation details: Supported persisted verification outcomes, publication authorization records, Draft PR traceability, and state recovery queries.
- Relevant modules/files: `backend/app/models/task.py`, `backend/app/repositories/task_repository.py`, `backend/app/services/task_history_service.py`, `backend/migrations/versions/b3c4d5e6f7a8_add_workflow_automation_tables.py` (PRs `#132, #160, #174`).
- Implementation status: Verified

**RBAC Security Enforcement, Restricted Test Runner JUnit/Coverage & F25 Secondary Verification**

- Description of actual work: Implemented three platform-hardening pillars: Role-Based Access Control (`UserRole`, JWT role claims, route permission guards, `.github/workflows/security-ci.yml`, `F30` / `#247`), secondary Gitleaks diff scanner + P-28 LLM-as-judge requirement verifier (`F25` / `#248`), and container-isolated test runner with JUnit XML and coverage report parsing (`F23` / `#250`).
- Technical implementation details: Added `gitleaks_scanner.py`, `test_reports.py`, RBAC dependencies in `dependencies.py` + DB migration, and dedicated verification suites (`test_independent_verification_f25.py`, `test_restricted_test_runner_f23.py`).
- Relevant modules/files: `.github/workflows/security-ci.yml`, `backend/app/api/v1/dependencies.py`, `backend/app/models/user.py`, `backend/sandbox/gitleaks_scanner.py`, `backend/ai/services/requirement_verifier.py`, `backend/app/services/independent_verifier.py`, `backend/sandbox/test_reports.py`, `backend/sandbox/test_runner.py`, `backend/tests/test_independent_verification_f25.py`, `backend/tests/test_restricted_test_runner_f23.py` (PRs `#247, #248, #250`).
- Implementation status: Verified

### B. Other Repository Contributions

- Authored Week 1 Day 7 database integration suite (`test_om_day7.py`, `PR #69`, later consolidated during test cleanup) and migration/daily-task status synchronization.

### C. Attribution Limitations

- PRs `#102, #248, #250` include follow-up/review-fix commits authored by Meet Virugama alongside Om's primary implementation commits.
- Six bug-detection range/deduplication commits (`1685ce45..97e12453`) on `origin/bug-detection-resolved` are unmerged ahead of `main` and are excluded from completed work.

---

# Prit Zania

- Enrollment number: `202401495`
- GitHub username: `@Prit-Zania`

### A. Major Contributions

**Repository Scanner Engine, AST Parser, Dependency Graph & Framework/Convention Detection**

- Description of actual work: Built the `backend/scanner/` subsystem covering `FileWalker`, `LanguageDetector`, initial Tree-sitter AST `Parser`, `DependencyGraphBuilder`, `TestMapper`, `SymbolExtractor` + `ast_rules.py` structural rules, `FrameworkDetector`, `ImportTracker`, and `SourceMapper` diff-to-symbol resolver (`PRs #6, #7, #15, #23, #29, #37, #84, #90, #103, #113`).
- Technical implementation details: Established AST extraction, call/import graph construction, framework/test convention detection for test generation, and AST reliability test suites (`test_walker.py`, `test_parser_reliability.py`, `test_source_mapper.py`).
- Relevant modules/files: `backend/scanner/walker.py`, `backend/scanner/detector.py`, `backend/scanner/parser.py`, `backend/scanner/symbols.py`, `backend/scanner/graph.py`, `backend/scanner/test_mapper.py`, `backend/scanner/ast_rules.py`, `backend/scanner/extractor.py`, `backend/scanner/framework_detector.py`, `backend/scanner/import_tracker.py`, `backend/scanner/source_location.py`, `backend/scanner/source_mapper.py`, `backend/tests/test_walker.py`, `backend/tests/test_parser_reliability.py`, `backend/tests/test_source_mapper.py` (PRs `#6, #7, #15, #23, #29, #37, #84, #90, #103, #113`).
- Implementation status: Verified

**Isolated Task Workspace, Sandboxed Command/Test Runner, Diff Verifier & Host Git Push Isolation**

- Description of actual work: Built the `backend/sandbox/` isolated execution layer: `WorkspaceManager`, `path_guard.py`, `resource_monitor.py`, `command_runner.py`, `test_runner.py`, `tool_policy_bridge.py`, `diff_verifier.py`, `task_test_planner.py`, and host-side git push credential isolation (`F26` / `#233`) across Week 3 (`PRs #144–#146, #150, #152, #155, #157, #233`).
- Technical implementation details: Implemented git worktree lifecycle management, symlink/path-escape guards, restricted test execution, crash recovery/stale revision detection, secret/diff verification gates, and credential-isolated host git pushes.
- Relevant modules/files: `backend/sandbox/workspace_manager.py`, `backend/sandbox/path_guard.py`, `backend/sandbox/resource_monitor.py`, `backend/sandbox/command_runner.py`, `backend/sandbox/test_runner.py`, `backend/sandbox/tool_policy_bridge.py`, `backend/sandbox/diff_verifier.py`, `backend/scanner/task_test_planner.py`, `backend/scanner/workspace_preflight.py`, `backend/tests/test_host_git_push_credential_isolation.py` (PRs `#144–#146, #150, #152, #155, #157, #233`).
- Implementation status: Verified

**F24 LLM-Driven Bounded Self-Repair Loop & Anti-Reward-Hacking Guards**

- Description of actual work: Implemented LLM-driven bounded self-repair (`BoundedRepairLoop`, `LLMRepairSynthesizer`, repair prompt/schemas) with anti-reward-hacking enforcement (`F24` / `PR #236`).
- Technical implementation details: Integrated failure traceback diagnosis, LLM patch synthesis, patch validation, and anti-reward-hacking checks into `task_execution_orchestrator.py` and `repair_service.py` with dedicated unit coverage (`test_bounded_repair_loop_f24.py`).
- Relevant modules/files: `backend/ai/services/bounded_repair_loop.py`, `backend/ai/services/llm_repair_synthesizer.py`, `backend/ai/prompts/repair_code_system.txt`, `backend/app/schemas/repair.py`, `backend/app/services/repair_service.py`, `backend/tests/test_bounded_repair_loop_f24.py` (PR `#236`).
- Implementation status: Verified

### B. Other Repository Contributions

- Authored AST test fixtures (`defect_sample.js`, `ambiguous_sample.py`) and updated Week 2/Week 3 task acceptance tracking.

### C. Attribution Limitations

- `PR #84` and `PR #103` include collaboration/fix commits by `meetvirugama`; PRs `#77, #78, #83` overlapped with work already landed via `PR #84` with empty or redundant diffs.

---

# Divya Patel

- Enrollment number: `202401446`
- GitHub username: `@DivuPatel03`

### A. Major Contributions

**Symbol-Aware Chunker, Chunk Data Model & Incremental Indexing Foundation (Week 1)**

- Description of actual work: Implemented `backend/indexer/` data models (`Chunk`, `ChunkStatus`), symbol-aware code chunker with large-symbol splitting and SHA-256 content hashing, embedding queue alignment, and initial `IncrementalIndexer` (`PRs #5, #31, #32, #34, #35, #39–#41`).
- Technical implementation details: Integrated Prit's `Symbol` interface into chunk boundary splitting, added deduplication content hashes, and built incremental file indexing scaffolding later expanded in Week 2–4 performance PRs.
- Relevant modules/files: `backend/indexer/__init__.py`, `backend/indexer/models.py`, `backend/indexer/chunker.py`, `backend/indexer/incremental.py` (PRs `#5, #31, #32, #34, #35, #39–#41`).
- Implementation status: Verified

**Static Review Adapter, Static Bug Scanner & Blast Radius Engine (Week 2)**

- Description of actual work: Implemented `backend/review/static_reviewer.py`, `StaticBugScanner`, blast radius analysis, and combined static + AI review findings aggregation (`PRs #81, #97–#99`).
- Technical implementation details: Built normalized static finding adapters and regression tests (`test_static_reviewer.py`, `test_static_bug_scanner.py`).
- Relevant modules/files: `backend/review/__init__.py`, `backend/review/static_reviewer.py`, `backend/scanner/static_bug_scanner.py`, `backend/tests/test_static_reviewer.py`, `backend/tests/test_static_bug_scanner.py` (PRs `#81, #97, #98, #99`).
- Implementation status: Verified

**Policy-Enforced Tool Router, Argument Validation & Command Allowlist (Week 3)**

- Description of actual work: Implemented argument validation, policy enforcement, and command allowlisting in `ToolRouter` (`PRs #151, #156, #163`).
- Technical implementation details: Added strict parameter validation, command allowlist enforcement, and unit coverage in `test_tool_router.py`.
- Relevant modules/files: `backend/agent/tools/router.py`, `backend/tests/test_tool_router.py` (PRs `#151, #156, #163`).
- Implementation status: Verified

### B. Other Repository Contributions

- Delivered focused unit tests covering static bug scanning, static code review combination, and tool router policy validation.

### C. Attribution Limitations

- `PR #80` (`feat(agent): define Week 2 tool router interface`) was opened by `@DivuPatel03`, but its single Git commit (`3ed5da42`) was authored by `meetvirugama`; PRs `#81, #151, #156` also contain follow-up/merge commits by `meetvirugama`.

---

# Keval

- Enrollment number: `202401470`
- GitHub username: `@Keval-Shah15`

### A. Major Contributions

**Week 1 Test Infrastructure, Node.js/TypeScript Fixtures & GitHub/Pipeline Integration Tests**

- Description of actual work: Established the Week 1 `pytest` infrastructure (`pytest.ini`, `conftest.py`), sample Node.js and TypeScript test fixture repositories, GitHub API mock suite (`test_github_mocks.py`), repository engine tests (`test_repository_engine.py`), RAG retrieval tests (`test_rag.py`), and end-to-end Week 1 pipeline integration tests (`test_pipeline_integration.py`) (`PRs #45, #48, #70`).
- Technical implementation details: Configured shared test fixtures, GitHub mock payloads, multi-language sample repos, and Week 1 end-to-end verification tests across GitHub -> DB -> Scanner -> Indexer -> RAG stages.
- Relevant modules/files: `backend/tests/conftest.py`, `backend/tests/test_github_mocks.py`, `backend/tests/test_repository_engine.py`, `backend/tests/test_rag.py`, `backend/tests/test_pipeline_integration.py`, `backend/tests/fixtures/nodejs_sample/index.js`, `backend/tests/fixtures/typescript_sample/index.ts` (PRs `#45, #48, #70`).
- Implementation status: Verified

### B. Other Repository Contributions

- Resolved Week 1 merge compatibility fixes across test fixtures and `requirements.txt` (`0dbcfc4f`).

### C. Attribution Limitations

- Week 2 QA acceptance deliverables (`PR #131` on branch `feature/W2-day1-7-keval-qa-acceptance`, adding `backend/tests/fixtures/defect_fixtures/` and historical `Docs/week2_qa_acceptance_report.md` naming Keval as QA Lead) were authored in Git by `meetvirugama <meet56963@gmail.com>` rather than Keval's Git account (`202401470@dau.ac.in`), leaving direct authorship of Week 2 QA artifacts **Partially verified**.
- Earlier Week 1 test files (`conftest.py`, etc.) were subsequently refactored/consolidated in later team PRs (`#282`).

---

# Madhav Thesiya

- Enrollment number: Not available
- GitHub username: `@madhavthesiya`

### A. Major Contributions

- None verified. Zero Git commits and zero Pull Requests appear under `@madhavthesiya`.

### B. Other Repository Contributions

- Recorded one comment (`"Hello "`) on PR/Issue `#1` (`2026-09-21`).

### C. Attribution Limitations

- No code, documentation, review decision, or issue triage evidence exists to verify technical implementation contributions; status is classified as **Unverified**.

---

## 3. Unattributed and Ambiguous Work

### 3.1 Secondary Emails & Co-Authored Commits
- Two commits on `main` (`f1ab565f` in `PR #107` and `5e1fb8cc` in `PR #108`) use `sukun.h.dalal@gmail.com` with commit author name `Sukun Hiren Dalal` rather than the linked account email `202401217@dau.ac.in`, and carry `Co-authored-by: Claude Opus 5.5`. Both were submitted in PRs authored by `@202401217-sketch` and map cleanly to Sukun Hiren Dalal.

### 3.2 Bot & PR-Creator Attribution Discrepancies
- **`ai-dev-platform-local[bot]` PRs (6 merged):** Git commit history confirms all underlying commits in PRs `#180, #220, #221, #241, #257` were authored by `meetvirugama`, while all commits in PR `#294` were authored by `Parth Solanki`.
- **`coderabbitai[bot]` Commit:** Commit `309a604b` inside Dharmraj's `PR #123` (`docs(frontend): document repository chat behavior and citation navigation`) was committed under the bot identity `136622811+coderabbitai[bot]@users.noreply.github.com`.
- **20 PRs Opened by `@Meetvirugama` Containing Parth's Commits:** PRs `#269–#275, #278–#282, #284–#287, #299–#301, #303` were opened/merged by Meet Virugama, while all of their non-merge Git commits are authored by `Parth Solanki <202401263@dau.ac.in>`.

### 3.3 Shared PR & Named-Teammate Commit Ambiguity
- **Meet commits labeled for teammates:** `PR #10` (`DEV Day 1-3`) and `PR #131` (`feature/W2-day1-7-keval-qa-acceptance`, naming Keval as QA Lead) were committed solely by `meetvirugama`; PRs `#251, #252, #253` implementing Dev's Issues `#243–#245` were also committed by `meetvirugama`.
- **Multi-author PRs:** PRs `#80, #81, #84, #89, #94, #102, #103, #105, #135, #143, #148, #150–#153, #155–#157, #177, #202, #219, #222, #223, #225, #226, #230–#232, #234, #248–#250` contain commits from multiple authors; `07_INTERNAL_VERIFICATION_LEDGER.md` traces each commit to its exact Git author.

### 3.4 Documentation vs. Codebase Currency & Unlinked Issues
- Several static documentation files (`documentation/01-overview/FEATURES.md`, `documentation/08-reference/KNOWN_LIMITATIONS.md`) describe an earlier snapshot prior to `PR #295`, `PR #299`, and `PR #303`. For example, direct inspection of `main` (`05eb5bb2`) confirms that SSE chat streaming and server-side `ChatConversation` persistence (`backend/app/api/v1/chat.py`), a Redis-backed durable workflow worker (`backend/app/workers/workflow_worker.py`), and Groq + Jina-only providers are implemented on `main`, while dynamic external MCP server CRUD was intentionally removed in `f864fe91` (`backend/app/api/v1/mcp_registry.py`).
- Week 1–3 detailed planning markdown files (`Docs/week1.md..week3.md` and earlier `Docs/daily_tasks.md`) were removed/consolidated from HEAD in `5aa4b352` (`PR #282`), remaining accessible in Git history (`5aa4b352^`).
- Issues `#197, #209, #212, #218` show empty `linked_prs` metadata on GitHub despite verified implementations landing via `PR #143`/`#241` (`a1cf12d3`, `7edd090c`, `b4d41ba9`, `e903dd3d`).

### 3.5 Planned or Partially Verified Features
- **Issue `#260` (`F-42` Shared Singleton Tree-Sitter Grammar Registry & LRU Cache):** Assigned to Dev Fultariya and closed without a PR; direct inspection of `backend/scanner/parser.py` confirms `Parser.__init__` still uses per-instance `self._parser_cache`, so `F-42` is **Planned only** / not implemented on `main`.
- **Nightly AI Quality Evaluation Workflow (`.github/workflows/nightly-quality-evaluation.yml`):** Implemented in `PR #241`, but failed in all 19 observed GitHub Actions workflow runs (`19/19` failures), so CI execution verification remains incomplete.

### 3.6 Unmerged PRs & Diverged Branches (Excluded from Completed Work)
- **Open PR `#302` (`origin/yug`, `@Yug9427`):** 7 unmerged commits (`c0721268..0ea49193`) adding private/SHA-256 repository sync, vector cleanup on disconnect, Groq 400/413 explain fixes, worker/SSE hardening, and studio elicitation UX.
- **Closed Unmerged PRs:** `#2` (`Dharmraj06`, superseded by `#8`), `#87` (`Meetvirugama`), `#136` (`Yug9427`, `4170fd6e`), `#167` (`202401217-sketch`, superseded by `#168`), `#267` (`parths1409`, `cf39ceb1`), `#296` (`Dharmraj06`, 4 prompt-budget commits `af9c4280..94ace67e`), `#297` (`DevFultariya`, 11 commits; only compatible subset integrated by Yug in `3accec2c`), and `#298` (`Dharmraj06`, `c2d64f2f`).
- **Unmerged Ahead Branches:** `origin/bug-detection-resolved` (6 commits `1685ce45..97e12453` by `@OM202401238` + merge `17aba862` by `@Yug9427`), `origin/perf/perf-01-self-host-fonts-cache` (`bb9315c6` by `@Dharmraj06`), and `origin/perf/perf-06-web-vitals` (`b0d3373b` by `@Dharmraj06`).
