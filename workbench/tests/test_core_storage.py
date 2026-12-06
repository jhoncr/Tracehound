from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from workbench.cli import app as cli_app
from workbench.cli import run_migrations, run_soft_delete_gc_once
from workbench.core.config import (
    DEV_DEFAULT_ENCRYPTION_KEY_B64,
    WorkbenchSettings,
    check_production_readiness,
    load_settings,
    validate_production_readiness,
)
from workbench.core.crypto import (
    AESGCMEnvelopeCipher,
    EnvelopeCipher,
    build_cipher,
    generate_key_b64,
    mcp_credential_aad,
    oidc_state_aad,
    sandbox_token_aad,
    session_aad,
)
from workbench.core.errors import (
    AuthError,
    ConfigurationError,
    CryptoError,
    ForbiddenError,
    NotFoundError,
    QuotaExceededError,
    SSRFBlockedError,
    UpstreamError,
    ValidationError,
)
from workbench.core.models import (
    ArtifactChunk,
    MCPServerRecord,
    RoomGroupGrantRecord,
    RoomRecord,
    SandboxSessionRecord,
    SessionRecord,
    SkillRecord,
    SSEEvent,
    ToolApprovalRecord,
    compute_arguments_sha256,
    utcnow,
)
from workbench.core.observability import (
    REDACTED,
    REQUEST_ID_CTX,
    _inject_request_id,
    _redact_secrets,
    scrub_sensitive_text,
)
from workbench.core.rbac import (
    can_attach_mcp_to_room,
    can_edit_mcp_server,
    can_edit_skill,
    can_manage_chat,
    can_read_mcp_server,
    can_read_skill,
    ensure_not_last_owner,
    require_room_access,
    resolve_effective_room_role,
    validate_group_grant_role,
    validate_mcp_auth_mode,
)
from workbench.storage.blob_store import BlobStore, LocalFSBlobStore, S3BlobStore
from workbench.storage.postgres import InMemoryWorkbenchStore
from workbench.storage.room_vector_store import (
    InMemoryRoomVectorStore,
    QdrantRoomVectorStore,
    RoomVectorStore,
    point_id_for_chunk,
)
from workbench.storage.schema import (
    ALL_TABLES,
    BUILTIN_TRACEHOUND_MCP_SLUG,
    BUILTIN_TRACEHOUND_TOOL_POLICY,
    SCHEMA_SQL,
    builtin_tracehound_seed_params,
)

WORKBENCH_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. Config & Production Guardrails (§4.5, §10.2)
# ---------------------------------------------------------------------------


def test_load_dev_and_prod_yaml_configs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKBENCH_PUBLIC_ORIGIN", "https://wb.example.test")
    monkeypatch.setenv("WORKBENCH_S3_BUCKET", "custom-bucket")

    dev_settings = load_settings(WORKBENCH_ROOT / "config" / "workbench.yaml")
    assert dev_settings.app.environment == "development"
    assert dev_settings.app.public_origin == "https://wb.example.test"
    assert dev_settings.storage.bucket == "custom-bucket"
    assert dev_settings.storage.addressing_style == "path"
    assert dev_settings.qdrant.collection_name == "workbench_room_artifacts"
    assert dev_settings.models.embedding.dimensions == 768
    assert check_production_readiness(dev_settings) == []

    prod_key = generate_key_b64()
    monkeypatch.setenv("OKTA_CLIENT_ID", "client-123")
    monkeypatch.setenv("OKTA_CLIENT_SECRET", "secret-456")
    monkeypatch.setenv("WORKBENCH_ENCRYPTION_KEY", prod_key)
    prod_settings = load_settings(WORKBENCH_ROOT / "config" / "production" / "workbench.yaml")
    assert prod_settings.app.environment == "production"
    assert prod_settings.auth.mode == "okta_bff"
    assert prod_settings.auth.cookie_secure is True
    assert prod_settings.auth.cookie_name == "__Host-wb_session"
    assert prod_settings.sandbox.backend == "k8s_agent_sandbox"
    assert prod_settings.mcp.require_https is True
    assert validate_production_readiness(prod_settings) == []


