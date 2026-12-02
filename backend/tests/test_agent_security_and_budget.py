"""
Security, Budget, and Concurrency Tests for Bounded Agentic Repository Chat.
Verifies Phase 6 requirements:
- Secret redaction in tool inputs and outputs
- Hard budget limits (tool calls, rounds, model calls, tokens, timeouts)
- Repeated tool call guardrails
- Isolated concurrent agent runs
"""

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from ai.agent.budget import AgentBudget
from ai.agent.orchestrator import AgentOrchestrator
from ai.agent.policy import sanitize_and_redact
from ai.agent.tool_registry import create_default_registry
from ai.llm.schemas import LLMToolRequest, LLMToolResponse
from ai.schemas.output import RepositoryAnswer, SourceReference


@pytest.mark.asyncio
async def test_secret_redaction_in_tool_output():
    raw_output = (
        "Database credentials found: postgresql://admin:ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456@db:5432/prod\n"
        "AWS Secret: AKIAIOSFODNN7EXAMPLE\n"
        "Private Key:\n-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA0\n-----END RSA PRIVATE KEY-----"
    )
    redacted = sanitize_and_redact(raw_output)
    assert "ghp_" not in redacted
    assert "AKIAIOSFODNN7EXAMPLE" not in redacted
    assert "BEGIN RSA PRIVATE KEY" not in redacted
    assert "[REDACTED" in redacted


@pytest.mark.asyncio
async def test_budget_enforces_tool_call_limit():
    budget = AgentBudget(max_tool_calls=3)
    assert budget.can_continue() is True
    assert budget.record_tool_call("tool1", {"a": 1}) is True
    assert budget.record_tool_call("tool2", {"b": 2}) is True
    assert budget.record_tool_call("tool3", {"c": 3}) is True
    assert budget.can_continue() is False


@pytest.mark.asyncio
async def test_budget_enforces_round_limit():
    budget = AgentBudget(max_rounds=2)
    assert budget.can_continue() is True
    budget.start_round()
    assert budget.can_continue() is True
    budget.start_round()
    assert budget.can_continue() is False


@pytest.mark.asyncio
async def test_budget_enforces_token_limits():
    budget = AgentBudget(max_input_tokens=1000, max_output_tokens=200)
    assert budget.can_continue() is True
    budget.record_model_call(input_tokens=800, output_tokens=150)
    assert budget.can_continue() is True
    budget.record_model_call(input_tokens=300, output_tokens=60)
    assert budget.can_continue() is False


@pytest.mark.asyncio
async def test_duplicate_tool_call_detection():
    budget = AgentBudget()
    # 1st call: allowed
    assert budget.record_tool_call("search_code", {"query": "auth_token"}) is True
    assert budget.is_repeated_call("search_code", {"query": "auth_token"}) is False
    # 2nd call: allowed (retry)
    assert budget.record_tool_call("search_code", {"query": "auth_token"}) is True
    assert budget.is_repeated_call("search_code", {"query": "auth_token"}) is True
    # 3rd call: rejected duplicate
    assert budget.record_tool_call("search_code", {"query": "auth_token"}) is False


@pytest.mark.asyncio
async def test_concurrent_agent_requests_isolation():
    """Verify concurrent agent executions do not leak state or budget between each other."""
    registry = create_default_registry()

    mock_llm_gateway = MagicMock()

    async def fake_generate(req: LLMToolRequest):
        user_msg = next((m.content for m in req.messages if m.role == "user"), "")
        return LLMToolResponse(
            content=f"Answer for {user_msg}",
            model="gemini-2.5-flash",
            provider="gemini",
            prompt_tokens=100,
            completion_tokens=50,
            tool_calls=[],
        )

    mock_llm_gateway.generate_with_tools = AsyncMock(side_effect=fake_generate)

    mock_rag_pipeline = MagicMock()

    async def fake_finalize(question, repository_id, evidence_chunks, history, agent_metadata):
        return RepositoryAnswer(
            answer=f"Final answer for {question}",
            sources=[SourceReference(file=f"{repository_id}/main.py", start_line=1, end_line=10)],
            confidence="high",
            status="completed",
            agent_metadata=agent_metadata,
        )

    mock_rag_pipeline.finalize_agent_chat = AsyncMock(side_effect=fake_finalize)
    mock_rag_pipeline._retrieve = AsyncMock(return_value=[])

    orchestrator = AgentOrchestrator(
        llm_gateway=mock_llm_gateway,
        tool_registry=registry,
        rag_pipeline=mock_rag_pipeline,
    )

    async def run_chat(repo_id, q_text):
        return await orchestrator.run(
            question=q_text,
            repository_id=repo_id,
        )

    repo_ids = [uuid.uuid4() for _ in range(5)]
    tasks = [
        run_chat(repo_ids[i], f"Question {i}")
        for i in range(5)
    ]
    results = await asyncio.gather(*tasks)

    for i, res in enumerate(results):
        assert f"Final answer for Question {i}" in res.answer
        assert res.agent_metadata is not None
        assert res.agent_metadata["mode"] == "agentic"
        assert res.agent_metadata["model_calls"] == 1
        assert res.sources[0].file == f"{repo_ids[i]}/main.py"


