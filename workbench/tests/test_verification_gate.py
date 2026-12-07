"""TRD §8.1 Mandatory Automated Verification Gate for workbench-gateway.

Explicitly verifies every gateway security, isolation, redaction, CORS/CORP,
and search-decoupling invariant required for release sign-off:
1. SSRF blocking on /gw/mcp/proxy: 127.0.0.1, ::ffff:127.0.0.1, 169.254.169.254,
   DNS rebinding, HTTP redirects, and non-allowlisted ports.
2. Same-origin & `Origin: null` guard across EVERY `/gw/*` route.
3. Zero `Authorization` / `X-MCP-Authorization` / `X-Search-Authorization` logging
   or leaking across structured logs, error responses, and `/metrics`.
4. `/assets/pyodide/*` GET/HEAD/OPTIONS CORS + CORP + immutable caching vs strict
   isolation (zero ACAO) on `/gw/*`, `/health/*`, `/metrics`, and SPA HTML.
5. `search.provider: none` complete decoupling.
"""

from __future__ import annotations

import ssl
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import httpcore
import httpx
import pytest
import structlog

from workbench_gateway.app import create_app
from workbench_gateway.catalog import LoadedCatalog, load_catalog
from workbench_gateway.config import GatewayConfig
from workbench_gateway.metrics import GatewayMetrics
from workbench_gateway.security import redact_sensitive_event
from workbench_gateway.ssrf import build_ssrf_guarded_httpx_client

WORKBENCH_ROOT = Path(__file__).resolve().parent.parent


class _GateStream(httpcore.AsyncNetworkStream):
    def __init__(self, response_bytes: bytes) -> None:
        self._buf = bytearray(response_bytes)
        self.tls_server_hostname: str | None = None

    async def read(
        self,
        max_bytes: int,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> bytes:
        del timeout
        if not self._buf:
            return b""
        take = min(max_bytes, len(self._buf))
        chunk = bytes(self._buf[:take])
        del self._buf[:take]
        return chunk

    async def write(
        self,
        buffer: bytes,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> None:
        del buffer, timeout

    async def aclose(self) -> None:
        return None

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> httpcore.AsyncNetworkStream:
        del ssl_context, timeout
        self.tls_server_hostname = server_hostname
        return self

    def get_extra_info(self, info: str) -> Any:
        del info
        return None


class _GateNetworkBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, response_bytes: bytes) -> None:
        self._response_bytes = response_bytes
        self.tcp_connects: list[tuple[str, int]] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        del timeout, local_address, socket_options
        self.tcp_connects.append((host, port))
        return _GateStream(self._response_bytes)

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise AssertionError(f"Unix socket must never be dialed: {path}")

    async def sleep(self, seconds: float) -> None:
        del seconds


@pytest.mark.asyncio
async def test_gate_ssrf_blocks_loopback_mapped_v6_metadata_rebinding_redirects_and_ports(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    """TRD §8.1 Gate #3a: /gw/mcp/proxy blocks every mandatory SSRF vector."""
    base_config.mcp.allow_custom_urls = True
    metrics = GatewayMetrics()

    dns_map: dict[str, list[str]] = {
        "loopback.corp.internal": ["127.0.0.1"],
        "v6mapped.corp.internal": ["::ffff:127.0.0.1"],
        "metadata.corp.internal": ["169.254.169.254"],
        "redirect.corp.internal": ["10.20.30.40"],
    }
    redirect_http = (
        b"HTTP/1.1 302 Found\r\n"
        b"Location: http://169.254.169.254/latest/meta-data/\r\n"
        b"Content-Length: 0\r\n"
        b"\r\n"
    )
    redirect_backend = _GateNetworkBackend(redirect_http)
    ssrf_client = build_ssrf_guarded_httpx_client(
        base_config.mcp,
        resolver=lambda host, _port: dns_map.get(host, ["127.0.0.1"]),
        network_backend=redirect_backend,
        metrics=metrics,
    )

    app = create_app(
        config=base_config,
        catalog=sample_catalog,
        mcp_proxy_client=ssrf_client,
        metrics=metrics,
        configure_structlog=False,
    )

    same_origin = {
        "Origin": "https://workbench.corp.internal",
        "Sec-Fetch-Site": "same-origin",
    }

    blocked_targets = [
        # Raw IP literals: loopback, IPv4-mapped IPv6, cloud metadata
        "https://127.0.0.1/mcp",
        "https://[::ffff:127.0.0.1]/mcp",
        "https://169.254.169.254/latest/meta-data/",
        # Non-allowlisted ports (default allowed_ports=[443])
        "https://svc.corp.internal:8443/mcp",
        "https://svc.corp.internal:80/mcp",
        "https://svc.corp.internal:6379/mcp",
        # Allowlisted hostnames resolving to loopback, ::ffff:127.0.0.1, or metadata
        "https://loopback.corp.internal/mcp",
        "https://v6mapped.corp.internal/mcp",
        "https://metadata.corp.internal/mcp",
        # HTTP 302 redirect to metadata service
        "https://redirect.corp.internal/mcp",
    ]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://workbench.corp.internal",
    ) as client:
        for target in blocked_targets:
            resp = await client.post(
                "/gw/mcp/proxy",
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={**same_origin, "X-MCP-Target-Url": target},
            )
            assert resp.status_code == 403, f"Expected 403 SSRF_BLOCKED for {target}, got {resp.status_code}"
            assert resp.json()["code"] == "SSRF_BLOCKED"

    await ssrf_client.aclose()

    # Verify DNS rebinding immunity: resolver returns safe corp IP first, then 127.0.0.1;
    # pinned backend resolves ONCE per connection and connects strictly to validated IP!
    rebind_calls = 0

    def rebinding_resolver(_host: str, _port: int) -> list[str]:
        nonlocal rebind_calls
        rebind_calls += 1
        return ["10.20.30.40"] if rebind_calls == 1 else ["127.0.0.1"]

    ok_payload = b'{"jsonrpc":"2.0","id":1,"ok":true}'
    ok_http = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/json\r\n"
        + f"Content-Length: {len(ok_payload)}\r\n\r\n".encode("ascii")
        + ok_payload
    )
    rebind_backend = _GateNetworkBackend(ok_http)
    rebind_client = build_ssrf_guarded_httpx_client(
        base_config.mcp,
        resolver=rebinding_resolver,
        network_backend=rebind_backend,
        metrics=metrics,
    )
    app_rebind = create_app(
        config=base_config,
        catalog=sample_catalog,
        mcp_proxy_client=rebind_client,
        metrics=metrics,
        configure_structlog=False,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_rebind),
        base_url="https://workbench.corp.internal",
    ) as client:
        r1 = await client.post(
            "/gw/mcp/proxy",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={**same_origin, "X-MCP-Target-Url": "https://rebind.corp.internal/mcp"},
        )
        assert r1.status_code == 200
        assert rebind_calls == 1
        assert rebind_backend.tcp_connects == [("10.20.30.40", 443)]

    await rebind_client.aclose()