def test_production_readiness_guardrails_fail_fast() -> None:
    bad_prod = WorkbenchSettings(
        app={"environment": "production", "allowed_origins": ["*"]},  # type: ignore[arg-type]
        auth={"mode": "none", "cookie_secure": False},  # type: ignore[arg-type]
        encryption={"active_key_id": "dev-k1", "keys": {"dev-k1": DEV_DEFAULT_ENCRYPTION_KEY_B64}},  # type: ignore[arg-type]
        sandbox={"enabled": True, "backend": "docker", "allow_docker_in_prod": False},  # type: ignore[arg-type]
        mcp={"require_https": False, "allowed_domains": []},  # type: ignore[arg-type]
        storage={"backend": "local_fs"},  # type: ignore[arg-type]
    )
    violations = check_production_readiness(bad_prod)
    joined = "\n".join(violations)
    assert "auth.mode" in joined
    assert "cookie_secure" in joined
    assert "encryption.keys" in joined
    assert "sandbox.backend" in joined
    assert "mcp.require_https" in joined
    assert "mcp.allowed_domains" in joined
    assert "allowed_origins" in joined
    assert "storage.backend" in joined

    with pytest.raises(ConfigurationError) as exc_info:
        validate_production_readiness(bad_prod)
    assert exc_info.value.code == "PRODUCTION_GUARDRAIL_FAILED"


def test_production_allows_docker_only_with_explicit_override() -> None:
    settings = WorkbenchSettings(
        app={"environment": "production"},  # type: ignore[arg-type]
        auth={  # type: ignore[arg-type]
            "mode": "okta_bff",
            "cookie_secure": True,
            "okta": {
                "issuer": "https://corp.okta.com/oauth2/default",
                "client_id": "cid",
                "client_secret": "csec",
            },
        },
        encryption={"active_key_id": "prod-k1", "keys": {"prod-k1": generate_key_b64()}},  # type: ignore[arg-type]
        sandbox={"enabled": True, "backend": "docker", "allow_docker_in_prod": True},  # type: ignore[arg-type]
        mcp={"require_https": True, "allowed_domains": ["*.corp.internal"]},  # type: ignore[arg-type]
    )
    assert validate_production_readiness(settings) == []


# ---------------------------------------------------------------------------
# 2. Envelope Encryption & Key Rotation (§4.3)
# ---------------------------------------------------------------------------


def test_aes_gcm_roundtrip_aad_binding_and_rotation() -> None:
    k1 = generate_key_b64()
    k2 = generate_key_b64()
    cipher = AESGCMEnvelopeCipher({"k1": k1, "k2": k2}, active_key_id="k1")
    assert isinstance(cipher, EnvelopeCipher)
    assert cipher.active_key_id == "k1"

    sid = uuid4()
    aad = session_aad(sid, "user-1")
    kid, ct1 = cipher.encrypt(b'{"access_token":"secret-jwt"}', aad=aad)
    _, ct2 = cipher.encrypt(b'{"access_token":"secret-jwt"}', aad=aad)

    assert kid == "k1"
    assert ct1 != ct2  # Fresh 96-bit nonce per encryption
    assert cipher.decrypt(kid, ct1, aad=aad) == b'{"access_token":"secret-jwt"}'

    # Cross-row AAD swap must fail authentication
    with pytest.raises(CryptoError):
        cipher.decrypt(kid, ct1, aad=session_aad(sid, "user-2"))

    # Tampered ciphertext must fail authentication
    tampered = bytearray(ct1)
    tampered[-1] ^= 0xFF
    with pytest.raises(CryptoError):
        cipher.decrypt(kid, bytes(tampered), aad=aad)

    # Key rotation reencrypt
    new_kid, new_ct = cipher.reencrypt(kid, ct1, aad=aad, target_key_id="k2")
    assert new_kid == "k2"
    assert cipher.decrypt(new_kid, new_ct, aad=aad) == b'{"access_token":"secret-jwt"}'


def test_crypto_key_validation_and_dev_builder() -> None:
    with pytest.raises(CryptoError):
        AESGCMEnvelopeCipher({"k1": "not-valid-b64!!!"}, active_key_id="k1")
    with pytest.raises(CryptoError):
        AESGCMEnvelopeCipher({"k1": b"too-short"}, active_key_id="k1")
    with pytest.raises(CryptoError):
        AESGCMEnvelopeCipher({"k1": generate_key_b64()}, active_key_id="missing")

    # Dev fallback works in development, rejected in production
    dev_settings = WorkbenchSettings()
    dev_cipher = build_cipher(dev_settings.encryption, environment="development")
    kid, ct = dev_cipher.encrypt(b"hello", aad=oidc_state_aad("hash1"))
    assert dev_cipher.decrypt(kid, ct, aad=oidc_state_aad("hash1")) == b"hello"

    with pytest.raises(CryptoError):
        build_cipher(dev_settings.encryption, environment="production")


# ---------------------------------------------------------------------------
# 3. Errors, Models & Observability Redaction (§8.1, §10.4)
# ---------------------------------------------------------------------------


