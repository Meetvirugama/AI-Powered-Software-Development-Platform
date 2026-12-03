# Production-Ready Task Planner + Azure VM Worker Deployment + Sandbox Security Hardening

## 1. Current Architecture (Audited on `main`)

| Layer | Current Deployment / Code | Audited Findings |
|---|---|---|
| Frontend | Vercel (`frontend/`, Vite SPA) | Task Planner UI (`Tasks.tsx`, `CreateTask.tsx`, `TaskDetail.tsx`, `RepositoryTaskStudio.tsx`, `useRealtimeTasks.ts`) already exists and wires to `/api/v1/tasks/*` + SSE streams. |
| Backend API | Azure App Service (`backend/main.py`, `startup.sh`) | Runs FastAPI + Uvicorn. `lifespan.py` disables embedded sync worker in prod unless overridden, but `disable_embedded_webhook_worker` defaults to `False`. `autonomous_task_workflow.py` falls back to a daemon `threading.Thread` inside the API process when no workflow worker heartbeat is present. |
| Queue & Coordination | Upstash Redis (`rediss://...`) | `sync_worker.py` uses durable processing list + leases + DLQ, but `workflow_worker.py` uses plain `BLPOP task_workflow:queue` with no processing list, no ack/lease/heartbeat per job, no stale-job recovery, no retry/backoff/DLQ, no per-task lock, and no graceful in-flight draining. |
| Database | Supabase PostgreSQL + `pgvector` (768-dim Jina) | Full Week 3 tables already exist (`agent_tasks`, `task_plans`, `task_approvals`, `task_workspaces`, `task_test_runs`, `task_repair_attempts`, `task_verification_results`, `task_checkpoints`, `task_pull_requests`, `task_events`). No breaking schema migration required. |
| Sandbox & Runner | `backend/runner/main.py`, `backend/sandbox/*` | `runner/main.py` passes caller-controlled `payload.network_enabled`; `two_phase_pipeline.py` uses `npm install` (ignoring `package-lock.json`) and continues to Phase B after Phase A failure; `container_backend.py` allows `SANDBOX_USE_GVISOR=false` in prod and trusts `shutil.which("runsc")` even if Docker hasn't registered `runsc`; workspace copying in `container_backend.py`, `local_backend.py`, and `workspace_manager.py` lacks a unified secret-exclusion policy (`.env`, `.npmrc`, `*.pem`, keys); defaults (`2 CPU`, `4 GB RAM`, `512 PIDs`, `5 concurrent tasks`) exceed the 2-vCPU / 8-GB VM budget. |
| AI Providers | Groq LLM + Jina Embeddings (`jina-embeddings-v2-base-code`, 768-dim) | `backend/ai/services/plan_replanner.py:117` still hardcodes `model="gemini-2.5-flash"`. |

## 2. Target Architecture

```text
Vercel Frontend (SPA)
        │ HTTPS (/api/* rewrite)
        ▼
Azure App Service — FastAPI API (SERVICE_ROLE=api)
  • Auth, GitHub OAuth, REST APIs, SSE streams, Task Intake & Planning
  • NEVER runs autonomous task workflows in API threads in production
  • Embedded sync & webhook workers disabled once VM workers are verified
        │
        ▼
Upstash Redis (TLS rediss://)
  • Durable workflow queue: task_workflow:queue -> task_workflow:processing (atomic LMOVE/RPOPLPUSH)
  • Per-job leases, heartbeats, stale-job recovery, bounded retries + backoff, DLQ, idempotency & per-task locks
  • Sync jobs queue, rate limiting, SSE Redis Streams, token revocation
        │
        ▼
Azure VM (`ai-dev-platform-worker`, 2 vCPU / 8 GB RAM, Ubuntu 24.04)
  • Worker-only production Compose (`docker-compose.worker.yml`) — NO API, NO local Postgres, NO local Redis
  • Services: `runner` (loopback-only), `workflow_worker`, `sync_worker`, `webhook_worker`
  • Shared restricted workspace volume (`/var/lib/ai-platform/workspaces`)
        │
        ▼
gVisor (`runsc`) Isolated Ephemeral Containers
  • Fail-closed in production (no `runc` or host-subprocess fallback)
  • Phase A (restricted dependency install policy) / Phase B (`--network=none` offline test execution)
  • Tuned for 2 vCPU / 8 GB VM: 1.0 CPU, 1.5 GB RAM, 128 PIDs, max 1–2 concurrent sandboxes
        │
        ▼
Supabase PostgreSQL + pgvector (768-dim) & Trusted GitHub App API
```

