"""Regression TDD tests for Step 6 MCP elicitation SSE, ToolRouter user_id propagation, and approval redaction."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def test_mcp_elicitation_accept_decline_and_rich_sse_events():
    """BUG-03: MCPElicitationService emits task_id/payload/message on form+url+resolve SSE and accepts accept/decline."""
    from app.models.task import TaskApproval
    from app.services.mcp_elicitation_service import MCPElicitationService

    svc = MCPElicitationService()
    task_id = uuid.uuid4()
    user_id = uuid.uuid4()
    fake_task = SimpleNamespace(id=task_id, approved_plan_id=None, approved_plan_version=1, user_id=user_id)

    added_records: list[TaskApproval] = []
    session = MagicMock()

    def _add(obj):
        if not getattr(obj, "id", None):
            obj.id = uuid.uuid4()
        added_records.append(obj)

    session.add.side_effect = _add

    published: list[dict] = []

    def _capture_publish(**kwargs):
        published.append(kwargs)
        return MagicMock()

    with (
        patch("app.services.sse_redis_streams.publish_mcp_notification", new=_capture_publish),
        patch("app.services.sse_redis_streams.emit_sse_event_nonblocking"),
    ):
        form_rec = svc.request_form_elicitation(
            session=session,
            task=fake_task,  # type: ignore[arg-type]
            session_id="sess-1",
            prompt="Select cluster",
            schema={"type": "object", "properties": {"cluster": {"type": "string"}}, "required": ["cluster"]},
            user_id=user_id,
        )
        assert len(published) == 1
        form_params = published[0]["params"]
        assert form_params["task_id"] == str(task_id)
        assert form_params["elicitation_type"] == "form"
        assert form_params["elicitation_payload"]["schema"]["properties"]["cluster"]["type"] == "string"
        assert form_params["message"] == "Select cluster"

        url_rec = svc.request_url_elicitation(
            session=session,
            task=fake_task,  # type: ignore[arg-type]
            session_id="sess-1",
            url="https://example.com/oauth/consent",
            purpose="Authorize connector",
            user_id=user_id,
        )
        assert len(published) == 2
        url_params = published[1]["params"]
        assert url_params["task_id"] == str(task_id)
        assert url_params["elicitation_type"] == "url"
        assert url_params["elicitation_payload"]["url"] == "https://example.com/oauth/consent"
        assert "Authorize connector" in url_params["message"]

        # Test 'accept' action
        form_rec.status = "pending"
        form_rec.expires_at = datetime.now(UTC) + timedelta(minutes=5)
        session.execute.return_value.scalars.return_value.first.return_value = form_rec
        res_acc = svc.submit_response(
            session=session,
            task_id=task_id,
            elicitation_id=form_rec.id,
            session_id="sess-1",
            action="accept",
            data={"cluster": "prod"},
            user_id=user_id,
        )
        assert res_acc.status == "consumed"
        assert res_acc.decision == "APPROVED"
        assert published[2]["kind"] == "elicitation_resolved"
        assert published[2]["params"]["task_id"] == str(task_id)

        # Test 'decline' action
        url_rec.status = "pending"
        url_rec.expires_at = datetime.now(UTC) + timedelta(minutes=5)
        session.execute.return_value.scalars.return_value.first.return_value = url_rec
        res_dec = svc.submit_response(
            session=session,
            task_id=task_id,
            elicitation_id=url_rec.id,
            session_id="sess-1",
            action="decline",
            user_id=user_id,
        )
        assert res_dec.status == "rejected"
        assert res_dec.decision == "REJECTED"
        assert published[3]["kind"] == "elicitation_resolved"


def test_tool_router_receives_user_id_from_orchestrator_and_execution_loop(tmp_path):
    """BUG-10: invoke_task_tool and AgentExecutionLoop forward user_id inside agent_state to ToolRouter.route."""
    from agent.tools.models import ToolResult
    from ai.services.agent_execution_loop import AgentExecutionLoop
    from app.models.task import TaskStatus
    from app.services.task_execution_orchestrator import TaskExecutionOrchestrator
    from sandbox.workspace_manager import WorkspaceManager

    captured_states: list[dict] = []

    class _CapturingRouter:
        registry = None

        def get_tools(self):
            return [SimpleNamespace(name="read_file")]

        def route(self, req, agent_state=None):
            captured_states.append(dict(agent_state or {}))
            return ToolResult(success=True, output="ok")

    wm = WorkspaceManager(base_workspaces_dir=tmp_path)
    router = _CapturingRouter()
    orch = TaskExecutionOrchestrator(workspace_manager=wm, tool_router=router)  # type: ignore[arg-type]

    task_id = uuid.uuid4()
    repo_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    fake_task = SimpleNamespace(
        id=task_id,
        repository_id=repo_id,
        user_id=actor_id,
        status=TaskStatus.EXECUTING.value,
        constraints=[],
        base_revision="a" * 40,
    )
    fake_repo = MagicMock()
    wm_meta = SimpleNamespace(status="IN_USE", workspace_path=str(tmp_path), base_revision="a" * 40, branch_name="b")

    with (
        patch.object(orch, "ensure_workspace_loaded", return_value=wm_meta),
        patch("app.services.tool_approval_gate.tool_approval_gate_service.verify_and_consume_tool"),
    ):
        orch.invoke_workspace_tool(
            task=fake_task,  # type: ignore[arg-type]
            task_repo=fake_repo,
            tool_name="read_file",
            arguments={"file_path": "a.py"},
            actor_id=actor_id,
        )

    assert len(captured_states) == 1
    assert captured_states[0].get("user_id") == str(actor_id)

    # Also test AgentExecutionLoop._route_tool directly forwards user_id
    loop = AgentExecutionLoop(workspace_manager=wm, tool_router=router)  # type: ignore[arg-type]
    loop._route_tool(
        task_id=str(task_id),
        tool_name="read_file",
        arguments={"file_path": "a.py"},
        user_id=str(actor_id),
    )
    assert len(captured_states) == 2
    assert captured_states[1].get("user_id") == str(actor_id)


def test_emit_tool_approval_sse_uses_sanitized_arguments_never_raw_secrets():
    """BUG-12: _emit_tool_approval_sse publishes sanitized_arguments (and redacts fallback arguments)."""
    from app.api.v1.tasks import _emit_tool_approval_sse

    secret = "ghp_" + "AbCdEf1234567890GhIjKlMnOpQrStUvWxYz"
    fake_task = SimpleNamespace(id=uuid.uuid4())
    captured: list[dict] = []

    def _capture_publish(**kwargs):
        captured.append(kwargs)
        return MagicMock()

    with (
        patch("app.services.sse_redis_streams.publish_tool_approval_event", new=_capture_publish),
        patch("app.services.sse_redis_streams.emit_sse_event_nonblocking"),
    ):
        # Case 1: sanitized_arguments present -> must be preferred over raw arguments
        approval_1 = SimpleNamespace(
            id=uuid.uuid4(),
            tool_name="run_cmd",
            risk_level="high",
            arguments={"token": secret},
            sanitized_arguments={"token": "[REDACTED]"},
        )
        _emit_tool_approval_sse(
            user_id="user-1",
            task=fake_task,  # type: ignore[arg-type]
            approval=approval_1,  # type: ignore[arg-type]
            decision="PENDING",
            resolved=False,
        )
        assert captured[0]["arguments_preview"] == {"token": "[REDACTED]"}

        # Case 2: sanitized_arguments None -> fallback arguments must be redacted
        approval_2 = SimpleNamespace(
            id=uuid.uuid4(),
            tool_name="run_cmd",
            risk_level="high",
            arguments={"token": secret},
            sanitized_arguments=None,
        )
        _emit_tool_approval_sse(
            user_id="user-1",
            task=fake_task,  # type: ignore[arg-type]
            approval=approval_2,  # type: ignore[arg-type]
            decision="PENDING",
            resolved=False,
        )
        assert secret not in str(captured[1]["arguments_preview"])
