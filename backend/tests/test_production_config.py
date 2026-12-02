"""Tests for production security configuration defaults and validation (F-04, F-15)."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_dev_settings_permissive() -> None:
    """In development, defaults allow local testing without HTTPS or production secrets."""
    dev_settings = Settings(
        _env_file=None,
        app_env="development",
        jwt_secret="short",
        cookie_secure=False,
        cors_allowed_origins="http://localhost:5173",
    )
    assert dev_settings.app_env == "development"
    assert dev_settings.cookie_secure is False
    assert dev_settings.jwt_expire_minutes == 15
    assert dev_settings.groq_chat_model == "openai/gpt-oss-120b"
    assert dev_settings.ai_primary_provider == "groq"
    assert dev_settings.ai_embedding_provider == "jina"


def test_prod_settings_fail_closed_missing_secret() -> None:
    """Production mode must reject missing or weak JWT secret."""
    with pytest.raises(ValidationError, match="JWT_SECRET must be configured with at least 32 characters"):
        Settings(
            _env_file=None,
            app_env="production",
            jwt_secret="too-short",
            cookie_secure=True,
            cors_allowed_origins="https://app.example.com",
        )


def test_prod_settings_fail_closed_dummy_secret() -> None:
    """Production mode must reject well-known test secrets even if long."""
    with pytest.raises(ValidationError, match="Insecure default JWT_SECRET detected"):
        Settings(
            _env_file=None,
            app_env="production",
            jwt_secret="test-secret-test-secret-test-secret-32",
            cookie_secure=True,
            cors_allowed_origins="https://app.example.com",
        )


def test_prod_settings_fail_closed_insecure_cookie() -> None:
    """Production mode must require secure cookies."""
    with pytest.raises(ValidationError, match="COOKIE_SECURE must be True in production"):
        Settings(
            _env_file=None,
            app_env="production",
            jwt_secret="a" * 32,
            cookie_secure=False,
            cors_allowed_origins="https://app.example.com",
        )


def test_prod_settings_fail_closed_localhost_cors() -> None:
    """Production mode must reject localhost CORS origins."""
    with pytest.raises(ValidationError, match="Localhost CORS origin"):
        Settings(
            _env_file=None,
            app_env="production",
            jwt_secret="a" * 32,
            cookie_secure=True,
            cors_allowed_origins="http://localhost:5173",
        )


def test_prod_settings_valid() -> None:
    """Production mode succeeds with proper production settings."""
    prod = Settings(
        _env_file=None,
        app_env="production",
        jwt_secret="super-secure-production-jwt-secret-key-32-chars",
        cookie_secure=True,
        cors_allowed_origins="https://app.example.com,https://dashboard.example.com",
        jwt_expire_minutes=60,
    )
    assert prod.app_env == "production"
    assert prod.cookie_secure is True
    assert prod.cors_origins == ["https://app.example.com", "https://dashboard.example.com"]


def test_groq_chat_model_default_is_gpt_oss_120b() -> None:
    """F-15: Model configuration default must be verified Groq production model openai/gpt-oss-120b."""
    s = Settings(_env_file=None)
    assert s.groq_chat_model == "openai/gpt-oss-120b"


def test_invalid_samesite_rejected() -> None:
    """Settings must reject unsupported COOKIE_SAMESITE values."""
    with pytest.raises(ValidationError, match="Invalid COOKIE_SAMESITE"):
        Settings(_env_file=None, cookie_samesite="invalid_mode")


def test_samesite_none_requires_secure_cookie() -> None:
    """Settings must reject COOKIE_SAMESITE=none if COOKIE_SECURE is False."""
    with pytest.raises(ValidationError, match="COOKIE_SECURE must be True when COOKIE_SAMESITE is 'none'"):
        Settings(_env_file=None, cookie_samesite="none", cookie_secure=False)


def test_invalid_pool_size_rejected() -> None:
    """Settings must reject non-positive DB_POOL_SIZE."""
    with pytest.raises(ValidationError, match="DB_POOL_SIZE must be greater than 0"):
        Settings(_env_file=None, db_pool_size=0)



def test_groq_chat_model_can_be_overridden_without_silent_remap() -> None:
    """F-15: Supported Groq models can be configured cleanly without silent model remapping."""
    s = Settings(_env_file=None, groq_chat_model="llama-3.3-70b-versatile")
    assert s.groq_chat_model == "llama-3.3-70b-versatile"

    with pytest.raises(ValidationError, match="not a supported Groq chat model"):
        Settings(_env_file=None, groq_chat_model="gemini-3.8-flash")


def test_is_production_property_and_worker_setting() -> None:
    """P0.1 & P0.2: is_production property normalization and embedded worker flag."""
    dev = Settings(_env_file=None, app_env="development")
    assert dev.is_production is False
    assert dev.disable_embedded_sync_worker is False

    test_env = Settings(_env_file=None, app_env="test")
    assert test_env.is_production is False

    # Production valid configurations
    prod1 = Settings(
        _env_file=None,
        app_env="production",
        jwt_secret="abcdefghijklmnopqrstuvwxyz012345",
        cookie_secure=True,
        cors_allowed_origins="https://app.example.com",
    )
    assert prod1.is_production is True

    prod2 = Settings(
        _env_file=None,
        app_env=" Prod ",
        jwt_secret="a" * 32,
        cookie_secure=True,
        cors_allowed_origins="https://app.example.com",
        disable_embedded_sync_worker=True,
    )
    assert prod2.is_production is True
    assert prod2.disable_embedded_sync_worker is True

