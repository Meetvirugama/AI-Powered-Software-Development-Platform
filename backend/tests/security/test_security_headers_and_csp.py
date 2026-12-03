"""Security Test: Security Headers and CSP (TST-18 / ISS-021 / OPT-12).

Verifies that security headers (nosniff, DENY, Referrer-Policy, Content-Security-Policy, HSTS)
are enforced across the FastAPI backend and Vercel SPA configuration.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.main import app
from fastapi.testclient import TestClient


def test_tst18_api_security_headers_present() -> None:
    """Every HTTP response from the API must include security headers including CSP."""
    client = TestClient(app)
    resp = client.get("/health/live")
    assert resp.status_code == 200
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Frame-Options") == "DENY"
    assert resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    csp = resp.headers.get("Content-Security-Policy", "")
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp


def test_tst18_hsts_header_on_https_request() -> None:
    """HTTPS requests must include Strict-Transport-Security."""
    client = TestClient(app, base_url="https://testserver")
    resp = client.get("/health/live")
    assert resp.status_code == 200
    assert "max-age=" in resp.headers.get("Strict-Transport-Security", "")


def test_tst18_spa_vercel_json_security_headers_and_csp() -> None:
    """Vercel configurations for SPA must define security headers and CSP."""
    repo_root = Path(__file__).resolve().parents[3]
    for config_path in [repo_root / "vercel.json", repo_root / "frontend" / "vercel.json"]:
        assert config_path.is_file(), f"{config_path} must exist"
        data = json.loads(config_path.read_text())
        headers_section = data.get("headers", [])
        assert headers_section, f"{config_path} missing headers block"
        headers_map = {h["key"]: h["value"] for item in headers_section for h in item.get("headers", [])}
        assert headers_map.get("X-Content-Type-Options") == "nosniff"
        assert headers_map.get("X-Frame-Options") == "DENY"
        assert headers_map.get("Referrer-Policy") == "strict-origin-when-cross-origin"
        csp = headers_map.get("Content-Security-Policy", "")
        assert "default-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp


def _vercel_headers(config_path: Path) -> dict[str, str]:
    data = json.loads(config_path.read_text(encoding="utf-8"))
    return {h["key"]: h["value"] for item in data.get("headers", []) for h in item.get("headers", [])}


def _csp_directives(csp: str) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    for part in csp.split(";"):
        tokens = part.split()
        if tokens:
            directives[tokens[0]] = tokens[1:]
    return directives


def test_sec01_vercel_configs_harden_csp_and_add_transport_headers() -> None:
    """SEC-01: both Vercel configs carry identical hardened headers so they cannot drift."""
    repo_root = Path(__file__).resolve().parents[3]
    root_headers = _vercel_headers(repo_root / "vercel.json")
    frontend_headers = _vercel_headers(repo_root / "frontend" / "vercel.json")
    assert root_headers == frontend_headers, "vercel.json and frontend/vercel.json security headers must match"

    assert root_headers.get("Strict-Transport-Security") == "max-age=31536000; includeSubDomains"
    assert root_headers.get("Permissions-Policy") == "camera=(), microphone=(), geolocation=()"

    csp = _csp_directives(root_headers["Content-Security-Policy"])
    assert csp["script-src"] == ["'self'"], "inline or remote scripts must not be allowed"
    assert csp["object-src"] == ["'none'"]
    assert csp["base-uri"] == ["'self'"]
    # Fonts are self-hosted via @fontsource (bundled; small subsets are inlined as data: URLs),
    # so no third-party font or stylesheet origin is allowed.
    assert csp["font-src"] == ["'self'", "data:"]
    assert not any("fonts.googleapis.com" in s or "fonts.gstatic.com" in s for s in csp.get("style-src", []))
    assert "'self'" in csp["connect-src"]


def test_sec01_index_html_has_no_inline_scripts() -> None:
    """SEC-01: every <script> in index.html must load from a same-origin src (CSP script-src 'self')."""
    import re

    repo_root = Path(__file__).resolve().parents[3]
    html = (repo_root / "frontend" / "index.html").read_text(encoding="utf-8")
    script_tags = re.findall(r"<script\b([^>]*)>(.*?)</script>", html, flags=re.S | re.I)
    assert script_tags, "index.html should load the app entry script"
    for attrs, body in script_tags:
        assert "src=" in attrs, f"inline <script> found in index.html: {body.strip()[:80]!r}"
        assert not body.strip(), "script tags with src must not also carry inline code"
    assert (repo_root / "frontend" / "public" / "theme-init.js").is_file()
