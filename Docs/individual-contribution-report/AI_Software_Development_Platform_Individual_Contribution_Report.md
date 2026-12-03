# AI-Powered Software Development Platform — Individual Contribution Report

**Course Deliverable:** Software Engineering Project Documentation — Individual Contribution Report  
**Project Name:** AI-Powered Software Development Platform (`agentic-swe-platform`)  
**Repository URL:** https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform  
**Authoritative Documentation Baseline:** `documentation/` (`5d0b3ff`), Root Audit & Task Planner Guides, and Software Engineering Package (`feat/production-task-planner-vm`: `d4caf4d` + `b15c7ca`)  
**Verified Repository Head (`main`):** `05eb5bb292dbed7e9fa3ca0fae96490b26e22ff1` *(incorporating Sprint 07 `PR #303` merge)*  
**Report Date:** December 3, 2026  

---

## Official Team Roster

| # | Full Name | Enrollment Number | GitHub Handle | Primary Role / Engineering Ownership |
|---:|---|---|---|---|
| 1 | **Dharmraj Vaghela** *(Team Leader)* | `202401236` | `@Dharmraj06` | Team Leadership, Frontend Workbench Architecture, Backend Reliability & Citation Grounding |
| 2 | **Meet Virugama** | `202401243` | `@Meetvirugama` | AI/RAG Core Architecture, LLM Gateway, Autonomous Execution Loop, Evaluation & Maintainer Integration |
| 3 | **Om Vaghela** | `202401238` | `@OM202401238` | PostgreSQL + `pgvector` Schema Design, Persistence History, RBAC Enforcement & 5D Verification Gates |
| 4 | **Yug Malaviya** | `202401256` | `@Yug9427` | FastAPI API Orchestration, Code Intelligence Modernization, Persistent SSE Chat, Phases 3–5 & UX Overhaul |
| 5 | **Parth Solanki** | `202401263` | `@parths1409` | GitHub App Lifecycle, Groq/Jina Provider Migration, Durable Task Planner VM, Sync Reliability & Cloud CI/CD |
| 6 | **Dev Fultariya** | `202401254` | `@DevFultariya` | Developer Intelligence AI Engines, Task/DAG Governance Schemas, Independent Verifier & Backend Performance |
| 7 | **Divya Patel** | `202401446` | `@DivuPatel03` | Symbol-Aware Code Chunking, Static Analysis Adapters & Policy-Enforced Tool Routing |
| 8 | **Sukun Hiren Dalal** | `202401217` | `@202401217-sketch` | Application Security Architecture, Input/Header/Rate-Limit Controls, Prompt-Injection Defense & Secret Redaction |
| 9 | **Prit Zania** | `202401495` | `@Prit-Zania` | Multi-Language AST Scanner, Isolated Workspace Sandbox, Host Git Push Isolation & Bounded Self-Repair Loop |
| 10 | **Keval Shah** | `202401470` | `@Keval-Shah15` | Pytest Infrastructure, Multi-Language Sample Fixtures & Sprint 02 Integration Verification *(Sprint 03 QA Partially Verified)* |

---

## 1. Executive Summary & Project Overview

The **AI-Powered Software Development Platform** (`agentic-swe-platform`) is a full-stack, multi-tenant software engineering workbench designed to index connected GitHub repositories, build structural and semantic code understanding, provide cited developer intelligence assistance, and execute human-governed autonomous code-modification workflows culminating in GitHub Draft Pull Requests.

Across seven iterative engineering sprints (`Sprint 01` through `Sprint 07`), the ten-member team delivered a modular web application comprising a **React 19 + TypeScript 6 + Vite 8 + Tailwind CSS v4** frontend workbench, a **FastAPI (Python 3.11)** API backend protected by six pure-ASGI middlewares, durable **Redis-backed background workers** (`sync_worker`, `webhook_worker`, `workflow_worker`), a **PostgreSQL + `pgvector` (HNSW)** persistence tier spanning **28 database tables** across **24 linear Alembic revisions**, a multi-language **Tree-sitter + structural CST + optional SCIP** code intelligence scanner, a **Groq LLM (`openai/gpt-oss-120b`) + Jina AI (`jina-embeddings-v2-base-code`, 768-d)** hybrid retrieval and citation-grounded generation pipeline, four **Developer Intelligence Studios**, and a sandboxed **Prompt-to-Draft-PR** autonomous engineering loop.

### Source-of-Truth & Baseline Reconciliation Note

This report has been reconstructed strictly according to the governing source-of-truth hierarchy:
1. **Meet Virugama's latest project documentation** (`documentation/` at frozen snapshot `5d0b3ff`, root architectural/audit documents `TASK_PLANNER_*`, `PROMPT_TO_PR_REAL_API_AUDIT.md`, `Docs/INDEXING_RELIABILITY_IMPLEMENTATION.md`, and `Docs/production_task_planner_vm_implementation.md`) serves as the primary authority for architectural design decisions and functional intent.
2. **Authoritative Software Engineering Documentation** (`70` specification files spanning requirements, use cases, user stories, sprints, system/object design, UML diagrams, incomplete scope, and verification summaries at baseline `feat/production-task-planner-vm`: `d4caf4d + b15c7ca`) governs academic structure, sprint numbering (`Sprint 01`..`Sprint 07`), requirement IDs (`FR-001`..`FR-066`, `NFR-001`..`NFR-024`, `UC-001`..`UC-032`, `US-001`..`US-032`, `US-F01`..`US-F08`), and formal implementation status totals.
3. **Current repository source code** (`main` `05eb5bb`) was cross-checked to verify claims and reconcile snapshots: notably, `documentation/` reflects `5d0b3ff` (prior to Sprint 06 persistent chat, SSE streaming, Groq/Jina-only consolidation, and Phases 3–5), while `PR #303` merged Sprint 07's `b15c7ca` + `bba4119` onto `main`. Where historical Git records and official roster data diverged, discrepancies are documented transparently rather than harmonized silently.
4. **GitHub PRs and Git commit history** support module-level attribution; implementation contribution is evaluated strictly by verified technical functionality delivered on `main` rather than raw commit counts or lines of code.

---

## 2. Project Objectives, Scope & Quantitative Coverage

### 2.1 Core Engineering Objectives

1. **Structural & Semantic Repository Comprehension:** Transform raw GitHub repositories into incremental, SHA-256-tracked AST symbol graphs (`Tree-sitter` across 8 languages + deterministic structural CST fallback + optional SCIP indexing), weighted PageRank importance scores, git co-change couplings, cAST symbol-aware chunks, and 768-dimensional Jina embeddings in `pgvector` HNSW indexes.
2. **Fail-Closed Grounded Assistance:** Eliminate fabricated file paths and hallucinated line numbers by coupling intent-weighted Reciprocal Rank Fusion (`k=60`) hybrid search, 1-hop symbol-graph expansion, and cross-encoder reranking with `GroundingValidator` interval-overlap span verification and unified DB-first / GitHub-fallback `SourceResolver`.
3. **Unified Developer Intelligence Studios:** Deliver four specialized analysis workflows—**Code Explanation**, **Hybrid Bug Detection** (AST rules, taint analysis, optional CLI scanners, 2-hop graph slice, counterevidence validation), **Framework-Aware Test Generation** (with optional isolated execution verification), and **5-Dimension AI Code Review** (confidence-gated inline PR comments + feedback persistence)—all tracked via normalized `AnalysisRun` and `AnalysisFinding` history.
4. **Human-Governed Autonomous Task Execution:** Implement an end-to-end **Prompt-to-Draft-PR** pipeline enforcing **Human Governance Gate 1** (plan creation, DAG validation, critic score, and immutable SHA-bound approval before code edits) and **Human Governance Gate 2** (5-dimensional / 12-check `IndependentVerifier` pass and explicit SHA-bound publication authorization before protected-branch-shielded host Git push and GitHub Draft PR creation).
5. **Production Security & Operational Resilience:** Protect multi-tenant repositories through GitHub OAuth PKCE, short-lived JWT + rotating refresh tokens, Redis revocation broadcasting, monotonic RBAC (`VIEWER < DEVELOPER < ADMIN`), prompt-injection data boundaries, automated secret redaction, fail-closed `container`/`runner` gVisor sandboxes, and durable Redis queue workers (`sync_worker`, `webhook_worker`, `workflow_worker`).

### 2.2 Canonical Software Engineering Coverage Totals

| Artifact Category | Total Defined | Fully Implemented | Partially Implemented | Not Implemented | Scope & Status Notes |
|---|---:|---:|---:|---:|---|
| **Canonical Actors (`ACT-001`..`ACT-007`)** | **7** | — | — | — | Visitor, Viewer, Developer, Admin, GitHub Platform, Background Workers, Sandbox Runner |
| **Functional Requirements (`FR-001`..`FR-066`)** | **66** | **59** *(89.4%)* | **7** *(10.6%)* | **0** *(0.0%)* | Partial: `FR-029`, `FR-032`, `FR-043`, `FR-053`, `FR-054`, `FR-058`, `FR-066` |
| **Non-Functional Requirements (`NFR-001`..`NFR-024`)** | **24** | **16** *(66.7%)* | **8** *(33.3%)* | **0** *(0.0%)* | Partial: `NFR-006..008`, `NFR-012`, `NFR-015`, `NFR-020`, `NFR-021`, `NFR-024` |
| **Combined Active Requirements (`FR + NFR`)** | **90** | **75** *(83.3%)* | **15** *(16.7%)* | **0** *(0.0%)* | Evaluated at authoritative SE baseline (`d4caf4d + b15c7ca`) |
| **Canonical Use Cases (`UC-001`..`UC-032`)** | **32** | **28** *(87.5%)* | **4** *(12.5%)* | **0** *(0.0%)* | Partial: `UC-011`, `UC-020`, `UC-022`, `UC-028` |
| **Active User Stories (`US-001`..`US-032`)** | **32** | **28** *(87.5%)* | **4** *(12.5%)* | **0** *(0.0%)* | Partial: `US-011`, `US-020`, `US-022`, `US-028` |
| **Future Scope Stories (`US-F01`..`US-F08`)** | **8** | **0** *(0.0%)* | **2** *(25.0%)* | **6** *(75.0%)* | Deferred/Future: Remote MCP, Multi-patch, VM Compose/Doc, Unified PR table, DBOS/Rollout, Playwright, MicroVM, ONNX/Adaptive Review |

---

## 3. Team Composition & Contribution Governance

The official project team consists of **ten Bachelor of Technology / Software Engineering students** organized under the leadership of **Dharmraj Vaghela (`202401236`)**. Following the project's module-ownership conventions (`documentation/06-development/CONTRIBUTING.md`) while collaborating across pull requests and stabilization sprints, members owned complementary vertical slices spanning frontend studios, FastAPI services, database migrations, repository scanning/chunking, AI/RAG pipelines, application security, sandbox isolation, and testing.

Three governance principles strictly shape how contributions are attributed in this report:
1. **Verified Code Over Proxy Metrics:** Raw PR counts, commit counts, and line-diff volumes are never used to rank or inflate individual standing. Several high-impact changes landed in consolidated PRs, while some team members focused intensely on focused security gates, database migrations, or UI views.
2. **Actual Git Commit & Implementation Attribution:** Where `@Meetvirugama` opened integration PRs or `ai-dev-platform-local[bot]` opened automated batch PRs on behalf of teammates (`Parth Solanki` in 20 Sprint 06–07 PRs, `Meet Virugama` in 5 bot PRs), implementation credit follows verified commit authorship and code diffs rather than PR opener metadata alone. Conversely, historical PRs opened with teammate labels whose underlying code commits were authored solely by `Meet Virugama` (`PR #10`, `PR #131`) are disclosed conservatively.
3. **Strict Exclusion of Unmerged & Abandoned Work:** Open `PR #302` (`origin/yug`), closed unmerged PRs (`#2`, `#87`, `#136`, `#167`, `#267`, `#296`, `#297`, `#298`), and unmerged feature branches (`origin/bug-detection-resolved`, `origin/perf/*`) are excluded from delivered platform functionality and recorded solely in verification disclosures.

---

## 4. System Architecture & Technology Stack

### 4.1 Five-Plane Production Architecture

The platform executes as five decoupled logical planes enforcing strict security, durability, and tenant-isolation boundaries:

