# Indexing Reliability, Source Retrieval & Production Readiness Implementation Guide

**Branch:** `fix/indexing-sync-reliability` (against `main` @ `a9c4732`)  
**Target Environment:** Single Azure App Service `ai-powered-dev-platform-api` (Resource Group `rg-ai-powered-dev-platform`, India South Central, Linux, Python 3.11, App Service Plan B2 single instance) + Supabase PostgreSQL (`pgvector`, Alembic head `p4d5e6f7a8b9`) + Upstash Redis (`rediss://`) + Gemini (`gemini-embedding-001`, 768-dim) + Groq LLM + Vercel Frontend.

---

## 1. Executive Summary & Single-App-Service Zero-Budget Production Architecture

### 1.1 Root Problem Statement
Production deployments on `ai-powered-dev-platform-api` exhibited systemic reliability failures across repository synchronization, AI source retrieval, and scanner/readiness reporting:
1. **Silent Zero-Chunk `SYNCED` Repositories (`SYNC-003`, `SYNC-004`, `SYNC-016`, `SYNC-017`):** Gemini `429` rate-limit retries bypassed `DistributedEmbeddingRateLimiter`, chunk-inspection failures allowed unchanged files to skip indexing, post-commit verification did not confirm persisted `code_chunks > 0`, and missing vectors risked zero-vector fallback.
2. **Misleading Readiness & Contradictory UI (`SYNC-005`, `SYNC-013`, `SYNC-014`):** `sync_status = SYNCED` was conflated with `"Ready"`, Bug Hunter invoked LLMs on empty source and returned `COMPLETED` with zero findings, and `BugScannerView.tsx` displayed `"Clean Scan: No Bugs Detected"` whenever `findings.length === 0`.
3. **Worker Lifecycle & Queue Races (`SYNC-001`, `SYNC-002`, `SYNC-006`, `SYNC-007`, `SYNC-008`, `SYNC-009`):** `CancelledError` left jobs `RUNNING` / `SYNCING`, `recover_stale_processing_jobs` lacked `claimed_at` on processing items, duplicate/superseded jobs were not atomically fenced, `request_sync` committed non-atomically, push webhooks ran inline instead of queueing, and `/api/v1/health/ready` lacked worker commit SHA, active job stage, and queue/DLQ depths.
4. **Fragmented AI Source Resolution (`SYNC-010`, `SYNC-011`, `SYNC-012`, `SYNC-018`, `SYNC-019`):** Five of seven AI consumers lacked GitHub fallback; `RAGPipeline._build_no_evidence_answer` masked real tool errors behind `"Repository indexing is incomplete"`; `GitHubClient.get_installation_token` minted fresh tokens on every fallback call under a uniform 5s deadline; and `ai/agent/db.py` shared request-scoped SQLAlchemy sessions across `asyncio.wait_for` cancellations.
5. **Scanner & Sandbox Readiness (`SYNC-015`):** `/api/v1/health/ready` reported `scanner_availability` and `sandbox_backend_ok=false` without distinguishing built-in vs. optional CLI engines or explaining why dev/CI tools stay excluded from `backend/requirements.txt`.

### 1.2 Architecture Before & After Changes

#### Before (Observed Production Failure Paths)
```
GitHub Push Webhook ──▶ PushEventHandler ──▶ inline process_sync_job() (no queue, stale-status race)
Manual Sync API ──▶ request_sync(): separate DB job insert + Redis RPUSH + SYNCING commit (split state)
                                                        │
                                                        ▼
Sync Worker ──▶ BLMOVE (no claimed_at, no atomic WHERE status='QUEUED', CancelledError swallowed/unhandled)
  ├─ chunk inspection fails ──▶ has_persisted_chunks=None ──▶ skips files ──▶ marks SYNCED (0 chunks!)
  ├─ Gemini 429 retry ──▶ bypasses rate limiter + 20-60ms retry storm ──▶ missing vec -> zero vector / partial
  └─ /health/ready ──▶ no commit SHA parity, no queue/DLQ depths, find_spec() fakes scanner availability
                                                        │
AI Consumers:
  ├─ Explorer & Agent Chat ──▶ duplicated GitHub fallback (uncached tokens, 5s timeout, shared DB Session)
  ├─ Normal Chat / Explain / Test Studio / Code Review / Bug Hunter ──▶ code_chunks only (empty/500)
  └─ Bug Hunter ──▶ empty code -> LLM called -> COMPLETED (0 findings) -> UI "Clean Scan"
```

#### After (Single-App-Service Zero-Budget Architecture)
All fixes preserve the **zero-additional-paid-infrastructure** constraint:
- **Single Azure App Service (`ai-powered-dev-platform-api`, Plan B2):** Runs `UVICORN_WORKERS=1`, `SERVICE_ROLE=api`, `DISABLE_EMBEDDED_SYNC_WORKER=false`, executing both API requests and the embedded `sync_worker_loop` / `webhook_worker` (`lifespan.py`) from the exact same deployment artifact and `.commit_sha`.
- **No separate worker App Service:** Legacy `ai-powered-dev-platform-worker` references are avoided; startup logs (`startup.sh`) and `/api/v1/health/ready` verify API and worker SHA parity.
- **Zero-budget AI & Storage:** Supabase PostgreSQL (`Vector(768)` + HNSW), Upstash Redis (`rediss://`), Gemini `gemini-embedding-001` (primary), Groq LLM fallback, and Vercel frontend.

```
GitHub Push Webhook ──▶ PushEventHandler ──▶ RepositorySyncService.request_sync (atomic DB + RPUSH)
                                                        │
Manual Sync API ────────────────────────────────────────┘
                                                        ▼
                                            Redis: sync_jobs (LIST)
                                                        │
                     Embedded Sync Worker (lifespan.py -> sync_worker_loop)
                     ├─ BLMOVE sync_jobs -> sync_jobs:processing (with claimed_at + 60s lease)
                     ├─ Acquire sync_lock:repo:{id} + lease BEFORE atomic WHERE status='QUEUED' claim
                     ├─ Clone/Download -> FileWalker -> SymbolChunker -> CachedEmbeddingService
                     ├─ GeminiEmbeddingProvider (per-attempt limiter + jittered backoff + CircuitBreaker)
                     └─ Persist DB chunks -> verify COUNT(code_chunks) > 0 -> mark SYNCED
                                                        │
                     All 7 AI Consumers ──▶ SourceResolver.read (DB chunks first -> GitHub fallback)
                                            ├─ Single-flight cached installation tokens (~55m TTL)
                                            ├─ Isolated short-lived SessionLocal() for PG threads
                                            └─ Bug Hunter short-circuits to INSUFFICIENT_CONTEXT if empty
```

---

## 2. Phase 1 Audit Summary & `SYNC-001`–`SYNC-019` Status Table