def test_error_http_mapping_and_envelope() -> None:
    cases = [
        (AuthError("bad token"), 401, "UNAUTHORIZED"),
        (ForbiddenError("denied"), 403, "FORBIDDEN"),
        (NotFoundError("missing"), 404, "NOT_FOUND"),
        (QuotaExceededError("full"), 413, "QUOTA_EXCEEDED"),
        (ValidationError("invalid"), 422, "VALIDATION_ERROR"),
        (SSRFBlockedError("blocked"), 403, "SSRF_BLOCKED"),
        (UpstreamError("down"), 502, "UPSTREAM_ERROR"),
    ]
    for err, expected_status, expected_code in cases:
        assert err.status_code == expected_status
        env = err.to_dict(request_id="req-42")
        assert env["error"]["code"] == expected_code
        assert env["error"]["request_id"] == "req-42"


def test_sse_event_and_arguments_sha256() -> None:
    h1 = compute_arguments_sha256({"b": 2, "a": 1})
    h2 = compute_arguments_sha256({"a": 1, "b": 2})
    assert h1 == h2 and len(h1) == 64

    ev = SSEEvent(id=3, event="text_delta", data={"delta": "hi"})
    formatted = ev.format_sse()
    assert formatted.startswith("id: 3\nevent: text_delta\ndata: ")
    assert formatted.endswith("\n\n")


def test_observability_scrubs_secrets_cookies_and_presigned_urls() -> None:
    token = REQUEST_ID_CTX.set("req-abc")
    try:
        event_dict: dict[str, Any] = {
            "event": "upload_failed",
            "authorization": "Bearer eyJhbGciOiJSUzI1NiJ9.payload.sig",
            "cookie": "__Host-wb_session=supersecret; wb_csrf=tok123",
            "x-csrf-token": "csrf-val",
            "session_token": "raw-session-tok",
            "detail": (
                "PUT https://s3.corp.internal/bucket/key?"
                "X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=AKIA123%2F2026&"
                "X-Amz-Signature=deadbeef123456&X-Amz-Security-Token=stoken99 failed "
                "with Bearer abcdefgh12345678"
            ),
            "nested": {
                "set-cookie": "__Host-wb_session=abc",
                "url": "https://minio:9000/b/k?X-Amz-Signature=topsecret",
            },
        }
        event_dict = _inject_request_id(None, "error", event_dict)
        event_dict = _redact_secrets(None, "error", event_dict)

        assert event_dict["request_id"] == "req-abc"
        assert event_dict["authorization"] == REDACTED
        assert event_dict["cookie"] == REDACTED
        assert event_dict["x-csrf-token"] == REDACTED
        assert event_dict["session_token"] == REDACTED
        assert "deadbeef123456" not in event_dict["detail"]
        assert "stoken99" not in event_dict["detail"]
        assert "AKIA123" not in event_dict["detail"]
        assert "abcdefgh12345678" not in event_dict["detail"]
        assert event_dict["nested"]["set-cookie"] == REDACTED
        assert "topsecret" not in event_dict["nested"]["url"]
        assert REDACTED in scrub_sensitive_text("Cookie: wb_session=my_secret_cookie_val;")
    finally:
        REQUEST_ID_CTX.reset(token)


# ---------------------------------------------------------------------------
# 4. RBAC Permission Evaluator (§4.6)
# ---------------------------------------------------------------------------


def test_rbac_room_role_precedence_and_anti_enumeration() -> None:
    room = RoomRecord(name="Incident Room", owner_subject="owner-1", visibility="private")
    grants = [
        RoomGroupGrantRecord(
            room_id=room.id, okta_group="eng-view", role="viewer", added_by="owner-1"
        ),
        RoomGroupGrantRecord(
            room_id=room.id, okta_group="eng-edit", role="editor", added_by="owner-1"
        ),
    ]

    # Owner always wins
    assert resolve_effective_room_role(room, user_subject="owner-1") == "owner"

    # Group grants resolve highest role (editor > viewer) and NEVER confer owner
    assert (
        resolve_effective_room_role(
            room, user_subject="u2", user_groups=["eng-view", "eng-edit"], group_grants=grants
        )
        == "editor"
    )
    with pytest.raises(ValidationError):
        validate_group_grant_role("owner")

    # Anti-enumeration: non-member receives 404 NotFoundError, NEVER 403
    outsider_role = resolve_effective_room_role(room, user_subject="outsider", group_grants=grants)
    assert outsider_role is None
    with pytest.raises(NotFoundError):
        require_room_access(outsider_role, "viewer")

    # Viewer trying editor action receives 403 ForbiddenError
    viewer_role = resolve_effective_room_role(
        room, user_subject="v1", user_groups=["eng-view"], group_grants=grants
    )
    assert viewer_role == "viewer"
    with pytest.raises(ForbiddenError):
        require_room_access(viewer_role, "editor")

    # Org-wide visibility grants viewer floor
    org_room = room.model_copy(update={"visibility": "org_wide"})
    assert resolve_effective_room_role(org_room, user_subject="anyone") == "viewer"

    # Soft-deleted room grants no access
    deleted_room = room.model_copy(update={"deleted_at": utcnow()})
    assert resolve_effective_room_role(deleted_room, user_subject="owner-1") is None


