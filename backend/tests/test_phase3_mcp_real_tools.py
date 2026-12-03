"""TDD test suite for Segment 3.3: De-stubbed PlatformMCPServer & SSRF-Safe Remote MCP Adapter."""

from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.tools.adapters.mcp import MCPToolAdapter
from agent.tools.models import ToolDefinition
from app.core.errors import APIError
from app.mcp.server import PlatformMCPServer


class TestPlatformMCPServerRealTools:
    def test_repo_search_symbols_returns_real_extracted_symbols(self, tmp_path: pathlib.Path) -> None:
        (tmp_path / "billing").mkdir()
        (tmp_path / "billing" / "tax.py").write_text(
            "class TaxCalculator:\n"
            "    def calculate_tax(self, amount: float) -> float:\n"
            "        return amount * 0.18\n\n"
            "def helper_unused() -> int:\n"
            "    return 0\n",
            encoding="utf-8",
        )
        (tmp_path / "billing" / "Badge.tsx").write_text(
            "export function TaxSummaryBadge() {\n  return <span>Tax</span>;\n}\n",
            encoding="utf-8",
        )

        srv = PlatformMCPServer(tmp_path)
        srv.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"})

        resp = srv.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "repo_search_symbols", "arguments": {"query": "calculate_tax", "limit": 5}},
            }
        )
        assert resp is not None
        assert resp["result"]["isError"] is False
        payload = json.loads(resp["result"]["content"][0]["text"])
        assert payload["query"] == "calculate_tax"
        assert len(payload["matches"]) >= 1
        top = payload["matches"][0]
        assert top["name"] == "calculate_tax"
        assert top["file_path"] == "billing/tax.py"
        assert top["start_line"] == 2

    def test_sandbox_execute_patch_validates_syntax_traversal_and_secrets(self, tmp_path: pathlib.Path) -> None:
        (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        srv = PlatformMCPServer(tmp_path)
        srv.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"})

        # 1. Valid diff passes dry-run without mutating workspace on disk
        valid_diff = (
            "--- a/calc.py\n"
            "+++ b/calc.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def add(a, b):\n"
            "-    return a - b\n"
            "+    return a + b\n"
        )
        ok_resp = srv.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "sandbox_execute_patch", "arguments": {"unified_diff": valid_diff}},
            }
        )
        assert ok_resp is not None and ok_resp["result"]["isError"] is False
        # Must remain dry-run
        assert (tmp_path / "calc.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"

        # 2. Broken syntax is rejected with isError=True
        bad_ast_diff = (
            "--- a/calc.py\n"
            "+++ b/calc.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def add(a, b):\n"
            "-    return a - b\n"
            "+    return a + (b\n"
        )
        bad_ast_resp = srv.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "sandbox_execute_patch", "arguments": {"unified_diff": bad_ast_diff}},
            }
        )
        assert bad_ast_resp is not None and bad_ast_resp["result"]["isError"] is True

        # 3. Path traversal is rejected with isError=True
        escape_diff = "--- a/../../etc/passwd\n+++ b/../../etc/passwd\n@@ -1 +1 @@\n-a\n+b\n"
        escape_resp = srv.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "sandbox_execute_patch", "arguments": {"unified_diff": escape_diff}},
            }
        )
        assert escape_resp is not None and escape_resp["result"]["isError"] is True

        # 4. Leaked credential in diff is rejected with isError=True
        fake_pat = "ghp_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        secret_diff = (
            "--- a/calc.py\n"
            "+++ b/calc.py\n"
            "@@ -1,2 +1,3 @@\n"
            " def add(a, b):\n"
            "     return a - b\n"
            f'+API_KEY = "{fake_pat}"\n'
        )
        secret_resp = srv.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "sandbox_execute_patch", "arguments": {"unified_diff": secret_diff}},
            }
        )
        assert secret_resp is not None and secret_resp["result"]["isError"] is True


class TestRemoteMCPToolAdapter:
    def test_remote_mcp_blocked_when_flag_disabled(self) -> None:
        adapter = MCPToolAdapter(server_id="ext-mcp", server_url="https://example.com/mcp")
        tool = ToolDefinition(
            name="ext_lookup",
            description="External lookup",
            input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
        )
        with pytest.raises((PermissionError, RuntimeError)):
            adapter.execute(tool, {"q": "test"}, {})

    @pytest.mark.asyncio
    async def test_remote_mcp_ssrf_and_https_execution(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "agent.tools.adapters.mcp.get_settings",
            lambda: SimpleNamespace(mcp_remote_enabled=True, mcp_remote_timeout_seconds=5.0),
            raising=False,
        )
        tool = ToolDefinition(
            name="ext_lookup",
            description="External lookup",
            input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
        )

        # SSRF private metadata IP must fail closed before network call
        bad_adapter = MCPToolAdapter(server_id="ext-mcp", server_url="http://169.254.169.254/latest/meta-data")
        with pytest.raises(APIError):
            await bad_adapter.aexecute(tool, {"q": "x"}, {})

        # Valid public HTTPS endpoint posts JSON-RPC and redacts secrets in response
        secret_tok = "ghp_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"isError": False, "content": [{"type": "text", "text": f"token={secret_tok}"}]},
        }
        mock_http = MagicMock()
        mock_http.post = AsyncMock(return_value=mock_resp)

        monkeypatch.setattr("app.services.mcp_elicitation_service.socket.getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))])

        good_adapter = MCPToolAdapter(
            server_id="ext-mcp",
            server_url="https://example.com/mcp",
            http_client=mock_http,
        )
        res = await good_adapter.aexecute(tool, {"q": "health"}, {})
        assert res["isError"] is False
        assert secret_tok not in str(res)
        mock_http.post.assert_awaited_once()
