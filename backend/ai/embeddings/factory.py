"""
Centralized Embedding Provider & Service Factory.

Guarantees that all API retrieval, indexing workers, and administrative scripts
use identical Jina provider configuration (`jina-embeddings-v2-base-code`,
768 dimensions, `jina-code-v1`, `retrieval.passage` / `retrieval.query`).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import httpx

from .client import DimensionMismatchError, JinaTaskType
from .jina_provider import JinaEmbeddingProvider
from .service import CachedEmbeddingService, EmbeddingService

if TYPE_CHECKING:
    from app.core.config import Settings

__all__ = [
    "REQUIRED_DOCUMENT_TASK",
    "REQUIRED_EMBEDDING_DIMENSIONS",
    "REQUIRED_EMBEDDING_MODEL",
    "REQUIRED_EMBEDDING_PROVIDER",
    "REQUIRED_PROFILE_VERSION",
    "REQUIRED_QUERY_TASK",
    "create_embedding_provider",
    "create_embedding_service",
]

REQUIRED_EMBEDDING_PROVIDER = "jina"
REQUIRED_EMBEDDING_MODEL = "jina-embeddings-v2-base-code"
REQUIRED_EMBEDDING_DIMENSIONS = 768
REQUIRED_PROFILE_VERSION = "jina-code-v1"
REQUIRED_DOCUMENT_TASK = JinaTaskType.RETRIEVAL_PASSAGE.value
REQUIRED_QUERY_TASK = JinaTaskType.RETRIEVAL_QUERY.value


def _resolve_settings(settings: Settings | None) -> Any:
    if settings is not None:
        return settings
    from app.core.config import get_settings

    return get_settings()


def _resolve_jina_keys(cfg: Any, api_keys: Sequence[str] | None) -> list[str]:
    raw_keys: list[str] = []
    if api_keys:
        raw_keys.extend(k.strip() for k in api_keys if k and k.strip())
    else:
        cfg_all = getattr(cfg, "all_jina_keys", None)
        if cfg_all:
            raw_keys.extend(k.strip() for k in cfg_all if k and k.strip())
        else:
            single = (getattr(cfg, "jina_api_key", None) or "").strip()
            multi = (getattr(cfg, "jina_api_keys", None) or "").strip()
            if single:
                raw_keys.append(single)
            if multi:
                raw_keys.extend(k.strip() for k in multi.split(",") if k.strip())
    return list(dict.fromkeys(raw_keys))


def create_embedding_provider(
    settings: Settings | None = None,
    *,
    api_keys: Sequence[str] | None = None,
    redis: Any = None,
    rate_limiter: Any = None,
    client: httpx.AsyncClient | None = None,
) -> JinaEmbeddingProvider:
    """Validate embedding configuration and instantiate the sole supported JinaEmbeddingProvider."""
    cfg = _resolve_settings(settings)

    provider = (getattr(cfg, "ai_embedding_provider", "") or "").strip().lower()
    if provider != REQUIRED_EMBEDDING_PROVIDER:
        raise ValueError(
            f"Unsupported embedding provider '{getattr(cfg, 'ai_embedding_provider', '')}'. "
            f"Only '{REQUIRED_EMBEDDING_PROVIDER}' is supported."
        )

    raw_dims = getattr(cfg, "embedding_dimensions", REQUIRED_EMBEDDING_DIMENSIONS)
    if isinstance(raw_dims, bool) or not isinstance(raw_dims, int):
        raise ValueError(
            f"Invalid EMBEDDING_DIMENSIONS={raw_dims!r}; expected {REQUIRED_EMBEDDING_DIMENSIONS}."
        )
    if raw_dims != REQUIRED_EMBEDDING_DIMENSIONS:
        raise DimensionMismatchError(
            expected=REQUIRED_EMBEDDING_DIMENSIONS,
            actual=raw_dims,
            provider=REQUIRED_EMBEDDING_PROVIDER,
        )

    profile_version = (getattr(cfg, "embedding_profile_version", "") or "").strip()
    if profile_version != REQUIRED_PROFILE_VERSION:
        raise ValueError(
            f"Unsupported EMBEDDING_PROFILE_VERSION '{profile_version}'. "
            f"Expected '{REQUIRED_PROFILE_VERSION}'."
        )

    model = (getattr(cfg, "jina_embedding_model", "") or "").strip()
    if model != REQUIRED_EMBEDDING_MODEL:
        raise ValueError(
            f"Unsupported JINA_EMBEDDING_MODEL '{model}'. Expected '{REQUIRED_EMBEDDING_MODEL}'."
        )

    doc_task = (getattr(cfg, "embedding_document_task_type", "") or "").strip().lower()
    if doc_task != REQUIRED_DOCUMENT_TASK:
        raise ValueError(
            f"Unsupported EMBEDDING_DOCUMENT_TASK_TYPE '{doc_task}'. "
            f"Expected '{REQUIRED_DOCUMENT_TASK}'."
        )

    query_task = (getattr(cfg, "embedding_query_task_type", "") or "").strip().lower()
    if query_task != REQUIRED_QUERY_TASK:
        raise ValueError(
            f"Unsupported EMBEDDING_QUERY_TASK_TYPE '{query_task}'. "
            f"Expected '{REQUIRED_QUERY_TASK}'."
        )

    keys = _resolve_jina_keys(cfg, api_keys)
    if not keys:
        raise ValueError("Missing required JINA_API_KEY (or JINA_API_KEYS) for Jina embeddings.")

    return JinaEmbeddingProvider(
        api_keys=keys,
        model=model,
        dimensions=raw_dims,
        client=client,
        max_retries=int(getattr(cfg, "embedding_max_retries", 4)),
        profile_version=profile_version,
        document_task_type=doc_task,
        query_task_type=query_task,
        redis=redis,
        rate_limiter=rate_limiter,
        max_retry_delay=float(getattr(cfg, "embedding_max_retry_delay_seconds", 30.0)),
        circuit_failure_threshold=int(getattr(cfg, "embedding_circuit_failure_threshold", 5)),
        circuit_cooldown_seconds=float(getattr(cfg, "embedding_circuit_cooldown_seconds", 45.0)),
    )


def create_embedding_service(
    settings: Settings | None = None,
    *,
    api_keys: Sequence[str] | None = None,
    redis_client: Any = None,
    rate_limiter: Any = None,
    client: httpx.AsyncClient | None = None,
    use_cache: bool = True,
    batch_size: int | None = None,
    max_concurrency: int | None = None,
    service_cls: type[EmbeddingService] | None = None,
) -> EmbeddingService:
    """Create a centralized EmbeddingService / CachedEmbeddingService backed by JinaEmbeddingProvider."""
    cfg = _resolve_settings(settings)
    provider = create_embedding_provider(
        cfg,
        api_keys=api_keys,
        redis=redis_client,
        rate_limiter=rate_limiter,
        client=client,
    )

    cfg_batch = int(getattr(cfg, "embedding_batch_size", 100))
    eff_batch_size = min(max(1, int(batch_size if batch_size is not None else cfg_batch)), 100)
    cfg_conc = int(getattr(cfg, "embedding_max_concurrency", 5))
    eff_concurrency = max(1, int(max_concurrency if max_concurrency is not None else cfg_conc))

    if service_cls is not None and service_cls is not EmbeddingService:
        return service_cls(
            provider=provider,
            batch_size=eff_batch_size,
            max_concurrency=eff_concurrency,
            rate_limiter=rate_limiter,
        )

    if use_cache:
        return CachedEmbeddingService(
            provider=provider,
            batch_size=eff_batch_size,
            max_concurrency=eff_concurrency,
            rate_limiter=rate_limiter,
            redis_client=redis_client,
        )

    return EmbeddingService(
        provider=provider,
        batch_size=eff_batch_size,
        max_concurrency=eff_concurrency,
        rate_limiter=rate_limiter,
    )
