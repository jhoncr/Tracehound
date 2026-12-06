"""Tests for Origin/Sec-Fetch-Site guard, rate limiting, SSE caps, redaction, and SPA headers."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from workbench_gateway.app import create_app
from workbench_gateway.catalog import LoadedCatalog
from workbench_gateway.config import GatewayConfig, SecurityConfig
from workbench_gateway.errors import RateLimitExceededError
from workbench_gateway.metrics import GatewayMetrics
from workbench_gateway.security import (
    STRICT_SPA_CSP,
    SSEStreamLimiter,
    extract_client_ip,
    redact_headers,
    redact_sensitive_event,
    sanitize_error_detail,
    validate_client_id,
)


@pytest.mark.asyncio
async def test_origin_null_and_cross_origin_rejected_without_wildcard_cors(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    # Even if misconfigured with "*" or "null", gateway must NEVER accept or emit them.
    base_config.security.allowed_origins = ["*", "null"]
    app = create_app(config=base_config, catalog=sample_catalog, configure_structlog=False)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url="https://workbench.corp.internal"
    ) as client:
        # Same-origin allowed
        ok_resp = await client.get(
            "/gw/catalog",
            headers={
                "Origin": "https://workbench.corp.internal",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert ok_resp.status_code == 200
        assert ok_resp.headers.get("access-control-allow-origin") != "*"
        assert ok_resp.headers.get("cache-control") == "no-store"

        # Default port normalization (:443 on https) allowed
        ok_port = await client.get(
            "/gw/catalog",
            headers={"Origin": "https://workbench.corp.internal:443"},
        )
        assert ok_port.status_code == 200

        # Origin: null explicitly REJECTED (blocks null-origin Pyodide & HTML iframes!)
        for method in ("GET", "POST", "OPTIONS"):
            null_resp = await client.request(
                method,
                "/gw/catalog",
                headers={"Origin": "null", "Sec-Fetch-Site": "cross-site"},
            )
            assert null_resp.status_code == 403
            assert null_resp.json()["code"] == "ORIGIN_REJECTED"
            assert "access-control-allow-origin" not in null_resp.headers

        # Origin: null even without Sec-Fetch-Site rejected
        null_only = await client.get("/gw/catalog", headers={"Origin": "null"})
        assert null_only.status_code == 403
        assert "access-control-allow-origin" not in null_only.headers

        # Cross-origin rejected
        evil_resp = await client.get(
            "/gw/catalog",
            headers={"Origin": "https://evil.example.com"},
        )
        assert evil_resp.status_code == 403
        assert "access-control-allow-origin" not in evil_resp.headers

        # Scheme mismatch rejected (http vs https)
        scheme_resp = await client.get(
            "/gw/catalog",
            headers={"Origin": "http://workbench.corp.internal"},
        )
        assert scheme_resp.status_code == 403

        # Sec-Fetch-Site cross-site and same-site (sibling subdomain) rejected
        for bad_sfs in ("cross-site", "same-site"):
            sfs_resp = await client.get(
                "/gw/catalog",
                headers={"Sec-Fetch-Site": bad_sfs},
            )
            assert sfs_resp.status_code == 403


@pytest.mark.asyncio
async def test_explicit_allowed_origin_permits_only_listed_origin(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    base_config.security.allowed_origins = ["https://dev-ui.corp.internal:5173"]
    app = create_app(config=base_config, catalog=sample_catalog, configure_structlog=False)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url="https://workbench.corp.internal"
    ) as client:
        allowed = await client.get(
            "/gw/catalog",
            headers={
                "Origin": "https://dev-ui.corp.internal:5173",
                "Sec-Fetch-Site": "same-site",
            },
        )
        assert allowed.status_code == 200
        assert allowed.headers.get("access-control-allow-origin") != "*"

        denied = await client.get(
            "/gw/catalog",
            headers={"Origin": "https://other.corp.internal:5173"},
        )
        assert denied.status_code == 403


def test_xff_extraction_respects_trust_flag_and_trusted_proxies() -> None:
    cfg_untrusted = SecurityConfig(trust_x_forwarded_for=False, trusted_proxies=["10.0.0.0/8"])
    assert (
        extract_client_ip({"x-forwarded-for": "203.0.113.5"}, "10.0.0.2", cfg_untrusted)
        == "10.0.0.2"
    )

    cfg_trusted = SecurityConfig(trust_x_forwarded_for=True, trusted_proxies=["10.0.0.0/8"])
    # Untrusted direct peer cannot spoof XFF
    assert (
        extract_client_ip({"x-forwarded-for": "1.2.3.4"}, "198.51.100.9", cfg_trusted)
        == "198.51.100.9"
    )
    # Trusted proxy: walks right-to-left skipping trusted hops, stopping at real client IP
    # (resists client-prepended spoofed 1.1.1.1 header!)
    assert (
        extract_client_ip(
            {"x-forwarded-for": "1.1.1.1, 198.51.100.42, 10.1.2.3"},
            "10.0.0.10",
            cfg_trusted,
        )
        == "198.51.100.42"
    )


@pytest.mark.asyncio
async def test_rate_limiter_enforces_ip_and_client_id_buckets(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
    fake_clock: Any,
) -> None:
    base_config.security.trust_x_forwarded_for = True
    base_config.security.trusted_proxies = ["127.0.0.1/32"]
    base_config.security.rate_limit_rpm_per_ip = 5
    base_config.security.rate_limit_rpm_per_client = 2

    metrics = GatewayMetrics(clock=fake_clock)
    app = create_app(
        config=base_config,
        catalog=sample_catalog,
        metrics=metrics,
        clock=fake_clock,
        configure_structlog=False,
    )
    transport = httpx.ASGITransport(app=app)
    cid_a = str(uuid.uuid4())
    cid_b = str(uuid.uuid4())

    async with httpx.AsyncClient(
        transport=transport, base_url="https://workbench.corp.internal"
    ) as client:
        # Client A gets 2 requests before hitting client_id cap
        for _ in range(2):
            r = await client.get(
                "/gw/catalog",
                headers={"X-Forwarded-For": "198.51.100.1", "X-Workbench-Client-Id": cid_a},
            )
            assert r.status_code == 200
        r3 = await client.get(
            "/gw/catalog",
            headers={"X-Forwarded-For": "198.51.100.1", "X-Workbench-Client-Id": cid_a},
        )
        assert r3.status_code == 429
        assert "retry-after" in r3.headers

        # Client B on same IP still has quota until IP cap (5 total) is exhausted
        for _ in range(2):
            r = await client.get(
                "/gw/catalog",
                headers={"X-Forwarded-For": "198.51.100.1", "X-Workbench-Client-Id": cid_b},
            )
            assert r.status_code == 200

        # 5th IP request (without client_id) succeeds; 6th hits IP cap!
        r_ip_5 = await client.get(
            "/gw/catalog", headers={"X-Forwarded-For": "198.51.100.1"}
        )
        assert r_ip_5.status_code == 200
        r_ip_6 = await client.get(
            "/gw/catalog", headers={"X-Forwarded-For": "198.51.100.1"}
        )
        assert r_ip_6.status_code == 429

        # Different IP still works
        r_other_ip = await client.get(
            "/gw/catalog", headers={"X-Forwarded-For": "198.51.100.2"}
        )
        assert r_other_ip.status_code == 200

        # Advancing clock refills tokens
        fake_clock.advance(60.0)
        r_after = await client.get(
            "/gw/catalog",
            headers={"X-Forwarded-For": "198.51.100.1", "X-Workbench-Client-Id": cid_a},
        )
        assert r_after.status_code == 200


def test_sse_stream_limiter_caps_per_client_and_per_ip() -> None:
    metrics = GatewayMetrics()
    limiter = SSEStreamLimiter(max_per_ip=3, max_per_client=2, metrics=metrics)
    cid1 = str(uuid.uuid4())
    cid2 = str(uuid.uuid4())

    l1 = limiter.acquire(client_ip="10.0.0.1", client_id=cid1, stream_type="llm")
    l2 = limiter.acquire(client_ip="10.0.0.1", client_id=cid1, stream_type="mcp")
    with pytest.raises(RateLimitExceededError) as exc_client:
        limiter.acquire(client_ip="10.0.0.1", client_id=cid1, stream_type="mcp")
    assert exc_client.value.scope == "sse_client"

    l3 = limiter.acquire(client_ip="10.0.0.1", client_id=cid2, stream_type="llm")
    with pytest.raises(RateLimitExceededError) as exc_ip:
        limiter.acquire(client_ip="10.0.0.1", client_id=cid2, stream_type="llm")
    assert exc_ip.value.scope == "sse_ip"

    # Idempotent release restores capacity
    l1.release()
    l1.release()
    assert limiter.active_count_for_ip("10.0.0.1") == 2
    assert limiter.active_count_for_client(cid1) == 1
    l2.release()
    l3.release()
    assert limiter.active_count_for_ip("10.0.0.1") == 0


def test_header_redaction_and_client_id_validation() -> None:
    raw = {
        "Authorization": "Bearer super-secret-llm-key",
        "X-MCP-Authorization": "Bearer mcp-secret-key",
        "X-Search-Authorization": "Bearer search-secret-key",
        "X-Workbench-Client-Id": "550e8400-e29b-41d4-a716-446655440000",
        "Content-Type": "application/json",
    }
    redacted = redact_headers(raw)
    assert "Authorization" not in redacted
    assert "X-MCP-Authorization" not in redacted
    assert "X-Search-Authorization" not in redacted
    assert redacted["Content-Type"] == "application/json"

    event = {
        "event": "proxy_failed",
        "authorization": "Bearer leaked-1",
        "x-mcp-authorization": "Bearer leaked-2",
        "x_search_authorization": "Bearer leaked-3",
        "detail": "Upstream rejected Bearer leaked-inline-4 token",
        "nested": {"api_key": "secret-5", "safe": "ok"},
    }
    cleaned_event = redact_sensitive_event(None, "warning", event)
    serialized = str(cleaned_event)
    for leaked in ("leaked-1", "leaked-2", "leaked-3", "leaked-inline-4", "secret-5"):
        assert leaked not in serialized
    assert cleaned_event["nested"] == {"safe": "ok"}

    err = sanitize_error_detail(
        "Failed with Bearer tok_abc123 and raw tok_raw999",
        secrets=("Bearer tok_abc123", "tok_raw999"),
    )
    assert "tok_abc123" not in err
    assert "tok_raw999" not in err

    valid_uuid = str(uuid.uuid4())
    assert validate_client_id(valid_uuid.upper()) == valid_uuid
    assert validate_client_id("not-a-uuid") is None
    assert validate_client_id("550e8400e29b41d4a716446655440000") is None  # non-canonical
    assert validate_client_id(None) is None


@pytest.mark.asyncio
async def test_spa_security_headers_csp_pyodide_sandbox_and_cache_rules(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    app = create_app(config=base_config, catalog=sample_catalog, configure_structlog=False)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url="https://workbench.corp.internal"
    ) as client:
        # Root SPA HTML
        root_resp = await client.get("/")
        assert root_resp.status_code == 200
        assert "AI Workbench" in root_resp.text
        assert root_resp.headers["content-security-policy"] == STRICT_SPA_CSP
        assert root_resp.headers["x-frame-options"] == "DENY"
        assert root_resp.headers["x-content-type-options"] == "nosniff"
        assert root_resp.headers["referrer-policy"] == "no-referrer"
        assert "x-request-id" in root_resp.headers

        # Client-side route falls back to index.html with strict SPA CSP
        spa_route = await client.get("/rooms/incident-123")
        assert spa_route.status_code == 200
        assert "AI Workbench" in spa_route.text
        assert spa_route.headers["content-security-policy"] == STRICT_SPA_CSP
        assert spa_route.headers["x-frame-options"] == "DENY"

        # /pyodide-sandbox.html allows same-origin framing ONLY here with restricted CSP
        sandbox_resp = await client.get("/pyodide-sandbox.html")
        assert sandbox_resp.status_code == 200
        assert "Pyodide Null-Origin Sandbox" in sandbox_resp.text
        assert sandbox_resp.headers["x-frame-options"] != "DENY"
        assert sandbox_resp.headers["x-frame-options"] == "SAMEORIGIN"
        sandbox_csp = sandbox_resp.headers["content-security-policy"]
        assert "frame-ancestors 'self'" in sandbox_csp
        assert "connect-src /assets/pyodide/ https://workbench.corp.internal/assets/pyodide/;" in sandbox_csp
        assert "connect-src 'self'" not in sandbox_csp
        assert "/assets/pyodide/" in sandbox_csp
        assert "'wasm-unsafe-eval'" in sandbox_csp

        # /assets/* gets immutable long-term cache header (and no ACAO on regular JS assets)
        asset_resp = await client.get("/assets/main.123456.js")
        assert asset_resp.status_code == 200
        assert asset_resp.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert asset_resp.headers["x-frame-options"] == "DENY"
        assert "access-control-allow-origin" not in asset_resp.headers

        # Static Pyodide WASM/JS under /assets/pyodide/* allows null-origin iframe fetches
        # (never emitted on /gw/* or regular routes)
        pyodide_dir = Path(base_config.server.static_dir) / "assets" / "pyodide"
        pyodide_dir.mkdir(parents=True, exist_ok=True)
        (pyodide_dir / "pyodide.js").write_text("// pyodide stub", encoding="utf-8")
        py_asset = await client.get("/assets/pyodide/pyodide.js", headers={"Origin": "null"})
        assert py_asset.status_code == 200
        assert py_asset.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert py_asset.headers.get("access-control-allow-origin") == "*"
        assert py_asset.headers.get("cross-origin-resource-policy") == "cross-origin"

        # Missing /assets/* returns 404 (not index.html) and is not cached immutable
        missing_asset = await client.get("/assets/missing.js")
        assert missing_asset.status_code == 404
        assert "immutable" not in missing_asset.headers.get("cache-control", "")

        # Unknown /gw/* returns 404 JSON (never index.html) with no-store
        unknown_gw = await client.get("/gw/does-not-exist")
        assert unknown_gw.status_code == 404
        assert unknown_gw.headers["cache-control"] == "no-store"
        assert unknown_gw.json()["code"] == "NOT_FOUND"

        # Static path traversal returns 404
        traversal = await client.get("/..%2f..%2fetc/passwd")
        assert traversal.status_code == 404
