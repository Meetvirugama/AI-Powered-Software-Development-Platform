"""Segment 4.2 TDD Tests: Multi-Framework FailureDiagnoser & Root-Cause Context."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from ai.services.bounded_repair_loop import BoundedRepairLoop
from ai.services.failure_diagnoser import FailureDiagnoser
from ai.services.llm_repair_synthesizer import LLMRepairSynthesizer
from app.schemas.repair import DiagnosedFailure, TracebackDiagnosisResult
from app.schemas.workspace import TestOutcomeStatus, WorkspaceTestExecutionResult


class TestFailureDiagnoserUpgrades:
    """Verify Python File-line tracebacks, third-party frame filtering, and Vitest multi-block parsing."""

    def test_pytest_standard_traceback_and_venv_frame_filtering(self) -> None:
        diagnoser = FailureDiagnoser()
        raw_output = """
=================================== FAILURES ===================================
_______________________________ test_apply_rate ________________________________
Traceback (most recent call last):
  File "backend/tests/test_billing.py", line 18, in test_apply_rate
    assert apply_discount(100) == 90
  File "/Users/dev/project/backend/app/services/billing.py", line 42, in apply_discount
    return compute_pct(amount, 0.1)
  File "/Users/dev/project/.venv/lib/python3.12/site-packages/decimal.py", line 119, in quantize
    raise ValueError("invalid decimal scale")
  File "/usr/lib/python3.12/json/decoder.py", line 88, in decode
    raise ValueError("bad decode")
E   ValueError: invalid decimal scale
"""
        diagnoses = diagnoser.diagnose_failure(raw_output, framework="pytest")
        assert len(diagnoses) == 1
        d = diagnoses[0]
        assert d.failed_test_name == "test_apply_rate"
        assert d.error_type == "ValueError"
        assert "invalid decimal scale" in d.error_message
        frame_paths = [f.file_path for f in d.frames]
        assert all(".venv" not in p and "site-packages" not in p and "/usr/lib" not in p for p in frame_paths)
        assert d.root_cause_file is not None
        assert d.root_cause_file.endswith("backend/app/services/billing.py")
        assert d.root_cause_line == 42

    def test_vitest_multi_failure_block_splitting_and_node_modules_filtering(self) -> None:
        diagnoser = FailureDiagnoser()
        vitest_output = """
FAIL src/test/Header.test.tsx > Header > renders title
AssertionError: expected 'Old' to be 'New'
 ❯ Object.<anonymous> (node_modules/@testing-library/react/dist/pure.js:12:4)
 ❯ src/components/Header.tsx:27:11
 ❯ src/test/Header.test.tsx:15:5

FAIL src/test/Footer.test.tsx > Footer > renders year
TypeError: Cannot read properties of undefined (reading 'getFullYear')
 ❯ formatYear (src/utils/date.ts:9:14)
 ❯ src/test/Footer.test.tsx:21:3
 ❯ node_modules/vitest/dist/chunk-runner.js:401:9
