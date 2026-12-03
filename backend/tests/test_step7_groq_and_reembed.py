"""Regression TDD tests for Step 7 Groq streaming/retry pooling and streamed re-embedding backup."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest


@pytest.mark.asyncio
async def test_groq_stream_honors_max_attempts_and_400_recovers_through_429_rotation(monkeypatch):
    """BUG-15: generate_stream backs off using max_attempts (not _MAX_RETRIES) and 400/413 re-enter main retry loop."""
    from ai.llm.groq_provider import GroqProvider
    from ai.llm.schemas import LLMRequest, Message
    from ai.services.explanation_service import CodeExplanation

    sleep_delays: list[float] = []

    async def _capture_sleep(delay: float):
        sleep_delays.append(delay)

    monkeypatch.setattr(asyncio, "sleep", _capture_sleep)

    # 1. Single-key max_retries=5: 4x 503 then 200 SSE must sleep for all 4 failed attempts (< max_attempts=5)
    stream_calls = 0

    def _stream_handler(request: httpx.Request) -> httpx.Response:
        nonlocal stream_calls
        stream_calls += 1
        if stream_calls <= 4:
            return httpx.Response(503, text="Upstream busy")
        body = (
            b'data: {"choices":[{"delta":{"content":"recovered"},"finish_reason":"stop"}]}\n\n'
            b"data: [DONE]\n\n"
        )
        return httpx.Response(200, content=body, headers={"Content-Type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_stream_handler)) as client:
        prov = GroqProvider(api_keys=["gsk_stream_retry_only"], max_retries=5, client=client)
        chunks = [
            c
            async for c in prov.generate_stream(
                LLMRequest(model="openai/gpt-oss-120b", messages=[Message.user("hi")], stream=True)
            )
        ]

    assert "".join(c.delta for c in chunks) == "recovered"
    assert stream_calls == 5
    assert len(sleep_delays) == 4  # previously stopped sleeping at _MAX_RETRIES=3 (only 2 sleeps)

    # 2. 400 response_format fallback followed by 429 rate-limit must rotate keys via key_pool & succeed
    call_keys: list[str] = []

    def _400_then_429_handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        call_keys.append(auth)
        body_json = json.loads(request.content.decode("utf-8"))
        if len(call_keys) == 1:
            assert body_json.get("response_format", {}).get("type") == "json_schema"
            return httpx.Response(400, json={"error": {"message": "json_schema rejected"}})
        if len(call_keys) == 2:
            assert body_json.get("response_format") == {"type": "json_object"}
            return httpx.Response(400, json={"error": {"message": "response_format json_object unsupported"}})
        if len(call_keys) == 3:
            assert "response_format" not in body_json
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": {"message": "RL"}})
        payload_json = json.dumps(
            {
                "summary": "ok",
                "purpose": "Explains function",
                "inputs_and_outputs": "Takes none, returns ok",
            }
        )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": payload_json}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_400_then_429_handler)) as client:
        prov2 = GroqProvider(
            api_keys=["gsk_pool_key_alpha", "gsk_pool_key_beta"],
            max_retries=3,
            client=client,
        )
        res = await prov2.generate(
            LLMRequest(
                model="openai/gpt-oss-120b",
                messages=[Message.user("explain")],
                response_schema=CodeExplanation,
                response_schema_mode="strict",
            )
        )

    assert "Explains function" in res.content or '"summary": "ok"' in res.content
    assert len(call_keys) == 4
    assert call_keys[2] != call_keys[3]


@pytest.mark.asyncio
async def test_dual_write_migrator_streams_v1_backup_to_disk_and_restores_on_rollback():
    """BUG-21: activate_v2 streams v1 chunks to compressed disk backup instead of unbounded RAM list."""
    from indexer.incremental import ReembeddingMigrationManager, ReembeddingProgress

    repo_id = uuid4()
    file_id = uuid4()
    v1_rows = [
        (uuid4(), repo_id, file_id, None, f"chunk {i}", f"search {i}", 5, "[0.1,0.2]", i, i + 1, f"h{i}", "{}")
        for i in range(5)
    ]

    class _Res:
        def __init__(self, rows=None, first_row=None):
            self._rows = rows or []
            self._first = first_row

        def fetchall(self):
            return list(self._rows)

        def first(self):
            return self._first

    async def _exec(stmt, params=None):
        sql = str(stmt)
        if "SELECT id, repository_id, file_id" in sql:
            off = int((params or {}).get("offset", 0))
            lim = int((params or {}).get("limit", 2))
            return _Res(rows=v1_rows[off : off + lim])
        if "SELECT active_index_generation" in sql:
            return _Res(first_row=("gen-v1",))
        return _Res()

    restored_batches: list[list[dict]] = []

    async def _exec_batch(_stmt, rows, batch_size=250):
        restored_batches.append(list(rows))

    mock_emb = SimpleNamespace(profile_version="v2", model_name="m2", dimensions=768)
    mgr = ReembeddingMigrationManager(db_session=MagicMock(), embedding_service=mock_emb)
    mgr._indexer._execute = _exec  # type: ignore[assignment]
    mgr._indexer._execute_batch = _exec_batch  # type: ignore[assignment]
    mgr._indexer._commit = AsyncMock()  # type: ignore[assignment]
    mgr._indexer._rollback = AsyncMock()  # type: ignore[assignment]
    mgr._progress_by_repo[repo_id] = ReembeddingProgress(
        repository_id=repo_id, status="STAGED_VALIDATED", staged_generation="gen-v2"
    )
    mgr._staged_chunks_by_repo[repo_id] = {
        "a.py": [
            {
                "id": uuid4(),
                "repo_id": repo_id,
                "file_id": file_id,
                "symbol_id": None,
                "content": "v2",
                "code_search_text": "v2",
                "tokens": 1,
                "embedding": "[0.3,0.4]",
                "start": 1,
                "end": 1,
                "hash": "hv2",
                "metadata": "{}",
            }
        ]
    }

    await mgr.activate_v2(repo_id, batch_size=2)
    backup = mgr._v1_backup_by_repo[repo_id]
    assert len(backup) == 5
    # Must NOT be an in-memory list buffering all rows in RAM
    assert not isinstance(backup, list)
    backup_path = backup.path
    assert backup_path.exists()

    restored_batches.clear()
    await mgr.rollback_to_v1(repo_id)
    assert repo_id not in mgr._v1_backup_by_repo
    assert not backup_path.exists()
    total_restored = sum(len(b) for b in restored_batches)
    assert total_restored == 5
