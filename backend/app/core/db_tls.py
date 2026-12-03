"""TLS rules for managed cloud PostgreSQL connection URLs (SEC-06).

Kept free of app imports so both ``app.core.config`` (validation) and ``app.core.database``
(URL normalization) can use it without a circular import.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

# Hostname suffixes of managed Postgres services reachable over the public internet.
MANAGED_POSTGRES_HOST_SUFFIXES: tuple[str, ...] = (
    "supabase.co",
    "supabase.com",
    "postgres.database.azure.com",
    "rds.amazonaws.com",
    "neon.tech",
)

# libpq modes that can silently fall back to, or explicitly use, a plaintext connection.
INSECURE_SSLMODES: frozenset[str] = frozenset({"disable", "allow"})


def _hostname(url: str) -> str:
    try:
        return (urlsplit(url.strip()).hostname or "").lower()
    except ValueError:
        return ""


def is_managed_cloud_postgres(url: str) -> bool:
    """True when the URL's host is a managed cloud Postgres service."""
    host = _hostname(url)
    return any(host == suffix or host.endswith("." + suffix) for suffix in MANAGED_POSTGRES_HOST_SUFFIXES)


def sslmode_of(url: str) -> str | None:
    """The ``sslmode`` query parameter (lower-cased), or None when absent."""
    try:
        values = parse_qs(urlsplit(url.strip()).query).get("sslmode")
    except ValueError:
        return None
    return values[-1].strip().lower() if values else None
