"""
Tool Executor with Sandbox Bounds, Timeouts, and Redaction (task.md §4.1, §9.2).

Guarantees:
- Enforces strict execution timeouts (default 5.0s per tool call).
- Truncates oversized results to a maximum of 8 KB.
- Applies secret redaction on tool results before return to the LLM.
- Normalizes all runtime exceptions into safe structured error results.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from app.core.config import get_settings

from ai.agent.errors import AgentToolValidationError
from ai.agent.policy import MAX_TOOL_RESULT_BYTES, sanitize_and_redact, truncate_tool_output
from ai.agent.schemas import AgentToolContext, AgentToolResult
from ai.agent.tool_registry import ToolRegistry
from ai.llm.schemas import LLMToolCall

logger = logging.getLogger(__name__)

GITHUB_FALLBACK_TOOLS: frozenset[str] = frozenset({"read_file_range", "get_symbol"})


class ToolExecutor:
    """
    Executes model-requested tools with timeout, isolation, and sanitization boundaries.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        default_timeout_seconds: float = 5.0,
        max_result_bytes: int = MAX_TOOL_RESULT_BYTES,
        tool_timeouts: dict[str, float] | None = None,
    ) -> None:
        self._registry = registry
        self._default_timeout_seconds = default_timeout_seconds
        self._max_result_bytes = max_result_bytes
        if tool_timeouts is not None:
            self._tool_timeouts: dict[str, float] = dict(tool_timeouts)
        elif default_timeout_seconds < 1.0:
            self._tool_timeouts = {}
        else:
            github_timeout = float(
                getattr(get_settings(), "agent_github_tool_timeout_seconds", 12.0) or 12.0
            )
            self._tool_timeouts = {
                name: github_timeout for name in GITHUB_FALLBACK_TOOLS
            }

    def get_timeout_for_tool(
        self,
        tool_name: str,
        override_seconds: float | None = None,
    ) -> float:
        """Resolve the effective execution deadline for ``tool_name``."""
        if override_seconds is not None:
            return override_seconds
        return self._tool_timeouts.get(tool_name, self._default_timeout_seconds)

    async def execute(
        self,
        tool_call: LLMToolCall,
        context: AgentToolContext,
        timeout_seconds: float | None = None,
    ) -> AgentToolResult:
        """Execute a tool call with safety bounds."""
        tool_name = tool_call.name
        call_id = tool_call.id or "call_unknown"
        effective_timeout = self.get_timeout_for_tool(tool_name, timeout_seconds)
        start_time = time.monotonic()

        # Check tool availability
        if not self._registry.has_tool(tool_name):
            latency_ms = round((time.monotonic() - start_time) * 1000.0, 2)
            msg = f"Tool '{tool_name}' is not recognized or permitted."
            logger.warning("agent_tool_unknown", extra={"tool_name": tool_name, "call_id": call_id})
            return AgentToolResult(
                call_id=call_id,
                tool_name=tool_name,
                result={
                    "status": "unknown_tool",
                    "tool_name": tool_name,
                    "execution_time_ms": latency_ms,
                    "message": msg,
                },
                is_error=True,
                error_message=msg,
                execution_time_ms=latency_ms,
            )

        handler = self._registry.get_handler(tool_name)

        try:
            # Execute with per-tool deadline
            result: AgentToolResult = await asyncio.wait_for(
                handler(call_id, tool_call.arguments, context),
                timeout=effective_timeout,
            )
            result.execution_time_ms = round((time.monotonic() - start_time) * 1000.0, 2)
            logger.debug(
                "agent_tool_executed",
                extra={
                    "tool_name": tool_name,
                    "call_id": call_id,
                    "timeout_seconds": effective_timeout,
                    "execution_time_ms": result.execution_time_ms,
                    "is_error": result.is_error,
                    "status": (
                        result.result.get("status")
                        if isinstance(result.result, dict)
                        else ("error" if result.is_error else "ok")
                    ),
                },
            )

        except TimeoutError:
            latency_ms = round((time.monotonic() - start_time) * 1000.0, 2)
            msg = f"Tool execution exceeded {effective_timeout}s deadline."
            logger.warning(
                "agent_tool_timeout",
                extra={
                    "tool_name": tool_name,
                    "call_id": call_id,
                    "timeout": effective_timeout,
                    "timeout_seconds": effective_timeout,
                    "execution_time_ms": latency_ms,
                    "status": "timeout",
                },
            )
            return self._sanitize_result(
                AgentToolResult(
                    call_id=call_id,
                    tool_name=tool_name,
                    result={
                        "status": "timeout",
                        "tool_name": tool_name,
                        "timeout_seconds": effective_timeout,
                        "execution_time_ms": latency_ms,
                        "message": msg,
                    },
                    is_error=True,
                    error_message=msg,
                    execution_time_ms=latency_ms,
                )
            )

        except AgentToolValidationError as exc:
            latency_ms = round((time.monotonic() - start_time) * 1000.0, 2)
            safe_err = sanitize_and_redact(str(exc))
            logger.info(
                "agent_tool_validation_failed",
                extra={
                    "tool_name": tool_name,
                    "call_id": call_id,
                    "execution_time_ms": latency_ms,
                    "status": "validation_error",
                    "error": safe_err,
                },
            )
            return self._sanitize_result(
                AgentToolResult(
                    call_id=call_id,
                    tool_name=tool_name,
                    result={
                        "status": "validation_error",
                        "tool_name": tool_name,
                        "execution_time_ms": latency_ms,
                        "message": safe_err,
                    },
                    is_error=True,
                    error_message=safe_err,
                    execution_time_ms=latency_ms,
                )
            )

        except Exception as exc:  # noqa: BLE001
            latency_ms = round((time.monotonic() - start_time) * 1000.0, 2)
            safe_err = sanitize_and_redact(f"Tool error: {exc}")
            logger.error(
                "agent_tool_unexpected_failure",
                extra={
                    "tool_name": tool_name,
                    "call_id": call_id,
                    "timeout_seconds": effective_timeout,
                    "execution_time_ms": latency_ms,
                    "status": "retrieval_error",
                    "error": safe_err,
                },
            )
            return self._sanitize_result(
                AgentToolResult(
                    call_id=call_id,
                    tool_name=tool_name,
                    result={
                        "status": "retrieval_error",
                        "tool_name": tool_name,
                        "execution_time_ms": latency_ms,
                        "message": safe_err,
                    },
                    is_error=True,
                    error_message=safe_err,
                    execution_time_ms=latency_ms,
                )
            )

        # Sanitize result payload and evidence
        return self._sanitize_result(result)

    def _sanitize_result(self, result: AgentToolResult) -> AgentToolResult:
        """Redact secrets and clamp output size."""
        if result.error_message:
            result.error_message = sanitize_and_redact(result.error_message)
            err_trunc, _ = truncate_tool_output(result.error_message, self._max_result_bytes)
            result.error_message = err_trunc

        # 1. Redact secrets from result representation
        if isinstance(result.result, str):
            result.result = sanitize_and_redact(result.result)
            truncated_str, is_trunc = truncate_tool_output(result.result, self._max_result_bytes)
            result.result = truncated_str
            result.is_truncated = is_trunc
        elif isinstance(result.result, dict):
            try:
                dumped = json.dumps(result.result, default=str)
                redacted_json = sanitize_and_redact(dumped)
                truncated_json, is_trunc = truncate_tool_output(redacted_json, self._max_result_bytes)
                if is_trunc:
                    result.result = {"raw_output": truncated_json}
                    result.is_truncated = True
                else:
                    result.result = json.loads(truncated_json)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                logger.debug("tool_result_sanitization_parse_error", extra={"error": str(exc)})

        # 2. Redact and clamp evidence contents along whole source lines so spans stay accurate
        for ev in result.evidence:
            ev.content = sanitize_and_redact(ev.content)
            ev.redaction_applied = True
            encoded = ev.content.encode("utf-8")
            if len(encoded) > self._max_result_bytes:
                marker = f"\n\n[... Truncated: output exceeded {self._max_result_bytes} bytes limit ...]"
                body_budget = max(1, self._max_result_bytes - len(marker.encode("utf-8")))
                lines = ev.content.splitlines()
                kept_lines: list[str] = []
                used_bytes = 0
                for line in lines:
                    line_cost = len((line + "\n").encode("utf-8"))
                    if used_bytes + line_cost > body_budget:
                        break
                    kept_lines.append(line)
                    used_bytes += line_cost
                if kept_lines:
                    ev.content = "\n".join(kept_lines) + marker
                    ev.end_line = max(ev.start_line, ev.start_line + len(kept_lines) - 1)
                else:
                    safe_text = encoded[:body_budget].decode("utf-8", errors="ignore")
                    ev.content = safe_text + marker
                    ev.end_line = ev.start_line
                ev.is_truncated = True
            else:
                ev.is_truncated = False

        return result
