# Task Planner Deployment & Rollback Guide

## 1. Production Topology

- **Vercel**: Hosts `frontend/` Vite SPA.
- **Azure App Service**: Runs FastAPI API (`SERVICE_ROLE=api`, `SANDBOX_BACKEND=runner` or `api`-only enqueueing to Upstash Redis).
- **Azure VM (`Standard B2as v2`, 2 vCPU / 8 GB RAM, `172.16.0.4`)**: Hosts `runner` (`127.0.0.1:8080` + gVisor `runsc`), `workflow_worker`, `sync_worker`, and `webhook_worker` using `.env.worker` (from `.env.worker.example`).
- **Supabase PostgreSQL + pgvector** & **Upstash Redis (`rediss://`)**: Shared state and durable queues.

## 2. Manual Azure & VM Setup Actions

1. On the Azure VM (`172.16.0.4`), copy `.env.worker.example` to `.env.worker` (`chmod 600 .env.worker`) and populate `DATABASE_URL`, `REDIS_URL`, `JWT_SECRET`, `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, `GROQ_API_KEY`, `JINA_API_KEY`, `RUNNER_AUTH_SECRET`, and `DOCKER_GID`.
2. Ensure `/var/lib/ai-platform/workspaces` exists and is writable by the worker/runner user, and verify `docker info --format '{{json .Runtimes}}'` includes `"runsc"`.
3. Create `docker-compose.worker.yml` on the VM (using the `runner`, `workflow_worker`, `sync_worker`, `webhook_worker` services) and start with:
   ```bash
   docker compose -f docker-compose.worker.yml up -d --build
   ```
4. On Azure App Service, verify `GET /api/v1/health/ready` reports `operations.workflow_worker_alive: true`, `operations.sandbox_backend_ok: true`, and `operations.gvisor_verified: true` before disabling embedded workers (`DISABLE_EMBEDDED_SYNC_WORKER=true`, `DISABLE_EMBEDDED_WEBHOOK_WORKER=true`).

## 3. Rollback Commands

```bash
# 1. Gracefully drain and stop VM workers (in-flight Redis jobs remain in task_workflow:processing)
docker compose -f docker-compose.worker.yml down

# 2. Checkout previous stable commit and restart if needed
git checkout <previous-sha>
docker compose -f docker-compose.worker.yml up -d --build
```
