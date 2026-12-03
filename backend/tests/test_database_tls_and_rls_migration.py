"""Unit tests for SEC-06: production Postgres TLS validation, URL normalization, env hardening, and RLS migration."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import MagicMock

from pydantic import ValidationError
import pytest

from app.core.config import Settings
from app.core.database import Base, normalize_sync_database_url
import app.models  # noqa: F401 — ensure all ORM tables register in Base.metadata

REPO_ROOT = Path(__file__).resolve().parents[2]
VERSIONS_DIR = REPO_ROOT / "backend" / "migrations" / "versions"
RLS_MIGRATION_PATH = VERSIONS_DIR / "r6f7a8b9c0d1_enable_postgres_row_level_security.py"

VALID_PROD_KWARGS = {
    "_env_file": None,
    "app_env": "production",
    "jwt_secret": "k9#mP$2vL!xQ8wZ@4rT&7yU*1oI^6eB%",
    "cookie_secure": True,
    "cors_allowed_origins": "https://app.example.com",
}


class TestManagedPostgresUrlNormalization:
    """Verify sslmode=require is auto-appended for managed cloud Postgres providers."""

    @pytest.mark.parametrize(
        "raw_url",
        [
            "postgres://u:p@db.proj.supabase.co:5432/postgres",
            "postgresql://u:p@aws-0-us-east-1.pooler.supabase.com:6543/postgres",
            "postgresql://u:p@myserver.postgres.database.azure.com:5432/appdb",
            "postgres://u:p@mydb.abc123.us-east-1.rds.amazonaws.com:5432/appdb",
            "postgresql+psycopg://u:p@ep-cool-morning.us-east-2.aws.neon.tech/neondb",
            "postgresql://u:p@ep-cool-morning.us-east-2.aws.neon.tech/neondb?connect_timeout=5",
        ],
    )
    def test_managed_cloud_hosts_append_sslmode_require(self, raw_url: str) -> None:
        normalized = normalize_sync_database_url(raw_url)
        assert normalized.startswith("postgresql+psycopg://")
        assert "sslmode=require" in normalized

    @pytest.mark.parametrize(
        "raw_url",
        [
            "postgresql://u:p@localhost:5433/appdb",
            "postgresql://u:p@postgres:5432/appdb",
            "postgresql://u:p@evil-supabase.com.attacker.net:5432/appdb",
            "sqlite:///:memory:",
        ],
    )
    def test_local_and_spoofed_hosts_do_not_append_sslmode(self, raw_url: str) -> None:
        normalized = normalize_sync_database_url(raw_url)
        assert "sslmode=" not in normalized

    def test_preserves_explicit_sslmode(self) -> None:
        raw = "postgresql://u:p@myserver.postgres.database.azure.com:5432/appdb?sslmode=verify-full"
        normalized = normalize_sync_database_url(raw)
        assert normalized.count("sslmode=") == 1
        assert "sslmode=verify-full" in normalized


class TestProductionDatabaseTlsValidation:
    """Verify Settings rejects sslmode=disable/allow on remote cloud Postgres in production."""

    @pytest.mark.parametrize(
        "bad_db_url",
        [
            "postgresql+psycopg://u:p@db.proj.supabase.co:5432/postgres?sslmode=disable",
            "postgresql+psycopg://u:p@aws-0-us-east-1.pooler.supabase.com:6543/postgres?sslmode=allow",
            "postgresql+psycopg://u:p@myserver.postgres.database.azure.com:5432/appdb?sslmode=disable",
            "postgresql+psycopg://u:p@mydb.us-east-1.rds.amazonaws.com:5432/appdb?sslmode=allow",
            "postgresql+psycopg://u:p@ep-cool.aws.neon.tech:5432/neondb?sslmode=disable",
            "postgresql+psycopg://u:p@remote-pg.example.com:5432/appdb?sslmode=disable",
        ],
    )
    def test_rejects_disabled_or_allow_sslmode_on_remote_cloud_postgres(self, bad_db_url: str) -> None:
        with pytest.raises(ValidationError, match="Remote production Postgres connection must use TLS"):
            Settings(**VALID_PROD_KWARGS, database_url=bad_db_url)

    @pytest.mark.parametrize(
        "allowed_db_url",
        [
            "postgresql+psycopg://u:p@db.proj.supabase.co:5432/postgres?sslmode=require",
            "postgresql+psycopg://u:p@myserver.postgres.database.azure.com:5432/appdb?sslmode=verify-full",
            "postgresql+psycopg://u:p@ep-cool.aws.neon.tech:5432/neondb",
            "postgresql+psycopg://platform:platform@postgres:5432/agent_platform",
            "postgresql+psycopg://platform:platform@postgres:5432/agent_platform?sslmode=disable",
            "postgresql+psycopg://platform:platform@localhost:5433/agent_platform?sslmode=disable",
            "sqlite:///:memory:",
        ],
    )
    def test_accepts_tls_cloud_urls_and_local_docker_urls(self, allowed_db_url: str) -> None:
        s = Settings(**VALID_PROD_KWARGS, database_url=allowed_db_url)
        assert s.is_production is True


class TestProductionEnvTemplateHardening:
    """Verify .env.production.example scopes CORS_ORIGIN_REGEX and avoids dummy runner secrets."""

    def test_prod_env_template_scopes_vercel_regex_and_clears_dummy_runner_secret(self) -> None:
        content = (REPO_ROOT / ".env.production.example").read_text(encoding="utf-8")
        lines = content.splitlines()

        cors_lines = [line for line in lines if line.startswith("CORS_ORIGIN_REGEX=")]
        assert cors_lines == [
            r"CORS_ORIGIN_REGEX=^https://[YOUR-VERCEL-PROJECT](?:-[a-zA-Z0-9-]+)?\.vercel\.app$"
        ]
        assert "SECURITY WARNING" in content

        runner_secret_lines = [line for line in lines if line.startswith("RUNNER_AUTH_SECRET=")]
        assert runner_secret_lines == ["RUNNER_AUTH_SECRET="]


class TestPostgresRowLevelSecurityMigration:
    """Verify the RLS Alembic migration covers all application tables and skips SQLite."""

    @staticmethod
    def _load_rls_module():
        spec = importlib.util.spec_from_file_location("r6f7a8b9c0d1_rls", RLS_MIGRATION_PATH)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_rls_migration_is_single_linear_head(self) -> None:
        revisions: dict[str, str | None] = {}
        for py_file in VERSIONS_DIR.glob("*.py"):
            txt = py_file.read_text(encoding="utf-8")
            rev = re.search(r'revision:\s*(?:str\s*=\s*)?["\']([a-z0-9_]+)["\']', txt)
            down = re.search(
                r'down_revision:\s*(?:[A-Za-z0-9_, \[\]\|]*\s*=\s*)?(?:["\']([a-z0-9_]+)["\']|None)',
                txt,
            )
            if rev:
                revisions[rev.group(1)] = down.group(1) if (down and down.group(1)) else None

        referenced = {d for d in revisions.values() if d is not None}
        heads = [r for r in revisions if r not in referenced]
        assert heads == ["r6f7a8b9c0d1"]
        assert revisions["r6f7a8b9c0d1"] == "q5e6f7a8b9c0"

    def test_rls_migration_lists_all_orm_tables_and_dialect_guard_statically(self) -> None:
        source = RLS_MIGRATION_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)
        app_tables: tuple[str, ...] | None = None
        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id == "APPLICATION_TABLES" and node.value is not None:
                    app_tables = ast.literal_eval(node.value)
        assert app_tables is not None
        assert set(app_tables) == set(Base.metadata.tables.keys())
        assert 'bind.dialect.name != "postgresql"' in source
        assert "ENABLE" in source and "DISABLE" in source
        assert "ROW LEVEL SECURITY" in source

    def test_rls_migration_covers_all_orm_tables_on_postgresql_and_skips_sqlite(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest.importorskip("alembic")
        mod = self._load_rls_module()
        assert set(mod.APPLICATION_TABLES) == set(Base.metadata.tables.keys())

        executed_sql: list[str] = []
        fake_inspector = SimpleNamespace(get_table_names=lambda: list(Base.metadata.tables.keys()))

        # 1. SQLite dialect -> no-op
        sqlite_bind = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
        monkeypatch.setattr(mod.op, "get_bind", lambda: sqlite_bind)
        monkeypatch.setattr(mod.op, "execute", lambda sql: executed_sql.append(str(sql)))
        monkeypatch.setattr(mod.sa, "inspect", lambda _bind: fake_inspector)

        mod.upgrade()
        mod.downgrade()
        assert executed_sql == []

        # 2. PostgreSQL dialect -> ENABLE on upgrade, DISABLE on downgrade for every table
        pg_bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
        monkeypatch.setattr(mod.op, "get_bind", lambda: pg_bind)
        exec_mock = MagicMock()
        monkeypatch.setattr(mod.op, "execute", exec_mock)

        mod.upgrade()
        upgrade_calls = [call.args[0] for call in exec_mock.call_args_list]
        assert len(upgrade_calls) == len(Base.metadata.tables)
        for table_name in Base.metadata.tables:
            assert f'ALTER TABLE "{table_name}" ENABLE ROW LEVEL SECURITY;' in upgrade_calls

        exec_mock.reset_mock()
        mod.downgrade()
        downgrade_calls = [call.args[0] for call in exec_mock.call_args_list]
        assert len(downgrade_calls) == len(Base.metadata.tables)
        for table_name in Base.metadata.tables:
            assert f'ALTER TABLE "{table_name}" DISABLE ROW LEVEL SECURITY;' in downgrade_calls
