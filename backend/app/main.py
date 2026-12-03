"""FastAPI application factory and public OpenAPI contract."""

import logging
from typing import Any, cast

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware

from app.api.v1.health import router as health_router
from app.api.v1.router import api_router
from app.core.auth import JWTMiddleware
from app.core.config import get_settings
from app.core.errors import (
    APIError,
    api_error_handler,
    http_exception_handler,
    unhandled_exception_handler,
    validation_exception_handler,
)
from app.core.lifespan import (
    init_github_service,
    init_history_services,
    init_intelligence_services,
    init_llm_gateway,
    init_rag_pipeline,
    lifespan,
)
from app.core.logging import RequestIdMiddleware
from app.core.rate_limit import RateLimitMiddleware
from app.core.security_headers import SecurityHeadersMiddleware

settings = get_settings()
logger = logging.getLogger(__name__)


def api_docs_urls(current_settings: Any) -> dict[str, str | None]:
    """Interactive docs and the OpenAPI schema are served outside production only.

    In production they would publish the full route map and schemas to unauthenticated callers.
    """
    if current_settings.is_production:
        return {"openapi_url": None, "docs_url": None, "redoc_url": None}
    return {"openapi_url": "/openapi.json", "docs_url": "/docs", "redoc_url": "/redoc"}


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=(
        "API contract for the AI-Powered Agentic Software Engineering Platform. "
        "All public endpoints are versioned under /api/v1."
    ),
    **api_docs_urls(settings),
    lifespan=lifespan,
)

# Middleware order: the LAST one added runs FIRST (outermost). Resulting order
# for an incoming request:
#   SecurityHeaders → CORS → RequestId → JWT → RateLimit → GZip → route
# All custom middlewares are pure ASGI (no BaseHTTPMiddleware buffering), so:
# - SecurityHeaders is outermost so every response (401, 429, 500, preflight) gets the headers.
# - CORS sits outside RequestId/JWT so browser OPTIONS preflights are answered without a token.
# - RequestId sits outside JWT so 401 and 403 responses from JWTMiddleware carry X-Request-ID.
# - RateLimit sits inside JWT so request.state.user_id is available for per-user limits.
# - GZip sits innermost around routes so minimum_size=1000 applies accurately and
#   automatically skips SSE responses (text/event-stream).
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)
app.add_middleware(RateLimitMiddleware, api_prefix=settings.api_v1_prefix)
app.add_middleware(JWTMiddleware)
app.add_middleware(RequestIdMiddleware)
cors_middleware_kwargs: dict[str, Any] = {
    "allow_origins": settings.cors_origins,
    "allow_credentials": True,  # the auth JWT travels in an httpOnly cookie
    "allow_methods": ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    "allow_headers": ["Content-Type", "Authorization", "X-Request-ID"],
    "expose_headers": [
        "X-Request-ID",
        "Retry-After",
        "X-RateLimit-Limit",
        "X-RateLimit-Remaining",
        "X-RateLimit-Reset",
        "X-Total-Count",  # pagination total for GET /repositories
    ],
    "max_age": 600,
}
effective_cors_regex = getattr(settings, "effective_cors_origin_regex", settings.cors_origin_regex)
if effective_cors_regex:
    cors_middleware_kwargs["allow_origin_regex"] = effective_cors_regex

app.add_middleware(
    CORSMiddleware,
    **cors_middleware_kwargs,
)
app.add_middleware(SecurityHeadersMiddleware, trust_proxy_headers=settings.trust_proxy_headers)
app.add_exception_handler(APIError, cast(Any, api_error_handler))
app.add_exception_handler(StarletteHTTPException, cast(Any, http_exception_handler))
app.add_exception_handler(RequestValidationError, cast(Any, validation_exception_handler))
app.add_exception_handler(Exception, cast(Any, unhandled_exception_handler))
app.include_router(health_router, include_in_schema=False)
app.include_router(api_router, prefix=settings.api_v1_prefix)

if settings.otel_enabled:
    # Starlette builds the middleware stack before entering the lifespan.
    from app.observability.instrumentation import instrument_fastapi

    instrument_fastapi(app)

__all__ = [
    "app",
    "lifespan",
    "init_llm_gateway",
    "init_rag_pipeline",
    "init_intelligence_services",
    "init_history_services",
    "init_github_service",
]
