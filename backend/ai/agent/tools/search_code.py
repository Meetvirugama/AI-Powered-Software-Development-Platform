"""
Repository Tool: search_code (task.md §10.1).

Searches repository code chunks using the existing HybridRetriever service.
Enforces query sanitization, repository scoping, result limits, and evidence collection.
"""

from __future__ import annotations

import logging
from typing import Any

from ai.agent.errors import AgentToolExecutionError
from ai.agent.policy import validate_search_query
from ai.agent.schemas import AgentEvidenceItem, AgentToolContext, AgentToolResult
from ai.retrieval.base import RepositoryIndexUnavailableError

logger = logging.getLogger(__name__)

TOOL_NAME = "search_code"
TOOL_DESCRIPTION = (
    "Search repository code chunks to find relevant functions, classes, and logic. "
    "Input a semantic or keyword query describing the code logic you are investigating."
)
TOOL_PARAMETERS = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "description": "Search query describing the function, logic, or bug to locate.",
        },
        "top_k": {
            "type": "integer",
            "description": "Number of candidate results to return (1-10, default 5).",
            "default": 5,
        },
    },
    "required": ["query"],
}


async def run_search_code(
    call_id: str,
    arguments: dict[str, Any],
    context: AgentToolContext,
) -> AgentToolResult:
    """Execute hybrid repository code search."""
    raw_query = arguments.get("query", "")
    raw_top_k = arguments.get("top_k", 5)

    query, top_k = validate_search_query(raw_query, raw_top_k)

    if context.retriever is None or not hasattr(context.retriever, "retrieve"):
        return AgentToolResult(
            call_id=call_id,
            tool_name=TOOL_NAME,
            result={"results": [], "total": 0, "message": "Retriever is currently unavailable."},
            is_error=False,
        )

    try:
        chunks = await context.retriever.retrieve(
            query=query,
            repository_id=context.repository_id,
            top_k=top_k,
        )
    except RepositoryIndexUnavailableError:
        raise
    except Exception as exc:
        logger.error("agent_tool_search_code_failed", extra={"error": str(exc), "query": query})
        raise AgentToolExecutionError(f"Search retrieval failed: {exc}") from exc

    formatted_results: list[dict[str, Any]] = []
    evidence_items: list[AgentEvidenceItem] = []
    seen_spans: set[tuple[str, int, int]] = set()

    for c in chunks:
        if len(formatted_results) >= top_k:
            break
        file_path = getattr(c, "file_path", "") or ""
        start_line = int(getattr(c, "start_line", 1) or 1)
        end_line = int(getattr(c, "end_line", 1) or 1)
        span_key = (file_path.replace("\\", "/").strip(), start_line, end_line)
        if span_key in seen_spans:
            continue
        seen_spans.add(span_key)
        content = str(getattr(c, "content", "") or "")
        score = float(getattr(c, "score", 0.0) or 0.0)
        chunk_id_str = str(getattr(c, "id", ""))
        ch_meta = getattr(c, "metadata", None)
        retrieval_source = (
            ch_meta.get("retrieval_source")
            if isinstance(ch_meta, dict) and ch_meta.get("retrieval_source")
            else "db_chunk"
        )

        formatted_results.append({
            "chunk_id": chunk_id_str,
            "file_path": file_path,
            "start_line": start_line,
            "end_line": end_line,
            "score": round(score, 4),
            "content": content,
        })

        expected_state = getattr(context, "expected_index_state", None)
        ev_gen = (
            ch_meta.get("index_generation")
            if isinstance(ch_meta, dict) and ch_meta.get("index_generation")
            else getattr(expected_state, "active_index_generation", None)
        )
        ev_rev = (
            ch_meta.get("source_revision")
            if isinstance(ch_meta, dict) and ch_meta.get("source_revision")
            else getattr(expected_state, "source_revision", None)
        )

        evidence_items.append(
            AgentEvidenceItem(
                repository_id=str(context.repository_id),
                source_type="retrieval",
                file_path=file_path,
                start_line=start_line,
                end_line=end_line,
                content=content,
                chunk_id=chunk_id_str,
                score=score,
                tool_name=TOOL_NAME,
                retrieval_source=retrieval_source,
                index_generation=ev_gen,
                source_revision=ev_rev,
            )
        )

    return AgentToolResult(
        call_id=call_id,
        tool_name=TOOL_NAME,
        result={"results": formatted_results, "total": len(formatted_results)},
        evidence=evidence_items,
        is_error=False,
    )
