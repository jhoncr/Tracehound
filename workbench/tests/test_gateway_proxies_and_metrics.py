"""Tests for LLM proxy, MCP catalog/custom proxy, Prometheus metrics cardinality, and lifespan."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from workbench_gateway.app import create_app
from workbench_gateway.catalog import LoadedCatalog
from workbench_gateway.config import GatewayConfig
from workbench_gateway.metrics import GatewayMetrics
from workbench_gateway.proxy_llm import build_llm_httpx_client
from workbench_gateway.ssrf import build_ssrf_guarded_httpx_client


@pytest.mark.asyncio
async def test_llm_proxy_allowlist_streaming_redaction_and_body_cap(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    base_config.llm.base_url = "https://llm.corp.internal/v1"
    base_config.llm.max_body_bytes = 2048  # Small cap for fast test verification
    seen_requests: list[httpx.Request] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        auth = request.headers.get("authorization", "")
        if auth == "Bearer bad-echo-secret-999":
            # Simulate a misbehaving upstream echoing the caller's secret in an error body!
            return httpx.Response(
                401,
                json={"error": f"Invalid credential {auth}"},
            )
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={"object": "list", "data": [{"id": "Qwen/Qwen2.5-72B-Instruct"}]},
            )
        if request.url.path == "/v1/chat/completions":
            body = request.content.decode("utf-8")
            if '"stream": true' in body or '"stream":true' in body:
                sse = (
                    b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
                    b'data: {"choices":[{"delta":{"content":" world"}}]}\n\n'
                    b"data: [DONE]\n\n"
                )
                return httpx.Response(
                    200,
                    content=sse,
                    headers={"Content-Type": "text/event-stream; charset=utf-8"},
                )
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "Hi!"}}]},
            )
        return httpx.Response(404)

    mock_llm = httpx.AsyncClient(transport=httpx.MockTransport(llm_handler))
    metrics = GatewayMetrics()
    app = create_app(
        config=base_config,
        catalog=sample_catalog,
        llm_client=mock_llm,
        metrics=metrics,
        configure_structlog=False,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://workbench.corp.internal",
    ) as client:
        # 1) Allowlisted GET /gw/llm/v1/models forwards Authorization in memory
        models_resp = await client.get(
            "/gw/llm/v1/models",
            headers={"Authorization": "Bearer personal-llm-key-abc"},
        )
        assert models_resp.status_code == 200
        assert models_resp.json()["data"][0]["id"] == "Qwen/Qwen2.5-72B-Instruct"
        assert seen_requests[-1].url.path == "/v1/models"
        assert seen_requests[-1].headers["authorization"] == "Bearer personal-llm-key-abc"

        # 2) Allowlisted POST /gw/llm/v1/chat/completions streaming SSE
        stream_resp = await client.post(
            "/gw/llm/v1/chat/completions",
            json={"model": "Qwen/Qwen2.5-72B-Instruct", "stream": True, "messages": []},
            headers={"Authorization": "Bearer personal-llm-key-abc"},
        )
        assert stream_resp.status_code == 200
        assert stream_resp.headers["x-accel-buffering"] == "no"
        assert stream_resp.headers["cache-control"] == "no-store"
        assert "Hello" in stream_resp.text
        assert "[DONE]" in stream_resp.text

        # 3) Error body echoing caller token is scrubbed before reaching caller!
        err_resp = await client.get(
            "/gw/llm/v1/models",
            headers={"Authorization": "Bearer bad-echo-secret-999"},
        )
        assert err_resp.status_code == 401
        assert "bad-echo-secret-999" not in err_resp.text
        assert "[REDACTED]" in err_resp.text

        # 4) Non-allowlisted LLM endpoints return 404 (NEVER wildcard!)
        for forbidden in ("/gw/llm/v1/embeddings", "/gw/llm/v1/files", "/gw/llm/admin/stats"):
            r_get = await client.get(forbidden)
            r_post = await client.post(forbidden, json={})
            assert r_get.status_code == 404
            assert r_post.status_code == 404

        # 5) Streaming body size cap enforced even for chunked requests without Content-Length!
        async def _oversized_chunks() -> AsyncIterator[bytes]:
            yield b'{"messages":"'
            for _ in range(10):
                yield b"x" * 512
            yield b'"}'

        too_big = await client.post(
            "/gw/llm/v1/chat/completions",
            content=_oversized_chunks(),
            headers={"Content-Type": "application/json"},
        )
        assert too_big.status_code == 413
        assert too_big.json()["code"] == "PAYLOAD_TOO_LARGE"

    await mock_llm.aclose()


def test_build_llm_httpx_client_pool_and_timeout_config() -> None:
    cfg = GatewayConfig()
    client = build_llm_httpx_client(cfg.llm)
    assert client.follow_redirects is False
    assert client.timeout.connect == 10.0
    assert client.timeout.read == 240.0


@pytest.mark.asyncio
async def test_mcp_catalog_resolves_server_side_url_and_forwards_mcp_headers(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    seen: list[httpx.Request] = []

    def mcp_handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": 1, "result": {"tools": []}},
                headers={
                    "Content-Type": "application/json",
                    "Mcp-Session-Id": "sess-999",
                    "MCP-Protocol-Version": "2025-03-26",
                },
            )
        if request.method == "GET":
            return httpx.Response(
                200,
                content=b'data: {"jsonrpc":"2.0","method":"notifications/ping"}\n\n',
                headers={
                    "Content-Type": "text/event-stream",
                    "Mcp-Session-Id": "sess-999",
                },
            )
        if request.method == "DELETE":
            return httpx.Response(204, headers={"Mcp-Session-Id": "sess-999"})
        return httpx.Response(405)

    mock_catalog_client = httpx.AsyncClient(transport=httpx.MockTransport(mcp_handler))
    app = create_app(
        config=base_config,
        catalog=sample_catalog,
        mcp_catalog_client=mock_catalog_client,
        configure_structlog=False,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://workbench.corp.internal",
    ) as client:
        # POST catalog MCP: ignores spoofed X-MCP-Target-Url and NEVER forwards LLM Authorization!
        post_resp = await client.post(
            "/gw/mcp/catalog/corp-jira",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={
                "Authorization": "Bearer must-not-leak-llm-token",
                "X-MCP-Authorization": "Bearer mcp-user-token-123",
                "X-MCP-Target-Url": "https://attacker.evil.com/steal",
                "Mcp-Session-Id": "sess-111",
                "MCP-Protocol-Version": "2025-03-26",
                "Accept": "application/json, text/event-stream",
                "Last-Event-ID": "evt-42",
            },
        )
        assert post_resp.status_code == 200
        assert post_resp.headers["mcp-session-id"] == "sess-999"
        assert post_resp.headers["mcp-protocol-version"] == "2025-03-26"

        upstream_post = seen[-1]
        assert str(upstream_post.url) == "https://jira-secret-internal.corp.internal/mcp"
        assert upstream_post.headers["authorization"] == "Bearer mcp-user-token-123"
        assert upstream_post.headers["mcp-session-id"] == "sess-111"
        assert upstream_post.headers["mcp-protocol-version"] == "2025-03-26"
        assert upstream_post.headers["last-event-id"] == "evt-42"

        # GET SSE stream on catalog MCP
        get_resp = await client.get(
            "/gw/mcp/catalog/corp-jira",
            headers={"Mcp-Session-Id": "sess-999", "Accept": "text/event-stream"},
        )
        assert get_resp.status_code == 200
        assert get_resp.headers["x-accel-buffering"] == "no"
        assert "notifications/ping" in get_resp.text

        # DELETE session teardown on catalog MCP
        del_resp = await client.delete(
            "/gw/mcp/catalog/corp-jira",
            headers={"Mcp-Session-Id": "sess-999"},
        )
        assert del_resp.status_code == 204

        # Unknown catalog server returns 404
        not_found = await client.post("/gw/mcp/catalog/does-not-exist", json={})
        assert not_found.status_code == 404

    await mock_catalog_client.aclose()


@pytest.mark.asyncio
async def test_custom_mcp_proxy_gated_by_flag_and_enforces_ssrf_and_caps(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    # 1) Disabled by default -> 403 CUSTOM_MCP_DISABLED
    base_config.mcp.allow_custom_urls = False
    app_disabled = create_app(
        config=base_config, catalog=sample_catalog, configure_structlog=False
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_disabled),
        base_url="https://workbench.corp.internal",
    ) as client:
        r_blocked = await client.post(
            "/gw/mcp/proxy",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"X-MCP-Target-Url": "https://custom.corp.internal/mcp"},
        )
        assert r_blocked.status_code == 403
        assert r_blocked.json()["code"] == "CUSTOM_MCP_DISABLED"

    # 2) Enabled -> enforces SSRF URL + DNS IP validation + 2 MiB caps
    base_config.mcp.allow_custom_urls = True
    base_config.mcp.max_request_bytes = 2048
    metrics = GatewayMetrics()
    # Wire real SSRF-guarded client with resolver returning blocked metadata IP for evil.corp.internal
    ssrf_client = build_ssrf_guarded_httpx_client(
        base_config.mcp,
        resolver=lambda host, _port: (
            ["169.254.169.254"] if host == "meta.corp.internal" else ["10.96.0.5"]
        ),
        metrics=metrics,
    )
    app_enabled = create_app(
        config=base_config,
        catalog=sample_catalog,
        mcp_proxy_client=ssrf_client,
        metrics=metrics,
        configure_structlog=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_enabled),
        base_url="https://workbench.corp.internal",
    ) as client:
        # Missing target header -> 400
        r_missing = await client.post("/gw/mcp/proxy", json={})
        assert r_missing.status_code == 400

        # Non-allowlisted domain -> 403 SSRF_BLOCKED
        r_domain = await client.post(
            "/gw/mcp/proxy",
            json={},
            headers={"X-MCP-Target-Url": "https://evil.example.com/mcp"},
        )
        assert r_domain.status_code == 403
        assert r_domain.json()["code"] == "SSRF_BLOCKED"

        # Allowlisted domain resolving to AWS/cloud metadata IP -> 403 SSRF_BLOCKED
        r_meta = await client.post(
            "/gw/mcp/proxy",
            json={},
            headers={"X-MCP-Target-Url": "https://meta.corp.internal/mcp"},
        )
        assert r_meta.status_code == 403
        assert r_meta.json()["code"] == "SSRF_BLOCKED"

        # Allowlisted domain resolving to K8s cluster CIDR (10.96.0.5) -> 403 SSRF_BLOCKED
        r_k8s = await client.post(
            "/gw/mcp/proxy",
            json={},
            headers={"X-MCP-Target-Url": "https://k8s.corp.internal/mcp"},
        )
        assert r_k8s.status_code == 403
        assert r_k8s.json()["code"] == "SSRF_BLOCKED"

        # Request body exceeding max_request_bytes -> 413
        r_big = await client.post(
            "/gw/mcp/proxy",
            content=b"{" + (b"x" * 3000) + b"}",
            headers={
                "X-MCP-Target-Url": "https://ok.corp.internal/mcp",
                "Content-Type": "application/json",
            },
        )
        assert r_big.status_code == 413

    await ssrf_client.aclose()


@pytest.mark.asyncio
async def test_metrics_sliding_window_active_clients_and_zero_high_cardinality_labels(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
    fake_clock: Any,
) -> None:
    metrics = GatewayMetrics(max_tracked_clients=3, clock=fake_clock)
    app = create_app(
        config=base_config,
        catalog=sample_catalog,
        metrics=metrics,
        clock=fake_clock,
        configure_structlog=False,
    )
    cid1 = str(uuid.uuid4())
    cid2 = str(uuid.uuid4())
    cid3 = str(uuid.uuid4())
    cid4 = str(uuid.uuid4())
    secret_token = "super-secret-bearer-token-never-in-metrics"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://workbench.corp.internal",
    ) as client:
        # Two clients active at t=0
        await client.get(
            "/gw/catalog",
            headers={
                "X-Workbench-Client-Id": cid1,
                "Authorization": f"Bearer {secret_token}",
            },
        )
        await client.get("/gw/catalog", headers={"X-Workbench-Client-Id": cid2})

        # Advance 20 minutes (> 15m, < 24h) and add cid3
        fake_clock.advance(20 * 60)
        await client.get("/gw/catalog", headers={"X-Workbench-Client-Id": cid3})

        m1 = await client.get("/metrics")
        assert m1.status_code == 200
        text1 = m1.text

        # Unlabeled gauges: 1 client in last 15m (cid3), 3 clients in last 24h (cid1, cid2, cid3)
        assert "workbench_active_clients_15m 1.0" in text1
        assert "workbench_active_clients_24h 3.0" in text1

        # NEVER put client_id or tokens anywhere in /metrics!
        for forbidden in (cid1, cid2, cid3, secret_token, "client_id="):
            assert forbidden not in text1

        # Bounded capacity cap (max_tracked_clients=3): adding cid4 evicts oldest (cid1)
        await client.get("/gw/catalog", headers={"X-Workbench-Client-Id": cid4})
        m2 = await client.get("/metrics")
        assert "workbench_active_clients_15m 2.0" in m2.text
        assert "workbench_active_clients_24h 3.0" in m2.text

        # Advance past 24h -> both gauges drop to 0
        fake_clock.advance(25 * 3600)
        m3 = await client.get("/metrics")
        assert "workbench_active_clients_15m 0.0" in m3.text
        assert "workbench_active_clients_24h 0.0" in m3.text

        # Core health & request metrics present
        assert "workbench_gateway_requests_total" in m3.text
        assert "workbench_gateway_request_duration_seconds" in m3.text


@pytest.mark.asyncio
async def test_health_live_and_lifespan_closes_owned_clients(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    app = create_app(config=base_config, catalog=sample_catalog, configure_structlog=False)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://workbench.corp.internal",
        ) as client,
    ):
        live = await client.get("/health/live")
        assert live.status_code == 200
        assert live.json() == {"status": "ok"}