@pytest.mark.asyncio
async def test_gate_origin_and_origin_null_rejected_across_all_gw_routes(
    base_config: GatewayConfig,
) -> None:
    """TRD §8.1 Gate #3b: Every /gw/* endpoint rejects Origin: null, cross-origin, and cross-site."""
    real_catalog = load_catalog(WORKBENCH_ROOT / "config" / "catalog.yaml")
    app = create_app(config=base_config, catalog=real_catalog, configure_structlog=False)

    gw_endpoints: list[tuple[str, str, dict[str, Any] | None]] = [
        ("GET", "/gw/catalog", None),
        ("GET", "/gw/catalog/skills/data-analysis-python/SKILL.md", None),
        ("GET", "/gw/catalog/skills/data-analysis-python/references/checklist.md", None),
        ("GET", "/gw/search/capabilities", None),
        ("POST", "/gw/search/query", {"query": "test"}),
        ("GET", "/gw/search/documents/jira:ENG-1", None),
        ("POST", "/gw/search/answer", {"query": "test"}),
        ("POST", "/gw/search/feedback", {"query": "test", "signal": "positive"}),
        ("GET", "/gw/llm/v1/models", None),
        ("POST", "/gw/llm/v1/chat/completions", {"model": "qwen", "messages": []}),
        ("POST", "/gw/mcp/catalog/corp-jira-readonly", {"jsonrpc": "2.0", "id": 1, "method": "ping"}),
        ("POST", "/gw/mcp/proxy", {"jsonrpc": "2.0", "id": 1, "method": "ping"}),
    ]

    forbidden_header_sets = [
        {"Origin": "null"},
        {"Origin": "null", "Sec-Fetch-Site": "cross-site"},
        {"Origin": "https://attacker.evil.example"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://workbench.corp.internal",
    ) as client:
        for method, path, body in gw_endpoints:
            for bad_headers in forbidden_header_sets:
                resp = await client.request(method, path, json=body, headers=bad_headers)
                assert resp.status_code == 403, (
                    f"Expected 403 for {method} {path} with {bad_headers}, got {resp.status_code}"
                )
                assert resp.json()["code"] == "ORIGIN_REJECTED"
                assert "access-control-allow-origin" not in resp.headers


@pytest.mark.asyncio
async def test_gate_zero_authorization_logging_or_metric_leaks(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    """TRD §8.1 Gate #3c: Authorization tokens never appear in logs, error responses, or /metrics."""
    captured_events: list[dict[str, Any]] = []

    def capture_processor(
        _logger: Any,
        _method_name: str,
        event_dict: dict[str, Any],
    ) -> dict[str, Any]:
        captured_events.append(dict(event_dict))
        raise structlog.DropEvent

    previous_config = structlog.get_config()
    structlog.configure(
        processors=[
            redact_sensitive_event,
            capture_processor,
        ],
        cache_logger_on_first_use=False,
    )

    llm_secret = "sk-gate-llm-secret-99887766"
    mcp_secret = "mcp-gate-secret-55443322"
    search_secret = "search-gate-secret-11223344"

    def echo_error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"error": f"Rejected header: {request.headers.get('authorization', '')}"},
        )

    mock_llm = httpx.AsyncClient(transport=httpx.MockTransport(echo_error_handler))
    mock_mcp = httpx.AsyncClient(transport=httpx.MockTransport(echo_error_handler))
    try:
        app = create_app(
            config=base_config,
            catalog=sample_catalog,
            llm_client=mock_llm,
            mcp_catalog_client=mock_mcp,
            configure_structlog=False,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://workbench.corp.internal",
        ) as client:
            # 1) Origin-rejected request carrying all three credential headers (emits warning log!)
            r_origin = await client.get(
                "/gw/catalog",
                headers={
                    "Origin": "null",
                    "Authorization": f"Bearer {llm_secret}",
                    "X-MCP-Authorization": f"Bearer {mcp_secret}",
                    "X-Search-Authorization": f"Bearer {search_secret}",
                },
            )
            assert r_origin.status_code == 403

            # 2) Upstream LLM 401 echoing caller Authorization
            r_llm = await client.get(
                "/gw/llm/v1/models",
                headers={"Authorization": f"Bearer {llm_secret}"},
            )
            assert r_llm.status_code == 401
            assert llm_secret not in r_llm.text

            # 3) Upstream MCP 401 echoing caller X-MCP-Authorization
            r_mcp = await client.post(
                "/gw/mcp/catalog/corp-jira",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers={"X-MCP-Authorization": f"Bearer {mcp_secret}"},
            )
            assert r_mcp.status_code == 401
            assert mcp_secret not in r_mcp.text

            # 4) Explicit direct log attempt with sensitive keys & inline Bearer token is redacted
            structlog.get_logger("gate_test").warning(
                "synthetic_auth_log_check",
                authorization=f"Bearer {llm_secret}",
                x_mcp_authorization=f"Bearer {mcp_secret}",
                x_search_authorization=f"Bearer {search_secret}",
                detail=f"Failed with Bearer {llm_secret}",
            )

            # 5) Check /metrics never leaks any credentials
            m_resp = await client.get("/metrics")
            assert m_resp.status_code == 200
            for secret in (llm_secret, mcp_secret, search_secret):
                assert secret not in m_resp.text

        serialized_logs = repr(captured_events)
        assert captured_events, "Expected at least one captured log event"
        for secret in (llm_secret, mcp_secret, search_secret):
            assert secret not in serialized_logs
    finally:
        await mock_llm.aclose()
        await mock_mcp.aclose()
        structlog.configure(**previous_config)


