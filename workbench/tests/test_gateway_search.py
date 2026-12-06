"""Tests for TracehoundSearchAdapter, DisabledSearchAdapter, and /gw/search/* endpoints."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from workbench_gateway.app import create_app
from workbench_gateway.catalog import LoadedCatalog
from workbench_gateway.config import GatewayConfig, SearchAuthConfig, SearchConfig
from workbench_gateway.metrics import GatewayMetrics
from workbench_gateway.search.tracehound_adapter import TracehoundSearchAdapter


def _build_mock_tracehound_client(
    *,
    llm_enabled: bool = True,
    expected_auth: str | None = None,
    recorded_requests: list[httpx.Request] | None = None,
    live_ok: bool = True,
) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if recorded_requests is not None:
            recorded_requests.append(request)

        if request.url.path == "/health/live":
            return httpx.Response(200 if live_ok else 503, json={"status": "ok"})

        if expected_auth is not None and request.headers.get("authorization") != expected_auth:
            return httpx.Response(401, json={"detail": f"Bad auth {request.headers.get('authorization')}"})

        if request.method == "GET" and request.url.path == "/v1/sources":
            return httpx.Response(
                200,
                json={
                    "active_collection": "tracehound_v1",
                    "embedding_model": "bge-m3",
                    "llm_enabled": llm_enabled,
                    "reranker_enabled": True,
                    "sources": [
                        {
                            "source_name": "jira",
                            "last_run_status": "success",
                            "last_success_at": "2026-12-01T10:00:00Z",
                            "doc_count": 420,
                        }
                    ],
                },
            )

        if request.method == "POST" and request.url.path == "/v1/search":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "query": body["query"],
                    "took_ms": 18.4,
                    "total_returned": 1,
                    "results": [
                        {
                            "parent_doc_id": "jira:ENG-9912",
                            "source_type": "jira",
                            "external_id": "ENG-9912",
                            "title": "Qdrant Timeout RCA",
                            "url": "https://jira.corp.internal/browse/ENG-9912",
                            "updated_at": "2026-12-01T09:00:00Z",
                            "score": 0.94,
                            "metadata": {"priority": "P1"},
                            "snippets": [
                                {
                                    "chunk_index": 0,
                                    "total_chunks": 3,
                                    "chunk_type": "log",
                                    "text": "ERROR TimeoutException connecting to Qdrant pool",
                                    "score": 0.94,
                                }
                            ],
                        }
                    ],
                },
            )

        if request.method == "GET" and request.url.path.startswith("/v1/documents/"):
            doc_id = request.url.path[len("/v1/documents/") :]
            if doc_id == "missing:404":
                return httpx.Response(404, json={"detail": "Document not found."})
            return httpx.Response(
                200,
                json={
                    "parent_doc_id": doc_id,
                    "chunks": [
                        {
                            "chunk_index": 1,
                            "total_chunks": 3,
                            "chunk_type": "prose",
                            "text": "Root cause was pool exhaustion.",
                            "title": "Qdrant Timeout RCA",
                            "url": "https://jira.corp.internal/browse/ENG-9912",
                            "source_type": "jira",
                            "metadata": {"project": "ENG"},
                        }
                    ],
                },
            )

        if request.method == "POST" and request.url.path == "/v1/answer":
            if not llm_enabled:
                return httpx.Response(503, json={"detail": "LLM answer synthesis is disabled."})
            body = json.loads(request.content.decode("utf-8"))
            if body.get("stream"):
                sse_events = (
                    b'data: {"type":"citations","model":"qwen-72b","citations":['
                    b'{"index":1,"parent_doc_id":"jira:ENG-9912","title":"Qdrant Timeout RCA",'
                    b'"url":"https://jira.corp.internal/browse/ENG-9912","source_type":"jira","chunk_index":0}'
                    b"]}\n\n"
                    b'data: {"type":"delta","text":"The timeout was caused by pool exhaustion [1]."}\n\n'
                    b'data: {"type":"done"}\n\n'
                )
                return httpx.Response(
                    200,
                    content=sse_events,
                    headers={"Content-Type": "text/event-stream"},
                )
            return httpx.Response(
                200,
                json={
                    "query": body["query"],
                    "answer": "Pool exhaustion [1].",
                    "citations": [
                        {
                            "index": 1,
                            "parent_doc_id": "jira:ENG-9912",
                            "title": "Qdrant Timeout RCA",
                            "url": "https://jira.corp.internal/browse/ENG-9912",
                            "source_type": "jira",
                            "chunk_index": 0,
                        }
                    ],
                    "model": "qwen-72b",
                    "took_ms": 112.5,
                },
            )

        if request.method == "POST" and request.url.path == "/v1/feedback":
            return httpx.Response(202, json={"status": "recorded"})

        return httpx.Response(404, json={"detail": f"Unexpected path {request.url.path}"})

    return httpx.AsyncClient(
        base_url="http://10.42.0.15:8000",  # Plain HTTP + VPN IP literal explicitly allowed!
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.asyncio
async def test_tracehound_adapter_full_flow_over_plain_http_vpn_ip(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    recorded: list[httpx.Request] = []
    search_cfg = SearchConfig(
        provider="tracehound",
        display_name="Internal Knowledge Search",
        base_url="http://10.42.0.15:8000",
        auth=SearchAuthConfig(mode="none"),
    )
    base_config.search = search_cfg
    metrics = GatewayMetrics()
    mock_http = _build_mock_tracehound_client(recorded_requests=recorded)
    adapter = TracehoundSearchAdapter(search_cfg, metrics=metrics, client=mock_http)

    app = create_app(
        config=base_config,
        catalog=sample_catalog,
        search_adapter=adapter,
        metrics=metrics,
        configure_structlog=False,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="https://workbench.corp.internal"
    ) as client:
        # /health/ready checks Tracehound reachability
        ready = await client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {
            "status": "ready",
            "search_provider": "tracehound",
            "search_reachable": True,
        }

        # Capabilities
        caps = await client.get("/gw/search/capabilities")
        assert caps.status_code == 200
        caps_json = caps.json()
        assert caps_json["enabled"] is True
        assert caps_json["provider"] == "tracehound"
        assert caps_json["display_name"] == "Internal Knowledge Search"
        assert caps_json["requires_user_token"] is False
        assert caps_json["supports_answer"] is True
        assert caps_json["supports_feedback"] is True
        assert caps_json["sources"][0]["name"] == "jira"
        assert caps_json["sources"][0]["document_count"] == 420

        # Query normalization
        q_resp = await client.post("/gw/search/query", json={"query": "Qdrant timeout", "limit": 5})
        assert q_resp.status_code == 200
        q_data = q_resp.json()
        assert q_data["provider"] == "tracehound"
        assert q_data["total_returned"] == 1
        hit = q_data["results"][0]
        assert hit["external_doc_id"] == "jira:ENG-9912"
        assert hit["canonical_url"] == "https://jira.corp.internal/browse/ENG-9912"
        assert "TimeoutException" in hit["excerpt_snapshot"]

        # Document context (including slash-containing doc IDs!)
        doc_resp = await client.get(
            "/gw/search/documents/github:org/repo/README.md",
            params={"chunk_index": 1, "window": 2},
        )
        assert doc_resp.status_code == 200
        doc_data = doc_resp.json()
        assert doc_data["provider"] == "tracehound"
        assert doc_data["external_doc_id"] == "github:org/repo/README.md"
        assert doc_data["title"] == "Qdrant Timeout RCA"
        assert len(doc_data["chunks"]) == 1

        # Missing doc -> 404
        missing_resp = await client.get("/gw/search/documents/missing:404")
        assert missing_resp.status_code == 404

        # Answer JSON
        ans_json_resp = await client.post(
            "/gw/search/answer", json={"query": "Why timeout?", "stream": False}
        )
        assert ans_json_resp.status_code == 200
        ans_data = ans_json_resp.json()
        assert ans_data["provider"] == "tracehound"
        assert ans_data["citations"][0]["external_doc_id"] == "jira:ENG-9912"
        assert ans_data["citations"][0]["canonical_url"] == "https://jira.corp.internal/browse/ENG-9912"

        # Answer SSE streaming (normalizes citations + X-Accel-Buffering: no)
        ans_sse_resp = await client.post(
            "/gw/search/answer", json={"query": "Why timeout?", "stream": True}
        )
        assert ans_sse_resp.status_code == 200
        assert ans_sse_resp.headers["x-accel-buffering"] == "no"
        assert "text/event-stream" in ans_sse_resp.headers["content-type"]
        events = [
            json.loads(line[5:].strip())
            for line in ans_sse_resp.text.splitlines()
            if line.startswith("data:")
        ]
        assert events[0]["type"] == "citations"
        assert events[0]["citations"][0]["external_doc_id"] == "jira:ENG-9912"
        assert events[0]["citations"][0]["provider"] == "tracehound"
        assert events[1] == {"type": "delta", "text": "The timeout was caused by pool exhaustion [1]."}
        assert events[2] == {"type": "done"}

        # Feedback maps external_doc_id -> parent_doc_id
        fb_resp = await client.post(
            "/gw/search/feedback",
            json={
                "query": "Qdrant timeout",
                "signal": "positive",
                "external_doc_id": "jira:ENG-9912",
                "comment": "Exact match",
            },
        )
        assert fb_resp.status_code == 202
        assert fb_resp.json() == {"status": "recorded"}
        fb_upstream = [r for r in recorded if r.url.path == "/v1/feedback"][-1]
        assert json.loads(fb_upstream.content.decode("utf-8"))["parent_doc_id"] == "jira:ENG-9912"

    await mock_http.aclose()


@pytest.mark.asyncio
async def test_search_documents_blocks_traversal_admin_and_metrics_paths(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    recorded: list[httpx.Request] = []
    search_cfg = SearchConfig(provider="tracehound", base_url="http://10.42.0.15:8000")
    base_config.search = search_cfg
    mock_http = _build_mock_tracehound_client(recorded_requests=recorded)
    adapter = TracehoundSearchAdapter(search_cfg, client=mock_http)
    app = create_app(
        config=base_config,
        catalog=sample_catalog,
        search_adapter=adapter,
        configure_structlog=False,
    )
    transport = httpx.ASGITransport(app=app)

    bad_paths = [
        "/gw/search/documents/..%2fv1%2fadmin%2fdlq",
        "/gw/search/documents/%2e%2e/admin/sync/jira",
        "/gw/search/documents/v1/admin/dlq",
        "/gw/search/documents/admin/models/health",
        "/gw/search/documents/metrics",
        "/gw/search/documents/foo/..%2fmetrics",
        "/gw/search/documents/foo%5cbar",
    ]
    async with httpx.AsyncClient(
        transport=transport, base_url="https://workbench.corp.internal"
    ) as client:
        for path in bad_paths:
            resp = await client.get(path)
            assert resp.status_code == 400, f"Expected 400 for {path}, got {resp.status_code}"
    # Upstream Tracehound must NEVER have been contacted for any blocked path!
    assert recorded == []
    await mock_http.aclose()


@pytest.mark.asyncio
async def test_tracehound_auth_modes_and_503_to_501_translation(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    # 1) static_api_key mode + Tracehound RAG disabled (503 -> 501)
    static_cfg = SearchConfig(
        provider="tracehound",
        base_url="http://10.42.0.15:8000",
        auth=SearchAuthConfig(mode="static_api_key", api_key="static-key-999"),
    )
    mock_static = _build_mock_tracehound_client(
        llm_enabled=False, expected_auth="Bearer static-key-999"
    )
    adapter_static = TracehoundSearchAdapter(static_cfg, client=mock_static)
    base_config.search = static_cfg
    app_static = create_app(
        config=base_config,
        catalog=sample_catalog,
        search_adapter=adapter_static,
        configure_structlog=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_static),
        base_url="https://workbench.corp.internal",
    ) as client:
        caps = await client.get("/gw/search/capabilities")
        assert caps.status_code == 200
        assert caps.json()["supports_answer"] is False
        ans = await client.post("/gw/search/answer", json={"query": "test", "stream": True})
        assert ans.status_code == 501
        ans_json = await client.post("/gw/search/answer", json={"query": "test", "stream": False})
        assert ans_json.status_code == 501
    await mock_static.aclose()

    # 2) user_bearer_passthrough mode
    pass_cfg = SearchConfig(
        provider="tracehound",
        base_url="http://10.42.0.15:8000",
        auth=SearchAuthConfig(mode="user_bearer_passthrough"),
    )
    mock_pass = _build_mock_tracehound_client(expected_auth="Bearer user-search-tok")
    adapter_pass = TracehoundSearchAdapter(pass_cfg, client=mock_pass)
    base_config.search = pass_cfg
    app_pass = create_app(
        config=base_config,
        catalog=sample_catalog,
        search_adapter=adapter_pass,
        configure_structlog=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_pass),
        base_url="https://workbench.corp.internal",
    ) as client:
        # Without token: capabilities still reports requires_user_token=True so UI prompts
        caps_no_tok = await client.get("/gw/search/capabilities")
        assert caps_no_tok.status_code == 200
        assert caps_no_tok.json()["requires_user_token"] is True

        # Without token: query returns 401
        q_no_tok = await client.post("/gw/search/query", json={"query": "hello"})
        assert q_no_tok.status_code == 401

        # Wrong token: 401 and caller token is NEVER echoed back
        q_bad_tok = await client.post(
            "/gw/search/query",
            json={"query": "hello"},
            headers={"X-Search-Authorization": "Bearer wrong-secret-token-xyz"},
        )
        assert q_bad_tok.status_code == 401
        assert "wrong-secret-token-xyz" not in q_bad_tok.text

        # Valid token succeeds
        q_ok = await client.post(
            "/gw/search/query",
            json={"query": "hello"},
            headers={"X-Search-Authorization": "Bearer user-search-tok"},
        )
        assert q_ok.status_code == 200
        assert q_ok.json()["total_returned"] == 1
    await mock_pass.aclose()


@pytest.mark.asyncio
async def test_search_body_size_cap_256kib_enforced(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    app = create_app(config=base_config, catalog=sample_catalog, configure_structlog=False)
    oversized = b'{"query":"' + (b"a" * (262_144 + 100)) + b'"}'
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://workbench.corp.internal",
    ) as client:
        resp = await client.post(
            "/gw/search/query",
            content=oversized,
            headers={"Content-Type": "application/json"},
        )
    assert resp.status_code == 413
    assert resp.json()["code"] == "PAYLOAD_TOO_LARGE"


@pytest.mark.asyncio
async def test_disabled_search_adapter_clean_noop(
    base_config: GatewayConfig,
    sample_catalog: LoadedCatalog,
) -> None:
    base_config.search.provider = "none"
    app = create_app(config=base_config, catalog=sample_catalog, configure_structlog=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://workbench.corp.internal",
    ) as client:
        ready = await client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {
            "status": "ready",
            "search_provider": "none",
            "search_reachable": None,
        }

        caps = await client.get("/gw/search/capabilities")
        assert caps.status_code == 200
        assert caps.json()["enabled"] is False
        assert caps.json()["provider"] == "none"
        assert caps.json()["supports_answer"] is False

        query = await client.post("/gw/search/query", json={"query": "anything"})
        assert query.status_code == 200
        assert query.json()["results"] == []
        assert query.json()["total_returned"] == 0

        doc = await client.get("/gw/search/documents/jira:ENG-1")
        assert doc.status_code == 501

        ans = await client.post("/gw/search/answer", json={"query": "anything"})
        assert ans.status_code == 501

        fb = await client.post(
            "/gw/search/feedback", json={"query": "anything", "signal": "helpful"}
        )
        assert fb.status_code == 202
        assert fb.json() == {"status": "ignored"}

        # Traversal still rejected even when disabled
        bad: Any = await client.get("/gw/search/documents/..%2fv1%2fadmin")
        assert bad.status_code == 400
