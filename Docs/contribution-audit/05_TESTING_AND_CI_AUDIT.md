# 05 — Testing and CI/CD Audit (Phase 1 Discovery)

**Repository:** [Meetvirugama/AI-Powered-Software-Development-Platform](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform)  
**Note:** Test implementation (test files present in code) is strictly distinguished from observed test execution (GitHub Actions workflow runs and documented test runs).

## 1. Test Codebase Inventory (`main`)

| Suite / Layer | Location | File Count | Test Cases / Functions | Runner & Configuration |
|---|---|---:|---:|---|
| Backend Unit, Security & Integration | `backend/tests/test_*.py` | 267 | 3259 `def test_*` | `pytest` (`pytest.ini`: `cov-fail-under=40` over 7 packages; CI: `cov-fail-under=50` over `app` + `ai`) |
| End-to-End API Tiers | `tests/e2e/test_tier*.py` | 4 | 103 `def test_*` | `pytest tests/e2e` (Tier 1 features, Tier 2 boundaries, Tier 3 combinations, Tier 4 scenarios) |
| Frontend Component & Workflow Tests | `frontend/src/test/*.test.ts(x)` | 47 | 445 `it(`/`test(` blocks | `vitest run` (`jsdom` + Testing Library + MSW) |
| Load & Soak Harness | `loadtests/locustfile.py`, `loadtests/run_load_soak.py` | 2 | 3 NFR gates (`TST-N1..N3`) | Locust / standalone Python harness |
| PostgreSQL Persistence Selectors | `backend/tests/postgres-persistence-selectors.txt` | 1 selector list | 114 targeted node IDs | Executed against `pgvector/pgvector:pg16` in CI |

## 2. GitHub Actions Workflows Inventory (`.github/workflows/` + Dynamic)

| Workflow Name | Path / Type | Triggers | Gates / Jobs |
|---|---|---|---|
| Build, Verify, and Deploy to Azure Web App | `.github/workflows/main_ai-powered-dev-platform-api.yml` | `push` (`main`), `pull_request` (`main`), `workflow_dispatch` | 9-stage pipeline: `backend-lint-and-static` (compileall, ruff, bandit) -> `backend-tests` (pytest + e2e, >=50% cov) + `frontend-lint-and-types` (oxlint, tsc -b) -> `frontend-tests-and-build` (vitest, vite build) + `migration-validation` (PG16 + pgvector + Alembic down/up) + `security-scan` (Gitleaks, pip-audit, `security_gate.py`) -> `build-and-package` (Docker + HF reranker download + `.commit_sha`) -> `migrate-database` -> `deploy` (Azure OIDC) -> `post-deployment-verification` |
| Deploy Sync Worker to Azure Web App | `.github/workflows/azure-sync-worker.yml` | `workflow_dispatch` (`run_id`) | Downloads `python-app` artifact from verified `main` API run, sets `SERVICE_ROLE=sync_worker_web`, deploys to `ai-powered-dev-platform-worker`, probes `/health` |
| PostgreSQL Persistence & Pgvector CI | `.github/workflows/postgres-persistence-ci.yml` | `push` (`main`, `master`, `feat/**`, `feature/**`), `pull_request` (`main`, `master`), `workflow_dispatch` | `pgvector/pgvector:pg16` service, Alembic single-head + `upgrade head`, runs `@backend/tests/postgres-persistence-selectors.txt` |
| Security CI Pipeline | `.github/workflows/security-ci.yml` | `push` (`main`, `feat/**`, `feature/**`, `fix/**`), `pull_request` (`main`), `workflow_dispatch` | Gitleaks full-history scan, Bandit & Ruff, `pip-audit`, `security_gate.py --skip-db`, `test_rbac_and_api_security.py` |
| Nightly AI Quality Evaluation | `.github/workflows/nightly-quality-evaluation.yml` | `schedule` (`30 18 * * *` UTC), `workflow_dispatch` | `benchmark_quality_suite.py --fixtures-only --fail-on-threshold`, `test_benchmark_gate_evaluator.py`, `test_evaluation_fixtures.py` |
| Copilot | `dynamic/agents/copilot-pull-request-reviewer` | GitHub dynamic PR reviewer | Automated PR review |