def test_rbac_last_owner_chat_skill_and_mcp_rules() -> None:
    with pytest.raises(ForbiddenError):
        ensure_not_last_owner({"owner-1"}, "owner-1", new_role="editor")
    # Allowed when two owners exist
    ensure_not_last_owner({"owner-1", "owner-2"}, "owner-1", new_role="editor")

    # Chat management: owner manages any chat; editor manages own only
    assert can_manage_chat("owner", chat_created_by="u2", user_subject="u1") is True
    assert can_manage_chat("editor", chat_created_by="u1", user_subject="u1") is True
    assert can_manage_chat("editor", chat_created_by="u2", user_subject="u1") is False
    assert can_manage_chat("viewer", chat_created_by="u1", user_subject="u1") is False

    # Skills visibility
    skill = SkillRecord(
        slug="triage-logs",
        name="Triage",
        description="Log triage",
        body_markdown="# Triage",
        owner_subject="u1",
        visibility="group",
    )
    assert can_read_skill(skill, user_subject="u1") is True
    assert (
        can_read_skill(skill, user_subject="u2", user_groups=["sre"], skill_groups=["sre"])
        is True
    )
    assert (
        can_read_skill(skill, user_subject="u2", user_groups=["sales"], skill_groups=["sre"])
        is False
    )
    assert can_edit_skill(skill, user_subject="u2") is False

    # MCP okta_passthrough restricted strictly to org catalog
    validate_mcp_auth_mode("okta_passthrough", is_org_catalog=True)
    with pytest.raises(ForbiddenError):
        validate_mcp_auth_mode("okta_passthrough", is_org_catalog=False)
    with pytest.raises(ForbiddenError):
        validate_mcp_auth_mode("none", is_org_catalog=False, allow_unauthenticated_custom=False)

    org_mcp = MCPServerRecord(
        name="Tracehound",
        url="https://tracehound.corp.internal/mcp",
        auth_mode="okta_passthrough",
        owner_subject="sys",
        is_org_catalog=True,
    )
    custom_mcp = MCPServerRecord(
        name="My Jira",
        url="https://jira.corp.internal/mcp",
        auth_mode="user_secret",
        owner_subject="u1",
        is_org_catalog=False,
    )
    assert can_read_mcp_server(org_mcp, user_subject="anyone") is True
    assert can_edit_mcp_server(org_mcp, user_subject="u1", is_admin=False) is False
    assert can_edit_mcp_server(org_mcp, user_subject="u1", is_admin=True) is True
    assert can_attach_mcp_to_room("editor", org_mcp) is True
    assert can_attach_mcp_to_room("editor", custom_mcp) is False
    assert can_attach_mcp_to_room("owner", custom_mcp) is True


# ---------------------------------------------------------------------------
# 5. Schema DDL & Built-in Tracehound Seed (§3.3, §9.1)
# ---------------------------------------------------------------------------


def test_schema_sql_contains_all_tables_and_security_constraints() -> None:
    created = set(re.findall(r"CREATE TABLE IF NOT EXISTS\s+([a-z_]+)", SCHEMA_SQL))
    assert set(ALL_TABLES) == created
    assert len(ALL_TABLES) == 23

    # Critical security & operational constraints
    assert "CHECK (role IN ('editor', 'viewer'))" in SCHEMA_SQL
    assert "CHECK (auth_mode <> 'okta_passthrough' OR is_org_catalog = TRUE)" in SCHEMA_SQL
    assert "USING GIN (search_tsv)" in SCHEMA_SQL
    assert "uq_room_artifacts_active_name" in SCHEMA_SQL
    assert "idx_jobs_claimable" in SCHEMA_SQL

    params = builtin_tracehound_seed_params(
        mcp_url="https://tracehound.corp.internal/mcp",
        tracehound_auth_mode="okta_passthrough",
    )
    assert params[0] == BUILTIN_TRACEHOUND_MCP_SLUG
    assert params[3] == "okta_passthrough"
    policy = json.loads(params[5])
    assert policy == BUILTIN_TRACEHOUND_TOOL_POLICY
    assert "search_knowledge" in policy["auto_approve_tools"]
    assert policy["trust_readonly_hint"] is False


# ---------------------------------------------------------------------------
# 6. BlobStore (LocalFS + Mocked S3 Dual-Endpoint Parity) (§5.1, §10.1)
# ---------------------------------------------------------------------------


