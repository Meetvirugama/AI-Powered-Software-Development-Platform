"""Reproducible QA mutation testing runner for backend (pytest-gremlins) and frontend (StrykerJS)."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_BACKEND_PATHS = [
    "backend/app/core/http_cache.py",
    "backend/app/core/rate_limit.py",
    "backend/app/core/security.py",
    "backend/app/core/auth.py",
    "backend/app/repositories/chat_repository.py",
    "backend/app/repositories/symbol_edge_repository.py",
    "backend/app/services/bug_validation_service.py",
    "backend/app/services/repository_metadata_service.py",
    "backend/app/services/review_deduplication_service.py",
    "backend/app/services/review_validation_service.py",
    "backend/app/services/test_mutation_service.py",
    "backend/ai/retrieval/fusion.py",
    "backend/ai/workflows/autonomous_task_workflow.py",
    "backend/sandbox/command_runner.py",
    "backend/scanner/walker.py",
    "backend/scripts/seed_database.py",
]


def _run(cmd: list[str], cwd: Path, dry_run: bool) -> int:
    printable = " ".join(cmd)
    print(f"[{cwd.name}] $ {printable}")
    if dry_run:
        return 0
    return subprocess.run(cmd, cwd=str(cwd), check=False).returncode


def run_backend(args: argparse.Namespace) -> int:
    """Execute pytest-gremlins mutation testing on isolated backend test targets."""
    targets = args.paths or DEFAULT_BACKEND_PATHS
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "--gremlins",
        "--gremlin-report=console,json",
        f"--gremlin-workers={args.workers}",
        "-o",
        "addopts=",
        "-p",
        "no:cov",
        "--timeout=30",
        "--timeout-method=thread",
        "-q",
    ]
    if args.clear_cache:
        cmd.append("--gremlin-clear-cache")
    for target in targets:
        cmd.append(f"--gremlin-targets={target}")
    if args.test_paths:
        cmd.extend(args.test_paths)
    elif args.fast:
        cmd.extend([
            "backend/tests/test_http_cache_and_repositories.py",
            "backend/tests/test_mutation_targeted_core.py",
            "backend/tests/test_review_validation_and_dedup.py",
            "backend/tests/test_autonomous_task_workflow.py",
            "backend/tests/test_command_runner.py",
        ])
    else:
        cmd.extend([
            "backend/tests",
            "--ignore=backend/tests/fixtures",
            "--ignore=backend/tests/test_migration_smoke.py",
        ])
    rc = _run(cmd, ROOT, args.dry_run)
    report_src = ROOT / "coverage" / "gremlins" / "gremlins.json"
    if not args.dry_run and report_src.exists():
        args.output_dir.mkdir(parents=True, exist_ok=True)
        dest = args.output_dir / "gremlins-report.json"
        report_src.replace(dest)
        print(f"Saved backend mutation report to {dest}")
    return rc


def run_frontend(args: argparse.Namespace) -> int:
    """Execute StrykerJS mutation testing on frontend modules."""
    npx_bin = "npx.cmd" if os.name == "nt" else "npx"
    cmd = [
        npx_bin,
        "stryker",
        "run",
        "--concurrency",
        str(args.fe_concurrency),
    ]
    if args.ignore_static:
        cmd.append("--ignoreStatic")
    if args.mutate:
        cmd.extend(["--mutate", args.mutate])
    rc = _run(cmd, ROOT / "frontend", args.dry_run)
    report_src = ROOT / "frontend" / "reports" / "mutation" / "mutation.json"
    if not args.dry_run and report_src.exists():
        args.output_dir.mkdir(parents=True, exist_ok=True)
        dest = args.output_dir / "stryker-mutation.json"
        report_src.replace(dest)
        print(f"Saved frontend mutation report to {dest}")
    return rc


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=("backend", "frontend", "all"), default="all")
    parser.add_argument("--workers", type=int, default=8, help="pytest-gremlins worker count")
    parser.add_argument("--fe-concurrency", type=int, default=4, help="Stryker worker count")
    parser.add_argument("--clear-cache", action="store_true", help="Clear pytest-gremlins cache")
    parser.add_argument("--ignore-static", action="store_true", default=True, help="Pass --ignoreStatic to Stryker")
    parser.add_argument("--paths", nargs="*", help="Override --gremlin-targets paths")
    parser.add_argument("--test-paths", nargs="*", help="Override pytest test files for backend run")
    parser.add_argument("--fast", action="store_true", help="Run only targeted quick backend suite instead of full backend/tests")
    parser.add_argument("--mutate", help="Override Stryker --mutate glob")
    parser.add_argument("--output-dir", type=Path, default=Path(tempfile.gettempdir()) / "mutation_reports")
    parser.add_argument("--dry-run", action="store_true", help="Print commands without executing")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    exit_code = 0
    if args.target in ("backend", "all"):
        exit_code = max(exit_code, run_backend(args))
    if args.target in ("frontend", "all"):
        exit_code = max(exit_code, run_frontend(args))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