## 3. Observed CI/CD Execution Results (All 798 Recorded Workflow Runs)

| Workflow Name | Total Runs | Success | Failure | Cancelled | Skipped | Latest Run (#, Date, Branch, Conclusion) |
|---|---:|---:|---:|---:|---:|---|
| Build and deploy Python app to Azure Web App - ai-powered-dev-platform-api | 49 | 36 | 13 | 0 | 0 | [#49](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/actions/runs/41613327413) (2026-11-03, `main`, **success**) |
| Build, Verify, and Deploy to Azure Web App | 315 | 96 | 177 | 42 | 0 | [#362](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/actions/runs/47060665325) (2026-12-03, `main`, **success**) |
| Deploy Sync Worker to Azure Web App | 7 | 0 | 2 | 0 | 5 | [#7](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/actions/runs/44106433110) (2026-11-17, `main`, **failure**) |
| Nightly AI Quality Evaluation | 19 | 0 | 19 | 0 | 0 | [#19](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/actions/runs/46912401012) (2026-12-02, `main`, **failure**) |
| PostgreSQL Persistence & Pgvector CI | 185 | 100 | 76 | 9 | 0 | [#185](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/actions/runs/47060665433) (2026-12-03, `main`, **success**) |
| Running Copilot Code Review | 5 | 5 | 0 | 0 | 0 | [#5](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/actions/runs/36246631731) (2026-09-26, `yug(day6)/chat-api`, **success**) |
| Security CI Pipeline | 218 | 171 | 40 | 7 | 0 | [#217](https://github.com/Meetvirugama/AI-Powered-Software-Development-Platform/actions/runs/47060665464) (2026-12-03, `main`, **success**) |

### Observed CI Execution Highlights & Anomalies

1. **Latest `main` Push (`05eb5bb2`, 2026-12-03):** `Build, Verify, and Deploy to Azure Web App` (#362), `PostgreSQL Persistence & Pgvector CI` (#185), and `Security CI Pipeline` (#217) all completed with **`success`**.

2. **`Nightly AI Quality Evaluation`:** All **19 of 19** scheduled runs since inception failed (`conclusion=failure`, latest #19 on `2026-12-02T15:15:40Z`).

3. **`Deploy Sync Worker to Azure Web App`:** 7 total runs (`2 failure`, `5 skipped`), latest #7 on `2026-11-17`; later converted to manual `workflow_dispatch` (`2ce4b762`) and superseded by single-App-Service embedded worker configuration in `Docs/INDEXING_RELIABILITY_IMPLEMENTATION.md`.

4. **GitHub Deployments (`33` total):** 31 created by `github-actions[bot]` and 2 by `Meetvirugama`, all targeting `production` (latest on `2026-12-03T08:03:27Z` at commit `05eb5bb2`).


## 4. Test Execution vs. Implementation Evidence (Documented Reports)

- **CI Execution (Authoritative Remote Evidence):** Verified green runs on `main` at `05eb5bb2` for backend unit/integration + E2E tests (>=50% `app`+`ai` coverage), frontend `oxlint` + `tsc -b` + Vitest + Vite build, PostgreSQL 16 `pgvector` migrations + persistence suite, Gitleaks + Bandit + Ruff + `pip-audit` + `security_gate.py`, Docker build, and Azure Web App deployment + health smoke check.

- **Local Documented Reports (Historical Snapshots, Non-CI):** `TASK_PLANNER_TEST_REPORT.md` (Nov 2026 baseline: 3,274 passed, 12 failed, 36 skipped on full SQLite run; 369/369 frontend Vitest tests on 35 files at that baseline) and `PROMPT_TO_PR_REAL_API_AUDIT.md` (147/147 targeted Prompt-to-PR tests). Note that no local test suites were executed during this Phase 1 audit; only repository files and official GitHub CI records were inspected.
