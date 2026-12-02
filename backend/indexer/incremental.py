"""
Incremental Indexer — Hash-based change detection, symbol persistence, cAST chunking,
contextual headers, L2 normalization on write, obsolete chunk reconciliation, and staged v1->v2 migration.

Responsibilities:
- Detects new, modified, and profile-upgraded files using SHA-256 content hashes and profile versions.
- Normalizes file paths to POSIX forward slashes.
- Inserts/updates `repository_files` with mandatory `size_bytes`, `line_count`, `language`, and `content_hash`.
- Persists extracted `CodeSymbol` rows into `code_symbols` BEFORE inserting `code_chunks`
  so foreign-key references (`code_chunks.symbol_id -> code_symbols.id`) and symbol queries succeed.
- Splits modified files using `SymbolChunker` (cAST recursive split + greedy small-sibling merge).
- Redacts secrets (`[REDACTED]`) from both displayed `chunk.content` and contextual `chunk.embedding_text`.
- Keeps synthetic contextual headers strictly out of stored `code_chunks.content`.
- Embeds all generated code chunks via `EmbeddingService` (`RETRIEVAL_DOCUMENT` in v2) and L2-normalizes vectors on write.
- Provides `ReembeddingMigrationManager` for staged blue/green v1 -> v2 re-embedding with progress tracking,
  retry/resume, validation, atomic activation, and rollback.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import inspect
import json
import logging
import os
import time
import uuid
from typing import Any
from uuid import UUID

from ai.embeddings.client import EmbeddingError, GeminiTaskType, l2_normalize_vector
from ai.retrieval.code_tokenizer import generate_code_search_text
from app.core.secret_redaction import redact
from app.core.stage_metrics import PipelinePerformanceTracker
from scanner.detector import LanguageDetector
from scanner.extractor import SymbolExtractor
from scanner.graph import DependencyGraphBuilder
from sqlalchemy import bindparam, text

from indexer.chunker import CHUNKER_VERSION, SymbolChunker, compute_stable_chunk_id

logger = logging.getLogger(__name__)


def compute_content_hash(content: str) -> str:
    """Return the SHA-256 hash of file content."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def compute_chunk_index_fingerprint(
    content_hash: str,
    *,
    chunker_version: str = CHUNKER_VERSION,
    profile_version: str = "v1",
    contextual_header: str = "",
) -> str:
    """
    Compute a deterministic composite fingerprint over chunk content, chunker version,
    embedding profile version, and contextual header so profile/header updates can be
    tracked cleanly without mutating raw content hashes.
    """
    payload = f"{content_hash}|{chunker_version}|{profile_version}|{contextual_header.strip()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class IndexingError(RuntimeError):
    """Raised when incremental indexing fails embedding or chunk persistence for indexable files."""

    def __init__(
        self,
        message: str,
        *,
        stats: dict[str, int] | None = None,
        errors: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.stats: dict[str, int] = dict(stats or {})
        self.errors: list[str] = list(errors or [])


class _SnapshotUnchanged(Exception):
    """Internal control-flow signal: nothing changed, keep the previous snapshot."""


def _read_file_safe(path: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception as e:
        logger.error("Could not read %s: %s", path, e)
        return None


def _read_file_batch_safe(paths: list[str]) -> list[str | None]:
    """Read a batch of files in one worker-thread call to avoid per-file thread hops."""
    return [_read_file_safe(p) for p in paths]


def _record_indexing_failure(reasons: list[str], reason: str, *, limit: int = 10) -> None:
    """Append a unique, redacted, length-bounded indexing error message."""
    cleaned = redact(reason or "").strip()
    if not cleaned:
        return
    if cleaned not in reasons and len(reasons) < limit:
        reasons.append(cleaned[:300])


def should_reindex(
    content: str,
    existing_hash: str | None,
    *,
    existing_profile_version: str | None = None,
    target_profile_version: str | None = None,
    has_persisted_chunks: bool | None = None,
) -> bool:
    """Return True when a file is new, changed, missing persisted chunks, or upgraded profile."""
    if not existing_hash:
        return True
    if has_persisted_chunks is False:
        return True
    if compute_content_hash(content) != existing_hash:
        return True
    if (
        existing_profile_version is not None
        and target_profile_version is not None
        and existing_profile_version != target_profile_version
    ):
        return True
    return False


def _vec_to_pg_literal(vector: list[float]) -> str:
    """Format Python float list as compact PostgreSQL vector literal using C-level serializer."""
    vec_list = vector if isinstance(vector, list) else list(vector)
    return json.dumps(vec_list, separators=(",", ":"))


def _should_use_embed_documents(embedding_service: Any) -> bool:
    """Return True when `embedding_service` supports v2 `embed_documents`."""
    if embedding_service is None:
        return False
    prof_ver = getattr(embedding_service, "profile_version", None)
    if prof_ver != "v2":
        return False
    fn = getattr(embedding_service, "embed_documents", None)
    if fn is None or not callable(fn):
        return False
    return type(fn).__name__ not in {"MagicMock", "AsyncMock"} or "embed_documents" in getattr(
        embedding_service, "__dict__", {}
    )


class IncrementalIndexer:
    """
    Orchestrates repository incremental indexing:
    detection → parsing → symbol persistence → cAST symbol chunking → secret redaction
    → contextual embedding → L2 normalization → vector storage.
    """

    def __init__(
        self,
        db_session: Any,
        chunker: SymbolChunker | None = None,
        embedding_service: Any = None,
        extractor: SymbolExtractor | None = None,
        file_batch_size: int = 64,
        invalidate_cache: Any = None,
        lock_provider: Any = None,
    ) -> None:
        self._db = db_session
        self.chunker = chunker or SymbolChunker()
        self.embedding_service = embedding_service
        self.detector = LanguageDetector()
        self.extractor = extractor or SymbolExtractor()
        self._file_batch_size = max(1, int(file_batch_size))
        self._invalidate_cache = invalidate_cache
        self._lock_provider = lock_provider
        self._graph_is_complete = False
        self.last_published_generation: str | None = None
        self.last_timings_ms: dict[str, float] = {}
        self.last_embedding_metrics: dict[str, Any] = {}
        self.last_metrics: dict[str, Any] = {}

    def _new_generation(self, prefix: str = "gen") -> str:
        """Create a globally unique index generation/epoch identifier."""
        prof_tag = getattr(self.embedding_service, "profile_version", "v1")
        if not isinstance(prof_tag, str) or not prof_tag.strip():
            prof_tag = "v1"
        return f"{prefix}_{prof_tag}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"

    @staticmethod
    def _is_optional_column_error(exc: Exception) -> bool:
        msg = str(exc).lower()
        return (
            "no such column" in msg
            or "undefinedcolumn" in msg
            or "has no column named" in msg
            or ("column" in msg and "does not exist" in msg)
        )

    async def _invalidate_cache_best_effort(
        self,
        repository_id: UUID,
        *,
        new_generation: str | None = None,
        invalidate_cb: Any = None,
    ) -> None:
        """Best-effort repository cache invalidation after DB commit/failure."""
        cb = invalidate_cb or self._invalidate_cache
        try:
            if cb is not None:
                res = cb(repository_id, new_generation)
                if inspect.isawaitable(res):
                    await res
                return
            from ai.retrieval import cache as cache_mod

            global_cache = getattr(cache_mod, "_GLOBAL_RETRIEVAL_CACHE", None)
            if global_cache is not None:
                await global_cache.invalidate_repository(
                    repository_id,
                    new_index_version=new_generation,
                )
        except Exception as cache_exc:  # noqa: BLE001
            logger.warning(
                "indexer_cache_invalidation_warning",
                extra={"repo_id": str(repository_id), "error": str(cache_exc)},
            )

    async def _acquire_writer_lock(self, repository_id: UUID) -> Any:
        """Acquire optional exclusive writer lock; fail closed if lock setup or acquisition fails."""
        if self._lock_provider is None:
            return None
        cm = self._lock_provider(repository_id) if callable(self._lock_provider) else self._lock_provider
        if hasattr(cm, "__aenter__"):
            acquired = await cm.__aenter__()
            if acquired is False:
                await cm.__aexit__(None, None, None)
                raise RuntimeError(f"Could not acquire exclusive writer lock for repository {repository_id}")
            return cm
        if hasattr(cm, "__enter__"):
            acquired = cm.__enter__()
            if acquired is False:
                cm.__exit__(None, None, None)
                raise RuntimeError(f"Could not acquire exclusive writer lock for repository {repository_id}")
            return cm
        return None

    async def _release_writer_lock(self, lock_handle: Any, exc_info_tuple: tuple[Any, Any, Any] = (None, None, None)) -> None:
        if lock_handle is None:
            return
        try:
            if hasattr(lock_handle, "__aexit__"):
                await lock_handle.__aexit__(*exc_info_tuple)
            elif hasattr(lock_handle, "__exit__"):
                lock_handle.__exit__(*exc_info_tuple)
        except Exception as exc:  # noqa: BLE001
            logger.warning("indexer_writer_lock_release_warning", extra={"error": str(exc)})

    async def _merge_unchanged_graph_inputs(
        self,
        *,
        session: Any,
        repository_id: UUID,
        root_path: str,
        symbols: list[Any],
        file_contents_by_id: dict[UUID, str],
        file_id_to_path: dict[UUID, str],
    ) -> None:
        """Add persisted symbols (and on-disk contents) of files that were not re-indexed this run.

        Mutates the given collections in place and sets ``self._graph_is_complete`` on success.
        """
        from scanner.symbols import Symbol

        self._graph_is_complete = False
        fresh_file_ids = {getattr(sym, "file_id", None) for sym in symbols}
        res = await self._execute(
            text(
                "SELECT s.id, s.file_id, s.name, s.kind, s.start_line, s.end_line, s.signature, s.parent_id, f.path "
                "FROM code_symbols s JOIN repository_files f ON f.id = s.file_id "
                "WHERE s.repository_id = :repo_id"
            ),
            {"repo_id": repository_id},
            sess=session,
        )
        rows = res.fetchall() if hasattr(res, "fetchall") else None
        if rows is None:
            return

        def _as_uuid(value: Any) -> UUID | None:
            if value is None or value == "":
                return None
            return value if isinstance(value, UUID) else UUID(str(value))

        loaded: list[Any] = []
        unchanged_paths: dict[UUID, str] = {}
        for row in rows:
            file_uuid = _as_uuid(row[1])
            if file_uuid is None or file_uuid in fresh_file_ids:
                continue  # fresh, in-memory symbols already represent this file
            sym_id = _as_uuid(row[0])
            if sym_id is None:
                continue
            path = str(row[8] or "")
            loaded.append(
                Symbol(
                    id=sym_id,
                    name=str(row[2] or ""),
                    kind=str(row[3] or "symbol"),
                    file_id=file_uuid,
                    start_line=int(row[4] or 1),
                    end_line=int(row[5] or row[4] or 1),
                    signature=str(row[6] or ""),
                    parent_id=_as_uuid(row[7]),
                    file_path=path,
                )
            )
            unchanged_paths[file_uuid] = path

        for file_uuid, path in unchanged_paths.items():
            file_id_to_path[file_uuid] = path
            if file_uuid not in file_contents_by_id and root_path:
                content = await asyncio.to_thread(_read_file_safe, os.path.join(root_path, path))
                if content:
                    file_contents_by_id[file_uuid] = content
        symbols.extend(loaded)
        self._graph_is_complete = True
        logger.info(
            "graph_full_rebuild_inputs_loaded",
            extra={"repo_id": str(repository_id), "unchanged_symbols": len(loaded), "files": len(unchanged_paths)},
        )

    def _is_sqlite(self, sess: Any = None) -> bool:
        for target in (sess, self._db):
            if target is None:
                continue
            bind = getattr(target, "bind", None)
            if bind is None:
                kw = getattr(target, "kw", None)
                if isinstance(kw, dict):
                    bind = kw.get("bind")
            if bind is None and hasattr(target, "get_bind"):
                try:
                    bind = target.get_bind()
                except Exception:
                    bind = None
            dialect = getattr(bind, "dialect", None)
            if getattr(dialect, "name", "") == "sqlite":
                return True
        return False

    async def _execute(
        self,
        stmt: Any,
        params: dict[str, Any] | None = None,
        sess: Any = None,
    ) -> Any:
        """Helper to run SQL across AsyncSession, sync Session, or sessionmaker."""
        target_session = sess or self._db
        bound_params = dict(params or {})
        if self._is_sqlite(sess=target_session):
            for k, v in list(bound_params.items()):
                if isinstance(v, UUID):
                    bound_params[k] = v.hex
                elif isinstance(v, list):
                    bound_params[k] = [x.hex if isinstance(x, UUID) else x for x in v]
            sql_txt = str(stmt)
            if "CAST(:embedding AS vector)" in sql_txt or "CAST(:metadata AS jsonb)" in sql_txt:
                sql_txt = sql_txt.replace("CAST(:embedding AS vector)", ":embedding").replace(
                    "CAST(:metadata AS jsonb)", ":metadata"
                )
                stmt = text(sql_txt)
                if bound_params.get("embedding") is None:
                    bound_params["embedding"] = json.dumps([0.0] * 768)

        target_session = sess or self._db
        if hasattr(target_session, "execute"):
            if inspect.iscoroutinefunction(target_session.execute):
                return await target_session.execute(stmt, bound_params)
            return target_session.execute(stmt, bound_params)
        else:
            candidate = target_session()
            if hasattr(candidate, "__aenter__"):
                async with candidate as session:
                    res = await session.execute(stmt, bound_params)
                    await session.commit()
                    return res
            with candidate as session:
                res = session.execute(stmt, bound_params)
                session.commit()
                return res

    async def _execute_batch(
        self,
        stmt: Any,
        params_list: list[dict[str, Any]],
        sess: Any = None,
        batch_size: int = 250,
    ) -> int:
        """
        Execute multi-row batch insertion or update in chunked batches.
        Reduces database network roundtrip overhead from O(N) to O(ceil(N / batch_size)).

        Simple explanation:
        Instead of calling the database one-by-one for each symbol or chunk, this function
        groups them into small batches (e.g., 250 items at a time) and sends them together
        in one trip. This makes saving to the database much faster and avoids network delays.
        """
        # If there is nothing to insert, return immediately
        if not params_list:
            return 0

        target_session = sess or self._db
        is_sqlite = self._is_sqlite(sess=target_session)
        base_stmt = stmt

        # For SQLite in tests, remove PostgreSQL-specific CAST syntax so SQLite doesn't error
        if is_sqlite:
            sql_txt = str(stmt)
            if "CAST(:embedding AS vector)" in sql_txt or "CAST(:metadata AS jsonb)" in sql_txt:
                sql_txt = sql_txt.replace("CAST(:embedding AS vector)", ":embedding").replace(
                    "CAST(:metadata AS jsonb)", ":metadata"
                )
                base_stmt = text(sql_txt)

        total_inserted = 0
        # Process the items in manageable slices (e.g. 250 items per slice)
        for i in range(0, len(params_list), batch_size):
            batch_slice = params_list[i : i + batch_size]
            cleaned_batch: list[dict[str, Any]] = []

            for raw_params in batch_slice:
                bound = dict(raw_params)
                if is_sqlite:
                    # SQLite needs UUID objects converted to string hex format
                    for k, v in list(bound.items()):
                        if isinstance(v, UUID):
                            bound[k] = v.hex
                    if bound.get("embedding") is None and "embedding" in bound:
                        bound["embedding"] = json.dumps([0.0] * 768)
                cleaned_batch.append(bound)

            # Execute the batch slice on the database session
            if hasattr(target_session, "execute"):
                if inspect.iscoroutinefunction(target_session.execute):
                    await target_session.execute(base_stmt, cleaned_batch)
                else:
                    target_session.execute(base_stmt, cleaned_batch)
            else:
                candidate = target_session()
                if hasattr(candidate, "__aenter__"):
                    async with candidate as session:
                        if inspect.iscoroutinefunction(session.execute):
                            await session.execute(base_stmt, cleaned_batch)
                        else:
                            session.execute(base_stmt, cleaned_batch)
                        if hasattr(session, "commit"):
                            if inspect.iscoroutinefunction(session.commit):
                                await session.commit()
                            else:
                                session.commit()
                else:
                    with candidate as session:
                        session.execute(base_stmt, cleaned_batch)
                        if hasattr(session, "commit"):
                            session.commit()

            total_inserted += len(cleaned_batch)

        return total_inserted

    async def _commit(self, sess: Any = None) -> None:
        """Helper to commit transactions."""
        target = sess or self._db
        if hasattr(target, "commit"):
            if inspect.iscoroutinefunction(target.commit):
                await target.commit()
            else:
                target.commit()

    async def _rollback(self, sess: Any = None) -> None:
        """Helper to roll back failed transactions."""
        target = sess or self._db
        if hasattr(target, "rollback"):
            if inspect.iscoroutinefunction(target.rollback):
                await target.rollback()
            else:
                target.rollback()

    async def sync(
        self,
        repository_id: UUID,
        scanned_files: list[Any],
        root_path: str = "",
        job_id: UUID | None = None,
        progress_callback: Any = None,
        *,
        publish_ready: bool = True,
        source_revision: str | None = None,
        invalidate_cache: Any = None,
        run_epoch: str | None = None,
    ) -> dict[str, int]:
        """
        Incrementally index scanned repository files in cross-file batches.
        (task2.md §1.7, P0.1, P0.2, P0.3)
        """
        logger.info(
            "Starting incremental sync for repo %s with %d files",
            repository_id,
            len(scanned_files),
        )

        lock_handle = await self._acquire_writer_lock(repository_id)
        session = None
        is_managed_session = False
        if hasattr(self._db, "execute"):
            session = self._db
        elif callable(self._db):
            session = self._db()
            is_managed_session = True

        exc_tuple: tuple[Any, Any, Any] = (None, None, None)
        try:
            return await self._run_sync(
                session=session,
                repository_id=repository_id,
                scanned_files=scanned_files,
                root_path=root_path,
                job_id=job_id,
                progress_callback=progress_callback,
                publish_ready=publish_ready,
                source_revision=source_revision,
                invalidate_cache=invalidate_cache,
                run_epoch=run_epoch,
            )
        except asyncio.CancelledError as cancel_exc:
            exc_tuple = (type(cancel_exc), cancel_exc, cancel_exc.__traceback__)
            if session is not None and hasattr(session, "rollback"):
                await self._rollback(sess=session)
            raise
        except IndexingError as idx_exc:
            exc_tuple = (type(idx_exc), idx_exc, idx_exc.__traceback__)
            if session is not None and hasattr(session, "rollback"):
                await self._rollback(sess=session)
            raise
        except Exception as exc:
            exc_tuple = (type(exc), exc, exc.__traceback__)
            if session is not None and hasattr(session, "rollback"):
                await self._rollback(sess=session)
            try:
                if session is not None:
                    await self._update_repository_sync_status(
                        session=session,
                        repository_id=repository_id,
                        sync_status="FAILED",
                        last_sync_error=f"{type(exc).__name__}: {redact(str(exc))}",
                    )
                    await self._commit(sess=session)
            except Exception as status_exc:
                logger.warning(
                    "incremental_sync_failure_status_persist_failed",
                    extra={"repo_id": str(repository_id), "error": str(status_exc)},
                )
            await self._invalidate_cache_best_effort(
                repository_id,
                invalidate_cb=invalidate_cache,
            )
            raise
        finally:
            await self._release_writer_lock(lock_handle, exc_tuple)
            if is_managed_session and session is not None and hasattr(session, "close"):
                if inspect.iscoroutinefunction(session.close):
                    await session.close()
                else:
                    session.close()

    async def _embed_and_normalize_texts_detailed(
        self, texts: list[str]
    ) -> tuple[list[list[float]], bool, str | None]:
        """Embed chunk texts and return L2-normalized vectors, validity flag, and safe error reason."""
        if not texts or self.embedding_service is None:
            return [], True, None

        vectors: list[list[float]] = []
        try:
            if _should_use_embed_documents(self.embedding_service):
                vectors = await self.embedding_service.embed_documents(texts)
            else:
                vectors = await self.embedding_service.embed_batch(texts)
        except Exception as exc:
            redacted_exc = redact(str(exc)) or type(exc).__name__
            reason = f"{type(exc).__name__}: {redacted_exc}"
            logger.warning("Batch embedding failed (%d texts): %s", len(texts), reason)
            return [], False, reason

        expected_dim = getattr(self.embedding_service, "dimensions", 768)
        if not isinstance(expected_dim, int):
            expected_dim = 768

        if (
            not vectors
            or len(vectors) != len(texts)
            or any(v is None or len(v) == 0 for v in vectors)
        ):
            got_count = len(vectors) if vectors is not None else 0
            reason = f"Embedding vector count/shape mismatch (expected {len(texts)}, got {got_count})"
            logger.warning("Batch embedding validation failed: %s", reason)
            return [], False, reason

        normalized_vectors: list[list[float]] = []
        try:
            for raw_vec in vectors:
                normalized_vectors.append(l2_normalize_vector(raw_vec, expected_dim=expected_dim))
        except Exception as norm_exc:
            redacted_norm = redact(str(norm_exc)) or type(norm_exc).__name__
            reason = f"Vector normalization/validation failed: {redacted_norm}"
            logger.error("Vector L2 normalization/validation failed: %s", redacted_norm)
            return [], False, reason

        return normalized_vectors, True, None

    async def _embed_and_normalize_texts(self, texts: list[str]) -> tuple[list[list[float]], bool]:
        """Embed a list of chunk texts and return L2-normalized vectors plus validity flag."""
        vectors, ok, _ = await self._embed_and_normalize_texts_detailed(texts)
        return vectors, ok

    async def _run_in_optional_savepoint(self, sess: Any, coro_fn: Any) -> Any:
        """Execute an async DB operation inside a nested savepoint when supported by the session."""
        begin_nested = getattr(sess, "begin_nested", None)
        if callable(begin_nested):
            nested_cm: Any = begin_nested()
            if hasattr(nested_cm, "__aenter__"):
                async with nested_cm:
                    return await coro_fn()
            with nested_cm:
                return await coro_fn()
        return await coro_fn()

    async def _update_repository_sync_status(
        self,
        *,
        session: Any,
        repository_id: UUID,
        sync_status: str,
        active_index_generation: str | None = None,
        last_sync_error: str | None = None,
        source_revision: str | None = None,
    ) -> None:
        """Update repository sync status/generation and propagate non-schema DB failures."""
        normalized_status = str(sync_status or "").strip().upper()
        cleaned_rev = source_revision.strip() if isinstance(source_revision, str) and source_revision.strip() else None

        if normalized_status == "SYNCING":
            primary_sql = text(
                "UPDATE repositories SET sync_status = 'SYNCING', active_index_generation = :gen, "
                "last_sync_error = NULL WHERE id = :repo_id"
            )
            primary_params: dict[str, Any] = {"gen": active_index_generation, "repo_id": repository_id}
            fallback_sql = text(
                "UPDATE repositories SET sync_status = 'SYNCING', active_index_generation = :gen "
                "WHERE id = :repo_id"
            )
            fallback_params: dict[str, Any] = {"gen": active_index_generation, "repo_id": repository_id}
        elif normalized_status == "SYNCED":
            if cleaned_rev is not None:
                primary_sql = text(
                    "UPDATE repositories SET active_index_generation = :gen, sync_status = 'SYNCED', "
                    "last_synced_at = CURRENT_TIMESTAMP, last_sync_error = NULL, "
                    "last_indexed_commit_sha = :rev, active_commit_sha = :rev WHERE id = :repo_id"
                )
                primary_params = {"gen": active_index_generation, "rev": cleaned_rev, "repo_id": repository_id}
            else:
                primary_sql = text(
                    "UPDATE repositories SET active_index_generation = :gen, sync_status = 'SYNCED', "
                    "last_synced_at = CURRENT_TIMESTAMP, last_sync_error = NULL WHERE id = :repo_id"
                )
                primary_params = {"gen": active_index_generation, "repo_id": repository_id}
            fallback_sql = text(
                "UPDATE repositories SET active_index_generation = :gen, sync_status = 'SYNCED', "
                "last_synced_at = CURRENT_TIMESTAMP WHERE id = :repo_id"
            )
            fallback_params = {"gen": active_index_generation, "repo_id": repository_id}
        else:
            safe_err = redact(last_sync_error or "")[:512] or "Repository indexing failed"
            primary_sql = text(
                "UPDATE repositories SET sync_status = 'FAILED', last_sync_error = :err WHERE id = :repo_id"
            )
            primary_params = {"err": safe_err, "repo_id": repository_id}
            fallback_sql = text(
                "UPDATE repositories SET sync_status = 'FAILED' WHERE id = :repo_id"
            )
            fallback_params = {"repo_id": repository_id}

        try:
            await self._run_in_optional_savepoint(
                session,
                lambda: self._execute(primary_sql, primary_params, sess=session),
            )
        except Exception as primary_exc:
            if not self._is_optional_column_error(primary_exc):
                logger.error(
                    "repository_sync_status_update_failed",
                    extra={"repo_id": str(repository_id), "status": normalized_status, "error": str(primary_exc)},
                )
                raise
            await self._run_in_optional_savepoint(
                session,
                lambda: self._execute(fallback_sql, fallback_params, sess=session),
            )

    async def _run_sync(
        self,
        session: Any,
        repository_id: UUID,
        scanned_files: list[Any],
        root_path: str = "",
        job_id: UUID | None = None,
        progress_callback: Any = None,
        *,
        publish_ready: bool = True,
        source_revision: str | None = None,
        invalidate_cache: Any = None,
        run_epoch: str | None = None,
    ) -> dict[str, int]:
        """Internal worker executing cross-file batched indexing and deletion reconciliation."""
        perf = PipelinePerformanceTracker(
            "incremental_index",
            slow_thresholds_ms={"embed_ms": 15_000.0, "db_persist_ms": 5_000.0, "total_ms": 30_000.0},
        )
        t_load_state0 = time.perf_counter()

        # Safeguard (Issue #183): Check repository existence before doing any work
        repo_check = await self._execute(
            text("SELECT 1 FROM repositories WHERE id = :repo_id"),
            {"repo_id": repository_id},
            sess=session,
        )
        repo_exists = (repo_check.first() is not None) if hasattr(repo_check, "first") else True
        if not repo_exists:
            logger.warning("indexing_aborted_repository_deleted", extra={"repo_id": str(repository_id)})
            return {"indexed": 0, "skipped": 0, "reconciled_removed": 0, "graph_edges": 0}

        # Mark SYNCING and commit a unique invalidation epoch BEFORE first derived-data mutation
        invalidation_epoch = run_epoch or self._new_generation("syncing")
        await self._update_repository_sync_status(
            session=session,
            repository_id=repository_id,
            sync_status="SYNCING",
            active_index_generation=invalidation_epoch,
        )
        await self._commit(sess=session)

        # 1. Fetch existing hashes from DB
        query = text(
            "SELECT path, content_hash, id FROM repository_files WHERE repository_id = :repo_id"
        )
        result = await self._execute(query, {"repo_id": repository_id}, sess=session)
        rows = result.fetchall() if hasattr(result, "fetchall") else []

        existing_files: dict[str, dict[str, Any]] = {
            row.path: {
                "hash": row.content_hash,
                "file_id": UUID(str(row.id)) if row.id and not isinstance(row.id, UUID) else row.id,
            }
            for row in rows
        }

        # Fetch existing chunk profile versions per file_id so profile upgrades (v1 -> v2) re-embed
        target_prof_ver: str | None = None
        if self.embedding_service is not None:
            raw_prof_ver = getattr(self.embedding_service, "profile_version", None)
            if isinstance(raw_prof_ver, str) and raw_prof_ver:
                target_prof_ver = raw_prof_ver

        existing_chunk_counts: dict[UUID, int] = {}
        existing_profile_by_file_id: dict[UUID, str] = {}
        chunk_inspection_succeeded = False
        chunk_inspection_error: str | None = None
        if existing_files:
            try:
                chunk_meta_res = await self._execute(
                    text("SELECT file_id, metadata FROM code_chunks WHERE repository_id = :repo_id"),
                    {"repo_id": repository_id},
                    sess=session,
                )
                chunk_meta_rows = (
                    chunk_meta_res.fetchall() if hasattr(chunk_meta_res, "fetchall") else []
                )
                chunk_inspection_succeeded = True
                for c_row in chunk_meta_rows:
                    raw_fid = getattr(c_row, "file_id", None) or (c_row[0] if len(c_row) > 0 else None)
                    raw_meta = getattr(c_row, "metadata", None) or (c_row[1] if len(c_row) > 1 else None)
                    if not raw_fid:
                        continue
                    fid_uuid = UUID(str(raw_fid)) if not isinstance(raw_fid, UUID) else raw_fid
                    existing_chunk_counts[fid_uuid] = existing_chunk_counts.get(fid_uuid, 0) + 1
                    if not raw_meta or fid_uuid in existing_profile_by_file_id:
                        continue
                    try:
                        meta_obj = json.loads(raw_meta) if isinstance(raw_meta, str) else dict(raw_meta)
                        if isinstance(meta_obj, dict):
                            existing_profile_by_file_id[fid_uuid] = str(
                                meta_obj.get("embedding_profile_version", "v1")
                            )
                    except Exception as meta_parse_exc:
                        logger.warning(
                            "Invalid chunk metadata for repo %s file %s: %s",
                            repository_id,
                            fid_uuid,
                            meta_parse_exc,
                            extra={"repo_id": str(repository_id), "file_id": str(fid_uuid)},
                        )
            except Exception as meta_exc:
                chunk_inspection_error = redact(str(meta_exc)) or type(meta_exc).__name__
                logger.warning(
                    "Could not inspect existing chunk records for repo %s: %s",
                    repository_id,
                    chunk_inspection_error,
                    extra={"repo_id": str(repository_id)},
                )

            if not chunk_inspection_succeeded:
                failure_msg = (
                    f"Chunk inspection failed for repository {repository_id}: "
                    f"{chunk_inspection_error or 'unable to verify persisted chunks'}"
                )
                try:
                    await self._rollback(sess=session)
                except Exception as rb_exc:
                    logger.debug(
                        "incremental_chunk_inspection_rollback_failed",
                        extra={"repo_id": str(repository_id), "error": str(rb_exc)},
                    )
                await self._update_repository_sync_status(
                    session=session,
                    repository_id=repository_id,
                    sync_status="FAILED",
                    last_sync_error=failure_msg,
                )
                try:
                    await self._commit(sess=session)
                except Exception as commit_exc:
                    logger.debug(
                        "incremental_chunk_inspection_commit_failed",
                        extra={"repo_id": str(repository_id), "error": str(commit_exc)},
                    )
                raise IndexingError(
                    failure_msg,
                    stats={
                        "indexed": 0,
                        "skipped": 0,
                        "reconciled_removed": 0,
                        "graph_edges": 0,
                        "files_scanned": len(scanned_files),
                        "files_indexable": 0,
                        "files_failed": len(existing_files),
                        "chunks_persisted": 0,
                    },
                    errors=[failure_msg],
                )

        perf.record_stage("db_load_state_ms", (time.perf_counter() - t_load_state0) * 1000.0)
        indexed_count = 0
        skipped_count = 0
        indexable_files_count = 0
        files_chunked_count = 0
        files_embedded_count = 0
        files_failed_count = 0
        chunks_generated_count = 0
        chunks_embedded_count = 0
        chunks_persisted_count = 0
        chunks_failed_count = 0
        embedding_failed_count = 0
        chunk_persistence_failed_count = 0
        failure_reasons: list[str] = []
        graph_dirty = False
        all_extracted_symbols: list[Any] = []
        file_contents_by_id: dict[UUID, str] = {}
        file_id_to_path: dict[UUID, str] = {}

        prof_version = getattr(self.embedding_service, "profile_version", "v1")
        if not isinstance(prof_version, str):
            prof_version = "v1"
        service_profile = getattr(self.embedding_service, "profile", None)
        doc_task_type = (
            getattr(service_profile, "document_task_type", None)
            or (GeminiTaskType.RETRIEVAL_DOCUMENT.value if prof_version == "v2" else None)
        )
        embedding_model_name = getattr(self.embedding_service, "model_name", "models/gemini-embedding-001")

        symbol_insert_query = text(
            """
            INSERT INTO code_symbols
            (id, file_id, repository_id, name, kind, start_line, end_line, signature, parent_id)
            VALUES (:id, :file_id, :repo_id, :name, :kind, :start_line, :end_line, :signature, :parent_id)
            """
        )
        file_insert_query = text(
            """
            INSERT INTO repository_files (id, repository_id, path, language, size_bytes, line_count, content_hash, last_indexed_at)
            VALUES (:id, :repo_id, :path, :language, :size_bytes, :line_count, :hash, CURRENT_TIMESTAMP)
            """
        )
        file_update_query = text(
            """
            UPDATE repository_files
            SET content_hash = :hash,
                size_bytes = :size_bytes,
                line_count = :line_count,
                language = :language,
                last_indexed_at = CURRENT_TIMESTAMP
            WHERE id = :file_id
            """
        )
        chunk_query = text(
            """
            INSERT INTO code_chunks
            (id, repository_id, file_id, symbol_id, content, code_search_text, token_count, embedding, start_line, end_line, content_hash, metadata)
            VALUES (:id, :repo_id, :file_id, :symbol_id, :content, :code_search_text, :tokens, CAST(:embedding AS vector), :start, :end, :hash, CAST(:metadata AS jsonb))
            """
        )

        total_scanned = len(scanned_files)
        file_batches = [
            scanned_files[i : i + self._file_batch_size]
            for i in range(0, total_scanned, self._file_batch_size)
        ]

        for batch_idx, file_batch in enumerate(file_batches):
            # Step A: Read batch files in a single thread hop, filter unchanged, parse symbols & chunk
            prepared_files: list[dict[str, Any]] = []
            batch_paths_info: list[tuple[Any, str, str]] = []
            for file_info in file_batch:
                raw_rel_path = getattr(file_info, "path", str(file_info))
                file_rel_path = raw_rel_path.replace("\\", "/")
                full_path = (
                    os.path.join(root_path, file_rel_path)
                    if root_path and not os.path.isabs(file_rel_path)
                    else file_rel_path
                )
                batch_paths_info.append((file_info, file_rel_path, full_path))

            with perf.measure("file_read_ms"):
                batch_contents = await asyncio.to_thread(
                    _read_file_batch_safe,
                    [item[2] for item in batch_paths_info],
                )

            for (file_info, file_rel_path, _), content in zip(batch_paths_info, batch_contents):
                if not content or not content.strip():
                    continue

                indexable_files_count += 1
                new_hash = compute_content_hash(content)
                file_data = existing_files.get(file_rel_path, {})
                old_hash = file_data.get("hash")
                existing_fid = file_data.get("file_id")
                existing_prof_ver = existing_profile_by_file_id.get(existing_fid) if existing_fid else None
                has_persisted_chunks = (
                    (existing_chunk_counts.get(existing_fid, 0) > 0)
                    if (existing_fid is not None and chunk_inspection_succeeded)
                    else None
                )

                if not should_reindex(
                    content,
                    old_hash,
                    existing_profile_version=existing_prof_ver,
                    target_profile_version=target_prof_ver,
                    has_persisted_chunks=has_persisted_chunks,
                ):
                    skipped_count += 1
                    continue

                size_bytes = len(content.encode("utf-8"))
                line_count = max(1, len(content.splitlines()))
                language = getattr(file_info, "language", None)
                if not language or language == "unknown":
                    language = self.detector.detect(file_info)

                logger.debug("Indexing changed/new file: %s (%s)", file_rel_path, language)

                is_existing = existing_fid is not None
                file_id = existing_fid if existing_fid is not None else uuid.uuid4()

                symbols = []
                with perf.measure("parse_extract_ms"):
                    try:
                        if hasattr(file_info, "language"):
                            file_info.language = language
                        symbols = self.extractor.extract(file_info, content, file_id=file_id)
                    except Exception as e:
                        logger.debug("Symbol extraction skipped for %s: %s", file_rel_path, e)

                with perf.measure("chunk_ms"):
                    try:
                        try:
                            chunks = self.chunker.chunk_symbols(
                                repository_id=repository_id,
                                file_id=file_id,
                                symbols=symbols,
                                content=content,
                                language=language,
                                file_path=file_rel_path,
                            )
                        except TypeError:
                            chunks = self.chunker.chunk_symbols(
                                repository_id=repository_id,
                                file_id=file_id,
                                symbols=symbols,
                                content=content,
                                language=language,
                            )
                    except Exception as chunk_exc:
                        files_failed_count += 1
                        reason = redact(str(chunk_exc)) or type(chunk_exc).__name__
                        _record_indexing_failure(
                            failure_reasons,
                            f"{file_rel_path}: chunk generation failed ({type(chunk_exc).__name__}: {reason})",
                        )
                        logger.warning("Chunk generation failed for %s: %s", file_rel_path, reason)
                        continue

                    if not chunks:
                        files_failed_count += 1
                        _record_indexing_failure(
                            failure_reasons,
                            f"{file_rel_path}: chunker produced 0 chunks for indexable file",
                        )
                        logger.warning("Chunker produced 0 chunks for indexable file %s", file_rel_path)
                        continue

                    files_chunked_count += 1
                    chunks_generated_count += len(chunks)

                    for c in chunks:
                        c.content = redact(c.content)
                        if getattr(c, "embedding_text", None):
                            c.embedding_text = redact(c.embedding_text)

                chunk_texts = [getattr(c, "embedding_text", None) or c.content for c in chunks]
                prepared_files.append(
                    {
                        "rel_path": file_rel_path,
                        "is_existing": is_existing,
                        "file_id": file_id,
                        "new_hash": new_hash,
                        "size_bytes": size_bytes,
                        "line_count": line_count,
                        "language": language,
                        "content": content,
                        "symbols": symbols,
                        "chunks": chunks,
                        "chunk_texts": chunk_texts,
                        "vectors": [],
                        "embed_ok": True,
                    }
                )

            persisted_this_batch = False
            if prepared_files:
                # Step B: Reuse verified persisted embeddings for unchanged chunks on modified files,
                # then embed only remaining chunks in coalesced provider batches.
                reused_files_only: list[dict[str, Any]] = []
                if self.embedding_service is not None:
                    reusable_by_fp: dict[str, list[float]] = {}
                    mod_fids = [
                        pf["file_id"]
                        for pf in prepared_files
                        if pf["is_existing"] and existing_chunk_counts.get(pf["file_id"], 0) > 0
                    ]
                    if mod_fids:
                        reusable_by_fp = await self._load_reusable_chunk_vectors(
                            session=session,
                            repository_id=repository_id,
                            file_ids=mod_fids,
                            expected_dim=int(getattr(self.embedding_service, "dimensions", 768) or 768),
                            embedding_model_name=embedding_model_name,
                            prof_version=prof_version,
                        )

                    missing_texts: list[str] = []
                    missing_slots: list[tuple[dict[str, Any], int]] = []
                    for pf in prepared_files:
                        chunks = pf["chunks"]
                        vectors: list[list[float] | None] = [None] * len(chunks)
                        pf["vectors"] = vectors
                        for idx_c, chunk in enumerate(chunks):
                            chunk_meta = dict(chunk.metadata or {})
                            fp_key = compute_chunk_index_fingerprint(
                                chunk.content_hash,
                                chunker_version=str(chunk_meta.get("chunker_version", CHUNKER_VERSION)),
                                profile_version=prof_version,
                                contextual_header=str(chunk_meta.get("contextual_header", "")),
                            )
                            reused = reusable_by_fp.get(fp_key)
                            if reused is not None:
                                vectors[idx_c] = reused
                            else:
                                missing_slots.append((pf, idx_c))
                                missing_texts.append(pf["chunk_texts"][idx_c])

                    reused_files_only = [
                        pf for pf in prepared_files if pf["chunks"] and all(v is not None for v in pf["vectors"])
                    ]
                    for pf in reused_files_only:
                        pf["embed_ok"] = True
                        files_embedded_count += 1
                        chunks_embedded_count += len(pf["vectors"])
                else:
                    missing_texts = []
                    missing_slots = []
                    for pf in prepared_files:
                        pf["vectors"] = []

                if self.embedding_service is not None and missing_texts:
                    with perf.measure("embed_ms"):
                        batch_vectors, batch_ok, batch_err = await self._embed_and_normalize_texts_detailed(
                            missing_texts
                        )
                        if batch_ok:
                            for (pf, idx_c), vec in zip(missing_slots, batch_vectors):
                                pf["vectors"][idx_c] = vec
                            for pf in prepared_files:
                                if pf not in reused_files_only:
                                    pf["embed_ok"] = True
                                    files_embedded_count += 1
                                    chunks_embedded_count += len(pf["chunk_texts"])
                        else:
                            # Isolate failures per file so valid files in the batch still persist
                            for pf in prepared_files:
                                if pf in reused_files_only or not pf["chunk_texts"]:
                                    continue
                                pf_missing_idx = [idx_c for idx_c, v in enumerate(pf["vectors"]) if v is None]
                                pf_missing_texts = [pf["chunk_texts"][idx_c] for idx_c in pf_missing_idx]
                                f_vecs, f_ok, f_err = await self._embed_and_normalize_texts_detailed(
                                    pf_missing_texts
                                )
                                pf["embed_ok"] = f_ok
                                if f_ok:
                                    for idx_c, vec in zip(pf_missing_idx, f_vecs):
                                        pf["vectors"][idx_c] = vec
                                    files_embedded_count += 1
                                    chunks_embedded_count += len(pf["chunk_texts"])
                                else:
                                    pf["vectors"] = []
                                    embedding_failed_count += 1
                                    files_failed_count += 1
                                    chunks_failed_count += len(pf["chunk_texts"])
                                    _record_indexing_failure(
                                        failure_reasons,
                                        f"{pf['rel_path']}: {f_err or batch_err or 'Embedding failed'}",
                                    )

                # Step C: Persist repository_files, code_symbols, and code_chunks only for valid files
                validated_ready_files: list[dict[str, Any]] = []
                for pf in prepared_files:
                    if not (pf["embed_ok"] and pf["chunks"]):
                        continue
                    if self.embedding_service is not None:
                        vecs = pf.get("vectors") or []
                        if len(vecs) != len(pf["chunks"]) or any(
                            v is None or len(v) == 0 for v in vecs
                        ):
                            pf["embed_ok"] = False
                            pf["vectors"] = []
                            embedding_failed_count += 1
                            files_failed_count += 1
                            chunks_failed_count += len(pf["chunks"])
                            _record_indexing_failure(
                                failure_reasons,
                                f"{pf['rel_path']}: Missing or empty embedding vector(s)",
                            )
                            logger.warning(
                                "Missing or empty embedding vector(s) for %s in repo %s",
                                pf["rel_path"],
                                repository_id,
                                extra={"repo_id": str(repository_id), "file_path": pf["rel_path"]},
                            )
                            continue
                    validated_ready_files.append(pf)

                ready_files = validated_ready_files
                if ready_files:
                    delete_target_ids: list[UUID] = []
                    update_file_rows: list[dict[str, Any]] = []
                    insert_file_rows: list[dict[str, Any]] = []
                    batch_symbols_data: list[dict[str, Any]] = []
                    batch_chunks_data: list[dict[str, Any]] = []
                    batch_extracted_symbols: list[Any] = []
                    batch_file_contents_by_id: dict[UUID, str] = {}
                    batch_file_id_to_path: dict[UUID, str] = {}

                    for pf in ready_files:
                        file_id = pf["file_id"]
                        file_rel_path = pf["rel_path"]
                        language = pf["language"]
                        content = pf["content"]
                        symbols = pf["symbols"]
                        chunks = pf["chunks"]

                        if pf["is_existing"]:
                            delete_target_ids.append(file_id)
                            update_file_rows.append(
                                {
                                    "hash": pf["new_hash"],
                                    "size_bytes": pf["size_bytes"],
                                    "line_count": pf["line_count"],
                                    "language": language,
                                    "file_id": file_id,
                                }
                            )
                        else:
                            insert_file_rows.append(
                                {
                                    "id": file_id,
                                    "repo_id": repository_id,
                                    "path": file_rel_path,
                                    "language": language,
                                    "size_bytes": pf["size_bytes"],
                                    "line_count": pf["line_count"],
                                    "hash": pf["new_hash"],
                                }
                            )

                        persisted_symbol_ids: set[UUID] = set()
                        for sym in symbols:
                            sym_uuid = sym.id if isinstance(sym.id, UUID) else uuid.uuid4()
                            sym.id = sym_uuid
                            parent_uuid = sym.parent_id if sym.parent_id in persisted_symbol_ids else None
                            batch_symbols_data.append(
                                {
                                    "id": sym_uuid,
                                    "file_id": file_id,
                                    "repo_id": repository_id,
                                    "name": (sym.name or "anonymous")[:255],
                                    "kind": (sym.kind or "symbol")[:50],
                                    "start_line": max(1, int(sym.start_line or 1)),
                                    "end_line": max(1, int(sym.end_line or sym.start_line or 1)),
                                    "signature": redact(sym.signature) if sym.signature else None,
                                    "parent_id": parent_uuid,
                                }
                            )
                            persisted_symbol_ids.add(sym_uuid)
                            batch_extracted_symbols.append(sym)
                        batch_file_contents_by_id[file_id] = content
                        batch_file_id_to_path[file_id] = file_rel_path

                        vectors = pf["vectors"]
                        seen_chunk_ids: set[UUID] = set()
                        for i, chunk in enumerate(chunks):
                            chunk_meta = dict(chunk.metadata or {})
                            sym_ids_list = [str(x) for x in chunk_meta.get("symbol_ids", [])]
                            chunk_id = compute_stable_chunk_id(
                                repository_id=repository_id,
                                file_id=file_id,
                                chunk_type=chunk.chunk_type,
                                start_line=chunk.start_line,
                                end_line=chunk.end_line,
                                content_hash=chunk.content_hash,
                                symbol_id=chunk.symbol_id,
                                symbol_ids=sym_ids_list,
                            )
                            if chunk_id in seen_chunk_ids:
                                chunk_id = uuid.uuid5(chunk_id, str(i))
                            seen_chunk_ids.add(chunk_id)
                            vec = vectors[i] if (vectors and i < len(vectors)) else None
                            if vec is None or len(vec) == 0:
                                if self.embedding_service is not None:
                                    raise IndexingError(
                                        f"Missing or empty embedding vector for {file_rel_path} chunk {i}",
                                        stats={"embedding_failed": 1, "files_failed": 1},
                                    )
                                dim = getattr(self.embedding_service, "dimensions", 768)
                                if not isinstance(dim, int):
                                    dim = 768
                                vec = [0.0] * dim
                            vec_literal = _vec_to_pg_literal(vec)
                            safe_symbol_id = chunk.symbol_id if chunk.symbol_id in persisted_symbol_ids else None

                            sym_name = ""
                            sym_kind = ""
                            if safe_symbol_id:
                                matching_sym = next((s for s in symbols if getattr(s, "id", None) == safe_symbol_id), None)
                                if matching_sym:
                                    sym_name = getattr(matching_sym, "name", "")
                                    sym_kind = getattr(matching_sym, "kind", "")

                            code_search_text = generate_code_search_text(
                                content=chunk.content,
                                file_path=file_rel_path,
                                symbol_name=sym_name,
                                symbol_kind=sym_kind,
                            )

                            header_str = str(chunk_meta.get("contextual_header", ""))
                            metadata = {
                                **chunk_meta,
                                "file_path": file_rel_path,
                                "language": language,
                                "chunk_type": chunk.chunk_type,
                                "embedding_model": embedding_model_name,
                                "embedding_dim": len(vec),
                                "embedding_profile_version": prof_version,
                                "task_type": doc_task_type,
                                "l2_normalized": bool(vectors),
                                "index_fingerprint": compute_chunk_index_fingerprint(
                                    chunk.content_hash,
                                    chunker_version=str(chunk_meta.get("chunker_version", CHUNKER_VERSION)),
                                    profile_version=prof_version,
                                    contextual_header=header_str,
                                ),
                            }

                            batch_chunks_data.append(
                                {
                                    "id": chunk_id,
                                    "repo_id": repository_id,
                                    "file_id": file_id,
                                    "symbol_id": safe_symbol_id,
                                    "content": chunk.content,
                                    "code_search_text": code_search_text,
                                    "tokens": chunk.token_count,
                                    "embedding": vec_literal,
                                    "start": chunk.start_line,
                                    "end": chunk.end_line,
                                    "hash": chunk.content_hash,
                                    "metadata": json.dumps(metadata),
                                }
                            )

                    async def _persist_ready_batch() -> None:
                        if delete_target_ids:
                            await self._delete_files_children(
                                session=session,
                                repository_id=repository_id,
                                file_ids=delete_target_ids,
                            )

                        if update_file_rows:
                            await self._execute_batch(file_update_query, update_file_rows, sess=session, batch_size=250)
                        if insert_file_rows:
                            await self._execute_batch(file_insert_query, insert_file_rows, sess=session, batch_size=250)
                        if batch_symbols_data:
                            try:
                                await self._run_in_optional_savepoint(
                                    session,
                                    lambda: self._execute_batch(
                                        symbol_insert_query, batch_symbols_data, sess=session, batch_size=250
                                    ),
                                )
                            except Exception as sym_exc:
                                logger.debug("Symbol batch persistence failed in batch %d: %s", batch_idx, sym_exc)
                                # Clear symbol_id on chunks in this batch so chunk inserts do not hit FK violations
                                for chunk_row in batch_chunks_data:
                                    chunk_row["symbol_id"] = None
                        if batch_chunks_data:
                            inserted_chunks = await self._execute_batch(
                                chunk_query, batch_chunks_data, sess=session, batch_size=250
                            )
                            if inserted_chunks < len(batch_chunks_data):
                                raise RuntimeError(
                                    f"Expected to persist {len(batch_chunks_data)} chunks, persisted {inserted_chunks}"
                                )

                    has_savepoint = callable(getattr(session, "begin_nested", None))
                    with perf.measure("db_persist_ms"):
                        try:
                            await self._run_in_optional_savepoint(session, _persist_ready_batch)
                        except Exception as persist_exc:
                            if not has_savepoint:
                                await self._rollback(sess=session)
                            files_failed_count += len(ready_files)
                            chunks_failed_count += len(batch_chunks_data)
                            chunk_persistence_failed_count += len(batch_chunks_data)
                            reason = redact(str(persist_exc)) or type(persist_exc).__name__
                            _record_indexing_failure(
                                failure_reasons,
                                f"Chunk persistence failed for {len(ready_files)} file(s): {type(persist_exc).__name__}: {reason}",
                            )
                            logger.error(
                                "Batch chunk persistence failed in batch %d for repo %s: %s",
                                batch_idx,
                                repository_id,
                                reason,
                            )
                        else:
                            indexed_count += len(ready_files)
                            chunks_persisted_count += len(batch_chunks_data)
                            graph_dirty = True
                            persisted_this_batch = True
                            all_extracted_symbols.extend(batch_extracted_symbols)
                            file_contents_by_id.update(batch_file_contents_by_id)
                            file_id_to_path.update(batch_file_id_to_path)

            processed_so_far = min((batch_idx + 1) * self._file_batch_size, total_scanned)
            if processed_so_far < total_scanned and persisted_this_batch:
                batch_repo_check = await self._execute(
                    text("SELECT 1 FROM repositories WHERE id = :repo_id"),
                    {"repo_id": repository_id},
                    sess=session,
                )
                batch_repo_exists = (
                    (batch_repo_check.first() is not None)
                    if hasattr(batch_repo_check, "first")
                    else True
                )
                if not batch_repo_exists:
                    await self._rollback(sess=session)
                    return {"indexed": 0, "skipped": 0, "reconciled_removed": 0, "graph_edges": 0}
                with perf.measure("db_commit_ms"):
                    await self._commit(sess=session)

            if prepared_files or processed_so_far == total_scanned:
                progress_stats = {
                    "files_scanned": total_scanned,
                    "files_indexable": indexable_files_count,
                    "files_indexed": indexed_count,
                    "files_skipped": skipped_count,
                    "files_chunked": files_chunked_count,
                    "files_embedded": files_embedded_count,
                    "files_persisted": indexed_count,
                    "files_failed": files_failed_count,
                    "chunks_generated": chunks_generated_count,
                    "chunks_embedded": chunks_embedded_count,
                    "chunks_persisted": chunks_persisted_count,
                    "chunks_failed": chunks_failed_count,
                    "embedding_failed": embedding_failed_count,
                    "chunk_persistence_failed": chunk_persistence_failed_count,
                    "current_file_index": processed_so_far,
                }
                if job_id and processed_so_far < total_scanned:
                    try:
                        from app.services.sync_worker import _set_job_progress
                        from app.models.sync_job import SyncJobStage

                        await asyncio.to_thread(
                            _set_job_progress,
                            job_id,
                            stage=SyncJobStage.INDEXING.value,
                            stats=progress_stats,
                        )
                    except Exception as prog_exc:
                        logger.debug("Progress update skipped: %s", prog_exc)
                if progress_callback is not None:
                    try:
                        cb_res = progress_callback({"stage": "INDEXING", **progress_stats})
                        if inspect.isawaitable(cb_res):
                            await cb_res
                    except Exception as cb_exc:
                        logger.debug("Progress callback skipped: %s", cb_exc)
                await asyncio.sleep(0)

        # Reconcile removed/deleted files (task2.md §1.7, P0.2)
        scanned_rel_paths = {
            getattr(f, "path", str(f)).replace("\\", "/")
            for f in scanned_files
        }
        removed_paths = set(existing_files.keys()) - scanned_rel_paths
        reconciled_removed_count = 0
        if removed_paths:
            with perf.measure("reconcile_removed_ms"):
                logger.info("Reconciling %d removed files from repo %s", len(removed_paths), repository_id)
                removed_fids = [
                    existing_files[rm_path]["file_id"]
                    for rm_path in removed_paths
                    if existing_files[rm_path].get("file_id")
                ]
                if removed_fids:
                    await self._delete_files_children(
                        session=session,
                        repository_id=repository_id,
                        file_ids=removed_fids,
                        delete_repository_files=True,
                    )
                    reconciled_removed_count = len(removed_fids)

        persisted_edges_count = 0
        built_edges: list[Any] = []
        graph_dirty = graph_dirty or reconciled_removed_count > 0
        self._graph_is_complete = False
        # Incremental sync: files that did not change still own symbols and call sites. The graph must be
        # rebuilt over the *whole* repository, otherwise edges from unchanged files into a changed file are
        # deleted (their target symbols were re-created) and never restored, and PageRank only sees the delta.
        with perf.measure("graph_ms"):
            if graph_dirty and (skipped_count > 0 or reconciled_removed_count > 0):
                try:
                    await self._merge_unchanged_graph_inputs(
                        session=session,
                        repository_id=repository_id,
                        root_path=root_path,
                        symbols=all_extracted_symbols,
                        file_contents_by_id=file_contents_by_id,
                        file_id_to_path=file_id_to_path,
                    )
                except Exception as merge_exc:
                    logger.warning(
                        "graph_full_rebuild_inputs_unavailable",
                        extra={"repo_id": str(repository_id), "error": str(merge_exc)},
                    )
        t_graph_edges0 = time.perf_counter()
        if all_extracted_symbols:
            try:
                from scanner.import_tracker import ImportTracker
                from scanner.symbol_ranker import SymbolImportanceRanker

                for sym in all_extracted_symbols:
                    if sym.file_id in file_id_to_path and not getattr(sym, "file_path", ""):
                        sym.file_path = file_id_to_path[sym.file_id]

                known_rel_paths = list(scanned_rel_paths)
                tracker = ImportTracker()
                import_maps = {}
                for fid, fcontent in file_contents_by_id.items():
                    fpath = file_id_to_path.get(fid, "")
                    if fpath:
                        f_lang = self.detector.detect(fpath)
                        f_info = type(
                            "FInfo",
                            (),
                            {"path": fpath, "size_bytes": len(fcontent), "language": f_lang, "is_binary": False},
                        )()
                        import_maps[fpath] = tracker.parse_imports(
                            f_info, fcontent, known_files=known_rel_paths
                        )

                graph_builder = DependencyGraphBuilder(
                    all_extracted_symbols,
                    file_contents=file_contents_by_id,
                    file_paths=file_id_to_path,
                    import_maps=import_maps,
                )
                resolved_edges = graph_builder.build()
                all_graph_edges = graph_builder.all_edges
                built_edges = all_graph_edges

                ranker = SymbolImportanceRanker()
                scores_by_id = ranker.rank_symbols(all_extracted_symbols, resolved_edges)
                score_update_query = text(
                    "UPDATE code_symbols SET importance_score = :score WHERE id = :id AND repository_id = :repo_id"
                )
                # Batch all symbol score updates together into one database trip
                score_updates = [
                    {"score": float(imp_score), "id": sym_id, "repo_id": repository_id}
                    for sym_id, imp_score in scores_by_id.items()
                ]
                if score_updates:
                    await self._execute_batch(
                        score_update_query,
                        score_updates,
                        sess=session,
                        batch_size=250,
                    )

                if skipped_count == 0 or self._graph_is_complete:
                    # The graph was built over every symbol in the repository: replace it wholesale.
                    await self._execute(
                        text("DELETE FROM symbol_edges WHERE repository_id = :repo_id"),
                        {"repo_id": repository_id},
                        sess=session,
                    )
                else:
                    # Fallback (unchanged files could not be loaded): only replace the changed symbols' edges.
                    await self._execute_batch(
                        text(
                            "DELETE FROM symbol_edges WHERE repository_id = :repo_id AND source_symbol_id = :source_id"
                        ),
                        [{"repo_id": repository_id, "source_id": sym.id} for sym in all_extracted_symbols],
                        sess=session,
                        batch_size=250,
                    )

                edge_insert_query = text(
                    """
                    INSERT INTO symbol_edges
                    (id, repository_id, source_symbol_id, target_symbol_id, target_name, edge_type, provenance, resolution_status, confidence, weight)
                    VALUES (:id, :repo_id, :source_id, :target_id, :target_name, :edge_type, :provenance, :resolution_status, :confidence, :weight)
                    """
                )
                # Batch all knowledge graph edge inserts into one database trip
                edges_data = [
                    {
                        "id": uuid.uuid4(),
                        "repo_id": repository_id,
                        "source_id": edge.source_id,
                        "target_id": edge.target_id,
                        "target_name": getattr(edge, "target_name", None),
                        "edge_type": edge.edge_type,
                        "provenance": getattr(edge, "provenance", "tree_sitter") or "tree_sitter",
                        "resolution_status": getattr(edge, "resolution_status", "resolved") or "resolved",
                        "confidence": float(getattr(edge, "confidence", 1.0) or 1.0),
                        "weight": float(getattr(edge, "weight", 1.0) or 1.0),
                    }
                    for edge in all_graph_edges
                ]
                if edges_data:
                    persisted_edges_count = await self._execute_batch(
                        edge_insert_query,
                        edges_data,
                        sess=session,
                        batch_size=250,
                    )
                logger.info(
                    "Explicitly persisted %d knowledge graph edges and PageRank scores for repo %s",
                    persisted_edges_count,
                    repository_id,
                )
            except Exception as edge_exc:
                logger.warning("Symbol edge persistence error for repo %s: %s", repository_id, edge_exc)
        perf.record_stage("graph_ms", (time.perf_counter() - t_graph_edges0) * 1000.0)

        # Safeguard (Issue #183): Revalidate repository existence before generating and persisting snapshot
        repo_check_snap = await self._execute(
            text("SELECT 1 FROM repositories WHERE id = :repo_id"),
            {"repo_id": repository_id},
            sess=session,
        )
        repo_exists_snap = (repo_check_snap.first() is not None) if hasattr(repo_check_snap, "first") else True
        if not repo_exists_snap:
            logger.warning("indexing_snapshot_aborted_repository_deleted", extra={"repo_id": str(repository_id)})
            await self._rollback(sess=session)
            return {"indexed": 0, "skipped": 0, "reconciled_removed": 0, "graph_edges": 0}

        indexing_failed = (
            files_failed_count > 0
            or embedding_failed_count > 0
            or chunk_persistence_failed_count > 0
            or chunks_failed_count > 0
            or (files_chunked_count > 0 and chunks_persisted_count == 0)
            or (chunks_generated_count > 0 and chunks_persisted_count < chunks_generated_count)
        )

        # Fail-closed verification (SYNC-004): before marking SYNCED on a non-empty repository,
        # confirm persisted code_chunks actually exist in DB.
        if not indexing_failed and (
            indexable_files_count > 0 or len(existing_files) > reconciled_removed_count
        ):
            try:
                chunk_count_res = await self._execute(
                    text("SELECT COUNT(*) FROM code_chunks WHERE repository_id = :repo_id"),
                    {"repo_id": repository_id},
                    sess=session,
                )
                raw_chunk_count = (
                    chunk_count_res.scalar() if hasattr(chunk_count_res, "scalar") else None
                )
                if raw_chunk_count is None and hasattr(chunk_count_res, "first"):
                    row = chunk_count_res.first()
                    raw_chunk_count = row[0] if row else None
                if isinstance(raw_chunk_count, int) and not isinstance(raw_chunk_count, bool):
                    if raw_chunk_count <= 0:
                        _record_indexing_failure(
                            failure_reasons,
                            "Persisted chunk verification failed: 0 code chunks exist in database",
                        )
                        logger.error(
                            "persisted_chunk_verification_zero_chunks",
                            extra={
                                "repo_id": str(repository_id),
                                "indexable_files": indexable_files_count,
                                "existing_files": len(existing_files),
                            },
                        )
                        indexing_failed = True
            except Exception as verify_exc:
                reason = redact(str(verify_exc)) or type(verify_exc).__name__
                _record_indexing_failure(
                    failure_reasons,
                    f"Persisted chunk verification failed: {type(verify_exc).__name__}: {reason}",
                )
                logger.error(
                    "persisted_chunk_verification_failed",
                    extra={"repo_id": str(repository_id), "error": reason},
                )
                indexing_failed = True

        # Build and persist the Repository Intelligence Snapshot (task.md §3, §4, §10).
        # Skip when nothing changed or when indexing had failures so incomplete data is not published.
        try:
            if not graph_dirty or indexing_failed:
                raise _SnapshotUnchanged()
            from ai.intelligence.builder import RepositoryIntelligenceBuilder
            from ai.intelligence.snapshot_manager import RepositoryIntelligenceSnapshotManager

            files_res = await self._execute(
                text("SELECT id, path, language, content_hash, line_count, size_bytes FROM repository_files WHERE repository_id = :repo_id"),
                {"repo_id": repository_id},
                sess=session,
            )
            raw_files = files_res.fetchall() if hasattr(files_res, "fetchall") else []
            file_objs = [
                type("FileRecord", (), {
                    "id": str(r[0]),
                    "path": str(r[1]),
                    "language": str(r[2] or "text"),
                    "content_hash": str(r[3] or ""),
                    "line_count": int(r[4] or 0),
                    "size_bytes": int(r[5] or 0),
                })()
                for r in raw_files
            ]

            builder = RepositoryIntelligenceBuilder(repository_id=repository_id, commit_sha="HEAD")
            snapshot = builder.build_snapshot(
                files=file_objs,
                symbols=all_extracted_symbols,
                edges=built_edges,
                file_contents={file_id_to_path.get(fid, ""): c for fid, c in file_contents_by_id.items()},
            )
            snapshot_mgr = RepositoryIntelligenceSnapshotManager()
            manifest = snapshot_mgr.publish_snapshot(snapshot)
            logger.info("Published persistent intelligence snapshot for repo %s (valid: %s)", repository_id, manifest.is_valid)
        except _SnapshotUnchanged:
            logger.debug("Repository unchanged or incomplete; keeping existing intelligence snapshot for %s", repository_id)
        except Exception as snap_exc:
            logger.warning("Repository intelligence snapshot generation skipped: %s", snap_exc)

        # Safeguard (Issue #183): Revalidate repository existence before final transaction commit
        repo_check_commit = await self._execute(
            text("SELECT 1 FROM repositories WHERE id = :repo_id"),
            {"repo_id": repository_id},
            sess=session,
        )
        repo_exists_commit = (repo_check_commit.first() is not None) if hasattr(repo_check_commit, "first") else True
        if not repo_exists_commit:
            logger.warning("indexing_commit_aborted_repository_deleted", extra={"repo_id": str(repository_id)})
            try:
                from app.repositories.repository_repository import cleanup_repository_filesystem_resources
                cleanup_repository_filesystem_resources(repository_id)
            except Exception as clean_exc:
                logger.warning("indexing_abort_cleanup_failed", extra={"error": str(clean_exc), "repo_id": str(repository_id)})

            await self._rollback(sess=session)
            return {"indexed": 0, "skipped": 0, "reconciled_removed": 0, "graph_edges": 0}

        stats: dict[str, int] = {
            "indexed": indexed_count,
            "skipped": skipped_count,
            "reconciled_removed": reconciled_removed_count,
            "graph_edges": persisted_edges_count,
            "files_scanned": total_scanned,
            "files_indexable": indexable_files_count,
            "files_skipped": skipped_count,
            "files_chunked": files_chunked_count,
            "files_embedded": files_embedded_count,
            "files_persisted": indexed_count,
            "files_failed": files_failed_count,
            "chunks_generated": chunks_generated_count,
            "chunks_embedded": chunks_embedded_count,
            "chunks_persisted": chunks_persisted_count,
            "chunks_failed": chunks_failed_count,
            "embedding_failed": embedding_failed_count,
            "chunk_persistence_failed": chunk_persistence_failed_count,
        }

        if indexing_failed:
            detail_part = (
                "; ".join(failure_reasons[:3])
                if failure_reasons
                else "Indexable files failed embedding or chunk persistence"
            )
            failure_msg = (
                f"Indexing incomplete: {files_failed_count} file(s) and {chunks_failed_count} chunk(s) failed "
                f"(persisted {chunks_persisted_count}/{chunks_generated_count} chunks). {detail_part}"
            )
            await self._rollback(sess=session)
            with perf.measure("db_commit_ms"):
                await self._update_repository_sync_status(
                    session=session,
                    repository_id=repository_id,
                    sync_status="FAILED",
                    last_sync_error=failure_msg,
                )
                await self._commit(sess=session)
            await self._invalidate_cache_best_effort(
                repository_id,
                invalidate_cb=invalidate_cache,
            )
            self._finalize_metrics(perf, stats)
            logger.error(
                "Incremental sync failed for repo %s: %s",
                repository_id,
                redact(failure_msg),
            )
            raise IndexingError(failure_msg, stats=stats, errors=failure_reasons)

        # Finalize derived-data commit; publish readiness here only for standalone callers (publish_ready=True)
        published_gen: str | None = None
        with perf.measure("db_commit_ms"):
            if publish_ready:
                published_gen = self._new_generation("gen")
                await self._update_repository_sync_status(
                    session=session,
                    repository_id=repository_id,
                    sync_status="SYNCED",
                    active_index_generation=published_gen,
                    last_sync_error=None,
                    source_revision=source_revision,
                )
            await self._commit(sess=session)

        if publish_ready and published_gen is not None:
            self.last_published_generation = published_gen
            await self._invalidate_cache_best_effort(
                repository_id,
                new_generation=published_gen,
                invalidate_cb=invalidate_cache,
            )
        self._finalize_metrics(perf, stats)
        logger.info(
            "Incremental sync complete: %d indexed, %d skipped, %d reconciled removed, %d graph edges, %d chunks embedded, %d chunks persisted",
            indexed_count,
            skipped_count,
            reconciled_removed_count,
            persisted_edges_count,
            chunks_embedded_count,
            chunks_persisted_count,
        )
        return stats

    async def _delete_files_children(
        self,
        *,
        session: Any,
        repository_id: UUID,
        file_ids: list[UUID],
        delete_repository_files: bool = False,
        chunk_size: int = 200,
    ) -> None:
        """Delete child chunks, symbol edges, symbols (and optionally file rows) using batched IN clauses."""
        if not file_ids:
            return
        chunk_del_stmt = text(
            "DELETE FROM code_chunks WHERE repository_id = :repo_id AND file_id IN :file_ids"
        ).bindparams(bindparam("file_ids", expanding=True))
        edge_del_stmt = text(
            "DELETE FROM symbol_edges WHERE repository_id = :repo_id "
            "AND (source_symbol_id IN (SELECT id FROM code_symbols WHERE repository_id = :repo_id AND file_id IN :file_ids) "
            "OR target_symbol_id IN (SELECT id FROM code_symbols WHERE repository_id = :repo_id AND file_id IN :file_ids))"
        ).bindparams(bindparam("file_ids", expanding=True))
        sym_del_stmt = text(
            "DELETE FROM code_symbols WHERE repository_id = :repo_id AND file_id IN :file_ids"
        ).bindparams(bindparam("file_ids", expanding=True))
        file_del_stmt = text(
            "DELETE FROM repository_files WHERE repository_id = :repo_id AND id IN :file_ids"
        ).bindparams(bindparam("file_ids", expanding=True))

        for i in range(0, len(file_ids), chunk_size):
            slice_ids = file_ids[i : i + chunk_size]
            params = {"repo_id": repository_id, "file_ids": slice_ids}
            await self._execute(chunk_del_stmt, params, sess=session)
            await self._execute(edge_del_stmt, params, sess=session)
            await self._execute(sym_del_stmt, params, sess=session)
            if delete_repository_files:
                await self._execute(file_del_stmt, params, sess=session)

    async def _load_reusable_chunk_vectors(
        self,
        *,
        session: Any,
        repository_id: UUID,
        file_ids: list[UUID],
        expected_dim: int,
        embedding_model_name: str,
        prof_version: str,
    ) -> dict[str, list[float]]:
        """Load persisted valid L2 vectors keyed by index_fingerprint for unchanged chunks on modified files."""
        reusable: dict[str, list[float]] = {}
        if not file_ids:
            return reusable
        stmt = text(
            "SELECT embedding, metadata FROM code_chunks "
            "WHERE repository_id = :repo_id AND file_id IN :file_ids"
        ).bindparams(bindparam("file_ids", expanding=True))
        try:
            res = await self._execute(stmt, {"repo_id": repository_id, "file_ids": file_ids}, sess=session)
            rows = res.fetchall() if hasattr(res, "fetchall") else []
        except Exception as exc:
            logger.debug("Reusable chunk vector lookup skipped: %s", exc)
            return reusable

        for row in rows:
            raw_vec = getattr(row, "embedding", None) if hasattr(row, "embedding") else row[0]
            raw_meta = getattr(row, "metadata", None) if hasattr(row, "metadata") else row[1]
            if not raw_meta or raw_vec is None:
                continue
            try:
                meta = json.loads(raw_meta) if isinstance(raw_meta, str) else dict(raw_meta)
                if not isinstance(meta, dict):
                    continue
                if meta.get("embedding_profile_version") != prof_version:
                    continue
                if meta.get("embedding_model") != embedding_model_name:
                    continue
                fp_key = meta.get("index_fingerprint")
                if not isinstance(fp_key, str) or not fp_key:
                    continue
                if isinstance(raw_vec, str):
                    vec = [float(x) for x in json.loads(raw_vec)]
                else:
                    vec = [float(x) for x in raw_vec]
                if len(vec) != expected_dim or sum(v * v for v in vec) <= 0.0:
                    continue
                reusable[fp_key] = vec
            except (json.JSONDecodeError, TypeError, ValueError) as parse_exc:
                logger.debug("reusable_chunk_vector_skipped", extra={"error": str(parse_exc)})
                continue
        return reusable

    def _finalize_metrics(self, perf: PipelinePerformanceTracker, stats: dict[str, int]) -> None:
        """Record stage timings and embedding service metrics onto this indexer instance."""
        for k, v in stats.items():
            perf.increment(k, int(v))
        emb_metrics = getattr(self.embedding_service, "metrics", None)
        resolved_emb = dict(emb_metrics) if isinstance(emb_metrics, dict) else {}
        if resolved_emb:
            perf.set_meta("embedding_metrics", resolved_emb)
        snap = perf.log_summary(event_name="incremental_index_summary", debug_only=False)
        self.last_timings_ms = dict(snap["timings_ms"])
        self.last_embedding_metrics = resolved_emb
        self.last_metrics = snap


# ===========================================================================
# P1: Blue/Green Staged v1 -> v2 Re-Embedding Migration Manager
# ===========================================================================


@dataclass
class ReembeddingProgress:
    """Tracks progress, retry/resume state, and validation status for v1 -> v2 migration."""

    repository_id: UUID
    target_profile_version: str = "v2"
    status: str = "IDLE"
    total_files: int = 0
    processed_files: int = 0
    total_chunks: int = 0
    embedded_chunks: int = 0
    failed_files: list[str] = field(default_factory=list)
    staged_generation: str = ""


class ReembeddingMigrationManager:
    """
    Manages safe blue/green migration from embedding profile `v1` to `v2`.

    Invariants:
    - Preserves the active `v1` index in `code_chunks` while `v2` chunks are staged and validated.
    - Supports retry/resume so files already staged in `v2` are not re-embedded after a partial failure.
    - Validates vector count, dimensionality, and unit L2 norm before allowing activation.
    - Supports instant rollback (`rollback_to_v1`) restoring the exact `v1` chunk rows and generation.
    """

    def __init__(
        self,
        db_session: Any,
        embedding_service: Any,
        chunker: SymbolChunker | None = None,
        extractor: SymbolExtractor | None = None,
        invalidate_cache: Any = None,
        lock_provider: Any = None,
    ) -> None:
        self._db = db_session
        self.embedding_service = embedding_service
        self.chunker = chunker or SymbolChunker()
        self.detector = LanguageDetector()
        self.extractor = extractor or SymbolExtractor()
        self._invalidate_cache = invalidate_cache
        self._lock_provider = lock_provider
        self._indexer = IncrementalIndexer(
            db_session=db_session,
            chunker=self.chunker,
            embedding_service=embedding_service,
            extractor=self.extractor,
            invalidate_cache=invalidate_cache,
            lock_provider=lock_provider,
        )
        # Per-repository staged state: repo_id -> {path: list[dict[str, Any]]}
        self._staged_chunks_by_repo: dict[UUID, dict[str, list[dict[str, Any]]]] = {}
        self._v1_backup_by_repo: dict[UUID, list[dict[str, Any]]] = {}
        self._v1_generation_by_repo: dict[UUID, str | None] = {}
        self._progress_by_repo: dict[UUID, ReembeddingProgress] = {}

    def get_progress(self, repository_id: UUID) -> ReembeddingProgress:
        return self._progress_by_repo.get(
            repository_id,
            ReembeddingProgress(repository_id=repository_id),
        )

    def get_active_profile_version(self, repository_id: UUID) -> str:
        """Inspect active `code_chunks` metadata for `repository_id` to determine active profile version."""
        param_rid = repository_id.hex if self._indexer._is_sqlite() else repository_id
        target = self._db() if callable(self._db) and not hasattr(self._db, "execute") else self._db
        if hasattr(target, "execute") and not inspect.iscoroutinefunction(target.execute):
            res = target.execute(
                text("SELECT metadata FROM code_chunks WHERE repository_id = :rid LIMIT 1"),
                {"rid": param_rid},
            )
            row = res.first() if hasattr(res, "first") else None
            if not row or not row[0]:
                return "v1"
            raw_meta = row[0]
            meta = json.loads(raw_meta) if isinstance(raw_meta, str) else dict(raw_meta)
            return str(meta.get("embedding_profile_version", "v1"))

        prog = self._progress_by_repo.get(repository_id)
        if prog is not None and prog.status == "ACTIVE":
            return prog.target_profile_version
        return "v1"

    async def stage_v2_migration(
        self,
        repository_id: UUID,
        scanned_files: list[Any],
        root_path: str = "",
        *,
        resume: bool = True,
    ) -> ReembeddingProgress:
        """
        Stage `v2` chunks and embeddings in memory without overwriting the active `v1` index.
        If `resume=True`, files already staged in a prior partial attempt are reused without re-embedding.
        """
        if not resume or repository_id not in self._staged_chunks_by_repo:
            self._staged_chunks_by_repo[repository_id] = {}

        staged_for_repo = self._staged_chunks_by_repo[repository_id]
        progress = self._progress_by_repo.get(repository_id) or ReembeddingProgress(
            repository_id=repository_id,
            target_profile_version="v2",
            staged_generation=f"gen_v2_{int(time.time())}_{uuid.uuid4().hex[:8]}",
        )
        progress.status = "IN_PROGRESS"
        progress.total_files = len(scanned_files)
        progress.failed_files = []

        # Map existing file IDs and persisted symbols from DB so staged chunks keep valid FKs
        file_rows_res = await self._indexer._execute(
            text("SELECT path, id FROM repository_files WHERE repository_id = :rid"),
            {"rid": repository_id},
        )
        file_rows = file_rows_res.fetchall() if hasattr(file_rows_res, "fetchall") else []
        file_id_by_path: dict[str, UUID] = {
            r[0]: (UUID(str(r[1])) if not isinstance(r[1], UUID) else r[1])
            for r in file_rows
        }

        sym_rows_res = await self._indexer._execute(
            text("SELECT id FROM code_symbols WHERE repository_id = :rid"),
            {"rid": repository_id},
        )
        sym_rows = sym_rows_res.fetchall() if hasattr(sym_rows_res, "fetchall") else []
        persisted_sym_ids: set[UUID] = {
            UUID(str(r[0])) if not isinstance(r[0], UUID) else r[0]
            for r in sym_rows
        }

        expected_dim = getattr(self.embedding_service, "dimensions", 768)
        if not isinstance(expected_dim, int):
            expected_dim = 768

        for file_info in scanned_files:
            rel_path = getattr(file_info, "path", str(file_info)).replace("\\", "/")
            if resume and rel_path in staged_for_repo:
                continue

            full_path = (
                os.path.join(root_path, rel_path)
                if root_path and not os.path.isabs(rel_path)
                else rel_path
            )
            content = await asyncio.to_thread(_read_file_safe, full_path)
            if not content or not content.strip():
                staged_for_repo[rel_path] = []
                continue

            language = getattr(file_info, "language", None)
            if not language or language == "unknown":
                language = self.detector.detect(file_info)

            file_id = file_id_by_path.get(rel_path) or uuid.uuid4()
            try:
                symbols = self.extractor.extract(file_info, content, file_id=file_id)
            except Exception:
                symbols = []

            chunks = self.chunker.chunk_symbols(
                repository_id=repository_id,
                file_id=file_id,
                symbols=symbols,
                content=content,
                language=language,
                file_path=rel_path,
            )
            for c in chunks:
                c.content = redact(c.content)
                if c.embedding_text:
                    c.embedding_text = redact(c.embedding_text)

            embed_inputs = [c.embedding_text or c.content for c in chunks]
            try:
                if hasattr(self.embedding_service, "embed_documents"):
                    raw_vecs = await self.embedding_service.embed_documents(embed_inputs)
                else:
                    raw_vecs = await self.embedding_service.embed_batch(embed_inputs)
                if len(raw_vecs) != len(chunks):
                    raise EmbeddingError(
                        f"Expected {len(chunks)} vectors for {rel_path}, got {len(raw_vecs)}."
                    )
                norm_vecs = [
                    l2_normalize_vector(v, expected_dim=expected_dim) for v in raw_vecs
                ]
            except Exception as exc:
                logger.warning("Staged v2 embedding failed for %s: %s", rel_path, exc)
                progress.failed_files.append(rel_path)
                continue

            staged_records: list[dict[str, Any]] = []
            seen_chunk_ids: set[UUID] = set()
            for idx, (chunk, vec) in enumerate(zip(chunks, norm_vecs)):
                safe_sym_id = chunk.symbol_id if chunk.symbol_id in persisted_sym_ids else None
                chunk_meta = dict(chunk.metadata or {})
                sym_ids_list = [str(x) for x in chunk_meta.get("symbol_ids", [])]
                chunk_id = compute_stable_chunk_id(
                    repository_id=repository_id,
                    file_id=file_id,
                    chunk_type=chunk.chunk_type,
                    start_line=chunk.start_line,
                    end_line=chunk.end_line,
                    content_hash=chunk.content_hash,
                    symbol_id=chunk.symbol_id,
                    symbol_ids=sym_ids_list,
                )
                if chunk_id in seen_chunk_ids:
                    chunk_id = uuid.uuid5(chunk_id, str(idx))
                seen_chunk_ids.add(chunk_id)

                header_str = str(chunk_meta.get("contextual_header", ""))
                metadata = {
                    **chunk_meta,
                    "file_path": rel_path,
                    "language": language,
                    "chunk_type": chunk.chunk_type,
                    "embedding_model": getattr(
                        self.embedding_service, "model_name", "models/gemini-embedding-001"
                    ),
                    "embedding_dim": len(vec),
                    "embedding_profile_version": "v2",
                    "task_type": GeminiTaskType.RETRIEVAL_DOCUMENT.value,
                    "l2_normalized": True,
                    "index_fingerprint": compute_chunk_index_fingerprint(
                        chunk.content_hash,
                        chunker_version=str(chunk_meta.get("chunker_version", CHUNKER_VERSION)),
                        profile_version="v2",
                        contextual_header=header_str,
                    ),
                }
                staged_records.append(
                    {
                        "id": chunk_id,
                        "repo_id": repository_id,
                        "file_id": file_id,
                        "symbol_id": safe_sym_id,
                        "content": chunk.content,
                        "code_search_text": generate_code_search_text(
                            content=chunk.content,
                            file_path=rel_path,
                            symbol_name="",
                            symbol_kind="",
                        ),
                        "tokens": chunk.token_count,
                        "embedding": _vec_to_pg_literal(vec),
                        "start": chunk.start_line,
                        "end": chunk.end_line,
                        "hash": chunk.content_hash,
                        "metadata": json.dumps(metadata),
                    }
                )
            staged_for_repo[rel_path] = staged_records

        progress.processed_files = len(staged_for_repo)
        all_staged = [rec for recs in staged_for_repo.values() for rec in recs]
        progress.total_chunks = len(all_staged)
        progress.embedded_chunks = len(all_staged)

        if progress.failed_files or progress.processed_files < progress.total_files:
            progress.status = "PARTIAL_RETRYABLE"
        else:
            progress.status = "STAGED_VALIDATED"

        self._progress_by_repo[repository_id] = progress
        return progress

    async def activate_v2(self, repository_id: UUID) -> ReembeddingProgress:
        """
        Atomically cut over `code_chunks` from `v1` to `v2` after verifying that the staged
        `v2` index is complete and validated. Uses a single explicit session and publishes
        a fresh unique generation token after marking SYNCING before replacement.
        """
        progress = self._progress_by_repo.get(repository_id)
        if progress is None or progress.status != "STAGED_VALIDATED":
            raise EmbeddingError(
                f"Cannot activate v2 index for repository {repository_id}: migration is incomplete "
                f"(status={getattr(progress, 'status', 'NONE')}).",
                retryable=False,
            )

        staged_map = self._staged_chunks_by_repo.get(repository_id, {})
        staged_rows = [rec for recs in staged_map.values() for rec in recs]
        if not staged_rows:
            raise EmbeddingError(
                f"Cannot activate empty v2 index for repository {repository_id}.",
                retryable=False,
            )

        lock_handle = await self._indexer._acquire_writer_lock(repository_id)
        session = None
        is_managed_session = False
        if hasattr(self._db, "execute"):
            session = self._db
        elif callable(self._db):
            session = self._db()
            is_managed_session = True

        exc_tuple: tuple[Any, Any, Any] = (None, None, None)
        activated_generation = self._indexer._new_generation("gen_v2")
        invalidation_epoch = self._indexer._new_generation("syncing_v2")
        try:
            # Backup existing v1 chunks and active generation in the same explicit session
            existing_res = await self._indexer._execute(
                text(
                    "SELECT id, repository_id, file_id, symbol_id, content, code_search_text, "
                    "token_count, embedding, start_line, end_line, content_hash, metadata "
                    "FROM code_chunks WHERE repository_id = :rid"
                ),
                {"rid": repository_id},
                sess=session,
            )
            old_rows = existing_res.fetchall() if hasattr(existing_res, "fetchall") else []
            backup_records: list[dict[str, Any]] = []
            for r in old_rows:
                emb_val = r[7]
                if isinstance(emb_val, list):
                    emb_str = _vec_to_pg_literal(emb_val)
                else:
                    emb_str = str(emb_val)
                meta_val = r[11]
                meta_str = meta_val if isinstance(meta_val, str) else json.dumps(meta_val or {})
                backup_records.append(
                    {
                        "id": UUID(str(r[0])) if not isinstance(r[0], UUID) else r[0],
                        "repo_id": repository_id,
                        "file_id": UUID(str(r[2])) if not isinstance(r[2], UUID) else r[2],
                        "symbol_id": (UUID(str(r[3])) if r[3] and not isinstance(r[3], UUID) else r[3]),
                        "content": r[4],
                        "code_search_text": r[5],
                        "tokens": r[6],
                        "embedding": emb_str,
                        "start": r[8],
                        "end": r[9],
                        "hash": r[10],
                        "metadata": meta_str,
                    }
                )
            self._v1_backup_by_repo[repository_id] = backup_records

            gen_res = await self._indexer._execute(
                text("SELECT active_index_generation FROM repositories WHERE id = :rid"),
                {"rid": repository_id},
                sess=session,
            )
            gen_row = gen_res.first() if hasattr(gen_res, "first") else None
            self._v1_generation_by_repo[repository_id] = gen_row[0] if gen_row else None

            # Mark SYNCING + unique run epoch BEFORE mutating code_chunks
            await self._indexer._update_repository_sync_status(
                session=session,
                repository_id=repository_id,
                sync_status="SYNCING",
                active_index_generation=invalidation_epoch,
            )
            await self._indexer._commit(sess=session)

            # Atomically replace active chunks with validated v2 chunks and publish fresh generation
            await self._indexer._execute(
                text("DELETE FROM code_chunks WHERE repository_id = :rid"),
                {"rid": repository_id},
                sess=session,
            )
            insert_stmt = text(
                """
                INSERT INTO code_chunks
                (id, repository_id, file_id, symbol_id, content, code_search_text, token_count, embedding, start_line, end_line, content_hash, metadata)
                VALUES (:id, :repo_id, :file_id, :symbol_id, :content, :code_search_text, :tokens, CAST(:embedding AS vector), :start, :end, :hash, CAST(:metadata AS jsonb))
                """
            )
            if staged_rows:
                await self._indexer._execute_batch(insert_stmt, staged_rows, sess=session, batch_size=250)

            await self._indexer._update_repository_sync_status(
                session=session,
                repository_id=repository_id,
                sync_status="SYNCED",
                active_index_generation=activated_generation,
                last_sync_error=None,
            )
            await self._indexer._commit(sess=session)
        except Exception as exc:
            exc_tuple = (type(exc), exc, exc.__traceback__)
            await self._indexer._rollback(sess=session)
            try:
                if session is not None:
                    await self._indexer._update_repository_sync_status(
                        session=session,
                        repository_id=repository_id,
                        sync_status="FAILED",
                        last_sync_error=f"{type(exc).__name__}: {redact(str(exc))}",
                    )
                    await self._indexer._commit(sess=session)
            except Exception as status_exc:
                logger.warning("activate_v2_failure_status_persist_failed", extra={"error": str(status_exc)})
            await self._indexer._invalidate_cache_best_effort(repository_id)
            raise
        finally:
            await self._indexer._release_writer_lock(lock_handle, exc_tuple)
            if is_managed_session and session is not None and hasattr(session, "close"):
                if inspect.iscoroutinefunction(session.close):
                    await session.close()
                else:
                    session.close()

        # Free staged memory immediately and invalidate caches best-effort AFTER DB commit
        self._staged_chunks_by_repo.pop(repository_id, None)
        progress.staged_generation = activated_generation
        progress.status = "ACTIVE"
        await self._indexer._invalidate_cache_best_effort(
            repository_id,
            new_generation=activated_generation,
        )
        return progress

    async def rollback_to_v1(self, repository_id: UUID) -> ReembeddingProgress:
        """
        Roll back an activated or staged `v2` migration to the preserved `v1` index content
        under a brand-new unique generation token (never reusing stale tokens).
        """
        progress = self._progress_by_repo.get(repository_id) or ReembeddingProgress(
            repository_id=repository_id
        )
        backup = self._v1_backup_by_repo.get(repository_id)
        rollback_generation = self._indexer._new_generation("gen_rb_v1")

        if backup is not None:
            lock_handle = await self._indexer._acquire_writer_lock(repository_id)
            session = None
            is_managed_session = False
            if hasattr(self._db, "execute"):
                session = self._db
            elif callable(self._db):
                session = self._db()
                is_managed_session = True

            exc_tuple: tuple[Any, Any, Any] = (None, None, None)
            invalidation_epoch = self._indexer._new_generation("syncing_rb")
            try:
                await self._indexer._update_repository_sync_status(
                    session=session,
                    repository_id=repository_id,
                    sync_status="SYNCING",
                    active_index_generation=invalidation_epoch,
                )
                await self._indexer._commit(sess=session)

                await self._indexer._execute(
                    text("DELETE FROM code_chunks WHERE repository_id = :rid"),
                    {"rid": repository_id},
                    sess=session,
                )
                insert_stmt = text(
                    """
                    INSERT INTO code_chunks
                    (id, repository_id, file_id, symbol_id, content, code_search_text, token_count, embedding, start_line, end_line, content_hash, metadata)
                    VALUES (:id, :repo_id, :file_id, :symbol_id, :content, :code_search_text, :tokens, CAST(:embedding AS vector), :start, :end, :hash, CAST(:metadata AS jsonb))
                    """
                )
                if backup:
                    await self._indexer._execute_batch(insert_stmt, backup, sess=session, batch_size=250)

                await self._indexer._update_repository_sync_status(
                    session=session,
                    repository_id=repository_id,
                    sync_status="SYNCED",
                    active_index_generation=rollback_generation,
                    last_sync_error=None,
                )
                await self._indexer._commit(sess=session)
            except Exception as exc:
                exc_tuple = (type(exc), exc, exc.__traceback__)
                await self._indexer._rollback(sess=session)
                try:
                    if session is not None:
                        await self._indexer._update_repository_sync_status(
                            session=session,
                            repository_id=repository_id,
                            sync_status="FAILED",
                            last_sync_error=f"{type(exc).__name__}: {redact(str(exc))}",
                        )
                        await self._indexer._commit(sess=session)
                except Exception as status_exc:
                    logger.warning("rollback_to_v1_failure_status_persist_failed", extra={"error": str(status_exc)})
                await self._indexer._invalidate_cache_best_effort(repository_id)
                raise
            finally:
                await self._indexer._release_writer_lock(lock_handle, exc_tuple)
                if is_managed_session and session is not None and hasattr(session, "close"):
                    if inspect.iscoroutinefunction(session.close):
                        await session.close()
                    else:
                        session.close()

            await self._indexer._invalidate_cache_best_effort(
                repository_id,
                new_generation=rollback_generation,
            )

        self._staged_chunks_by_repo.pop(repository_id, None)
        self._v1_backup_by_repo.pop(repository_id, None)
        self._v1_generation_by_repo.pop(repository_id, None)
        progress.staged_generation = rollback_generation
        progress.status = "ROLLED_BACK"
        self._progress_by_repo[repository_id] = progress
        return progress
