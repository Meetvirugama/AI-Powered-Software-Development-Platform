# Azure manual actions

The repository identifies the API App Service as `ai-powered-dev-platform-api` and the sync worker as `ai-powered-dev-platform-worker`. The runner host, deployed settings and API resource group were unavailable for inspection. No Azure resources were modified. There is no new database migration for this change.

## Required when using the remote runner

The API edits a task checkout before asking the runner to test it. Both hosts must see the same checkout at the same absolute path.

1. In the API App Service, open **Settings → Configuration → Path mappings → New Azure Storage Mount**. Mount a private writable share as `/mounts/task-workspaces` or an approved equivalent. Mount the same share at the same path on the runner host. The runner resource name depends on your deployment. Validate filesystem permissions, Git locking and rename behavior on the share. [Microsoft Azure Storage mounts](https://learn.microsoft.com/en-us/azure/app-service/configure-connect-to-azure-storage)
2. Open **Settings → Environment variables → App settings** on `ai-powered-dev-platform-api`. Set `TASK_WORKSPACE_ROOT=/mounts/task-workspaces`, and set the same value for the runner process. Keep `SANDBOX_BACKEND=runner`, set `RUNNER_BASE_URL` to the actual private runner URL and keep matching `RUNNER_AUTH_SECRET` references on both services. A settings change restarts App Service. [Microsoft App Service settings](https://learn.microsoft.com/en-us/azure/app-service/configure-common?tabs=cli)
3. Redeploy the API and runner together in staging. Confirm the runner health endpoint reports a container backend. Approve a small task against a test repository, then compare the tested diff, verified commit and Draft PR head. Verify that the isolated test container cannot write Git metadata. Keep the real installation token and runner secret out of logs.
4. To roll back, redeploy the previous API and runner versions together and restore the prior settings. Retain the share until in-flight task data has been reconciled.

For the API setting, the equivalent Azure CLI command is:

```sh
az webapp config appsettings set \
  --resource-group "<API resource group>" \
  --name ai-powered-dev-platform-api \
  --settings TASK_WORKSPACE_ROOT=/mounts/task-workspaces \
  --output none
```

## Service checks

Use the staging deployment to confirm PostgreSQL and Redis connectivity, GitHub App contents and pull-request permissions, model availability, runner timeouts, and release migration configuration. The existing sync worker handles repository sync. It does not run native Task Planner jobs.

## Phase 1 performance rollout (manual Azure steps)

1. **Enable Always On** on both App Services so Azure never unloads idle containers:
   ```sh
   az webapp config set --name ai-powered-dev-platform-api --resource-group ai-platform-rg --always-on true --output none
   az webapp config set --name ai-powered-dev-platform-worker --resource-group ai-platform-rg --always-on true --output none
   ```
2. **Confirm the sync worker `SERVICE_ROLE`**: ensure `ai-powered-dev-platform-worker` uses `SERVICE_ROLE=sync_worker_web` and `WEBSITES_PORT=8000` (also enforced by `.github/workflows/azure-sync-worker.yml`) so Azure's HTTP `/health` probe succeeds and stops ~230s probe-induced restarts.
3. **Decouple Alembic migrations from API startup**:
   - Add the `PRODUCTION_DATABASE_URL` GitHub Actions repository secret (matching the production `DATABASE_URL` used by `ai-powered-dev-platform-api`) so the CI `migrate-database` job runs `bash startup.sh migrate` before deploy.
   - Once `PRODUCTION_DATABASE_URL` is configured, set `RUN_MIGRATIONS_ON_STARTUP=false` on `ai-powered-dev-platform-api`.

## Phase 2 & 3 performance & scaling rollout

1. **Apply migration `p4d5e6f7a8b9`** (`denormalize_repository_counts_and_sync_error`): run `bash startup.sh migrate` (or trigger the CI migration job) before rolling out the updated API/worker images so `repositories.file_count`, `symbol_count`, `chunk_count`, and `last_sync_error` exist and are backfilled.
2. **Scale API Uvicorn workers (optional on ≥3.5 GB RAM SKUs)**: `startup.sh` defaults to `UVICORN_WORKERS=1` so B1/B2 instances stay within memory and DB connection budgets. On larger plans (e.g. B2/P1v3 with `DISABLE_EMBEDDED_SYNC_WORKER=true`), explicitly set `UVICORN_WORKERS=2` (or `4` on P1v3) in App Settings; cross-worker auth revocation pub/sub activates automatically when `UVICORN_WORKERS > 1`. Leave `UVICORN_WORKERS=1` on `ai-powered-dev-platform-worker`.
3. **Tune indexing & embedding throughput**: set `JINA_API_KEY` (or comma-separated `JINA_API_KEYS`) and tune `EMBEDDING_MAX_REQUESTS_PER_MINUTE` (default `120`) to match your Jina tier quota so cross-file batch indexing runs smoothly without unnecessary 429 retries.
4. **Co-locate regions & direct SSE origin (recommended)**: verify Vercel Functions (`bom1`), Azure App Service (`Central India`), Supabase Postgres (`ap-south-1`), and Upstash Redis (`ap-south-1`) sit in the same regional corridor. For lowest TTFB and timeout-free SSE streams, point `VITE_API_BASE_URL` at a custom Azure API domain (`https://api.<domain>/api/v1`) and allow that origin in `vercel.json` CSP `connect-src` and Azure `CORS_ALLOWED_ORIGINS`.

## AI Provider Migration (Groq LLM + Jina AI Embeddings)

Run these steps manually in Azure Portal (**App Service → Settings → Environment variables**) or via Azure CLI. Never print, echo, or commit real secret values.

1. **Add `GROQ_API_KEY`** (and optional comma-separated `GROQ_API_KEYS`) to Azure App Service settings.
2. **Add `JINA_API_KEY`** (and optional comma-separated `JINA_API_KEYS`) to Azure App Service settings.
3. **Set Groq models**:
   - `GROQ_CHAT_MODEL=openai/gpt-oss-120b`
   - `AGENT_MODEL=openai/gpt-oss-120b`
4. **Set Jina embedding model and profile**:
   - `JINA_EMBEDDING_MODEL=jina-embeddings-v2-base-code`
   - `EMBEDDING_DIMENSIONS=768`
   - `EMBEDDING_PROFILE_VERSION=jina-code-v1`
   - `EMBEDDING_DOCUMENT_TASK_TYPE=retrieval.passage`
   - `EMBEDDING_QUERY_TASK_TYPE=retrieval.query`
5. **Set Groq as the sole LLM provider**:
   - `AI_PRIMARY_PROVIDER=groq`
   - `AI_FALLBACK_PROVIDER=` (empty string / unset)
   - `AGENT_PRIMARY_PROVIDER=groq`
   - `AGENT_FALLBACK_ENABLED=false`
6. **Set Jina as the sole embedding provider**:
   - `AI_EMBEDDING_PROVIDER=jina`
   ```sh
   az webapp config appsettings set \
     --resource-group "<API resource group>" \
     --name ai-powered-dev-platform-api \
     --settings \
       AI_PRIMARY_PROVIDER=groq \
       AI_FALLBACK_PROVIDER="" \
       GROQ_API_KEY="<YOUR_GROQ_API_KEY>" \
       GROQ_CHAT_MODEL="openai/gpt-oss-120b" \
       AGENT_PRIMARY_PROVIDER=groq \
       AGENT_MODEL="openai/gpt-oss-120b" \
       AGENT_FALLBACK_ENABLED=false \
       AI_EMBEDDING_PROVIDER=jina \
       JINA_API_KEY="<YOUR_JINA_API_KEY>" \
       JINA_EMBEDDING_MODEL="jina-embeddings-v2-base-code" \
       EMBEDDING_DIMENSIONS=768 \
       EMBEDDING_PROFILE_VERSION="jina-code-v1" \
       EMBEDDING_DOCUMENT_TASK_TYPE="retrieval.passage" \
       EMBEDDING_QUERY_TASK_TYPE="retrieval.query" \
     --output none
   ```
7. **Remove obsolete Gemini and legacy local embedding settings**:
   ```sh
   az webapp config appsettings delete \
     --resource-group "<API resource group>" \
     --name ai-powered-dev-platform-api \
     --setting-names \
       GEMINI_API_KEY GEMINI_API_KEYS GEMINI_CHAT_MODEL GEMINI_EMBEDDING_MODEL ALLOW_LOCAL_EMBEDDINGS \
     --output none
   ```
8. **Restart the application** (and standalone worker if deployed):
   ```sh
   az webapp restart --resource-group "<API resource group>" --name ai-powered-dev-platform-api
   ```
9. **Check health endpoints** after startup completes:
   - `GET https://<api-host>/api/v1/health/live` -> HTTP `200`, `"status": "ok"`.
   - `GET https://<api-host>/api/v1/health/ready` -> confirm `database.status == "healthy"`, `redis.status == "healthy"`, `llm_gateway.status == "healthy"` (`services.llm_gateway == "healthy"`), `rag_pipeline.status == "healthy"` (`services.rag_pipeline == "healthy"`), and `operations.worker_liveness_ok == true`.
10. **Run safe vector reset and repository reindexing**:
    - Temporarily set `DISABLE_EMBEDDED_SYNC_WORKER=true` while resetting old vectors (verify 0 `QUEUED`/`RUNNING` `sync_jobs`).
    - Inspect pre-reset counts with `--dry-run`, review & apply `backend/scripts/reset_gemini_embeddings.sql` (or `--reset-db --clear-redis --confirm-destructive`), then re-enable `DISABLE_EMBEDDED_SYNC_WORKER=false` and restart the API.
    - Enqueue full Jina rebuild:
      ```sh
      PYTHONPATH=backend:. python3 backend/scripts/reset_and_reindex_jina.py --enqueue-reindex --delay-seconds 1.0
      ```
11. **Verify successful indexing and retrieval**:
    ```sh
    PYTHONPATH=backend:. python3 backend/scripts/reset_and_reindex_jina.py --verify --live-embed-check
    ```
    Confirm `legacy_profile_chunks == 0`, `non_jina_model_chunks == 0`, `bad_dimension_chunks == 0`, both document and query embeddings are 768-dim L2-normalized vectors from `jina-embeddings-v2-base-code`, and run a smoke chat query against a synced repository to confirm grounded citations and Groq responses.
