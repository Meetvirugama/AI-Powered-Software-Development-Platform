"""SEC-06: managed cloud Postgres must use TLS, and the RLS migration is a single linear head."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from app.core.config import Settings
from app.core.database import normalize_sync_database_url
from app.core.db_tls import is_managed_cloud_postgres, sslmode_of
from pydantic import ValidationError

BACKEND = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND.parent
VALID_PROD_JWT = "abcdefghijklmnopqrstuvwxyz012345"

MANAGED_URLS = [
    "postgresql://u:pw@db.proj.supabase.co:5432/postgres",
    "postgres://u:pw@aws-0-us-east-1.pooler.supabase.com:6543/postgres",
    "postgresql://u:pw@myserver.postgres.database.azure.com:5432/app",
    "postgresql://u:pw@mydb.abc123.us-east-1.rds.amazonaws.com:5432/app",
    "postgresql://u:pw@ep-cool-name-123.us-east-2.aws.neon.tech/app",
]


@pytest.mark.parametrize("url", MANAGED_URLS)
def test_sec06_managed_hosts_get_sslmode_require_when_missing(url: str) -> None:
    normalized = normalize_sync_database_url(url)
    assert normalized.startswith("postgresql+psycopg://")
    assert sslmode_of(normalized) == "require"


@pytest.mark.parametrize("mode", ["require", "verify-full", "verify-ca"])
def test_sec06_explicit_sslmode_is_preserved(mode: str) -> None:
    url = f"postgresql://u:pw@myserver.postgres.database.azure.com:5432/app?connect_timeout=5&sslmode={mode}"
    normalized = normalize_sync_database_url(url)
    assert normalized.count("sslmode=") == 1
    assert sslmode_of(normalized) == mode


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://platform:platform@localhost:5433/agent_platform",
        "postgresql://platform:platform@postgres:5432/agent_platform",  # docker compose service
        "postgresql://u:supabase.co@10.0.0.5:5432/app",  # host name only appears in the password
        "postgresql://u:pw@db.supabase.co.attacker.example:5432/app",  # look-alike host
        "sqlite:///:memory:",
    ],
)
def test_sec06_non_managed_hosts_are_left_alone(url: str) -> None:
    assert not is_managed_cloud_postgres(url)
    assert "sslmode=" not in normalize_sync_database_url(url)


def _prod_settings(database_url: str) -> Settings:
    return Settings(
        _env_file=None,
        app_env="production",
        jwt_secret=VALID_PROD_JWT,
        cookie_secure=True,
        cors_allowed_origins="https://app.example.com",
        database_url=database_url,
    )


@pytest.mark.parametrize("mode", ["disable", "allow", "DISABLE"])
def test_sec06_production_rejects_plaintext_sslmode_for_managed_postgres(mode: str) -> None:
    with pytest.raises(ValidationError, match="sslmode=disable or sslmode=allow"):
        _prod_settings(f"postgresql+psycopg://u:pw@db.proj.supabase.co:5432/postgres?sslmode={mode}")


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://u:pw@db.proj.supabase.co:5432/postgres?sslmode=require",
        "postgresql+psycopg://u:pw@myserver.postgres.database.azure.com:5432/app",  # sslmode added later
        "postgresql+psycopg://platform:platform@postgres:5432/agent_platform?sslmode=disable",  # internal host
    ],
)
def test_sec06_production_accepts_tls_or_internal_postgres(url: str) -> None:
    assert _prod_settings(url).database_url == url


def test_sec06_env_example_has_no_catch_all_vercel_cors_regex_or_dummy_runner_secret() -> None:
    text = (REPO_ROOT / ".env.production.example").read_text(encoding="utf-8")
    regex_lines = [line for line in text.splitlines() if line.startswith("CORS_ORIGIN_REGEX=")]
    assert regex_lines, "CORS_ORIGIN_REGEX example must stay documented"
    assert regex_lines[0] != r"CORS_ORIGIN_REGEX=^https://[a-zA-Z0-9-]+\.vercel\.app$"
    assert "your-vercel-team" in regex_lines[0]
    assert "RUNNER_AUTH_SECRET=" in [line.strip() for line in text.splitlines()], "runner secret must ship empty"
    assert "GENERATE_A_RANDOM_32_CHAR_SECRET_HERE" not in text


def test_sec06_rls_migration_is_the_single_alembic_head() -> None:
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "migrations"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1
    revisions = {rev.revision for rev in script.walk_revisions()}
    assert "r6f7a8b9c0d1" in revisions


def test_sec06_rls_migration_is_postgres_only_and_reversible() -> None:
    path = BACKEND / "migrations" / "versions" / "r6f7a8b9c0d1_enable_postgres_row_level_security.py"
    spec = importlib.util.spec_from_file_location("rls_migration", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    executed: list[str] = []

    class _Dialect:
        def __init__(self, name: str) -> None:
            self.name = name
            self.identifier_preparer = type("P", (), {"quote": staticmethod(lambda t: f'"{t}"')})()

    class _Bind:
        def __init__(self, name: str) -> None:
            self.dialect = _Dialect(name)

    class _Op:
        def __init__(self, name: str) -> None:
            self._bind = _Bind(name)

        def get_bind(self):
            return self._bind

        def execute(self, sql: str) -> None:
            executed.append(sql)

    module._application_tables = lambda _bind: ["repositories", "users"]

    module.op = _Op("sqlite")
    module.upgrade()
    assert executed == [], "SQLite must be left untouched"

    module.op = _Op("postgresql")
    module.upgrade()
    assert executed == [
        'ALTER TABLE "repositories" ENABLE ROW LEVEL SECURITY',
        'ALTER TABLE "users" ENABLE ROW LEVEL SECURITY',
    ]
    executed.clear()
    module.downgrade()
    assert executed == [
        'ALTER TABLE "repositories" DISABLE ROW LEVEL SECURITY',
        'ALTER TABLE "users" DISABLE ROW LEVEL SECURITY',
    ]
    # FORCE ROW LEVEL SECURITY would also restrict the owning role and lock the backend out.
    assert not any("FORCE" in sql.upper() for sql in executed)
