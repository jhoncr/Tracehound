"""End-to-end live integration tests for workbench-gateway serving the built SPA."""

from __future__ import annotations

import asyncio
import json
import socket
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse

from workbench_gateway.app import create_app
from workbench_gateway.catalog import load_catalog
from workbench_gateway.config import GatewayConfig, load_gateway_config

WORKBENCH_ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = WORKBENCH_ROOT / "web" / "dist"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@asynccontextmanager
async def _run_uvicorn(app: FastAPI, port: int) -> AsyncIterator[str]:
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(cfg)
    task = asyncio.create_task(server.serve())
    base_url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.02)
        assert server.started, f"Server on port {port} failed to start"
        yield base_url
    finally:
        server.should_exit = True
        await task


def _build_mock_tracehound() -> FastAPI:
    app = FastAPI()

    @app.get("/health/live")
    async def health_live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/sources")
    async def sources() -> dict[str, Any]:
        return {
            "active_collection": "tracehound_v1",
            "embedding_model": "bge-large",
            "llm_enabled": True,
            "reranker_enabled": True,
            "sources": [
                {
                    "name": "confluence",
                    "source_type": "confluence",
                    "status": "idle",
                    "document_count": 420,
                }
            ],
        }

    @app.post("/v1/search")
    async def search(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "query": payload["query"],
            "took_ms": 14.2,
            "total_returned": 1,
            "results": [
                {
                    "parent_doc_id": "confluence:rca-4021",
                    "source_type": "confluence",
                    "external_id": "KB-4021",
                    "title": "Qdrant Timeout Mitigation Runbook",
                    "url": "https://wiki.corp.internal/pages/KB-4021",
                    "updated_at": "2026-12-01T10:00:00Z",
                    "score": 0.94,
                    "metadata": {"team": "sre"},
                    "snippets": [
                        {
                            "chunk_index": 0,
                            "total_chunks": 3,
                            "chunk_type": "prose",
                            "text": "Increase connection pool timeout and verify HNSW ef_search.",
                            "score": 0.94,
                        }
                    ],
                }
            ],
        }

    @app.get("/v1/documents/{parent_doc_id:path}")
    async def get_doc(parent_doc_id: str) -> dict[str, Any]:
        return {
            "parent_doc_id": parent_doc_id,
            "chunks": [
                {
                    "chunk_index": 0,
                    "total_chunks": 1,
                    "chunk_type": "prose",
                    "text": "Full runbook context for Qdrant timeout mitigation.",
                    "title": "Qdrant Timeout Mitigation Runbook",
                    "url": "https://wiki.corp.internal/pages/KB-4021",
                    "source_type": "confluence",
                }
            ],
        }

    @app.post("/v1/answer")
    async def answer(payload: dict[str, Any]) -> Any:
        if payload.get("stream"):
            async def _gen() -> AsyncIterator[str]:
                yield 'event: delta\ndata: {"text": "Check HNSW ef_search [1]."}\n\n'
                yield (
                    'event: citations\ndata: {"citations": [{"index": 1, '
                    '"parent_doc_id": "confluence:rca-4021", '
                    '"title": "Qdrant Timeout Mitigation Runbook", '
                    '"url": "https://wiki.corp.internal/pages/KB-4021", '
                    '"source_type": "confluence", "chunk_index": 0}]}\n\n'
                )
                yield 'event: done\ndata: {"ok": true}\n\n'

            return StreamingResponse(_gen(), media_type="text/event-stream")
        return {
            "query": payload["query"],
            "answer": "Check HNSW ef_search [1].",
            "citations": [],
            "model": "qwen2.5-72b",
            "took_ms": 42.0,
        }

    @app.post("/v1/feedback", status_code=202)
    async def feedback(_payload: dict[str, Any]) -> dict[str, str]:
        return {"status": "recorded"}

    return app


def _build_mock_llm() -> FastAPI:
    app = FastAPI()
    valid_token = "Bearer tok-live-e2e-secret-999"

    def _require_auth(authorization: str | None) -> None:
        if authorization != valid_token:
            raise HTTPException(status_code=401, detail="Invalid personal API token.")

    @app.get("/v1/models")
    async def models(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        _require_auth(authorization)
        return {
            "object": "list",
            "data": [
                {"id": "Qwen/Qwen2.5-72B-Instruct", "object": "model", "owned_by": "vllm"},
            ],
        }

    @app.post("/v1/chat/completions")
    async def completions(
        payload: dict[str, Any],
        authorization: str | None = Header(default=None),
    ) -> Any:
        _require_auth(authorization)
        if payload.get("stream"):
            async def _gen() -> AsyncIterator[str]:
                chunk1 = {
                    "id": "chatcmpl-e2e",
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {"content": "Hello "}, "finish_reason": None}],
                }
                chunk2 = {
                    "id": "chatcmpl-e2e",
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {"content": "Workbench!"}, "finish_reason": "stop"}],
                }
                yield f"data: {json.dumps(chunk1)}\n\n"
                yield f"data: {json.dumps(chunk2)}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(_gen(), media_type="text/event-stream")
        return {
            "id": "chatcmpl-e2e",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello Workbench!"}}],
        }

    return app


