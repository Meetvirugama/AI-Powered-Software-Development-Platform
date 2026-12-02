"""
Embeddings Module — Providers, Error Types, L2 Normalization, and Batching Services.

Provides high-level embedding generation with dimension validation,
L2 vector normalization, task-type separation, bounded concurrency,
and centralized Jina AI provider initialization.
"""

from .client import (
    AuthenticationError,
    CircuitState,
    DimensionMismatchError,
    EmbeddingCircuitBreaker,
    EmbeddingError,
    EmbeddingProfile,
    EmbeddingProvider,
    InvalidRequestError,
    InvalidVectorError,
    JinaTaskType,
    ProviderUnavailableError,
    RateLimitError,
    evaluate_vector_storage_modes,
    l2_normalize_vector,
)
from .factory import (
    REQUIRED_DOCUMENT_TASK,
    REQUIRED_EMBEDDING_DIMENSIONS,
    REQUIRED_EMBEDDING_MODEL,
    REQUIRED_EMBEDDING_PROVIDER,
    REQUIRED_PROFILE_VERSION,
    REQUIRED_QUERY_TASK,
    create_embedding_provider,
    create_embedding_service,
)
from .jina_provider import JinaEmbeddingProvider
from .rate_limiter import DistributedEmbeddingRateLimiter, EmbeddingRateLimitExceededError
from .service import CachedEmbeddingService, EmbeddingService

__all__ = [
    "REQUIRED_DOCUMENT_TASK",
    "REQUIRED_EMBEDDING_DIMENSIONS",
    "REQUIRED_EMBEDDING_MODEL",
    "REQUIRED_EMBEDDING_PROVIDER",
    "REQUIRED_PROFILE_VERSION",
    "REQUIRED_QUERY_TASK",
    "AuthenticationError",
    "CachedEmbeddingService",
    "CircuitState",
    "DimensionMismatchError",
    "DistributedEmbeddingRateLimiter",
    "EmbeddingCircuitBreaker",
    "EmbeddingError",
    "EmbeddingProfile",
    "EmbeddingProvider",
    "EmbeddingRateLimitExceededError",
    "EmbeddingService",
    "InvalidRequestError",
    "InvalidVectorError",
    "JinaEmbeddingProvider",
    "JinaTaskType",
    "ProviderUnavailableError",
    "RateLimitError",
    "create_embedding_provider",
    "create_embedding_service",
    "evaluate_vector_storage_modes",
    "l2_normalize_vector",
]