```
+-----------------------------------------------------------------------------+
|  1. PRESENTATION PLANE (Vercel SPA — frontend/src/)                         |
|  React 19 + TypeScript 6 + Vite 8 + Tailwind v4 + TanStack Query + Zustand  |
|  Auth/Dashboard | Explorer | Chat | Explain | Bugs | Tests | Review | Tasks |
+--------------------------------------+--------------------------------------+
                                       | HTTPS JSON + /api/v1/events (SSE)
                                       v
+-----------------------------------------------------------------------------+
|  2. API & MIDDLEWARE PLANE (Azure App Service FastAPI — backend/app/)       |
|  Pure ASGI Pipeline: SecurityHeaders -> GZip(non-SSE) -> CORS ->            |
|                      RateLimit -> JWTMiddleware -> RequestContext           |
|  Routers: auth | github | repositories | analysis | chat | memory |          |
|           issues | tasks | mcp_registry | events | health                   |
+----------+-----------------------------+------------------------+-----------+
           |                             |                        |
           v                             v                        v
+-------------------------+   +-----------------------+  +--------------------+
| 3. WORKER PLANE         |   | 4. INTELLIGENCE PLANE |  | 5. SANDBOX PLANE   |
| sync_worker (Redis)     |   | scanner/ (8-lang AST) |  | WorkspaceManager   |
| webhook_worker (DB/Red) |   | indexer/ (cAST+embed) |  | ToolRouter (19+3)  |
| workflow_worker (LMOVE) |   | ai/ (RAG, Groq, 4-St, |  | Local/Docker/gVisor|
| Leases + Retry + DLQ    |   |  TaskPlanner, Repair) |  | Isolated Runner VM |
+-------------------------+   +-----------------------+  +--------------------+
           |                             |                        |
           +--------------+--------------+------------------------+
                          v
+-----------------------------------------------------------------------------+
|  DATA, CACHE & EXTERNAL INTEGRATIONS                                        |
|  PostgreSQL 15/16 + pgvector HNSW (28 tables, 24 Alembic revisions)         |
|  Upstash Redis 7 (JWT blocklist, key pool, L2 cache, queues, Streams/PubSub)|
|  GitHub App (OAuth PKCE, Signed Webhooks, Source API, Draft PRs)            |
|  Groq LLM API (openai/gpt-oss-120b)  |  Jina AI (jina-embeddings-v2 768-d)  |
|  OpenTelemetry (OTLP) + Langfuse LLM Observability                          |
+-----------------------------------------------------------------------------+
```

### 4.2 Verified Technology Stack

| Layer | Technology & Version | Verified Engineering Usage |
|---|---|---|
| **Frontend Core** | React `19.2`, TypeScript `6.0`, Vite `8.0`, Tailwind CSS `4.2` | Multi-studio SPA workbench, custom neutral light/dark design system, virtualized file/diff rendering |
| **Frontend State & I/O** | TanStack Query `5.91`, Zustand `5.0`, Axios, MSW `2.x` | Server-state caching separated from ephemeral UI/auth/progress stores; mock-free prod with MSW test harness |
| **Backend Web Framework** | Python `3.11`, FastAPI `0.115+`, Pydantic v2, Uvicorn/Starlette | Typed OpenAPI contracts (`129+` operations), pure-ASGI middleware stack, SSE streaming with `Last-Event-ID` replay |
| **Database & Vector Store** | PostgreSQL `15/16`, `pgvector 0.3+` (HNSW), SQLAlchemy `2.0`, Alembic | `28` relational tables across `24` linear migrations (`24498ac67b3e`..`p4d5e6f7a8b9`), `Vector(768)`, GIN `tsvector` |
| **Queue, Cache & Locking** | Redis `7` (`rediss://` TLS in prod) | Token blocklist/revocation Pub/Sub, embedding L2 cache, sync/workflow lists (`BLMOVE` + TTL leases + DLQ), SSE Streams |
| **AI & Retrieval Providers** | Groq API (`openai/gpt-oss-120b`), Jina AI (`jina-embeddings-v2-base-code`), MiniLM cross-encoder | Standardized Groq-only LLM inference + multi-key Redis pool and Jina-only 768-d embeddings with circuit breaker |
| **Code Scanning & Static QA** | `tree-sitter 0.23+`, `tree-sitter-language-pack`, structural CST, Ruff, Bandit, Semgrep/OSV/Gitleaks | 8-language AST symbol/edge extraction, PageRank centrality, taint tracking, co-change mining, cAST chunking |
| **Sandbox & Execution** | Git Worktrees, Docker Engine + gVisor (`runsc`), HTTP Runner Daemon | Offline container/runner execution, `ToolRouter` JSON-Schema Draft 2020-12 validation, fail-closed host Git push |
| **Observability & Deploy** | OpenTelemetry, Langfuse, GitHub Actions, Azure App Service, Vercel | Trace/metric instrumentation, 5 CI/CD workflows, Docker multi-stage CPU PyTorch image, Vercel `/api/*` rewrite |

---

## 5. Sprint-Wise Project Development Summary (`Sprint 01` .. `Sprint 07`)

Following the authoritative Software Engineering reconstruction, repository evolution is structured into **seven formal sprints (`Sprint 01` through `Sprint 07`)** mapped cleanly to verified Pull Requests, database migrations, and architectural milestones:

| Sprint | Title & Focus | Git PR / Commit Boundary | Alembic Migrations | Core Deliverables & Primary Contributors |
|---|---|---|---|---|
| **Sprint 01** | **Foundation: Skeleton, Auth, DB Schema, Scanner & Chunker** | PR `#1` – `#27` *(excl. unmerged `#2`)* | `24498ac67b3e`, `5f6dc031921b`, `aef3bb17eb34`, `cb4e2a7d0f31`, `e7b8c9d0f1a2` *(5)* | FastAPI skeleton (`#3`), initial AI contracts & LLM gateway (`#1, #4, #20, #21`), 5 core migrations + ORM isolation (`#11, #13, #14, #18, #19, #27`), GitHub OAuth & sync orchestration (`#16, #25`), AST walker/detector/parser (`#6, #7, #15, #23`), symbol chunker (`#5`), React/TS auth shell & dashboard (`#8, #17, #26`), API security & secret scan baseline (`#22`). **Contributors:** Meet, Yug, Om, Dharmraj, Prit, Divya, Dev, Sukun. |
| **Sprint 02** | **Integration: Hybrid Retrieval, RAG Chat & Security Gate** | PR `#28` – `#75` | `d5e6f7a8b9c0`, `e8f9a0b1c2d3` *(2)* | Hybrid vector+lexical RRF search (`#28, #33`), `ContextBuilder` + `RAGPipeline` + `GroundingValidator` (`#36, #42, #47, #50, #51, #57`), GitHub App linking & source client (`#30`), `DependencyGraphBuilder` + `IncrementalIndexer` (`#29, #31–#35, #39–#41`), Repository Chat API & UI (`#38, #46, #49, #67, #68`), Sprint security gates (`#43, #44, #53–#66`), Node/TS fixtures & integration tests (`#45, #48, #70`), full integration & SSE sync (`#72, #74, #75`). **Contributors:** All 10 official members. |
| **Sprint 03** | **Developer Intelligence: AST Rules, Shared Context & 4 Studios** | PR `#76` – `#137` *(excl. `#132` & unmerged `#86, #87, #136`)* | `b627460d74e0`, `f1c2d3e4b5a6` *(2)* | Shared `IntelligenceContext` facade (`#73, #85, #92, #93`), `AnalysisRun`/`AnalysisFinding` persistence & 4 history services (`#100–#102, #112, #121, #122, #129`), `GitHubSourceService` (`#79, #88, #94, #127`), `ast_rules`, `SourceMapper`, `FrameworkDetector` (`#84, #90, #103, #113`), `StaticReviewer` & `StaticBugScanner` (`#81, #97–#99`), 4 AI analysis engines (`#124, #125, #128, #130, #133, #134`), orchestration APIs (`#76, #91, #96, #106, #119, #135`), prompt-injection defense & redaction (`#107–#111, #114–#118`), 4 Studio UIs (`#82, #89, #104, #105, #120, #123, #126`). **Contributors:** Meet, Yug, Dharmraj, Om, Parth, Dev, Divya, Sukun, Prit *(+ Sprint 03 QA fixtures in `#131` Git-authored by Meet naming Keval).* |
| **Sprint 04** | **Autonomous Workflow: Plan, Approval, Sandbox, Repair & Draft PR** | PR `#132` + `#138` – `#175` *(excl. unmerged `#167`)* | `b3c4d5e6f7a8`, `c94e1f8a2d73` *(2)* | Workflow/task/checkpoint persistence (`#132, #160, #174`), task intake, DAG validation, `FailureTracebackAnalyzer`, `IndependentVerifier` (`#138, #148, #153, #162, #164`), `TaskPlanner` & `AgentExecutionLoop` (`#140, #158, #175`), task/issues APIs (`#143, #159, #165`), `WorkspaceManager`, `path_guard`, `CommandRunner`, `TestRunner`, `DiffVerifier` (`#144–#146, #150, #152, #155, #157`), `ToolRouter` allowlist (`#151, #156, #163`), `GitBranchService` & Draft PR flow (`#139, #142, #149, #173`), Task Dashboard/Approval/Verification UI (`#141, #147, #154, #161`), `tool_api_policy.py` & git push guards (`#166, #168–#172`). **Contributors:** Meet, Yug, Dharmraj, Om, Parth, Dev, Divya, Sukun, Prit. |
| **Sprint 05** | **Consolidation, Hardening & F-Series Engineering (`F01`–`F40`)** | PR `#176` – `#253` | `e1f2a3b4c5d6`..`k8b9c0d1e2f3` *(7)* | Auth/OAuth hardening (`F01`, `#202`), durable webhook worker (`F02`, `#219`), cascade deletes (`F03`, `#223`), separate `sync_worker` (`F04`, `#222`), 8-lang Tree-sitter/PageRank/SCIP/cAST/co-change/`HierarchicalLocalizer` (`F05, F06, F10, F11, F18`, `#234, #235, #237`), Hybrid RAG/Agentic chat/budgets (`F07–F09`, `#220, #225`), Semgrep/OSV/Gitleaks (`F12`, `#226`), exec-verified test gen & AI PR review (`F13, F14`, `#221`), history export & source consolidation (`F15, F16`, `#230, #231`), approval gates & MCP elicitation (`F19`, `#229`), sandbox/runner/tool/execution hardening (`F20–F22`, `#224, #227, #228`), restricted test runner (`F23`, `#250`), `BoundedRepairLoop` (`F24`, `#236`), 5D+LLM verifier (`F25`, `#248`), host git push isolation (`F26`, `#233`), SSE Redis Streams/VCR/shell (`F27, F33, F34`, `#249`), Mini SWE-bench & evaluation gates (`F29`, `#241`), RBAC (`F30`, `#247`), repo aggregates & pgvector Project Memory (`F32, F36`, `#232, #238`), CI/Docker (`F35`, `#239, #240`), batch indexing & perf (`F38–F40`, `#246, #251–#253`). **Contributors:** Meet, Dharmraj, Yug, Parth, Om, Prit, Dev. |
| **Sprint 06** | **Audit Remediation, Perf, Groq/Jina Migration, Phases 3–5 & Persistence** | PR `#254` – `#301` + `d4caf4d` *(excl. unmerged `#267, #296, #297, #298`; `#302` open)* | `l9c0d1e2f3a4`..`p4d5e6f7a8b9` *(5)* | Phases 1–5 audit remediation & live Prompt-to-PR audit (`#254–#257, #268, #288`), O(1) resolution/event-driven SSE/LRU cache/composite DB indexes (`F41, F43–F45`, `#259, #262, #264, #266`), full-stack module 5–10 remediations, suite consolidation, simulated MCP removal, Azure/PyTorch-CPU fixes & Groq/Jina-only provider migration (`#269–#275, #278–#282, #284–#287, #294, #299–#301` — committed by Parth), light/dark design system, persistent `ChatConversation` + SSE chat streaming & Phases 3–5 AST editing/`TestTargetingEngine`/`revert-file`/`ToolApprovalModal`/`pg_advisory_lock` (`#289–#291, #295`), `SourceResolver`, `IndexReadiness` & fail-closed citation span grounding (`#292, #293`), and auth refresh-token rotation fix (`d4caf4d`). **Contributors:** Parth, Meet, Yug, Dharmraj, Dev. |
| **Sprint 07** | **Production Task Planner VM & Sandbox Hardening** *(Partially Implemented at SE Baseline; Merged via `PR #303` on `main`)* | `b15c7ca` + `bba4119` via PR `#303` (`05eb5bb`) | *None (`0`; relies on `p4d5e6f7a8b9`)* | Atomic `BLMOVE`/`LMOVE` durable Redis `workflow_worker` with TTL leases, per-task mutex lock, idempotency `SET NX EX`, exponential-backoff retry ZSET, bounded DLQ, and stale recovery; fail-closed production guard blocking API daemon-thread fallback (`REDIS_WORKER`); runner server-side `execution_policy` (`offline_exec` vs `dependency_install`); true Docker `runsc` runtime registration verification (`gvisor_verified`); `npm ci --ignore-scripts` + fail-closed Phase A pipeline cut-off; shared `workspace_security.py` secret/symlink exclusion; `plan_replanner.py` `active_chat_model` Groq alignment; `/health/ready` workflow telemetry (`#303` authored in Git by Parth, opened/merged by Meet). *Remaining gaps (`US-F03`): `docker-compose.worker.yml` and `docs/azure_vm_deployment_and_rollback.md` remain unbuilt.* |

