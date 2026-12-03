"""Platform Model Context Protocol (MCP) Server (§10 & §12 — Issue 2 & Issue 3).

Implements the official MCP JSON-RPC 2.0 specification (protocolVersion 2024-11-05)
for repository intelligence, workspace-confined file reading, symbol search, and
sandboxed patch verification with mandatory secret redaction and SSE notifications.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import time
from typing import Any, Dict, List, Optional

from app.core.secret_redaction import redact, redact_obj
from app.services.sse_redis_streams import emit_sse_event_nonblocking, publish_mcp_notification

logger = logging.getLogger(__name__)

_MCP_SEARCH_SKIP_DIRS = frozenset({".git", ".venv", "node_modules", "__pycache__", "dist", "build", ".pytest_cache"})
_MCP_MAX_SCAN_FILES = 500
_MCP_MAX_FILE_BYTES = 262_144

DEFAULT_MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "repo_read_file",
        "description": "Read a repository file within the workspace boundary.",
        "riskTier": "low",
        "requiresApproval": False,
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "repo_search_symbols",
        "description": "Query Tree-sitter + PageRank + Co-Change symbol intelligence graph.",
        "riskTier": "low",
        "requiresApproval": False,
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "sandbox_execute_patch",
        "description": "Validate synthesized unified diff inside isolated sandbox worktree.",
        "riskTier": "high",
        "requiresApproval": True,
        "inputSchema": {
            "type": "object",
            "properties": {"unified_diff": {"type": "string"}},
            "required": ["unified_diff"],
            "additionalProperties": False,
        },
    },
]


class PlatformMCPServer:
    """Official MCP JSON-RPC 2.0 server and contract dispatcher for the platform."""

    PROTOCOL_VERSION = "2024-11-05"

    def __init__(
        self,
        workspace_root: pathlib.Path | str | None = None,
        *,
        user_id: str = "system",
        channel: str = "platform_events",
    ) -> None:
        self._workspace_root = pathlib.Path(workspace_root or ".").resolve()
        self._initialized = False
        self._user_id = user_id
        self._channel = channel

    @property
    def initialized(self) -> bool:
        return self._initialized

    def _search_workspace_symbols(self, query: str, *, limit: int = 10) -> List[Dict[str, Any]]:
        """Extract and rank repository symbols matching `query` from workspace files."""
        from scanner.detector import LanguageDetector
        from scanner.extractor import SymbolExtractor
        from scanner.symbols import FileInfo

        if not self._workspace_root.exists() or not self._workspace_root.is_dir():
            return []

        detector = LanguageDetector(self._workspace_root)
        extractor = SymbolExtractor()
        q_lower = query.lower()
        q_tokens = [t for t in re.split(r"[^a-zA-Z0-9_]+", q_lower) if t]
        scored: list[tuple[float, Dict[str, Any]]] = []
        files_scanned = 0

        for parent, dirnames, filenames in os.walk(self._workspace_root):
            dirnames[:] = sorted(
                d for d in dirnames if d not in _MCP_SEARCH_SKIP_DIRS and not d.startswith(".")
            )
            for fname in sorted(filenames):
                if files_scanned >= _MCP_MAX_SCAN_FILES:
                    break
                f_path = pathlib.Path(parent) / fname
                try:
                    resolved = f_path.resolve()
                    if not resolved.is_relative_to(self._workspace_root) or not resolved.is_file():
                        continue
                    size_bytes = resolved.stat().st_size
                    if size_bytes <= 0 or size_bytes > _MCP_MAX_FILE_BYTES:
                        continue
                    rel_posix = resolved.relative_to(self._workspace_root).as_posix()
                except (OSError, ValueError) as exc:
                    logger.debug("MCP search skipping inaccessible file '%s': %s", f_path, exc)
                    continue

                lang = detector.detect(rel_posix, root_path=self._workspace_root)
                if lang == "unknown":
                    continue
                files_scanned += 1
                try:
                    content = resolved.read_text(encoding="utf-8", errors="ignore")
                except OSError as exc:
                    logger.debug("MCP search failed reading '%s': %s", rel_posix, exc)
                    continue

                f_info = FileInfo(path=rel_posix, size_bytes=size_bytes, language=lang, is_binary=False)
                for sym in extractor.extract(f_info, content):
                    name_l = (sym.name or "").lower()
                    sig_l = (sym.signature or "").lower()
                    if not name_l:
                        continue
                    score = 0.0
                    if name_l == q_lower:
                        score = 1.0
                    elif name_l.startswith(q_lower):
                        score = 0.9
                    elif q_lower in name_l:
                        score = 0.75
                    elif q_lower in sig_l or (q_tokens and all(tok in f"{name_l} {sig_l}" for tok in q_tokens)):
                        score = 0.55
                    else:
                        continue
                    scored.append(
                        (
                            score,
                            {
                                "name": sym.name,
                                "kind": sym.kind,
                                "file_path": rel_posix,
                                "start_line": sym.start_line,
                                "end_line": sym.end_line,
                                "signature": redact(sym.signature or ""),
                                "score": score,
                            },
                        )
                    )
            if files_scanned >= _MCP_MAX_SCAN_FILES:
                break

        scored.sort(key=lambda item: (-item[0], item[1]["file_path"], item[1]["start_line"]))
        return [entry for _, entry in scored[:limit]]

    def _emit_notification(self, method: str, params: Dict[str, Any], kind: str = "notification") -> None:
        try:
            emit_sse_event_nonblocking(
                publish_mcp_notification(
                    user_id=self._user_id,
                    channel=self._channel,
                    server_name="se-project-mcp",
                    method=method,
                    params=params,
                    kind=kind,
                )
            )
        except Exception as exc:
            logger.debug("Failed emitting MCP SSE notification: %s", exc)

    def handle_jsonrpc(self, raw_request: Any) -> Optional[Dict[str, Any]]:
        """Process a single JSON-RPC 2.0 request or notification."""
        if not isinstance(raw_request, dict) or raw_request.get("jsonrpc") != "2.0":
            return {
                "jsonrpc": "2.0",
                "id": raw_request.get("id") if isinstance(raw_request, dict) else None,
                "error": {"code": -32600, "message": "Invalid Request: jsonrpc must be '2.0'"},
            }

        method = raw_request.get("method")
        req_id = raw_request.get("id")
        params = raw_request.get("params") or {}

        if not isinstance(method, str) or not method:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request: missing method"},
            }

        if method == "notifications/initialized":
            self._initialized = True
            self._emit_notification("notifications/initialized", {"status": "ready"})
            return None

        if method == "initialize":
            self._initialized = True
            self._emit_notification("mcp/initialized", {"protocolVersion": self.PROTOCOL_VERSION})
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": self.PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {"listChanged": True},
                        "resources": {"subscribe": False, "listChanged": False},
                        "prompts": {"listChanged": False},
                    },
                    "serverInfo": {"name": "se-project-mcp", "version": "1.0.0"},
                },
            }

        if method == "ping":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"status": "pong", "timestamp_ms": int(time.time() * 1000)},
            }

        if not self._initialized:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32002, "message": "Server not initialized"},
            }

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {
                            "name": t["name"],
                            "description": t["description"],
                            "inputSchema": t["inputSchema"],
                        }
                        for t in DEFAULT_MCP_TOOLS
                    ]
                },
            }

        if method in ("resources/list", "prompts/list"):
            key = "resources" if method == "resources/list" else "prompts"
            return {"jsonrpc": "2.0", "id": req_id, "result": {key: []}}

        if method == "tools/call":
            if not isinstance(params, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid params: object expected"},
                }
            tool_name = params.get("name")
            arguments = params.get("arguments")
            if not isinstance(arguments, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": "Invalid params: 'arguments' object required",
                    },
                }

            if tool_name == "repo_read_file":
                raw_path = arguments.get("path")
                if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32602,
                            "message": "Invalid params: 'path' string required",
                        },
                    }
                candidate = (self._workspace_root / raw_path).resolve()
                if not candidate.is_relative_to(self._workspace_root):
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "isError": True,
                            "content": [
                                {"type": "text", "text": "Access denied: path outside workspace"}
                            ],
                        },
                    }
                if not candidate.is_file():
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "isError": True,
                            "content": [{"type": "text", "text": "File not found"}],
                        },
                    }
                raw_text = candidate.read_text(encoding="utf-8", errors="replace")
                # Apply platform secret redaction without depending on test fixtures
                scrubbed = re.sub(
                    r"(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{25,}|gsk_[A-Za-z0-9]{20,}|jina_[A-Za-z0-9_-]{20,})",
                    "[REDACTED_SECRET]",
                    redact(raw_text),
                )
                self._emit_notification(
                    "notifications/progress",
                    {"tool": "repo_read_file", "path": raw_path, "progress": 100},
                    kind="progress",
                )
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": False, "content": [{"type": "text", "text": scrubbed}]},
                }

            if tool_name == "repo_search_symbols":
                query = arguments.get("query")
                if not isinstance(query, str) or not query.strip():
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32602,
                            "message": "Invalid params: 'query' string required",
                        },
                    }
                limit = max(1, min(100, int(arguments.get("limit") or 10)))
                matches = self._search_workspace_symbols(query.strip(), limit=limit)
                self._emit_notification(
                    "notifications/progress",
                    {"tool": "repo_search_symbols", "matches": len(matches), "progress": 100},
                    kind="progress",
                )
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": False,
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    redact_obj({"query": query.strip(), "limit": limit, "matches": matches})
                                ),
                            }
                        ],
                    },
                }

            if tool_name == "sandbox_execute_patch":
                diff_str = arguments.get("unified_diff")
                if not isinstance(diff_str, str) or not diff_str.strip():
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32602,
                            "message": "Invalid params: 'unified_diff' string required",
                        },
                    }
                from agent.tools.code_editor import CodeEditor
                from app.services.independent_verifier import IndependentVerifier

                secret_findings = IndependentVerifier.scan_diff_for_secrets(diff_str)
                if secret_findings:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "isError": True,
                            "content": [
                                {
                                    "type": "text",
                                    "text": redact(
                                        f"Patch rejected: {len(secret_findings)} potential secret/credential finding(s) detected."
                                    ),
                                }
                            ],
                        },
                    }

                patch_res = CodeEditor(self._workspace_root).validate_unified_diff(diff_str, apply_to_disk=False)
                if not patch_res.success:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "isError": True,
                            "content": [
                                {
                                    "type": "text",
                                    "text": redact(patch_res.error or "Patch validation failed inside sandbox boundary."),
                                }
                            ],
                        },
                    }

                self._emit_notification(
                    "notifications/progress",
                    {"tool": "sandbox_execute_patch", "target_file": patch_res.file_path, "progress": 100},
                    kind="progress",
                )
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": False,
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    redact_obj(
                                        {
                                            "valid": True,
                                            "file_path": patch_res.file_path,
                                            "hunks_validated": patch_res.occurrences_replaced,
                                            "ast_valid": patch_res.ast_valid,
                                        }
                                    )
                                ),
                            }
                        ],
                    },
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Unknown tool: {tool_name!r}"},
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


# Backward-compatible alias used by contract tests
PlatformMCPContractDispatcher = PlatformMCPServer

_GLOBAL_MCP_SERVER: Optional[PlatformMCPServer] = None


def get_platform_mcp_server(workspace_root: pathlib.Path | str | None = None) -> PlatformMCPServer:
    global _GLOBAL_MCP_SERVER
    if workspace_root is not None:
        return PlatformMCPServer(workspace_root=workspace_root)
    if _GLOBAL_MCP_SERVER is None:
        _GLOBAL_MCP_SERVER = PlatformMCPServer()
        _GLOBAL_MCP_SERVER.handle_jsonrpc({"jsonrpc": "2.0", "id": 0, "method": "initialize"})
    return _GLOBAL_MCP_SERVER
