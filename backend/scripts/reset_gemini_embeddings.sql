-- =============================================================================
-- Safe Vector Reset Procedure: Purge Legacy Gemini Embeddings for Jina Migration
-- =============================================================================
--
-- WARNING: DESTRUCTIVE VECTOR DATA OPERATION — READ BEFORE EXECUTING
--
-- Prerequisites before running Step 2:
--   1. Pause ALL repository indexing workers:
--        - Set DISABLE_EMBEDDED_SYNC_WORKER=true on API Web App instances (or stop API workers).
--        - Scale down or stop standalone sync_worker instances.
--        - Confirm 0 QUEUED / RUNNING rows in sync_jobs (Step 1 check).
--   2. Take a PostgreSQL / Supabase backup or confirm Point-In-Time Recovery (PITR)
--      snapshot timestamp before beginning the transaction.
--   3. Deploy / verify Jina embedding configuration (AI_EMBEDDING_PROVIDER=jina,
--      JINA_API_KEY, JINA_EMBEDDING_MODEL=jina-embeddings-v2-base-code,
--      EMBEDDING_DIMENSIONS=768, EMBEDDING_PROFILE_VERSION=jina-code-v1).
--
-- Exact Affected Tables:
--   - code_chunks: DELETED in full (removes legacy chunk records & Gemini vectors).
--   - memory_entries: UPDATED embedding = NULL ONLY (text & metadata preserved).
--   - repositories: UPDATED indexing/idempotency markers ONLY
--       (last_indexed_commit_sha = NULL, active_commit_sha = NULL,
--        active_index_generation = 'gen_0', sync_status = 'NOT_SYNCED',
--        chunk_count = 0, last_sync_error = NULL).
--
-- Explicitly Preserved Data & Schema:
--   - Schema & Vector(768) columns: code_chunks.embedding, memory_entries.embedding
--   - HNSW & GIN indexes: ix_code_chunks_embedding_hnsw, ix_memory_entries_embedding_hnsw
--   - Users & OAuth / GitHub App registrations: users, github_installations
--   - Repository registrations & metadata: repositories (owner, name, installation_id, etc.)
--   - Repository files, symbols & call graph: repository_files, code_symbols, symbol_edges
--   - Memory text/metadata: memory_entries (id, repository_id, type, content, source, status)
--   - Tasks, analyses & PRs: tasks, analysis_runs, analysis_findings, pull_requests
--
-- Redis Cache Cleanup (RUN SEPARATELY — NEVER USE FLUSHDB / FLUSHALL):
--   Use `python backend/scripts/reset_and_reindex_jina.py --clear-redis --confirm-destructive`
--   to SCAN-delete only embedding/retrieval cache keys:
--     emb:*, retrieval:v1:*, retrieval:v2:*, retrieval:index_version:*,
--     lock:retrieval:*, rate_limit:embeddings:gemini*
--
-- Rollback Guidance:
--   - Before COMMIT: execute `ROLLBACK;` to cancel all Step 2 modifications.
--   - After COMMIT: deleted code_chunks rows cannot be restored inside SQL; restore
--     from your Supabase/pg_dump snapshot taken prior to Step 2, OR re-run full Jina
--     repository reindexing via `reset_and_reindex_jina.py --enqueue-reindex`.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- STEP 1: Read-Only Pre-Reset Inspection & Active Worker Safety Check
-- -----------------------------------------------------------------------------
-- Abort if ANY sync_jobs row is QUEUED or RUNNING before running Step 2.
SELECT
    status,
    COUNT(*) AS active_job_count
FROM sync_jobs
WHERE status IN ('QUEUED', 'RUNNING')
GROUP BY status;

-- Verify existing Vector(768) column definitions and HNSW indexes remain intact.
SELECT
    c.relname AS table_name,
    a.attname AS column_name,
    format_type(a.atttypid, a.atttypmod) AS column_type
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
WHERE c.relname IN ('code_chunks', 'memory_entries')
  AND a.attname = 'embedding'
  AND NOT a.attisdropped;

SELECT
    tablename,
    indexname,
    indexdef
FROM pg_indexes
WHERE tablename IN ('code_chunks', 'memory_entries')
  AND indexname LIKE '%embedding%';