## 3. Issue-to-File Mapping & Root Causes

| ID | Issue | Root Cause | Exact Files to Change |
|---|---|---|---|
| A | API executes workflows in daemon thread | `submit_autonomous_workflow()` falls back to `threading.Thread` even when `settings.is_production` is `True` | `backend/ai/workflows/autonomous_task_workflow.py`, `backend/app/api/v1/tasks.py` |
| B | Non-durable `BLPOP` workflow queue | `workflow_worker.py` pops destructively with `BLPOP`, no processing list, no leases/heartbeats, no stale recovery, no retry/DLQ, no idempotency/task lock | `backend/app/workers/workflow_worker.py`, `backend/ai/workflows/autonomous_task_workflow.py`, `backend/ai/workflows/workflow_models.py` |
| C | Runner API accepts caller-controlled `network_enabled` | `runner/main.py` forwards `payload.network_enabled` directly to `exec_backend.execute()` | `backend/runner/main.py`, `backend/runner/schemas.py`, `backend/sandbox/runner_client.py` |
| D | Weak two-phase dependency pipeline | `two_phase_pipeline.py` runs `npm install` even with `package-lock.json`, continues to Phase B after Phase A failure, lacks explicit policy/lifecycle protections | `backend/sandbox/two_phase_pipeline.py` |
| E | gVisor bypass & weak runtime check | `config.py` & `container_backend.py` allow `sandbox_use_gvisor=False` in prod; `_verify_gvisor_runtime()` falls back to `shutil.which("runsc")`; `health.py` doesn't report gVisor/workflow queue metrics | `backend/app/core/config.py`, `backend/sandbox/container_backend.py`, `backend/sandbox/factory.py`, `backend/app/api/v1/health.py`, `backend/app/schemas/health.py` |
| F | Workspace secret exposure & inconsistent copy | `container_backend.py`, `local_backend.py`, and `workspace_manager.py` each implement ad-hoc copy loops without excluding `.env*`, `.npmrc`, `*.pem`, keys, or sanitizing `.git/config` | `backend/sandbox/workspace_security.py` (new shared helper), `backend/sandbox/container_backend.py`, `backend/sandbox/local_backend.py`, `backend/sandbox/workspace_manager.py` |
| G | Embedded workers in API | `lifespan.py` starts embedded webhook worker in prod by default; need explicit env control and safe transition | `backend/app/core/config.py`, `backend/app/core/lifespan.py` |
| H | Oversized sandbox resource limits for 2 vCPU / 8 GB VM | Defaults in `config.py` (`2.0 CPU`, `4g RAM`, `512 PIDs`, `5 concurrent tasks`) can OOM/starve the B2as v2 VM | `backend/app/core/config.py`, `docker-compose.worker.yml`, `.env.worker.example`, `.env.production.example` |
| I | Leftover Gemini model in replanner | `plan_replanner.py:117` hardcodes `model="gemini-2.5-flash"` | `backend/ai/services/plan_replanner.py` |
| J | Frontend workflow states & retry/queued visibility | Ensure `workflow-status` surfaces `QUEUED`, `CLAIMED`, `RETRYING`, `NEEDS_REVIEW`, `FAILED`, `COMPLETED` accurately without invented progress | `frontend/src/types/task.ts`, `frontend/src/pages/TaskDetail.tsx` (verify existing wiring) |

## 4. Database Migration Requirements

No destructive or breaking Supabase schema migrations are required. All Week 3 Task Planner tables (`agent_tasks`, `task_plans`, `task_approvals`, `task_workspaces`, `task_test_runs`, `task_repair_attempts`, `task_verification_results`, `task_checkpoints`, `task_pull_requests`, `task_events`) already exist in Supabase and store task status, checkpoints, events, test runs, repair attempts, verification checks, and PR metadata. Queue durability, leases, retries, dead-letter records, and idempotency keys are stored in Upstash Redis using atomic operations.

## 5. Redis Durable Workflow Queue Design

