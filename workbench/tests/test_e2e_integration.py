"""Full-stack end-to-end integration tests for unified Tracehound Workbench."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
from typer.testing import CliRunner

from workbench.agent.llm_client import (
    LLMMessage,
    LLMResponse,
    LLMStreamChunk,
    LLMToolCall,
    LLMToolDefinition,
    LLMUsage,
)
from workbench.agent.mcp_client import DefaultMCPClientManager
from workbench.agent.orchestrator import DefaultAgentOrchestrator
from workbench.agent.skills import DefaultSkillLoader
from workbench.api.app import create_app
from workbench.cli import app as cli_app
from workbench.cli import run_migrations, run_soft_delete_gc_once, run_worker_service
from workbench.core.config import (
    AppConfig,
    AuthConfig,
    EncryptionConfig,
    MCPConfig,
    SandboxConfig,
    StorageConfig,
    TracehoundConfig,
    WorkbenchSettings,
)
from workbench.core.crypto import AESGCMEnvelopeCipher, generate_key_b64, sandbox_token_aad
from workbench.core.models import (
    ArtifactChunk,
    CallerMCPAuth,
    MCPServerRecord,
    MCPToolResult,
    MCPToolSpec,
    SandboxSessionRecord,
)
from workbench.media.worker import MediaWorker
from workbench.sandbox.docker_local import DockerLocalSandboxManager
from workbench.sandbox.protocol import SandboxExecEvent, SandboxFileInfo, SandboxHandle
from workbench.storage.blob_store import LocalFSBlobStore
from workbench.storage.postgres import InMemoryWorkbenchStore
from workbench.storage.room_vector_store import InMemoryRoomVectorStore
from workbench.storage.schema import BUILTIN_TRACEHOUND_MCP_SLUG

# ---------------------------------------------------------------------------
# Helpers & Test Doubles
# ---------------------------------------------------------------------------


def _make_settings(tmp_path: Path, *, sandbox_enabled: bool = True) -> WorkbenchSettings:
    return WorkbenchSettings(
        app=AppConfig(
            environment="development",
            public_origin="http://testserver",
            allowed_origins=["http://testserver"],
            log_json=False,
        ),
        auth=AuthConfig(
            mode="none",
            cookie_secure=False,
            admin_groups=["workbench-admins"],
            dev_subject="e2e-admin",
            dev_email="e2e-admin@corp.internal",
            dev_display_name="E2E Admin",
            dev_groups=["engineering", "workbench-admins"],
        ),
        encryption=EncryptionConfig(
            active_key_id="k1",
            keys={"k1": generate_key_b64()},
        ),
        storage=StorageConfig(
            backend="local_fs",
            local_root_dir=str(tmp_path / "blobs"),
        ),
        tracehound=TracehoundConfig(
            base_url="http://tracehound.internal:8000",
            auth_mode="none",
        ),
        mcp=MCPConfig(
            require_https=True,
            allowed_domains=["*.corp.internal"],
        ),
        sandbox=SandboxConfig(
            enabled=sandbox_enabled,
            backend="docker",
        ),
    )


def _parse_sse_events(body: str) -> list[dict[str, Any]]:
    """Parse raw text/event-stream response text into structured frames."""
    events: list[dict[str, Any]] = []
    current_event: str | None = None
    current_id: str | None = None
    data_lines: list[str] = []

    def _flush() -> None:
        nonlocal current_event, current_id, data_lines
        if not data_lines:
            current_event = None
            current_id = None
            return
        raw_data = "\n".join(data_lines)
        try:
            parsed = json.loads(raw_data)
        except json.JSONDecodeError:
            parsed = {"raw": raw_data}
        events.append(
            {
                "event": current_event,
                "id": current_id,
                "data": parsed,
            }
        )
        current_event = None
        current_id = None
        data_lines = []

    for raw_line in body.splitlines():
        line = raw_line.rstrip("\r")
        if line == "":
            _flush()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            current_event = line.split(":", 1)[1].strip()
        elif line.startswith("id:"):
            current_id = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data_lines.append(line.split(":", 1)[1].lstrip(" "))
    _flush()
    return events


class _ScriptedLLMClient:
    """Deterministic multi-turn LLMClient double exercising tool calls + HITL resume."""

    provider_name = "mock"
    model_name = "mock-model"

    def __init__(self, turns: list[list[LLMStreamChunk]]) -> None:
        self._turns = list(turns)
        self.recorded_messages: list[list[LLMMessage]] = []

    async def stream_chat(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[LLMToolDefinition] | None = None,
        model_override: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[LLMStreamChunk]:
        del tools, model_override, temperature, max_tokens
        self.recorded_messages.append(list(messages))
        if not self._turns:
            raise AssertionError("ScriptedLLMClient ran out of scripted turns")
        chunks = self._turns.pop(0)
        for chunk in chunks:
            yield chunk

    async def chat(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[LLMToolDefinition] | None = None,
        model_override: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        del messages, tools, model_override, temperature, max_tokens
        return LLMResponse(content="ok", usage=LLMUsage(prompt_tokens=1, completion_tokens=1))

    async def close(self) -> None:
        return None


class _FakeMCPManager:
    """Mock MCPClientManager recording per-user auth & tool invocations."""

    def __init__(self) -> None:
        self.tool_calls: list[dict[str, Any]] = []

    async def list_tools(
        self, server: MCPServerRecord, auth: CallerMCPAuth
    ) -> list[MCPToolSpec]:
        del auth
        return [
            MCPToolSpec(
                server_id=server.id,
                server_name=server.name,
                name="deploy_release",
                description="Trigger a controlled staging deployment",
                input_schema={
                    "type": "object",
                    "properties": {"service": {"type": "string"}, "tag": {"type": "string"}},
                    "required": ["service", "tag"],
                },
                read_only_hint=False,
            )
        ]

    async def call_tool(
        self,
        server: MCPServerRecord,
        auth: CallerMCPAuth,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> MCPToolResult:
        self.tool_calls.append(
            {
                "server_id": server.id,
                "server_name": server.name,
                "user_subject": auth.user_subject,
                "user_secret": auth.user_secret,
                "tool_name": tool_name,
                "arguments": dict(arguments),
            }
        )
        return MCPToolResult(
            content=json.dumps(
                {
                    "deployed": True,
                    "service": arguments.get("service"),
                    "tag": arguments.get("tag"),
                }
            ),
            is_error=False,
        )


class _FakeSandboxManager:
    """Mock SandboxManager recording releases for SandboxReaper smoke tests."""

    def __init__(self) -> None:
        self.released_ids: list[UUID] = []
        self.reap_calls = 0

    async def claim(
        self,
        room_id: UUID,
        chat_id: UUID,
        user_subject: str,
        session_id: UUID | None,
    ) -> SandboxHandle:
        raise NotImplementedError

    def exec(
        self,
        handle: SandboxHandle,
        command: str,
        *,
        timeout_seconds: int = 60,
        max_output_bytes: int = 1_048_576,
    ) -> AsyncIterator[SandboxExecEvent]:
        raise NotImplementedError

    async def push_input_file(
        self, handle: SandboxHandle, rel_path: str, stream: AsyncIterator[bytes]
    ) -> None:
        raise NotImplementedError

    async def list_output_files(self, handle: SandboxHandle) -> list[SandboxFileInfo]:
        return []

    def pull_output_file(self, handle: SandboxHandle, rel_path: str) -> AsyncIterator[bytes]:
        raise NotImplementedError

    async def release(self, handle: SandboxHandle) -> None:
        self.released_ids.append(handle.sandbox_id)

    async def reap_expired(self) -> int:
        self.reap_calls += 1
        return 0


# ---------------------------------------------------------------------------
# 1. Unified create_app() Default Wiring & OpenAPI Schema Verification
# ---------------------------------------------------------------------------


async def test_unified_app_default_wiring_and_openapi_schema(tmp_path: Path) -> None:
    """Verify create_app() wires all default services & mounts all 8 routers."""
    settings = _make_settings(tmp_path, sandbox_enabled=True)
    store = InMemoryWorkbenchStore()
    blob_store = LocalFSBlobStore(tmp_path / "blobs")
    vector_store = InMemoryRoomVectorStore()

    app = create_app(
        settings,
        store=store,
        blob_store=blob_store,
        vector_store=vector_store,
    )

    # Default cross-workstream services are constructed automatically without overrides
    assert isinstance(app.state.skill_loader, DefaultSkillLoader)
    assert isinstance(app.state.mcp_manager, DefaultMCPClientManager)
    assert isinstance(app.state.sandbox_manager, DockerLocalSandboxManager)
    assert isinstance(app.state.orchestrator, DefaultAgentOrchestrator)
    assert app.state.llm_client is not None

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            # OpenAPI schema contains routes from ALL 8 routers + health/metrics
            r_openapi = await client.get("/openapi.json")
            assert r_openapi.status_code == 200
            paths = set(r_openapi.json()["paths"].keys())

            expected_paths = {
                "/v1/auth/me",
                "/v1/search",
                "/v1/rooms",
                "/v1/rooms/{room_id}/artifacts",
                "/v1/rooms/{room_id}/chats",
                "/v1/skills",
                "/v1/mcp-servers",
                "/v1/admin/audit-logs",
                "/health/live",
                "/health/ready",
                "/metrics",
            }
            missing = expected_paths - paths
            assert not missing, f"Missing expected routes in OpenAPI schema: {missing}"

            # Health & metrics endpoints work end-to-end
            r_live = await client.get("/health/live")
            assert r_live.status_code == 200
            assert r_live.json() == {"status": "ok"}

            r_ready = await client.get("/health/ready")
            assert r_ready.status_code == 200
            assert r_ready.json()["status"] == "ready"

            r_metrics = await client.get("/metrics")
            assert r_metrics.status_code == 200
            assert "workbench_http_requests_total" in r_metrics.text

            # Security headers enforced on /v1/*
            r_me = await client.get("/v1/auth/me")
            assert r_me.status_code == 200
            assert r_me.headers["x-content-type-options"] == "nosniff"
            assert r_me.headers["x-frame-options"] == "DENY"
            assert r_me.headers["referrer-policy"] == "no-referrer"
            assert "no-store" in r_me.headers["cache-control"].lower()
            assert r_me.headers["x-request-id"]


# ---------------------------------------------------------------------------
# 2. Full-Stack E2E User Flow Across All 8 Routers + HITL Resume + Audit Logs
# ---------------------------------------------------------------------------


async def test_full_stack_e2e_user_flow_with_hitl_and_audit(tmp_path: Path) -> None:
    """Exercise search proxy, room, pin, artifact, skill, MCP, SSE turn, HITL, and audit logs."""
    settings = _make_settings(tmp_path, sandbox_enabled=False)
    store = InMemoryWorkbenchStore()
    blob_store = LocalFSBlobStore(tmp_path / "blobs")
    vector_store = InMemoryRoomVectorStore()
    cipher = AESGCMEnvelopeCipher(settings.encryption.keys, active_key_id="k1")

    # Mock upstream Tracehound search service
    def _tracehound_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/search" and req.method == "POST":
            return httpx.Response(
                200,
                json={
                    "query": "checkout latency",
                    "took_ms": 12,
                    "total_returned": 1,
                    "results": [
                        {
                            "parent_doc_id": "runbooks/checkout-latency",
                            "source_type": "confluence",
                            "external_id": "CONF-42",
                            "title": "Checkout Latency Runbook",
                            "url": "https://confluence.corp.internal/pages/42",
                            "updated_at": "2026-12-01T00:00:00Z",
                            "score": 0.95,
                            "metadata": {},
                            "snippets": [],
                        }
                    ],
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    tracehound_client = httpx.AsyncClient(
        base_url="http://tracehound.internal:8000",
        transport=httpx.MockTransport(_tracehound_handler),
    )

    fake_mcp = _FakeMCPManager()
    mcp_tool_name = "mcp__deploy_service__deploy_release"
    scripted_llm = _ScriptedLLMClient(
        turns=[
            # Turn 1, step 1: agent calls built-in load_skill
            [
                LLMStreamChunk(
                    type="tool_call",
                    tool_call=LLMToolCall(
                        id="tc_skill_1",
                        name="load_skill",
                        arguments={"slug": "incident-triage"},
                    ),
                ),
                LLMStreamChunk(
                    type="usage",
                    usage=LLMUsage(prompt_tokens=40, completion_tokens=15),
                ),
                LLMStreamChunk(type="done", finish_reason="tool_calls"),
            ],
            # Turn 1, step 2: agent invokes custom MCP tool -> triggers HITL approval pause
            [
                LLMStreamChunk(
                    type="tool_call",
                    tool_call=LLMToolCall(
                        id="tc_mcp_1",
                        name=mcp_tool_name,
                        arguments={"service": "checkout-api", "tag": "v2.4.1"},
                    ),
                ),
                LLMStreamChunk(
                    type="usage",
                    usage=LLMUsage(prompt_tokens=60, completion_tokens=20),
                ),
                LLMStreamChunk(type="done", finish_reason="tool_calls"),
            ],
            # Resume turn after user approves tool call -> final assistant answer
            [
                LLMStreamChunk(
                    type="text_delta",
                    delta="Deployed checkout-api tag v2.4.1 after triage.",
                ),
                LLMStreamChunk(
                    type="usage",
                    usage=LLMUsage(prompt_tokens=80, completion_tokens=25),
                ),
                LLMStreamChunk(type="done", finish_reason="stop"),
            ],
        ]
    )

    # Omit orchestrator: create_app() wires DefaultAgentOrchestrator automatically!
    app = create_app(
        settings,
        store=store,
        blob_store=blob_store,
        vector_store=vector_store,
        cipher=cipher,
        llm_client=scripted_llm,
        mcp_manager=fake_mcp,
        tracehound_http_client=tracehound_client,
    )
    assert isinstance(app.state.orchestrator, DefaultAgentOrchestrator)

    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                # 1. Authenticate & acquire CSRF token
                r_me = await client.get("/v1/auth/me")
                assert r_me.status_code == 200
                me = r_me.json()
                assert me["subject"] == "e2e-admin"
                assert me["is_admin"] is True
                csrf_headers = {
                    "X-CSRF-Token": me["csrf_token"],
                    "Origin": "http://testserver",
                }

                # 2. Search proxy -> Tracehound
                r_search = await client.post(
                    "/v1/search",
                    json={"query": "checkout latency"},
                    headers=csrf_headers,
                )
                assert r_search.status_code == 200
                search_hit = r_search.json()["results"][0]
                assert search_hit["parent_doc_id"] == "runbooks/checkout-latency"

                # 3. Create Room
                r_room = await client.post(
                    "/v1/rooms",
                    json={
                        "name": "SEV-1 Checkout Incident",
                        "description": "Live triage workspace",
                        "visibility": "private",
                    },
                    headers=csrf_headers,
                )
                assert r_room.status_code == 201
                room_id = r_room.json()["id"]

                # 4. Pin Tracehound document to Room
                r_pin = await client.post(
                    f"/v1/rooms/{room_id}/pins",
                    json={
                        "parent_doc_id": search_hit["parent_doc_id"],
                        "title": search_hit["title"],
                        "source_type": search_hit["source_type"],
                        "url": search_hit["url"],
                        "note": "Primary runbook",
                    },
                    headers=csrf_headers,
                )
                assert r_pin.status_code == 201
                r_pins = await client.get(f"/v1/rooms/{room_id}/pins")
                assert r_pins.status_code == 200
                assert len(r_pins.json()["items"]) == 1

                # 5. Upload inline artifact & process indexing job via MediaWorker
                r_art = await client.post(
                    f"/v1/rooms/{room_id}/artifacts",
                    json={
                        "name": "latency-report.md",
                        "kind": "markdown",
                        "mime_type": "text/markdown",
                        "content": "# Latency Report\nP99 spiked to 1240ms in checkout-api.",
                        "change_summary": "Initial incident report",
                    },
                    headers=csrf_headers,
                )
                assert r_art.status_code == 201
                artifact_id = r_art.json()["id"]

                worker = MediaWorker(
                    store=store,
                    blob_store=blob_store,
                    vector_store=vector_store,
                    settings=settings,
                )
                pass_stats = await worker.run_once(run_gc=False)
                assert pass_stats.jobs_completed == 1

                r_preview = await client.get(f"/v1/artifacts/{artifact_id}/preview")
                assert r_preview.status_code == 200
                assert "1240ms" in r_preview.json()["content_text"]

                r_art_search = await client.post(
                    f"/v1/rooms/{room_id}/artifacts/search",
                    json={"query": "checkout-api latency"},
                    headers=csrf_headers,
                )
                assert r_art_search.status_code == 200
                assert len(r_art_search.json()["hits"]) >= 1

                # Room search parity: POST /v1/rooms/{room_id}/search returns both hits and items
                r_room_search = await client.post(
                    f"/v1/rooms/{room_id}/search",
                    json={"query": "checkout-api latency"},
                    headers=csrf_headers,
                )
                assert r_room_search.status_code == 200
                room_search_body = r_room_search.json()
                assert len(room_search_body["hits"]) >= 1
                assert room_search_body["hits"] == room_search_body["items"]

                # 6. Create SKILL.md & attach to room
                skill_md = (
                    "---\n"
                    "name: Incident Triage\n"
                    "slug: incident-triage\n"
                    "description: Standard SEV-1 triage checklist\n"
                    "tags: [sre, incident]\n"
                    "---\n\n"
                    "Always verify latency metrics before triggering a rollback or deploy.\n"
                )
                r_skill = await client.post(
                    "/v1/skills",
                    json={"skill_markdown": skill_md, "visibility": "private"},
                    headers=csrf_headers,
                )
                assert r_skill.status_code == 201
                skill_id = r_skill.json()["id"]

                r_attach_skill = await client.put(
                    f"/v1/rooms/{room_id}/skills",
                    json={"skill_ids": [skill_id]},
                    headers=csrf_headers,
                )
                assert r_attach_skill.status_code == 200
                assert skill_id in r_attach_skill.json()["skill_ids"]

                # 7. Register custom MCP server, store per-user secret, test & attach to room
                r_mcp = await client.post(
                    "/v1/mcp-servers",
                    json={
                        "name": "Deploy Service",
                        "url": "https://deploy.corp.internal/mcp",
                        "transport": "streamable_http",
                        "auth_mode": "user_secret",
                        "visibility": "private",
                    },
                    headers=csrf_headers,
                )
                assert r_mcp.status_code == 201
                mcp_id = r_mcp.json()["id"]

                r_secret = await client.put(
                    f"/v1/mcp-servers/{mcp_id}/credentials",
                    json={"secret_value": "pat-e2e-secret-token"},
                    headers=csrf_headers,
                )
                assert r_secret.status_code == 204
                assert r_secret.text == ""

                r_test_mcp = await client.post(
                    f"/v1/mcp-servers/{mcp_id}/test",
                    headers=csrf_headers,
                )
                assert r_test_mcp.status_code == 200
                test_mcp_body = r_test_mcp.json()
                assert test_mcp_body["ok"] is True, f"MCP test failed: {test_mcp_body}"
                assert r_test_mcp.json()["tools"][0]["name"] == "deploy_release"

                r_attach_mcp = await client.put(
                    f"/v1/rooms/{room_id}/mcp-servers",
                    json={"mcp_server_ids": [mcp_id]},
                    headers=csrf_headers,
                )
                assert r_attach_mcp.status_code == 200
                assert mcp_id in r_attach_mcp.json()["mcp_server_ids"]

                # 8. Create Chat & run SSE Turn -> pauses for HITL approval
                r_chat = await client.post(
                    f"/v1/rooms/{room_id}/chats",
                    json={"title": "Triage & Deploy"},
                    headers=csrf_headers,
                )
                assert r_chat.status_code == 201
                chat_id = r_chat.json()["id"]

                r_turn = await client.post(
                    f"/v1/chats/{chat_id}/turns",
                    json={
                        "content": "Run incident triage and deploy checkout-api v2.4.1",
                        "attached_artifact_ids": [artifact_id],
                        "enable_sandbox": False,
                    },
                    headers=csrf_headers,
                )
                assert r_turn.status_code == 200
                assert "text/event-stream" in r_turn.headers["content-type"]

                turn_events = _parse_sse_events(r_turn.text)
                event_names = [e["event"] for e in turn_events]
                assert "turn_started" in event_names
                assert "tool_call" in event_names
                assert "approval_required" in event_names
                assert "turn_completed" in event_names

                approval_evt = next(e for e in turn_events if e["event"] == "approval_required")
                approval_id = approval_evt["data"]["approval_id"]
                arguments_sha256 = approval_evt["data"]["arguments_sha256"]
                assert approval_evt["data"]["tool_name"] == "deploy_release"

                completed_evt = next(e for e in turn_events if e["event"] == "turn_completed")
                assert completed_evt["data"]["status"] == "awaiting_approval"
                # Custom MCP tool MUST NOT have executed before user approval!
                assert fake_mcp.tool_calls == []

                # Verify pending approval is exposed via GET /v1/chats/{chat_id}/messages
                r_msgs_paused = await client.get(f"/v1/chats/{chat_id}/messages")
                assert r_msgs_paused.status_code == 200
                pending_list = r_msgs_paused.json()["pending_approvals"]
                assert len(pending_list) == 1
                assert pending_list[0]["approval_id"] == approval_id

                # 9. Approve HITL tool call -> resumes SSE stream & executes MCP with caller secret
                r_approve = await client.post(
                    f"/v1/chats/{chat_id}/approvals/{approval_id}",
                    json={
                        "decision": "approve",
                        "arguments_sha256": arguments_sha256,
                    },
                    headers=csrf_headers,
                )
                assert r_approve.status_code == 200
                resume_events = _parse_sse_events(r_approve.text)
                resume_names = [e["event"] for e in resume_events]
                assert "tool_result" in resume_names
                assert "text_delta" in resume_names
                assert "turn_completed" in resume_names

                final_completed = next(e for e in resume_events if e["event"] == "turn_completed")
                assert final_completed["data"]["status"] == "completed"

                # Verify MCP tool ran with caller's decrypted secret and exact arguments
                assert len(fake_mcp.tool_calls) == 1
                assert fake_mcp.tool_calls[0]["tool_name"] == "deploy_release"
                assert fake_mcp.tool_calls[0]["user_subject"] == "e2e-admin"
                assert fake_mcp.tool_calls[0]["user_secret"] == "pat-e2e-secret-token"
                assert fake_mcp.tool_calls[0]["arguments"] == {
                    "service": "checkout-api",
                    "tag": "v2.4.1",
                }

                # Verify persisted messages & zero remaining pending approvals
                r_msgs_done = await client.get(f"/v1/chats/{chat_id}/messages")
                assert r_msgs_done.status_code == 200
                assert r_msgs_done.json()["pending_approvals"] == []
                assistant_msgs = [
                    m for m in r_msgs_done.json()["items"] if m["role"] == "assistant"
                ]
                assert len(assistant_msgs) == 1
                assert assistant_msgs[0]["status"] == "completed"
                assert "Deployed checkout-api tag v2.4.1" in assistant_msgs[0]["content"]

                # 10. Verify cursor pagination parity on chats & messages + admin endpoints
                r_chat2 = await client.post(
                    f"/v1/rooms/{room_id}/chats",
                    json={"title": "Follow-up Chat"},
                    headers=csrf_headers,
                )
                assert r_chat2.status_code == 201

                r_chats_p1 = await client.get(f"/v1/rooms/{room_id}/chats?limit=1")
                assert r_chats_p1.status_code == 200
                c_p1 = r_chats_p1.json()
                assert len(c_p1["items"]) == 1
                assert c_p1["next_cursor"] == "1"

                r_chats_p2 = await client.get(
                    f"/v1/rooms/{room_id}/chats?limit=1&cursor={c_p1['next_cursor']}"
                )
                assert r_chats_p2.status_code == 200
                c_p2 = r_chats_p2.json()
                assert len(c_p2["items"]) == 1
                assert c_p2["items"][0]["id"] != c_p1["items"][0]["id"]

                r_msgs_p1 = await client.get(f"/v1/chats/{chat_id}/messages?limit=1")
                assert r_msgs_p1.status_code == 200
                m_p1 = r_msgs_p1.json()
                assert len(m_p1["items"]) == 1
                assert m_p1["next_cursor"] is not None

                r_msgs_p2 = await client.get(
                    f"/v1/chats/{chat_id}/messages?limit=1&cursor={m_p1['next_cursor']}"
                )
                assert r_msgs_p2.status_code == 200
                m_p2 = r_msgs_p2.json()
                assert len(m_p2["items"]) == 1
                assert m_p2["items"][0]["seq"] > m_p1["items"][0]["seq"]

                r_bad_cursor = await client.get(f"/v1/chats/{chat_id}/messages?cursor=notanint")
                assert r_bad_cursor.status_code == 422
                assert r_bad_cursor.json()["error"]["code"] == "INVALID_CURSOR"

                # Admin sandboxes pool_stats/stats parity & terminate route
                sb_id = uuid4()
                sb_kid, sb_ct = cipher.encrypt(
                    b"admin-sb-token",
                    aad=sandbox_token_aad(sb_id, "e2e-admin"),
                )
                now = datetime.now(timezone.utc)
                await store.create_sandbox_session(
                    SandboxSessionRecord(
                        id=sb_id,
                        room_id=UUID(room_id),
                        chat_id=UUID(chat_id),
                        user_subject="e2e-admin",
                        session_id=None,
                        backend="docker",
                        pod_or_container_id="ctr-e2e-1",
                        runner_endpoint="http://172.18.0.9:8088",
                        encrypted_runner_token=sb_ct,
                        key_id=sb_kid,
                        status="active",
                        last_active_at=now,
                        idle_expires_at=now + timedelta(minutes=20),
                        max_expires_at=now + timedelta(hours=2),
                        created_at=now,
                    )
                )
                r_admin_sbs = await client.get("/v1/admin/sandboxes")
                assert r_admin_sbs.status_code == 200
                sbs_body = r_admin_sbs.json()
                assert len(sbs_body["items"]) == 1
                assert sbs_body["pool_stats"] == sbs_body["stats"]
                assert sbs_body["pool_stats"]["active_count"] == 1

                r_admin_term = await client.post(
                    f"/v1/admin/sandboxes/{sb_id}/terminate",
                    headers=csrf_headers,
                )
                assert r_admin_term.status_code == 200
                assert r_admin_term.json()["status"] == "terminated"

                # Admin MCP catalog create (POST) + update (PATCH) parity
                r_cat_post = await client.post(
                    "/v1/admin/mcp-catalog",
                    json={
                        "slug": "pagerduty-org",
                        "name": "PagerDuty MCP",
                        "url": "https://pagerduty.corp.internal/mcp",
                        "transport": "streamable_http",
                        "auth_mode": "okta_passthrough",
                        "tool_policy": {
                            "auto_approve_tools": ["list_incidents"],
                            "trust_readonly_hint": True,
                        },
                    },
                    headers=csrf_headers,
                )
                assert r_cat_post.status_code == 201
                cat_id = r_cat_post.json()["id"]

                r_cat_patch = await client.patch(
                    f"/v1/admin/mcp-catalog/{cat_id}",
                    json={"name": "PagerDuty Org MCP"},
                    headers=csrf_headers,
                )
                assert r_cat_patch.status_code == 200
                assert r_cat_patch.json()["name"] == "PagerDuty Org MCP"

                # 11. Verify cross-workstream audit logs via Admin API
                r_audit = await client.get("/v1/admin/audit-logs")
                assert r_audit.status_code == 200
                actions = {entry["action"] for entry in r_audit.json()["items"]}
                assert "room.create" in actions
                assert "room.pin.create" in actions
                assert "artifact.inline_upload" in actions
                assert "mcp_server.created" in actions
                assert "admin.sandbox.terminate" in actions
                assert "admin.mcp_catalog.update" in actions
    finally:
        await tracehound_client.aclose()


# ---------------------------------------------------------------------------
# 3. CLI Smoke Tests (--help, run_migrations, run_soft_delete_gc_once, worker)
# ---------------------------------------------------------------------------


def test_cli_commands_help_and_imports() -> None:
    """Verify root CLI and every subcommand import & invoke --help cleanly."""
    runner = CliRunner()
    root_res = runner.invoke(cli_app, ["--help"])
    assert root_res.exit_code == 0

    for subcmd in ("serve-api", "run-worker", "migrate", "rekey", "gc"):
        assert subcmd in root_res.stdout
        sub_res = runner.invoke(cli_app, [subcmd, "--help"])
        assert sub_res.exit_code == 0, f"{subcmd} --help failed: {sub_res.output}"


async def test_cli_migrations_gc_and_worker_service_smoke(tmp_path: Path) -> None:
    """Verify run_migrations, run_soft_delete_gc_once, and run_worker_service (with reaper)."""
    settings = _make_settings(tmp_path, sandbox_enabled=True)
    store = InMemoryWorkbenchStore()
    blob_store = LocalFSBlobStore(tmp_path / "blobs")
    vector_store = InMemoryRoomVectorStore()
    cipher = AESGCMEnvelopeCipher(settings.encryption.keys, active_key_id="k1")

    # 1. Migrations + idempotency + built-in Tracehound MCP seed
    mig1 = await run_migrations(settings, store=store, vector_store=vector_store)
    assert mig1["status"] == "ok"
    assert mig1["builtin_mcp_slug"] == BUILTIN_TRACEHOUND_MCP_SLUG

    mig2 = await run_migrations(settings, store=store, vector_store=vector_store)
    assert mig2["builtin_mcp_id"] == mig1["builtin_mcp_id"]

    # 2. Seed an expired soft-deleted artifact for GC & an expired sandbox for SandboxReaper
    room = await store.create_room(name="GC Room", owner_subject="u1", storage_quota_bytes=10_000)
    art = await store.create_or_get_artifact(
        room_id=room.id,
        name="stale.txt",
        mime_type="text/plain",
        kind="text",
        created_by="u1",
    )
    assert await store.reserve_room_quota(room.id, 12) is True
    ver = await store.allocate_next_artifact_version(
        artifact_id=art.id,
        room_id=room.id,
        pending_key=None,
        storage_key=None,
        expected_size_bytes=12,
        expected_mime_type="text/plain",
        created_by="u1",
        upload_status="completing",
        processing_status="ready",
    )
    raw_key = f"rooms/{room.id}/artifacts/{art.id}/v1/raw"
    await blob_store.put_bytes(raw_key, b"stale-bytes!", content_type="application/octet-stream")
    await store.finalize_artifact_version_upload(
        ver.id,
        storage_key=raw_key,
        size_bytes=12,
        content_sha256="abc123",
        mime_type="text/plain",
        processing_status="ready",
    )
    await vector_store.upsert_artifact_chunks(
        room.id, art.id, 1, [ArtifactChunk(chunk_index=0, text="stale content")]
    )
    store.artifacts[art.id] = store.artifacts[art.id].model_copy(
        update={"deleted_at": datetime.now(timezone.utc) - timedelta(days=31)}
    )

    gc_summary = await run_soft_delete_gc_once(
        settings,
        store=store,
        blob_store=blob_store,
        vector_store=vector_store,
    )
    assert gc_summary["artifacts_deleted"] == 1
    assert gc_summary["bytes_reclaimed"] == 12
    assert await blob_store.head_object(raw_key) is None
    assert await vector_store.search(room.id, "stale content") == []

    # 3. Worker service once-pass wires MediaWorker + SoftDeleteGC + SandboxReaper
    sb_id = uuid4()
    chat = await store.create_chat(room.id, "u1", title="Sandbox Chat")
    key_id, enc_token = cipher.encrypt(
        b"ephemeral-runner-token",
        aad=sandbox_token_aad(sb_id, "u1"),
    )
    past = datetime.now(timezone.utc) - timedelta(hours=3)
    await store.create_sandbox_session(
        SandboxSessionRecord(
            id=sb_id,
            room_id=room.id,
            chat_id=chat.id,
            user_subject="u1",
            session_id=None,
            backend="docker",
            pod_or_container_id="ctr-expired-1",
            runner_endpoint="http://172.18.0.5:8088",
            encrypted_runner_token=enc_token,
            key_id=key_id,
            status="active",
            last_active_at=past,
            idle_expires_at=past + timedelta(minutes=20),
            max_expires_at=past + timedelta(hours=2),
            created_at=past,
        )
    )
    fake_sb_mgr = _FakeSandboxManager()
    worker_stats = await run_worker_service(
        settings,
        once=True,
        store=store,
        blob_store=blob_store,
        vector_store=vector_store,
        cipher=cipher,
        sandbox_manager=fake_sb_mgr,
    )
    assert worker_stats is not None
    assert sb_id in fake_sb_mgr.released_ids
    assert fake_sb_mgr.reap_calls == 1
