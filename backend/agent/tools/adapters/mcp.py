"""Model Context Protocol (MCP) Tool Execution Adapter Boundary.

Part of F21 — Tool router and tool policy bridge (Issue #201) & Issue 3 MCP Server Contract.
Connects MCP tool definitions to the PlatformMCPServer JSON-RPC 2.0 dispatcher
for local/platform MCP servers while enforcing strict boundary controls on remote servers.
"""

from __future__ import annotations

import logging
import pathlib
from typing import Any

import httpx

from agent.tools.adapters.base import BaseToolAdapter
from agent.tools.models import ToolDefinition
from app.core.config import get_settings
from app.core.secret_redaction import redact_obj

logger = logging.getLogger(__name__)


class MCPToolAdapter(BaseToolAdapter):
    """Adapter for Model Context Protocol (MCP) tool execution."""

    def __init__(
        self,
        server_id: str,
        server_url: str | None = None,
        auth_token: str | None = None,
        *,
        workspace_root: pathlib.Path | str | None = None,
        dispatcher: Any | None = None,
        http_client: Any | None = None,
    ) -> None:
        self.server_id = server_id
        self.server_url = server_url
        self._auth_token = auth_token
        self._workspace_root = workspace_root
        self._dispatcher = dispatcher
        self._http_client = http_client

    def _get_dispatcher(self) -> Any | None:
        if self._dispatcher is not None:
            return self._dispatcher
        if self.server_id in ("mcp-platform-core", "se-project-mcp", "platform") and not self.server_url:
            from app.mcp.server import get_platform_mcp_server
            srv = get_platform_mcp_server(self._workspace_root)
            if not srv.initialized:
                srv.handle_jsonrpc({"jsonrpc": "2.0", "id": 0, "method": "initialize"})
            return srv
        return None

    def _prepare_remote_request(
        self,
        tool: ToolDefinition,
        arguments: dict[str, Any],
    ) -> tuple[str, dict[str, Any], dict[str, str], float]:
        from app.services.mcp_elicitation_service import validate_mcp_url

        settings = get_settings()
        if not getattr(settings, "mcp_remote_enabled", False):
            raise PermissionError(
                f"Remote MCP execution is disabled for server '{self.server_id}'. "
                "Set MCP_REMOTE_ENABLED=true to permit outbound remote MCP calls."
            )
        safe_url = validate_mcp_url(self.server_url or "")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._auth_token:
            headers["Authorization"] = f"Bearer {self._auth_token}"
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool.name, "arguments": arguments},
        }
        timeout = float(getattr(settings, "mcp_remote_timeout_seconds", 15.0) or 15.0)
        return safe_url, payload, headers, timeout

    @staticmethod
    def _unwrap_jsonrpc_response(resp: Any) -> Any:
        if isinstance(resp, dict) and "error" in resp:
            raise RuntimeError(resp["error"].get("message", "MCP JSON-RPC error"))
        if isinstance(resp, dict) and "result" in resp:
            return redact_obj(resp["result"])
        return redact_obj(resp)

    def execute(
        self,
        tool: ToolDefinition,
        arguments: dict[str, Any],
        context: Any,
    ) -> Any:
        """Execute tool against PlatformMCPServer or opt-in remote MCP server endpoint."""
        logger.info("mcp_tool_execution_boundary_invoked", extra={"tool": tool.name, "server": self.server_id})
        dispatcher = self._get_dispatcher()
        if dispatcher is not None:
            resp = dispatcher.handle_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool.name, "arguments": arguments},
                }
            )
            return self._unwrap_jsonrpc_response(resp)

        if self.server_url:
            safe_url, payload, headers, timeout = self._prepare_remote_request(tool, arguments)
            if self._http_client is not None:
                raw_resp = self._http_client.post(safe_url, json=payload, headers=headers, timeout=timeout)
                raw_resp.raise_for_status()
                return self._unwrap_jsonrpc_response(raw_resp.json())
            with httpx.Client(timeout=timeout, follow_redirects=False) as client:
                raw_resp = client.post(safe_url, json=payload, headers=headers)
                raw_resp.raise_for_status()
                return self._unwrap_jsonrpc_response(raw_resp.json())

        raise NotImplementedError(
            f"MCP server execution for '{tool.name}' on server '{self.server_id}' has no configured transport."
        )

    async def aexecute(
        self,
        tool: ToolDefinition,
        arguments: dict[str, Any],
        context: Any,
    ) -> Any:
        """Asynchronously execute tool against PlatformMCPServer or opt-in remote MCP endpoint."""
        logger.info("mcp_tool_execution_boundary_invoked", extra={"tool": tool.name, "server": self.server_id})
        dispatcher = self._get_dispatcher()
        if dispatcher is not None:
            resp = dispatcher.handle_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool.name, "arguments": arguments},
                }
            )
            return self._unwrap_jsonrpc_response(resp)

        if self.server_url:
            safe_url, payload, headers, timeout = self._prepare_remote_request(tool, arguments)
            if self._http_client is not None:
                raw_resp = await self._http_client.post(safe_url, json=payload, headers=headers, timeout=timeout)
                raw_resp.raise_for_status()
                return self._unwrap_jsonrpc_response(raw_resp.json())
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                raw_resp = await client.post(safe_url, json=payload, headers=headers)
                raw_resp.raise_for_status()
                return self._unwrap_jsonrpc_response(raw_resp.json())

        raise NotImplementedError(
            f"MCP server execution for '{tool.name}' on server '{self.server_id}' has no configured transport."
        )