- **Keys**:
  - `task_workflow:queue` — pending job list (FIFO via `RPUSH` / atomic `LMOVE` or `BRPOPLPUSH`).
  - `task_workflow:processing` — in-flight job payloads (removed via `LREM` ONLY after ack/retry/DLQ).
  - `task_workflow:retry` — sorted set (`ZADD`) of delayed retry payloads scored by `next_attempt_unix_ts`.
  - `task_workflow:dead_letter` — bounded list of jobs that exhausted `WORKFLOW_WORKER_MAX_RETRIES`.
  - `task_workflow:lease:<workflow_id>` — TTL lease key (`EX=WORKFLOW_WORKER_LEASE_TTL_SECONDS`, renewed by heartbeat thread every `WORKFLOW_WORKER_HEARTBEAT_INTERVAL_SECONDS`).
  - `task_workflow:lock:<task_id>` — per-task mutual exclusion lock (`SET NX EX`) preventing two workers from running the same task simultaneously.
  - `task_workflow:idempotency:<key>` — deduplication key mapping `(task_id, plan_version, idempotency_key)` to `workflow_id`.
  - `workflow_worker:heartbeat:<worker_id>` + `workflow_worker:heartbeat` — live worker telemetry (worker ID, hostname, active jobs, commit SHA, gVisor status).
- **Lifecycle**:
  1. **Submit**: Check idempotency key + active workflow lock → persist `QUEUED` state → `RPUSH task_workflow:queue`. In production, if Redis or worker dispatch fails, fail cleanly (`503`/queued) and NEVER launch an API daemon thread.
  2. **Claim**: Atomically move job from `task_workflow:queue` to `task_workflow:processing` (`LMOVE` / `BRPOPLPUSH`), acquire per-task lock and job lease, mark state `CLAIMED`.
  3. **Execute with Heartbeat**: Renew lease & lock periodically in background while running `run_autonomous_task_workflow()`.
  4. **Ack / Retry / DLQ**: On success (or non-retryable terminal error / cancellation), `LREM` from `task_workflow:processing` and release lock/lease. On transient/infrastructure failure, increment `attempt`, compute exponential backoff, push to `task_workflow:retry` (or `task_workflow:dead_letter` when retries exhausted), and `LREM` from `task_workflow:processing`.
  5. **Stale Recovery**: Periodically scan `task_workflow:processing` for entries whose `task_workflow:lease:<workflow_id>` expired (worker crash) and requeue them (subject to retry cap) or route to DLQ; also promote due items from `task_workflow:retry` back to `task_workflow:queue`.
  6. **Graceful Shutdown**: On `SIGTERM`/`SIGINT`, stop claiming new jobs, wait up to `WORKFLOW_WORKER_SHUTDOWN_GRACE_SECONDS` for active jobs to finish, or requeue interrupted jobs cleanly before exiting.

## 6. Runner API Policy & Sandbox Security Design

- **Server-Side Execution Policy (`backend/runner/main.py`)**:
  - Ignore/reject untrusted `network_enabled=True` requests unless the request declares an explicit server-validated `execution_policy`:
    - `offline_exec` (default): tests, linters, type checks, Python/Node execution — strictly `--network=none`.
    - `dependency_install`: strictly validated allowlist (`python -m pip install ...` with `--no-build-isolation`/`--only-binary` options or `npm ci --ignore-scripts ...`) — only permitted when command & arguments match the server-side dependency-install policy.
  - Any unknown policy or disallowed command requesting network access fails closed with `HTTP 400`.
- **Two-Phase Dependency Pipeline (`backend/sandbox/two_phase_pipeline.py`)**:
  - Phase A uses `npm ci --ignore-scripts --no-audit --no-fund` whenever `package-lock.json` is present (falling back to `npm install --ignore-scripts` only when no lockfile exists), and deterministic Python install (`pip install --no-cache-dir --target <deps_dir> -r requirements.txt`).
  - Phase A failure **fails closed** immediately — Phase B is NOT executed on a broken dependency environment.
  - Phase B executes strictly with `execution_policy="offline_exec"` (`network_enabled=False`, `--network=none`).
- **Fail-Closed gVisor Enforcement (`backend/sandbox/container_backend.py`, `backend/app/core/config.py`)**:
  - In `APP_ENV=production`, `sandbox_use_gvisor` MUST be `True` (config validation rejects `SANDBOX_USE_GVISOR=false` in production).
  - `_verify_gvisor_runtime()` inspects `docker info --format '{{json .Runtimes}}'` and parses the JSON object to confirm `"runsc"` is registered with the Docker daemon (never trusting bare `shutil.which("runsc")` alone).
  - `verify_gvisor_execution()` supports live runtime inspection (`docker run --rm --runtime=runsc ...` / `docker inspect` runtime check).
  - Never falls back to `runc` or `LocalSubprocessBackend` in production.