| Issue ID | Phase 1 Classification | Root Cause Summary | Implemented Fix & Key Files | Status |
|---|---|---|---|---|
| **SYNC-001** | Confirmed (config/CI parity) / Prod verify | `config.py` defaulted `disable_embedded_sync_worker=True` in prod; CI omitted `.commit_sha` & `APP_COMMIT_SHA`. | Added `app_commit_sha` (`APP_COMMIT_SHA`/`GITHUB_SHA`/`.commit_sha`) in `backend/app/core/config.py`; stamped `.commit_sha` + `DISABLE_EMBEDDED_SYNC_WORKER=false` in `.github/workflows/main_ai-powered-dev-platform-api.yml`; exported `.commit_sha` in `startup.sh`. | Implemented |
| **SYNC-002** | Confirmed and reproducible | Heartbeat omitted commit SHA, active job ID/stage, and Redis/DB queue depths. | Extended `_worker_heartbeat_loop` (`backend/app/workers/sync_worker.py`), `OperationalReadinessMetrics` (`backend/app/schemas/health.py`), and `/api/v1/health/live` & `/api/v1/health/ready` (`backend/app/api/v1/health.py`). | Implemented |
| **SYNC-003** | Partially fixed (#292) / Confirmed (no recovery) | Existing `SYNCED` repos with 0 chunks had no detection/recovery tool; skip guard read stale `repo.chunk_count`. | Added live DB chunk count check in `process_sync_job` (`backend/app/services/sync_worker.py`), `detect_zero_chunk_synced_repositories` (`backend/app/repositories/repository_repository.py`), and `backend/scripts/recover_zero_chunk_repos.py`. | Implemented |
| **SYNC-004** | Confirmed and reproducible | Chunk inspection errors left `has_persisted_chunks=None` -> skipped files; missing post-persist DB verification. | Kept `should_reindex(..., None) -> False` for direct unit callers; failed closed in `IncrementalIndexer._run_sync` (`backend/indexer/incremental.py`) and verified `COUNT(code_chunks) > 0` before `SYNCED` (`incremental.py`, `sync_worker.py`). | Implemented |
| **SYNC-005** | Confirmed and reproducible | Only `SyncStatus` existed; `SYNCED` with 0 chunks rendered `"Ready"`. | Added `IndexReadiness` (`READY`, `EMPTY`, `PARTIAL`, `NOT_INDEXED`, `FAILED`) in `backend/app/services/index_readiness.py`, exposed on `RepositoryResponse` (`backend/app/schemas/repository.py`), consumed in `pipeline.py` & frontend (`RepositoryCard.tsx`, `StudioSubNav.tsx`, `useRepositories.ts`). | Implemented |
| **SYNC-006** | Confirmed and reproducible | `except Exception` missed `asyncio.CancelledError`; `claimed_at` missing from processing payload; slow sweep. | Handled `asyncio.CancelledError` cleanly in `process_sync_job`, stamped `claimed_at`, reset `job.status = QUEUED` on reclaim, and added `_periodic_sweep_loop` in `backend/app/services/sync_worker.py`. | Implemented |
| **SYNC-007** | Confirmed and reproducible | Startup re-enqueued duplicates; `process_sync_job` lacked atomic `WHERE status='QUEUED'` claim; superseded jobs mutated repo status. | Acquired lock+lease before atomic conditional claim (with `MagicMock` `rowcount` guard), rejected terminal/superseded payloads, and deduplicated startup queue in `backend/app/services/sync_worker.py`. | Implemented |
| **SYNC-008** | Confirmed and reproducible | `request_sync` split job creation, Redis `enqueue`, and `SYNCING` update across separate commits. | Added atomic `create_sync_job_and_mark_syncing` in `backend/app/repositories/repository_repository.py` and wired `RepositorySyncService.request_sync` (`backend/app/services/repository_sync.py`) with 503 compensation. | Implemented |
| **SYNC-009** | Confirmed and reproducible | `PushEventHandler.handle` called `process_sync_job` inline inside webhook worker. | Routed push syncs through `RepositorySyncService.request_sync(..., target_commit_sha=after_sha)` + `RedisSyncJobQueue` in `backend/app/services/webhook_handlers.py`, mapping `APIError(503)` to `RetryableWebhookError`. | Implemented |
| **SYNC-010** | Confirmed and reproducible | `_build_no_evidence_answer` masked `file_not_found`/`ambiguous_path`/`timeout`/`None` behind `"indexing is incomplete"`. | Returned structured `status="timeout"`/`"retrieval_error"` in `ToolExecutor.execute` (`backend/ai/agent/tool_executor.py`) and prioritized tool error classification + verified `related_files` suggestions in `backend/ai/pipeline.py`. | Implemented |
| **SYNC-011** | Confirmed (uncached token, 5s timeout) | `GitHubClient.get_installation_token` uncached; uniform 5s `ToolExecutor` deadline. | Added single-flight ~55m TTL cache in `GitHubClient.get_installation_token` (`backend/app/integrations/github/client.py`) and `agent_github_tool_timeout_seconds` (`12.0s`) per-tool deadlines in `ToolExecutor`. | Implemented |
| **SYNC-012** | Confirmed and reproducible | Source resolution duplicated across 7 consumers; 5 lacked GitHub fallback. | Built `SourceResolver` (`backend/app/services/source_resolver.py`) and migrated Explorer, Normal Chat, Agent Chat, Bug Hunter, Explain, Test Studio, and Code Review. | Implemented |
| **SYNC-013** | Confirmed and reproducible | Bug Hunter called LLM on empty code and returned `COMPLETED`; `scanner_notes` mixed into `missing_context`. | Added `INSUFFICIENT_CONTEXT` to `AnalysisStatus` / `AnalysisRunStatus`, short-circuited before LLM/static scanners in `backend/app/api/v1/analysis/bugs.py`, and separated `analyzers_run` & `scanner_notes`. | Implemented |
| **SYNC-014** | Confirmed and reproducible | `BugScannerView.tsx` rendered `"Clean Scan"` whenever `findings.length === 0`. | Gated Clean Scan on `status === 'COMPLETED' && source_analyzed !== false && source_provenance !== 'none' && !hasMissingSourceMarker && findings.length === 0 && (total_findings ?? 0) === 0`, rendered `INSUFFICIENT_CONTEXT` / `FAILED` states, and listed `analyzers_run` dynamically. | Implemented |
| **SYNC-015** | Confirmed and reproducible | `/health/ready` lacked runtime CLI verification (`--version`), `BugCandidateDiscoveryService` lacked `analyzers_run`, and prod sandbox constraints needed documentation. | Probed actual scanner runtime execution (`_probe_scanner_runtime` running `[cmd, "--version"]` or `[sys.executable, "-m", tool, "--version"]` with bounded cache; no `importlib.util.find_spec`) + fail-closed `_sandbox_backend_ready` in `health.py`; added `analyzers_run` & `discover_candidates_with_metadata` in `bug_candidate_discovery.py`. | Implemented |
| **SYNC-016** | Confirmed *(New)* | Rate limiter called once per sub-batch (bypassed on retries); 20–60ms sleep on 429 key rotation; no circuit breaker. | Attached `DistributedEmbeddingRateLimiter` inside `GeminiEmbeddingProvider` (`handles_rate_limiting=True`), added `EmbeddingCircuitBreaker`, jittered exponential backoff + `Retry-After`, and structured logs (`service.py`, `gemini_provider.py`, `client.py`, `config.py`). | Implemented |
| **SYNC-017** | Confirmed *(New)* | `IncrementalIndexer._run_sync` could substitute `[0.0] * dim` when `vec` was missing. | Failed closed with `IndexingError` whenever `self.embedding_service is not None` and a chunk vector is `None` or empty (`backend/indexer/incremental.py`). | Implemented |
| **SYNC-018** | Confirmed *(New)* | `backend/ai/agent/db.py` ran `to_thread` on shared request `Session`, risking corruption on `wait_for` timeout. | Isolated blocking sync DB reads into short-lived `SessionLocal()` instances inside `SourceResolver` and `backend/ai/agent/db.py` (preserving SQLite/mock test compatibility). | Implemented |
| **SYNC-019** | Confirmed *(New)* | Dead `raise ValueError` in `config.py`; Explain/Test Studio/Code Review lacked clean missing-source handling. | Removed unreachable lines in `backend/app/core/config.py`; migrated Explain, Test Studio, and Code Review to `SourceResolver` with actionable `APIError` before LLM invocation on real DBs. | Implemented |

---

## 3. Full Indexing Pipeline Trace & Failure Modes

1. **Enqueue (`POST /api/v1/repositories/{id}/sync` or `PushEventHandler.handle`):**
   - `RepositorySyncService.request_sync` (`backend/app/services/repository_sync.py`) atomically creates `SyncJob(status=QUEUED)` and marks `Repository.sync_status = SYNCING` via `RepositoryRepository.create_sync_job_and_mark_syncing`, then pushes to Redis `sync_jobs` (`RedisSyncJobQueue.enqueue`), compensating to `FAILED` (HTTP 503 / `RetryableWebhookError`) if Redis enqueue fails.
2. **Worker Claim (`sync_worker_loop` -> `process_sync_job`):**
   - `sync_worker_loop` (`backend/app/services/sync_worker.py`) runs `BLMOVE sync_jobs -> sync_jobs:processing`, stamps `claimed_at`, acquires `sync_lock:repo:{repository_id}` and `sync_job:lease:{job_id}` (TTL `60s`, renewed every `15s`), and executes an atomic conditional DB claim (`UPDATE sync_jobs SET status='RUNNING', stage='CLONING' WHERE id=:id AND status='QUEUED'`).
3. **Clone / Download (`GitHubService.clone_repository`):**
   - Resolves branch/commit SHA (`target_commit_sha` / `SyncJob.commit_sha` for push webhooks) and clones or falls back to zipball download.
4. **File Discovery & Chunking (`FileWalker.walk` -> `LanguageDetector` -> `SymbolExtractor` -> `SymbolChunker`):**
   - Excludes VCS/vendor/binary/oversized files; processes files in batches of 64.
5. **Change Detection & Inspection (`IncrementalIndexer._run_sync`):**
   - Checks `should_reindex(...)`. On real DBs, chunk-inspection failure logs a warning with `repo_id` and fails closed instead of silently skipping files (`SYNC-004`).
6. **Embedding Generation (`CachedEmbeddingService` -> `GeminiEmbeddingProvider`):**
   - Deduplicates and checks L1 memory + L2 Redis cache, then dispatches sub-batches (default size `100`, max concurrency `5`). Every HTTP attempt (including retries) acquires from `DistributedEmbeddingRateLimiter` (`SYNC-016`).
7. **Database Persistence & Finalization:**
   - Rejects `None`/empty vectors when `embedding_service` is configured (`SYNC-017`), writes `repository_files`, `code_symbols`, and `code_chunks` (`Vector(768)`), builds knowledge-graph edges/PageRank snapshots, verifies persisted `COUNT(code_chunks) > 0` when indexable files exist (`SYNC-004`), updates `Repository.sync_status = SYNCED`, and refreshes counts + retrieval caches.

---

## 4. Gemini Rate-Limiting, Retry Policy, Circuit Breaker & Multi-Key Handling (`SYNC-016`)

### 4.1 Per-Attempt Rate Limiting (No Double-Acquire)
- `GeminiEmbeddingProvider` (`backend/ai/embeddings/gemini_provider.py`) accepts `rate_limiter` (`attach_rate_limiter` / constructor) and exposes `handles_rate_limiting = True` when active.
- `GeminiEmbeddingProvider._acquire_rate_limit()` runs inside the HTTP attempt loop before every `client.post(...)`—covering the initial request **and** every retry.
- `EmbeddingService._run_batched_embedding` (`backend/ai/embeddings/service.py`) checks `getattr(self._provider, "handles_rate_limiting", False)` and skips its outer `rate_limiter.acquire()` when `True`, preventing double-charging RPM tokens while preserving outer throttling for mock or non-rate-limiting providers.

### 4.2 Retry Policy, `Retry-After` & Multi-Key Project Quota Semantics
- **Bounded Retries & Batch Size:** Configured in `Settings` (`backend/app/core/config.py`):
  - `embedding_batch_size: int = 100` (matches Gemini `batchEmbedContents` max 100 inputs/request; keeping 100 minimizes RPM calls per repo)
  - `embedding_max_retries: int = 4` (validated `1..5`)
  - `embedding_max_retry_delay_seconds: float = 30.0`
  - `embedding_max_requests_per_minute: int = 120`, `embedding_max_concurrency: int = 5`
- **Project-Quota-Aware Key Rotation & Full Jitter:** Multiple `GEMINI_API_KEYS` often share a single GCP project's RPM/TPM quota. On HTTP `429`:
  - `GeminiEmbeddingProvider._mark_key_cooldown` puts the offending key on cooldown and `_next_key` rotates to any non-cooled alternate key.
  - `_parse_retry_after` honors HTTP `Retry-After` (delta seconds or HTTP date), clamped to `embedding_max_retry_delay_seconds`.
  - `_compute_retry_delay` applies **full jitter** (`random.uniform(0.5, min(cap, base * 2^(attempt-1)))`) even when alternate keys exist, preventing concurrent sub-batches from causing retry storms.
- **Structured Observability & Fail-Closed Propagation:** `_log_payload` emits `provider`, `model`, `attempt`, `max_attempts`, `batch_size`, `retry_delay_s`, `status_code`, `key_masked` (via `_mask_key`, never raw secrets), `circuit_state`, and `final_failure_reason`. Any failed sub-batch raises `EmbeddingError` / `IndexingError`, blocking `SYNCED`.

### 4.3 Circuit Breaker (`EmbeddingCircuitBreaker`)
Implemented in `backend/ai/embeddings/client.py`:
- States (`CircuitState`): `CLOSED` -> `OPEN` -> `HALF_OPEN`.
- Thresholds: `embedding_circuit_failure_threshold: int = 5` consecutive retryable/provider failures opens the breaker for `embedding_circuit_cooldown_seconds: float = 45.0`.
- While `OPEN`, `before_call()` fails fast with `ProviderUnavailableError(..., retryable=True)` so jobs abort cleanly within `sync_job_timeout_seconds` (600s) instead of hanging on exhausted quotas. After cooldown, one `HALF_OPEN` probe is permitted.

---

## 5. Local Embedding Evaluation (`CodeRankEmbed` vs `BGE-small` vs `gemini-embedding-001`)

Implemented in `backend/ai/embeddings/local_provider.py` (`evaluate_local_embedding_candidate()`, `CodeRankEmbedProvider`):

| Candidate | Dimensions | Vector Space Compatibility | Azure B2 Memory / CPU Impact | Decision |
|---|---|---|---|---|
| **Gemini `gemini-embedding-001`** (`EmbeddingProfile.v2_gemini`) | `768` | Canonical production space (`code_chunks.embedding` is `Vector(768)` with HNSW cosine index). | Zero local model RAM (~0 MB model weights); fast remote API batching. | **Primary & Sole Default Production Provider** (`ai_embedding_provider="gemini"`, `allow_local_embeddings=False`). |
| **`nomic-ai/CodeRankEmbed`** (`CodeRankEmbedProvider`) | `768` | Incompatible vector space with `gemini-embedding-001` (`EmbeddingProfile.is_compatible_with` rejects mixing `local_coderank` and `gemini`). | ~137M params (~550–800 MB RSS in PyTorch alongside `ms-marco-MiniLM-L-6-v2` reranker, FastAPI, Uvicorn, and embedded worker on a 3.5 GB B2 instance) + slow CPU inference. | **Kept Optional & Disabled by Default** (`allow_local_embeddings=False`); strictly isolated by `EmbeddingProfile` if explicitly enabled in local/offline dev. |
| **`BAAI/bge-small-en-v1.5`** | `384` | Incompatible dimension (`384 != 768`)—rejected by `CodeChunk.validate_embedding` and pgvector `Vector(768)` schema; zero-padding/projection corrupts cosine similarity. | N/A (schema & geometry incompatible). | **Rejected.** |

---

## 6. Indexing Integrity, Fail-Closed Finalization & Zero-Vector Guard (`SYNC-004`, `SYNC-017`)

1. **Chunk-Inspection Fail-Closed Guard (`backend/indexer/incremental.py`):**
   - `should_reindex(..., has_persisted_chunks=None)` retains its `False` return for direct unit callers.
   - Inside `IncrementalIndexer._run_sync`, if `existing_files` exist and chunk inspection raises (`not chunk_inspection_succeeded`), the indexer logs a warning with `repo_id` and fails closed (forces `has_persisted_chunks=False` / raises `IndexingError` on DB inspection error) so unchanged-hash files cannot be silently skipped into a 0-chunk `SYNCED` state.
2. **Zero-Vector Guard (`SYNC-017`):**
   - During chunk persistence in `IncrementalIndexer._run_sync`, when `self.embedding_service is not None`, any `None` or empty embedding vector raises `IndexingError` rather than substituting `[0.0] * dim`.
3. **Post-Persist DB Verification (`SYNC-004`):**
   - Before marking `Repository.sync_status = SYNCED`, both `IncrementalIndexer` and `process_sync_job` (`backend/app/services/sync_worker.py`) verify persisted DB `COUNT(code_chunks) > 0` whenever indexable files exist (`indexable_files_count > 0 or len(existing_files) > 0`), failing the job if 0 chunks were persisted.

---

## 7. Zero-Chunk `SYNCED` Detection & Idempotent Recovery Runbook (`SYNC-003`)

### 7.1 Read-Only Detection Query
Implemented via `detect_zero_chunk_synced_repositories(db)` (`backend/app/repositories/repository_repository.py`) and `ZERO_CHUNK_SYNCED_REPOS_SQL` (`backend/scripts/recover_zero_chunk_repos.py`):

```sql
SELECT
    r.id AS repository_id, r.user_id, r.owner, r.name, r.sync_status,
    r.file_count AS stored_file_count, r.chunk_count AS stored_chunk_count,
    COUNT(DISTINCT rf.id) AS actual_file_count, COUNT(cc.id) AS actual_chunk_count,
    r.last_indexed_commit_sha, r.last_synced_at
FROM repositories r
JOIN repository_files rf ON rf.repository_id = r.id
LEFT JOIN code_chunks cc ON cc.repository_id = r.id
WHERE r.sync_status = 'SYNCED'
GROUP BY r.id
HAVING COUNT(DISTINCT rf.id) > 0 AND COUNT(cc.id) = 0
ORDER BY r.created_at ASC, r.id ASC;
```

### 7.2 Idempotent Bounded-Rate Recovery CLI
- **Dry-run (default, zero mutations):**
  ```bash
  PYTHONPATH=backend:. .venv/bin/python backend/scripts/recover_zero_chunk_repos.py --dry-run
  ```
- **Bounded-rate execution:**
  ```bash
  PYTHONPATH=backend:. .venv/bin/python backend/scripts/recover_zero_chunk_repos.py --execute --limit 10 --delay-seconds 2.0
  ```
- **Safety Guarantees:** Refreshes live repository counts (`refresh_repository_counts`) before deciding, enqueues `force=True` jobs through `RepositorySyncService.request_sync`, skips if counts already healed or repository is actively syncing, and **never** deletes repository metadata or user data.

---

## 8. Canonical `IndexReadiness` Contract (`SYNC-005`)

Defined in `backend/app/services/index_readiness.py` (`IndexReadiness`, `IndexReadinessReport`, `compute_index_readiness`, `get_repository_index_readiness`, `get_repository_index_readiness_async`) and exposed on `RepositoryResponse` (`index_status`, `index_readiness_reason` in `backend/app/schemas/repository.py`):

| `IndexReadiness` State | Exact Derivation Rule | Meaning & UI / AI Behavior |
|---|---|---|
| **`READY`** | `sync_status == SYNCED` and `file_count > 0` and `chunk_count > 0` (and `files_with_chunks_count == file_count` when known) | Index complete and searchable. UI shows Ready. |
| **`EMPTY`** | `sync_status == SYNCED` and (`file_count == 0` or `chunk_count == 0`) | Sync finished without persisted chunks (requires forced re-sync if `file_count > 0`). UI shows Empty / Re-index (`force: true`). |
| **`PARTIAL`** | `chunk_count > 0` and (`sync_status in (SYNCING, FAILED, NOT_SYNCED)` or `files_with_chunks_count < file_count`) | Partial chunks exist and are searchable while sync is incomplete or in progress. |
| **`NOT_INDEXED`** | `sync_status in (NOT_SYNCED, SYNCING)` and `chunk_count == 0` | No searchable chunks yet (never synced or initial sync running). |
| **`FAILED`** | `sync_status == FAILED` and `chunk_count == 0` | Sync failed with zero searchable chunks. |

`sync_status` remains preserved for backward compatibility; AI consumers and frontend components (`RepositoryCard.tsx`, `StudioSubNav.tsx`, `useRepositories.ts`) use `index_status` rather than treating `SYNCED` as equivalent to `READY`.

---

## 9. Embedded Worker Lifecycle, Cancellation, Lease Recovery & Queue Deduplication (`SYNC-001`, `SYNC-006`, `SYNC-007`)

1. **Graceful Cancellation (`SYNC-006`):**
   - `process_sync_job` explicitly catches `asyncio.CancelledError` (`BaseException`), resets `job.status = QUEUED` (`stage = 'QUEUED'`) when `attempt_count < max_retries` (or `FAILED` when exhausted), updates `repo.sync_status` safely, releases Redis lock and lease in `finally`, and **re-raises** `CancelledError` so shutdown never hangs or leaves repos stuck `SYNCING`.
2. **Dedicated Lease-Expiry Sweep (`SYNC-006`):**
   - Dequeued items in `sync_jobs:processing` include `claimed_at`, paired with `sync_job:lease:{job_id}` (TTL `60s`, renewed every `15s` by `_heartbeat_lease`).
   - `_periodic_sweep_loop` runs on an independent background task every `<= 30s` (`min(30, lease_ttl/2)`) so long-running jobs do not block recovery of crashed workers' expired leases within `<= 2x` lease TTL (`<= 120s`).
   - `recover_stale_processing_jobs` resets `job.status = QUEUED` (`stage = 'QUEUED'`) before re-pushing to `sync_jobs` (or dead-letters + marks `FAILED` when retries are exhausted).
3. **Lock-Before-Claim, Terminal Rejection & Startup Deduplication (`SYNC-007`):**
   - `process_sync_job` acquires `sync_lock:repo:{id}` and initial lease **before** the atomic conditional DB claim (`UPDATE sync_jobs SET status='RUNNING' WHERE id=:id AND status='QUEUED'`), so `RepositoryBusyError` keeps the job `QUEUED`.
   - Terminal (`COMPLETED`, exhausted `FAILED`, `"Superseded%"`) or already-running jobs yield 0 updated rows and are acked cleanly without mutating `Repository.sync_status`. (`MagicMock` DB sessions lacking an integer `rowcount` fall back safely to status checks.)
   - `sync_worker_loop` startup re-enqueue inspects `_collect_existing_redis_job_ids(redis)` (`sync_jobs` + `sync_jobs:processing`) to avoid duplicate Redis entries.
4. **Release Parity (`SYNC-001`):**
   - `Settings.app_commit_sha` resolves `APP_COMMIT_SHA` -> `GITHUB_SHA` -> `.commit_sha`.
   - CI stamps `.commit_sha` into the `python-app` artifact and sets `APP_COMMIT_SHA` + `DISABLE_EMBEDDED_SYNC_WORKER=false`; `startup.sh` exports `APP_COMMIT_SHA` from `.commit_sha` if unset and logs `commit=${APP_COMMIT_SHA:-unknown}`.

---

## 10. Atomic Sync Request Sequencing & Queue-Routed Push Webhooks (`SYNC-008`, `SYNC-009`)

1. **Atomic `request_sync` (`SYNC-008`):**
   - `RepositoryRepository.create_sync_job_and_mark_syncing` inserts the `SyncJob(status=QUEUED, commit_sha=target_commit_sha)` and transitions `Repository.sync_status = SYNCING` in a single DB commit **before** `RedisSyncJobQueue.enqueue` runs.
   - If `queue.enqueue` raises, `_fail_job` compensates by marking the job and repository `FAILED` and raising `APIError(503)`—preventing a fast worker from having its `SYNCED` status overwritten back to `SYNCING`.
   - `_uses_unpatched_repository_layer` preserves compatibility with unit-test repository mocks/doubles.
2. **Queue-Routed Push Webhooks (`SYNC-009`):**
   - `PushEventHandler.handle` (`backend/app/services/webhook_handlers.py`) validates branch, `auto_sync_enabled`, and stale-commit protection, then enqueues a normal `SyncJob` (with `target_commit_sha=after_sha`) via `RepositorySyncService` + `RedisSyncJobQueue(get_redis())`, mapping `APIError(503)` to `RetryableWebhookError`.
   - Inline `process_sync_job(...)` execution and duplicate terminal `SYNCED` writes inside `PushEventHandler` were removed, preserving the single-App-Service embedded worker as the sole sync executor.

---

## 11. Worker & API Observability (`/api/v1/health/live`, `/api/v1/health/ready`) (`SYNC-002`)

- **Liveness (`/api/v1/health` & `/api/v1/health/live`):** Returns `LiveHealthResponse(status="ok", version=..., commit_sha=settings.app_commit_sha)`.
- **Heartbeat Payload (`worker:heartbeat:{worker_id}`):** Emitted by `_worker_heartbeat_loop` (`backend/app/workers/sync_worker.py`) with `worker_id`, `commit_sha`, `app_version`, `state` (`idle | processing`), `current_job_id`, `current_repo_id`, `stage`, `job_started_at`, `last_heartbeat`, and `ttl_seconds`.
- **Readiness (`/api/v1/health/ready` -> `OperationalReadinessMetrics`):**
  - `app_commit_sha` and `worker_versions` (detects API vs. worker release skew)
  - `sync_worker_heartbeat_age_s` and `active_workers: list[WorkerHeartbeatSummary]` (including `current_job_id`, `stage`, `job_age_s`)
  - `queue_depth` (`sync_jobs`), `processing_depth` (`sync_jobs:processing`), `dead_letter_depth` (`sync_jobs:dead_letter`), `oldest_running_job_age_s`, `webhook_backlog`
  - **Liveness vs. Progress:** `worker_liveness_ok` (`heartbeat_age_s <= lease_ttl`) is tracked separately from `worker_progress_ok` (False if `oldest_running_job_age_s > sync_job_timeout_seconds`, or if `not worker_liveness_ok` while `queue_depth > 0` or `processing_depth > 0`). Heartbeat discovery prefers non-blocking Redis `scan_iter(match="worker:heartbeat:*", count=100)` with a safe `keys()` fallback for test doubles.
  - `scanner_availability` and `sandbox_backend_ok`.

---

## 12. Shared `SourceResolver`, GitHub Token Caching, Per-Tool Deadlines & Session Isolation (`SYNC-011`, `SYNC-012`, `SYNC-018`)

- **`SourceResolver.read(...)` (`backend/app/services/source_resolver.py`):**
  - Enforces fail-closed ownership (`Repository.id == repository_id AND Repository.user_id == user_id`, returning `status="unauthorized"` otherwise).
  - Validates paths (`require_safe_repo_path` -> `invalid_path`) and resolves exact / repo-prefixed / unique suffix paths (`ambiguous_path` with `ambiguity_candidates` when >1 match).
  - Reads `CodeChunk` records first (`provenance="db_chunk"`), supports partial `[start_line..end_line]` slicing and bounds checks (`line_range_out_of_bounds`).
  - Falls back to `GitHubSourceService.get_file_content` + `SourceRevisionCache` (`provenance="github_fallback"`), detecting binary files (`binary_file`), auth errors (`github_auth_failed`), missing files (`file_not_found`), and timeouts (`timeout`), always redacting secrets via `redact()`.
- **Installation Token Caching (`SYNC-011`):**
  - `GitHubClient.get_installation_token` (`backend/app/integrations/github/client.py`) implements a single-flight (`_get_token_flight_lock`) in-memory TTL cache (~55m TTL) so repeated fallback reads do not re-mint RS256 JWTs and hit `POST /access_tokens` on every call.
- **Per-Tool Deadlines (`SYNC-011`):**
  - `ToolExecutor` (`backend/ai/agent/tool_executor.py`) configures `agent_tool_timeout_seconds` (`5.0s`) for DB/search tools and `agent_github_tool_timeout_seconds` (`12.0s`) for GitHub-fallback-capable tools (`read_file_range`, `get_symbol`).
- **Session Isolation (`SYNC-018`):**
  - On non-SQLite/non-mock DBs, `SourceResolver` and `backend/ai/agent/db.py` isolate blocking sync SQLAlchemy queries inside short-lived `SessionLocal()` instances within `asyncio.to_thread`, preventing `asyncio.wait_for` timeouts from leaving background threads mutating a shared request `Session`.

---

## 13. AI Consumers Migration, No-Evidence Error Classification & Grounding (`SYNC-010`, `SYNC-012`, `SYNC-019`)

All 7 AI consumers now share `SourceResolver` and `IndexReadiness`:
1. **Explorer** (`backend/app/api/v1/repositories.py`) -> `SourceResolver.read(...)`.
2. **Normal Chat** (`backend/app/api/v1/chat.py`, `backend/ai/pipeline.py`) -> forwards optional `user_id`, uses `compute_index_readiness` + `SourceResolver` fallback for referenced files.
3. **Agent Chat** (`backend/ai/agent/tools/_source_resolution.py`, `read_file_range.py`, `get_symbol.py`, `orchestrator.py`) -> delegates to `SourceResolver`, surfaces `timeout`/`retrieval_error` explicitly.
4. **Bug Hunter** (`backend/app/services/bug_detection_orchestrator.py`, `backend/app/api/v1/analysis/bugs.py`) -> `resolve_bug_target_and_build_context_async` via `SourceResolver`.
5. **Explain** (`backend/app/services/explanation_orchestrator.py`, `backend/app/api/v1/analysis/explain.py`) -> `resolve_target_and_build_context_async` via `SourceResolver`; fails cleanly with `APIError` on real DBs when source is unavailable.
6. **Test Studio** (`backend/app/services/test_generation_orchestrator.py`, `backend/app/api/v1/analysis/tests.py`) -> `resolve_target_and_build_context_async` + `detect_repository_test_framework_async` via `SourceResolver` (for target files, manifests, `conftest.py`, and sample tests).
7. **Code Review** (`backend/app/services/code_review_orchestrator.py`, `backend/app/api/v1/analysis/review.py`) -> `resolve_review_target_and_build_context` via `SourceResolver`.

**No-Evidence Classification (`SYNC-010`):**
- `RAGPipeline._build_no_evidence_answer` (`backend/ai/pipeline.py`) evaluates explicit tool failures (`file_not_found`, `ambiguous_path`, `line_range_out_of_bounds`, `binary_file`, `timeout`, `github_auth_failed`, `github_fallback_unavailable`, `github_retrieval_failed`, `retrieval_error`, `chunks_missing`) **ahead of** generic index-readiness messages, suggesting only verified close-match filenames from `related_files` without inventing names or code details.

---

## 14. Bug Hunter `INSUFFICIENT_CONTEXT`, Frontend Clean-Scan Gating & Production Scanner/Sandbox Readiness (`SYNC-013`, `SYNC-014`, `SYNC-015`)

### 14.1 Bug Hunter `INSUFFICIENT_CONTEXT` (`SYNC-013`)
- `AnalysisStatus` (`backend/app/schemas/analysis.py`) and `AnalysisRunStatus` (`backend/app/models/analysis_run.py`) define `"INSUFFICIENT_CONTEXT"`.
- In `bugs.py`, when `not (resolved.code_content or "").strip()` (even after `SourceResolver` fallback), Bug Hunter short-circuits **before** invoking `bug_detection_service` (0 LLM calls) and **before** static scanners, returning `status="INSUFFICIENT_CONTEXT"`, `source_analyzed=False`, `source_provenance=resolved.source_provenance`, `analyzers_run=[]`, `scanner_notes=[]`, and actionable `missing_context` reasons.
- `AnalysisCoreMixin.create_run` (`core.py`) sets `completed_at` for `INSUFFICIENT_CONTEXT`, and `BugScanRunMixin` (`bug_scans.py`) preserves `error_message` and reconstitutes `source_analyzed`, `source_provenance`, `analyzers_run`, and `scanner_notes` on reopen.

### 14.2 Frontend Clean-Scan Gating (`SYNC-014`)
- `frontend/src/types/analysis.ts` and `frontend/src/components/explorer/BugScannerView.tsx` gate `"Clean Scan: No Bugs Detected"` strictly on:
  `result.status === 'COMPLETED' && result.source_analyzed !== false && result.source_provenance !== 'none' && !hasMissingSourceMarker && findings.length === 0 && (result.total_findings ?? 0) === 0`.
- `INSUFFICIENT_CONTEXT` (or `COMPLETED` with `source_analyzed=false` / `source_provenance='none'` / missing-source markers and zero findings) renders **"Analysis Incomplete — Source Unavailable"** with `missing_context` guidance; `FAILED`/`CANCELLED` renders **"Analysis Failed"**; Clean Scan badges render `result.analyzers_run` dynamically and display advisory `result.scanner_notes` separately.

### 14.3 Production Scanner & Sandbox Readiness (`SYNC-015`)
- **Why `backend/requirements.txt` keeps dev/CI scanners (`ruff`, `bandit`, `pytest`, `pip-audit`) out:**
  - `backend/tests/test_cicd_and_dockerfile.py::TestDockerfileAndDependencyHardening::test_production_requirements_exclude_dev_and_scanner_tools` (Issue #216) enforces `prod_pkgs.isdisjoint({"pytest", "pytest-asyncio", "pytest-cov", "respx", "responses", "ruff", "bandit", "pip-audit"})` to keep the production container/Oryx deployment minimal, attack-surface-reduced, and compatible with zero-budget Azure B2 memory/build constraints. Those tools remain in `backend/requirements-dev.txt` for CI gates.
- **Honest Runtime Scanner Reporting:**
  - `/api/v1/health/ready` runs `_collect_scanner_availability()` via `asyncio.to_thread` using `_probe_scanner_runtime(tool)` (bounded 2.0s subprocess execution with a 60s cache in production, automatically bypassed if test monkeypatches `subprocess.run` or `shutil.which`). For `ruff` and `bandit`, it executes `[cmd_path, "--version"]` if on `PATH` or `[sys.executable, "-m", tool, "--version"]` (matching `StaticReviewer`); for `semgrep` and `gitleaks`, it requires `shutil.which(tool)` and `[cmd_path, "--version"]` exit code `0`. Purely importable or broken Python modules without working CLI execution are reported as `False` (`importlib.util.find_spec` is never used).
  - `BugCandidateDiscoveryService.analyzers_run(...)` (`backend/app/services/bug_candidate_discovery.py`) reports only the engines that actually executed (`StaticBugScanner`, `TaintAnalyzer`, `MultiLangSecurityScanner` when language/file applies, `Semgrep` **only** when `semgrep_runner.is_available()`, `GitleaksCLI` vs `GitleaksBuiltin`, `OSVScanner` vs `OSVBuiltin` for dependency manifests, `ConfigSecurityScanner`, and `ChangeRiskAnalyzer` in `change`/`deep` mode), while `scanner_availability_notes` explains skipped external CLIs clearly.
- **Fail-Closed Sandbox Security:**
  - `_sandbox_backend_ready` (`health.py`) fails closed (`sandbox_backend_ok=False`, `status="degraded"`) when `SANDBOX_BACKEND=container` has no Docker daemon (standard on Azure App Service B2) or `SANDBOX_BACKEND=runner` lacks a healthy remote runner.
  - `SANDBOX_BACKEND=local` remains **strictly forbidden** in `APP_ENV=production` (`Settings.validate_production_security` and `SandboxFactory.get_backend`).

---

## 15. Complete Modified & Created Files Inventory

### 15.1 Modified Tracked Files (52)

| File Path | Subsystem | Responsibility / Change Summary |
|---|---|---|
| `.github/workflows/main_ai-powered-dev-platform-api.yml` | CI / Deploy | Stamps `.commit_sha`, enforces `APP_COMMIT_SHA`, `DISABLE_EMBEDDED_SYNC_WORKER=false`, `SANDBOX_BACKEND=container` on `ai-powered-dev-platform-api`. |
| `startup.sh` | Startup | Exports `APP_COMMIT_SHA` from `.commit_sha` if unset and logs `commit=${APP_COMMIT_SHA:-unknown}` before launching Uvicorn. |
| `backend/app/core/config.py` | Config | Resolves `app_commit_sha`; adds/validates `embedding_*` retry/circuit bounds and `agent_github_tool_timeout_seconds`; removes dead lines. |
| `backend/app/core/lifespan.py` | Lifecycle | Wires `generate_worker_id()` and `sync_worker_stop_event` into `sync_worker_loop`; coordinates clean task shutdown. |
| `backend/ai/embeddings/client.py` | Embeddings | Adds `CircuitState`, `EmbeddingCircuitBreaker`, and retryable/status metadata on `EmbeddingError` subclasses. |
| `backend/ai/embeddings/gemini_provider.py` | Embeddings | Per-attempt rate-limiter acquisition (`handles_rate_limiting`), `Retry-After` parsing, full-jitter exponential backoff, key cooldown rotation, circuit breaker, structured redacted logs. |
| `backend/ai/embeddings/local_provider.py` | Embeddings | Adds `evaluate_local_embedding_candidate()` documenting BGE-small (`384 != 768`) vs. optional `CodeRankEmbedProvider` (`allow_local_embeddings=False`). |
| `backend/ai/embeddings/rate_limiter.py` | Embeddings | Supports `max_wait_total` and raises `EmbeddingRateLimitExceededError` without oversleeping. |
| `backend/ai/embeddings/service.py` | Embeddings | Respects `provider.handles_rate_limiting` to avoid double RPM acquisition; attaches rate limiter into `GeminiEmbeddingProvider`. |
| `backend/indexer/incremental.py` | Indexer | Fails closed on real-DB chunk inspection failure (`SYNC-004`), forbids `[0.0] * dim` fallback (`SYNC-017`), verifies `COUNT(code_chunks) > 0` before `SYNCED`. |
| `backend/app/repositories/repository_repository.py` | Repository DB | Adds `create_sync_job_and_mark_syncing` (`SYNC-008`), `count_persisted_chunks`, `commit` option on `refresh_repository_counts`, and `detect_zero_chunk_synced_repositories` (`SYNC-003`). |
| `backend/app/services/repository_sync.py` | Sync Dispatch | Uses atomic `create_sync_job_and_mark_syncing` with 503 failure compensation; preserves `target_commit_sha` and 2-arg queue double compatibility. |
| `backend/app/services/sync_worker.py` | Sync Worker | `CancelledError` cleanup + re-raise, `claimed_at` stamp + `_periodic_sweep_loop` (`SYNC-006`), lock-before-claim + atomic `WHERE status='QUEUED'` claim + terminal rejection + startup dedupe (`SYNC-007`), live chunk count guard (`SYNC-003`/`SYNC-004`). |
| `backend/app/services/webhook_handlers.py` | Webhooks | Routes `PushEventHandler.handle` through `RepositorySyncService.request_sync` + `RedisSyncJobQueue` (`SYNC-009`), mapping `APIError(503)` to `RetryableWebhookError`. |
| `backend/app/workers/sync_worker.py` | Worker Heartbeat | Emits `commit_sha`, `app_version`, `state`, `current_job_id`, `current_repo_id`, `stage`, and `job_started_at` in `worker:heartbeat:{id}`. |
| `backend/app/schemas/health.py` | Health Schemas | Adds `LiveHealthResponse.commit_sha`, `WorkerHeartbeatSummary`, and worker/queue/scanner fields on `OperationalReadinessMetrics`. |
| `backend/app/schemas/repository.py` | Repo Schemas | Exposes `index_status` (`READY` \| `EMPTY` \| `PARTIAL` \| `NOT_INDEXED` \| `FAILED`) and `index_readiness_reason` on `RepositoryResponse`. |
| `backend/app/api/v1/health.py` | Health API | Exposes commit SHA parity, queue/processing/DLQ depths, `scan_iter` heartbeat lookup, `worker_liveness_ok` vs `worker_progress_ok`, bounded cached scanner CLI runtime probes (`_probe_scanner_runtime`), and fail-closed `_sandbox_backend_ready`. |
| `backend/app/api/v1/repositories.py` | Explorer / Repos API | Migrates `get_file_content` to `SourceResolver.read` (`X-Source-Provenance` / `X-Source-Status` headers) and populates `index_status` on `_repository_response`. |
| `backend/app/integrations/github/client.py` | GitHub Client | Adds single-flight `_installation_token_cache` (~55m TTL) + Redis token cache fallback in `get_installation_token`. |
| `backend/app/integrations/github/source_service.py` | GitHub Source | Isolates blocking sync SQLAlchemy reads via `_db_scalar_one_or_none` / `asyncio.to_thread` for non-SQLite/non-mock DBs. |
| `backend/ai/agent/db.py` | Agent DB | Isolates blocking sync DB queries into short-lived `SessionLocal()` instances inside `asyncio.to_thread` (`SYNC-018`). |
| `backend/ai/agent/orchestrator.py` | Agent Chat | Captures structured tool execution failures (`timeout`, `retrieval_error`, etc.) for accurate grounding and no-evidence answers. |
| `backend/ai/agent/tool_executor.py` | Agent Tools | Adds per-tool timeouts (`agent_github_tool_timeout_seconds=12.0` vs `5.0`) and returns explicit structured error status dicts. |
| `backend/ai/agent/tools/_source_resolution.py` | Agent Tools | Delegates `fetch_github_fallback` to shared `SourceResolver`, preserving status codes and provenance. |
| `backend/ai/agent/tools/get_symbol.py` | Agent Tools | Emits explicit `status` and `source_provenance` (`db_chunk` / `github_fallback`) and maps missing chunk fallback failures cleanly. |
| `backend/ai/agent/tools/read_file_range.py` | Agent Tools | Propagates `status="ok"` and `source_provenance` (`db_chunk` / `github_fallback`). |
| `backend/ai/pipeline.py` | Normal & Agent Chat | Integrates `SourceResolver` fallback (`user_id` forwarding), `compute_index_readiness`, prioritized tool-error classification in `_build_no_evidence_answer`, and verified `related_files` suggestions. |
| `backend/app/api/v1/chat.py` | Chat API | Forwards `user_id` to `RAGPipeline.chat`/`chat_stream` and cleans up unused imports/exceptions. |
| `backend/app/models/analysis_run.py` | Analysis Model | Adds `AnalysisRunStatus.INSUFFICIENT_CONTEXT`. |
| `backend/app/repositories/analysis/bug_scans.py` | Bug Scan Repo | Persists and reconstitutes `INSUFFICIENT_CONTEXT`, `source_analyzed`, `source_provenance`, `analyzers_run`, `scanner_notes`, and `error_message`. |
| `backend/app/repositories/analysis/core.py` | Analysis Repo | Sets `completed_at` for terminal `INSUFFICIENT_CONTEXT` runs. |
| `backend/app/schemas/analysis.py` | Analysis Schemas | Adds `"INSUFFICIENT_CONTEXT"` to `AnalysisStatus` and `source_analyzed`, `source_provenance`, `analyzers_run`, `scanner_notes` to `BugDetectionResponse`. |
| `backend/app/services/bug_candidate_discovery.py` | Bug Hunter | Adds `analyzers_run()`, `scanner_availability_notes()`, and `discover_candidates_with_metadata()`. |
| `backend/app/services/bug_detection_orchestrator.py` | Bug Hunter | Adds `resolve_bug_target_and_build_context_async()` backed by `SourceResolver` with `source_provenance`/`source_resolution_status`/`source_error_message`. |
| `backend/app/api/v1/analysis/bugs.py` | Bug Hunter API | Short-circuits to `INSUFFICIENT_CONTEXT` (0 LLM calls, 0 static scanner calls) when source is empty; populates `analyzers_run` & `scanner_notes`. |
| `backend/app/services/explanation_orchestrator.py` | Explain Service | Adds `resolve_target_and_build_context_async()` backed by `SourceResolver`; fails cleanly on missing real-DB source before LLM invocation. |
| `backend/app/api/v1/analysis/explain.py` | Explain API | Switches to `resolve_target_and_build_context_async(..., user_id=..., github_source_service=...)`. |
| `backend/app/services/test_generation_orchestrator.py` | Test Studio | Adds `detect_repository_test_framework_async()` via `SourceResolver` (target, manifests, `conftest.py`, sample tests) and fallback grounding. |
| `backend/app/api/v1/analysis/tests.py` | Test Studio API | Switches to `resolve_target_and_build_context_async` and `detect_repository_test_framework_async`. |
| `backend/app/services/code_review_orchestrator.py` | Code Review | Integrates `SourceResolver` into `resolve_review_target_and_build_context()` with GitHub fallback for non-indexed diff/file targets. |
| `backend/tests/test_code_review.py` | Tests | Seeds `CodeChunk` rows in existing review persistence tests & cleans unused imports. |
| `backend/tests/test_durable_webhook_automation.py` | Tests | Updates push webhook test for queue-routed `push_sync_queued` behavior (`SYNC-009`) & cleans unused imports. |
| `backend/tests/test_phase3_performance_benchmarks.py` | Tests | Captures `asyncio.sleep` to verify anti-retry-storm jittered backoff (`0.5s–1.0s`), key rotation, and fast overhead (`< 0.25s`). |
| `backend/tests/test_test_generation_feature.py` | Tests | Seeds `CodeChunk` rows in test-generation tests & cleans unused imports. |
| `backend/tests/test_week2_acceptance.py` | Tests | Seeds `CodeChunk` rows in acceptance tests & cleans unused imports. |
| `frontend/src/components/explorer/BugScannerView.tsx` | Frontend Bug UI | Gates Clean Scan on `COMPLETED` + `source_analyzed !== false` + `source_provenance !== 'none'` + `!hasMissingSourceMarker` + 0 findings; renders `INSUFFICIENT_CONTEXT` / `FAILED` states & `analyzers_run`. |
| `frontend/src/components/shared/RepositoryCard.tsx` | Frontend Repo UI | Displays `index_status` readiness pill (`Ready`, `Empty`, `Partial`, `Failed`, `Not Indexed`) & forced re-sync CTA. |
| `frontend/src/components/studios/StudioSubNav.tsx` | Frontend Nav | Surfaces `index_status` readiness indicator across repository AI studios. |
| `frontend/src/hooks/useRepositories.ts` | Frontend Hooks | Derives and updates `index_status` cleanly during optimistic/SSE sync updates. |
| `frontend/src/types/analysis.ts` | Frontend Types | Adds `INSUFFICIENT_CONTEXT`, `source_analyzed`, `source_provenance`, `analyzers_run`, `scanner_notes`, `error_message`. |
| `frontend/src/types/api.ts` | Frontend Types | Adds `IndexReadinessStatus`, `index_status`, and `index_readiness_reason` on `Repository`. |

### 15.2 Newly Created Files (18)

| File Path | Purpose |
|---|---|
| `backend/app/services/index_readiness.py` | Canonical `IndexReadiness` enum, `IndexReadinessReport`, `compute_index_readiness`, `get_repository_index_readiness`, `get_repository_index_readiness_async`. |
| `backend/app/services/source_resolver.py` | Shared authorization-enforcing `SourceResolver` (`read`, `resolve_path_metadata`) with DB-first + GitHub fallback + isolated sessions. |
| `backend/scripts/recover_zero_chunk_repos.py` | Read-only SQL query + safe idempotent bounded-rate CLI recovery (`--dry-run` default, `--execute`) for zero-chunk `SYNCED` repos. |
| `Docs/INDEXING_RELIABILITY_IMPLEMENTATION.md` | Complete architecture, root-cause, implementation, testing, deployment, rollback, and operations guide. |
| `backend/tests/test_gemini_rate_limiting_reliability.py` | Regression tests for Gemini per-attempt rate limiting, `Retry-After`, jitter, key cooldown, circuit breaker, and local embedding isolation. |
| `backend/tests/test_index_readiness_and_integrity.py` | Regression tests for `should_reindex`, inspection fail-closed, zero-vector prohibition, final DB verification, and 5 `IndexReadiness` states. |
| `backend/tests/test_zero_chunk_recovery.py` | Regression tests for zero-chunk `SYNCED` SQL detection and idempotent `--dry-run` / `--execute` recovery. |
| `backend/tests/test_worker_lifecycle_reliability.py` | Regression tests for `CancelledError` handling, lease expiry reclaim `<= 2x` TTL, atomic claim, startup dedupe, and atomic `request_sync`. |
| `backend/tests/test_webhook_queue_routing.py` | Regression tests for queue-routed `PushEventHandler`, commit SHA propagation, and 503 -> `RetryableWebhookError`. |
| `backend/tests/test_health_observability.py` | Regression tests for `/health/live`, `/health/ready`, worker commit parity, heartbeat state, queue depths, and stalled progress detection. |
| `backend/tests/test_source_resolver.py` | Regression tests for `SourceResolver` (DB hit, GitHub fallback, range slicing, 404/ambiguous/binary/bounds/auth denial, isolated sessions). |
| `backend/tests/test_github_fallback_timing.py` | Regression tests for `GitHubClient.get_installation_token` caching and per-tool GitHub timeout vs. DB timeout. |
| `backend/tests/test_no_evidence_and_grounding.py` | Regression tests for `RAGPipeline._build_no_evidence_answer` error classification and verified `related_files` suggestions. |
| `backend/tests/test_bug_hunter_insufficient_context.py` | Regression tests for Bug Hunter `INSUFFICIENT_CONTEXT` short-circuit (0 LLM/static calls), persistence/reopen, and `scanner_notes` separation. |
| `backend/tests/test_ai_consumers_source_resolver.py` | Regression tests verifying all 7 AI consumers use `SourceResolver` and handle GitHub fallback / missing source safely. |
| `backend/tests/test_scanner_sandbox_readiness.py` | Regression tests for `BugCandidateDiscoveryService.analyzers_run`, `/health/ready` runtime scanner & sandbox checks, `StaticReviewer`, and `startup.sh`. |
| `frontend/src/test/BugScannerView.test.tsx` | Vitest tests for `BugScannerView` Clean Scan gating, `INSUFFICIENT_CONTEXT`, `source_analyzed=false`, `source_provenance='none'`, `FAILED`/`CANCELLED`, and `analyzers_run`. |
| `frontend/src/test/IndexReadiness.test.tsx` | Vitest tests for `RepositoryCard` and `StudioSubNav` `IndexReadiness` badges and re-sync actions. |

---

## 16. Key Functions & Methods Changed

- **Embeddings (`backend/ai/embeddings/`):** `GeminiEmbeddingProvider._acquire_rate_limit`, `_compute_retry_delay`, `_next_key`, `_mark_key_cooldown`, `_embed_batch_direct`, `handles_rate_limiting`; `EmbeddingCircuitBreaker.{before_call,record_success,record_failure,release_probe}`; `EmbeddingService._run_batched_embedding`; `evaluate_local_embedding_candidate()`.
- **Indexing & Integrity (`backend/indexer/incremental.py`, `backend/app/services/index_readiness.py`, `backend/scripts/recover_zero_chunk_repos.py`):** `IncrementalIndexer._run_sync` (inspection fail-closed, zero-vector guard, post-persist `COUNT(code_chunks) > 0` check); `compute_index_readiness`, `get_repository_index_readiness`, `get_repository_index_readiness_async`; `detect_zero_chunk_synced_repositories`, `run_recovery`.
- **Worker, Queue, Webhooks & Health (`backend/app/services/`, `backend/app/workers/`, `backend/app/api/v1/health.py`):** `RepositoryRepository.create_sync_job_and_mark_syncing`, `count_persisted_chunks`; `RepositorySyncService.request_sync`; `process_sync_job` (live chunk check, lock-before-claim, atomic `WHERE status='QUEUED'`, `CancelledError` reset + re-raise), `_periodic_sweep_loop`, `recover_stale_processing_jobs`, `_collect_existing_redis_job_ids`, `sync_worker_loop`; `PushEventHandler.handle`; `_worker_heartbeat_loop`; `_probe_scanner_runtime`, `_collect_scanner_availability`, `_collect_worker_heartbeat_keys`, `health_liveness`, `health_readiness`.
- **Source Resolution & AI Consumers:** `SourceResolver.{read,resolve_path_metadata}`; `GitHubClient.get_installation_token`; `run_db_query` (`ai/agent/db.py`); `ToolExecutor.execute`; `fetch_github_fallback`; `RAGPipeline.{chat,chat_stream,_prepare_chat,_build_no_evidence_answer}`; `resolve_bug_target_and_build_context_async`, `_execute_detect_bugs_pipeline`, `BugCandidateDiscoveryService.{analyzers_run,scanner_availability_notes,discover_candidates_with_metadata}`, `BugScanRunMixin.{save_bug_scan_run,reopen_bug_scan}`; `resolve_target_and_build_context_async`; `detect_repository_test_framework_async`; `resolve_review_target_and_build_context`; `get_file_content` & `_repository_response`; `BugScannerView` (`isInsufficientContext`, `isCleanScan`).

---

## 17. Database Changes, Schema Compatibility & Migrations

- **Current Alembic Head:** `p4d5e6f7a8b9` (verified single head via `alembic heads`; no branching or schema drift).
- **Schema DDL Migrations Required:** **None.**
  - `analysis_runs.status` is already `String(32)` in PostgreSQL, so `AnalysisRunStatus.INSUFFICIENT_CONTEXT = "INSUFFICIENT_CONTEXT"` (20 chars) persists natively without an `ALTER TYPE` migration.
  - `code_chunks.embedding` stays `Vector(768)` (`gemini-embedding-001`); incompatible 384-dim BGE-small vectors are never inserted, and `CodeRankEmbedProvider` remains disabled by default and profile-isolated.
  - `repositories.sync_status` remains preserved for backward compatibility while `IndexReadiness` is computed from `sync_status`, `file_count`, `chunk_count`, and live chunk coverage.
- **Operational SQL Queries:** Read-only `ZERO_CHUNK_SYNCED_REPOS_SQL` (Section 7.1) identifies historical `SYNCED` repositories with `repository_files > 0` and `code_chunks = 0` for dry-run / bounded-rate queue recovery.

---

## 18. Environment Variables Added / Changed

| Variable | Default | Validation / Bounds | Purpose |
|---|---|---|---|
| `APP_COMMIT_SHA` | `None` -> `.commit_sha` / `GITHUB_SHA` / `"unknown"` | Non-empty string if set | Exposes deployed release commit SHA on `/health/live`, `/health/ready`, and worker heartbeats. |
| `DISABLE_EMBEDDED_SYNC_WORKER` | `false` (dev) / `true` if unset in prod (`false` set in Azure & CI) | Boolean | Enables embedded `sync_worker_loop` inside the single Azure App Service (`SERVICE_ROLE=api`). |
| `EMBEDDING_BATCH_SIZE` | `100` | `> 0` | Max texts per Gemini `batchEmbedContents` request. |
| `EMBEDDING_MAX_RETRIES` | `4` | `1..5` | Bounded retry attempts per embedding sub-batch. |
| `EMBEDDING_MAX_RETRY_DELAY_SECONDS` | `30.0` | `> 0` | Upper bound clamping `Retry-After` and exponential backoff. |
| `EMBEDDING_CIRCUIT_FAILURE_THRESHOLD` | `5` | `>= 1` | Consecutive provider/retryable failures to open `EmbeddingCircuitBreaker`. |
| `EMBEDDING_CIRCUIT_COOLDOWN_SECONDS` | `45.0` | `> 0` | Open-circuit cooldown before allowing one `HALF_OPEN` probe. |
| `AGENT_GITHUB_TOOL_TIMEOUT_SECONDS` | `12.0` | `> 0` | Per-tool deadline for GitHub-fallback-capable Agent Chat tools (`read_file_range`, `get_symbol`). |
| `ALLOW_LOCAL_EMBEDDINGS` | `false` | Boolean | Keeps `CodeRankEmbed` disabled by default on memory-constrained Azure B2. |

---

## 19. Phase 9 Regression Test Suite, Executed Commands & Results

### 19.1 Regression Matrix

| Milestone | Regression Test File(s) | Key Invariants Verified |
|---|---|---|
| **M1** | `backend/tests/test_gemini_rate_limiting_reliability.py` | Per-attempt `rate_limiter.acquire` across retries; `Retry-After` & jittered backoff; `EmbeddingCircuitBreaker`; multi-key cooldown; partial failure fails closed; `CodeRankEmbedProvider` disabled by default. |
| **M2** | `backend/tests/test_index_readiness_and_integrity.py`, `backend/tests/test_zero_chunk_recovery.py` | `should_reindex` integrity; inspection failure never produces `SYNCED` with 0 chunks; zero-vector forbidden when `embedding_service` present; 5 `IndexReadiness` states; `--dry-run` vs `--execute` recovery. |
| **M3** | `backend/tests/test_worker_lifecycle_reliability.py`, `backend/tests/test_webhook_queue_routing.py`, `backend/tests/test_health_observability.py`, `backend/tests/test_durable_webhook_automation.py` | `CancelledError` propagation + DB reset; lease recovery `<= 2x` TTL; atomic claim & startup dedupe; atomic `request_sync`; queue-routed push webhooks; `/health/live` & `/health/ready` SHA/queue/liveness metrics & runtime scanner checks. |
| **M4** | `backend/tests/test_source_resolver.py`, `backend/tests/test_github_fallback_timing.py` | DB-first + `github_fallback` provenance; partial ranges; 404/ambiguous/binary/bounds/auth denial; token caching; per-tool timeout; cancelled thread session isolation. |
| **M5** | `backend/tests/test_no_evidence_and_grounding.py`, `backend/tests/test_bug_hunter_insufficient_context.py`, `backend/tests/test_ai_consumers_source_resolver.py` | Non-masked tool errors + verified filename suggestions; all 7 AI consumers using `SourceResolver`; Bug Hunter `INSUFFICIENT_CONTEXT` (0 LLM calls, persisted run). |
| **M6** | `frontend/src/test/BugScannerView.test.tsx`, `frontend/src/test/IndexReadiness.test.tsx` | Clean-scan gating across `INSUFFICIENT_CONTEXT`, `source_analyzed=false`, `source_provenance='none'`, `FAILED`, and legacy markers; dynamic `analyzers_run` badge; `RepositoryCard` & `StudioSubNav` readiness states. |
| **M7** | `backend/tests/test_scanner_sandbox_readiness.py` | `BugCandidateDiscoveryService.analyzers_run` & `scanner_availability_notes`; `/health/ready` runtime CLI probe & sandbox fail-closed checks; production prohibition of `local` sandbox; `StaticReviewer` error propagation; `requirements.txt` parity; `startup.sh` `.commit_sha`. |

### 19.2 Exact Verification Commands & Verified Results

| Suite / Check | Exact Command Executed | Result | Notes / Skipped Reasons |
|---|---|---|---|
| **Full Backend Suite** | `.venv/bin/python -m pytest backend/tests -q --tb=short` | **3,490 passed, 0 failed, 35 skipped** (82.89% coverage; 207.96s) | 35 skipped due to environment guards: Docker daemon absent locally (`skip_no_docker`), live PostgreSQL `TEST_DATABASE_URL` not configured (SQLite active for smoke/aggregate/persistence PG tests), optional `responses` package absent, or OS symlink/fixture guards. |
| **E2E Suite** | `.venv/bin/python -m pytest tests/e2e -o addopts= -q --tb=short` | **103 passed, 0 failed, 0 skipped** (53.51s) | Full pass across Tier 1–3 API & workflow tests. |
| **Frontend Lint / Types / Tests / Build** | `cd frontend && npm run lint && npx tsc -b && npm test -- --run && npm run build` | **`oxlint`: 0 errors** (5 pre-existing warnings); **`tsc -b`: 0 errors**; **Vitest: 43/43 files, 588/588 tests passed**; **Vite build: passed** | Zero failures across all unit/component suites. |
| **Backend Syntax & Ruff** | `.venv/bin/python -m compileall -q -f -x "tests/fixtures" .` & `.venv/bin/python -m ruff check backend/app backend/ai backend/agent backend/indexer backend/review backend/runner backend/sandbox backend/scanner --select E9,F63,F7,F82` | **Passed (0 errors)** | Also `0` `F401`/`F841`/`E9`/`F63`/`F7`/`F82` errors across all modified/new Python files. |
| **Security & Secrets** | `.venv/bin/python -m bandit -r backend/app --severity-level high -q`, `.venv/bin/python backend/scripts/security_gate.py --skip-db --skip-tests`, `gitleaks git --config .gitleaks.toml --log-opts="-n 20" -v` | **Passed (0 findings)** | `security_gate.py` scanned 997 commits (0 real secrets); `gitleaks` scanned recent git commits (0 leaks). |
| **Alembic Head Check** | `cd backend && ../.venv/bin/alembic heads` | **`p4d5e6f7a8b9 (head)`** | Single linear Alembic head confirmed. |

---

## 20. Step-by-Step Deployment, Rollback & Production Verification Runbook

### 20.1 Deployment Sequence (Single Azure App Service `ai-powered-dev-platform-api`)
1. **Verify Azure Portal App Settings & Platform Configuration (Section 21 below):** Ensure `SERVICE_ROLE=api`, `DISABLE_EMBEDDED_SYNC_WORKER=false`, `APP_ENV=production`, `WEBSITES_PORT=8000`, `SANDBOX_BACKEND=container`, `ALLOW_LOCAL_EMBEDDINGS=false`, `Always On = On`, `Startup Command = bash startup.sh`, and `Health check path = /api/v1/health/live`.
2. **Confirm Database Head:** Ensure production Supabase PostgreSQL is at Alembic head `p4d5e6f7a8b9` (CI `migrate-database` job or `startup.sh` when `RUN_MIGRATIONS_ON_STARTUP=true`).
3. **Merge PR & Deploy via GitHub Actions (`Build, Verify, and Deploy to Azure Web App`):**
   - Pipeline stamps `.commit_sha`, builds `python-app`, sets `APP_COMMIT_SHA` and `DISABLE_EMBEDDED_SYNC_WORKER=false`, and OneDeploys to `ai-powered-dev-platform-api`.
4. **Deploy Frontend (Vercel):** Standard automatic deploy from `main` so `BugScannerView` and `IndexReadiness` UI align with backend responses.
5. **Run Read-Only Zero-Chunk Detection First (never blindly mutate prod):**
   ```bash
   PYTHONPATH=backend:. python3 backend/scripts/recover_zero_chunk_repos.py --dry-run
   ```
   Review candidate list, then enqueue at a bounded rate if candidates exist:
   ```bash
   PYTHONPATH=backend:. python3 backend/scripts/recover_zero_chunk_repos.py --execute --limit 10 --delay-seconds 2.0
   ```

### 20.2 Rollback Instructions
1. **Immediate Worker Pause (Zero Redeploy):** Set `DISABLE_EMBEDDED_SYNC_WORKER=true` in Azure App Settings and restart `ai-powered-dev-platform-api` to halt sync job consumption immediately while keeping read/chat APIs serving.
2. **Application Rollback:** Redeploy the previous known-good release artifact from GitHub Actions (`workflow_dispatch` or `git revert` on `main`), or reset `APP_COMMIT_SHA` / `EMBEDDING_MAX_RETRIES=3` / `AGENT_GITHUB_TOOL_TIMEOUT_SECONDS=5.0` if tuning causes regressions.
3. **Database Compatibility on Rollback:** Because no destructive DDL migrations were introduced (`p4d5e6f7a8b9` unchanged), rolling back application code requires **no** `alembic downgrade`. Any persisted `INSUFFICIENT_CONTEXT` `analysis_runs` rows remain readable string statuses and do not break older schemas.
4. **Queue Hygiene:** Any jobs queued during a bad release remain safe in Redis `sync_jobs` or expire cleanly via 60s leases; re-enabling the worker (`DISABLE_EMBEDDED_SYNC_WORKER=false`) drains them safely.

### 20.3 Production Verification Checklist
- [ ] **Azure Log Stream:** Confirm `startup.sh` logs `commit=<40-char-sha>` matching the deployed PR merge commit and `sync_worker_task_started` appears without startup exceptions.
- [ ] **Liveness (`GET /api/v1/health/live`):** Returns HTTP `200`, `status="ok"`, and expected `commit_sha`.
- [ ] **Readiness (`GET /api/v1/health/ready`):**
  - `database.status == "healthy"` and `redis.status == "healthy"`
  - `operations.app_commit_sha == "<deployed_sha>"` and `operations.worker_versions == ["<deployed_sha>"]`
  - `operations.worker_liveness_ok == true` and `operations.worker_progress_ok == true`
  - `operations.sync_worker_heartbeat_age_s < 60`
  - `operations.scanner_availability` accurately reflects installed tools (typically `false` on lean Azure B2 without dev/CLI scanners) and `operations.sandbox_backend_ok == false` with `status == "degraded"` (expected on B2 without Docker daemon).
- [ ] **Repository Indexing Smoke Test:** Trigger sync on a small test repository; verify `SyncJob` transitions `QUEUED -> RUNNING -> COMPLETED`, `index_status == "READY"`, and `chunk_count > 0`.
- [ ] **AI Source Retrieval & Bug Hunter Smoke Test:**
  - Trigger Bug Hunter on a repository with missing chunks & disabled/404 target -> verify `status == "INSUFFICIENT_CONTEXT"` and UI shows `"Analysis Incomplete — Source Unavailable"` (not `"Clean Scan"`).
  - Open Explorer / Agent Chat / Explain / Test Studio on a file lacking DB chunks -> verify `github_fallback` returns actual file contents within timeout without masking errors.

### 20.4 Known Limitations & Unresolved Operational Constraints
1. **Azure B2 Docker Daemon Absence (`SANDBOX_BACKEND=container`):** Single App Service Linux B2 plans do not expose a Docker daemon, so `/api/v1/health/ready` honestly reports `sandbox_backend_ok=false` (`status="degraded"`) until an optional external `runner` VM is ever approved; Azure Health Check must stay pointed at `/api/v1/health/live`.
2. **Optional CLI Scanners Excluded from Production Image:** `ruff`, `bandit`, `semgrep`, and `gitleaks` CLIs are intentionally excluded from `backend/requirements.txt` (verified by `test_cicd_and_dockerfile.py` and B2 footprint limits); built-in Python/JS/TS analyzers run, and optional CLI skips are surfaced honestly via `scanner_notes` and `scanner_availability`.
3. **Shared GCP Project Quota:** Multiple `GEMINI_API_KEYS` belonging to the same Google Cloud project share RPM/TPM quota; key rotation + 0.5s+ jitter + `EmbeddingCircuitBreaker` prevents retry storms, though sustained project-level exhaustion still fails closed (`FAILED` job) rather than faking 0-chunk `SYNCED`.
4. **Per-Process Installation Token Cache:** In-memory cache is per-worker (`UVICORN_WORKERS=1` mitigates multi-process misses), backed by optional Redis write-through.
5. **Historical Zero-Chunk Data:** Existing `SYNCED` zero-chunk repositories in Supabase remain `EMPTY` until `backend/scripts/recover_zero_chunk_repos.py --execute` is deliberately run against production.

---

## 21. Azure Portal Manual Configuration Guide & Security / Credential Rotation Checklist

> **Important:** Apply these checks manually in Azure Portal (**App Service `ai-powered-dev-platform-api`**, Resource Group **`rg-ai-powered-dev-platform`**, India South Central). Never print, echo, or commit secret values.

### 21.1 App Settings (`Settings -> Environment variables -> App settings`)

| Setting Name | Current / Observed Value | Recommended Value | Reason | Restart Required | Expected Impact | Rollback Value |
|---|---|---|---|---|---|---|
| `APP_ENV` | `production` | `production` | Enforces production security validators, TLS Redis, and sandbox policy. | Yes | Production guards remain active. | `production` |
| `SERVICE_ROLE` | `api` | `api` | Runs API + embedded workers inside the single App Service. | Yes | Single-App-Service operation. | `api` |
| `DISABLE_EMBEDDED_SYNC_WORKER` | `false` (manual/CI) | `false` | Ensures embedded `sync_worker_loop` runs inside `ai-powered-dev-platform-api`. | Yes | Sync jobs & push webhooks process without a paid worker SKU. | `true` (pauses sync worker) |
| `APP_COMMIT_SHA` | *(unset pre-fix)* | `<40-char git commit SHA>` (auto-injected by CI) | Enables API vs. worker release SHA parity checks in `/api/v1/health/ready`. | Yes | `operations.app_commit_sha` and `worker_versions` match deployed commit. | *(unset — falls back to `.commit_sha`)* |
| `WEBSITES_PORT` / `PORT` | `8000` | `8000` | Matches `startup.sh` Uvicorn listen port. | Yes | Eliminates container port probe mismatch. | `8000` |
| `UVICORN_WORKERS` | `1` (default) | `1` | Keeps memory within Azure B2 (3.5 GB) and prevents duplicate embedded worker pools if not desired. | Yes | Stable memory footprint with reranker + worker. | `1` |
| `SANDBOX_BACKEND` | `container` | `container` | Fail-closed secure default (`local` is forbidden in prod). Note: B2 App Service lacks a Docker daemon, so `sandbox_backend_ok` stays `false` (`status="degraded"`) until an external `runner` VM/ACI is ever provisioned. | Yes | Preserves fail-closed sandbox security on zero budget. | `container` |
| `EMBEDDING_BATCH_SIZE` | `100` | `100` | Matches Gemini `batchEmbedContents` limit, minimizing RPM usage. | Yes | Optimal Gemini quota efficiency. | `100` |
| `EMBEDDING_MAX_RETRIES` | `4` | `4` | Bounds per-batch retry attempts (`1..5`). | Yes | Prevents unbounded retry storms. | `3` |
| `EMBEDDING_CIRCUIT_FAILURE_THRESHOLD` | `5` | `5` | Opens circuit breaker on sustained quota outage. | Yes | Fails fast within 600s job timeout. | `5` |
| `EMBEDDING_CIRCUIT_COOLDOWN_SECONDS` | `45.0` | `45.0` | Cooldown before `HALF_OPEN` probe. | Yes | Prevents hammering Gemini during 429 windows. | `45.0` |
| `AGENT_GITHUB_TOOL_TIMEOUT_SECONDS` | `12.0` | `12.0` | Allows GitHub fallback reads (`get_file_content`) sufficient budget without stalling DB tools (`5.0s`). | Yes | Reduces false `TimeoutError` on fallback reads. | `5.0` |
| `ALLOW_LOCAL_EMBEDDINGS` | `false` | `false` | Avoids loading `CodeRankEmbed` (~550–800 MB) on 3.5 GB B2 RAM and avoids mixing vector spaces. | Yes | Protects B2 memory stability. | `false` |
| `RUN_MIGRATIONS_ON_STARTUP` | `true` (if `PRODUCTION_DATABASE_URL` unset in GH Actions) | `false` once `PRODUCTION_DATABASE_URL` GitHub secret runs `migrate-database` job; otherwise `true` | Avoids duplicate Alembic runs on every restart when release migration job is active. | Yes | Faster container startup. | `true` |

### 21.2 Platform Configuration (`Settings -> Configuration -> General settings` & `Monitoring -> Health check`)

| Setting | Current / Observed | Recommended Value | Reason | Restart Required | Expected Impact | Rollback Value |
|---|---|---|---|---|---|---|
| **Startup Command** | `bash startup.sh` | `bash startup.sh` | Activates Oryx `antenv`, exports `.commit_sha`, runs migrations if enabled, launches Uvicorn. | Yes | Consistent startup and `commit=` log line. | `bash startup.sh` |
| **Always On** | `On` | `On` | Keeps embedded `sync_worker_loop` and `webhook_worker` alive continuously on B2. | No | Prevents App Service idle sleep from killing background syncs. | `On` |
| **Health check path** | `/api/v1/health/live` | `/api/v1/health/live` | Liveness probe checks process health (HTTP 200) even when optional sandbox/scanners make `/health/ready` `"degraded"`. | No | Prevents Azure from recycling the instance due to `sandbox_backend_ok=false`. | `/api/v1/health/live` |
| **Application Logging (Filesystem)** | `Information` | `Information` | Captures `startup.sh` (`commit=...`) and structured worker/embedding logs. | No | Enables post-deploy verification in Log Stream. | `Off` |

### 21.3 Security & Credential Rotation Checklist
Treat any credentials previously shared in local files, chat logs, or diagnostics as compromised and rotate them out-of-band (never store them in git or print them in logs):
- [ ] **GitHub App Private Key & Client Secret:** Regenerate in GitHub Developer Settings -> GitHub App; update `GITHUB_APP_PRIVATE_KEY` and `GITHUB_CLIENT_SECRET` in Azure App Settings.
- [ ] **GitHub Webhook Secret:** Generate a new high-entropy secret (`openssl rand -hex 32`); update both GitHub App webhook settings and `GITHUB_WEBHOOK_SECRET` in Azure App Settings.
- [ ] **Platform `JWT_SECRET`:** Rotate (`>= 32` chars, high entropy) in Azure App Settings (note: invalidates active user sessions; expected during security rotation).
- [ ] **Supabase PostgreSQL Password (`DATABASE_URL`):** Rotate DB password in Supabase Dashboard; update `DATABASE_URL` (preserving `?sslmode=require`) in Azure App Settings and GitHub Actions `PRODUCTION_DATABASE_URL`.
- [ ] **Upstash Redis Token (`REDIS_URL`):** Rotate password/token in Upstash Console; update `REDIS_URL` (`rediss://...`) in Azure App Settings.
- [ ] **Gemini & Groq API Keys (`GEMINI_API_KEYS`, `GROQ_API_KEYS`):** Revoke and reissue keys in Google AI Studio / GCP Console and Groq Console; update Azure App Settings.
- [ ] **Azure Service Principal / OIDC:** Verify federated OIDC credentials in Microsoft Entra ID (`AZUREAPPSERVICE_*` GitHub variables) have least-privilege scope restricted to `rg-ai-powered-dev-platform`.
- [ ] **Post-Rotation Verification:** Restart `ai-powered-dev-platform-api`, verify `commit=<sha>` in Azure Log Stream, and confirm `/api/v1/health/live` returns `200` and `/api/v1/health/ready` reports `database.status == "healthy"`, `redis.status == "healthy"`, `worker_liveness_ok == true`, and matching `app_commit_sha` / `worker_versions`.


---

## Skeptical Review Fixes & Final Verification

Independent skeptical review of branch `fix/indexing-sync-reliability` (starting from `1126743`) identified and fixed the following remaining defects:

1. **SYNC-007 Superseded job status isolation (`backend/app/services/sync_worker.py`)**:
   - Added `_has_newer_active_sync_job` and guarded job finalization, `except Exception`, retry scheduling (`should_requeue_retry`), and dead-letter DB persistence so a running job superseded mid-flight never overwrites a newer `SyncJob` or clobbers `Repository.sync_status` (`SYNCED`/`FAILED` over active `SYNCING`), and never resets itself back to `QUEUED`.
2. **SYNC-003 / SYNC-007 `force` flag propagation (`backend/app/repositories/repository_repository.py`, `backend/app/services/repository_sync.py`, `backend/app/services/sync_worker.py`)**:
   - Persisted `{"force": True}` on forced `SyncJob.stats` in `create_sync_job_and_mark_syncing` and forwarded `"force": True` through `RedisSyncJobQueue.enqueue`, `RepositorySyncService._enqueue_job`, `request_sync`, and `sync_worker_loop` startup re-enqueue so forced re-indexes are never skipped when `target_commit_sha == last_indexed_commit_sha`.
3. **SYNC-006 Startup lease recovery & Step-3 `CancelledError` handling (`backend/app/services/sync_worker.py`)**:
   - Extracted `_persist_interrupted_job_state` and handled `asyncio.CancelledError` during Step-3 Redis lock/lease setup (`QUEUED` jobs with `Repository.sync_status == SYNCING`) as well as Step-4+ (`RUNNING`), clearing Redis locks/leases and avoiding stuck `SYNCING` repositories.
   - Invoked `await recover_stale_processing_jobs(...)` at `sync_worker_loop` startup before `_collect_existing_redis_job_ids`.
4. **SYNC-012 Contiguous chunk coverage & GitHub App installation classification (`backend/app/services/source_resolver.py`, `backend/ai/agent/tools/read_file_range.py`)**:
   - Upgraded `_chunks_cover_span` in both `SourceResolver` and `read_file_range` from single-chunk overlap to merged interval coverage (permitting <= 2 blank lines between adjacent symbol chunks while rejecting interior gaps and uncovered requested ranges).
   - Updated full-file resolution in `SourceResolver` to prefer authorized GitHub fallback when DB chunks only cover a partial prefix of `file_record.line_count`, degrading to contiguous DB chunks only when GitHub fallback is unreachable (preserving offline test fixtures while never stitching interior gaps).
   - Classified 404 `"GitHub App installation not found."` responses as `github_auth_failed` rather than `file_not_found`.
5. **SYNC-003 Zero-byte file exclusion (`backend/app/repositories/repository_repository.py`, `backend/scripts/recover_zero_chunk_repos.py`)**:
   - Filtered `COALESCE(size_bytes, 0) > 0` in `detect_zero_chunk_synced_repositories` and `ZERO_CHUNK_SYNCED_REPOS_SQL` so repositories with only 0-byte files do not perpetually trigger zero-chunk recovery.
6. **SYNC-015 / SYNC-018 / SYNC-002 Bug discovery, sync `SessionLocal` support, and health fallback (`backend/app/api/v1/analysis/bugs.py`, `backend/ai/pipeline.py`, `backend/app/api/v1/health.py`)**:
   - Passed `language`, `scan_mode`, and `changed_files` to `BugCandidateDiscoveryService.analyzers_run(...)` in `bugs.py` (`ChangeRiskAnalyzer` in `change`/`deep` modes).
   - Added missing `import asyncio` and sync `sessionmaker` (`SessionLocal`) support via `asyncio.to_thread` in `RAGPipeline._get_repository_files` and `_inspect_repository_indexing_state`.
   - Guarded `scan_iter` and `keys` calls in `health._collect_worker_heartbeat_keys` so Redis scan errors gracefully fall back without breaking health queue depth reporting.
7. **Static-only Bug Hunter gating without LLM service (`backend/app/api/v1/analysis/bugs.py`)**:
   - Deferred `_get_service(request, "bug_detection_service", ...)` until `payload.include_ai` is `True` (across both `POST /detect-bugs` and `POST /detect-bugs/stream`), so static-only scans (`include_ai=False`) succeed even when AI keys / LLM services are not configured.
8. **PostgreSQL single-connection & custom-engine session isolation (`backend/ai/agent/db.py`, `backend/app/services/source_resolver.py`)**:
   - Added `should_use_inline_session` and `resolve_sync_session_factory` in `ai/agent/db.py` (reused by `SourceResolver`): PostgreSQL `Session`s bound to a single `sqlalchemy.engine.Connection` (such as pytest rollback-isolated `db_session` fixtures) execute inline on the caller session so uncommitted rows remain visible, while pooled `Engine` sessions continue executing inside `asyncio.to_thread` using a short-lived session bound to the matching `Engine` (preserving `SessionLocal` test hooks and production cancellation safety).

### Verified Check Matrix (Post-Fix)

- **PostgreSQL 18 + pgvector CI persistence selectors** (`pytest -v --no-cov @backend/tests/postgres-persistence-selectors.txt` after `alembic upgrade head`): **287 passed, 0 failed**.
- **Backend test suite (key-less CI env)** (`pytest backend/tests/ --ignore=backend/tests/fixtures --ignore=backend/tests/test_migration_smoke.py -o addopts= --cov=app --cov=ai`): **3,501 passed, 33 skipped**, **83.79%** coverage (`2` new regression tests in `backend/tests/test_sync_review_regressions.py`).
- **E2E test suite** (`pytest tests/e2e -o addopts=`): **103 passed, 0 failed**.
- **Frontend suite** (`cd frontend && npm run lint && npx tsc -b && npm test -- --run && npm run build`): **43/43 test files / 588/588 tests passed**, lint, TypeScript build, and Vite production build succeeded.
- **Static & migration checks**: `compileall`, Ruff (`E9,F63,F7,F82` + `F401,F841`), Bandit (`--severity-level high`), `alembic heads` (`p4d5e6f7a8b9`), and `backend/scripts/security_gate.py --skip-db --skip-tests` passed.