@pytest.mark.asyncio
async def test_tool_executor_truncation_updates_evidence_end_line_accurately():
    from ai.agent.schemas import AgentEvidenceItem, AgentToolContext, AgentToolResult
    from ai.agent.tool_executor import ToolExecutor
    from ai.agent.tool_registry import ToolRegistry
    from ai.llm.schemas import LLMToolCall

    registry = ToolRegistry()
    long_lines = "\n".join(f"line_{i} = 'value_' + '{i}'" for i in range(1, 201))

    async def big_handler(call_id, args, ctx):
        return AgentToolResult(
            call_id=call_id,
            tool_name="read_file_range",
            result={"content": long_lines},
            evidence=[
                AgentEvidenceItem(
                    repository_id=str(ctx.repository_id),
                    source_type="file_read",
                    file_path="src/big.py",
                    start_line=1,
                    end_line=200,
                    content=long_lines,
                    tool_name="read_file_range",
                )
            ],
        )

    registry.register("read_file_range", "Read file", {}, big_handler)
    executor = ToolExecutor(registry, max_result_bytes=512)
    res = await executor.execute(
        LLMToolCall(id="c1", name="read_file_range", arguments={"file_path": "src/big.py", "start_line": 1, "end_line": 200}),
        AgentToolContext(repository_id=uuid.uuid4()),
    )
    ev = res.evidence[0]
    assert ev.is_truncated is True
    assert ev.end_line < 200
    assert "line_200" not in ev.content
    assert f"line_{ev.end_line}" in ev.content


@pytest.mark.asyncio
async def test_agent_orchestrator_enforces_tool_def_budget_and_passes_remaining_allowance():
    from ai.agent.budget import AgentBudget
    from ai.agent.orchestrator import AgentOrchestrator
    from ai.agent.schemas import AgentEvidenceItem, AgentToolResult
    from ai.agent.tool_executor import ToolExecutor
    from ai.agent.tool_registry import ToolRegistry
    from ai.llm.schemas import LLMToolCall, LLMToolResponse

    repo_id = uuid.uuid4()
    registry = ToolRegistry()
    registry.register(
        "search_code",
        "Search repository code",
        {"type": "object", "properties": {"query": {"type": "string", "description": "q " * 40}}},
        AsyncMock(),
    )

    resp1 = LLMToolResponse(
        content="",
        tool_calls=[LLMToolCall(id="c1", name="search_code", arguments={"query": "auth"})],
        model="gemini-3.8-flash",
        input_tokens=400,
        output_tokens=150,
        provider="gemini",
    )
    resp2 = LLMToolResponse(
        content="Found auth",
        tool_calls=[],
        model="gemini-3.8-flash",
        input_tokens=500,
        output_tokens=200,
        provider="gemini",
    )
    mock_gw = MagicMock()
    mock_gw.generate_with_tools = AsyncMock(side_effect=[resp1, resp2])

    mock_exec = AsyncMock(spec=ToolExecutor)
    mock_exec.execute.return_value = AgentToolResult(
        call_id="c1",
        tool_name="search_code",
        result={"matches": ["src/auth.py"]},
        evidence=[
            AgentEvidenceItem(
                repository_id=str(repo_id),
                source_type="file_read",
                file_path="src/auth.py",
                start_line=1,
                end_line=10,
                content="def auth(): return True",
                tool_name="search_code",
            )
        ],
    )

    from types import SimpleNamespace

    captured_finalize_kwargs = {}

    async def fake_finalize(
        *,
        question,
        repository_id,
        evidence_chunks,
        history=None,
        memory=None,
        model=None,
        agent_metadata=None,
        max_input_tokens=None,
        max_output_tokens=None,
        provider=None,
        agent_budget=None,
    ):
        captured_finalize_kwargs.update(
            {
                "question": question,
                "repository_id": repository_id,
                "evidence_chunks": evidence_chunks,
                "model": model,
                "max_input_tokens": max_input_tokens,
                "max_output_tokens": max_output_tokens,
                "provider": provider,
                "agent_budget": agent_budget,
            }
        )
        return RepositoryAnswer(
            answer="Auth is in src/auth.py",
            sources=[SourceReference(file="src/auth.py", start_line=1, end_line=10)],
            confidence="high",
            status="completed",
            agent_metadata=agent_metadata,
        )

    mock_rag = SimpleNamespace(_retrieve=AsyncMock(return_value=[]), finalize_agent_chat=fake_finalize)

    budget = AgentBudget(max_rounds=3, max_input_tokens=2000, max_output_tokens=1000)
    orch = AgentOrchestrator(llm_gateway=mock_gw, tool_registry=registry, tool_executor=mock_exec, rag_pipeline=mock_rag)
    await orch.run(question="Where is auth?", repository_id=repo_id, budget=budget)

    # Round calls consumed 400+500=900 input and 150+200=350 output -> remaining 1100 and 650 passed
    assert captured_finalize_kwargs["max_input_tokens"] == 1100
    assert captured_finalize_kwargs["max_output_tokens"] == 650
    assert captured_finalize_kwargs["agent_budget"] is budget

    # Tiny input budget where tool definitions + mandatory question exceed cap -> zero tool-round LLM calls
    mock_gw_over = MagicMock()
    mock_gw_over.generate_with_tools = AsyncMock()
    orch_over = AgentOrchestrator(llm_gateway=mock_gw_over, tool_registry=registry, tool_executor=mock_exec, rag_pipeline=mock_rag)
    tiny_budget = AgentBudget(max_rounds=2, max_input_tokens=20, max_output_tokens=500)
    res_tiny = await orch_over.run(question="Where is auth?", repository_id=repo_id, budget=tiny_budget)
    assert mock_gw_over.generate_with_tools.await_count == 0
    assert res_tiny.agent_metadata is not None
