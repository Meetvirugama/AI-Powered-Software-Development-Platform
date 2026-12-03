# 01 — Repository Inventory (Phase 1 Discovery)

**Project:** AI-Powered Software Development Platform  
**Repository:** [Meetvirugama/AI-Powered-Software-Development-Platform](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform)  
**Audit Date:** 2026-12-03  
**Baseline Commit (`origin/main`):** [`05eb5bb292dbed7e9fa3ca0fae96490b26e22ff1`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/05eb5bb292dbed7e9fa3ca0fae96490b26e22ff1)

## 1. Initial Repository Inspection & Access Status

| Property | Observed Value | Evidence |
|---|---|---|
| Clone Completeness | Full clone (`is-shallow-repository = false`) | `git rev-parse --is-shallow-repository` |
| Configured Remote | `origin` -> `https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform` (fetch & push) | `git remote -v` |
| Default Branch | `main` (`refs/heads/main` at `05eb5bb292dbed7e9fa3ca0fae96490b26e22ff1`) | `git show-ref`, GitHub Repo API |
| Repository Visibility & Creation | Public (`private: false`), created `2026-09-14T15:36:22Z`, last pushed `2026-12-03T07:56:34Z` | GitHub Repo API |
| Local Branches | `main` (1 local branch) | `git show-ref --heads` |
| Remote Branches | 23 remote branches (`origin/*`, excluding `origin/HEAD` and `origin/pr/*`) | `git ls-remote origin`, GitHub Branches API |
| PR Head Refs Fetched | 256 PR head refs (`refs/pull/*/head` -> `refs/remotes/origin/pr/*`, PR numbers #1–#303) | `git fetch origin` |
| Total Commits (All Refs) | 1085 commits (1042 on `origin/main`; 307 first-parent on `origin/main`; 43 unmerged on non-`main` branches/PRs) | `git log --all` |
| Tags & Releases | 0 tags, 0 releases | `git ls-remote --tags origin`, GitHub Releases API |
| Milestones | 0 milestones | GitHub Milestones API |
| GitHub CLI (`gh`) | **Not installed / not in PATH** (`gh` command not found) | PowerShell `gh --version` |
| GitHub REST API Access | **Accessible (unauthenticated, 60 req/hr per IP)** | `https://api.github.com/repos/...` |
| Tracked Files on `main` | 1153 files (480 non-test Python files, 167 TS/TSX files, 24 Alembic migrations) | `git ls-files` |

### Access Limitations & Gaps

1. **GitHub CLI (`gh`) Unavailable:** `gh` is not installed in the environment, and no `GITHUB_TOKEN`/`GH_TOKEN` environment variable is set. All remote GitHub metadata was collected via unauthenticated GitHub REST API requests (60 requests/hour/IP limit) and unauthenticated Git smart-HTTP (`git fetch` / `git ls-remote`).

2. **PR Review Submissions (`/pulls/{n}/reviews`):** Due to the unauthenticated 60 req/hr REST API limit across 256 PRs, per-PR `/reviews` endpoints were fetched for **27 priority PRs** (all 9 unmerged PRs, PRs with `requested_reviewers`, PRs with human `issue_comments`, and bot-authored PRs). Repo-wide inline review comments (`/pulls/comments`, all 718 comments across 8 pages) and issue/PR conversation comments (`/issues/comments`, all 264 comments across 3 pages) were fetched completely.

3. **GitHub Projects Boards & Discussions:** Repo metadata shows `has_projects: true` and `has_discussions: false`. GitHub Discussions are disabled on the repository. Classic project boards endpoint returned empty/unavailable or Projects v2 requires authenticated GraphQL (`gh` / token).

4. **Missing Issue/PR Number `#283`:** Out of numbers `1..303`, 256 PRs and 46 issues exist (`256 + 46 = 302`), leaving `#283` absent from both `/pulls` and `/issues` (deleted on GitHub).

5. **Workflow Job Logs & Check Runs:** All 798 workflow run records (`total_count=795` at start of fetch + 3 new runs) and all 6 workflow definitions were retrieved; per-job step logs and downloadable artifacts require authentication.


## 2. Branches & Remote Ref Inventory

| Branch Ref | Tip SHA | Ahead of `main` | Behind `main` | Extra Files Not on `main` | Latest Commit Author & Date |
|---|---|---:|---:|---:|---|
| `origin/main` (default) | [`05eb5bb2`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/05eb5bb292dbed7e9fa3ca0fae96490b26e22ff1) | 0 | 0 | 0 | Meet Virugama (2026-12-03) |
| `origin/Meet` | [`4848ff54`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/4848ff544e85b06b4dafe13ebd393193435640a4) | 0 | 160 | 84 | meetvirugama (2026-11-20) |
| `origin/UI/UX` | [`227ff0e8`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/227ff0e83f0d3573c80ffc5a835f553da246ebae) | 0 | 4 | 0 | Yug Malaviya (2026-12-03) |
| `origin/bug-detection-resolved` | [`17aba862`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/17aba862f06a7385b90cac916df51ebdb5a90039) | 7 | 121 | 85 | Yug Malaviya (2026-11-24) |
| `origin/codex/azure-production-readiness` | [`10c6c425`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/10c6c425279b57d33ef001745613b8c816fdb555) | 0 | 111 | 5 | Parth Solanki (2026-11-24) |
| `origin/codex/studio-flow-audit` | [`7c7d81d5`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/7c7d81d5bbce4ac3216a6e10a04d2ca461a31339) | 0 | 91 | 5 | meetvirugama (2026-11-24) |
| `origin/codex/task-planner-approval-fix` | [`41426c6e`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/41426c6e6e9d00b399ac7783dd94f5378ceb32d5) | 0 | 105 | 5 | Parth Solanki (2026-11-24) |
| `origin/codex/task-planner-live-wiring` | [`ebcdd2b0`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/ebcdd2b0b9289ccc495ac42c0581c9a7fbceb545) | 0 | 107 | 5 | Parth Solanki (2026-11-24) |
| `origin/codex/test-file-cleanup` | [`dbe4f7ed`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/dbe4f7edbbfbb234b180fd0d7ff971c6a8947927) | 0 | 119 | 7 | Parth Solanki (2026-11-24) |
| `origin/dev/solving` | [`227ff0e8`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/227ff0e83f0d3573c80ffc5a835f553da246ebae) | 0 | 4 | 0 | Yug Malaviya (2026-12-03) |
| `origin/feat/production-task-planner-vm` | [`bba4119d`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/bba4119de940ab3fe047756c32818a650ae1e23e) | 0 | 1 | 0 | Parth Solanki (2026-12-03) |
| `origin/feat/remove-gemini-groq-jina-migration` | [`d29e5adf`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/d29e5adff9c00e018f1b9df4bb9a9631f76c4cbf) | 0 | 26 | 1 | Parth Solanki (2026-12-03) |
| `origin/feat/source-intelligence-optimization` | [`4a24add0`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/4a24add0011b668be1e75b52572e4167fd6e7fdf) | 0 | 62 | 5 | Dharmraj06 (2026-12-01) |
| `origin/feature/autonomous-task-planner` | [`81051157`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/81051157294b996324fcefcbb8bbcd687f233eb6) | 0 | 121 | 84 | Parth Solanki (2026-11-24) |
| `origin/feature/rag-index-and-evidence-evaluation` | [`227ff0e8`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/227ff0e83f0d3573c80ffc5a835f553da246ebae) | 0 | 4 | 0 | Yug Malaviya (2026-12-03) |
| `origin/feature/rag-prompt-budget` | [`227ff0e8`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/227ff0e83f0d3573c80ffc5a835f553da246ebae) | 0 | 4 | 0 | Yug Malaviya (2026-12-03) |
| `origin/fix/indexing-pipeline-performance-reliability` | [`5eebe3aa`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/5eebe3aa57e464cbcfe84fc9f051e769065bac26) | 0 | 24 | 1 | Parth Solanki (2026-12-03) |
| `origin/fix/indexing-sync-reliability` | [`d1b9d8b4`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/d1b9d8b4152bf8521cf77b7b7bc90e63cb239c7c) | 0 | 51 | 6 | Parth Solanki (2026-12-02) |
| `origin/fix/rag-citation-grounding` | [`6515d5e4`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/6515d5e4676c7bccb0ca316ca0f28cbd1164a929) | 0 | 53 | 5 | Dharmraj06 (2026-12-02) |
| `origin/parth` | [`9e597916`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/9e597916ff90c2a409380a0d36d09ca1742a78a3) | 0 | 115 | 7 | Parth Solanki (2026-11-24) |
| `origin/perf/perf-01-self-host-fonts-cache` | [`bb9315c6`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/bb9315c6d8bf33d98c204e8beaf02765dcc5ba3b) | 1 | 4 | 0 | Dharmraj06 (2026-12-03) |
| `origin/perf/perf-06-web-vitals` | [`b0d3373b`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/b0d3373bc2b9b8846b78a7935a89ca2d04ff6d78) | 1 | 3 | 2 | Dharmraj06 (2026-12-03) |
| `origin/yug` | [`0ea49193`](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/commit/0ea491932be6908cd3f37f3a6c3d5507effdecc9) | 9 | 3 | 9 | Yug Malaviya (2026-12-03) |

## 3. Repository Module & Directory Inventory (`main`)

| Module / Path | Tracked Files | Primary Responsibility (Observed in Code & Docs) |
|---|---:|---|
| `(root)` | 34 | Dockerfiles, compose files, `main.py`, `startup.sh`, `Makefile`, `pyproject.toml`, `pytest.ini`, `vercel.json`, root audit/blueprint `.md` files |
| `.github/workflows` | 5 | CI/CD workflows (`main_ai-powered-dev-platform-api.yml`, `azure-sync-worker.yml`, `postgres-persistence-ci.yml`, `security-ci.yml`, `nightly-quality-evaluation.yml`) |
| `Docs/INDEXING_RELIABILITY_IMPLEMENTATION.md` | 1 | Project files |
| `Docs/daily_tasks.md` | 1 | Project files |
| `Docs/production_task_planner_vm_implementation.md` | 1 | Project files |
| `backend/agent` | 20 | Unified tool registry, `ToolRouter`, JSON-Schema validation, rate limiting, built-in & MCP adapters, specialized agent definitions |
| `backend/ai` | 258 | AI subsystem: `llm/` (Groq gateway), `embeddings/` (Jina factory/provider/cache/circuit breaker), `retrieval/` (pgvector, lexical FTS, RRF, graph expansion, reranker, cache), `agent/` (agentic chat), `services/` (planner, localizer, synthesizer, repair, verifier), `prompts/`, `schemas/`, `security/` (taint/provenance), `evaluation/` (Mini SWE-bench, benchmarks), `workflows/` |
| `backend/alembic.ini` | 1 | Project files |
| `backend/app` | 176 | FastAPI application: `api/v1/` routers, `core/` (config, auth, security, lifespan, redaction), `models/`, `repositories/`, `services/`, `workers/`, `integrations/github/`, `mcp/`, `observability/`, `schemas/` |
| `backend/indexer` | 4 | Symbol-aware `chunker.py`, `incremental.py`, `models.py` |
| `backend/migrations` | 27 | Alembic environment (`env.py`, `alembic.ini`) and 24 linear migration revisions (`24498ac67b3e` -> `p4d5e6f7a8b9`) |
| `backend/requirements-dev.txt` | 1 | Project files |
| `backend/requirements.txt` | 1 | Project files |
| `backend/review` | 2 | Static code reviewer (`static_reviewer.py` integrating ruff, bandit, eslint, biome) |
| `backend/runner` | 3 | Standalone isolated Runner FastAPI service (`main.py`, `schemas.py`) |
| `backend/sandbox` | 19 | Isolated workspaces (`workspace_manager.py`, `workspace_security.py`), `path_guard.py`, `command_runner.py`, `container_backend.py` (Docker/gVisor), `local_backend.py`, `runner_client.py`, `two_phase_pipeline.py`, `test_runner.py`, `diff_verifier.py`, `gitleaks_scanner.py` |
| `backend/scanner` | 33 | Tree-sitter parser (`parser.py`), `walker.py`, `detector.py`, `extractor.py`, `symbols.py`, `graph.py`, `symbol_ranker.py`, `ast_rules.py`, `taint_analyzer.py`, `static_bug_scanner.py`, `multilang_security_scanner.py`, `semgrep_runner.py`, `osv_runner.py`, `gitleaks_runner.py`, `scip_runner.py`, `task_test_planner.py`, `diff_test_mapper.py` |
| `backend/scripts` | 10 | Quality suite benchmark, RAG benchmark, Mini SWE-bench generator, OpenAPI type generator, `security_gate.py`, `recover_zero_chunk_repos.py`, `reset_and_reindex_jina.py`, DB seeding |
| `backend/tests` | 341 | 267 `test_*.py` test modules (3,259 test functions), `security/`, `evaluation/fixtures/`, `fixtures/` (sample repos, AST samples, framework samples, VCR cassettes) |
| `documentation` | 24 | Official verified documentation set (24 files across `01-overview` through `08-reference`) |
| `frontend` | 15 | Project files |
| `frontend/src` | 168 | React 19 + Vite + TypeScript SPA (`pages/`, `components/`, `hooks/`, `services/`, `stores/`, `realtime/`, `layouts/`, `lib/`, `types/`, `utils/`, `mocks/`, `test/` with 47 Vitest files) |
| `loadtests/locustfile.py` | 1 | Project files |
| `loadtests/run_load_soak.py` | 1 | Project files |
| `scripts/setup_runner_host.sh` | 1 | Project files |
| `tests/e2e` | 5 | 4 tiered E2E API test files (103 test functions) + `conftest.py` |

### Frontend Source Subdirectories (`frontend/src/`)

| Directory | File Count |
|---|---:|
| `frontend/.env.example` | 1 |
| `frontend/.gitignore` | 1 |
| `frontend/.oxlintrc.json` | 1 |
| `frontend/index.html` | 1 |
| `frontend/package-lock.json` | 1 |
| `frontend/package.json` | 1 |
| `frontend/postcss.config.js` | 1 |
| `frontend/public/favicon.svg` | 1 |
| `frontend/public/icons.svg` | 1 |
| `frontend/src/App.tsx` | 1 |
| `frontend/src/components` | 46 |
| `frontend/src/hooks` | 11 |
| `frontend/src/index.css` | 1 |
| `frontend/src/layouts` | 3 |
| `frontend/src/lib` | 15 |
| `frontend/src/main.tsx` | 1 |
| `frontend/src/mocks` | 5 |
| `frontend/src/pages` | 16 |
| `frontend/src/realtime` | 2 |
| `frontend/src/services` | 10 |
| `frontend/src/stores` | 4 |
| `frontend/src/test` | 48 |
| `frontend/src/types` | 4 |
| `frontend/src/utils` | 1 |
| `frontend/tailwind.config.js` | 1 |
| `frontend/tsconfig.app.json` | 1 |
| `frontend/tsconfig.json` | 1 |
| `frontend/tsconfig.node.json` | 1 |
| `frontend/vercel.json` | 1 |
| `frontend/vite.config.ts` | 1 |

## 4. Documentation Inventory Summary

- **Current Markdown Documents on `main`:** 72 files (detailed in [04_GITHUB_ISSUES_AND_DOCUMENTATION.md](./04_GITHUB_ISSUES_AND_DOCUMENTATION.md)).

- **Historical Markdown Paths in Git History (moved/deleted prior to/during `5aa4b352` cleanup):** 292 paths (including Week 1–3 sprint plans, daily tasks, team rules, and Day 7 acceptance reports — preserved in Git history and cataloged in Document 04).