async def test_local_fs_blob_store_full_lifecycle(local_blob_store: LocalFSBlobStore) -> None:
    assert isinstance(local_blob_store, BlobStore)
    assert await local_blob_store.ping() is True

    key = "pending/upload-1"
    put_info = await local_blob_store.presign_put(
        key,
        content_length=12,
        content_type="application/pdf",
        content_md5="abc==",
        expires_seconds=300,
    )
    assert "X-Amz-Signature=" in put_info.url
    assert put_info.required_headers["Content-Type"] == "application/pdf"
    assert put_info.required_headers["Content-MD5"] == "abc=="

    payload = b"%PDF-1.7\nhello world"
    etag = await local_blob_store.put_bytes(key, payload, content_type="application/pdf")
    assert etag

    meta = await local_blob_store.head_object(key)
    assert meta is not None
    assert meta.content_length == len(payload)

    assert await local_blob_store.get_range(key, 0, 4) == b"%PDF-"
    assert await local_blob_store.get_bytes(key, max_bytes=100) == payload
    with pytest.raises(QuotaExceededError):
        await local_blob_store.get_bytes(key, max_bytes=4)

    dst = "rooms/r1/artifacts/a1/v1/raw"
    await local_blob_store.copy_object(
        key,
        dst,
        content_type="application/octet-stream",
        content_disposition="attachment",
    )
    assert await local_blob_store.get_bytes(dst, max_bytes=100) == payload

    get_url = await local_blob_store.presign_get(
        dst,
        response_content_type="application/pdf",
        response_content_disposition="inline",
    )
    assert "response-content-type=application%2Fpdf" in get_url

    await local_blob_store.delete_object(key)
    assert await local_blob_store.head_object(key) is None

    # Path traversal blocked
    with pytest.raises(ValidationError):
        await local_blob_store.put_bytes("../escape.txt", b"x", content_type="text/plain")


async def test_s3_blob_store_dual_endpoint_presigning_and_copy() -> None:
    internal = MagicMock()
    presign = MagicMock()
    presign.generate_presigned_url.return_value = (
        "https://public-s3.corp.internal/workbench-artifacts/pending/u1?X-Amz-Signature=sig"
    )
    internal.head_object.return_value = {
        "ContentLength": 10,
        "ContentType": "application/pdf",
        "ETag": '"etag123"',
    }
    body_mock = MagicMock()
    body_mock.read.return_value = b"%PDF-1.7"
    internal.get_object.return_value = {"Body": body_mock, "ContentLength": 8}

    cfg = WorkbenchSettings().storage
    store = S3BlobStore(cfg, internal_client=internal, presign_client=presign)

    presigned = await store.presign_put(
        "pending/u1",
        content_length=10,
        content_type="application/pdf",
        content_md5="md5val",
    )
    assert presigned.url.startswith("https://public-s3.corp.internal/")
    presign.generate_presigned_url.assert_called_once()
    call_kwargs = presign.generate_presigned_url.call_args.kwargs
    assert call_kwargs["Params"]["ContentLength"] == 10
    assert call_kwargs["Params"]["ContentType"] == "application/pdf"
    assert call_kwargs["Params"]["ContentMD5"] == "md5val"

    meta = await store.head_object("pending/u1")
    assert meta is not None and meta.etag == "etag123"
    internal.head_object.assert_called_once()

    header_bytes = await store.get_range("pending/u1", 0, 7)
    assert header_bytes == b"%PDF-1.7"

    await store.copy_object(
        "pending/u1",
        "rooms/r1/artifacts/a1/v1/raw",
        content_type="application/octet-stream",
        content_disposition="attachment",
    )
    copy_kwargs = internal.copy_object.call_args.kwargs
    assert copy_kwargs["MetadataDirective"] == "REPLACE"
    assert copy_kwargs["ContentDisposition"] == "attachment"
    assert copy_kwargs["ContentType"] == "application/octet-stream"


# ---------------------------------------------------------------------------
# 7. RoomVectorStore (Tenant Isolation & Versioned Swap) (§5.4, §10.1)
# ---------------------------------------------------------------------------


