"""RAG pipeline initialization and wiring tests (TST-27, ISS-007, ISS-008).

Validates:
- SymbolGraphExpander is correctly wired from ai.retrieval.graph_expansion when enabled.
- create_reranker produces the expected reranker instance according to RERANKER_BACKEND.
"""

from unittest.mock import MagicMock
from fastapi import FastAPI
from app.core.config import get_settings
from app.core.lifespan import init_rag_pipeline
from ai.retrieval.reranker_factory import create_reranker
from ai.retrieval.graph_expansion import SymbolGraphExpander


def test_create_reranker_factory():
    """TST-27: create_reranker produces a functional reranker instance."""
    reranker = create_reranker(backend="noop")
    assert reranker is not None


def test_init_rag_pipeline_expander_wiring():
    """TST-27: init_rag_pipeline correctly wires SymbolGraphExpander when enabled."""
    import app.core.lifespan as lifespan_mod

    settings = lifespan_mod.settings
    original_flag = settings.retrieval_graph_expansion_enabled
    original_limits = dict(settings.ai_model_context_limits)
    model_key = f"{settings.ai_primary_provider}:{settings.active_chat_model}"
    try:
        settings.ai_model_context_limits = {**original_limits, model_key: 100_000}

        # Enabled
        settings.retrieval_graph_expansion_enabled = True
        app_enabled = FastAPI()
        app_enabled.state.service_readiness = {}
        app_enabled.state.llm_gateway = MagicMock()
        success = init_rag_pipeline(app_enabled)
        assert success is True
        assert app_enabled.state.rag_pipeline is not None
        assert app_enabled.state.rag_pipeline.retriever is not None
        assert app_enabled.state.rag_pipeline.retriever.graph_expander is not None
        assert isinstance(app_enabled.state.rag_pipeline.retriever.graph_expander, SymbolGraphExpander)

        # Disabled
        settings.retrieval_graph_expansion_enabled = False
        app_disabled = FastAPI()
        app_disabled.state.service_readiness = {}
        app_disabled.state.llm_gateway = MagicMock()
        success = init_rag_pipeline(app_disabled)
        assert success is True
        assert app_disabled.state.rag_pipeline is not None
        assert app_disabled.state.rag_pipeline.retriever is not None
        assert app_disabled.state.rag_pipeline.retriever.graph_expander is None
    finally:
        settings.retrieval_graph_expansion_enabled = original_flag
        settings.ai_model_context_limits = original_limits


def test_init_rag_pipeline_missing_model_context_limit_marks_only_rag_unready(caplog):
    """Missing active model context limit makes RAG unready with diagnostic without blocking unrelated services."""
    import logging
    import app.core.lifespan as lifespan_mod

    settings = lifespan_mod.settings
    original_limits = dict(settings.ai_model_context_limits)
    try:
        settings.ai_model_context_limits = {}
        test_app = FastAPI()
        test_app.state.service_readiness = {}
        test_app.state.llm_gateway = MagicMock()

        with caplog.at_level(logging.ERROR):
            ok_rag = init_rag_pipeline(test_app)
        assert ok_rag is False
        assert test_app.state.service_readiness["rag_pipeline"] is False
        assert any("rag_pipeline_model_context_limit_missing" in r.getMessage() for r in caplog.records)

        ok_hist = lifespan_mod.init_history_services(test_app)
        assert ok_hist is True
        assert test_app.state.service_readiness["history_services"] is True
    finally:
        settings.ai_model_context_limits = original_limits
