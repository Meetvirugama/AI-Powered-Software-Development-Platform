"""
Comprehensive Unit Tests for Feature F31 (Issue #212 & task4.md):
Distributed Tracing, LLM Observability & Agent Execution Monitoring.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
import pytest
from unittest.mock import MagicMock
import httpx
import respx
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
from pydantic import ValidationError

from opentelemetry import trace
from opentelemetry.trace import StatusCode

from app.core.logging import (
    JsonFormatter,
    agent_execution_id_context,
    analysis_run_id_context,
    request_id_context,
)
from app.core.config import Settings
from app.observability.instrumentation import instrument_fastapi
from app.observability.agent import trace_agent_execution, trace_tool_invocation
from app.observability.genai import (
    GEN_AI_FALLBACK_ATTEMPTED,
    GEN_AI_OPERATION_NAME,
    GEN_AI_REQUEST_MODEL,
    GEN_AI_RESPONSE_MODEL,
    GEN_AI_SYSTEM,
    GEN_AI_USAGE_INPUT_TOKENS,
    GEN_AI_USAGE_OUTPUT_TOKENS,
    build_llm_span_attributes,
)
from app.observability.langfuse_adapter import LangfuseAdapter
from app.observability.metrics import ObservabilityMetrics, get_observability_metrics
from app.observability.telemetry import (
    TelemetryManager,
    setup_telemetry,
    shutdown_telemetry,
)
from ai.llm.client import LLMGateway
from ai.llm.groq_provider import GroqProvider
from ai.llm.schemas import LLMRequest, LLMResponse, Message, LLMUnavailableError


@pytest.fixture(autouse=True)
def clean_telemetry():
    shutdown_telemetry()
    yield
    shutdown_telemetry()


# ---------------------------------------------------------------------------
# 1. OpenTelemetry Foundation Tests
# ---------------------------------------------------------------------------

def test_telemetry_manager_initialization():
    mgr = TelemetryManager(
        service_name="test-platform",
        service_version="2.0.0",
        environment="test",
        enabled=True,
        use_in_memory_exporter=True,
    )
    assert mgr.setup() is True
    assert mgr.is_initialized is True
    assert mgr.in_memory_exporter is not None
    assert mgr.tracer_provider is not None

    tracer = mgr.tracer_provider.get_tracer("test_tracer")
    with tracer.start_as_current_span("test_span") as span:
        span.set_attribute("custom.key", "custom_value")

    spans = mgr.in_memory_exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == "test_span"
    assert spans[0].attributes["custom.key"] == "custom_value"
    assert spans[0].resource.attributes["service.name"] == "test-platform"
    assert spans[0].resource.attributes["service.version"] == "2.0.0"

    mgr.shutdown()
    assert mgr.is_initialized is False


def test_telemetry_manager_disabled_behavior():
    mgr = TelemetryManager(enabled=False, use_in_memory_exporter=False)
    assert mgr.setup() is False
    assert mgr.is_initialized is False


def test_otel_configuration_bounds_and_exporter_failure(monkeypatch, caplog):
    from opentelemetry.exporter.otlp.proto.http import trace_exporter

    for rate in (-0.01, 1.01, float("nan")):
        with pytest.raises(ValidationError, match="otel_trace_sample_rate"):
            Settings(otel_trace_sample_rate=rate)
    assert Settings(otel_trace_sample_rate=0.2).otel_trace_sample_rate == 0.2

    def unavailable(**kwargs):
        assert kwargs["timeout"] == 5
        raise OSError("collector initialization detail")

    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", unavailable)
    settings = SimpleNamespace(
        otel_enabled=True, otel_traces_exporter="otlp",
        otel_exporter_otlp_endpoint="https://collector.invalid/v1/traces",
    )
    manager = setup_telemetry(settings)
    assert manager.is_initialized
    assert "telemetry_otlp_exporter_init_failed" in caplog.text
    assert "collector initialization detail" not in caplog.text

    settings.otel_exporter_otlp_endpoint = " "
    caplog.clear()
    assert setup_telemetry(settings).is_initialized
    assert "telemetry_otlp_exporter_init_failed" not in caplog.text


@pytest.mark.parametrize("endpoint", [
    "/v1/traces",
    "grpc://collector.invalid/v1/traces",
    "https:///v1/traces",
    "https://collector.invalid:65536/v1/traces",
    "https://collector.invalid:0/v1/traces",
    "https://collector.invalid/v1/traces?credential=dummy-query",
    "https://dummy-user@collector.invalid/v1/traces",
])
def test_invalid_otlp_endpoint_keeps_telemetry_running(endpoint, monkeypatch, caplog):
    from opentelemetry.exporter.otlp.proto.http import trace_exporter

    exporter = MagicMock()
    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", exporter)
    manager = setup_telemetry(SimpleNamespace(
        otel_enabled=True, otel_traces_exporter="otlp", otel_exporter_otlp_endpoint=endpoint,
    ))
    assert manager.is_initialized
    exporter.assert_not_called()
    assert "telemetry_otlp_exporter_init_failed" in caplog.text
    assert endpoint not in caplog.text


def test_fastapi_spans_exclude_health_and_sensitive_headers(monkeypatch):
    monkeypatch.setenv("OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST", ".*")
    monkeypatch.setenv("OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE", ".*")
    manager = setup_telemetry(SimpleNamespace(otel_enabled=True), use_in_memory_exporter=True)
    app = FastAPI()

    @app.get("/health/live")
    @app.get("/health/ready")
    @app.get("/api/v1/items")
    def handler(response: Response):
        response.headers["Set-Cookie"] = "dummy-cookie"
        return {"ok": True}

    assert instrument_fastapi(app)
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").status_code == 200
        assert client.get("/api/v1/items?query=synthetic-search", headers={
            "Authorization": "dummy-authorization",
            "Cookie": "dummy-cookie",
            "X-Runner-Token": "dummy-runner",
        }).status_code == 200

    spans = manager.in_memory_exporter.get_finished_spans()
    assert any(span.attributes.get("http.route") == "/api/v1/items" for span in spans)
    assert all("health" not in span.name for span in spans)
    assert all(not any("header" in key or "dummy-" in str(value) or "synthetic-" in str(value)
                       for key, value in span.attributes.items()) for span in spans)


def test_redis_statement_and_exception_details_are_not_exported():
    manager = setup_telemetry(SimpleNamespace(otel_enabled=True), use_in_memory_exporter=True)
    with trace.get_tracer("test").start_as_current_span("SET") as span:
        span.set_attributes({
            "db.system": "redis", "db.statement": "SET synthetic-key synthetic-value",
            "db.redis.args_length": 3,
        })
        span.record_exception(RuntimeError("synthetic credential"))
        span.set_status(trace.Status(StatusCode.ERROR, "synthetic credential"))
    (exported,) = manager.in_memory_exporter.get_finished_spans()
    assert exported.attributes["db.redis.args_length"] == 3
    assert "db.statement" not in exported.attributes
    assert exported.status.status_code == StatusCode.ERROR and exported.status.description is None
    assert exported.events[0].attributes["exception.type"] == "RuntimeError"
    assert "exception.message" not in exported.events[0].attributes


# ---------------------------------------------------------------------------
# 2. Structured Logging Trace Enrichment Tests
# ---------------------------------------------------------------------------

def test_json_formatter_enriches_with_trace_and_context_ids():
    mgr = setup_telemetry(use_in_memory_exporter=True)
    formatter = JsonFormatter()

    record = logging.LogRecord(
        name="test_logger",
        level=logging.INFO,
        pathname="test.py",
        lineno=10,
        msg="Sample log message",
        args=(),
        exc_info=None,
    )

    # Set context vars
    req_token = request_id_context.set("req-12345")
    run_token = analysis_run_id_context.set("run-67890")
    agent_token = agent_execution_id_context.set("agent-abcdef")

    tracer = trace.get_tracer("test")
    with tracer.start_as_current_span("active_trace_span") as span:
        ctx = span.get_span_context()
        expected_trace_id = format(ctx.trace_id, "032x")
        expected_span_id = format(ctx.span_id, "016x")

        output = formatter.format(record)
        data = json.loads(output)

        assert data["request_id"] == "req-12345"
        assert data["analysis_run_id"] == "run-67890"
        assert data["agent_execution_id"] == "agent-abcdef"
        assert data["trace_id"] == expected_trace_id
        assert data["span_id"] == expected_span_id
        assert data["message"] == "Sample log message"

    request_id_context.reset(req_token)
    analysis_run_id_context.reset(run_token)
    agent_execution_id_context.reset(agent_token)
    shutdown_telemetry()


# ---------------------------------------------------------------------------
# 3. GenAI Semantic Tracing Tests
# ---------------------------------------------------------------------------

def test_build_llm_span_attributes():
    attrs = build_llm_span_attributes(
        provider="groq",
        requested_model="openai/gpt-oss-120b",
        effective_model="openai/gpt-oss-120b",
        temperature=0.2,
        max_tokens=2048,
        input_tokens=150,
        output_tokens=60,
        finish_reason="STOP",
        tool_calls_count=2,
        fallback_attempted=True,
        initial_provider="groq",
        fallback_reason="RateLimitError",
        estimated_cost_usd=0.00005,
    )

    assert attrs[GEN_AI_SYSTEM] == "groq"
    assert attrs[GEN_AI_OPERATION_NAME] == "generate"
    assert attrs[GEN_AI_REQUEST_MODEL] == "openai/gpt-oss-120b"
    assert attrs[GEN_AI_RESPONSE_MODEL] == "openai/gpt-oss-120b"
    assert attrs[GEN_AI_USAGE_INPUT_TOKENS] == 150
    assert attrs[GEN_AI_USAGE_OUTPUT_TOKENS] == 60
    assert attrs[GEN_AI_FALLBACK_ATTEMPTED] is True
    assert attrs["gen_ai.fallback.initial_provider"] == "groq"
    assert attrs["gen_ai.fallback.target_provider"] == "groq"
    assert attrs["gen_ai.fallback.reason"] == "RateLimitError"
    assert attrs["gen_ai.usage.cost"] == 0.00005


@pytest.mark.asyncio
@respx.mock
async def test_llm_gateway_creates_genai_span():
    mgr = setup_telemetry(use_in_memory_exporter=True)

    provider = GroqProvider(api_keys=["gsk_test_key"])
    gateway = LLMGateway(provider=provider)

    mock_resp = {
        "choices": [
            {
                "message": {"role": "assistant", "content": "Hello, world!"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 20,
            "completion_tokens": 10,
        },
    }
    respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=mock_resp)
    )

    req = LLMRequest.create(
        model="openai/gpt-oss-120b",
        messages=[{"role": "user", "content": "hello"}],
    )
    resp = await gateway.generate(req)
    assert resp.content == "Hello, world!"

    spans = mgr.in_memory_exporter.get_finished_spans()
    assert any(s.name == "gen_ai.generate" for s in spans)
    gen_span = next(s for s in spans if s.name == "gen_ai.generate")
    assert gen_span.attributes[GEN_AI_SYSTEM] == "groq"
    assert gen_span.attributes[GEN_AI_REQUEST_MODEL] == "openai/gpt-oss-120b"
    assert gen_span.attributes[GEN_AI_USAGE_INPUT_TOKENS] == 20
    assert gen_span.attributes[GEN_AI_USAGE_OUTPUT_TOKENS] == 10
    assert gen_span.status.status_code == StatusCode.OK

    shutdown_telemetry()


@pytest.mark.asyncio
@respx.mock
async def test_llm_gateway_span_records_fallback():
    mgr = setup_telemetry(use_in_memory_exporter=True)

    primary = GroqProvider(api_keys=["gsk_primary_key"])
    secondary = GroqProvider(api_keys=["gsk_backup_key"])
    gateway = LLMGateway(primary=primary, secondary=secondary)

    route = respx.post("https://api.groq.com/openai/v1/chat/completions")
    route.side_effect = [
        httpx.Response(503, text="Service Unavailable"),
        httpx.Response(503, text="Service Unavailable"),
        httpx.Response(503, text="Service Unavailable"),
        httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "Fallback success"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 15, "completion_tokens": 5},
            },
        ),
    ]

    req = LLMRequest.create(
        model="openai/gpt-oss-120b",
        messages=[{"role": "user", "content": "hi"}],
    )
    resp = await gateway.generate(req)
    assert resp.content == "Fallback success"

    spans = mgr.in_memory_exporter.get_finished_spans()
    gen_span = next(s for s in spans if s.name == "gen_ai.generate")
    assert gen_span.attributes[GEN_AI_FALLBACK_ATTEMPTED] is True
    assert gen_span.attributes["gen_ai.fallback.initial_provider"] == "groq"
    assert gen_span.attributes["gen_ai.fallback.target_provider"] == "groq"

    shutdown_telemetry()


# ---------------------------------------------------------------------------
# 4. Autonomous Agent and Tool Tracing Tests
# ---------------------------------------------------------------------------

def test_trace_agent_and_tool_execution():
    mgr = setup_telemetry(use_in_memory_exporter=True)

    with trace_agent_execution(
        execution_id="agent-run-101",
        task_id="task-42",
        analysis_run_id="run-99",
    ) as agent_span:
        assert agent_span.is_recording()

        with trace_tool_invocation(
            tool_name="workspace.read_file",
            execution_id="agent-run-101",
            task_id="task-42",
            metadata={"path": "main.py"},
        ) as tool_span:
            assert tool_span.is_recording()

    spans = mgr.in_memory_exporter.get_finished_spans()
    assert len(spans) == 2

    tool_s = next(s for s in spans if s.name == "tool:workspace.read_file")
    agent_s = next(s for s in spans if s.name == "agent.execution")

    assert tool_s.attributes["tool.name"] == "workspace.read_file"
    assert tool_s.attributes["tool.status"] == "success"
    assert tool_s.parent.span_id == agent_s.context.span_id

    assert agent_s.attributes["agent.execution.id"] == "agent-run-101"
    assert agent_s.attributes["agent.status"] == "completed"

    shutdown_telemetry()


def test_trace_tool_invocation_records_error():
    mgr = setup_telemetry(use_in_memory_exporter=True)

    with pytest.raises(RuntimeError, match="disk error"):
        with trace_tool_invocation(tool_name="command.run"):
            raise RuntimeError("disk error")

    spans = mgr.in_memory_exporter.get_finished_spans()
    assert len(spans) == 1
    tool_s = spans[0]
    assert tool_s.attributes["tool.status"] == "error"
    assert tool_s.status.status_code == StatusCode.ERROR

    shutdown_telemetry()


# ---------------------------------------------------------------------------
# 5. Langfuse Adapter Tests
# ---------------------------------------------------------------------------

def test_langfuse_adapter_noop_when_disabled():
    adapter = LangfuseAdapter(enabled=False)
    assert adapter.is_active is False
    # Calling methods must be completely safe no-ops
    adapter.record_generation(
        trace_id="trace-123",
        model="openai/gpt-oss-120b",
        provider="groq",
        input_tokens=100,
        output_tokens=50,
    )
    adapter.record_tool_call(trace_id="trace-123", tool_name="bash", duration_ms=120)
    adapter.flush()
    adapter.shutdown()


def test_langfuse_adapter_records_with_mock_client():
    mock_client = MagicMock()
    adapter = LangfuseAdapter(
        enabled=True,
        capture_prompts=False,
        capture_responses=False,
        client=mock_client,
    )
    assert adapter.is_active is True

    adapter.record_generation(
        trace_id="trace-abc",
        name="llm.generate",
        model="openai/gpt-oss-120b",
        provider="groq",
        input_tokens=100,
        output_tokens=50,
        latency_ms=250.0,
        finish_reason="STOP",
        prompt="Sensitive user prompt",
        completion="Model completion",
    )

    mock_client.generation.assert_called_once()
    kwargs = mock_client.generation.call_args.kwargs
    assert kwargs["trace_id"] == "trace-abc"
    assert kwargs["model"] == "openai/gpt-oss-120b"
    # Privacy safeguard: input and output are None because capture_prompts=False
    assert kwargs["input"] is None
    assert kwargs["output"] is None
    assert kwargs["usage"] == {"input": 100, "output": 50, "total": 150}

    # Tool invocation recording
    adapter.record_tool_call(
        trace_id="trace-abc",
        tool_name="grep",
        duration_ms=45.0,
    )
    mock_client.span.assert_called_once()
    assert mock_client.span.call_args.kwargs["name"] == "tool:grep"


def test_langfuse_adapter_privacy_opt_in():
    mock_client = MagicMock()
    adapter = LangfuseAdapter(
        enabled=True,
        capture_prompts=True,
        capture_responses=True,
        client=mock_client,
    )
    adapter.record_generation(
        trace_id="trace-abc",
        model="gpt-4o",
        provider="groq",
        prompt="Public code",
        completion="Generated test",
    )
    kwargs = mock_client.generation.call_args.kwargs
    assert kwargs["input"] == "Public code"
    assert kwargs["output"] == "Generated test"


# ---------------------------------------------------------------------------
# 6. Metrics Recording Tests
# ---------------------------------------------------------------------------

def test_metrics_recorder():
    metrics_recorder = get_observability_metrics()
    # Must record without raising any exception
    metrics_recorder.record_llm_request(
        provider="groq",
        model="openai/gpt-oss-120b",
        duration_s=0.25,
        input_tokens=100,
        output_tokens=50,
        success=True,
        fallback_occurred=True,
        initial_provider="groq",
    )
    metrics_recorder.record_agent_execution(status="completed", duration_s=1.5)
    metrics_recorder.record_tool_invocation(tool_name="file_read", duration_s=0.05, success=True)
