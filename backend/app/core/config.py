"""Centralized, environment-driven application settings."""

import os
import urllib.parse
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[3]

# Frozen at module load time — avoids allocating a new set on every validator call.
_ALLOWED_CHAT_PROVIDERS: frozenset[str] = frozenset({"groq"})
_ALLOWED_EMBEDDING_PROVIDERS: frozenset[str] = frozenset({"jina"})
_ALLOWED_JINA_EMBEDDING_MODELS: frozenset[str] = frozenset({"jina-embeddings-v2-base-code"})
_PROHIBITED_CHAT_MODEL_PREFIXES: tuple[str, ...] = (
    "gemini",
    "models/gemini",
    "gpt-3.5",
    "gpt-4",
    "o1-",
    "o3-",
    "claude-",
)

MANAGED_CLOUD_POSTGRES_HOSTS: tuple[str, ...] = (
    "supabase.co",
    "supabase.com",
    "postgres.database.azure.com",
    "rds.amazonaws.com",
    "neon.tech",
)


def is_managed_cloud_postgres_host(hostname: str | None) -> bool:
    """Return True if hostname belongs to a known managed cloud Postgres provider."""
    if not hostname:
        return False
    clean = hostname.strip().lower().rstrip(".")
    return any(clean == suffix or clean.endswith(f".{suffix}") for suffix in MANAGED_CLOUD_POSTGRES_HOSTS)


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables and an optional .env."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "Agentic Software Engineering Platform"
    app_version: str = "1.0.0"
    app_commit_sha: str | None = None
    app_env: str = "development"
    api_v1_prefix: str = "/api/v1"
    log_level: str = "INFO"

    database_url: str = "postgresql+psycopg://platform:platform@localhost:5433/agent_platform"
    redis_url: str = "redis://localhost:6379/0"

    # Redis connection pool and reliability settings (F40 / Issue #244)
    redis_max_connections: int = 50
    redis_connection_timeout: float = 5.0
    redis_socket_timeout: float = 10.0
    redis_health_check_interval: int = 30
    redis_retry_on_timeout: bool = True

    # PostgreSQL connection pool settings for concurrent analysis workloads (Week 2 Section 12 Item 17, B-14)
    db_pool_size: int = 20
    db_max_overflow: int = 10
    db_pool_timeout: int = 30
    db_pool_recycle: int = 1800

    # Per-feature context token budget defaults (Week 2 Section 12 Item 17, B-14)
    context_budget_explain: int = 4000
    context_budget_bugs: int = 6000
    context_budget_tests: int = 6000
    context_budget_review: int = 8000

    github_app_id: str | None = None
    github_app_private_key: str | None = None
    github_client_id: str | None = None
    github_client_secret: str | None = None
    github_webhook_secret: str | None = None
    github_workspace_root: str | None = None
    jwt_secret: str | None = None
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 15
    jwt_refresh_expire_days: int = 7
    refresh_cookie_name: str = "refresh_token"
    jwt_issuer: str = "agent-platform"
    jwt_audience: str = "agent-platform-web"
    github_oauth_redirect_uri: str = "http://localhost:8000/api/v1/auth/github/callback"
    auth_cookie_name: str = "access_token"
    cookie_secure: bool = False
    cookie_samesite: str | None = None
    enable_dev_login: bool = False
    # Comma-separated GitHub logins that are promoted to the ADMIN role when they sign in.
    # Used to bootstrap the first administrator; admins can then manage roles via the API.
    admin_github_logins: str = ""

    # --- AI / LLM Configuration (Groq Only) -------------------------------
    ai_primary_provider: str = "groq"
    ai_fallback_provider: str | None = None
    groq_api_key: str | None = None
    groq_api_keys: str | None = None  # comma-separated list
    groq_chat_model: str = "openai/gpt-oss-120b"
    groq_tpm_budget: int | None = None
    ai_embedding_provider: str = "jina"
    jina_api_key: str | None = None
    jina_api_keys: str | None = None  # comma-separated list
    jina_embedding_model: str = "jina-embeddings-v2-base-code"
    embedding_dimensions: int = 768
    embedding_profile_version: str = "jina-code-v1"
    embedding_document_task_type: str = "retrieval.passage"
    embedding_query_task_type: str = "retrieval.query"
    ai_request_timeout_seconds: float = 60.0
    ai_max_retries: int = 3
    ai_max_output_tokens: int = 2048
    ai_temperature_default: float = 0.2
    ai_max_context_tokens: int = 100_000
    ai_max_repair_attempts: int = 2
    ai_max_concurrent_calls: int = 10

    # --- Agentic Repository Chat Settings (task.md §8, §13) -----------------
    agentic_chat_enabled: bool = True
    agent_primary_provider: str = "groq"
    agent_model: str = "openai/gpt-oss-120b"
    agent_fallback_enabled: bool = False
    agent_fallback_provider: str | None = None
    agent_max_rounds: int = 3
    agent_max_tool_calls: int = 6
    agent_max_model_calls: int = 4
    agent_max_parallel_tool_calls: int = 2
    agent_max_input_tokens: int = 12_000
    agent_max_output_tokens: int = 2_000
    agent_max_request_seconds: float = 35.0
    agent_tool_timeout_seconds: float = 5.0
    agent_github_tool_timeout_seconds: float = 12.0
    agent_max_tool_result_bytes: int = 8_192
    agent_max_total_evidence_bytes: int = 24_576

    # --- Retrieval System Optimization Settings (task.md §12) -------------
    retrieval_hnsw_enabled: bool = True
    retrieval_hnsw_exact_ef_search: int = 40
    retrieval_hnsw_normal_ef_search: int = 64
    retrieval_hnsw_complex_ef_search: int = 120
    retrieval_hnsw_iterative_scan: str = "relaxed_order"

    retrieval_cache_enabled: bool = True
    retrieval_redis_cache_enabled: bool = True
    retrieval_cache_ttl_seconds: int = 300
    retrieval_cache_max_local_entries: int = 1000
    retrieval_cache_max_payload_bytes: int = 500_000

    retrieval_code_lexical_enabled: bool = True

    retrieval_graph_expansion_enabled: bool = True
    retrieval_graph_max_seeds: int = 5
    retrieval_graph_max_hops: int = 1
    retrieval_graph_max_neighbors_per_seed: int = 10
    retrieval_graph_max_candidates: int = 30

    retrieval_intent_routing_enabled: bool = True

    reranker_backend: str = "pytorch"
    reranker_onnx_enabled: bool = False
    reranker_onnx_model_path: str | None = None
    reranker_quantization: str = "none"
    reranker_model_name: str = "cross-encoder/ms-marco-MiniLM-L-6-v2"
    reranker_model_path: str | None = None
    reranker_warm_up_on_startup: bool | None = None
    auth_revocation_pubsub_enabled: bool | None = None

    # --- Distributed Tracing & Observability (F31 - Issue #212) -----------
    otel_enabled: bool = False
    otel_service_name: str = "ai-dev-platform"
    otel_service_version: str = "1.0.0"
    otel_environment: str = "development"
    otel_exporter_otlp_endpoint: str | None = None
    otel_exporter_otlp_headers: str | None = None
    otel_traces_exporter: Literal["otlp", "console", "none"] = "none"
    otel_metrics_enabled: bool = False
    otel_trace_sample_rate: float = Field(default=1.0, ge=0.0, le=1.0)

    # --- Langfuse LLM Observability ---------------------------------------
    langfuse_enabled: bool = False
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    langfuse_base_url: str = "https://cloud.langfuse.com"

    # --- Privacy & Grounding Controls -------------------------------------
    observability_capture_prompts: bool = False
    observability_capture_responses: bool = False

    # --- MCP Remote Server Controls ---------------------------------------
    mcp_remote_enabled: bool = False
    mcp_remote_timeout_seconds: float = 15.0

    @property
    def active_chat_model(self) -> str:
        """Resolve active default chat model (Groq)."""
        return self.groq_chat_model

    @property
    def fallback_chat_model(self) -> str | None:
        """Fallback providers are disabled in Groq-only architecture."""
        return None

    @model_validator(mode="before")
    @classmethod
    def fallback_github_keys(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if not data.get("github_app_private_key"):
                for alt in ("github_private_key", "GITHUB_PRIVATE_KEY", "GITHUB_APP_PRIVATE_KEY"):
                    if data.get(alt):
                        data["github_app_private_key"] = data[alt]
                        break
        return data

    @field_validator("ai_primary_provider", "agent_primary_provider")
    @classmethod
    def validate_primary_provider(cls, v: str) -> str:
        cleaned = (v or "").strip().lower()
        if cleaned not in _ALLOWED_CHAT_PROVIDERS:
            raise ValueError(
                f"Provider '{v}' is not supported. Allowed runtime chat providers are: {sorted(_ALLOWED_CHAT_PROVIDERS)}. "
                "Gemini and OpenAI are prohibited."
            )
        return cleaned

    @field_validator("ai_fallback_provider", "agent_fallback_provider")
    @classmethod
    def validate_fallback_provider(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        raise ValueError(
            f"Fallback provider '{v}' is not supported. Groq-only architecture requires AI_FALLBACK_PROVIDER to be empty."
        )

    @field_validator("agent_fallback_enabled")
    @classmethod
    def validate_agent_fallback_enabled(cls, v: bool) -> bool:
        if bool(v):
            raise ValueError(
                "AGENT_FALLBACK_ENABLED must be false. Fallback chat providers are disabled."
            )
        return False

    @field_validator("groq_chat_model", "agent_model")
    @classmethod
    def validate_groq_chat_model(cls, v: str) -> str:
        if not v or not v.strip():
            return "openai/gpt-oss-120b"
        cleaned = v.strip()
        if cleaned.lower().startswith(_PROHIBITED_CHAT_MODEL_PREFIXES):
            raise ValueError(
                f"Model '{cleaned}' is not a supported Groq chat model. "
                "Gemini, OpenAI GPT-3.5/4/o-series, and Claude models are prohibited."
            )
        return cleaned

    @field_validator("ai_embedding_provider")
    @classmethod
    def validate_embedding_provider(cls, v: str) -> str:
        cleaned = (v or "").strip().lower()
        if cleaned not in _ALLOWED_EMBEDDING_PROVIDERS:
            raise ValueError(
                f"Embedding provider '{v}' is not supported. Required runtime provider is: 'jina'."
            )
        return cleaned

    @field_validator("jina_embedding_model")
    @classmethod
    def validate_jina_embedding_model(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if cleaned not in _ALLOWED_JINA_EMBEDDING_MODELS:
            raise ValueError(
                f"Jina embedding model '{v}' is not supported. Required model is 'jina-embeddings-v2-base-code'."
            )
        return cleaned

    @field_validator("embedding_dimensions")
    @classmethod
    def validate_embedding_dimensions(cls, v: int) -> int:
        if int(v) != 768:
            raise ValueError(
                f"EMBEDDING_DIMENSIONS must be 768 to match Vector(768) storage and jina-embeddings-v2-base-code (got {v})."
            )
        return 768

    @field_validator("embedding_profile_version")
    @classmethod
    def validate_embedding_profile_version(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if cleaned != "jina-code-v1":
            raise ValueError(f"EMBEDDING_PROFILE_VERSION must be 'jina-code-v1' (got {v!r}).")
        return cleaned

    @field_validator("embedding_document_task_type")
    @classmethod
    def validate_embedding_document_task_type(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if cleaned != "retrieval.passage":
            raise ValueError(
                f"EMBEDDING_DOCUMENT_TASK_TYPE must be 'retrieval.passage' for Jina retrieval indexing (got {v!r})."
            )
        return cleaned

    @field_validator("embedding_query_task_type")
    @classmethod
    def validate_embedding_query_task_type(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if cleaned != "retrieval.query":
            raise ValueError(
                f"EMBEDDING_QUERY_TASK_TYPE must be 'retrieval.query' for Jina retrieval search (got {v!r})."
            )
        return cleaned

    @property
    def all_jina_keys(self) -> list[str]:
        keys = []
        if self.jina_api_key:
            keys.append(self.jina_api_key.strip())
        if self.jina_api_keys:
            keys.extend([k.strip() for k in self.jina_api_keys.split(",") if k.strip()])
        # Deduplicate preserving order
        return list(dict.fromkeys(keys))

    @property
    def all_groq_keys(self) -> list[str]:
        keys = []
        if self.groq_api_key:
            keys.append(self.groq_api_key.strip())
        if self.groq_api_keys:
            keys.extend([k.strip() for k in self.groq_api_keys.split(",") if k.strip()])
        return list(dict.fromkeys(keys))

    # --- API security (W1 Day 6) -------------------------------------------
    # Comma-separated list of frontend origins allowed to call the API with
    # cookies. Never use "*" here: browsers reject "*" with credentials, and it
    # would let any website read API responses on a logged-in user's behalf.
    cors_allowed_origins: str = "http://localhost:5173,http://127.0.0.1:5173,http://localhost:5174,http://127.0.0.1:5174,http://localhost:3000,http://127.0.0.1:3000"
    cors_origin_regex: str | None = None
    frontend_url: str | None = None
    rate_limit_enabled: bool = True
    # Only true when running behind a trusted reverse proxy / load balancer that
    # sets X-Forwarded-For and X-Forwarded-Proto. Otherwise clients could spoof
    # their IP to dodge the per-IP rate limit.
    trust_proxy_headers: bool = False
    disable_embedded_sync_worker: bool = False
    disable_embedded_webhook_worker: bool = False
    run_startup_reconciliation: bool = True
    allow_mock_git_push: bool = False
    run_migrations_on_startup: bool = True
    uvicorn_graceful_timeout: int = 15
    sync_worker_lease_ttl_seconds: int = 60
    sync_worker_heartbeat_interval_seconds: int = 15
    sync_worker_max_retries: int = 3
    sync_worker_retry_base_delay_seconds: float = 2.0
    sync_worker_repo_lock_ttl_seconds: int = 120
    sync_worker_max_concurrent_jobs: int = 2
    indexer_pipeline_prefetch_batches: int = 2
    sync_job_timeout_seconds: int = 600
    workflow_worker_lease_ttl_seconds: int = 120
    workflow_worker_heartbeat_interval_seconds: int = 20
    workflow_worker_max_retries: int = 3
    workflow_worker_retry_base_delay_seconds: float = 5.0
    workflow_worker_max_concurrent_jobs: int = 1
    workflow_worker_shutdown_grace_seconds: int = 30
    allow_api_thread_workflow_fallback: bool = False
    retention_purge_interval_seconds: float = 3600.0
    retention_days: int = 30
    embedding_max_requests_per_minute: int = 120
    embedding_max_concurrency: int = 5
    embedding_batch_size: int = 100
    embedding_max_retries: int = 4
    embedding_max_retry_delay_seconds: float = 30.0
    embedding_circuit_failure_threshold: int = 5
    embedding_circuit_cooldown_seconds: float = 45.0

    # --- Secure Sandbox & Runner Configuration (Issue #200 / F20) ---------
    # Resource defaults tuned for 2 vCPU / 8 GB RAM Azure VM (Standard B2as v2)
    sandbox_backend: str = "local"
    task_workspace_root: str | None = None
    runner_base_url: str | None = None
    runner_auth_secret: str | None = None
    runner_request_timeout: float = 60.0
    runner_allow_unauthenticated_dev: bool = False
    sandbox_cpu_limit: float = 1.0
    sandbox_memory_limit: str = "1536m"
    sandbox_pid_limit: int = 128
    sandbox_disk_limit_mb: int = 500
    sandbox_file_limit_mb: int = 5
    sandbox_output_limit_bytes: int = 102_400
    sandbox_default_timeout: int = 30
    sandbox_max_lifetime: int = 3600
    sandbox_idle_timeout: int = 600
    sandbox_max_concurrent_tasks: int = 2
    sandbox_runtime: str = "runsc"
    sandbox_python_image: str = "python:3.12-slim"
    sandbox_node_image: str = "node:20-slim"
    sandbox_use_gvisor: bool = True

    @property
    def is_production(self) -> bool:
        """Return True if application is running in production mode."""
        return self.app_env.strip().lower() in {"production", "prod"}

    @property
    def cors_origins(self) -> list[str]:
        origins = [o.strip().rstrip("/") for o in self.cors_allowed_origins.split(",") if o.strip()]
        if self.frontend_url:
            clean_front = self.frontend_url.strip().rstrip("/")
            if clean_front and clean_front not in origins:
                origins.append(clean_front)
        return [o for o in origins if o != "*"]

    @property
    def effective_cors_origin_regex(self) -> str | None:
        """In development mode, permit any localhost / 127.0.0.1 port to avoid dev port collision CORS issues."""
        if self.cors_origin_regex is not None:
            return self.cors_origin_regex
        if not self.is_production:
            return r"^https?://(localhost|127\.0\.0\.1)(:[0-9]+)?$"
        return None

    @property
    def admin_logins(self) -> frozenset[str]:
        """Normalized (lower-case) set of GitHub logins that bootstrap as admins."""
        return frozenset(
            login.strip().lower()
            for login in (self.admin_github_logins or "").split(",")
            if login.strip()
        )

    @property
    def effective_cookie_samesite(self) -> str:
        if self.cookie_samesite:
            return self.cookie_samesite.lower()
        return "lax"

    @model_validator(mode="after")
    def validate_production_security(self) -> "Settings":
        """Fail closed on insecure production defaults and validate configuration policies (F-04)."""
        # Validate SameSite configuration
        if self.cookie_samesite:
            samesite_lower = self.cookie_samesite.lower().strip()
            if samesite_lower not in ("lax", "strict", "none"):
                raise ValueError(
                    f"Invalid COOKIE_SAMESITE: '{self.cookie_samesite}'. Supported values are 'lax', 'strict', or 'none'."
                )
        if self.effective_cookie_samesite == "none" and not self.cookie_secure:
            raise ValueError(
                "COOKIE_SECURE must be True when COOKIE_SAMESITE is 'none' for browser security."
            )

        # Validate database connection pool settings
        if self.db_pool_size <= 0:
            raise ValueError("DB_POOL_SIZE must be greater than 0.")
        if self.db_pool_timeout <= 0:
            raise ValueError("DB_POOL_TIMEOUT must be greater than 0.")

        # Validate sync-worker timing & concurrency settings
        if self.sync_worker_heartbeat_interval_seconds <= 0:
            raise ValueError("SYNC_WORKER_HEARTBEAT_INTERVAL_SECONDS must be greater than 0.")
        if self.sync_worker_heartbeat_interval_seconds * 2 >= self.sync_worker_lease_ttl_seconds:
            raise ValueError(
                "SYNC_WORKER_LEASE_TTL_SECONDS must be more than twice SYNC_WORKER_HEARTBEAT_INTERVAL_SECONDS."
            )
        if self.sync_worker_max_concurrent_jobs < 1:
            raise ValueError("SYNC_WORKER_MAX_CONCURRENT_JOBS must be at least 1.")
        if self.indexer_pipeline_prefetch_batches < 1:
            raise ValueError("INDEXER_PIPELINE_PREFETCH_BATCHES must be at least 1.")
        if self.workflow_worker_heartbeat_interval_seconds <= 0:
            raise ValueError("WORKFLOW_WORKER_HEARTBEAT_INTERVAL_SECONDS must be greater than 0.")
        if self.workflow_worker_heartbeat_interval_seconds * 2 >= self.workflow_worker_lease_ttl_seconds:
            raise ValueError(
                "WORKFLOW_WORKER_LEASE_TTL_SECONDS must be more than twice WORKFLOW_WORKER_HEARTBEAT_INTERVAL_SECONDS."
            )
        if self.workflow_worker_max_concurrent_jobs < 1:
            raise ValueError("WORKFLOW_WORKER_MAX_CONCURRENT_JOBS must be at least 1.")

        # Validate embedding reliability & agent GitHub tool timeout settings
        if self.agent_github_tool_timeout_seconds <= 0:
            raise ValueError("AGENT_GITHUB_TOOL_TIMEOUT_SECONDS must be greater than 0.")
        if self.embedding_batch_size <= 0:
            raise ValueError("EMBEDDING_BATCH_SIZE must be greater than 0.")
        if self.embedding_max_retries < 1 or self.embedding_max_retries > 5:
            raise ValueError("EMBEDDING_MAX_RETRIES must be between 1 and 5.")
        if self.embedding_max_retry_delay_seconds <= 0:
            raise ValueError("EMBEDDING_MAX_RETRY_DELAY_SECONDS must be greater than 0.")
        if self.embedding_circuit_failure_threshold < 1:
            raise ValueError("EMBEDDING_CIRCUIT_FAILURE_THRESHOLD must be at least 1.")
        if self.embedding_circuit_cooldown_seconds <= 0:
            raise ValueError("EMBEDDING_CIRCUIT_COOLDOWN_SECONDS must be greater than 0.")

        # Resolve app_commit_sha from explicit setting / APP_COMMIT_SHA / GITHUB_SHA / .commit_sha marker file
        resolved_sha = (self.app_commit_sha or "").strip()
        if not resolved_sha:
            resolved_sha = (os.getenv("APP_COMMIT_SHA") or os.getenv("GITHUB_SHA") or "").strip()
        if not resolved_sha:
            for marker in (PROJECT_ROOT / ".commit_sha", Path.cwd() / ".commit_sha"):
                try:
                    if marker.is_file():
                        content = marker.read_text(encoding="utf-8").strip()
                        if content:
                            resolved_sha = content
                            break
                except OSError:
                    continue
        self.app_commit_sha = resolved_sha or "unknown"

        is_prod = self.app_env.lower() in ("production", "prod")
        if is_prod:
            if self.enable_dev_login:
                raise ValueError(
                    "Production configuration error: ENABLE_DEV_LOGIN cannot be enabled in production."
                )
            if "disable_embedded_sync_worker" not in self.model_fields_set:
                self.disable_embedded_sync_worker = True
            if not self.cookie_secure:
                raise ValueError(
                    "Production configuration error: COOKIE_SECURE must be True in production."
                )
            for origin in self.cors_origins:
                if "localhost" in origin or "127.0.0.1" in origin:
                    raise ValueError(
                        f"Production configuration error: Localhost CORS origin '{origin}' is not permitted in production."
                    )
            if not self.cors_origins:
                raise ValueError(
                    "Production configuration error: CORS_ALLOWED_ORIGINS must contain valid production origins."
                )
            if not self.jwt_secret or len(self.jwt_secret.strip()) < 32:
                raise ValueError(
                    "Production configuration error: JWT_SECRET must be configured with at least 32 characters."
                )
            insecure_dummies = {
                "test-secret",
                "dev-secret",
                "changeme",
                "placeholder",
                "example",
                "generate",
                "your-",
                "sample",
            }
            committed_placeholders = {
                "production-deployment-minimum-32-chars-secret-key-ok",
                "generate-a-strong-32-character-secret-key-here-for-production",
            }
            jwt_lower = self.jwt_secret.lower().strip()
            if (
                any(dummy in jwt_lower for dummy in insecure_dummies)
                or jwt_lower == "secret"
                or self.jwt_secret.strip() in committed_placeholders
            ):
                raise ValueError(
                    "Production configuration error: Insecure default or placeholder JWT_SECRET detected: Insecure default JWT_SECRET detected."
                )
            if len(set(self.jwt_secret.strip())) < 12:
                raise ValueError(
                    "Production configuration error: JWT_SECRET lacks sufficient entropy (minimum 12 distinct characters required)."
                )
            if not self.jwt_issuer or not self.jwt_issuer.strip():
                raise ValueError(
                    "Production configuration error: JWT_ISSUER must be configured in production."
                )
            if not self.jwt_audience or not self.jwt_audience.strip():
                raise ValueError(
                    "Production configuration error: JWT_AUDIENCE must be configured in production."
                )
            if self.cors_origin_regex:
                clean_regex = self.cors_origin_regex.strip()
                if clean_regex in {"*", ".*", "^.*$", "https://.*", "http://.*"}:
                    raise ValueError(
                        "Production configuration error: Overly permissive wildcard CORS_ORIGIN_REGEX is not permitted in production."
                    )
                if not (clean_regex.startswith("^") and clean_regex.endswith("$")):
                    raise ValueError(
                        "Production configuration error: CORS_ORIGIN_REGEX must be strictly anchored with ^ and $."
                    )
            if self.jwt_expire_minutes > 1440:
                raise ValueError(
                    "Production configuration error: JWT_EXPIRE_MINUTES must not exceed 1440 minutes in production."
                )
            if self.database_url:
                parsed_db = urllib.parse.urlparse(self.database_url.strip())
                if parsed_db.scheme.lower().startswith("postgres"):
                    db_host = (parsed_db.hostname or "").lower()
                    is_remote_cloud_host = is_managed_cloud_postgres_host(db_host) or (
                        "." in db_host
                        and not db_host.endswith((".local", ".internal"))
                        and db_host != "127.0.0.1"
                    )
                    if is_remote_cloud_host:
                        sslmodes = [
                            val.strip().lower()
                            for val in urllib.parse.parse_qs(
                                parsed_db.query.lower(), keep_blank_values=True
                            ).get("sslmode", [])
                        ]
                        if any(mode in {"disable", "allow"} for mode in sslmodes):
                            raise ValueError(
                                "Production configuration error: Remote production Postgres connection must use TLS "
                                "(sslmode=disable and sslmode=allow are not permitted)."
                            )
            if self.redis_url:
                redis_url_lower = self.redis_url.lower().strip()
                if any(
                    cloud in redis_url_lower
                    for cloud in (
                        "upstash.io",
                        "redislabs.com",
                        "azure.com",
                        "amazonaws.com",
                        "windows.net",
                    )
                ):
                    if not redis_url_lower.startswith("rediss://"):
                        raise ValueError(
                            "Production configuration error: Remote production Redis connection must use TLS (rediss://)."
                        )

            # Validate sandbox backend in production: never permit local host subprocess or gVisor bypass (F20)
            if not self.sandbox_use_gvisor:
                raise ValueError(
                    "Production configuration error: SANDBOX_USE_GVISOR must be True in production (gVisor runsc is mandatory)."
                )
            clean_backend = (self.sandbox_backend or "").strip().lower()
            if clean_backend in ("local", "subprocess", "localsubprocess"):
                self.sandbox_backend = "container"
                clean_backend = "container"
            if clean_backend == "runner":
                if not self.runner_base_url or not self.runner_base_url.strip():
                    raise ValueError(
                        "Production configuration error: RUNNER_BASE_URL must be configured when SANDBOX_BACKEND is 'runner'."
                    )
                if not self.runner_auth_secret or len(self.runner_auth_secret.strip()) < 16:
                    raise ValueError(
                        "Production configuration error: RUNNER_AUTH_SECRET must be configured with at least 16 characters in production."
                    )
        return self


def validate_runtime_credentials(cfg: Settings | None = None) -> None:
    """Fail clearly during startup if required Groq or Jina API credentials are missing."""
    active = cfg or get_settings()
    missing: list[str] = []
    if not active.all_groq_keys:
        missing.append("GROQ_API_KEY (or GROQ_API_KEYS)")
    if not active.all_jina_keys:
        missing.append("JINA_API_KEY (or JINA_API_KEYS)")
    if missing:
        raise RuntimeError(
            "Startup configuration error: missing required AI provider credentials: "
            + ", ".join(missing)
        )


@lru_cache
def get_settings() -> Settings:
    """Return one immutable settings instance per process."""
    return Settings()


settings: Settings = get_settings()

__all__ = [
    "MANAGED_CLOUD_POSTGRES_HOSTS",
    "Settings",
    "get_settings",
    "is_managed_cloud_postgres_host",
    "settings",
    "validate_runtime_credentials",
]