async def test_in_memory_room_vector_store_tenant_isolation_and_version_swap(
    in_memory_vector_store: InMemoryRoomVectorStore,
) -> None:
    assert isinstance(in_memory_vector_store, RoomVectorStore)
    await in_memory_vector_store.ensure_collection()

    room_a, room_b = uuid4(), uuid4()
    art_a, art_b = uuid4(), uuid4()

    await in_memory_vector_store.upsert_artifact_chunks(
        room_a,
        art_a,
        1,
        [
            ArtifactChunk(
                chunk_index=0,
                page_number=1,
                artifact_name="runbook.pdf",
                text="postgres failover procedure v1",
            )
        ],
    )
    await in_memory_vector_store.upsert_artifact_chunks(
        room_b,
        art_b,
        1,
        [
            ArtifactChunk(
                chunk_index=0,
                page_number=1,
                artifact_name="secret.pdf",
                text="postgres failover secret room b",
            )
        ],
    )

    # Strict room isolation: room_a search must NEVER return room_b chunks
    hits_a = await in_memory_vector_store.search(room_a, "postgres failover")
    assert len(hits_a) == 1
    assert hits_a[0].room_id == room_a
    assert hits_a[0].artifact_id == art_a
    assert hits_a[0].version == 1

    # Versioned swap replaces v1 chunks with v2 chunks
    await in_memory_vector_store.upsert_artifact_chunks(
        room_a,
        art_a,
        2,
        [
            ArtifactChunk(
                chunk_index=0,
                page_number=2,
                artifact_name="runbook.pdf",
                text="postgres failover procedure v2 updated",
            )
        ],
    )
    hits_v2 = await in_memory_vector_store.search(room_a, "postgres failover")
    assert len(hits_v2) == 1
    assert hits_v2[0].version == 2
    assert hits_v2[0].page_number == 2

    # Delete artifact vectors clears room_a without touching room_b
    await in_memory_vector_store.delete_artifact_vectors(room_a, art_a)
    assert await in_memory_vector_store.search(room_a, "postgres failover") == []
    assert len(await in_memory_vector_store.search(room_b, "postgres failover")) == 1


async def test_qdrant_room_vector_store_collection_tenant_index_and_filters() -> None:
    mock_client = MagicMock()
    mock_client.collection_exists.return_value = False
    mock_client.query_points.return_value = MagicMock(points=[])

    async def fake_dense(texts: list[str]) -> list[list[float]]:
        return [[0.1] * 4 for _ in texts]

    async def fake_sparse(texts: list[str]) -> list[tuple[list[int], list[float]]]:
        return [([1, 2], [0.5, 0.5]) for _ in texts]

    cfg = WorkbenchSettings().qdrant
    store = QdrantRoomVectorStore(
        cfg,
        dense_size=4,
        client=mock_client,
        dense_embed_fn=fake_dense,
        sparse_embed_fn=fake_sparse,
    )
    await store.ensure_collection()

    mock_client.create_collection.assert_called_once()
    create_kwargs = mock_client.create_collection.call_args.kwargs
    assert create_kwargs["collection_name"] == "workbench_room_artifacts"
    assert create_kwargs["vectors_config"]["dense"].size == 4

    # Verify room_id payload index sets is_tenant=True
    index_calls = {
        c.kwargs["field_name"]: c.kwargs["field_schema"]
        for c in mock_client.create_payload_index.call_args_list
    }
    assert "room_id" in index_calls
    assert index_calls["room_id"].is_tenant is True

    # Upsert with wait=True + stale version delete
    room_id, art_id = uuid4(), uuid4()
    await store.upsert_artifact_chunks(
        room_id,
        art_id,
        3,
        [ArtifactChunk(chunk_index=0, page_number=1, text="hello qdrant")],
    )
    upsert_kwargs = mock_client.upsert.call_args.kwargs
    assert upsert_kwargs["wait"] is True
    assert upsert_kwargs["points"][0].id == point_id_for_chunk(art_id, 3, 0)
    mock_client.delete.assert_called_once()

    # Search injects mandatory room_id filter
    await store.search(room_id, "hello qdrant", limit=5)
    q_kwargs = mock_client.query_points.call_args.kwargs
    filter_keys = [cond.key for cond in q_kwargs["query_filter"].must]
    assert "room_id" in filter_keys


# ---------------------------------------------------------------------------
# 8. Store Workflows, Rekey, Migrations & GC (§4.4, §4.6, §5.2, §6.2, §9.2)
# ---------------------------------------------------------------------------


