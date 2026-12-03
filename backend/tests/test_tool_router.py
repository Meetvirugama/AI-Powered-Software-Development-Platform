
"""Tests for policy-enforced agent tool routing."""

from enum import Enum

import pytest

from backend.agent.tools.router import (
    ToolDefinition,
    ToolRequest,
    ToolRouter,
)


class Decision(Enum):
    ALLOW = "ALLOW"
    ASK = "ASK"
    DENY = "DENY"


class MockPolicyEngine:
    def __init__(self, decision=Decision.ALLOW, should_raise=False):
        self.decision = decision
        self.should_raise = should_raise
        self.calls = []

    def check(self, tool, agent_state, context):
        self.calls.append((tool, agent_state, context))
        if self.should_raise:
            raise RuntimeError("Policy service unavailable")
        return self.decision


def make_router(
    decision=Decision.ALLOW,
    should_raise=False,
    command_allowlist=None,
):
    policy = MockPolicyEngine(decision, should_raise)
    context_factory = lambda state, request: {
        "task_id": "test-task",
        "tool": request.tool_name,
    }

    router = ToolRouter(
        policy_engine=policy,
        policy_context_factory=context_factory,
        command_allowlist=command_allowlist,
    )

    executed = []

    def handler(**kwargs):
        executed.append(kwargs)
        return {"message": "success", "arguments": kwargs}

    router.register(
        ToolDefinition(
            name="read_file",
            description="Read a file",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        handler,
    )

    return router, policy, executed


def test_unknown_tool_is_rejected():
    router, _, executed = make_router()

    result = router.route(
        ToolRequest("unknown_tool", {}),
        agent_state={},
    )

    assert result.success is False
    assert "Unknown tool" in result.error
    assert executed == []


def test_missing_required_argument_is_rejected():
    router, _, executed = make_router()

    result = router.route(
        ToolRequest("read_file", {}),
        agent_state={},
    )

    assert result.success is False
    assert "Missing required argument" in result.error
    assert executed == []


def test_wrong_argument_type_is_rejected():
    router, _, executed = make_router()

    result = router.route(
        ToolRequest("read_file", {"path": 123}),
        agent_state={},
    )

    assert result.success is False
    assert "invalid type" in result.error or "must be of type" in result.error
    assert executed == []


def test_unexpected_argument_is_rejected():
    router, _, executed = make_router()

    result = router.route(
        ToolRequest(
            "read_file",
            {"path": "README.md", "extra": True},
        ),
        agent_state={},
    )

    assert result.success is False
    assert "Unexpected argument" in result.error
    assert executed == []


def test_missing_policy_engine_fails_closed():
    router = ToolRouter()
    executed = []

    router.register(
        ToolDefinition("read_file", "Read a file", {"type": "object"}),
        lambda **kwargs: executed.append(kwargs),
    )

    result = router.route(
        ToolRequest("read_file", {}),
        agent_state={},
    )

    assert result.success is False
    assert "Policy engine unavailable" in result.error
    assert executed == []


def test_missing_policy_context_factory_fails_closed():
    policy = MockPolicyEngine()
    router = ToolRouter(policy_engine=policy)
    executed = []

    router.register(
        ToolDefinition("read_file", "Read a file", {"type": "object"}),
        lambda **kwargs: executed.append(kwargs),
    )

    result = router.route(
        ToolRequest("read_file", {}),
        agent_state={},
    )

    assert result.success is False
    assert "Policy context unavailable" in result.error
    assert executed == []
    assert policy.calls == []


def test_policy_allow_executes_handler():
    router, policy, executed = make_router()

    result = router.route(
        ToolRequest("read_file", {"path": "README.md"}),
        agent_state={"user": "test"},
    )

    assert result.success is True
    assert result.output["message"] == "success"
    assert len(executed) == 1
    assert len(policy.calls) == 1
    assert policy.calls[0][0] == "read_file"


@pytest.mark.parametrize("decision", [Decision.ASK, Decision.DENY])
def test_ask_and_deny_never_execute_handler(decision):
    router, policy, executed = make_router(decision=decision)

    result = router.route(
        ToolRequest("read_file", {"path": "README.md"}),
        agent_state={},
    )

    assert result.success is False
    assert "Policy denied" in result.error
    assert executed == []
    assert len(policy.calls) == 1


def test_policy_exception_fails_closed():
    router, policy, executed = make_router(should_raise=True)

    result = router.route(
        ToolRequest("read_file", {"path": "README.md"}),
        agent_state={},
    )

    assert result.success is False
    assert "Policy evaluation failed" in result.error
    assert executed == []
    assert len(policy.calls) == 1


def test_invalid_arguments_are_rejected_before_policy_check():
    router, policy, executed = make_router()

    result = router.route(
        ToolRequest("read_file", {}),
        agent_state={},
    )

    assert result.success is False
    assert policy.calls == []
    assert executed == []


def test_unapproved_command_is_rejected():
    router, policy, executed = make_router(
        command_allowlist={
            "read_file": [["pytest", "-q"]],
        }
    )

    result = router.route(
        ToolRequest(
            "read_file",
            {"path": "README.md", "argv": ["python", "malicious.py"]},
        ),
        agent_state={},
    )

    assert result.success is False
    assert "Unexpected argument" in result.error
    assert executed == []
    assert policy.calls == []


def test_shell_command_string_is_rejected():
    router, _, executed = make_router()

    result = router.route(
        ToolRequest(
            "read_file",
            {"path": "README.md", "command": "rm -rf /"},
        ),
        agent_state={},
    )

    assert result.success is False
    assert "Unexpected argument" in result.error
    assert executed == []


def test_approved_argv_passes_command_allowlist():
    policy = MockPolicyEngine()
    executed = []

    router = ToolRouter(
        policy_engine=policy,
        policy_context_factory=lambda state, request: {"task": "test"},
        command_allowlist={
            "run_test": [["pytest", "-q"]],
        },
    )

    router.register(
        ToolDefinition(
            "run_test",
            "Run approved tests",
            {
                "type": "object",
                "properties": {
                    "argv": {
                        "type": "array",
                        "items": {"type": "string"},
                    }
                },
                "required": ["argv"],
                "additionalProperties": False,
            },
        ),
        lambda **kwargs: executed.append(kwargs) or "passed",
    )

    result = router.route(
        ToolRequest("run_test", {"argv": ["pytest", "-q"]}),
        agent_state={},
    )

    assert result.success is True
    assert executed == [{"argv": ["pytest", "-q"]}]


def test_unapproved_argv_never_executes():
    policy = MockPolicyEngine()
    executed = []

    router = ToolRouter(
        policy_engine=policy,
        policy_context_factory=lambda state, request: {"task": "test"},
        command_allowlist={
            "run_test": [["pytest", "-q"]],
        },
    )

    router.register(
        ToolDefinition(
            "run_test",
            "Run approved tests",
            {
                "type": "object",
                "properties": {
                    "argv": {
                        "type": "array",
                        "items": {"type": "string"},
                    }
                },
                "required": ["argv"],
                "additionalProperties": False,
            },
        ),
        lambda **kwargs: executed.append(kwargs),
    )

    result = router.route(
        ToolRequest("run_test", {"argv": ["pytest", "malicious.py"]}),
        agent_state={},
    )

    assert result.success is False
    assert "not in the approved command allowlist" in result.error
    assert executed == []
    assert policy.calls == []


def test_tool_output_is_truncated():
    router, _, _ = make_router()
    router._max_output_chars = 30

    result = router.route(
        ToolRequest("read_file", {"path": "README.md"}),
        agent_state={},
    )

    assert result.success is True
    assert len(str(result.output)) <= 80
    assert "OUTPUT TRUNCATED" in str(result.output)


def test_tool_output_secrets_are_redacted():
    router, _, _ = make_router()

    router._handlers["read_file"] = lambda **kwargs: {
        "api_key": "supersecret123",
        "message": "safe",
    }

    result = router.route(
        ToolRequest("read_file", {"path": "README.md"}),
        agent_state={},
    )

    assert result.success is True
    assert "supersecret123" not in str(result.output)
    assert "[REDACTED]" in str(result.output)


def test_policy_none_decision_fails_closed():
    router, _, executed = make_router()

    router._policy_engine.decision = None

    result = router.route(
        ToolRequest("read_file", {"path": "README.md"}),
        agent_state={},
    )

    assert result.success is False
    assert "no decision" in result.error
    assert executed == []


@pytest.mark.parametrize(
    "token",
    ["pytest;whoami", "echo $(whoami)", "a|b", "out>file", "line\nbreak"],
)
def test_argv_rejects_shell_metacharacters(token):
    assert ToolRouter.validate_argv_tokens([token]) is not None


@pytest.mark.parametrize("token", ["../secret.txt", "folder/../secret.txt", r"folder\\..\\secret.txt"])
def test_argv_rejects_path_traversal(token):
    error = ToolRouter.validate_argv_tokens([token])
    assert error is not None
    assert "Path traversal" in error


@pytest.mark.parametrize("flag", ["-c", "--command", "--exec", "--upload-pack", "--override-ini"])
def test_argv_rejects_dangerous_flags(flag):
    error = ToolRouter.validate_argv_tokens(["pytest", flag])
    assert error is not None
    assert "Forbidden command flag" in error


def test_command_allowlist_accepts_explicit_safe_prefix_template():
    router = ToolRouter(command_allowlist={"run_tests": [["pytest", "-q", "*"]]})
    assert router._validate_command("run_tests", {"argv": ["pytest", "-q", "backend/tests"]}) is None


def test_command_allowlist_rejects_different_prefix():
    router = ToolRouter(command_allowlist={"run_tests": [["pytest", "-q", "*"]]})
    error = router._validate_command("run_tests", {"argv": ["python", "malicious.py"]})
    assert error is not None
    assert "allowlist" in error


def test_orchestrator_wires_taint_policy_engine_and_removes_policy_bypass():
    """P0.3: TaskExecutionOrchestrator must wire TaintPolicyEngine and bridged tools must not bypass _authorize."""
    from ai.security.taint_policy import TaintPolicyEngine
    from app.services.task_execution_orchestrator import TaskExecutionOrchestrator
    from sandbox.tool_policy_bridge import WorkspaceToolPolicyBridge

    orchestrator = TaskExecutionOrchestrator()
    assert isinstance(orchestrator.tool_router._policy_engine, TaintPolicyEngine)
    assert getattr(WorkspaceToolPolicyBridge.execute_tool, "_is_policy_guarded", False) is False


def test_agent_execution_loop_routes_workspace_operations_through_tool_router(tmp_path):
    """P0.3: AgentExecutionLoop must dispatch read/write/patch/delete ops through ToolRouter.route."""
    from uuid import uuid4
    from ai.security.taint_policy import TaintPolicyEngine
    from ai.services.agent_execution_loop import AgentExecutionLoop
    from app.schemas.plan import PlanStep, StructuredPlan
    from app.schemas.workspace import WorkspaceCreateRequest, WorkspaceStatus
    from app.services.task_execution_orchestrator import DEFAULT_COMMAND_ALLOWLIST
    from sandbox.tool_policy_bridge import register_workspace_tools
    from sandbox.workspace_manager import WorkspaceManager

    ws_manager = WorkspaceManager(base_workspaces_dir=tmp_path / "ws")
    task_id = "task-router-wiring"
    ws_manager.create_workspace(
        WorkspaceCreateRequest(
            task_id=task_id,
            repository_id=str(uuid4()),
            base_revision="abcdef1234567890abcdef1234567890abcdef12",
            isolation_type="directory_copy",
        )
    )
    ws_manager.transition_state(task_id, WorkspaceStatus.IN_USE)

    from ai.security.provenance import TrustLevel

    policy = TaintPolicyEngine()
    trusted_prov = policy.tracker.register_source(
        source_type="human_approved_plan",
        trust_level=TrustLevel.USER_APPROVED,
        tainted=False,
        metadata={"task_id": task_id},
    )
    router = ToolRouter(command_allowlist=DEFAULT_COMMAND_ALLOWLIST, policy_engine=policy)
    register_workspace_tools(router, ws_manager)

    routed_tools: list[str] = []
    orig_route = router.route

    def spy_route(req, agent_state=None, policy_engine=None):
        routed_tools.append(req.tool_name)
        return orig_route(req, agent_state=agent_state, policy_engine=policy_engine)

    router.route = spy_route  # type: ignore[method-assign]

    loop = AgentExecutionLoop(workspace_manager=ws_manager, tool_router=router, policy_engine=policy)
    plan = StructuredPlan(
        task_id=task_id,
        plan_version=1,
        base_revision="abcdef1234567890abcdef1234567890abcdef12",
        summary="Create, patch, inspect, and delete via ToolRouter.",
        steps=[
            PlanStep(step_id="s1", description="Write module", action_type="write", expected_files=["src/mod.py"]),
            PlanStep(step_id="s2", description="Patch module", action_type="patch", expected_files=["src/mod.py"], depends_on=["s1"]),
            PlanStep(step_id="s3", description="Inspect module", action_type="read", expected_files=["src/mod.py"], depends_on=["s2"]),
            PlanStep(
                step_id="s4",
                description="Delete module",
                action_type="delete",
                expected_files=["src/mod.py"],
                depends_on=["s3"],
                provenance_ids=[trusted_prov.provenance_id],
            ),
        ],
    )
    res = loop.execute_plan(
        task_id,
        plan,
        step_payloads={
            "s1": {"content": "def f():\n    return 1\n"},
            "s2": {"target_content": "return 1", "replacement_content": "return 2"},
            "s3": {},
            "s4": {},
        },
    )
    assert res.status.value == "COMPLETED", f"error={res.error_message!r}, routed={routed_tools!r}"
    assert routed_tools == ["write_file", "patch_file", "read_file", "delete_file"]


def test_tool_router_runs_taint_policy_on_bridged_protected_file_write(tmp_path):
    """P0.3: Bridged tools must still go through ToolRouter._authorize() (POLICY_ERROR on .env)."""
    from uuid import uuid4
    from ai.security.taint_policy import TaintPolicyEngine
    from app.schemas.workspace import WorkspaceCreateRequest, WorkspaceStatus
    from app.services.task_execution_orchestrator import DEFAULT_COMMAND_ALLOWLIST
    from sandbox.tool_policy_bridge import register_workspace_tools
    from sandbox.workspace_manager import WorkspaceManager

    ws_manager = WorkspaceManager(base_workspaces_dir=tmp_path / "ws")
    task_id = "task-policy-check"
    ws_manager.create_workspace(
        WorkspaceCreateRequest(
            task_id=task_id,
            repository_id=str(uuid4()),
            base_revision="abcdef1234567890abcdef1234567890abcdef12",
            isolation_type="directory_copy",
        )
    )
    ws_manager.transition_state(task_id, WorkspaceStatus.IN_USE)

    router = ToolRouter(command_allowlist=DEFAULT_COMMAND_ALLOWLIST, policy_engine=TaintPolicyEngine())
    register_workspace_tools(router, ws_manager)

    res = router.route(
        ToolRequest("write_file", {"task_id": task_id, "file_path": ".env", "content": "SECRET=1"}),
        agent_state={"task_id": task_id},
    )
    assert res.success is False
    assert res.error_category == "POLICY_ERROR"
    assert "Policy denied tool execution" in (res.error or "")
