"""
Lifespan management and service initialization for FastAPI application.
Encapsulates startup, graceful shutdown, background reconciliation, and dependency cleanup.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.core.config import get_settings, validate_runtime_credentials
from app.core.logging import configure_logging

logger = logging.getLogger(__name__)
settings = get_settings()


class _LoopBoundGateway:
    """Keep provider connections on a target event loop when task steps run in worker threads."""

    def __init__(self, gateway, loop: asyncio.AbstractEventLoop | None = None):
        self.gateway = gateway
        if loop is not None:
            self.loop = loop
        else:
            try:
                self.loop = asyncio.get_running_loop()
            except RuntimeError:
                self.loop = None

    @property
    def provider(self):
        return getattr(self.gateway, "provider", None)

    @property
    def provider_name(self):
        return getattr(self.gateway, "provider_name", None)

    def __getattr__(self, name: str):
        return getattr(self.gateway, name)

    async def generate(self, request):
        if self.loop is None or asyncio.get_running_loop() is self.loop:
            return await self.gateway.generate(request)
        future = asyncio.run_coroutine_threadsafe(self.gateway.generate(request), self.loop)
        return await asyncio.wrap_future(future)

    async def generate_with_tools(self, request):
        if self.loop is None or asyncio.get_running_loop() is self.loop:
            return await self.gateway.generate_with_tools(request)
        future = asyncio.run_coroutine_threadsafe(
            self.gateway.generate_with_tools(request), self.loop
        )
        return await asyncio.wrap_future(future)

    async def generate_stream(self, request):
        if self.loop is None or asyncio.get_running_loop() is self.loop:
            async for chunk in self.gateway.generate_stream(request):
                yield chunk
            return

        caller_loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[bool, object]] = asyncio.Queue()

        async def _pump() -> None:
            try:
                async for chunk in self.gateway.generate_stream(request):
                    caller_loop.call_soon_threadsafe(queue.put_nowait, (True, chunk))
                caller_loop.call_soon_threadsafe(queue.put_nowait, (False, None))
            except Exception as exc:  # noqa: BLE001
                caller_loop.call_soon_threadsafe(queue.put_nowait, (False, exc))

        future = asyncio.run_coroutine_threadsafe(_pump(), self.loop)
        try:
            while True:
                has_item, payload = await queue.get()
                if not has_item:
                    if isinstance(payload, Exception):
                        raise payload
                    break
                yield payload
        finally:
            if not future.done():
                future.cancel()

    async def aclose(self) -> None:
        close_fn = getattr(self.gateway, "aclose", None)
        if close_fn is None:
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if self.loop is None or running_loop is self.loop or running_loop is None:
            await close_fn()
            return
        future = asyncio.run_coroutine_threadsafe(close_fn(), self.loop)
        await asyncio.wrap_future(future)


def build_llm_gateway(settings_obj=None, redis_client=None):
    """Build the configured Groq-backed LLMGateway, or return None when unconfigured."""
    from ai.llm.client import LLMGateway
    from ai.llm.groq_provider import GroqProvider

    cfg = settings_obj or settings
    groq_keys = cfg.all_groq_keys
    if not groq_keys:
        return None
    primary_provider = GroqProvider(
        api_keys=groq_keys,
        model=cfg.groq_chat_model,
        redis=redis_client,
        timeout=cfg.ai_request_timeout_seconds,
        tpm_budget=getattr(cfg, "groq_tpm_budget", None),
    )
    return LLMGateway(
        provider=primary_provider,
        fallback_provider=None,
    )


def init_llm_gateway(app: FastAPI) -> bool:
    """Initialize LLM Gateway with the Groq provider (Groq-only runtime)."""
    try:
        redis_client = None
        try:
            from app.core.redis import get_async_redis_client
            redis_client = get_async_redis_client()
        except Exception as redis_exc:
            logger.debug("Async Redis client unavailable for LLM key pool: %s", redis_exc)

        gateway = build_llm_gateway(settings_obj=settings, redis_client=redis_client)

        if gateway is not None:
            app.state.llm_gateway = gateway
            app.state.service_readiness["llm_gateway"] = True
            logger.info(
                "llm_gateway_ready",
                extra={
                    "primary": gateway.provider_name,
                    "model": settings.groq_chat_model,
                    "fallback": None,
                },
            )
            return True
        else:
            logger.warning("llm_gateway_skipped: no GROQ_API_KEY configured")
            app.state.llm_gateway = None
            app.state.service_readiness["llm_gateway"] = False
            return False
    except Exception as exc:
        logger.error("llm_gateway_init_failed", extra={"error": str(exc)})
        app.state.llm_gateway = None
        app.state.service_readiness["llm_gateway"] = False
        return False


def init_rag_pipeline(app: FastAPI) -> bool:
    """Initialize embedding provider, hybrid retrievers, and RAG pipeline."""
    if settings.embedding_dimensions != 768:
        logger.error(
            "embedding_dimension_mismatch",
            extra={
                "configured": settings.embedding_dimensions,
                "expected": 768,
            },
        )
        app.state.rag_pipeline = None
        app.state.service_readiness["rag_pipeline"] = False
        return False

    try:
        from ai.embeddings.factory import create_embedding_service
        from ai.pipeline import RAGPipeline
        from ai.retrieval.hybrid import HybridRetriever
        from ai.retrieval.lexical import LexicalRetriever
        from ai.retrieval.vector import VectorRetriever
        from ai.schemas.grounding import GroundingValidator
        from app.core.database import AsyncSessionLocal

        if settings.is_production and AsyncSessionLocal is None:
            logger.error(
                "rag_pipeline_init_failed: production mode requires an operational async database (AsyncSessionLocal is None)"
            )
            app.state.rag_pipeline = None
            app.state.service_readiness["rag_pipeline"] = False
            return False

        retriever = None
        jina_keys = settings.all_jina_keys
        lexical_retriever = LexicalRetriever(db=AsyncSessionLocal)
        vector_retriever = None

        if jina_keys:
            try:
                from app.core.redis import get_async_redis_client

                redis_client = None
                try:
                    redis_client = get_async_redis_client()
                except Exception as exc:
                    logger.debug(
                        "Async Redis client unavailable for CachedEmbeddingService: %s", exc
                    )
                embedding_service = create_embedding_service(
                    settings=settings,
                    redis_client=redis_client,
                )
                app.state.embedding_service = embedding_service
                vector_retriever = VectorRetriever(
                    db=AsyncSessionLocal,
                    embedding_service=embedding_service,
                )
            except Exception as emb_exc:
                logger.warning(
                    "vector_retriever_init_failed_falling_back_to_lexical",
                    extra={"error": str(emb_exc)},
                )

        # Reranker independently created via factory (ISS-008); warmed in background on startup
        reranker = None
        try:
            from ai.retrieval.reranker_factory import create_reranker

            reranker = create_reranker()
        except Exception as r_exc:  # noqa: BLE001
            logger.warning("reranker_init_failed_falling_back_to_none", extra={"error": str(r_exc)})
        app.state.reranker = reranker

        cache = None
        if getattr(settings, "retrieval_cache_enabled", False):
            try:
                from app.core.redis import get_async_redis_client

                r_client = get_async_redis_client()
                if r_client is not None:
                    from ai.retrieval.cache import get_retrieval_cache

                    cache = get_retrieval_cache(redis_client=r_client)
            except Exception as c_exc:  # noqa: BLE001
                logger.warning("retrieval_cache_init_failed", extra={"error": str(c_exc)})

        # Symbol Graph Expander wired with proper flag and settings (ISS-007)
        graph_expander = None
        if getattr(settings, "retrieval_graph_expansion_enabled", True):
            try:
                from ai.retrieval.graph_expansion import SymbolGraphExpander

                graph_expander = SymbolGraphExpander(
                    db=AsyncSessionLocal,
                    max_seeds=getattr(settings, "retrieval_graph_max_seeds", 5),
                    max_hops=getattr(settings, "retrieval_graph_max_hops", 1),
                    max_related_per_seed=getattr(
                        settings, "retrieval_graph_max_neighbors_per_seed", 10
                    ),
                    max_expanded_chunks=getattr(settings, "retrieval_graph_max_candidates", 30),
                    enabled=True,
                )
            except Exception as g_exc:  # noqa: BLE001
                logger.error("graph_expander_init_failed", extra={"error": str(g_exc)})

        retriever = HybridRetriever(
            vector_retriever=vector_retriever,
            lexical_retriever=lexical_retriever,
            reranker=reranker,
            graph_expander=graph_expander,
            cache=cache,
        )

        grounding_validator = GroundingValidator(db_session=AsyncSessionLocal)

        llm_gateway = getattr(app.state, "llm_gateway", None)
        app.state.rag_pipeline = RAGPipeline(
            retriever=retriever,
            llm_gateway=llm_gateway,
            grounding_validator=grounding_validator,
            max_context_tokens=getattr(settings, "ai_max_context_tokens", 100_000),
            max_output_tokens=getattr(settings, "ai_max_output_tokens", 2048),
            provider=getattr(settings, "ai_primary_provider", "groq"),
            model=settings.active_chat_model,
            db_session=AsyncSessionLocal,
        )
        has_retriever = retriever is not None
        has_llm = llm_gateway is not None
        is_ready = has_retriever and has_llm
        app.state.service_readiness["rag_pipeline"] = is_ready

        if settings.agentic_chat_enabled and llm_gateway is not None:
            try:
                from ai.agent.orchestrator import AgentOrchestrator

                app.state.agent_orchestrator = AgentOrchestrator(
                    llm_gateway=llm_gateway,
                    rag_pipeline=app.state.rag_pipeline,
                    model=settings.agent_model,
                    primary_provider=settings.agent_primary_provider,
                    fallback_provider=settings.agent_fallback_provider,
                    fallback_enabled=settings.agent_fallback_enabled,
                )
            except Exception as a_exc:  # noqa: BLE001
                logger.warning("agent_orchestrator_init_failed", extra={"error": str(a_exc)})

        logger.info(
            "rag_pipeline_init",
            extra={"has_retriever": has_retriever, "has_llm": has_llm, "is_ready": is_ready},
        )
        return is_ready
    except Exception as exc:
        logger.error("rag_pipeline_init_failed", extra={"error": str(exc)})
        app.state.rag_pipeline = None
        app.state.service_readiness["rag_pipeline"] = False
        return False


def init_intelligence_services(app: FastAPI) -> bool:
    """Initialize Week 2 & Week 3 developer intelligence and workflow services."""
    success = True
    llm_gateway = getattr(app.state, "llm_gateway", None)

    # Validate that required prompt template files exist on disk (task.md §8.A)
    try:
        from ai.prompts import validate_required_prompts

        validate_required_prompts()
    except Exception as exc:
        logger.error("ai_prompt_templates_validation_failed", extra={"error": str(exc)})

    # Explanation Service
    try:
        if getattr(app.state, "explanation_service", None) is None:
            if llm_gateway is not None:
                from app.services.explanation_orchestrator import LLMCodeExplanationService

                app.state.explanation_service = LLMCodeExplanationService(
                    llm_gateway=llm_gateway,
                    model=settings.active_chat_model,
                )
                app.state.service_readiness["explanation_service"] = True
                logger.info("explanation_service_ready")
            else:
                app.state.service_readiness["explanation_service"] = False
        else:
            app.state.service_readiness["explanation_service"] = True
    except Exception as exc:
        logger.error("explanation_service_init_failed", extra={"error": str(exc)})
        app.state.explanation_service = None
        app.state.service_readiness["explanation_service"] = False
        success = False

    # Bug Detection Service
    try:
        if getattr(app.state, "bug_detection_service", None) is None:
            if llm_gateway is not None:
                from app.services.bug_detection_orchestrator import LLMBugDetectionService

                app.state.bug_detection_service = LLMBugDetectionService(
                    llm_gateway=llm_gateway,
                    model=settings.active_chat_model,
                )
                app.state.service_readiness["bug_detection_service"] = True
                logger.info("bug_detection_service_ready")
            else:
                app.state.service_readiness["bug_detection_service"] = False
        else:
            app.state.service_readiness["bug_detection_service"] = True
    except Exception as exc:
        logger.error("bug_detection_service_init_failed", extra={"error": str(exc)})
        app.state.bug_detection_service = None
        app.state.service_readiness["bug_detection_service"] = False
        success = False

    # Test Generation Service
    try:
        if getattr(app.state, "test_generation_service", None) is None:
            if llm_gateway is not None:
                from app.services.test_generation_orchestrator import LLMTestGenerationService

                app.state.test_generation_service = LLMTestGenerationService(
                    llm_gateway=llm_gateway,
                    model=settings.active_chat_model,
                )
                app.state.service_readiness["test_generation_service"] = True
                logger.info("test_generation_service_ready")
            else:
                app.state.service_readiness["test_generation_service"] = False
        else:
            app.state.service_readiness["test_generation_service"] = True
    except Exception as exc:
        logger.error("test_generation_service_init_failed", extra={"error": str(exc)})
        app.state.test_generation_service = None
        app.state.service_readiness["test_generation_service"] = False
        success = False

    # Code Review Service
    try:
        if getattr(app.state, "code_review_service", None) is None:
            if llm_gateway is not None:
                from app.services.code_review_orchestrator import LLMCodeReviewService

                app.state.code_review_service = LLMCodeReviewService(
                    llm_gateway=llm_gateway,
                    model=settings.active_chat_model,
                )
                app.state.service_readiness["code_review_service"] = True
                logger.info("code_review_service_ready")
            else:
                app.state.service_readiness["code_review_service"] = False
        else:
            app.state.service_readiness["code_review_service"] = True
    except Exception as exc:
        logger.error("code_review_service_init_failed", extra={"error": str(exc)})
        app.state.code_review_service = None
        app.state.service_readiness["code_review_service"] = False
        success = False

    # Static Reviewer & Static Bug Scanner (Audit A1.3)
    try:
        if getattr(app.state, "static_reviewer", None) is None:
            from review.static_reviewer import StaticReviewer

            app.state.static_reviewer = StaticReviewer()
            logger.info("static_reviewer_ready")
    except Exception as exc:
        logger.warning("static_reviewer_init_failed", extra={"error": str(exc)})
        app.state.static_reviewer = None

    try:
        if getattr(app.state, "static_bug_scanner", None) is None:
            from scanner.static_bug_scanner import StaticBugScanner

            app.state.static_bug_scanner = StaticBugScanner()
            logger.info("static_bug_scanner_ready")
    except Exception as exc:
        logger.warning("static_bug_scanner_init_failed", extra={"error": str(exc)})
        app.state.static_bug_scanner = None

    try:
        if getattr(app.state, "investigation_service", None) is None:
            from app.services.investigation.service import InvestigationService

            app.state.investigation_service = InvestigationService()
            app.state.service_readiness["investigation_queue"] = True
    except Exception as exc:
        logger.warning("investigation_service_init_failed", extra={"error": str(exc)})
        app.state.investigation_service = None

    # Task Planner (Week 3 F32)
    try:
        if getattr(app.state, "task_planner", None) is None:
            if llm_gateway is not None:
                from ai.services.task_planner import TaskPlanner

                app.state.task_planner = TaskPlanner(
                    llm_gateway=llm_gateway,
                    model=settings.active_chat_model,
                )
                app.state.service_readiness["task_planner"] = True
                logger.info("task_planner_ready")
            else:
                app.state.task_planner = None
                app.state.service_readiness["task_planner"] = False
        else:
            app.state.service_readiness["task_planner"] = True
    except Exception as exc:
        logger.error("task_planner_init_failed", extra={"error": str(exc)})
        app.state.task_planner = None
        app.state.service_readiness["task_planner"] = False
        success = False

    # Task Execution Orchestrator (Week 3 F33-F39)
    try:
        if getattr(app.state, "task_execution_orchestrator", None) is None:
            from app.services.task_execution_orchestrator import TaskExecutionOrchestrator

            app.state.task_execution_orchestrator = TaskExecutionOrchestrator(
                llm_gateway=_LoopBoundGateway(llm_gateway) if llm_gateway else None,
            )
            app.state.service_readiness["task_execution_orchestrator"] = True
            logger.info("task_execution_orchestrator_ready")
        else:
            app.state.service_readiness["task_execution_orchestrator"] = True
    except Exception as exc:
        logger.error("task_execution_orchestrator_init_failed", extra={"error": str(exc)})
        app.state.task_execution_orchestrator = None
        app.state.service_readiness["task_execution_orchestrator"] = False

    return success


def init_history_services(app: FastAPI) -> bool:
    """Initialize Week 2 Day 2–6 History Persistence Services."""
    try:
        from app.core.database import SessionLocal
        from app.services.explanation_history_service import ExplanationHistoryService
        from app.services.bug_scan_history_service import BugScanHistoryService
        from app.services.test_generation_history_service import TestGenerationHistoryService
        from app.services.review_history_service import ReviewHistoryService
        from app.services.analysis_run_history_service import AnalysisRunHistoryService
        from app.services.task_history_service import TaskHistoryService

        app.state.explanation_history_service = ExplanationHistoryService(
            session_factory=SessionLocal
        )
        app.state.bug_scan_history_service = BugScanHistoryService(session_factory=SessionLocal)
        app.state.test_generation_history_service = TestGenerationHistoryService(
            session_factory=SessionLocal
        )
        app.state.review_history_service = ReviewHistoryService(session_factory=SessionLocal)
        app.state.analysis_run_service = AnalysisRunHistoryService(session_factory=SessionLocal)
        app.state.task_history_service = TaskHistoryService(session_factory=SessionLocal)

        app.state.service_readiness["history_services"] = True
        logger.info("history_services_ready")
        return True
    except Exception as exc:
        logger.error("history_services_init_failed", extra={"error": str(exc)})
        app.state.explanation_history_service = None
        app.state.bug_scan_history_service = None
        app.state.test_generation_history_service = None
        app.state.review_history_service = None
        app.state.analysis_run_service = None
        app.state.task_history_service = None
        app.state.service_readiness["history_services"] = False
        return False


async def init_github_service(app: FastAPI) -> bool:
    """Initialize GitHub App integration service."""
    try:
        from app.integrations.github.service import GitHubService
        from app.core.redis import get_redis_async

        app.state.github_service = GitHubService(
            redis=await get_redis_async(),
            settings=settings,
        )
        app.state.service_readiness["github_service"] = True
        logger.info("github_service_ready")
        return True
    except Exception as exc:
        logger.warning("github_service_init_failed", extra={"error": str(exc)})
        app.state.github_service = None
        app.state.service_readiness["github_service"] = False
        return False


def start_reranker_warm_up(app: FastAPI) -> asyncio.Task | None:
    """Launch CrossEncoder warm-up off the startup path so HTTP readiness is immediate."""
    warm_up_setting = getattr(settings, "reranker_warm_up_on_startup", None)
    should_warm_up = settings.is_production if warm_up_setting is None else bool(warm_up_setting)
    if not should_warm_up:
        return None

    reranker = getattr(app.state, "reranker", None)
    warm_up = getattr(reranker, "warm_up", None)
    if not callable(warm_up):
        return None

    async def _run() -> None:
        started = time.monotonic()
        try:
            await asyncio.to_thread(warm_up)
            duration_ms = round((time.monotonic() - started) * 1000, 1)
            logger.info("reranker_warm_up_complete", extra={"duration_ms": duration_ms})
        except Exception as exc:  # noqa: BLE001
            logger.warning("reranker_warm_up_failed", extra={"error": str(exc)})

    return asyncio.create_task(_run(), name="reranker-warm-up")


def _run_startup_reconciliation(app: FastAPI) -> None:
    """Reconcile stale sync jobs, interrupted tasks, and workspaces in a worker thread."""
    try:
        from app.core.database import SessionLocal
        from app.repositories.task_repository import TaskRepository
        from app.services.repository_sync import reconcile_stale_sync_jobs

        with SessionLocal() as db_session:
            reconciled = reconcile_stale_sync_jobs(db_session, timeout_seconds=600)
            if reconciled:
                logger.info(
                    "startup_stale_sync_jobs_reconciled",
                    extra={"count": len(reconciled), "job_ids": [str(jid) for jid in reconciled]},
                )

            task_repo = TaskRepository(db_session)
            interrupted_tasks = task_repo.reconcile_interrupted_tasks()
            if interrupted_tasks:
                logger.info(
                    "startup_interrupted_tasks_reconciled",
                    extra={
                        "count": len(interrupted_tasks),
                        "task_ids": [str(tid) for tid in interrupted_tasks],
                    },
                )

        orch = getattr(app.state, "task_execution_orchestrator", None)
        if orch is not None:
            orch.workspace_manager.recover_workspaces(auto_reconcile=True)
    except Exception as exc:
        logger.warning("startup_reconciliation_failed", extra={"error": str(exc)})


def _should_start_auth_revocation_subscriber() -> bool:
    """Only hold a persistent Redis pub/sub connection when cross-worker broadcast is needed."""
    if settings.app_env.strip().lower() in {"testing", "test"}:
        return False
    explicit = getattr(settings, "auth_revocation_pubsub_enabled", None)
    if explicit is not None:
        return bool(explicit)
    try:
        workers = int(os.getenv("UVICORN_WORKERS", "1"))
    except ValueError:
        workers = 1
    return workers > 1


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize process-wide infrastructure before serving requests."""
    configure_logging(settings.log_level)

    app.state.service_readiness = {
        "llm_gateway": False,
        "rag_pipeline": False,
        "explanation_service": False,
        "bug_detection_service": False,
        "test_generation_service": False,
        "code_review_service": False,
        "task_planner": False,
        "task_execution_orchestrator": False,
        "history_services": False,
        "github_service": False,
    }

    # Fail closed in production when required AI credentials are missing
    if settings.is_production:
        validate_runtime_credentials(settings)

    # Initialize OpenTelemetry & Observability (F31 - Issue #212)
    try:
        from app.observability import (
            setup_telemetry,
            instrument_httpx,
            instrument_sqlalchemy,
            instrument_redis,
            get_langfuse_adapter,
        )

        telemetry_mgr = setup_telemetry(settings)
        if telemetry_mgr.is_initialized:
            instrument_httpx()
            from app.core.database import engine

            instrument_sqlalchemy(engine)
            try:
                instrument_redis()
            except Exception as exc:
                logger.debug("Redis instrumentation skipped: %s", exc)
        get_langfuse_adapter(settings)
    except Exception as obs_exc:
        logger.warning("observability_startup_warning", extra={"error": str(obs_exc)})

    # Construct outbound clients after HTTPX instrumentation is installed.
    init_llm_gateway(app)
    init_rag_pipeline(app)
    init_intelligence_services(app)
    init_history_services(app)
    await init_github_service(app)
    reranker_warm_up_task = start_reranker_warm_up(app)

    # Wire global SSE broker to async Redis (when configured) and the API event loop
    try:
        from app.core.redis import get_redis_async
        from app.services.sse_redis_streams import configure_sse_broker

        sse_redis = None
        if settings.app_env.strip().lower() not in {"testing", "test"}:
            try:
                sse_redis = await get_redis_async()
            except Exception as redis_exc:
                logger.debug("sse_broker_redis_unavailable: %s", redis_exc)
        configure_sse_broker(redis_client=sse_redis, loop=asyncio.get_running_loop())
    except Exception as sse_exc:
        logger.debug("sse_broker_init_skipped: %s", sse_exc)

    # ── Reconcile Stale Sync Jobs & Interrupted Week 3 Tasks in Background ───
    reconciliation_task = None
    if settings.run_startup_reconciliation:
        reconciliation_task = asyncio.create_task(
            asyncio.to_thread(_run_startup_reconciliation, app),
            name="startup-reconciliation",
        )

    # ── Background Auth Revocation Subscriber (multi-worker only by default) ─
    auth_revocation_task = None
    if _should_start_auth_revocation_subscriber():
        try:
            from app.core.auth import revocation_subscriber_loop

            auth_revocation_task = asyncio.create_task(
                revocation_subscriber_loop(),
                name="auth-revocation-subscriber",
            )
        except Exception as exc:
            logger.debug("auth_revocation_subscriber_skipped: %s", exc)

    # ── Background Webhook Worker Task ───────────────────────────────────────
    webhook_worker_task = None
    if not settings.disable_embedded_webhook_worker:
        try:
            from app.services.webhook_worker import webhook_worker_loop

            webhook_worker_task = asyncio.create_task(webhook_worker_loop(app))
            logger.info("webhook_worker_task_started")
        except Exception as exc:
            logger.warning("webhook_worker_task_failed", extra={"error": str(exc)})

    # ── Background Sync Worker Task ──────────────────────────────────────────
    sync_worker_stop_event = asyncio.Event()
    app.state.sync_worker_stop_event = sync_worker_stop_event
    sync_worker_task = None
    app.state.sync_worker_task = None
    if getattr(settings, "disable_embedded_sync_worker", False):
        logger.info(
            "embedded_sync_worker_disabled_by_config",
            extra={"is_production": settings.is_production},
        )
    else:
        try:
            from app.services.sync_worker import sync_worker_loop
            from app.workers.sync_worker import generate_worker_id

            sync_worker_task = asyncio.create_task(
                sync_worker_loop(
                    app,
                    worker_id=generate_worker_id(),
                    stop_event=sync_worker_stop_event,
                ),
                name="embedded-sync-worker",
            )
            app.state.sync_worker_task = sync_worker_task
            logger.info("sync_worker_task_started")
        except Exception as exc:
            logger.warning("sync_worker_task_failed", extra={"error": str(exc)})

    # ── Background Investigation Worker Task (dev/emergency opt-in only) ───────
    inv_worker_stop_event = asyncio.Event()
    inv_worker_task = None
    if getattr(settings, "enable_embedded_investigation_worker", False):
        try:
            from app.workers.investigation_worker import generate_worker_id as gen_inv_id, run_worker as run_inv_worker

            inv_worker_task = asyncio.create_task(
                run_inv_worker(gen_inv_id(), stop_event=inv_worker_stop_event),
                name="embedded-investigation-worker",
            )
            logger.info("embedded_investigation_worker_started")
        except Exception as exc:
            logger.warning("embedded_investigation_worker_failed", extra={"error": str(exc)})

    yield

    inv_worker_stop_event.set()
    if inv_worker_task is not None:
        if not inv_worker_task.done():
            inv_worker_task.cancel()
        try:
            await inv_worker_task
        except (asyncio.CancelledError, Exception):
            pass

    if auth_revocation_task is not None and not auth_revocation_task.done():
        auth_revocation_task.cancel()
        try:
            await auth_revocation_task
        except (asyncio.CancelledError, Exception):
            pass

    if reranker_warm_up_task is not None and not reranker_warm_up_task.done():
        reranker_warm_up_task.cancel()
        try:
            await reranker_warm_up_task
        except (asyncio.CancelledError, Exception):
            pass

    if webhook_worker_task:
        webhook_worker_task.cancel()
        try:
            await webhook_worker_task
        except (asyncio.CancelledError, Exception):
            pass

    sync_worker_stop_event.set()
    if sync_worker_task is not None:
        if not sync_worker_task.done():
            sync_worker_task.cancel()
        try:
            await sync_worker_task
        except (asyncio.CancelledError, Exception):
            pass

    if reconciliation_task is not None and not reconciliation_task.done():
        await asyncio.wait({reconciliation_task}, timeout=10)

    # Clean shutdown of infrastructure
    gw = getattr(app.state, "llm_gateway", None)
    if gw is not None and hasattr(gw, "aclose"):
        try:
            await gw.aclose()
        except Exception as exc:
            logger.debug("llm_gateway_cleanup_error", extra={"error": str(exc)})

    emb = getattr(app.state, "embedding_service", None)
    if emb is not None and hasattr(emb, "aclose"):
        try:
            await emb.aclose()
        except Exception as exc:
            logger.debug("embedding_service_cleanup_error", extra={"error": str(exc)})

    try:
        from app.core.http_client import close_shared_http_client

        await close_shared_http_client()
    except Exception as exc:
        logger.debug("shared_http_client_cleanup_error", extra={"error": str(exc)})

    try:
        from app.services.sse_redis_streams import configure_sse_broker

        configure_sse_broker(redis_client=None, loop=None)
    except Exception as exc:
        logger.debug("sse_broker_cleanup_skipped: %s", exc)

    try:
        from app.core.redis import close_redis, close_redis_async

        close_redis()
        await close_redis_async()
    except Exception as exc:
        logger.debug("redis_cleanup_error", extra={"error": str(exc)})

    try:
        from app.core.database import engine, async_engine

        engine.dispose()
        await async_engine.dispose()
    except Exception as exc:
        logger.debug("db_dispose_error", extra={"error": str(exc)})

    # Shutdown OpenTelemetry and Langfuse
    try:
        from app.observability import shutdown_telemetry, get_langfuse_adapter

        shutdown_telemetry()
        get_langfuse_adapter().shutdown()
    except Exception as obs_shut_exc:
        logger.debug("observability_shutdown_error", extra={"error": str(obs_shut_exc)})

    logger.info("app_shutdown")