-- Pre-reset row counts (capture and save this output for audit log).
SELECT 'code_chunks_total' AS metric, COUNT(*)::bigint AS count FROM code_chunks
UNION ALL
SELECT 'memory_entries_total', COUNT(*)::bigint FROM memory_entries
UNION ALL
SELECT 'memory_entries_with_embedding', COUNT(*)::bigint FROM memory_entries WHERE embedding IS NOT NULL
UNION ALL
SELECT 'repositories_total', COUNT(*)::bigint FROM repositories
UNION ALL
SELECT 'repositories_synced', COUNT(*)::bigint FROM repositories WHERE sync_status = 'SYNCED'
UNION ALL
SELECT 'users_total', COUNT(*)::bigint FROM users
UNION ALL
SELECT 'github_installations_total', COUNT(*)::bigint FROM github_installations;

-- -----------------------------------------------------------------------------
-- STEP 2: Transactional Vector Reset (Execute ONLY while workers are paused)
-- -----------------------------------------------------------------------------
-- Guard: In psql you may stop immediately if active sync jobs exist, then inspect
-- counts before running COMMIT (or issue ROLLBACK; to abort).
BEGIN;

-- 1. Remove legacy code chunks and their Gemini 768-dim vectors.
DELETE FROM code_chunks;

-- 2. Preserve memory_entries text/metadata; clear only stale embedding vectors.
UPDATE memory_entries
SET embedding = NULL
WHERE embedding IS NOT NULL;

-- 3. Reset repository indexing/idempotency markers so full Jina rebuild runs cleanly.
UPDATE repositories
SET
    last_indexed_commit_sha = NULL,
    active_commit_sha = NULL,
    active_index_generation = 'gen_0',
    sync_status = 'NOT_SYNCED',
    chunk_count = 0,
    last_sync_error = NULL;

-- Inspect transaction counts before committing (change COMMIT to ROLLBACK to abort):
SELECT 'post_tx_code_chunks' AS metric, COUNT(*)::bigint AS count FROM code_chunks
UNION ALL
SELECT 'post_tx_memory_embeddings_remaining', COUNT(*)::bigint FROM memory_entries WHERE embedding IS NOT NULL
UNION ALL
SELECT 'post_tx_repositories_preserved', COUNT(*)::bigint FROM repositories
UNION ALL
SELECT 'post_tx_users_preserved', COUNT(*)::bigint FROM users;

COMMIT;

-- -----------------------------------------------------------------------------
-- STEP 3: Post-Reset & Post-Rebuild Verification Queries
-- -----------------------------------------------------------------------------
-- Immediately after Step 2 COMMIT:
--   - code_chunks_remaining MUST be 0
--   - memory_entries_with_embedding MUST be 0
--   - repositories_not_synced MUST equal repositories_total
SELECT
    (SELECT COUNT(*) FROM code_chunks) AS code_chunks_remaining,
    (SELECT COUNT(*) FROM memory_entries WHERE embedding IS NOT NULL) AS memory_entries_with_embedding,
    (SELECT COUNT(*) FROM repositories WHERE sync_status = 'NOT_SYNCED') AS repositories_not_synced,
    (SELECT COUNT(*) FROM repositories) AS repositories_total,
    (SELECT COUNT(*) FROM users) AS users_preserved,
    (SELECT COUNT(*) FROM github_installations) AS installations_preserved;

-- After Jina reindexing completes (Step 10/11 verification):
--   - legacy_profile_chunks MUST be 0
--   - non_jina_model_chunks MUST be 0
--   - bad_dim_chunks MUST be 0
SELECT
    COUNT(*) AS total_code_chunks,
    COUNT(*) FILTER (WHERE COALESCE(metadata->>'embedding_profile_version', '') <> 'jina-code-v1') AS legacy_profile_chunks,
    COUNT(*) FILTER (WHERE COALESCE(metadata->>'embedding_model', '') <> 'jina-embeddings-v2-base-code') AS non_jina_model_chunks,
    COUNT(*) FILTER (WHERE vector_dims(embedding) <> 768) AS bad_dim_chunks
FROM code_chunks;
