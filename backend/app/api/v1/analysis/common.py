"""
Shared common helpers, protocols, error responses, and service invocation for Analysis API.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID, uuid5

from ai.llm.schemas import (
    LLMError,
    LLMPayloadTooLargeError,
    LLMRateLimitError,
    LLMTimeoutError,
    LLMUnavailableError,
    LLMValidationError,
)
from fastapi import Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.v1.dependencies import get_request_user_id as _request_user_id
from app.core.database import get_db, run_db
from app.core.errors import APIError, ErrorCode
from app.core.input_security import require_safe_repo_path
from app.core.secret_redaction import redact, redact_obj
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.repositories.repository_repository import RepositoryRepository
from app.schemas.analysis import (
    AnalysisRunSummary,
    AnalysisTarget,
    normalize_analysis_feature_type,
)
from app.services.explanation_orchestrator import (
    MAX_ANALYZABLE_FILE_BYTES,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# OpenAPI Error Schemas & Standard Responses
# ---------------------------------------------------------------------------

class ErrorDetailSchema(BaseModel):
    """Machine-readable error payload returned on all failure responses."""

    code: str = Field(..., description="Machine-readable error code (e.g. UNAUTHORIZED, REPOSITORY_NOT_FOUND).")
    message: str = Field(..., description="Human-readable, secret-redacted error description.")
    retryable: bool = Field(default=False, description="True when the client may safely retry the request.")


class ErrorResponseEnvelope(BaseModel):
    """Standardized error envelope across all Developer Intelligence APIs."""

    error: ErrorDetailSchema


ANALYSIS_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {
        "model": ErrorResponseEnvelope,
        "description": "Invalid request parameters, unsafe path traversal, out-of-bounds line range, or unsupported target/framework.",
    },
    401: {
        "model": ErrorResponseEnvelope,
        "description": "Missing, expired, or revoked authentication token.",
    },
    404: {
        "model": ErrorResponseEnvelope,
        "description": "Repository, target file, symbol, commit/PR, or analysis run not found or not owned by caller.",
    },
    413: {
        "model": ErrorResponseEnvelope,
        "description": "Target file exceeds the 1 MB analyzable size limit.",
    },
    422: {
        "model": ErrorResponseEnvelope,
        "description": "Request body or query parameter schema validation failed.",
    },
    429: {
        "model": ErrorResponseEnvelope,
        "description": "Per-user rate limit exceeded (20 requests/minute).",
    },
    500: {
        "model": ErrorResponseEnvelope,
        "description": "Analysis execution or structured AI output validation failed after bounded repair attempts.",
    },
    503: {
        "model": ErrorResponseEnvelope,
        "description": "AI analysis provider or required service is temporarily unavailable.",
    },
}


# ---------------------------------------------------------------------------
# Service Protocols
# ---------------------------------------------------------------------------

class AnalysisRunPersistenceProtocol(Protocol):
    """Protocol implemented by AnalysisRunRepository / service."""

    def list_runs(
        self,
        repository_id: UUID,
        *,
        feature_type: str | None = None,
        status: str | None = None,
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[Any], int]: ...

    def get_run(self, run_id: UUID) -> Any | None: ...


# ---------------------------------------------------------------------------
# Target Validation Helper
# ---------------------------------------------------------------------------

def _validate_and_normalize_code_target(
    repository_id: UUID,
    target: AnalysisTarget,
    db: Session,
    repo: Repository | Any | None = None,
) -> RepositoryFile | None:
    """Validate path safety and check indexed file bounds when DB records exist."""
    safe_path = require_safe_repo_path(target.path)
    target.path = safe_path

    if getattr(db, "_is_mock_db", None) is True or not hasattr(db, "query"):  # ISS-041: test-aware branch; pending DI refactor
        return None

    try:
        repo_has_files = (
            db.query(RepositoryFile.id)
            .filter(RepositoryFile.repository_id == repository_id)
            .first()
            is not None
        )
    except Exception as exc:
        logger.error(
            "target_validation_db_error",
            extra={"repository_id": str(repository_id), "path": safe_path, "error": str(exc)},
        )
        raise APIError(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            "Database service is temporarily unavailable during target validation.",
            retryable=True,
        ) from exc

    if not repo_has_files:
        sync_status = getattr(repo, "sync_status", None)
        if sync_status in ("NOT_SYNCED", "SYNCING"):
            raise APIError(
                409,
                ErrorCode.CONFLICT,
                f"Repository indexing is in progress or not yet synced (status: {sync_status}). Please wait for indexing to complete.",
            )
        raise APIError(
            404,
            ErrorCode.FILE_NOT_FOUND,
            f"Target file '{safe_path}' was not found in the indexed repository.",
        )

    try:
        file_record = (
            db.query(RepositoryFile)
            .filter(
                RepositoryFile.repository_id == repository_id,
                RepositoryFile.path == safe_path,
            )
            .first()
        )
    except Exception as exc:
        logger.error(
            "target_validation_db_error",
            extra={"repository_id": str(repository_id), "path": safe_path, "error": str(exc)},
        )
        raise APIError(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            "Database service is temporarily unavailable during target validation.",
            retryable=True,
        ) from exc

    if file_record is None:
        raise APIError(
            404,
            ErrorCode.FILE_NOT_FOUND,
            f"Target file '{safe_path}' was not found in the indexed repository.",
        )

    if getattr(file_record, "size_bytes", 0) > MAX_ANALYZABLE_FILE_BYTES:
        raise APIError(
            413,
            ErrorCode.PAYLOAD_TOO_LARGE,
            "Target file exceeds the maximum analyzable size limit (1 MB).",
        )

    line_count = getattr(file_record, "line_count", 0) or 0
    if line_count > 0:
        if target.start_line is not None and target.start_line > line_count:
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                f"start_line ({target.start_line}) exceeds file line count ({line_count}).",
            )
        if target.end_line is not None and target.end_line > line_count:
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                f"end_line ({target.end_line}) exceeds file line count ({line_count}).",
            )

    return file_record


def _get_service(request: Request, attr_name: str, feature_label: str) -> Any:
    """Resolve an analysis service from `request.app.state` or raise 503."""
    service = getattr(request.app.state, attr_name, None)
    if service is None:
        raise APIError(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            f"{feature_label} is not available because `{attr_name}` is not configured.",
            retryable=True,
        )
    return service


async def _invoke_service_method(
    method: Any,
    repository_id: UUID,
    payload: Any,
    *,
    user_id: UUID,
    db: Session,
    file_record: RepositoryFile | None = None,
    extra_kwargs: dict[str, Any] | None = None,
) -> Any:
    """Invoke a sync or async service method while passing supported keyword args."""
    kwargs: dict[str, Any] = {}
    try:
        sig = inspect.signature(method)
        params = sig.parameters
        accepts_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        if accepts_var_kw or "user_id" in params:
            kwargs["user_id"] = user_id
        if accepts_var_kw or "db" in params:
            kwargs["db"] = db
        if file_record is not None and (accepts_var_kw or "file_record" in params):
            kwargs["file_record"] = file_record
        if extra_kwargs:
            for k, v in extra_kwargs.items():
                if accepts_var_kw or k in params:
                    kwargs[k] = v
    except (TypeError, ValueError):
        pass

    try:
        if inspect.iscoroutinefunction(method):
            result = await method(repository_id, payload, **kwargs)
        else:
            result = await asyncio.to_thread(method, repository_id, payload, **kwargs)
            if inspect.isawaitable(result):
                result = await result
        return result
    except APIError:
        raise
    except LLMPayloadTooLargeError as exc:
        logger.warning(
            "analysis_payload_too_large",
            extra={
                "repository_id": str(repository_id),
                "error": str(exc),
                "requested_tokens": getattr(exc, "requested_tokens", None),
                "limit_tokens": getattr(exc, "limit_tokens", None),
            },
        )
        raise APIError(
            413,
            ErrorCode.PAYLOAD_TOO_LARGE,
            "The analysis request exceeds the AI model token limit. Try a smaller file or lower max context tokens.",
            retryable=False,
        ) from exc
    except (LLMTimeoutError, LLMRateLimitError, LLMUnavailableError) as exc:
        logger.warning(
            "analysis_llm_unavailable",
            extra={"repository_id": str(repository_id), "error": str(exc)},
        )
        raise APIError(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            "AI analysis provider is temporarily unavailable. Please try again.",
            retryable=True,
        ) from exc
    except (LLMValidationError, LLMError) as exc:
        logger.error(
            "analysis_llm_validation_failed",
            extra={"repository_id": str(repository_id), "error": str(exc)},
        )
        raise APIError(
            500,
            ErrorCode.ANALYSIS_FAILED,
            "AI analysis output failed validation and could not be repaired.",
            retryable=False,
        ) from exc


def _coerce_run_summary(item: Any, repository_id: UUID) -> AnalysisRunSummary:
    if isinstance(item, AnalysisRunSummary):
        return item
    if isinstance(item, dict):
        normalized = dict(redact_obj(item))
        if normalized.get("feature_type"):
            normalized["feature_type"] = normalize_analysis_feature_type(
                normalized.get("feature_type")
            )
        return AnalysisRunSummary.model_validate(normalized)

    status_val = getattr(item, "status", "COMPLETED")
    if hasattr(status_val, "value"):
        status_val = status_val.value
    feature_val = getattr(item, "feature_type", "explain")
    if hasattr(feature_val, "value"):
        feature_val = feature_val.value
    feature_val = normalize_analysis_feature_type(feature_val) or "explain"

    raw_err = getattr(item, "error_message", None)
    return AnalysisRunSummary(
        id=str(item.id),
        repository_id=str(getattr(item, "repository_id", repository_id)),
        user_id=str(getattr(item, "user_id", "")) or None,
        feature_type=feature_val,
        status=status_val,
        target_path=getattr(item, "target_path", None),
        target_symbol=getattr(item, "target_symbol", None),
        start_line=getattr(item, "start_line", None),
        end_line=getattr(item, "end_line", None),
        source_revision=getattr(item, "source_revision", None),
        findings_count=getattr(item, "findings_count", 0) or 0,
        error_message=redact(raw_err) if raw_err else None,
        created_at=getattr(item, "created_at", datetime.now(UTC)),
        completed_at=getattr(item, "completed_at", None),
    )



# Namespace for deriving persistent finding ids (any fixed UUID works).
_FINDING_ID_NAMESPACE = UUID("6f1c2a52-4f0e-4b1e-9a57-3a0d2b8e7c11")


def assign_persistent_finding_ids(findings: list[Any], run_id: str) -> list[Any]:
    """Gives every finding a UUID that is also its database id.

    Engines label findings "rev-finding-1", "static-3", ... which are not UUIDs,
    so persistence stored each under a fresh random UUID while the response
    kept the label. Feedback, lifecycle updates and finding-to-issue linking
    look findings up by database id, so they could never match. A UUID derived
    from (run_id, original id) is stable, unique per run, and used by both.
    """
    result: list[Any] = []
    for finding in findings:
        raw_id = str(getattr(finding, "id", "") or "")
        try:
            UUID(raw_id)
            result.append(finding)
            continue
        except ValueError:
            pass
        new_id = str(uuid5(_FINDING_ID_NAMESPACE, f"{run_id}:{raw_id}"))
        result.append(finding.model_copy(update={"id": new_id}) if hasattr(finding, "model_copy") else finding)
    return result


def _owned_repository(repository_id: UUID, request: Request, db: Session) -> Repository:
    import sys

    analysis_mod = sys.modules.get("app.api.v1.analysis")
    if analysis_mod is not None:
        patched_fn = getattr(analysis_mod, "_owned_repository", None)
        if patched_fn is not None and patched_fn is not _owned_repository:
            return patched_fn(repository_id, request, db)
        repo_cls = getattr(analysis_mod, "RepositoryRepository", RepositoryRepository)
    else:
        repo_cls = RepositoryRepository

    user_id = _request_user_id(request)
    repository = repo_cls(db).get_for_user(repository_id, user_id)
    if repository is None:
        raise APIError(
            404,
            ErrorCode.REPOSITORY_NOT_FOUND,
            "Repository does not exist or you do not have access.",
        )
    return repository


async def _owned_repository_async(repository_id: UUID, request: Request, db: Session) -> Repository:
    return await run_db(db, _owned_repository, repository_id, request, db)


def sse_event(event: str, data: dict[str, Any]) -> str:
    """Serialize a named Server-Sent Event frame."""
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


def make_sse_response(generator: AsyncIterator[str]) -> StreamingResponse:
    """Wrap an async SSE event generator with unbuffered streaming headers."""
    return StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@contextmanager
def fresh_analysis_session(request: Request) -> Iterator[Session]:
    """Open a DB session for use inside an analysis streaming response body."""
    factory = request.app.dependency_overrides.get(get_db, get_db)
    gen = factory()
    if inspect.isgenerator(gen):
        try:
            yield next(gen)
        finally:
            gen.close()
    else:
        yield gen


async def stream_analysis_events(
    runner: Callable[[Callable[[str, str], Awaitable[None]]], Awaitable[BaseModel]],
) -> AsyncIterator[str]:
    """Run an analysis pipeline and stream ``status``, ``done``, and ``error`` SSE frames."""
    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()

    async def emit_stage(stage: str, message: str) -> None:
        await queue.put(("status", {"stage": stage, "message": message}))

    async def _run() -> None:
        try:
            result = await runner(emit_stage)
            await queue.put(("done", result.model_dump(mode="json")))
        except APIError as exc:
            await queue.put(("error", {"code": exc.code, "message": exc.message, "retryable": exc.retryable}))
        except Exception as exc:
            logging.getLogger(__name__).warning("analysis_stream_failed", extra={"error": redact(str(exc))})
            await queue.put(
                (
                    "error",
                    {
                        "code": ErrorCode.ANALYSIS_FAILED,
                        "message": "Analysis failed during execution.",
                        "retryable": False,
                    },
                )
            )
        finally:
            await queue.put(None)

    task = asyncio.create_task(_run())
    try:
        while True:
            item = await queue.get()
            if item is None:
                break
            event_name, data = item
            yield sse_event(event_name, data)
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