"""
        diagnoses = diagnoser.diagnose_failure(vitest_output, framework="vitest")
        assert len(diagnoses) == 2

        first, second = diagnoses[0], diagnoses[1]
        assert first.failed_test_file == "src/test/Header.test.tsx"
        assert first.error_type == "AssertionError"
        assert first.root_cause_file == "src/components/Header.tsx"
        assert first.root_cause_line == 27
        assert all("node_modules" not in f.file_path for f in first.frames)

        assert second.failed_test_file == "src/test/Footer.test.tsx"
        assert second.error_type == "TypeError"
        assert second.root_cause_file == "src/utils/date.ts"
        assert second.root_cause_line == 9
        assert all("node_modules" not in f.file_path for f in second.frames)


class _RecordingGateway:
    def __init__(self, target_file: str, line_text: str, replacement_text: str) -> None:
        self.prompts: list[str] = []
        self._target_file = target_file
        self._line_text = line_text
        self._replacement_text = replacement_text

    async def generate(self, req):
        self.prompts.append(req.messages[-1].content)
        import json

        return SimpleNamespace(
            content=json.dumps(
                {
                    "explanation": "Fix tax bug near failing line",
                    "edits": [
                        {
                            "file": self._target_file,
                            "search": self._line_text,
                            "replace": self._replacement_text,
                        }
                    ],
                }
            )
        )


class TestRepairContextWindowAndMemoryHints:
    """Verify ±25-line root-cause context window and ProjectMemoryService hints reach LLMRepairSynthesizer."""

    def test_synthesizer_injects_line_window_and_memory_hints_for_large_file(self) -> None:
        # Build a 250-line file > 10,000 chars so target line 210 would otherwise be truncated at [:8000]
        lines = [f"# padding comment line {i:03d} " + ("x" * 45) for i in range(1, 208)]
        lines.append("def compute_total(price: int) -> int:")
        lines.append("    return price - 5  # BUG line 209")
        lines.extend([f"# trailing comment line {i:03d} " + ("y" * 45) for i in range(210, 251)])
        big_file_content = "\n".join(lines)
        assert len(big_file_content) > 10000

        fake_wm = SimpleNamespace(
            get_workspace=lambda _tid: None,
            read_file=lambda _tid, _fp: SimpleNamespace(success=True, content=big_file_content),
        )
        gateway = _RecordingGateway(
            target_file="backend/app/billing.py",
            line_text="    return price - 5  # BUG line 209",
            replacement_text="    return price + 5",
        )
        synth = LLMRepairSynthesizer(llm_gateway=gateway, workspace_manager=fake_wm)
        diagnosis = TracebackDiagnosisResult(
            framework="pytest",
            summary="AssertionError in compute_total",
            failures=[
                DiagnosedFailure(
                    failure_id="f-1",
                    category="TEST_FAILURE",
                    test_name="test_compute_total",
                    file_path="backend/app/billing.py",
                    line_number=209,
                    error_type="AssertionError",
                    error_message="assert 95 == 105",
                    stack_trace_snippet='File "backend/app/billing.py", line 209, in compute_total\n    return price - 5',
                )
            ],
            total_failed=1,
        )

        payload = synth.synthesize_repair(
            task_id="task-ctx",
            attempt_number=1,
            diagnosis=diagnosis,
            memory_hints=["Convention: always round tax up; previous task avoided off-by-one subtraction."],
        )

        assert payload is not None
        assert "price + 5" in payload.diff
        assert len(gateway.prompts) == 1
        sent_prompt = gateway.prompts[0]
        # Line 209 was past char 8000, so it is ONLY visible if the ±25-line window was injected!
        assert "return price - 5  # BUG line 209" in sent_prompt
        assert "209" in sent_prompt
        assert "always round tax up" in sent_prompt

    def test_bounded_repair_loop_passes_project_memory_hints_into_synthesizer(self, tmp_path: Path) -> None:
        ws_root = tmp_path / "ws"
        (ws_root / "backend" / "app").mkdir(parents=True)
        app_file = ws_root / "backend" / "app" / "calc.py"
        app_file.write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")

        class _FakeWM:
            def __init__(self) -> None:
                self.written: dict[str, str] = {}

            def get_workspace(self, _tid: str):
                return SimpleNamespace(workspace_path=str(ws_root), repair_attempts_used=0)

            def read_file(self, _tid: str, file_path: str):
                p = ws_root / file_path
                return SimpleNamespace(success=p.exists(), content=p.read_text(encoding="utf-8") if p.exists() else "")

            def safe_write_file(self, req):
                (ws_root / req.file_path).write_text(req.content, encoding="utf-8")
                self.written[req.file_path] = req.content

            def record_timeline_event(self, **_kwargs):
                return None

        call_count = {"n": 0}

        class _FakeTestRunner:
            def run_tests(self, **_kwargs):
                call_count["n"] += 1
                if call_count["n"] == 1:
                    return WorkspaceTestExecutionResult(
                        task_id="t-mem",
                        success=False,
                        status=TestOutcomeStatus.FAILED,
                        framework="pytest",
                        command="pytest",
                        arguments=[],
                        exit_code=1,
                        failed_count=1,
                        total_count=1,
                        stdout="",
                        stderr=(
                            'Traceback (most recent call last):\n'
                            '  File "backend/tests/test_calc.py", line 4, in test_add\n'
                            '    assert add(2, 3) == 5\n'
                            '  File "backend/app/calc.py", line 2, in add\n'
                            '    return a - b\n'
                            'E   AssertionError: assert -1 == 5\n'
                        ),
                        duration_ms=10.0,
                    )
                return WorkspaceTestExecutionResult(
                    task_id="t-mem",
                    success=True,
                    status=TestOutcomeStatus.PASSED,
                    framework="pytest",
                    command="pytest",
                    arguments=[],
                    exit_code=0,
                    passed_count=1,
                    failed_count=0,
                    total_count=1,
                    stdout="1 passed",
                    stderr="",
                    duration_ms=10.0,
                )

        gateway = _RecordingGateway(
            target_file="backend/app/calc.py",
            line_text="    return a - b",
            replacement_text="    return a + b",
        )
        wm = _FakeWM()
        fake_mem = SimpleNamespace(
            get_context_memories=lambda _repo_id, limit=5: [
                SimpleNamespace(type="convention", content="Use addition in backend/app/calc.py."),
            ]
        )
        loop = BoundedRepairLoop(
            workspace_manager=wm,  # type: ignore[arg-type]
            test_runner=_FakeTestRunner(),  # type: ignore[arg-type]
            llm_gateway=gateway,
        )
        outcome = loop.run_repair_cycle(
            task_id="t-mem",
            framework="pytest",
            memory_service=fake_mem,
            repository_id=uuid4(),
        )

        assert outcome.success is True
        assert outcome.attempts_used == 1
        assert len(gateway.prompts) == 1
        assert "Use addition in backend/app/calc.py." in gateway.prompts[0]