- **Shared Secure Workspace Preparation (`backend/sandbox/workspace_security.py`)**:
  - Single shared filter used by `ContainerBackend`, `LocalSubprocessBackend`, and `WorkspaceManager`:
    - Excludes `.env`, `.env.*` (except `.env.example`, `.env.sample`, `.env.template`), `.npmrc`, `.pypirc`, `.netrc`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_rsa*`, `id_ed25519*`, `id_dsa*`, `credentials.json`, `service-account*.json`, `.aws`, `.ssh`, `node_modules`, `.venv`, `venv`, `__pycache__`, `.pytest_cache`, `.workspaces`.
    - Rejects symlinks whose resolved target escapes the source repository root.
    - Sanitizes copied `.git/config` by stripping embedded credentials (`https://token@...`, `extraheader`, `credential.helper`) while preserving branch/diff/commit capability.

## 7. Resource Budget for Azure VM (`Standard B2as v2` — 2 vCPU, 8 GB RAM)

| Component | Allocation | Reasoning |
|---|---|---|
| Ubuntu OS + Docker + gVisor overhead | ~1.5 GB RAM, 0.3 vCPU | Leaves headroom for kernel, journald, Docker daemon, and B-series CPU credit stability |
| `workflow_worker` + `sync_worker` + `webhook_worker` + `runner` | ~2.0 GB RAM combined | Python worker processes with bounded concurrency (`WORKFLOW_WORKER_MAX_CONCURRENT_JOBS=1`, `SYNC_WORKER_MAX_CONCURRENT_JOBS=1`) |
| Ephemeral gVisor sandboxes | `SANDBOX_CPU_LIMIT=1.0`, `SANDBOX_MEMORY_LIMIT=1536m`, `SANDBOX_PID_LIMIT=128`, `SANDBOX_MAX_CONCURRENT_TASKS=2`, `SANDBOX_DISK_LIMIT_MB=500` | Max 2 sandboxes × 1.5 GB = 3.0 GB worst-case; total peak ~6.5 GB < 8 GB RAM, zero OOM kills |

## 8. Worker-Only VM Deployment (`docker-compose.worker.yml`)

- Dedicated file `docker-compose.worker.yml` + `.env.worker.example` (never breaks local `docker-compose.yml`).
- Runs ONLY:
  - `runner` (bound strictly to `127.0.0.1:8080`, talks to Docker daemon via `/var/run/docker.sock` to spawn `--runtime=runsc` containers; sandbox containers NEVER receive Docker socket access).
  - `workflow_worker` (`SERVICE_ROLE=workflow_worker`, connects to `http://runner:8080` over internal Docker network, shares `/var/lib/ai-platform/workspaces`).
  - `sync_worker` (`SERVICE_ROLE=sync_worker`).
  - `webhook_worker` (`SERVICE_ROLE=webhook_worker`).
- Uses `env_file: .env.worker` (chmod `600`, gitignored), JSON log rotation (`max-size: 20m`, `max-file: 5`), `restart: unless-stopped`, `stop_grace_period: 45s`, and healthchecks.

## 9. Rollback Strategy

1. **VM Worker Rollback**: `docker compose -f docker-compose.worker.yml down` (graceful drain) and checkout previous commit on VM. In-flight jobs in `task_workflow:processing` remain in Redis and are automatically recovered on restart.
2. **App Service API Rollback**: Keep `DISABLE_EMBEDDED_SYNC_WORKER=false` and `DISABLE_EMBEDDED_WEBHOOK_WORKER=false` on App Service until VM workers are verified healthy. If VM workers ever need to be drained, re-enabling embedded workers on App Service restores sync/webhook processing with zero job loss.
3. **Code Rollback**: All changes live on `feat/production-task-planner-vm`; `main` remains untouched until PR review and CI pass.

## 10. Implementation Order

1. Remove leftover Gemini model in `plan_replanner.py`.
2. Implement shared workspace security policy (`workspace_security.py`) and wire into `container_backend.py`, `local_backend.py`, and `workspace_manager.py`.
3. Harden gVisor enforcement (`config.py`, `container_backend.py`, `factory.py`) + VM-safe resource defaults.
4. Harden `runner/main.py`, `runner/schemas.py`, `runner_client.py`, and `two_phase_pipeline.py` with server-side execution policies and fail-closed Phase A (`npm ci`).
5. Implement durable Redis workflow queue in `workflow_worker.py` + remove production API-thread fallback in `autonomous_task_workflow.py` + add workflow queue/gVisor readiness metrics to `health.py`.
6. Update `lifespan.py` explicit embedded-worker controls + create `docker-compose.worker.yml`, `.env.worker.example`, and `docs/azure_vm_deployment_and_rollback.md`.
7. Verify/align frontend Task Planner UI states and run comprehensive backend + frontend + E2E tests.
