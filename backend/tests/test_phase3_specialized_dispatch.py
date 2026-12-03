"""TDD test suite for Segment 3.2: Specialized Agent Role Injection & File-Scope Guardrails."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from agent.specialized.base import SpecializedAgentRole
from agent.specialized.database_agent import create_database_agent_spec
from agent.specialized.dispatcher import AgentDispatcher
from agent.specialized.frontend_agent import create_frontend_agent_spec
from ai.services.agent_execution_loop import AgentExecutionLoop, StepExecutionStatus
from ai.services.edit_synthesizer import EditSynthesizer
from app.schemas.plan import PlanStep
from app.schemas.workspace import WorkspaceCreateRequest
from sandbox.workspace_manager import WorkspaceManager


class TestSpecializedFileScopeGuardrails:
    def test_can_touch_file_blocks_star_key_and_pem_even_inside_allowed_dir(self) -> None:
        fe = create_frontend_agent_spec()
        assert fe.can_touch_file("frontend/src/components/Button.tsx") is True
        # Must block *.key, *.pem, and .env* even when inside frontend/src/
        assert fe.can_touch_file("frontend/src/certs/server.key") is False
        assert fe.can_touch_file("frontend/src/certs/ca.pem") is False
        assert fe.can_touch_file("frontend/src/.env.local") is False

        db = create_database_agent_spec()
        assert db.can_touch_file("backend/migrations/versions/001.py") is True
        assert db.can_touch_file("backend/app/models/tls.key") is False

    def test_dispatcher_handles_cross_domain_files_with_coordinator(self) -> None:
        dispatcher = AgentDispatcher()
        spec = dispatcher.dispatch_for_files(
            ["backend/app/api/v1/tasks.py", "frontend/src/components/TaskCard.tsx"]
        )
        assert spec.role == SpecializedAgentRole.COORDINATOR
        assert spec.can_touch_file("backend/app/api/v1/tasks.py") is True
        assert spec.can_touch_file("frontend/src/components/TaskCard.tsx") is True
        assert spec.can_touch_file("frontend/src/certs/tls.key") is False


class TestAgentExecutionLoopSpecializedDispatch:
    def test_execution_loop_records_agent_role_per_step(self, tmp_path: Path) -> None:
        wm = WorkspaceManager(base_workspaces_dir=tmp_path / "ws")
        task_id = "task-role-1"
        wm.create_workspace(
            WorkspaceCreateRequest(task_id=task_id, repository_id=str(uuid4()), base_revision="a" * 40)
        )

        loop = AgentExecutionLoop(workspace_manager=wm)
        steps = [
            PlanStep(
                step_id="step-be",
                title="Create backend module",
                description="Add backend endpoint",
                action_type="write",
                expected_files=["backend/app/services/helper.py"],
            ),
            PlanStep(
                step_id="step-fe",
                title="Create frontend view",
                description="Add React view",
                action_type="write",
                expected_files=["frontend/src/components/Helper.tsx"],
                dependencies=["step-be"],
            ),
            PlanStep(
                step_id="step-test",
                title="Create test",
                description="Add pytest",
                action_type="write",
                expected_files=["backend/tests/test_helper.py"],
                dependencies=["step-fe"],
            ),
        ]
        res = loop.execute_plan(
            task_id=task_id,
            plan=steps,
            step_payloads={
                "step-be": {"content": "def ok():\n    return True\n"},
                "step-fe": {"content": "export const Helper = () => <div/>;\n"},
                "step-test": {"content": "def test_ok():\n    assert True\n"},
            },
        )
        assert res.status == StepExecutionStatus.COMPLETED
        by_id = {s.step_id: s for s in res.steps_executed}
        assert by_id["step-be"].agent_role == SpecializedAgentRole.BACKEND.value
        assert by_id["step-fe"].agent_role == SpecializedAgentRole.FRONTEND.value
        assert by_id["step-test"].agent_role == SpecializedAgentRole.TESTING.value

    def test_execution_loop_blocks_forbidden_key_file(self, tmp_path: Path) -> None:
        wm = WorkspaceManager(base_workspaces_dir=tmp_path / "ws")
        task_id = "task-role-block"
        wm.create_workspace(
            WorkspaceCreateRequest(task_id=task_id, repository_id=str(uuid4()), base_revision="b" * 40)
        )
        loop = AgentExecutionLoop(workspace_manager=wm)
        step = PlanStep(
            step_id="step-key",
            title="Write key",
            description="Write private key",
            action_type="write",
            expected_files=["frontend/src/certs/private.key"],
        )
        res = loop.execute_plan(
            task_id=task_id,
            plan=[step],
            step_payloads={"step-key": {"content": "secret"}},
        )
        assert res.status == StepExecutionStatus.FAILED
        assert "forbidden" in (res.error_message or "").lower()
        assert wm.read_file(task_id, "frontend/src/certs/private.key").success is False

    def test_execution_loop_passes_role_guidance_to_edit_synthesizer(self, tmp_path: Path) -> None:
        wm = WorkspaceManager(base_workspaces_dir=tmp_path / "ws")
        task_id = "task-role-synth"
        wm.create_workspace(
            WorkspaceCreateRequest(task_id=task_id, repository_id=str(uuid4()), base_revision="c" * 40)
        )
        wm.write_file(
            task_id,
            "frontend/src/App.tsx",
            "export const App = () => <div>Old</div>;\n",
            create_parents=True,
        )

        captured_requests: list = []

        async def fake_generate(req):
            captured_requests.append(req)
            return SimpleNamespace(
                content=(
                    '{"explanation": "Update component", "edits": '
                    '[{"file": "frontend/src/App.tsx", "search": "<div>Old</div>", "replace": "<div>New</div>"}]}'
                )
            )

        gw = MagicMock()
        gw.generate = AsyncMock(side_effect=fake_generate)
        synth = EditSynthesizer(llm_gateway=gw)
        loop = AgentExecutionLoop(workspace_manager=wm, edit_synthesizer=synth)

        step = PlanStep(
            step_id="step-ui",
            title="Update App title",
            description="Replace Old with New",
            action_type="edit",
            expected_files=["frontend/src/App.tsx"],
        )
        res = loop.execute_plan(task_id=task_id, plan=[step])
        assert res.status == StepExecutionStatus.COMPLETED
        assert len(captured_requests) == 1
        sys_msg = captured_requests[0].messages[0].content
        assert "FrontendAgent" in sys_msg or "Senior Frontend Engineering Agent" in sys_msg