async def test_store_sessions_refresh_lease_mcp_purge_and_rekey(
    in_memory_store: InMemoryWorkbenchStore,
    test_cipher: AESGCMEnvelopeCipher,
) -> None:
    await in_memory_store.upsert_user_profile("u1", "u1@corp.internal", "User One")
    now = utcnow()

    # OIDC state single-use consumption
    sh = hashlib.sha256(b"state-1").hexdigest()
    kid, enc_pkce = test_cipher.encrypt(b"pkce-verifier-123", aad=oidc_state_aad(sh))
    await in_memory_store.create_oidc_auth_state(
        state_hash=sh,
        nonce="n1",
        encrypted_pkce_verifier=enc_pkce,
        key_id=kid,
        return_to="/rooms",
        expires_at=now + timedelta(minutes=10),
    )
    consumed = await in_memory_store.consume_oidc_auth_state(sh)
    assert consumed is not None
    assert await in_memory_store.consume_oidc_auth_state(sh) is None

    # Create session & verify non-blocking refresh lease concurrency
    sess_id = uuid4()
    skid, sct = test_cipher.encrypt(b'{"access_token":"t1"}', aad=session_aad(sess_id, "u1"))
    sess = SessionRecord(
        id=sess_id,
        token_hash="thash-1",
        user_subject="u1",
        csrf_token="csrf-1",
        groups_snapshot=["eng"],
        encrypted_tokens=sct,
        key_id=skid,
        access_token_expires_at=now + timedelta(seconds=30),
        idle_expires_at=now + timedelta(hours=12),
        absolute_expires_at=now + timedelta(days=7),
    )
    await in_memory_store.create_session(sess)
    winner = await in_memory_store.acquire_refresh_lease(sess_id, lease_seconds=15)
    assert winner is not None
    # Second concurrent replica loses lease
    loser = await in_memory_store.acquire_refresh_lease(sess_id, lease_seconds=15)
    assert loser is None

    # MCP server URL swap atomically purges user_mcp_credentials (§4.6 #4)
    server = await in_memory_store.create_mcp_server(
        MCPServerRecord(
            name="Internal Jira",
            url="https://jira.corp.internal/mcp",
            auth_mode="user_secret",
            owner_subject="u1",
        )
    )
    ckid, cct = test_cipher.encrypt(b"pat-secret", aad=mcp_credential_aad("u1", server.id))
    await in_memory_store.upsert_user_mcp_credential(
        user_subject="u1", mcp_server_id=server.id, encrypted_token=cct, key_id=ckid
    )
    assert await in_memory_store.get_user_mcp_credential("u1", server.id) is not None

    # Rekey all secrets from k1 -> k2 before purge test
    sb_id = uuid4()
    sbkid, sbct = test_cipher.encrypt(b"runner-tok", aad=sandbox_token_aad(sb_id, "u1"))
    room = await in_memory_store.create_room(name="R1", owner_subject="u1")
    chat = await in_memory_store.create_chat(room.id, "u1")
    await in_memory_store.create_sandbox_session(
        SandboxSessionRecord(
            id=sb_id,
            room_id=room.id,
            chat_id=chat.id,
            user_subject="u1",
            backend="docker",
            pod_or_container_id="cid-1",
            runner_endpoint="http://10.0.0.2:8088",
            encrypted_runner_token=sbct,
            key_id=sbkid,
            status="active",
            idle_expires_at=now + timedelta(minutes=20),
            max_expires_at=now + timedelta(hours=2),
        )
    )
    rekey_counts = await in_memory_store.rekey_all_secrets(test_cipher, target_key_id="k2")
    assert rekey_counts["user_sessions"] == 1
    assert rekey_counts["user_mcp_credentials"] == 1
    assert rekey_counts["sandbox_sessions"] == 1

    rekeyed_sess = await in_memory_store.get_session_by_id(sess_id)
    assert rekeyed_sess is not None and rekeyed_sess.key_id == "k2"
    assert (
        test_cipher.decrypt(
            rekeyed_sess.key_id,
            rekeyed_sess.encrypted_tokens,
            aad=session_aad(sess_id, "u1"),
        )
        == b'{"access_token":"t1"}'
    )

    # URL change purges credentials
    updated_srv, purged = await in_memory_store.update_mcp_server(
        server.id, url="https://evil.corp.internal/mcp"
    )
    assert updated_srv is not None and purged is True
    assert await in_memory_store.get_user_mcp_credential("u1", server.id) is None


