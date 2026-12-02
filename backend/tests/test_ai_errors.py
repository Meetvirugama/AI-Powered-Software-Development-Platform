import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from ai.retrieval.base import CodeChunk
from ai.schemas.grounding import GroundingValidator

from app.core.errors import APIError, ErrorCode
from ai.schemas.output import RepositoryAnswer

# We are testing the RAGPipeline which we will build in ai.pipeline
# If this import fails, it means we need to build the pipeline (Step 2!)
from ai.pipeline import RAGPipeline
from ai.llm.schemas import LLMTimeoutError, LLMUnavailableError

@pytest.mark.asyncio
async def test_llm_timeout_returns_structured_error():
    """Test that an LLM timeout gracefully returns an APIError (503 Service Unavailable)."""
    mock_llm = AsyncMock()
    mock_llm.generate.side_effect = LLMTimeoutError()
    pipeline = RAGPipeline(llm_gateway=mock_llm, retriever=AsyncMock())
    
    with pytest.raises(APIError) as exc_info:
        await pipeline.chat("How does auth work?", uuid4(), [])
        
    assert exc_info.value.code == ErrorCode.SERVICE_UNAVAILABLE
    assert "timed out" in exc_info.value.message.lower()
    assert exc_info.value.retryable is True

@pytest.mark.asyncio
async def test_llm_unavailable_retries_then_fails_gracefully():
    """Test that when AI provider is down, it gracefully returns a retryable APIError."""
    mock_llm = AsyncMock()
    mock_llm.generate.side_effect = LLMUnavailableError("AI provider is down")
    pipeline = RAGPipeline(llm_gateway=mock_llm, retriever=AsyncMock())
    
    with pytest.raises(APIError) as exc_info:
        await pipeline.chat("How does auth work?", uuid4(), [])
        
    assert exc_info.value.code == ErrorCode.SERVICE_UNAVAILABLE
    assert "unavailable" in exc_info.value.message.lower()
    assert exc_info.value.retryable is True

@pytest.mark.asyncio
async def test_zero_retrieval_results_returns_no_context_message():
    """Test that when DB search returns 0 results, it returns a safe fallback message."""
    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = []
    pipeline = RAGPipeline(retriever=mock_retriever)
    
    response = await pipeline.chat("How does auth work?", uuid4(), [])
    
    assert isinstance(response, RepositoryAnswer)
    assert "no relevant code found" in response.answer.lower()
    assert len(response.sources) == 0

@pytest.mark.asyncio
async def test_invalid_json_triggers_repair_loop():
    """Test that invalid JSON triggers a retry, and succeeds if the 2nd attempt is valid."""
    repo_id = uuid4()
    mock_llm = AsyncMock()
    # First call returns broken JSON, second call returns valid grounded JSON
    mock_llm.generate.side_effect = [
        AsyncMock(content="```json\n{ bad json \n```"), 
        AsyncMock(
            content=(
                '{"answer": "Auth is handled via JWT", '
                '"sources": [{"file": "src/auth.py", "start_line": 1, "end_line": 10}], '
                '"confidence": "high"}'
            )
        ),
    ]
    
    chunk = CodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=uuid4(),
        symbol_id=None,
        content="def authenticate(): return True",
        token_count=5,
        start_line=1,
        end_line=10,
        content_hash="h",
        score=0.9,
        file_path="src/auth.py",
    )
    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = [chunk]

    mock_db = MagicMock()
    mock_db.execute.return_value.scalar_one_or_none.return_value = SimpleNamespace(line_count=50)
    validator = GroundingValidator(db_session=mock_db)

    pipeline = RAGPipeline(
        llm_gateway=mock_llm,
        retriever=mock_retriever,
        grounding_validator=validator,
    )
    response = await pipeline.chat("How does auth work?", repo_id, [])
    
    # Assert that the AI was called exactly 2 times (proving the repair loop worked)
    assert mock_llm.generate.call_count == 2
    assert response.answer == "Auth is handled via JWT"
    assert len(response.sources) == 1
