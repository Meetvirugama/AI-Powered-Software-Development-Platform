"""Segment 5.4 TDD Tests: Production Worker Roles, Migration Advisory Lock & Compose Config."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import yaml


class TestMigrationAdvisoryLockAndOps:
    """Verify PostgreSQL advisory lock wrapper and startup/compose worker roles."""

    def test_migration_lock_acquires_and_always_releases_on_postgres(self, monkeypatch) -> None:
        from app.core.migration_lock import ADVISORY_LOCK_ID, run_alembic_upgrade

        executed_sql: list[tuple[str, dict]] = []
        fake_conn = MagicMock()
        fake_conn.execute.side_effect = lambda stmt, params=None: executed_sql.append((str(stmt), params or {}))
        fake_conn.__enter__.return_value = fake_conn
        fake_conn.__exit__.return_value = False

        fake_engine = MagicMock()
        fake_engine.connect.return_value = fake_conn

        monkeypatch.setattr("app.core.migration_lock.create_engine", lambda *_a, **_kw: fake_engine)

        # Even if runner raises RuntimeError, unlock MUST still execute in finally
        def _failing_runner(_cmd):
            raise RuntimeError("migration exploded")

        try:
            run_alembic_upgrade(
                "backend/alembic.ini",
                database_url="postgresql://platform:platform@localhost:5432/agent_platform",
                runner=_failing_runner,
            )
            assert False, "Expected RuntimeError"
        except RuntimeError:
            pass

        sql_texts = [s for s, _ in executed_sql]
        assert any("pg_advisory_lock" in s for s in sql_texts)
        assert any("pg_advisory_unlock" in s for s in sql_texts)
        assert all(p.get("lock_id") == ADVISORY_LOCK_ID for s, p in executed_sql if "advisory" in s)

    def test_startup_sh_and_docker_compose_define_all_worker_roles(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        startup_text = (repo_root / "startup.sh").read_text(encoding="utf-8")
        assert 'ROLE" = "workflow_worker"' in startup_text
        assert "app.workers.workflow_worker" in startup_text
        assert "app.workers.webhook_worker" in startup_text
        assert "app.core.migration_lock" in startup_text

        compose_data = yaml.safe_load((repo_root / "docker-compose.yml").read_text(encoding="utf-8"))
        services = compose_data["services"]
        for name, expected_role in (
            ("api", "api"),
            ("sync_worker", "sync_worker"),
            ("workflow_worker", "workflow_worker"),
            ("webhook_worker", "webhook_worker"),
        ):
            assert name in services
            assert services[name]["environment"]["SERVICE_ROLE"] == expected_role