---

## 6. Individual Contribution Profiles

*(Each member profile below documents verified architectural ownership, implemented classes/endpoints/files, canonical SE requirement mappings, secondary contributions, sprint-by-sprint trace, and transparent verification notes.)*

### 6.1 Dharmraj Vaghela (Team Leader)

- **Enrollment Number:** `202401236` | **GitHub Handle:** `@Dharmraj06` | **Official Role:** Team Leader  
- **Engagement Span:** `Sprint 01` through `Sprint 06` (`#8, #17, #26, #46, #49, #67, #68, #82, #89, #104, #105, #120, #123, #154, #161, #202, #219, #222, #223, #225, #226, #229, #292, #293`)  
- **Verification Status:** Verified *(cross-PR CodeRabbit remediation commits by Meet Virugama and unmerged `#2, #296, #298` / `origin/perf/*` excluded)*

#### Executive Summary
As Team Leader and primary Frontend Workbench architect, Dharmraj Vaghela established the React 19 / TypeScript / Tailwind v4 single-page application foundation, designed the interactive views across Repository Explorer, Grounded Chat, Developer Intelligence Studios, and Autonomous Task Workflows (`Sprints 01–04`), and subsequently transitioned to cross-cutting backend reliability, security hardening, and fail-closed RAG citation validation across `Sprints 05–06`.

#### Major Technical Contributions

1. **React/TypeScript/Tailwind SPA Foundation, Protected Auth Flow, Explorer & Chat UI (`Sprints 01–02`)**
   - Built the initial frontend application shell (`App.tsx`, `AppLayout.tsx`, `ProtectedRoute.tsx`), GitHub OAuth login and hash-fragment callback handling (`Login.tsx`, `AuthCallback.tsx`), MSW mock handlers for isolated development, SSE real-time client listeners (`realtime/events.ts`), `Dashboard.tsx`, `Repositories.tsx`, `RepositoryDetail.tsx`, and `RepositoryChat.tsx` (`PRs #8, #17, #26, #46, #49, #67, #68`).
   - **SE Traceability:** `FR-001`, `FR-003`, `FR-013`, `FR-037`, `FR-059`, `FR-066`; `NFR-013`, `NFR-023`; `UC-001`, `UC-006`, `UC-015`, `UC-029`; `US-001`, `US-006`, `US-015`.

2. **Developer Intelligence Frontend Workbench & Autonomous Task Panels (`Sprints 03–04`)**
   - Implemented interactive frontend components, typed API service clients (`services/analysis.ts`, `services/tasks.ts`), and TanStack Query hooks (`useAnalysis.ts`, `useTasks.ts`) across `CodeViewer.tsx`, `FileTree.tsx`, `ExplanationResultView.tsx`, `BugScannerView.tsx`, `TestGenerationView.tsx`, and `CodeReviewView.tsx` (`#82, #89, #104, #105, #120, #123`).
   - Built `TaskDetail.tsx` and workflow governance UI components including `PlanReviewPanel.tsx`, `ExecutionTimeline.tsx`, `VerificationPanel.tsx`, `PublicationPanel.tsx`, and `WorkspacePanel.tsx` (`#154, #161`).
   - **SE Traceability:** `FR-031`..`FR-035`, `FR-044`, `FR-050`, `FR-051`, `FR-066`; `NFR-011`, `NFR-013`; `UC-010`..`UC-013`, `UC-021`, `UC-025`, `UC-026`; `US-010`..`US-013`, `US-021`.

3. **Backend Reliability, Durable Webhooks, Worker Separation, Security Scanners & Approval Gates (`Sprint 05`)**
   - Implemented seven F-series backend hardening deliverables (`F01–F04`, `F09`, `F12`, `F19`): strengthened JWT/OAuth validation and blocklisting (`#202`); built durable `GitHubWebhookEvent` persistence (`webhook_event.py`), migration `e1f2a3b4c5d6`, and `webhook_worker.py` (`#219`); separated standalone `sync_worker.py` (`workers/sync_worker.py`, `#222`); hardened cascading repository deletion (`f3c4d5e6a7b8`, `#223`); calibrated provider-aware `TokenBudget` allocation (`#225`); expanded multi-language security scanning across Semgrep, OSV (`osv_runner.py`), Gitleaks, and taint specs (`multilang_security_scanner.py`, `semgrep_runner.py`, `#226`); and implemented human-in-the-loop tool approvals & MCP elicitations (`tool_approval_gate.py`, `mcp_elicitation_service.py`, migration `h5e6f7a8b9c0`, `#229`).
   - **SE Traceability:** `FR-003`, `FR-004`, `FR-009`..`FR-011`, `FR-013`, `FR-027`, `FR-032`, `FR-056`, `FR-057`, `FR-060`; `NFR-003`, `NFR-005`, `NFR-007`; `UC-002`, `UC-005`, `UC-023`, `UC-031`.

4. **Source Retrieval Optimization & Fail-Closed Citation Span Grounding (`Sprint 06`)**
   - Delivered JS/TS chunking improvements, retrieval latency optimizations, and indexing/retrieval telemetry instrumentation (`PR #292`).
   - Enforced normalized file-path checking and interval-overlap chunk span validation inside `GroundingValidator` (`backend/ai/schemas/grounding.py`) and tool-read evidence accumulation in `agent/orchestrator.py` backed by `test_grounding_regression.py` (`PR #293`).
   - **SE Traceability:** `FR-025`, `FR-026`, `FR-030`, `FR-039`; `NFR-002`, `NFR-022`; `UC-009`, `UC-015`, `UC-016`.

#### Secondary Contributions & Sprint Trace
- Authored `F01` authentication architecture audit notes, durable webhook operational runbooks, and team leadership coordination across frontend/backend handoffs.
- **Sprint Trace:** `Sprint 01` (`#8, #17, #26`) -> `Sprint 02` (`#46, #49, #67, #68`) -> `Sprint 03` (`#82, #89, #104, #105, #120, #123`) -> `Sprint 04` (`#154, #161`) -> `Sprint 05` (`#202, #219, #222, #223, #225, #226, #229`) -> `Sprint 06` (`#292, #293`) -> `Sprint 07` *(No Sprint 07 commits)*.
- **Attribution Notes:** PRs `#89, #105, #148, #154, #202, #219, #222, #223, #225, #226` contain follow-up review remediation commits by Meet Virugama, and `#123` includes an automated docs commit by `coderabbitai[bot]`. Unmerged closed PRs (`#2`, `#296`, `#298`) and unmerged branches (`origin/perf/perf-01-self-host-fonts-cache`, `origin/perf/perf-06-web-vitals`) are excluded. Enrollment number `202401236` is sourced from the official roster (not listed in public GitHub profile).

---

### 6.2 Meet Virugama

- **Enrollment Number:** `202401243` | **GitHub Handle:** `@Meetvirugama` | **Official Role:** Core AI, RAG & Platform Architect  
- **Engagement Span:** `Sprint 01` through `Sprint 07` (`#1, #4, #9, #20, #28, #42, #50, #57, #71–#75, #85, #92, #93, #95, #126, #140, #141, #147, #158, #175, #178–#180, #220, #221, #224, #227, #228, #241, #251–#257, #268, #288`, plus maintainer PR integration `#269–#275, #278–#282, #284–#287, #299–#301, #303`)  
- **Verification Status:** Verified *(maintainer cross-PR role and historical teammate-labeled PRs `#10`, `#131` transparently distinguished)*

#### Executive Summary
Meet Virugama designed the platform's core AI/RAG inference architecture, shared Developer Intelligence context subsystem, autonomous agent execution loop, and Mini SWE-bench evaluation framework, while also authoring the master `documentation/` suite (`5d0b3ff`), resolving cross-module audit phases (`#254–#257, #268, #288`), and serving as repository integration maintainer across Sprint 05–07 releases.

#### Major Technical Contributions

1. **LLM Gateway, Hybrid Retrieval & Grounded Agentic RAG Pipeline (`Sprints 01, 02, 05`)**
   - Designed `backend/ai/` abstractions including `LLMGateway` (`ai/llm/client.py`, `provider.py`, `schemas.py`), structured JSON repair, embedding interfaces, hybrid vector + lexical RRF fusion (`fusion.py`), `CrossEncoderReranker` (`reranker.py`), two-level query cache (`cache.py`), bounded read-only `AgentOrchestrator` (`ai/agent/orchestrator.py`), prompt templates (`ai/prompts/`), and OpenTelemetry/Langfuse tracing integration (`F07`, `F08`, `F28`, `F31`, `F37`; PRs `#1, #4, #9, #20, #28, #42, #50, #57, #71, #74, #95, #140, #220, #241`).
   - **SE Traceability:** `FR-025`..`FR-030`, `FR-037`..`FR-039`, `FR-063`; `NFR-002`, `NFR-009`, `NFR-019`, `NFR-022`; `UC-009`, `UC-015`, `UC-016`.

2. **Shared `IntelligenceContext` Facade (`Sprints 03, 05`)**
   - Implemented the unified context-building layer (`IntelligenceContextService`, `ContextBuilder`, `ExplanationContextBuilder`, `BugContextBuilder`, `TestContextBuilder`, `ReviewContextBuilder`) enforcing token budgets, AST caller/callee expansion, blast-radius slices, and revision-safe context assembly across all four studios (`#73, #85, #92, #93, #180`).
   - **SE Traceability:** `FR-024`, `FR-031`..`FR-034`; `NFR-002`; `UC-010`..`UC-013`.

3. **Autonomous Execution Loop, Code Synthesis, Sandbox & Tool Bridges (`Sprints 04, 05, 06`)**
   - Built `AgentExecutionLoop` (`agent_execution_loop.py`), plan-bound `EditSynthesizer` (`edit_synthesizer.py`), `AutonomousTaskWorkflow` scaffolding (`autonomous_task_workflow.py`, `workflow_models.py`), `UnifiedToolRegistry` (`backend/agent/tools/registry.py`) with `BuiltinWorkspaceAdapter` & `MCPToolAdapter`, `AgentDispatcher` (`agent/specialized/dispatcher.py`), provenance/taint tracking (`provenance.py`, `taint_policy.py`), isolated HTTP `backend/runner/main.py`, and `ContainerBackend` hardening (`F20`, `F21`, `F22`; `#158, #175, #178, #179, #224, #227, #228, #268`).
   - **SE Traceability:** `FR-045`..`FR-047`, `FR-053`..`FR-057`; `NFR-006`, `NFR-008`, `NFR-019`; `UC-022`, `UC-023`.

4. **Execution-Verified Test Generation, Incremental PR Review & AI Evaluation (`Sprints 05, 06`)**
   - Implemented coverage-guided execution verification for generated tests (`F13`), incremental PR inline review & finding deduplication (`F14`, `incremental_review_service.py`, `review_deduplication_service.py`), the 25-task Mini SWE-bench harness (`ai/evaluation/mini_swebench/runner.py`, `fixture_loader.py`), quality gate workflows (`.github/workflows/nightly-quality-evaluation.yml`, `F29`), and Phases 1–5 audit stabilization (`#221, #241, #254–#257, #268, #288`).
   - **SE Traceability:** `FR-033`..`FR-035`, `FR-064`, `FR-065`; `NFR-024`; `UC-012`, `UC-013`, `UC-032`. *(Note: `nightly-quality-evaluation.yml` failed 19/19 observed CI schedule runs.)*

