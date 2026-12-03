"""Segment 5.2 TDD Tests: Enriched Draft PR Evidence Matrix & Traceability Telemetry."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.models.analysis_finding import AnalysisFinding
from app.models.analysis_run import AnalysisFeature, AnalysisRun, AnalysisRunStatus
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.task import (
    ExecutionStatus,
    TaskStatus,
    TestRunStatus,
    ToolInvocationStatus,
    VerificationStatus,
)
from app.repositories.task_repository import TaskRepository
from app.schemas.task import TaskCreateRequest, TaskSourceReference
from app.services.task_execution_orchestrator import TaskExecutionOrchestrator
from sandbox.workspace_manager import WorkspaceManager


def _seed_task_with_lineage(db_session, test_user):
    inst = GitHubInstallation(
        id=uuid4(),
        user_id=test_user.id,
        installation_id=f"inst_{uuid4().hex[:8]}",
        account_login=test_user.login,
        permissions={"contents": "write", "pull_requests": "write"},
    )
    db_session.add(inst)
    db_session.flush()

    db_repo = Repository(
        id=uuid4(),
        user_id=test_user.id,
        installation_id=inst.id,
        github_repo_id=f"repo_{uuid4().hex[:8]}",
        owner=test_user.login,
        name="demo-pr-evidence",
        default_branch="main",
        sync_status=SyncStatus.SYNCED,
    )
    db_session.add(db_repo)
    db_session.flush()

    run = AnalysisRun(
        id=uuid4(),
        repository_id=db_repo.id,
        feature_type=AnalysisFeature.DETECT_BUGS.value,
        status=AnalysisRunStatus.COMPLETED.value,
        target_path="backend/app/billing.py",
        source_revision="a" * 40,
    )
    db_session.add(run)
    db_session.flush()

    finding = AnalysisFinding(
        id=uuid4(),
        analysis_run_id=run.id,
        repository_id=db_repo.id,
        category="BUG",
        severity="HIGH",
        title="Off-by-one invoice calculation",
        description="Tax rounding error",
        evidence="total = price - 1",
        file_path="backend/app/billing.py",
        start_line=10,
        end_line=12,
    )
    db_session.add(finding)
    db_session.flush()

    task_repo = TaskRepository(db_session)
    task = task_repo.create_task(
        user_id=test_user.id,
        intake=TaskCreateRequest(
            repository_id=db_repo.id,
            title="Fix invoice rounding bug",
            description="Resolve off-by-one invoice calculation",
            source=TaskSourceReference(
                type="GITHUB_ISSUE",
                repository_id=str(db_repo.id),
                source_id="142",
                base_revision="a" * 40,
            ),
            base_revision="a" * 40,
        ),
    )
    task.finding_id = finding.id
    task.source_id = "142"
    db_session.commit()

    task_repo.save_plan(
        task=task,
        summary="Fix billing tax calc",
        steps=[
            {
                "step_id": "step-1",
                "title": "Fix calc",
                "description": "Correct tax formula",
                "action_type": "modify",
                "expected_files": ["backend/app/billing.py"],
            }
        ],
        actor_id=test_user.id,
        base_revision="a" * 40,
    )
    task_repo.approve_plan(task=task, plan_version=1, user_id=test_user.id)
    return db_repo, finding, task_repo, task


class TestEnrichedDraftPREvidence:
    """Verify Draft PR Markdown includes 5D matrix, repair telemetry, blast radius & lineage."""

    def test_build_enriched_pr_body_contains_evidence_matrix_and_telemetry(
        self, db_session, test_user, tmp_path
    ) -> None:
        db_repo, finding, task_repo, task = _seed_task_with_lineage(db_session, test_user)
        wm = WorkspaceManager(base_workspaces_dir=tmp_path / "workspaces")
        orchestrator = TaskExecutionOrchestrator(workspace_manager=wm)

        task_repo.increment_repair_attempt(
            task_id=task.id,
            repository_id=db_repo.id,
            failure_classification="TEST_FAILURE",
            diagnosis="AssertionError fixed",
            applied_patch="Updated tax addition",
        )
        ver = task_repo.record_verification_result(
            task_id=task.id,
            repository_id=db_repo.id,
            verified_revision="b" * 40,
            status=VerificationStatus.PASSED,
            checks=[
                {"name": "tests", "status": "PASSED", "duration_ms": 120, "message": "5/5 passed"},
                {"name": "diff_scope", "status": "PASSED", "duration_ms": 15, "message": "In scope"},
                {"name": "secret_scan", "status": "PASSED", "duration_ms": 10, "message": "Clean"},
                {"name": "static_analysis", "status": "PASSED", "duration_ms": 40, "message": "0 errors"},
                {"name": "syntax_ast", "status": "PASSED", "duration_ms": 18, "message": "Valid AST"},
                {"name": "diff_immutability", "status": "PASSED", "duration_ms": 5, "message": "Immutable"},
                {
                    "name": "blast_radius",
                    "status": "PASSED",
                    "message": "10 affected file(s), risk score 0.85",
                    "details": {
                        "affected_files_count": 10,
                        "impact_risk_score": 0.85,
                        "high_importance_files": ["backend/app/billing.py", "backend/app/orders.py"],
                    },
                },
            ],
            summary="Core verification passed.",
        )

        body_md = orchestrator.build_enriched_pr_body(
            task=task,
            task_repo=task_repo,
            verification_record=ver,
            custom_body="Human review note: verify rounding.",
        )

        assert "Verification Evidence Matrix" in body_md
        assert "`syntax_ast`" in body_md or "syntax_ast" in body_md
        assert "`diff_immutability`" in body_md or "diff_immutability" in body_md
        assert "10 affected file" in body_md
        assert "0.85" in body_md
        assert "Repair Telemetry" in body_md
        assert "Updated tax addition" in body_md
        assert str(finding.id) in body_md
        assert "#142" in body_md
        assert ("b" * 10) in body_md


class TestTraceabilityTelemetry:
    """Verify get_task_traceability returns aggregated telemetry across executions/tools/tests/LLM."""

    def test_get_task_traceability_aggregates_duration_tokens_cost_and_pr_links(
        self, db_session, test_user
    ) -> None:
        db_repo, _finding, task_repo, task = _seed_task_with_lineage(db_session, test_user)

        task.status = TaskStatus.EXECUTING.value
        db_session.commit()
        ex = task_repo.record_execution_start(task.id, db_repo.id, worker_id="worker-1")
        now = datetime.now(timezone.utc)
        ex.started_at = now - timedelta(milliseconds=420)
        ex.completed_at = now
        ex.status = ExecutionStatus.COMPLETED.value
        db_session.commit()
        task_repo.record_tool_invocation(
            task_id=task.id,
            repository_id=db_repo.id,
            tool_name="write_file",
            arguments={"path": "backend/app/billing.py"},
            status=ToolInvocationStatus.COMPLETED,
            duration_ms=130,
        )
        task_repo.record_test_run(
            task_id=task.id,
            repository_id=db_repo.id,
            command="pytest",
            status=TestRunStatus.PASSED,
            tests_total=4,
            tests_passed=4,
            tests_failed=0,
            exit_code=0,
            duration_ms=250,
        )
        task_repo.record_event(
            task_id=task.id,
            repository_id=db_repo.id,
            event_type="LLM_USAGE_RECORDED",
            user_id=test_user.id,
            event_data={"total_tokens": 1500, "estimated_cost_usd": 0.0045},
            summary="LLM synthesis token accounting",
        )
        task_repo.record_verification_result(
            task_id=task.id,
            repository_id=db_repo.id,
            verified_revision="c" * 40,
            status=VerificationStatus.PASSED,
            checks=[{"name": "tests", "status": "PASSED"}],
            summary="Verified",
        )
        task.status = TaskStatus.PUBLISHING.value
        db_session.commit()
        task_repo.record_pull_request(
            task_id=task.id,
            repository_id=db_repo.id,
            pr_url="https://github.com/demo/repo/pull/77",
            base_branch="main",
            head_branch="agent/task-demo",
            head_sha="c" * 40,
            title="Fix invoice rounding",
            pr_number=77,
        )

        trace = task_repo.get_task_traceability(task.id, db_repo.id)
        assert "telemetry" in trace
        tel = trace["telemetry"]
        assert tel["total_duration_ms"] == 800
        assert tel["tool_calls_count"] == 1
        assert tel["test_runs_count"] == 1
        assert tel["tokens_used"] == 1500
        assert tel["estimated_cost_usd"] == 0.0045
        assert tel["verified_revision"] == "c" * 40
        assert tel["pr_number"] == 77
        assert tel["pr_url"] == "https://github.com/demo/repo/pull/77"