@pytest.mark.asyncio
async def test_gate_pyodide_cors_corp_get_head_options_vs_strict_gateway_isolation(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    """TRD §8.1 Gate #2: /assets/pyodide/* allows null-origin GET/HEAD/OPTIONS; all other routes emit zero ACAO."""
    app = create_app(config=base_config, catalog=sample_catalog, configure_structlog=False)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://workbench.corp.internal",
    ) as client:
        # 1) GET, HEAD, and OPTIONS on /assets/pyodide/* emit ACAO: *, CORP: cross-origin, immutable cache
        for method in ("GET", "HEAD", "OPTIONS"):
            resp = await client.request(
                method,
                "/assets/pyodide/pyodide.js",
                headers={"Origin": "null"},
            )
            expected_status = 204 if method == "OPTIONS" else 200
            assert resp.status_code == expected_status, (
                f"Expected {expected_status} for {method} /assets/pyodide/pyodide.js, got {resp.status_code}"
            )
            assert resp.headers.get("access-control-allow-origin") == "*"
            assert resp.headers.get("cross-origin-resource-policy") == "cross-origin"
            assert resp.headers.get("cache-control") == "public, max-age=31536000, immutable"
            if method == "HEAD":
                assert resp.content == b""
            elif method == "OPTIONS":
                allow_methods = resp.headers.get("access-control-allow-methods", "")
                assert "GET" in allow_methods and "HEAD" in allow_methods and "OPTIONS" in allow_methods

        # 2) Missing or traversal under /assets/pyodide/* returns 404 with NO ACAO
        for bad_asset in (
            "/assets/pyodide/missing.wasm",
            "/assets/pyodide/..%2fmain.123456.js",
            "/assets/pyodide/..%2f..%2findex.html",
        ):
            r_bad = await client.get(bad_asset, headers={"Origin": "null"})
            assert r_bad.status_code == 404
            assert "access-control-allow-origin" not in r_bad.headers

        # 3) NEVER emit ACAO on /gw/*, /health/*, /metrics, SPA HTML, sandbox HTML, or regular /assets/*
        isolated_paths = [
            "/gw/catalog",
            "/gw/search/capabilities",
            "/health/live",
            "/health/ready",
            "/metrics",
            "/",
            "/rooms/incident-42",
            "/pyodide-sandbox.html",
            "/assets/main.123456.js",
        ]
        for path in isolated_paths:
            r_iso = await client.get(path)
            assert r_iso.status_code == 200, f"Expected 200 for {path}, got {r_iso.status_code}"
            assert "access-control-allow-origin" not in r_iso.headers, (
                f"Forbidden ACAO header emitted on {path}: {r_iso.headers}"
            )

        # 4) /pyodide-sandbox.html CSP confines network access strictly to /assets/pyodide/
        sandbox_resp = await client.get("/pyodide-sandbox.html")
        csp = sandbox_resp.headers["content-security-policy"]
        assert "connect-src /assets/pyodide/ https://workbench.corp.internal/assets/pyodide/;" in csp
        assert "/gw/" not in csp
        assert "connect-src 'self'" not in csp