5. **Studio Shell Integration & Master Architecture Documentation (`Sprints 02–06`)**
   - Integrated frontend-backend live APIs (`#72, #75, #126, #141, #147`), introduced `RepositoryStudioLayout`, `StudioSubNav`, `CommandPalette`, `TargetFilePicker`, and `useStudioFile.ts`, created initial Docker/Azure/Vercel workflows (`Dockerfile`, `startup.sh`, `frontend/vercel.json`), and authored the `24`-file `documentation/` specification (`5d0b3ff`).

#### Secondary Contributions & Sprint Trace
- Contributed integration and CodeRabbit follow-up fixes inside teammate PRs (`#80, #89, #94, #102, #105, #177, #202, #219, #222–#226, #230–#232, #234, #248–#250`), implemented performance PRs `#251–#253` for Dev's issues `F39/F40`, and opened/merged integration PRs `#269–#275, #278–#282, #284–#287, #299–#301, #303` containing Parth Solanki's Git commits.
- **Sprint Trace:** `Sprint 01` (`#1, #4, #9, #10, #12, #20, #24`) -> `Sprint 02` (`#28, #42, #50, #57, #71–#75`) -> `Sprint 03` (`#85, #92, #93, #95, #126, #131, #135, #137`) -> `Sprint 04` (`#140, #141, #147, #158, #175`) -> `Sprint 05` (`#176, #178–#180, #220, #221, #224, #227, #228, #241, #251–#253`) -> `Sprint 06` (`#254–#257, #268, #288` + maintainer merges) -> `Sprint 07` (`#303` maintainer PR merge).
- **Attribution Notes:** Bot PRs `#180, #220, #221, #241, #257` contain commits authored by `meetvirugama`; Git commits in `PR #10` (`DEV Day 1-3`) and `PR #131` (Keval QA fixtures) were authored in Git by `meetvirugama`; PR `#87` closed unmerged. Enrollment number `202401243` comes from the official roster.

---

### 6.3 Om Vaghela

- **Enrollment Number:** `202401238` | **GitHub Handle:** `@OM202401238` | **Official Role:** Database, Persistence & RBAC Architect  
- **Engagement Span:** `Sprint 01` through `Sprint 05` (`#11, #13, #14, #18, #19, #27, #52, #69, #100–#102, #112, #121, #122, #129, #132, #160, #174, #247, #248, #250`)  
- **Verification Status:** Verified *(unmerged ahead branch `origin/bug-detection-resolved` excluded)*

#### Executive Summary
Om Vaghela designed and maintained the PostgreSQL + `pgvector` relational data tier, Alembic migration chain foundations, multi-tenant SQLAlchemy repositories, historical run/finding/task tracking services, and later delivered Sprint 05 platform hardening spanning RBAC enforcement (`F30`), restricted test-runner JUnit/coverage parsing (`F23`), and Gitleaks/LLM-judge secondary verification (`F25`).

#### Major Technical Contributions

1. **PostgreSQL + `pgvector` Core Schema & Tenant-Isolated Repositories (`Sprints 01–02`)**
   - Provisioned Alembic infrastructure (`alembic.ini`, `migrations/env.py`) and initial schema migrations (`24498ac67b3e`, `5f6dc031921b`, `aef3bb17eb34`), implemented core ORM entities (`User`, `GitHubInstallation`, `Repository`, `RepositoryFile`, `CodeSymbol`, `SymbolEdge`, `CodeChunk`, `MemoryEntry`), and enforced per-repository tenant scoping in `chunk_repository.py`, `code_symbol_repository.py`, `symbol_edge_repository.py`, and `memory_repository.py` (`#11, #13, #14, #18, #19, #27, #52`).
   - **SE Traceability:** `FR-001`, `FR-007`, `FR-013`, `FR-017`, `FR-019`, `FR-025`, `FR-041`; `NFR-004`, `NFR-017`, `NFR-021`; `UC-004`, `UC-006`, `UC-008`, `UC-018`.

2. **Analysis Run & Finding Persistence and History Services (`Sprint 03`)**
   - Authored `AnalysisRun` and `AnalysisFinding` ORM models (`analysis_run.py`, `analysis_finding.py`), migration `f1c2d3e4b5a6`, `AnalysisRunRepository`, and dedicated domain history services (`analysis_run_history_service.py`, `explanation_history_service.py`, `bug_scan_history_service.py`, `test_generation_history_service.py`, `review_history_service.py`) (`#100–#102, #112, #121, #122, #129`).
   - **SE Traceability:** `FR-031`..`FR-034`, `FR-036`; `NFR-017`, `NFR-021`; `UC-014`; `US-014`.

3. **Autonomous Workflow Task, Checkpoint & Recovery Schema (`Sprint 04`)**
   - Implemented workflow persistence models (`AgentTask`, plan versions, approvals, execution runs, test runs, repair attempts, checkpoints, verification outcomes, and task PR records in `models/task.py`), migration `b3c4d5e6f7a8`, `TaskRepository`, and `task_history_service.py` supporting pause/resume/recovery audit trails (`#132, #160, #174`).
   - **SE Traceability:** `FR-042`..`FR-052`; `NFR-008`, `NFR-021`; `UC-019`..`UC-027`.

4. **RBAC Enforcement, JUnit/Coverage Test Parser & Secondary Verification (`Sprint 05`)**
   - Implemented role-based access control across `UserRole` (`user.py`), JWT role claim helpers, and route dependency guards (`dependencies.py`), alongside `.github/workflows/security-ci.yml` (`F30` / `#247`).
   - Built `gitleaks_scanner.py` diff scanning + P-28 LLM-as-judge `RequirementVerifier` (`requirement_verifier.py`) inside `IndependentVerifier` (`F25` / `#248`), and container-isolated JUnit XML/coverage parsing (`test_reports.py`, `test_runner.py`, `F23` / `#250`).
   - **SE Traceability:** `FR-005`, `FR-006`, `FR-048`, `FR-050`, `FR-064`; `NFR-005`, `NFR-022`; `UC-003`, `UC-024`, `UC-025`.

#### Secondary Contributions & Sprint Trace
- Authored Sprint 02 database integration verification suites (`#69`) and synchronized DB schema tracking records.
- **Sprint Trace:** `Sprint 01` (`#11, #13, #14, #18, #19, #27`) -> `Sprint 02` (`#52, #69`) -> `Sprint 03` (`#100–#102, #112, #121, #122, #129`) -> `Sprint 04` (`#132, #160, #174`) -> `Sprint 05` (`#247, #248, #250`) -> `Sprint 06–07` *(No merged PRs)*.
- **Attribution Notes:** PRs `#102, #248, #250` include follow-up/review commits by Meet Virugama. Unmerged commits (`1685ce45..97e12453`) on `origin/bug-detection-resolved` are excluded from delivered work.

---

### 6.4 Yug Malaviya

- **Enrollment Number:** `202401256` | **GitHub Handle:** `@Yug9427` | **Official Role:** API Orchestration, Code Intelligence & Full-Stack UX Lead  
- **Engagement Span:** `Sprint 01` through `Sprint 06` (`#3, #16, #25, #33, #38, #76, #91, #96, #106, #119, #135, #143, #159, #165, #177, #234, #235, #237, #249, #289, #290, #291, #295`, plus direct `a0056f11`)  
- **Verification Status:** Verified *(unmerged open `PR #302` and closed `PR #136` excluded)*

#### Executive Summary
Yug Malaviya bootstrapped the FastAPI backend skeleton (`Sprint 01`), built the service-layer API orchestrators for all four Developer Intelligence Studios and autonomous Task Workflows (`Sprints 02–04`), modernized the repository scanning/symbol ranking stack (`Sprint 05`: 8-language Tree-sitter, PageRank, SCIP fallback, cAST, git co-change, `HierarchicalLocalizer`), and delivered Sprint 06's frontend light/dark UX overhaul, persistent SSE chat, ASGI performance optimizations, and Phases 3–5 autonomous execution upgrades (`PR #295`).

#### Major Technical Contributions

1. **FastAPI Skeleton, Repository Sync/Search/Chat APIs & Pure-ASGI Latency Overhaul (`Sprints 01, 02, 06`)**
   - Bootstrapped `backend/app/` (`main.py`, `router.py`, `config.py`, `auth.py`, `errors.py`, `redis.py`, `auth.py` routes, `repositories.py`, `chat.py`, `repository_sync.py`) across `#3, #16, #25, #33, #38`.
   - Eliminated cold-start bottlenecks in `PR #291` via pure-ASGI middleware conversion, Gzip compression (skipping `text/event-stream`), pooled GitHub HTTP transport, ETag conditional caching, async DB thread offloading, per-repo branch switching (`PATCH /branch`), and SSE chat streaming.
   - **SE Traceability:** `FR-001`, `FR-013`, `FR-014`, `FR-025`, `FR-037`, `FR-040`, `FR-059`; `NFR-001`, `NFR-004`, `NFR-011`, `NFR-017`; `UC-006`, `UC-007`, `UC-015`, `UC-017`.

2. **Developer Intelligence Studio Orchestrators & Task Execution APIs (`Sprints 03, 04`)**
   - Built REST schemas (`schemas/analysis.py`), rate-limited routes, and backend service orchestrators (`ExplanationOrchestrator`, `BugDetectionOrchestrator`, `TestGenerationOrchestrator`, `CodeReviewOrchestrator`) in `#76, #91, #96, #106, #119, #135`.
   - Delivered `issues.py`, `tasks.py`, `events.py`, and `TaskExecutionOrchestrator` coordinating end-to-end execution, checkpoints, and rollback controls (`#143, #159, #165`).
   - **SE Traceability:** `FR-031`..`FR-035`, `FR-042`, `FR-045`..`FR-052`; `NFR-011`, `NFR-014`; `UC-010`..`UC-013`, `UC-019`..`UC-027`.

3. **Code Intelligence Modernization: 8-Language Tree-sitter, PageRank, SCIP, cAST & Co-Change (`Sprint 05`)**
   - Modernized `backend/scanner/parser.py` onto `tree-sitter-language-pack` (8 languages) + deterministic structural CST fallback, added symbol importance weighted PageRank (`j7a8b9c0d1e2`), optional sandboxed SCIP indexer (`scip_runner.py`), cAST AST chunking (`indexer/chunker.py`), `GitCoChangeMiner` (`co_change.py`), 1-hop explain impact (`impact.py`), and 3-stage `HierarchicalLocalizer` (`hierarchical_localizer.py`) (`F05, F06, F10, F11, F18`; `#234, #235, #237`).
   - Implemented `RedisStreamEventBroker` (`sse_redis_streams.py`, `F27`) with `Last-Event-ID` replay and VCR MCP server contract tests (`F34`, `#249`).
   - **SE Traceability:** `FR-017`..`FR-024`, `FR-043`, `FR-059`; `NFR-018`; `UC-007`, `UC-020`, `UC-029`.

4. **Phases 3–5 Deep Execution Hardening & Frontend Design System Overhaul (`Sprint 05–06`)**
   - Authored Phases 3–5 commits (`65a2d0f, 507a2ea, 661f288`) merged in `PR #295`: AST/Tree-sitter-validated `CodeEditor`, real workspace symbol search & dry-run validation in `PlatformMCPServer`, always-on secret redaction on `CodeChunk`, `TestTargetingEngine` & `FailureDiagnoser` stack filtering, `PlanReplanner` scope escalation, pre-PR single-file revert (`/workspace/revert-file`), `pg_advisory_lock` (`migration_lock.py`), `ToolApprovalModal`, and initial `workflow_worker.py` (`fdafaa93`).
   - Overhauled frontend visual design system (`index.css`), light/dark theme tokens (`useAppStore`), virtualized `CodeViewer.tsx`, `StudioSubNav.tsx` branch selector, per-repo selected file persistence (`useSelectedFileStore`), and `RepositoryTaskStudio.tsx` (`F33`; `#249, #289, #290, #291, #295`).
   - **SE Traceability:** `FR-029`, `FR-033`, `FR-047`..`FR-052`, `FR-056`..`FR-058`, `FR-066`; `NFR-013`, `NFR-017`, `NFR-022`.

