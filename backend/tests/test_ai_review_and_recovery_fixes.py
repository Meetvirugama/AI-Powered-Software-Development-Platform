"""Regression TDD tests for Step 5 AI recovery, review, verification, and edit synthesis fixes."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.mark.asyncio
async def test_publish_review_to_github_uses_real_github_service_when_app_state_missing(monkeypatch):
    """BUG-05: publish_review_to_github constructs GitHubService from app.integrations.github.service."""
    from app.api.v1.analysis import review as review_api
    from app.integrations.github.service import GitHubService
    from app.schemas.analysis import ReviewPublicationRequest

    fake_repo = SimpleNamespace(
        id=uuid.uuid4(),
        owner="acme",
        name="demo",
        user_id=uuid.uuid4(),
        installation_id=uuid.uuid4(),
        pr_review_enabled=True,
    )
    fake_request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(github_service=None)))

    monkeypatch.setattr(review_api, "ensure_min_role", lambda *_a, **_kw: None)
    monkeypatch.setattr(review_api, "_request_user_id", lambda _req: fake_repo.user_id)
    monkeypatch.setattr(review_api, "_owned_repository_async", AsyncMock(return_value=fake_repo))
    monkeypatch.setattr(
        review_api,
        "run_db",
        AsyncMock(return_value=(uuid.uuid4(), "abc1234", [], 9999)),
    )
    monkeypatch.setattr(
        "app.services.review_settings_service.get_repo_review_settings",
        lambda _rid: {"max_comments": 10, "min_confidence": "medium", "changed_lines_only": True},
    )
    monkeypatch.setattr("app.core.redis.get_redis", lambda: None)

    captured: dict[str, object] = {}

    async def _fake_publish(_self, **kwargs):
        captured["github_service"] = kwargs.get("github_service")
        return SimpleNamespace(
            status="published",
            review_id=123,
            pr_number=7,
            commit_sha="abc1234",
            published_comments_count=0,
            skipped_reason=None,
            error_message=None,
            published_at=None,
            to_dict=lambda: {"status": "published", "review_id": 123},
        )

    payload = ReviewPublicationRequest(pr_number=7)
    with patch(
        "app.services.review_publication_service.ReviewPublicationService.publish_pull_request_review",
        new=_fake_publish,
    ):
        res = await review_api.publish_review_to_github(
            repository_id=fake_repo.id,
            payload=payload,
            request=fake_request,  # type: ignore[arg-type]
            db=MagicMock(),
        )

    assert isinstance(captured.get("github_service"), GitHubService)
    assert res.status == "published"


def test_orchestrator_wires_llm_gateway_to_recovery_replanner_and_verifier(tmp_path):
    """BUG-06 & BUG-09: TaskExecutionOrchestrator threads llm_gateway to PlanReplanner and RequirementToCodeVerifier."""
    from app.services.task_execution_orchestrator import TaskExecutionOrchestrator
    from sandbox.workspace_manager import WorkspaceManager

    sentinel_gw = object()
    orch = TaskExecutionOrchestrator(
        workspace_manager=WorkspaceManager(base_workspaces_dir=tmp_path),
        llm_gateway=sentinel_gw,
    )
    assert orch.recovery_service.replanner._gateway is sentinel_gw
    assert orch.requirement_verifier.llm_judge.llm_client is sentinel_gw


def test_plan_replanner_uses_configured_active_chat_model(monkeypatch):
    """BUG-07: PlanReplanner uses get_settings().active_chat_model instead of hardcoded gemini-2.5-flash."""
    from ai.context.task_context import TaskContextManifest
    from ai.services.plan_replanner import PlanReplanner
    from app.core.config import Settings
    from app.schemas.plan import PlanStep, StructuredPlan

    fake_settings = Settings(_env_file=None, groq_chat_model="openai/gpt-oss-120b")
    monkeypatch.setattr("app.core.config.get_settings", lambda: fake_settings)

    captured_models: list[str] = []

    class _CapturingGateway:
        async def generate(self, req):
            captured_models.append(req.model)
            return SimpleNamespace(
                content=json.dumps(
                    {
                        "title": "Fix step",
                        "description": "Repair step in app/mod.py",
                        "expected_files": ["app/mod.py"],
                        "verification": ["pytest"],
                    }
                )
            )

    replanner = PlanReplanner(llm_gateway=_CapturingGateway())
    plan = StructuredPlan(
        summary="Update mod",
        problem_statement="Fix bug",
        expected_files_to_modify=["app/mod.py"],
        steps=[
            PlanStep(
                step_id="step-1",
                title="Modify",
                description="Modify",
                action_type="modify",
                expected_files=["app/mod.py"],
            )
        ],
    )
    ctx = TaskContextManifest(snapshot_id="s1", commit_sha="a" * 40, target_files=["app/mod.py"])
    replanner.replan_from_failure(
        task=SimpleNamespace(title="Task", description="Desc"),  # type: ignore[arg-type]
        original_plan=plan,
        failed_step_id="step-1",
        failure_reason="AssertionError",
        completed_step_ids=[],
        context=ctx,
    )
    assert captured_models == ["openai/gpt-oss-120b"]


@pytest.mark.asyncio
async def test_webhook_pr_handler_wires_llm_gateway_to_code_review_orchestrator(monkeypatch):
    """BUG-08: Webhook PR handler passes llm_gateway from worker/app_state to CodeReviewOrchestrator."""
    from app.services.webhook_handlers import PullRequestEventHandler
    from app.workers.webhook_worker import _WorkerApp

    sentinel_gw = object()
    proxy = _WorkerApp(github_service=MagicMock(), llm_gateway=sentinel_gw)
    assert getattr(proxy.state, "llm_gateway", None) is sentinel_gw

    handler = PullRequestEventHandler()
    repo = SimpleNamespace(
        id=uuid.uuid4(),
        owner="acme",
        name="demo",
        github_repo_id="123",
        user_id=uuid.uuid4(),
        installation_id=None,
        pr_review_enabled=True,
        pr_review_drafts=False,
    )
    fake_db = MagicMock()
    fake_db.scalar.return_value = repo
    event = SimpleNamespace(
        id=uuid.uuid4(),
        event_type="pull_request",
        action="opened",
        repository_id=repo.id,
        payload={
            "action": "opened",
            "repository": {"id": 123},
            "pull_request": {
                "number": 5,
                "draft": False,
                "head": {"sha": "abc123"},
                "base": {"ref": "main"},
            },
        },
    )

    fake_gh = MagicMock()
    fake_gh.get_pull_request_detail = AsyncMock(
        return_value=SimpleNamespace(state="open", head_sha="abc123")
    )
    fake_gh.create_pull_request_review = AsyncMock(return_value={})

    fake_redis = MagicMock()
    fake_redis.set = AsyncMock(return_value=True)
    fake_redis.delete = AsyncMock(return_value=1)
    monkeypatch.setattr("app.services.webhook_handlers.get_redis_async", AsyncMock(return_value=fake_redis))

    captured_init: dict[str, object] = {}

    class _FakeCodeReviewOrch:
        def __init__(self, **kwargs):
            captured_init.update(kwargs)

        async def execute_code_review(self, **_kw):
            return SimpleNamespace(summary="ok", findings=[], risk_level="NONE")

    with patch("app.services.code_review_orchestrator.CodeReviewOrchestrator", _FakeCodeReviewOrch):
        res = await handler.handle(
            event=event,  # type: ignore[arg-type]
            db=fake_db,
            github_service=fake_gh,
            llm_gateway=sentinel_gw,
            app_state=proxy.state,
        )

    assert res["status"] == "review_published"
    assert captured_init.get("llm_gateway") is sentinel_gw


@pytest.mark.asyncio
async def test_llm_requirement_judge_calls_llm_gateway_with_llm_request_and_no_false_pass():
    """BUG-09: LLMRequirementJudge sends LLMRequest to LLMGateway inside event loop and rejects 0-match real code."""
    from ai.llm.schemas import LLMRequest
    from ai.services.requirement_verifier import DiffHunkCitation, LLMRequirementJudge
    from app.schemas.verification import VerificationContext
    from app.services.independent_verifier import IndependentVerifier

    calls: list[LLMRequest] = []

    class _MockLLMGateway:
        provider_name = "groq"

        async def generate(self, request: LLMRequest):
            if not isinstance(request, LLMRequest):
                raise TypeError("Expected LLMRequest instance")
            calls.append(request)
            return SimpleNamespace(
                content=json.dumps(
                    {
                        "verdict": "UNMET",
                        "confidence": 0.92,
                        "reasoning": "PKCE challenge is missing from the auth handler.",
                    }
                )
            )

    judge = LLMRequirementJudge(llm_client=_MockLLMGateway())
    real_cit = DiffHunkCitation(
        file_path="app/auth.py",
        hunk_header="@@ -1,2 +1,4 @@",
        line_range="L1-L4",
        snippet="+def login():\n+    return True",
    )
    ev = judge.evaluate_criterion(
        requirement_id="REQ-PKCE",
        criterion="Enforce OAuth PKCE challenge verification",
        citations_pool=[real_cit],
        target_files=["app/auth.py"],
    )
    assert len(calls) == 1
    assert ev.verdict == "UNMET"
    assert ev.confidence == 0.92

    # IndependentVerifier also passes llm_client into LLMRequirementJudge
    ind_verifier = IndependentVerifier(llm_client=_MockLLMGateway())
    ctx = VerificationContext(
        task_id="t-pkce",
        base_revision="a" * 40,
        verified_revision="b" * 40,
        diff="--- a/app/auth.py\n+++ b/app/auth.py\n@@ -1,2 +1,3 @@\n+def login(): return True\n",
        allowed_files=["app/auth.py"],
        requirements=[
            {
                "id": "REQ-PKCE",
                "description": "PKCE",
                "acceptance_criteria": ["Enforce OAuth PKCE challenge verification"],
                "target_files": ["app/auth.py"],
            }
        ],
    )
    ver_res = ind_verifier.verify(ctx)
    assert any(item.verdict == "UNMET" for item in ver_res.requirement_evidence)

    # Heuristic fallback with ZERO token overlap on real code hunks must NOT return PASS
    no_llm_judge = LLMRequirementJudge(llm_client=None)
    fallback_ev = no_llm_judge.evaluate_criterion(
        requirement_id="REQ-PKCE",
        criterion="Enforce OAuth PKCE challenge verification",
        citations_pool=[real_cit],
        target_files=["app/auth.py"],
    )
    assert fallback_ev.verdict == "UNMET"


@pytest.mark.asyncio
async def test_edit_synthesizer_preserves_target_line_window_past_4000_chars():
    """BUG-11: EditSynthesizer includes localization target line windows even beyond char 4000."""
    from ai.services.edit_synthesizer import EditSynthesizer
    from app.schemas.plan import PlanStep

    captured_prompts: list[str] = []

    class _CapturingGW:
        async def generate(self, req):
            captured_prompts.append(req.messages[-1].content)
            return SimpleNamespace(content='{"edits": []}')

    lines = [f"# padding comment line {i:03d} " + ("x" * 35) for i in range(1, 200)]
    lines.append("def deep_target_function(value: int) -> int:")
    lines.append("    return value + 42")
    lines.extend([f"# trailing line {i:03d}" for i in range(202, 230)])
    big_content = "\n".join(lines)
    assert len(big_content) > 8000

    synth = EditSynthesizer(llm_gateway=_CapturingGW())
    step = PlanStep(
        step_id="step-1",
        title="Fix deep function",
        description="Update deep_target_function",
        action_type="modify",
        expected_files=["app/large_module.py"],
        localization_targets=[
            {
                "file_path": "app/large_module.py",
                "symbol_name": "deep_target_function",
                "start_line": 199,
                "end_line": 203,
                "rationale": "Bug is at return value + 42",
            }
        ],
    )
    await synth._generate_llm_edits(
        step=step,
        file_contents={"app/large_module.py": big_content},
        allowed_files=["app/large_module.py"],
        task_context=None,
        previous_error=None,
        previous_edits=[],
        attempt=1,
    )
    assert len(captured_prompts) == 1
    assert "def deep_target_function(value: int) -> int:" in captured_prompts[0]