@pytest.mark.asyncio
async def test_gate_search_provider_none_decoupling(
    base_config: GatewayConfig,
) -> None:
    """TRD §8.1 Gate #5: search.provider=none boots cleanly with zero search backend dependency."""
    base_config.search.provider = "none"
    # Even with an unreachable search base_url, provider=none must never attempt network calls
    base_config.search.base_url = "http://192.0.2.1:9"
    real_catalog = load_catalog(WORKBENCH_ROOT / "config" / "catalog.yaml")
    app = create_app(config=base_config, catalog=real_catalog, configure_structlog=False)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://workbench.corp.internal",
    ) as client:
        assert (await client.get("/health/live")).json() == {"status": "ok"}

        ready = await client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {
            "status": "ready",
            "search_provider": "none",
            "search_reachable": None,
        }

        caps = await client.get("/gw/search/capabilities")
        assert caps.status_code == 200
        assert caps.json() == {
            "enabled": False,
            "provider": "none",
            "display_name": base_config.search.display_name,
            "requires_user_token": False,
            "supports_answer": False,
            "supports_feedback": False,
            "sources": [],
        }

        q_resp = await client.post("/gw/search/query", json={"query": "outage"})
        assert q_resp.status_code == 200
        assert q_resp.json()["results"] == []
        assert q_resp.json()["total_returned"] == 0

        assert (await client.get("/gw/search/documents/jira:ENG-1")).status_code == 501
        assert (await client.post("/gw/search/answer", json={"query": "outage"})).status_code == 501
        fb = await client.post(
            "/gw/search/feedback", json={"query": "outage", "signal": "helpful"}
        )
        assert fb.status_code == 202
        assert fb.json() == {"status": "ignored"}

        # Catalog, org skills, and SPA remain 100% operational
        assert (await client.get("/gw/catalog")).status_code == 200
        assert (
            await client.get("/gw/catalog/skills/data-analysis-python/scripts/summarize_csv.py")
        ).status_code == 200
        assert (await client.get("/")).status_code == 200