#### Secondary Contributions & Sprint Trace
- Implemented `.pre-commit-config.yaml` / `.secrets.baseline`, `RedisAPIKeyPool` latency tuning, command-runner taint fixes (`#177`), startup worker hardening (`a0056f11`), and selective integration (`3accec2c`) of compatible fixes from closed `PR #297`.
- **Sprint Trace:** `Sprint 01` (`#3, #16, #25`) -> `Sprint 02` (`#33, #38`) -> `Sprint 03` (`#76, #91, #96, #106, #119, #135`) -> `Sprint 04` (`#143, #159, #165`) -> `Sprint 05` (`#177, #234, #235, #237, #249`) -> `Sprint 06` (`#289, #290, #291, #295`, `a0056f11`) -> `Sprint 07` *(No Sprint 07 commits on `main`)*.
- **Attribution Notes:** Open `PR #302` (`origin/yug`, 7 unmerged commits) and closed `PR #136` are excluded. Authored `c2aa0862` in `#135` (opened by Meet); Meet contributed follow-up commits in `#177, #234, #249`. Enrollment `202401256` from official roster.

---

### 6.5 Parth Solanki

- **Enrollment Number:** `202401263` | **GitHub Handle:** `@parths1409` | **Official Role:** GitHub Integration, Groq/Jina Migration, Task Planner VM & DevOps Architect  
- **Engagement Span:** `Sprint 02` through `Sprint 07` (`#30, #79, #88, #94, #127, #139, #142, #149, #173, #230–#232, #238–#240`, plus Git commits in `#269–#275, #278–#282, #284–#287, #294, #299–#301, #303` and direct Azure deploy commits `147cb5cb..bb6d5a54`)  
- **Verification Status:** Verified *(cross-opener PR creation by `@Meetvirugama` and `ai-dev-platform-local[bot]` strictly resolved to Parth's Git commit authorship; closed `#267` excluded)*

#### Executive Summary
Parth Solanki engineered the GitHub App integration, RS256 installation token management, revision-safe source browsing, and Draft PR publication pipeline (`Sprints 02–04`), modularized persistence aggregates and pgvector Project Memory (`Sprint 05`), executed the production Groq LLM + Jina Embeddings migration and indexing/sync reliability overhaul (`Sprint 06`), resolved Azure/Supabase CI/CD deployment bottlenecks, and built the `Sprint 07` durable Redis `workflow_worker` + gVisor sandbox hardening suite (`PR #303`).

#### Major Technical Contributions

1. **GitHub App Integration, Token Caching, Source Browsing & Draft PR Pipeline (`Sprints 02–04, 06`)**
   - Implemented `GitHubAppClient` (`integrations/github/client.py`), JWT/installation token caching (`token_manager.py`), `GitHubService`, `GitHubSourceService` (`#79, #88, #94, #127`, `F16` / `#231`), `GitBranchService` (`services/git_branch.py`), `PullRequest` model/repository, and automated Draft PR routes (`integrations/github/routes.py`, `#139, #142, #149, #173`).
   - Added single-flight ~55m token caching and LRU TTL eviction coordination in Sprint 06 indexing hardening (`#294, #301`).
   - **SE Traceability:** `FR-007`, `FR-008`, `FR-012`, `FR-051`; `NFR-011`, `NFR-022`; `UC-004`, `UC-006`, `UC-026`; `US-004`, `US-006`, `US-026`.

2. **Groq LLM & Jina AI Embeddings Provider Standardization (`Sprint 06`)**
   - Executed complete removal of Gemini LLM and local/Gemini embedding providers across `backend/ai/`, Docker Compose profiles, health checks, config startup validation, and reindexing scripts (`reset_and_reindex_jina.py`), standardizing exclusively on `GroqProvider` (`openai/gpt-oss-120b`) and `JinaEmbeddingProvider` (`jina-embeddings-v2-base-code`, 768-d) (`#299, #300`).
   - **SE Traceability:** `FR-025`, `FR-028`, `FR-030`, `FR-062`; `NFR-009`, `NFR-019`; `UC-009`, `UC-030`.

3. **Production Task Planner VM, Durable Redis `workflow_worker` & Sandbox Hardening (`Sprints 06–07`)**
   - Hardened Prompt-to-PR plan persistence, saved-plan loading, simulated external MCP CRUD removal (`#285`, `mcp_registry.py`), and coverage/revision enforcement (`#281, #284, #286, #287`).
   - Authored `Sprint 07` (`b15c7ca`, `bba4119`, merged via `PR #303` to `main`): implemented `backend/app/workers/workflow_worker.py` (`BLMOVE`/`LMOVE` processing queue, TTL lease heartbeats, per-task lock, idempotency `SET NX EX`, exponential backoff retry ZSET, bounded DLQ, crash recovery), blocked prod API thread fallback (`REDIS_WORKER`), enforced runner server-side `execution_policy` (`offline_exec` vs `dependency_install`), verified real Docker `runsc` registration (`container_backend.py`), enforced `npm ci --ignore-scripts` and Phase A fail-closed cutoff (`two_phase_pipeline.py`), created shared `workspace_security.py`, fixed `plan_replanner.py` Groq `active_chat_model`, exposed `workflow_*`/`gvisor_verified` on `/health/ready`, and documented the architecture in `Docs/production_task_planner_vm_implementation.md` & `TASK_PLANNER_ARCHITECTURE.md`.
   - **SE Traceability:** `FR-043`, `FR-045`, `FR-048`, `FR-053`, `FR-054`, `FR-058`, `FR-062`; `NFR-003`, `NFR-006`..`NFR-008`, `NFR-010`, `NFR-015`.

4. **Indexing Reliability (`SYNC-001`–`SYNC-019`), `pgvector` Project Memory & Aggregate Repositories (`Sprints 05–06`)**
   - Decomposed monolithic repositories into domain mixin aggregates (`TaskRepository`, `AnalysisRunRepository`, `F32` / `#238`), implemented Langfuse/JSONL analysis exports (`F15` / `#230`), enabled `pgvector` semantic Project Memory retrieval (`i6f7a8b9c0d1`, `memory_service.py`, `F36` / `#232`), and hardened background sync reliability (`sync_worker.py`, `incremental.py`, `_source_resolution.py`, `p4d5e6f7a8b9` denormalized counts, `Docs/INDEXING_RELIABILITY_IMPLEMENTATION.md`, `#269, #275, #294, #301`).
   - **SE Traceability:** `FR-014`..`FR-017`, `FR-036`, `FR-041`, `FR-060`; `NFR-004`, `NFR-007`, `NFR-009`, `NFR-017`.

5. **CI/CD Quality Gates, Docker CPU PyTorch Packaging & Azure/Vercel Deployment (`Sprints 05–06`)**
   - Built PostgreSQL 16 + `pgvector` service CI (`postgres-persistence-ci.yml`), Ruff/Bandit/Gitleaks/`pip-audit`/`security_gate` workflows, digest-pinned Docker CPU wheel builds preventing Azure disk exhaustion, OIDC Azure App Service deployment & Supabase SSL/alembic migration tuning (`#239, #240, #271, #272`, direct deploy fixes `147cb5cb..bb6d5a54`).
   - **SE Traceability:** `FR-062`, `FR-064`; `NFR-012`, `NFR-015`, `NFR-016`, `NFR-024`.

#### Secondary Contributions & Sprint Trace
- Delivered full-stack audit fixes across SSE chat streaming, explanation depth levels, markdown exports, bug/test/review calibration, and PostgreSQL grouping queries (`#270, #273, #274, #278–#280`); consolidated fragmented backend test suites by feature domain (`#282`); and authored `d4caf4d9` resolving refresh-token rotation across browser reload.
- **Sprint Trace:** `Sprint 01` *(No PRs)* -> `Sprint 02` (`#30`) -> `Sprint 03` (`#79, #88, #94, #127`) -> `Sprint 04` (`#139, #142, #149, #173`) -> `Sprint 05` (`#230–#232, #238–#240`) -> `Sprint 06` (`#269–#275, #278–#282, #284–#287, #294, #299–#301`, `d4caf4d9`) -> `Sprint 07` (`#303` / `b15c7ca`, `bba4119`).
- **Attribution Notes:** `@Meetvirugama` opened 20 PRs (`#269–#275, #278–#282, #284–#287, #299–#301, #303`) and `ai-dev-platform-local[bot]` opened `#294` containing Parth's verified Git commits; shared PRs `#94, #230–#232` include integration commits by Meet. Closed unmerged `#267` is excluded.

---

### 6.6 Dev Fultariya

- **Enrollment Number:** `202401254` | **GitHub Handle:** `@DevFultariya` | **Official Role:** AI Engines, Verification Schemas & Backend Performance Lead  
- **Engagement Span:** `Sprint 01` through `Sprint 06` (`#21, #36, #47, #51, #124, #125, #128, #130, #133, #134, #138, #148, #153, #162, #164, #246, #259, #262, #264, #266, #276, #277`)  
- **Verification Status:** Verified *(Issue `#260`/`F-42` unimplemented, historical `PR #10` committed by Meet, and unmerged `#297` excluded)*

#### Executive Summary
Dev Fultariya engineered the citation `GroundingValidator`, AI error-handling & JSON repair resilience, and initial RAG benchmark (`Sprints 01–02`); built the typed AI service protocols and all four dedicated Developer Intelligence AI engines (`Sprint 03`); designed the core Task/DAG/Verification/Repair Pydantic schemas, traceback analyzer, 12-check `IndependentVerifier`, and `AIQualityEvaluator` (`Sprint 04`); and led the Sprint 05–06 backend database, caching, and event-driven SSE performance track (`F38, F41, F43–F45`).

#### Major Technical Contributions

1. **Citation `GroundingValidator`, Graceful AI Degradation & Initial RAG Benchmark (`Sprints 01–02`)**
   - Connected `GroundingValidator` (`backend/ai/schemas/grounding.py`) to PostgreSQL repository/symbol verification to block fabricated file citations; authored the 10-question RAG benchmark (`scripts/benchmark_rag.py`) and Python fixture seeding (`scripts/seed_database.py`); implemented graceful JSON-repair fallback in `RAGPipeline` (`ai/pipeline.py`, `test_ai_errors.py`); and wired `IncrementalIndexer` end-to-end (`#21, #36, #47, #51`).
   - **SE Traceability:** `FR-025`, `FR-037`, `FR-039`, `FR-065`; `NFR-014`, `NFR-022`, `NFR-023`; `UC-015`.

2. **AI Engine Protocols & Four Specialized Studio AI Engines (`Sprint 03`)**
   - Authored runtime `Protocol` contracts (`backend/ai/interfaces.py`), hardened Markdown fence stripping in `OutputValidator` (`ai/schemas/validator.py`), and implemented the four core AI analysis engines + system prompt templates: `CodeExplanationService` (`explanation_service.py`), `BugDetectionEngine` (`bug_detection_engine.py`), `TestGenerationService` (`test_generation_service.py`), and `AICodeReviewEngine` (`code_review_engine.py`) (`#124, #125, #128, #130, #133, #134`).
   - **SE Traceability:** `FR-031`..`FR-035`; `NFR-011`, `NFR-019`; `UC-010`..`UC-013`; `US-010`..`US-013`.

3. **Autonomous Task Governance Schemas, Traceback Repair & 12-Check `IndependentVerifier` (`Sprint 04`)**
   - Designed Pydantic v2 governance contracts (`TaskStatus` multi-state machine, `TaskIntakePayload`, `StructuredPlan` DAG acyclicity & topological sort, `RepairLoopState`, `VerificationResult`, `AIQualityReport` in `schemas/{task,plan,verification,repair,ai_quality}.py`), `FailureTracebackAnalyzer` & `RepairPatchValidator` (`repair_service.py`), the 12-check `IndependentVerifier` + Markdown PR summary generator (`independent_verifier.py`), and false-positive calibrating `AIQualityEvaluator` (`ai_quality_evaluator.py`) (`#138, #148, #153, #162, #164`).
   - **SE Traceability:** `FR-042`, `FR-043`, `FR-049`, `FR-050`, `FR-065`; `NFR-011`, `NFR-022`; `UC-019`, `UC-020`, `UC-024`, `UC-025`, `UC-032`.

4. **Backend Database, O(1) Lookup, LRU Cache & Event-Driven SSE Performance (`Sprints 05–06`)**
   - Delivered five verified backend scalability optimizations (`F38, F41, F43, F44, F45`): batched multi-row `create_batch` chunk/symbol/vector inserts (`#246`); O(1) indexed target resolution replacing full ORM table scans in Bug/Explain orchestrators (`#259`); async queue-driven SSE emission replacing 500ms polling (`events.py`, `#262`); thread-safe true LRU + proactive TTL pruning in GitHub source cache (`integrations/github/cache.py`, `#264`); and composite PostgreSQL indexes (`m1a2b3c4d5e6`, `#266`).
   - **SE Traceability:** `FR-012`, `FR-017`, `FR-031`, `FR-032`, `FR-059`; `NFR-001`, `NFR-004`; `UC-006`, `UC-007`, `UC-029`.

#### Secondary Contributions & Sprint Trace
- Authored GitHub Issues `#242–#245, #258, #260, #261, #263, #265` specifying backend performance optimizations (`F38–F45`); submitted temporary model alias updates (`#276, #277`), later superseded cleanly during Sprint 06's Groq/Jina migration (`#299`).
- **Sprint Trace:** `Sprint 01` (`#21`) -> `Sprint 02` (`#36, #47, #51`) -> `Sprint 03` (`#124, #125, #128, #130, #133, #134`) -> `Sprint 04` (`#138, #148, #153, #162, #164`) -> `Sprint 05` (`#246`) -> `Sprint 06` (`#259, #262, #264, #266, #276, #277`) -> `Sprint 07` *(No Sprint 07 commits)*.
- **Attribution Notes:** Git commits in `PR #10` (`DEV Day 1-3` schemas) and `PRs #251–#253` (implementing Dev's Issues `#243–#245`) were authored by `meetvirugama`. Issue `#260` (`F-42` singleton grammar LRU cache) closed without implementation on `main`. Closed unmerged `PR #297` (`11` commits) did not land directly (only subset `3accec2c` cherry-picked by Yug in `#295`). Enrollment `202401254` from official roster.

---

### 6.7 Divya Patel

- **Enrollment Number:** `202401446` | **GitHub Handle:** `@DivuPatel03` | **Official Role:** Code Chunking, Static Analysis & Tool Policy Lead  
- **Engagement Span:** `Sprint 01` through `Sprint 04` (`#5, #31, #32, #34, #35, #39–#41, #81, #97–#99, #151, #156, #163`)  
- **Verification Status:** Verified *(cross-commit interface PR `#80` by Meet Virugama transparently noted)*

#### Executive Summary
Divya Patel built the `backend/indexer/` symbol-aware code chunking and SHA-256 deduplication foundation (`Sprints 01–02`), delivered the Sprint 03 static code review and static bug scanning engines with regression suites (`#81, #97–#99`), and implemented strict parameter validation, command allowlisting, and policy enforcement in `ToolRouter` (`Sprint 04`).

#### Major Technical Contributions

1. **Symbol-Aware Code Chunker, Chunk Data Models & Incremental Indexing Foundation (`Sprints 01–02`)**
   - Built `backend/indexer/` data structures (`Chunk`, `ChunkStatus` in `indexer/models.py`), `SymbolChunker` (`indexer/chunker.py`) splitting oversized symbols along AST boundaries and computing SHA-256 content hashes for deduplication, embedding queue alignment, and initial `IncrementalIndexer` scaffolding (`indexer/incremental.py`, `#5, #31, #32, #34, #35, #39–#41`).
   - **SE Traceability:** `FR-015`, `FR-017`, `FR-018`; `NFR-004`, `NFR-018`; `UC-007`; `US-007`.

2. **Static Review Adapter, Static Bug Scanner & Blast Radius Foundation (`Sprint 03`)**
   - Implemented `StaticReviewer` (`backend/review/static_reviewer.py`), `StaticBugScanner` (`backend/scanner/static_bug_scanner.py`), blast-radius integration, and normalized finding aggregation with unit coverage (`test_static_reviewer.py`, `test_static_bug_scanner.py`, `#81, #97–#99`).
   - **SE Traceability:** `FR-023`, `FR-024`, `FR-032`, `FR-034`; `NFR-019`; `UC-011`, `UC-013`.

3. **Policy-Enforced `ToolRouter`, Schema Validation & Command Allowlisting (`Sprint 04`)**
   - Built strict argument validation, risk-tier policy checks, and shell command allowlisting inside `backend/agent/tools/router.py` verified by `backend/tests/test_tool_router.py` (`#151, #156, #163`).
   - **SE Traceability:** `FR-055`, `FR-056`; `NFR-006`, `NFR-020`; `UC-023`; `US-023`.

#### Secondary Contributions & Sprint Trace
- Delivered focused unit test suites for static bug discovery, static review merging, and tool router policy rejection rules.
- **Sprint Trace:** `Sprint 01` (`#5`) -> `Sprint 02` (`#31, #32, #34, #35, #39–#41`) -> `Sprint 03` (`#81, #97–#99`) -> `Sprint 04` (`#151, #156, #163`) -> `Sprint 05–07` *(No PRs)*.
- **Attribution Notes:** `PR #80` (initial tool router interface) was opened by `@DivuPatel03` with its single Git commit authored by `meetvirugama`; PRs `#81, #151, #156` contain follow-up/merge commits by Meet Virugama.

---

### 6.8 Sukun Hiren Dalal

- **Enrollment Number:** `202401217` | **GitHub Handle:** `@202401217-sketch` | **Official Role:** Application Security & Adversarial Guardrails Lead  
- **Engagement Span:** `Sprint 01` through `Sprint 04` (`#22, #43, #44, #53–#56, #58–#66, #107–#111, #114–#118, #166, #168–#172`, plus direct security upload commits `deb883d7, ba5a17ec`)  
- **Verification Status:** Verified *(secondary Gmail commit mapping, `Co-authored-by` disclosure, and superseded `PR #167` excluded)*

#### Executive Summary
Sukun Hiren Dalal architected the platform's defense-in-depth application security controls across `Sprints 01–04`, spanning HTTP security headers, API rate limiting, path-traversal sanitization, repository-isolation checks, automated CI secret/vulnerability gates (`security_gate.py`), prompt-injection trust boundaries, secret redaction, repair/git-push injection guards, and multi-suite adversarial security regressions.

#### Major Technical Contributions

1. **API Input Sanitization, Rate Limiting, Security Headers & Secret-Scanning CI Gate (`Sprints 01–02`)**
   - Built `input_security.py` path-traversal/input sanitization, `rate_limit.py` Redis + fallback rate limiter, `security_headers.py` CSP/HSTS/X-Frame headers, `backend/scripts/security_gate.py` automated CI secret & static vulnerability gate, `PromptBuilder` initial boundary controls, binary/sensitive path filtering in `walker.py`, and tenant isolation verification (`test_repository_isolation.py`, `test_security_day5.py`, `test_security_day6.py`, `#22, #43, #44, #53–#56, #58–#66`).
   - **SE Traceability:** `FR-005`, `FR-015`, `FR-064`; `NFR-005`, `NFR-006`, `NFR-024`; `UC-006`.

2. **Prompt-Injection Defenses, Secret Redaction & AI Studio Security Enforcement (`Sprint 03`)**
   - Implemented `secret_redaction.py` token/credential masking across API outputs, logs, and indexed chunks; authored adversarial indirect prompt-injection fixtures (`backend/tests/fixtures/security/prompt_injection/`); and hardened trust-boundary enforcement across all four analysis orchestrators (`explanation_`, `bug_detection_`, `test_generation_`, `code_review_orchestrator.py`) verified by `test_security_{explain,bugs,testgen,review}.py` (`#107–#111, #114–#118`).
   - **SE Traceability:** `FR-031`..`FR-034`, `FR-039`, `FR-064`; `NFR-006`, `NFR-022`; `UC-010`..`UC-013`, `UC-015`.

3. **Tool API Policy, Repair Patch Guards, Git Push Hardening & Sandbox Security Regression (`Sprint 04`)**
   - Implemented `backend/app/core/tool_api_policy.py`, added forbidden-target and path-escape guards in `repair_service.py`, hardened git push CLI argument construction in `integrations/github/service.py` and `task_execution_orchestrator.py`, and delivered approval/runner/tools/publication security suites (`test_security_w3_{approval,runner,tools,publish}.py`, `#166, #168–#172`, `deb883d7, ba5a17ec`).
   - **SE Traceability:** `FR-049`, `FR-051`, `FR-055`, `FR-064`; `NFR-006`, `NFR-024`; `UC-023`, `UC-024`, `UC-026`.

#### Secondary Contributions & Sprint Trace
- Updated `.env.example` security baseline defaults (`#22, #62`) and authored historical Sprint 01–04 threat-model and security checklist records.
- **Sprint Trace:** `Sprint 01` (`#22`) -> `Sprint 02` (`#43, #44, #53–#56, #58–#66`) -> `Sprint 03` (`#107–#111, #114–#118`) -> `Sprint 04` (`#166, #168–#172`, `deb883d7, ba5a17ec`) -> `Sprint 05–07` *(No PRs)*.
- **Attribution Notes:** Commits `f1ab565f` (`#107`) and `5e1fb8cc` (`#108`) used personal email `sukun.h.dalal@gmail.com` with full name `Sukun Hiren Dalal` inside PRs authored by `@202401217-sketch` (carrying `Co-authored-by` metadata on `5e1fb8cc`). Closed unmerged `PR #167` (superseded by `#168`) is excluded.

---

### 6.9 Prit Zania

- **Enrollment Number:** `202401495` | **GitHub Handle:** `@Prit-Zania` | **Official Role:** AST Scanner, Isolated Workspace Sandbox & Self-Repair Lead  
- **Engagement Span:** `Sprint 01` through `Sprint 05` (`#6, #7, #15, #23, #29, #37, #84, #90, #103, #113, #144–#146, #150, #152, #155, #157, #233, #236`)  
- **Verification Status:** Verified *(collaborative commits by Meet in `#84, #103` and redundant overlapping `#77, #78, #83` noted)*

#### Executive Summary
Prit Zania engineered the `backend/scanner/` static code parsing, dependency graph construction, and AST rule/framework resolution subsystem (`Sprints 01–03`), built the core `backend/sandbox/` git-worktree isolation, path-escape guard, restricted test runner, and host-side git push credential isolation (`Sprints 04–05`), and implemented the Sprint 05 LLM-driven `BoundedRepairLoop` (`F24`) with anti-reward-hacking protections.

#### Major Technical Contributions

1. **Repository Scanner, AST Extraction, Dependency Graph & Framework Detection (`Sprints 01–03`)**
   - Built `FileWalker` (`walker.py`), `LanguageDetector` (`detector.py`), initial Tree-sitter `Parser` (`parser.py`), `DependencyGraphBuilder` (`graph.py`), `TestMapper` (`test_mapper.py`), `SymbolExtractor` + `ast_rules.py`, `FrameworkDetector` (`framework_detector.py`), `ImportTracker` (`import_tracker.py`), and diff-to-symbol `SourceMapper` (`source_location.py`, `source_mapper.py`) with reliability suites (`test_walker.py`, `test_parser_reliability.py`, `test_source_mapper.py`, `#6, #7, #15, #23, #29, #37, #84, #90, #103, #113`).
   - **SE Traceability:** `FR-015`, `FR-019`..`FR-023`, `FR-033`; `NFR-018`, `NFR-020`; `UC-007`, `UC-011`, `UC-012`.

2. **Isolated Task Workspace, Sandboxed Runners & Host Git Push Credential Isolation (`Sprints 04–05`)**
   - Implemented `backend/sandbox/` core components: `WorkspaceManager` (`workspace_manager.py`), symlink/escape `path_guard.py`, `resource_monitor.py`, allowlisted `CommandRunner` (`command_runner.py`), `WorkspaceTestRunner` (`test_runner.py`), `WorkspaceToolPolicyBridge` (`tool_policy_bridge.py`), `DiffVerifier` (`diff_verifier.py`), `task_test_planner.py`, and host-side GitHub-scoped HTTP header credential isolation (`F26` / `#233`, `test_host_git_push_credential_isolation.py`) (`#144–#146, #150, #152, #155, #157, #233`).
   - **SE Traceability:** `FR-046`, `FR-048`, `FR-051`, `FR-053`, `FR-055`; `NFR-006`, `NFR-019`; `UC-022`, `UC-024`, `UC-026`.

3. **LLM-Driven `BoundedRepairLoop` & Anti-Reward-Hacking Enforcement (`Sprint 05`)**
   - Delivered `BoundedRepairLoop` (`bounded_repair_loop.py`), `LLMRepairSynthesizer` (`llm_repair_synthesizer.py`), `repair_code_system.txt`, repair schemas, and anti-reward-hacking guards preventing assertion weakening or test deletion (`repair_service.py`, `test_bounded_repair_loop_f24.py`, `F24` / `#236`).
   - **SE Traceability:** `FR-049`; `NFR-008`; `UC-024`; `US-024`.

#### Secondary Contributions & Sprint Trace
- Authored multi-language AST test fixtures (`defect_sample.js`, `ambiguous_sample.py`) and maintained Sprint 03/04 task verification tracking.
- **Sprint Trace:** `Sprint 01` (`#6, #7, #15, #23`) -> `Sprint 02` (`#29, #37`) -> `Sprint 03` (`#84, #90, #103, #113`) -> `Sprint 04` (`#144–#146, #150, #152, #155, #157`) -> `Sprint 05` (`#233, #236`) -> `Sprint 06–07` *(No PRs)*.
- **Attribution Notes:** PRs `#84, #103` include collaborative fix commits by Meet Virugama; early Sprint 03 PRs `#77, #78, #83` overlapped cleanly with `#84`.

---

### 6.10 Keval Shah

- **Enrollment Number:** `202401470` | **GitHub Handle:** `@Keval-Shah15` | **Official Role:** Test Infrastructure, Multi-Language Fixtures & Integration QA  
- **Engagement Span:** `Sprint 02` verified (`#45, #48, #70`); `Sprint 03` QA artifacts (`#131`) *Partially Verified*  
- **Verification Status:** Verified (`Sprint 02` infrastructure & fixtures) / Partially Verified (`Sprint 03` QA deliverables)

#### Executive Summary
Keval Shah established the initial backend `pytest` test configuration, shared fixtures, multi-language sample fixture repositories (Node.js and TypeScript), GitHub API mock test harness, and initial end-to-end Sprint 02 ingestion-to-RAG pipeline verification suites (`PRs #45, #48, #70`). Direct Git authorship of later Sprint 03 QA acceptance artifacts (`PR #131`) could not be independently verified under Keval's Git account and is documented conservatively.

#### Major Technical Contributions

1. **Initial Pytest Infrastructure, Multi-Language Fixtures & Sprint 02 Integration Tests (`Sprint 02`)**
   - Established backend test runner configuration (`pytest.ini`) and shared fixture setup (`backend/tests/conftest.py`), sample fixture repositories (`tests/fixtures/nodejs_sample/index.js`, `tests/fixtures/typescript_sample/index.ts`), GitHub API mock verification (`test_github_mocks.py`), repository scanning engine tests (`test_repository_engine.py`), RAG retrieval checks (`test_rag.py`), and end-to-end GitHub -> DB -> Scanner -> Indexer -> RAG pipeline integration tests (`test_pipeline_integration.py`) (`PRs #45, #48, #70`).
   - **SE Traceability:** `FR-007`, `FR-015`, `FR-025`, `FR-037`; `NFR-023`, `NFR-024`; `UC-004`, `UC-007`, `UC-009`.

#### Secondary Contributions & Sprint Trace
- Resolved Sprint 02 merge compatibility updates across fixture dependencies and `backend/requirements.txt` (`0dbcfc4f`).
- **Sprint Trace:** `Sprint 01` *(No merged PRs)* -> `Sprint 02` (`#45, #48, #70`) -> `Sprint 03` (`#131` *Partially Verified — Git commits authored by Meet Virugama naming Keval as QA Lead*) -> `Sprint 04–07` *(No PRs)*.
- **Attribution Notes & Conservative Verification Disclosure:** `PR #131` (`feature/W2-day1-7-keval-qa-acceptance`, contributing `backend/tests/fixtures/defect_fixtures/` and historical QA acceptance notes naming Keval as QA Lead) was opened and committed in Git solely by `meetvirugama <meet56963@gmail.com>` rather than Keval's institutional Git identity (`202401470@dau.ac.in`). Consequently, Sprint 03 QA deliverables are classified as **Partially Verified**. Earlier Sprint 02 test suites (`conftest.py` etc.) were refactored cleanly by the team during `PR #282` (`Sprint 06`). Official surname `Keval Shah` and enrollment `202401470` follow the official team roster (Git profile displays `Keval`).

---

## 7. Contribution-to-Module & Requirement Traceability Matrix

| # | Platform Subsystem | Canonical Requirements & Use Cases | Primary Owner(s) & Supporting Contributors | Key Modules / Artifacts | Status (SE Baseline) |
|---:|---|---|---|---|---|
| 1 | **Auth, Sessions & RBAC** | `FR-001`..`FR-006`; `NFR-005`; `UC-001`..`UC-003`; `US-001`..`US-003` | Yug Malaviya (initial auth), Dharmraj Vaghela (`F01`), Om Vaghela (`F30` RBAC), Parth Solanki (`d4caf4d` rotation) | `auth.py`, `security.py`, `dependencies.py`, `user.py`, `Login.tsx`, `AuthCallback.tsx` | **Fully Implemented** *(6/6 FRs)* |
| 2 | **GitHub App & Webhooks** | `FR-007`..`FR-012`; `NFR-007`; `UC-004`..`UC-006`, `UC-031`; `US-004`, `US-005`, `US-031` | Parth Solanki (GitHub App, source, tokens), Dharmraj Vaghela (`F02` durable webhooks) | `integrations/github/*`, `webhook_event.py`, `webhook_worker.py`, `webhook_handlers.py` | **Fully Implemented** *(6/6 FRs)* |
| 3 | **Repository Sync & Indexing** | `FR-013`..`FR-018`; `NFR-004`, `NFR-007`; `UC-006`..`UC-008`; `US-006`..`US-008` | Yug Malaviya (`cAST`, `sync_worker`), Divya Patel (chunker), Prit Zania (walker), Dharmraj Vaghela (cascades/`F04`), Parth Solanki (`SYNC-001..019`), Dev Fultariya (`F38`) | `indexer/chunker.py`, `incremental.py`, `sync_worker.py`, `index_readiness.py`, `repository_sync.py` | **Fully Implemented** *(6/6 FRs)* |
| 4 | **AST, Graph & Code Intelligence** | `FR-019`..`FR-024`; `NFR-018`, `NFR-020`; `UC-007`, `UC-010`, `UC-011` | Prit Zania (`scanner/` core, `ast_rules`, `SourceMapper`), Yug Malaviya (8-lang Tree-sitter, PageRank, SCIP, `co_change`), Meet Virugama (`IntelligenceContext`), Divya Patel (`StaticBugScanner`) | `scanner/{parser,graph,extractor,scip_runner}.py`, `ai/context/*`, `ai/intelligence/*` | **Fully Implemented** *(6/6 FRs)* |
| 5 | **Retrieval, RAG & Embeddings** | `FR-025`..`FR-030`; `NFR-002`, `NFR-019`, `NFR-022`; `UC-009`; `US-009` | Meet Virugama (hybrid RAG, reranker, L1/L2 cache), Parth Solanki (Jina migration), Dharmraj Vaghela (`F09` budget, `#292`/`#293`), Dev Fultariya (`GroundingValidator`) | `ai/retrieval/{hybrid,vector,lexical,fusion,reranker,reranker_onnx,cache}.py`, `ai/embeddings/jina_provider.py` | **5 Full / 1 Partial** *(`FR-029` ONNX reranker disabled by default — `US-F08`)* |
| 6 | **AI Developer Intelligence Studios** | `FR-031`..`FR-036`; `NFR-011`, `NFR-019`; `UC-010`..`UC-014`; `US-010`..`US-014` | Dev Fultariya (4 AI engines), Yug Malaviya (orchestrators), Om Vaghela (history persistence), Divya Patel (`StaticReviewer`, `StaticBugScanner`), Meet Virugama (exec test/review, `F13`/`F14`), Dharmraj Vaghela (Studio UIs) | `ai/services/{explanation,bug_detection,test_generation,code_review}*`, `services/*_orchestrator.py`, `analysis_run*`, `components/explorer/*` | **5 Full / 1 Partial** *(`FR-032` omits optional CLI `semgrep`/`gitleaks`/`osv-scanner` binaries in prod container)* |
| 7 | **Conversational Chat & Memory** | `FR-037`..`FR-041`; `NFR-022`; `UC-015`..`UC-018`; `US-015`..`US-018` | Meet Virugama (RAG + agentic chat, prompt isolation), Yug Malaviya (persistent SSE chat), Parth Solanki (`pgvector` memory, streaming fixes), Dev Fultariya (`GroundingValidator`), Dharmraj Vaghela (`#293` span grounding) | `ai/pipeline.py`, `ai/agent/orchestrator.py`, `chat_conversation.py`, `memory_service.py`, `SourceResolver` | **Fully Implemented** *(5/5 FRs)* |
| 8 | **Autonomous Task Planner, Repair & PR** | `FR-042`..`FR-054`; `NFR-006`..`NFR-008`, `NFR-021`; `UC-019`..`UC-027`; `US-019`..`US-027` | Meet Virugama (execution loop, synthesizer, runner), Dev Fultariya (schemas, DAG, 12-check verifier, traceback), Prit Zania (worktree, path guard, test runner, `BoundedRepairLoop`, host git push), Parth Solanki (`workflow_worker`, VM runner hardening, Draft PR, `plan_replanner`), Yug Malaviya (`HierarchicalLocalizer`, Phases 3–5, `tasks.py`), Om Vaghela (task schema, LLM-judge verifier, JUnit runner) | `tasks.py`, `task_planner.py`, `plan_replanner.py`, `agent_execution_loop.py`, `workflow_worker.py`, `sandbox/*`, `runner/*`, `independent_verifier.py` | **10 Full / 3 Partial** *(`FR-043`, `FR-053`, `FR-054` — DBOS uninitialized, VM Compose/doc `US-F03`, MicroVM `US-F07`, PR table split `US-F04`)* |
| 9 | **Tool Registry & MCP Integration** | `FR-055`..`FR-058`; `NFR-020`; `UC-023`, `UC-028`; `US-023`, `US-028` | Divya Patel (`ToolRouter` allowlisting), Meet Virugama (`UnifiedToolRegistry`, MCP bridge), Yug Malaviya (Phases 3–5 `PlatformMCPServer`, `ToolApprovalModal`), Dharmraj Vaghela (`F19` approval gates), Parth Solanki (`mcp_registry.py` cleanup) | `backend/agent/tools/{registry,router,code_editor}.py`, `mcp/server.py`, `mcp_registry.py`, `tool_approval_gate.py` | **3 Full / 1 Partial** *(`FR-058` remote MCP CRUD not impl — `US-F01`)* |
| 10 | **Realtime SSE & Background Workers** | `FR-059`..`FR-061`; `NFR-001`, `NFR-003`; `UC-007`, `UC-029`, `UC-031`; `US-007`, `US-029`, `US-031` | Yug Malaviya (`RedisStreamEventBroker` `F27`), Dev Fultariya (async queue SSE `F43`), Dharmraj Vaghela (`webhook_worker`, `sync_worker`), Parth Solanki (`SYNC-001..009`, `workflow_worker`) | `api/v1/events.py`, `sse_redis_streams.py`, `workers/{sync,webhook,workflow}_worker.py` | **Fully Implemented** *(3/3 FRs)* |
| 11 | **Health, Telemetry, Eval, Security & SPA** | `FR-062`..`FR-066`; `NFR-006`, `NFR-010`, `NFR-012`..`NFR-016`, `NFR-023`, `NFR-024`; `UC-030`, `UC-032`; `US-030`, `US-032` | Sukun Hiren Dalal (`security_gate`, headers, redaction, injection suites), Meet Virugama (OTel/Langfuse, Mini SWE-bench, UI layout), Dharmraj Vaghela (SPA shell/UI), Yug Malaviya (Studio UX/tokens), Parth Solanki (CI/CD, health/runner probes), Keval Shah (pytest & Sprint 02 fixtures) | `health.py`, `observability/*`, `ai/evaluation/*`, `security_headers.py`, `secret_redaction.py`, `security_gate.py`, `RepositoryStudioLayout.tsx` | **4 Full / 1 Partial** *(`FR-066` & `NFR-024` lack browser-level Playwright CI — `US-F06`)* |

---

## 8. Cross-Team Collaboration & Architectural Integration

Rather than functioning as isolated code silos, the ten team members coordinated across strictly typed subsystem boundaries:

1. **Scanner -> Indexer -> Database -> Hybrid Retrieval Chain:**
   Prit Zania's `FileWalker`, `Parser`, `SymbolExtractor`, and `DependencyGraphBuilder` (`backend/scanner/`) fed directly into Divya Patel's `SymbolChunker` and `IncrementalIndexer` (`backend/indexer/`) and Yug Malaviya's Sprint 05 8-language/PageRank/cAST upgrades. Persisted symbols, edges, and vectors lived inside Om Vaghela's PostgreSQL/`pgvector` schemas, which Meet Virugama's `HybridRetriever`, `ContextBuilder`, and `RAGPipeline` consumed and Dev Fultariya + Dharmraj Vaghela guarded via `GroundingValidator`.
2. **Protocol-Decoupled Studio Engines (`backend/ai/interfaces.py`):**
   Dev Fultariya authored the runtime `Protocol` contracts connecting Meet Virugama's `IntelligenceContext`, Dev's four AI engines, Divya Patel's `StaticReviewer` / `StaticBugScanner`, Yug Malaviya's FastAPI orchestrators, Om Vaghela's `AnalysisRunRepository`, and Dharmraj Vaghela + Yug Malaviya's React Studio views—allowing independent testing and iterative upgrades without breaking cross-module signatures.
3. **Human-Governed Task Execution Seam (`TaskPlanner` -> `Sandbox` -> `IndependentVerifier` -> `GitBranchService`):**
   Task planning (`Yug`, `Meet`, `Parth`) handed versioned `StructuredPlan` contracts (`Dev`) into immutable SHA-bound approval persistence (`Om`, `Dharmraj`) before Prit Zania's `WorkspaceManager`, `path_guard`, and `WorkspaceTestRunner`, Divya Patel's `ToolRouter`, Sukun Hiren Dalal's `tool_api_policy.py` and git-push guards, and Meet Virugama's `AgentExecutionLoop` executed edits—followed by Dev/Om's 12-check `IndependentVerifier` and Parth Solanki's host-isolated `GitBranchService` Draft PR workflow.
4. **Cross-Member Production Stabilization (`Sprints 05–07`):**
   Sprint 05 F-series hardening and Sprint 06–07 production readiness (`SourceResolver`, `Groq/Jina` standardization, Phases 1–5 audit closure, persistent SSE chat, indexing reliability, Azure App Service/CI repairs, and `workflow_worker` + gVisor runner hardening) required tightly synchronized cross-author handoffs primarily led in code and integration by Meet Virugama, Parth Solanki, Yug Malaviya, Dharmraj Vaghela, Om Vaghela, Prit Zania, and Dev Fultariya.

---

## 9. Testing, Verification & Quality Assurance Contributions

### 9.1 Verified Test Codebase Inventory & CI Status (`main` `05eb5bb`)

| Test Layer / Gate | Repository Location | On-Disk Scope | Key Contributors | Execution Evidence & Caveats |
|---|---|---|---|---|
| **Backend Unit, Security & Integration** | `backend/tests/test_*.py` | `267` files, `3,259` `def test_*` functions | Keval (Sprint 02 harness), Sukun (security suites), Dev, Om, Prit, Divya, Dharmraj, Yug, Meet, Parth (suite consolidation `#282`) | Passed in CI workflow `Build, Verify, and Deploy to Azure Web App` (`#362` on `05eb5bb`, `>=50%` coverage on `app`+`ai`); `pytest.ini` enforces `>=40%` across 7 packages. *(Historical Nov SQLite baseline in `TASK_PLANNER_TEST_REPORT.md`: `3,274 passed, 12 failed, 36 skipped`.)* |
| **PostgreSQL 16 + `pgvector` Persistence** | `backend/tests/postgres-persistence-selectors.txt` | `114` node selectors + Alembic down/up | Om, Parth, Dharmraj, Dev (`m1a2b3c4d5e6`) | **Success** in `PostgreSQL Persistence & Pgvector CI` (`#185` on `05eb5bb`). |
| **End-to-End API Tiers (1–4)** | `tests/e2e/test_tier{1..4}_*.py` | `4` files, `103` test functions | Dev, Meet, Parth, Sukun (`PROMPT_TO_PR_REAL_API_AUDIT.md` 147/147 historical live pass) | API-level E2E verified via CI/pytest; **0 Playwright browser E2E specs** exist (`US-F06`). |
| **Frontend Vitest + MSW Suites** | `frontend/src/test/*.test.ts(x)` | `47` test files, `445` `it/test` blocks | Dharmraj, Yug, Meet | Passed in CI (`oxlint`, `tsc -b`, `vitest run`, `vite build`). |
| **Security CI & Static Scanners** | `.github/workflows/security-ci.yml`, `backend/scripts/security_gate.py` | Gitleaks, Ruff, Bandit, `pip-audit`, RBAC & injection suites | Sukun, Om, Yug, Parth | **Success** in `Security CI Pipeline` (`#217` on `05eb5bb`). |
| **Load & Soak Harness** | `loadtests/{locustfile,run_load_soak}.py` | `3` NFR latency/throughput checks (`TST-N1..N3`) | Meet, Dharmraj | Code & unit tests on disk; unexecuted against live production cluster during audit. |
| **AI Quality Gate & Mini SWE-bench** | `backend/ai/evaluation/`, `.github/workflows/nightly-quality-evaluation.yml` | `25` Mini SWE-bench tasks + fixture quality gates | Meet, Dev | Evaluation harness & unit tests exist; **Nightly AI Quality Evaluation CI failed 19/19 historical scheduled runs**. |

### 9.2 Verification Transparency Notice
No local `pytest` or `vitest` test runners were invoked during this documentation reconstruction pass; all test statistics reported above reflect verified on-disk file inventories, checked-in test reports (`TASK_PLANNER_TEST_REPORT.md`, `PROMPT_TO_PR_REAL_API_AUDIT.md`), Authoritative SE Testing documentation, and recorded GitHub Actions CI workflow results on `main` (`05eb5bb`).

---

## 10. Implementation Status, Incomplete Scope & Remaining Limitations

### 10.1 Verified Incomplete / Partial Items (`SE Baseline` + `main` Reconciliation)

Across the `90` active functional and non-functional requirements evaluated in the authoritative SE package, **`75` (`83.3%`) are Fully Implemented**, **`15` (`16.7%`) are Partially Implemented**, and **`0` (`0.0%`) are Not Implemented**:

- **7 Partially Implemented Functional Requirements:**
  1. `FR-029` *(Cross-Encoder Reranking)*: PyTorch `ms-marco-MiniLM-L-6-v2` works; quantized ONNX mode (`ONNXCrossEncoderReranker`) is disabled by default without pinned `onnxruntime` (`US-F08`).
  2. `FR-032` *(Hybrid Bug Detection)*: Built-in AST rules, taint tracking, graph slicing, counterevidence validation, and AI investigation work; optional CLI binaries (`semgrep`, `gitleaks`, `osv-scanner`) are absent in default production containers.
  3. `FR-043` *(Task Planning & Replanner)*: Primary Groq planning works; SE baseline flagged `plan_replanner.py:117` hardcoding `gemini-2.5-flash` at `d4caf4d`, **subsequently resolved to `get_settings().active_chat_model` in `b15c7ca` and merged to `main` via `PR #303`**.
  4. `FR-053` *(Sandbox Backends)*: `local`, Docker/gVisor `container`, and HTTP `runner` exist with fail-closed `b15c7ca` (`#303`) checks; Firecracker/E2B MicroVMs (`US-F07`) and live production VM orchestration (`US-F03`) remain incomplete.
  5. `FR-054` *(Durable Workflow Queue & Worker)*: `workflow_worker.py` (`BLMOVE`, TTL leases, mutex locks, retry ZSET, bounded DLQ) landed on `main` via `PR #303` (`b15c7ca`), yet DBOS runtime (`dbos>=3.4.0` in `requirements.txt`) remains uninitialized (`US-F05`) and VM deployment artifacts (`docker-compose.worker.yml`, `docs/azure_vm_deployment_and_rollback.md`) are absent (`US-F03`).
  6. `FR-058` *(MCP Registry)*: Static read-only `_CORE_SERVER` listing and admin ping work (`mcp-platform-core`, 3 tools); dynamic external remote MCP server registration & transport remain unimplemented (`US-F01`).
  7. `FR-066` *(Frontend SPA Shell)*: React/Vitest+MSW shell and studios work (`445` tests), while browser-level Playwright E2E CI tests were removed (`US-F06`).
- **8 Partially Implemented NFRs & Tracked Gaps (`GAP-001`..`GAP-006`):**
  Partial NFRs (`NFR-006`, `NFR-007`, `NFR-008`, `NFR-012`, `NFR-015`, `NFR-020`, `NFR-021`, `NFR-024`) trace to: empty `backend/poc/` / unused `dbos>=3.4.0` (`GAP-001`), dual `pull_requests` vs `task_pull_requests` tables lacking unified FK consolidation (`GAP-002` / `US-F04`), unbuilt VM Compose & rollback doc (`GAP-003` / `US-F03`), absent Playwright CI (`GAP-004` / `US-F06`), `40%` `pytest.ini` vs `50%` CI coverage divergence + `19/19` Nightly AI Eval failures (`GAP-005`), and static-only MCP catalog (`GAP-006` / `US-F01`).
- **8 Future Scope Stories (`US-F01`..`US-F08`):** Remote MCP Server CRUD (`US-F01`), Multi-Candidate Patch Fan-Out (`US-F02`), Azure VM Worker Compose & Rollback Docs (`US-F03`), Unified PR Data Model (`US-F04`), Full DBOS/VM Rollout Decision (`US-F05`), Browser Playwright E2E Pipeline (`US-F06`), Firecracker/E2B MicroVMs (`US-F07`), and Default INT8 ONNX Reranker & Adaptive Feedback Review (`US-F08`).
- **Excluded Unmerged / Closed Work:** Open `PR #302` (`origin/yug`, private/SHA-256 repo support & vector purge), unmerged branches `origin/bug-detection-resolved` (Om) and `origin/perf/*` (Dharmraj), closed unmerged PRs (`#2, #87, #136, #167, #267, #296, #297, #298`), and closed unimplemented `Issue #260` (`F-42` shared singleton grammar LRU cache in `backend/scanner/parser.py`).

---

## 11. Conclusion

Over seven structured development sprints, the ten-member Software Engineering team engineered a cohesive, security-conscious **AI-Powered Software Development Platform** uniting repository indexing, citation-grounded RAG chat, four static-plus-AI Developer Intelligence Studios, and an auditable autonomous Prompt-to-Draft-PR execution loop. Guided by strict architectural separation—React 19 / TypeScript SPA on Vercel, pure-ASGI FastAPI + PostgreSQL/`pgvector` + Redis workers, standardized Groq LLM + Jina AI embeddings, and gVisor-isolated sandboxing—the platform achieves `83.3%` full implementation (`75/90` combined `FR + NFR`) with `0%` unimplemented core requirements (`15/90` partial) at the verified academic baseline. Transparently separating merged capabilities from partial deployment artifacts, historical snapshot evolution (`5d0b3ff` vs `d4caf4d + b15c7ca` vs `main` `05eb5bb`), and cross-author PR workflows ensures this report provides an accurate, verifiable academic record of every team member's verified engineering contributions.

---

## 12. Authoritative References

1. **Meet Virugama's Project Documentation (`main` / `5d0b3ff`):** `documentation/README.md`, `01-overview/`, `02-architecture/`, `03-engineering/`, `04-security/`, `05-testing/`, `06-development/`, `07-deployment/`, `08-reference/`.
2. **Root Task Planner, Indexing & Audit Guides:** `TASK_PLANNER_ARCHITECTURE.md`, `TASK_PLANNER_FINAL_AUDIT.md`, `TASK_PLANNER_TEST_REPORT.md`, `PROMPT_TO_PR_REAL_API_AUDIT.md`, `Docs/INDEXING_RELIABILITY_IMPLEMENTATION.md`, `Docs/production_task_planner_vm_implementation.md`.
3. **Authoritative Software Engineering Documentation Package (`software-engineering/`):** `01-project-overview/`, `02-requirements/`, `03-use-cases/`, `04-user-stories/`, `05-sprints/sprint-01`..`sprint-07`, `06-system-design/`, `07-object-design/`, `08-uml-design/`, `09-incomplete-requirements/`, `10-final-report/`.
4. **Verified Source Repository (`main` `05eb5bb2`):** `https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform` (`PR #1` through `PR #303`, `git` commit history, `24` Alembic revisions in `backend/migrations/versions/`).
5. **Phase 1–2 Supporting Attribution Records:** `Docs/contribution-audit/01_REPOSITORY_INVENTORY.md`..`07_INTERNAL_VERIFICATION_LEDGER.md`.