@pytest.mark.asyncio
async def test_live_gateway_end_to_end_with_built_spa(tmp_path: Path) -> None:
    """Boot real gateway + mock Tracehound + mock LLM over live TCP sockets."""
    static_dir = DIST_DIR if (DIST_DIR / "index.html").is_file() else tmp_path
    if static_dir == tmp_path:
        (tmp_path / "index.html").write_text("<!doctype html><title>AI Workbench</title>", encoding="utf-8")
        (tmp_path / "pyodide-sandbox.html").write_text(
            "<!doctype html><title>AI Workbench Isolated Pyodide Sandbox</title>",
            encoding="utf-8",
        )
        (tmp_path / "assets").mkdir()
        (tmp_path / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")

    th_port = _free_port()
    llm_port = _free_port()
    gw_port = _free_port()

    async with (
        _run_uvicorn(_build_mock_tracehound(), th_port) as th_url,
        _run_uvicorn(_build_mock_llm(), llm_port) as llm_url,
    ):
        base_cfg: GatewayConfig = load_gateway_config(WORKBENCH_ROOT / "config" / "gateway.yaml")
        base_cfg.server.static_dir = str(static_dir)
        base_cfg.search.provider = "tracehound"
        base_cfg.search.base_url = th_url
        base_cfg.search.auth.mode = "none"
        base_cfg.llm.base_url = llm_url

        catalog = load_catalog(WORKBENCH_ROOT / "config" / "catalog.yaml")
        gw_app = create_app(config=base_cfg, catalog=catalog, configure_structlog=False)

        async with _run_uvicorn(gw_app, gw_port) as gw_url:
            client_id = str(uuid.uuid4())
            same_origin_headers = {
                "Origin": gw_url,
                "Sec-Fetch-Site": "same-origin",
                "X-Workbench-Client-Id": client_id,
            }

            async with httpx.AsyncClient(base_url=gw_url, timeout=10.0) as client:
                # 1. Health probes
                assert (await client.get("/health/live")).json() == {"status": "ok"}
                ready = await client.get("/health/ready")
                assert ready.status_code == 200
                assert ready.json()["search_provider"] == "tracehound"
                assert ready.json()["search_reachable"] is True

                # 2. SPA HTML + strict CSP + X-Frame-Options: DENY
                spa = await client.get("/")
                assert spa.status_code == 200
                assert "AI Workbench" in spa.text
                assert spa.headers["x-frame-options"] == "DENY"
                assert "default-src 'self'" in spa.headers["content-security-policy"]
                assert "frame-ancestors 'none'" in spa.headers["content-security-policy"]

                # 3. /pyodide-sandbox.html origin-qualified CSP
                sandbox = await client.get("/pyodide-sandbox.html")
                assert sandbox.status_code == 200
                assert sandbox.headers["x-frame-options"] == "SAMEORIGIN"
                assert f"{gw_url}/assets/pyodide/" in sandbox.headers["content-security-policy"]

                # 4. Self-hosted pdf.js asset & built JS immutable cache if dist exists
                if static_dir == DIST_DIR:
                    cmap = await client.get("/assets/pdfjs/cmaps/78-EUC-H.bcmap")
                    assert cmap.status_code == 200
                    assert "immutable" in cmap.headers["cache-control"]

                # 5. Catalog (never exposes server-side MCP URLs)
                cat = await client.get("/gw/catalog", headers=same_origin_headers)
                assert cat.status_code == 200
                cat_json = cat.json()
                assert len(cat_json["room_templates"]) >= 4
                assert len(cat_json["skills"]) >= 3
                assert all("url" not in srv for srv in cat_json["mcp_servers"])
                assert cat_json["mcp_policy"]["allow_custom_urls"] is False

                # 6. Zero-token enterprise search over plain HTTP Tracehound
                caps = await client.get("/gw/search/capabilities", headers=same_origin_headers)
                assert caps.status_code == 200
                assert caps.json()["enabled"] is True
                assert caps.json()["requires_user_token"] is False

                q_resp = await client.post(
                    "/gw/search/query",
                    headers=same_origin_headers,
                    json={"query": "Qdrant timeout"},
                )
                assert q_resp.status_code == 200
                hits = q_resp.json()["results"]
                assert len(hits) == 1
                assert hits[0]["provider"] == "tracehound"
                assert hits[0]["external_doc_id"] == "confluence:rca-4021"
                assert hits[0]["canonical_url"] == "https://wiki.corp.internal/pages/KB-4021"

                doc_resp = await client.get(
                    "/gw/search/documents/confluence:rca-4021",
                    headers=same_origin_headers,
                )
                assert doc_resp.status_code == 200
                assert len(doc_resp.json()["chunks"]) == 1

                # Streaming SSE grounded answer
                async with client.stream(
                    "POST",
                    "/gw/search/answer",
                    headers=same_origin_headers,
                    json={"query": "Qdrant timeout", "stream": True},
                ) as ans_stream:
                    assert ans_stream.status_code == 200
                    assert ans_stream.headers.get("x-accel-buffering") == "no"
                    ans_text = (await ans_stream.aread()).decode("utf-8")
                    assert "Check HNSW ef_search" in ans_text

                fb = await client.post(
                    "/gw/search/feedback",
                    headers=same_origin_headers,
                    json={"query": "Qdrant timeout", "signal": "positive"},
                )
                assert fb.status_code == 202

                # 7. Personal LLM token passthrough (bad token -> 401; valid -> streaming SSE)
                bad_llm = await client.get(
                    "/gw/llm/v1/models",
                    headers={**same_origin_headers, "Authorization": "Bearer wrong-tok"},
                )
                assert bad_llm.status_code == 401
                assert "wrong-tok" not in bad_llm.text

                good_models = await client.get(
                    "/gw/llm/v1/models",
                    headers={**same_origin_headers, "Authorization": "Bearer tok-live-e2e-secret-999"},
                )
                assert good_models.status_code == 200
                assert good_models.json()["data"][0]["id"] == "Qwen/Qwen2.5-72B-Instruct"

                async with client.stream(
                    "POST",
                    "/gw/llm/v1/chat/completions",
                    headers={**same_origin_headers, "Authorization": "Bearer tok-live-e2e-secret-999"},
                    json={
                        "model": "Qwen/Qwen2.5-72B-Instruct",
                        "stream": True,
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                ) as llm_stream:
                    assert llm_stream.status_code == 200
                    assert llm_stream.headers.get("x-accel-buffering") == "no"
                    sse_body = (await llm_stream.aread()).decode("utf-8")
                    assert "Hello " in sse_body
                    assert "Workbench!" in sse_body

                # 8. Origin: null & cross-origin strictly blocked on /gw/*; custom MCP gated
                null_req = await client.post(
                    "/gw/search/query",
                    headers={"Origin": "null"},
                    json={"query": "exfil"},
                )
                assert null_req.status_code == 403
                assert "access-control-allow-origin" not in null_req.headers

                mcp_custom = await client.post(
                    "/gw/mcp/proxy",
                    headers={
                        **same_origin_headers,
                        "X-MCP-Target-Url": "https://jira.corp.internal/mcp",
                    },
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                assert mcp_custom.status_code == 403

                # 9. Metrics expose unlabeled client gauges & zero secrets/UUIDs
                metrics_resp = await client.get("/metrics")
                assert metrics_resp.status_code == 200
                assert "workbench_active_clients_15m" in metrics_resp.text
                assert "workbench_active_clients_24h" in metrics_resp.text
                assert client_id not in metrics_resp.text
                assert "tok-live-e2e-secret-999" not in metrics_resp.text


@pytest.mark.asyncio
async def test_live_gateway_with_search_disabled() -> None:
    """Verify search.provider=none cleanly disables search without breaking gateway."""
    gw_port = _free_port()
    base_cfg: GatewayConfig = load_gateway_config(WORKBENCH_ROOT / "config" / "gateway.yaml")
    base_cfg.search.provider = "none"
    catalog = load_catalog(WORKBENCH_ROOT / "config" / "catalog.yaml")
    gw_app = create_app(config=base_cfg, catalog=catalog, configure_structlog=False)

    async with _run_uvicorn(gw_app, gw_port) as gw_url:
        headers = {"Origin": gw_url, "Sec-Fetch-Site": "same-origin"}
        async with httpx.AsyncClient(base_url=gw_url, timeout=10.0) as client:
            ready = await client.get("/health/ready")
            assert ready.status_code == 200
            assert ready.json()["search_provider"] == "none"

            caps = await client.get("/gw/search/capabilities", headers=headers)
            assert caps.status_code == 200
            assert caps.json()["enabled"] is False
            assert caps.json()["provider"] == "none"
