"""TDD test suite for Segment 3.1: Deep CodeEditor (Tree-sitter AST + Safe Deletion + Unified Diff)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.tools.code_editor import CodeEditor, SafeFileDeletionValidator
from ai.services.edit_synthesizer import EditSynthesizer


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    return root


class TestMultiLanguageASTValidation:
    def test_ts_tsx_allows_apostrophes_and_brackets_in_comments(self, ws: Path) -> None:
        editor = CodeEditor(ws)
        ts_code = (
            "// don't break on unbalanced ( or { inside comments!\n"
            "/* another comment with [ and ' */\n"
            "export const greet = (name: string): string => {\n"
            "  return `Hello, ${name}!`;\n"
            "};\n"
        )
        ok, err = editor.validate_code_syntax("src/greet.tsx", ts_code)
        assert ok is True, f"Unexpected syntax error: {err}"
        assert err is None

    def test_ts_tsx_rejects_actual_syntax_error(self, ws: Path) -> None:
        editor = CodeEditor(ws)
        bad_ts = "export const Component = () => { return (<div>Broken</div>; };\n"
        ok, err = editor.validate_code_syntax("src/Broken.tsx", bad_ts)
        assert ok is False
        assert err is not None

    def test_yaml_validation(self, ws: Path) -> None:
        editor = CodeEditor(ws)
        ok_good, err_good = editor.validate_code_syntax("config.yml", "service:\n  port: 8000\n")
        assert ok_good is True
        assert err_good is None

        ok_bad, err_bad = editor.validate_code_syntax("config.yaml", "service:\n  port: [1, 2\n")
        assert ok_bad is False
        assert err_bad is not None and "YAML" in err_bad

    def test_go_and_rust_validation(self, ws: Path) -> None:
        editor = CodeEditor(ws)
        ok_go, _ = editor.validate_code_syntax("main.go", "package main\nfunc main() {}\n")
        bad_go, err_go = editor.validate_code_syntax("main.go", "package main\nfunc main() {\n")
        assert ok_go is True
        assert bad_go is False and err_go is not None

        ok_rs, _ = editor.validate_code_syntax("lib.rs", "pub fn add(a: i32, b: i32) -> i32 { a + b }\n")
        bad_rs, err_rs = editor.validate_code_syntax("lib.rs", "pub fn add(a: i32 -> i32 { }\n")
        assert ok_rs is True
        assert bad_rs is False and err_rs is not None

    def test_edit_synthesizer_validates_ts_and_yaml_syntax(self) -> None:
        ok_ts, err_ts = EditSynthesizer.validate_syntax(
            {"frontend/src/App.tsx": "// won't fail\nexport const App = () => { return (<main/>; };\n"}
        )
        assert ok_ts is False
        assert err_ts is not None

        ok_yaml, err_yaml = EditSynthesizer.validate_syntax(
            {"config/settings.yml": "key: [unclosed\n"}
        )
        assert ok_yaml is False
        assert err_yaml is not None


class TestGraphAccurateSafeDeletion:
    def test_safe_deletion_uses_exact_suffix_not_rstrip(self, ws: Path) -> None:
        """Deleting app/api.py must not strip 'p','y' recursively into 'app.a'."""
        (ws / "app").mkdir()
        (ws / "app" / "api.py").write_text("def handle():\n    return 1\n", encoding="utf-8")
        # This consumer imports `app.a`, which should NOT collide with `app.api`!
        (ws / "consumer.py").write_text("from app.a import something\n", encoding="utf-8")

        res = SafeFileDeletionValidator.evaluate_file_deletion(ws, "app/api.py")
        assert res.can_delete is True, f"Should not collide with app.a: {res.blocking_reason}"

    def test_safe_deletion_does_not_false_block_on_comment_in_test_file(self, ws: Path) -> None:
        """A comment mentioning 'config' in an unrelated test must not falsely block deleting config.py."""
        (ws / "config.py").write_text("TIMEOUT = 10\n", encoding="utf-8")
        (ws / "tests").mkdir()
        (ws / "tests" / "test_unrelated.py").write_text(
            "# Ensure default runtime config works without touching anything\n"
            "def test_ok():\n    assert 1 == 1\n",
            encoding="utf-8",
        )

        res = SafeFileDeletionValidator.evaluate_file_deletion(ws, "config.py")
        assert res.can_delete is True, f"Unexpected false block: {res.blocking_reason}"

    def test_safe_deletion_blocks_on_ts_import_and_graph_edges(self, ws: Path) -> None:
        (ws / "src").mkdir()
        (ws / "src" / "helper.ts").write_text("export const fn = () => 1;\n", encoding="utf-8")
        (ws / "src" / "page.tsx").write_text("import { fn } from './helper';\nexport const x = fn();\n", encoding="utf-8")

        res_ts = SafeFileDeletionValidator.evaluate_file_deletion(ws, "src/helper.ts")
        assert res_ts.can_delete is False
        assert "src/page.tsx" in res_ts.inbound_import_references

        # Also test explicit SymbolEdge-like graph edge detection
        (ws / "orphan_mod.py").write_text("def x(): pass\n", encoding="utf-8")
        edge = SimpleNamespace(source_file="app/caller.py", target_file="orphan_mod.py")
        res_graph = SafeFileDeletionValidator.evaluate_file_deletion(
            ws, "orphan_mod.py", inbound_graph_edges=[edge]
        )
        assert res_graph.can_delete is False
        assert "app/caller.py" in res_graph.inbound_import_references


class TestUnifiedDiffValidation:
    def test_validate_unified_diff_dry_run_and_apply(self, ws: Path) -> None:
        target = ws / "calc.py"
        target.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        editor = CodeEditor(ws)

        bad_diff = (
            "--- a/calc.py\n"
            "+++ b/calc.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def add(a, b):\n"
            "-    return a - b\n"
            "+    return a + (b\n"
        )
        bad_res = editor.validate_unified_diff(bad_diff, apply_to_disk=False)
        assert bad_res.success is False
        assert bad_res.ast_valid is False
        assert target.read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"

        escape_diff = (
            "--- a/../../etc/passwd\n"
            "+++ b/../../etc/passwd\n"
            "@@ -1 +1 @@\n"
            "-x\n"
            "+y\n"
        )
        esc_res = editor.validate_unified_diff(escape_diff, apply_to_disk=False)
        assert esc_res.success is False

        good_diff = (
            "--- a/calc.py\n"
            "+++ b/calc.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def add(a, b):\n"
            "-    return a - b\n"
            "+    return a + b\n"
        )
        dry_res = editor.validate_unified_diff(good_diff, apply_to_disk=False)
        assert dry_res.success is True
        assert dry_res.ast_valid is True
        assert target.read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"

        apply_res = editor.validate_unified_diff(good_diff, apply_to_disk=True)
        assert apply_res.success is True
        assert target.read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"
