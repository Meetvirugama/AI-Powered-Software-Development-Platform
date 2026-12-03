"""TDD tests for Phase 2.4 de-stubbing: EditSynthesizer.validate_lint, LLMRequirementJudge, LLMRepairSynthesizer."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

from ai.services.edit_synthesizer import EditSynthesizer
from ai.services.llm_repair_synthesizer import LLMRepairSynthesizer
from app.services.repair_service import DiagnosedFailure, TracebackDiagnosisResult
from ai.services.requirement_verifier import DiffHunkCitation, LLMRequirementJudge


def test_edit_synthesizer_validate_lint_runs_ruff_when_available(monkeypatch):
    """P2.4: EditSynthesizer.validate_lint invokes ruff and blocks on lint violations."""
    monkeypatch.setattr("shutil.which", lambda name: "/usr/local/bin/ruff" if name == "ruff" else None)

    ruff_findings = [
        {
            "code": "F821",
            "message": "Undefined name `missing_var`",
            "filename": "app/main.py",
            "location": {"row": 2, "column": 12},
        }
    ]
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=1,
            stdout=json.dumps(ruff_findings),
            stderr="",
        ),
    )

    ok, err = EditSynthesizer.validate_lint({"app/main.py": "def f():\n    return missing_var\n"})
    assert ok is False
    assert err is not None and "F821" in err


def test_llm_requirement_judge_invokes_llm_client_and_parses_verdict():
    """P2.4: LLMRequirementJudge calls self.llm_client instead of always using keyword heuristics."""
    called_prompts: list[str] = []

    class FakeLLMClient:
        def generate(self, prompt: str, **_kwargs):
            called_prompts.append(prompt)
            return json.dumps(
                {
                    "verdict": "FAIL",
                    "confidence": 0.91,
                    "reasoning": "Diff does not actually enforce authentication check.",
                }
            )

    judge = LLMRequirementJudge(model_name="gemini-judge", llm_client=FakeLLMClient())
    cit = DiffHunkCitation(
        file_path="app/auth.py",
        hunk_header="@@ -1,2 +1,3 @@",
        line_range="1-3",
        snippet="+def check_auth(): return True",
    )
    res = judge.evaluate_criterion(
        requirement_id="REQ-1",
        criterion="Enforce authentication check",
        citations_pool=[cit],
        target_files=["app/auth.py"],
    )
    assert len(called_prompts) == 1
    assert res.verdict == "FAIL"
    assert res.confidence == 0.91
    assert "authentication check" in res.reasoning


def test_llm_repair_synthesizer_never_emits_handler_or_comment_stubs():
    """P2.4: _build_deterministic_repair never emits dummy `def handler()` or `# repair-attempt-` stubs."""
    synth = LLMRepairSynthesizer()
    failure = DiagnosedFailure(
        failure_id="f1",
        category="TEST_FAILURE",
        test_name="test_logic",
        file_path="app/empty.py",
        line_number=1,
        error_type="AssertionError",
        error_message="expected 42",
    )
    diagnosis = TracebackDiagnosisResult(
        framework="pytest",
        total_failed=1,
        failures=[failure],
        can_attempt_repair=True,
    )

    # Empty file must not receive stub `def handler(): return True`
    empty_patch = synth._build_deterministic_repair(
        task_id="t-1",
        attempt_number=1,
        target_file="app/empty.py",
        target_line=1,
        existing_content="",
        primary_failure=failure,
        classification="LOGIC_BUG",
        previous_hashes=[],
        allow_test_edits=False,
    )
    assert empty_patch is None

    # Existing file with non-trivial logic must not receive `# repair-attempt-` stub comments
    comment_patch = synth._build_deterministic_repair(
        task_id="t-1",
        attempt_number=2,
        target_file="app/calc.py",
        target_line=2,
        existing_content="def add(a, b):\n    return a - b\n",
        primary_failure=failure,
        classification="LOGIC_BUG",
        previous_hashes=[],
        allow_test_edits=False,
    )
    assert comment_patch is None