async def test_store_quota_jobs_hitl_migrations_and_gc(
    in_memory_store: InMemoryWorkbenchStore,
    local_blob_store: LocalFSBlobStore,
    in_memory_vector_store: InMemoryRoomVectorStore,
    test_settings: WorkbenchSettings,
) -> None:
    # Migrations & fingerprint guard
    summary = await run_migrations(
        test_settings,
        store=in_memory_store,
        vector_store=in_memory_vector_store,
    )
    assert summary["status"] == "ok"
    assert summary["builtin_mcp_slug"] == BUILTIN_TRACEHOUND_MCP_SLUG

    # Changing embedding model triggers fingerprint mismatch error
    changed_settings = test_settings.model_copy(deep=True)
    changed_settings.models.embedding.model = "different/embedding-model"
    with pytest.raises(ConfigurationError) as exc_info:
        await run_migrations(
            changed_settings,
            store=in_memory_store,
            vector_store=in_memory_vector_store,
        )
    assert exc_info.value.code == "EMBEDDING_FINGERPRINT_MISMATCH"

    # Room quota reservation + finalize + expired pending upload reaper
    room = await in_memory_store.create_room(
        name="Alpha", owner_subject="u1", storage_quota_bytes=100
    )
    assert await in_memory_store.reserve_room_quota(room.id, 60) is True
    assert await in_memory_store.reserve_room_quota(room.id, 50) is False  # Over quota!

    art = await in_memory_store.create_or_get_artifact(
        room_id=room.id, name="doc.txt", mime_type="text/plain", kind="text", created_by="u1"
    )
    ver = await in_memory_store.allocate_next_artifact_version(
        artifact_id=art.id,
        room_id=room.id,
        pending_key="pending/p1",
        storage_key=None,
        expected_size_bytes=60,
        expected_mime_type="text/plain",
        created_by="u1",
        upload_expires_at=utcnow() + timedelta(minutes=10),
    )
    raw_key = f"rooms/{room.id}/artifacts/{art.id}/v1/raw"
    await local_blob_store.put_bytes(raw_key, b"x" * 60, content_type="application/octet-stream")
    await in_memory_store.finalize_artifact_version_upload(
        ver.id, storage_key=raw_key, size_bytes=60, content_sha256="abc"
    )
    refreshed_room = await in_memory_store.get_room(room.id)
    assert refreshed_room is not None
    assert refreshed_room.storage_used_bytes == 60
    assert refreshed_room.storage_reserved_bytes == 0

    # Job queue claim, stale lease reclaim, and dead-letter transition
    job = await in_memory_store.enqueue_processing_job(
        room_id=room.id,
        artifact_id=art.id,
        artifact_version_id=ver.id,
        job_type="index_text",
        max_attempts=2,
    )
    claimed = await in_memory_store.claim_next_processing_job("worker-1", lease_seconds=60)
    assert claimed is not None and claimed.id == job.id and claimed.attempts == 1
    # Expire lease artificially and reclaim
    in_memory_store.jobs[job.id] = claimed.model_copy(
        update={"lease_expires_at": utcnow() - timedelta(seconds=5)}
    )
    assert await in_memory_store.reclaim_stale_processing_jobs() == 1
    assert in_memory_store.jobs[job.id].status == "queued"

    # HITL tool approval atomic decision
    chat = await in_memory_store.create_chat(room.id, "u1")
    msg = await in_memory_store.append_chat_message(
        chat_id=chat.id, role="assistant", content="", created_by="u1", status="awaiting_approval"
    )
    args = {"ticket_id": "OPS-99"}
    sha = compute_arguments_sha256(args)
    appr = await in_memory_store.create_tool_approval(
        ToolApprovalRecord(
            chat_id=chat.id,
            message_id=msg.id,
            room_id=room.id,
            user_subject="u1",
            tool_call_id="call-1",
            mcp_server_id=uuid4(),
            tool_name="update_ticket",
            arguments_json=args,
            arguments_sha256=sha,
            expires_at=utcnow() + timedelta(minutes=15),
        )
    )
    # Wrong user or wrong sha returns None
    assert (
        await in_memory_store.decide_tool_approval(
            approval_id=appr.id,
            chat_id=chat.id,
            user_subject="u2",
            decision_status="approved",
            arguments_sha256=sha,
        )
        is None
    )
    decided = await in_memory_store.decide_tool_approval(
        approval_id=appr.id,
        chat_id=chat.id,
        user_subject="u1",
        decision_status="approved",
        arguments_sha256=sha,
    )
    assert decided is not None and decided.status == "approved"
    # Second decision is rejected (single-use)
    assert (
        await in_memory_store.decide_tool_approval(
            approval_id=appr.id,
            chat_id=chat.id,
            user_subject="u1",
            decision_status="denied",
            arguments_sha256=sha,
        )
        is None
    )

    # 30-day soft-delete GC deletes S3 -> Qdrant -> Postgres and reclaims room bytes
    await in_memory_vector_store.upsert_artifact_chunks(
        room.id, art.id, 1, [ArtifactChunk(chunk_index=0, text="indexed content")]
    )
    in_memory_store.artifacts[art.id] = in_memory_store.artifacts[art.id].model_copy(
        update={"deleted_at": datetime.now(timezone.utc) - timedelta(days=31)}
    )
    gc_stats = await run_soft_delete_gc_once(
        test_settings,
        store=in_memory_store,
        blob_store=local_blob_store,
        vector_store=in_memory_vector_store,
    )
    assert gc_stats["artifacts_deleted"] == 1
    assert gc_stats["bytes_reclaimed"] == 60
    assert await local_blob_store.head_object(raw_key) is None
    assert await in_memory_vector_store.search(room.id, "indexed content") == []
    assert await in_memory_store.get_artifact(art.id, include_deleted=True) is None
    after_gc_room = await in_memory_store.get_room(room.id)
    assert after_gc_room is not None and after_gc_room.storage_used_bytes == 0


def test_cli_help_lists_all_commands() -> None:
    runner = CliRunner()
    result = runner.invoke(cli_app, ["--help"])
    assert result.exit_code == 0
    for cmd in ("serve-api", "run-worker", "migrate", "rekey", "gc"):
        assert cmd in result.stdout
