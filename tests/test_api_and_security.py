from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tracehound.api import app as app_module
from tracehound.core.auth import CURRENT_PRINCIPAL_CTX, AuthVerifier, PrincipalContext
from tracehound.core.config import (
    AppSection,
    AuthConfig,
    Settings,
    SourceEntryConfig,
)
from tracehound.core.models import (
    AnswerCitation,
    AnswerResponse,
    MatchedSnippet,
    SearchHitGroup,
    SearchResponse,
)
from tracehound.core.observability import ANSWER_REQUESTS, SEARCH_REQUESTS
from tracehound.indexing.pipeline import EmbeddingFingerprintMismatchError
from tracehound.mcp.server import create_mcp_server


@dataclass(frozen=True)
class _FakeModelHealthStatus:
    ok: bool
    provider: str
    model: str
    endpoint: str
    model_found: bool | None = True
    latency_ms: float | None = 12.5
    detail: str = ""


class _FakeStateStore:
    def __init__(self) -> None:
        self.pg_ok: bool = True
        self.active_collection: dict[str, Any] | None = {
            "alias_name": "tracehound_active",
            "collection_name": "tracehound_emb_abc123_v1",
            "embedding_fingerprint": "abc123",
            "embedding_model": "test-embed",
            "embedding_dimensions": 8,
        }
        self.api_keys: dict[str, dict[str, Any]] = {}
        self.sync_requests: list[dict[str, Any]] = []
        self.dlq_items: list[dict[str, Any]] = [
            {
                "id": 1,
                "source_name": "jira",
                "parent_doc_id": "jira:ENG-42",
                "error_message": "Timeout",
                "retry_count": 2,
                "next_retry_at": "2026-11-25T19:00:00+00:00",
                "updated_at": "2026-11-25T18:50:00+00:00",
            }
        ]
        self.retried_calls: list[dict[str, Any]] = []
        self.feedback: list[dict[str, Any]] = []
        self.closed: bool = False

    def add_api_key(
        self,
        raw_token: str,
        *,
        name: str = "ci-bot",
        is_admin: bool = False,
        principals: list[str] | None = None,
        revoked_at: datetime | None = None,
    ) -> None:
        digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        self.api_keys[digest] = {
            "id": len(self.api_keys) + 1,
            "name": name,
            "is_admin": is_admin,
            "principals": principals if principals is not None else ["public:internal"],
            "revoked_at": revoked_at,
        }

    def ping(self) -> bool:
        return self.pg_ok

    def lookup_api_key(self, key_hash: str) -> dict[str, Any] | None:
        row = self.api_keys.get(key_hash)
        if row is None or row.get("revoked_at") is not None:
            return None
        return row

    def get_active_collection(self, _alias: str) -> dict[str, Any] | None:
        return self.active_collection

    def list_source_statuses(self, _collection: str) -> list[dict[str, Any]]:
        return [
            {
                "source_name": "kb_postgres",
                "last_run_status": "ok",
                "last_success_at": "2026-11-25T18:00:00+00:00",
                "last_error": None,
                "doc_count": 10,
                "chunk_count": 40,
                "dlq_count": 0,
            }
        ]

    def enqueue_sync_request(
        self, source_name: str, full_backfill: bool = False, requested_by: str = ""
    ) -> int:
        req_id = len(self.sync_requests) + 1
        self.sync_requests.append(
            {
                "id": req_id,
                "source_name": source_name,
                "full_backfill": full_backfill,
                "requested_by": requested_by,
            }
        )
        return req_id

    def list_dlq(
        self,
        collection_name: str,
        source_name: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        rows = self.dlq_items
        if source_name:
            rows = [r for r in rows if r["source_name"] == source_name]
        return rows[offset : offset + limit]

    def retry_dlq(
        self,
        collection_name: str,
        source_name: str | None = None,
        parent_doc_ids: list[str] | None = None,
    ) -> int:
        self.retried_calls.append(
            {
                "collection_name": collection_name,
                "source_name": source_name,
                "parent_doc_ids": parent_doc_ids,
            }
        )
        return len(parent_doc_ids) if parent_doc_ids else len(self.dlq_items)

    def record_feedback(
        self,
        query: str,
        signal: str,
        parent_doc_id: str | None = None,
        subject: str | None = None,
        comment: str | None = None,
    ) -> None:
        self.feedback.append(
            {
                "query": query,
                "signal": signal,
                "parent_doc_id": parent_doc_id,
                "subject": subject,
                "comment": comment,
            }
        )

    def close(self) -> None:
        self.closed = True


class _FakeQdrantStore:
    def __init__(self) -> None:
        self.qdrant_ok: bool = True
        self.closed: bool = False

    def ping(self) -> bool:
        return self.qdrant_ok

    def close(self) -> None:
        self.closed = True


class _FakeProvider:
    def __init__(self, role: str, model_name: str, ok: bool = True) -> None:
        self.role = role
        self.model_name = model_name
        self.dimensions = 8
        self.ok = ok
        self.closed = False

    def fingerprint(self) -> str:
        return "abc123"

    async def health_check(self) -> _FakeModelHealthStatus:
        return _FakeModelHealthStatus(
            ok=self.ok,
            provider=f"openai_compatible_{self.role}",
            model=self.model_name,
            endpoint=f"http://vllm-{self.role}.internal:8000/v1",
            model_found=self.ok,
            latency_ms=8.2,
            detail="" if self.ok else "Connection refused",
        )

    async def close(self) -> None:
        self.closed = True


class _FakeSearchService:
    def __init__(self) -> None:
        self.last_principals: list[str] | None = None
        self.raise_on_search: Exception | None = None

    async def search(self, request: Any, principals: list[str]) -> SearchResponse:
        self.last_principals = list(principals)
        if self.raise_on_search is not None:
            raise self.raise_on_search
        return SearchResponse(
            query=request.query,
            took_ms=4.5,
            total_returned=1,
            results=[
                SearchHitGroup(
                    parent_doc_id="kb_postgres:KB-1",
                    source_type="kb_postgres",
                    external_id="KB-1",
                    title="Redis Failover",
                    url="https://kb.internal/KB-1",
                    updated_at=datetime(2026, 11, 20, tzinfo=timezone.utc),
                    score=0.95,
                    metadata={"component": "redis"},
                    snippets=[
                        MatchedSnippet(
                            chunk_index=0,
                            total_chunks=1,
                            chunk_type="prose",
                            text="Restart sentinel carefully.",
                            score=0.95,
                        )
                    ],
                )
            ],
        )

    async def get_document_context(
        self,
        parent_doc_id: str,
        chunk_index: int | None = None,
        window: int = 2,
        principals: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        self.last_principals = list(principals or [])
        return [
            {
                "parent_doc_id": parent_doc_id,
                "title": "Redis Failover",
                "source_type": "kb_postgres",
                "url": "https://kb.internal/KB-1",
                "chunk_index": chunk_index or 0,
                "total_chunks": 1,
                "chunk_type": "prose",
                "text": "Restart sentinel carefully.",
            }
        ]


class _FakeRAGService:
    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self.last_principals: list[str] | None = None

    async def answer(self, request: Any, principals: list[str]) -> AnswerResponse:
        self.last_principals = list(principals)
        return AnswerResponse(
            query=request.query,
            answer="Restart sentinel [1].",
            citations=[
                AnswerCitation(
                    index=1,
                    parent_doc_id="kb_postgres:KB-1",
                    title="Redis Failover",
                    url="https://kb.internal/KB-1",
                    source_type="kb_postgres",
                    chunk_index=0,
                )
            ],
            model="test-llm",
            took_ms=20.0,
        )

    async def stream_answer_sse(self, request: Any, principals: list[str]):
        self.last_principals = list(principals)
        yield 'data: {"type": "delta", "text": "ok"}\n\n'
        yield 'data: {"type": "done"}\n\n'


def _patch_app_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    *,
    state_store: _FakeStateStore,
    qdrant: _FakeQdrantStore,
    embedder: _FakeProvider,
    llm: _FakeProvider | None = None,
    reranker: _FakeProvider | None = None,
    search_service: _FakeSearchService | None = None,
    rag_service: _FakeRAGService | None = None,
    ensure_ready_fn: Any | None = None,
) -> tuple[_FakeSearchService, _FakeRAGService]:
    svc = search_service or _FakeSearchService()
    rag = rag_service or _FakeRAGService(enabled=llm is not None)

    monkeypatch.setattr(app_module, "PostgresStateStore", lambda *a, **kw: state_store)
    monkeypatch.setattr(app_module, "QdrantStore", lambda *a, **kw: qdrant)
    monkeypatch.setattr(app_module, "build_embedding_provider", lambda _m: embedder)
    monkeypatch.setattr(app_module, "build_sparse_provider", lambda _m: object())
    monkeypatch.setattr(app_module, "build_llm_provider", lambda _m: llm)
    monkeypatch.setattr(app_module, "build_reranker_provider", lambda _m: reranker)
    monkeypatch.setattr(app_module, "SearchService", lambda *a, **kw: svc)
    monkeypatch.setattr(app_module, "RAGService", lambda *a, **kw: rag)
    if ensure_ready_fn is None:
        monkeypatch.setattr(
            app_module,
            "ensure_collection_ready",
            lambda *_a, **_kw: "tracehound_emb_abc123_v1",
        )
    else:
        monkeypatch.setattr(app_module, "ensure_collection_ready", ensure_ready_fn)
    return svc, rag


def _make_rsa_keypair() -> tuple[rsa.RSAPrivateKey, rsa.RSAPublicKey]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private_key, private_key.public_key()


# ---------------------------------------------------------------------------
# 1. API Key Authentication (env + admin + DB-backed + revocation)
# ---------------------------------------------------------------------------


def test_api_key_auth_env_and_db_and_revocation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACEHOUND_API_KEYS", "env-user-key-1, env-user-key-2")
    monkeypatch.setenv("TRACEHOUND_ADMIN_API_KEY", "env-admin-secret")

    store = _FakeStateStore()
    store.add_api_key(
        "db-user-token",
        name="search-bot",
        is_admin=False,
        principals=["team:platform"],
    )
    store.add_api_key(
        "db-admin-token",
        name="ops-bot",
        is_admin=True,
        principals=["team:sre"],
    )
    store.add_api_key(
        "db-revoked-token",
        name="old-bot",
        is_admin=True,
        revoked_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
    )

    verifier = AuthVerifier(AuthConfig(mode="api_key", acl_enforcement=False), state_store=store)

    # Missing header -> 401
    with pytest.raises(HTTPException) as exc_missing:
        verifier.verify_authorization_header(None)
    assert exc_missing.value.status_code == 401

    # Env regular key
    ctx = verifier.verify_authorization_header("Bearer env-user-key-1")
    assert ctx.subject == "api-key"
    assert ctx.is_admin is False
    assert "public:internal" in ctx.principals

    # Env admin key
    admin_ctx = verifier.verify_authorization_header("Bearer env-admin-secret")
    assert admin_ctx.subject == "admin-api-key"
    assert admin_ctx.is_admin is True

    # DB regular key merges with default_principals when acl_enforcement=False
    db_ctx = verifier.verify_authorization_header("Bearer db-user-token")
    assert db_ctx.subject == "api-key:search-bot"
    assert db_ctx.is_admin is False
    assert db_ctx.principals == ["team:platform", "public:internal"]

    # DB admin key
    db_admin_ctx = verifier.verify_authorization_header("Bearer db-admin-token")
    assert db_admin_ctx.subject == "api-key:ops-bot"
    assert db_admin_ctx.is_admin is True

    # Revoked DB key -> 403
    with pytest.raises(HTTPException) as exc_revoked:
        verifier.verify_authorization_header("Bearer db-revoked-token")
    assert exc_revoked.value.status_code == 403

    # Unknown key -> 403
    with pytest.raises(HTTPException) as exc_bad:
        verifier.verify_authorization_header("Bearer totally-wrong")
    assert exc_bad.value.status_code == 403

    # ACL enforcement enabled -> does NOT merge default_principals
    strict_verifier = AuthVerifier(
        AuthConfig(mode="api_key", acl_enforcement=True), state_store=store
    )
    strict_ctx = strict_verifier.verify_authorization_header("Bearer db-user-token")
    assert strict_ctx.principals == ["team:platform"]


# ---------------------------------------------------------------------------
# 2. OIDC JWT Authentication + Discovery + Admin API Key Fallback
# ---------------------------------------------------------------------------


def test_oidc_jwt_validation_and_claims_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACEHOUND_ADMIN_API_KEY", "ci-admin-fallback")
    private_key, public_key = _make_rsa_keypair()

    class _FakeSigningKey:
        def __init__(self, key: Any) -> None:
            self.key = key

    class _FakeJWKClient:
        def __init__(self, uri: str, **_kwargs: Any) -> None:
            self.uri = uri

        def get_signing_key_from_jwt(self, _token: str) -> _FakeSigningKey:
            return _FakeSigningKey(public_key)

    monkeypatch.setattr(jwt, "PyJWKClient", _FakeJWKClient)

    store = _FakeStateStore()
    store.add_api_key("db-ci-admin", name="ci", is_admin=True)
    store.add_api_key("db-non-admin", name="reader", is_admin=False)

    cfg = AuthConfig(
        mode="oidc",
        acl_enforcement=False,
        default_principals=["public:internal"],
        oidc_issuer="https://idp.corp.internal",
        oidc_jwks_url="https://idp.corp.internal/oauth2/jwks",
        oidc_audience="tracehound-api",
        oidc_algorithms=["RS256"],
        oidc_principal_claim="groups",
        oidc_admin_groups=["tracehound-admins"],
    )
    verifier = AuthVerifier(cfg, state_store=store)
    now = datetime.now(timezone.utc)

    # Valid admin JWT
    admin_token = jwt.encode(
        {
            "sub": "alice@corp.internal",
            "iss": "https://idp.corp.internal",
            "aud": "tracehound-api",
            "exp": now + timedelta(minutes=10),
            "groups": ["eng:backend", "tracehound-admins"],
        },
        private_key,
        algorithm="RS256",
    )
    admin_ctx = verifier.verify_authorization_header(f"Bearer {admin_token}")
    assert admin_ctx.subject == "alice@corp.internal"
    assert admin_ctx.is_admin is True
    assert admin_ctx.principals == ["eng:backend", "tracehound-admins", "public:internal"]

    # Valid non-admin JWT with space/comma-separated groups and email fallback for subject
    user_token = jwt.encode(
        {
            "email": "bob@corp.internal",
            "iss": "https://idp.corp.internal",
            "aud": "tracehound-api",
            "exp": now + timedelta(minutes=10),
            "groups": "eng:frontend, support",
        },
        private_key,
        algorithm="RS256",
    )
    user_ctx = verifier.verify_authorization_header(f"Bearer {user_token}")
    assert user_ctx.subject == "bob@corp.internal"
    assert user_ctx.is_admin is False
    assert user_ctx.principals == ["eng:frontend", "support", "public:internal"]

    # Expired JWT -> 401
    expired_token = jwt.encode(
        {
            "sub": "alice",
            "iss": "https://idp.corp.internal",
            "aud": "tracehound-api",
            "exp": now - timedelta(minutes=5),
            "groups": ["eng:backend"],
        },
        private_key,
        algorithm="RS256",
    )
    with pytest.raises(HTTPException) as exc_exp:
        verifier.verify_authorization_header(f"Bearer {expired_token}")
    assert exc_exp.value.status_code == 401
    assert "expired" in str(exc_exp.value.detail).lower()

    # Wrong audience -> 401
    wrong_aud = jwt.encode(
        {
            "sub": "alice",
            "iss": "https://idp.corp.internal",
            "aud": "other-service",
            "exp": now + timedelta(minutes=10),
        },
        private_key,
        algorithm="RS256",
    )
    with pytest.raises(HTTPException) as exc_aud:
        verifier.verify_authorization_header(f"Bearer {wrong_aud}")
    assert exc_aud.value.status_code == 401
    assert "audience" in str(exc_aud.value.detail).lower()

    # Wrong issuer -> 401
    wrong_iss = jwt.encode(
        {
            "sub": "alice",
            "iss": "https://evil.example.com",
            "aud": "tracehound-api",
            "exp": now + timedelta(minutes=10),
        },
        private_key,
        algorithm="RS256",
    )
    with pytest.raises(HTTPException) as exc_iss:
        verifier.verify_authorization_header(f"Bearer {wrong_iss}")
    assert exc_iss.value.status_code == 401
    assert "issuer" in str(exc_iss.value.detail).lower()

    # Admin API key fallback (env + DB admin) works in OIDC mode
    assert verifier.verify_authorization_header("Bearer ci-admin-fallback").is_admin is True
    assert verifier.verify_authorization_header("Bearer db-ci-admin").is_admin is True

    # Non-admin DB key is rejected in OIDC mode
    with pytest.raises(HTTPException) as exc_non_admin_db:
        verifier.verify_authorization_header("Bearer db-non-admin")
    assert exc_non_admin_db.value.status_code == 401

    # Strict ACL enforcement does not inject default_principals
    strict_cfg = cfg.model_copy(update={"acl_enforcement": True})
    strict_verifier = AuthVerifier(strict_cfg)
    strict_ctx = strict_verifier.verify_authorization_header(f"Bearer {user_token}")
    assert strict_ctx.principals == ["eng:frontend", "support"]


def test_oidc_discovery_resolves_jwks_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    private_key, public_key = _make_rsa_keypair()
    discovered_uris: list[str] = []

    class _FakeResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, str]:
            return {"jwks_uri": "https://idp.corp.internal/discovered/jwks.json"}

    monkeypatch.setattr("tracehound.core.auth.httpx.get", lambda url, **_kw: _FakeResp())

    class _FakeSigningKey:
        key = public_key

    class _CapturingJWKClient:
        def __init__(self, uri: str, **_kwargs: Any) -> None:
            discovered_uris.append(uri)

        def get_signing_key_from_jwt(self, _token: str) -> _FakeSigningKey:
            return _FakeSigningKey()

    monkeypatch.setattr(jwt, "PyJWKClient", _CapturingJWKClient)

    verifier = AuthVerifier(
        AuthConfig(
            mode="oidc",
            oidc_issuer="https://idp.corp.internal",
            oidc_jwks_url="",
            oidc_algorithms=["RS256"],
        )
    )
    token = jwt.encode(
        {
            "sub": "svc-user",
            "iss": "https://idp.corp.internal",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        },
        private_key,
        algorithm="RS256",
    )
    ctx = verifier.verify_authorization_header(f"Bearer {token}")
    assert ctx.subject == "svc-user"
    assert discovered_uris == ["https://idp.corp.internal/discovered/jwks.json"]


# ---------------------------------------------------------------------------
# 3. /mcp Authentication & Principal Propagation + create_mcp_only_app
# ---------------------------------------------------------------------------


def test_mcp_auth_enforcement_and_principal_propagation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRACEHOUND_API_KEYS", "")
    monkeypatch.setenv("TRACEHOUND_ADMIN_API_KEY", "")

    store = _FakeStateStore()
    store.add_api_key(
        "mcp-team-token",
        name="mcp-client",
        is_admin=False,
        principals=["team:security"],
    )
    qdrant = _FakeQdrantStore()
    embedder = _FakeProvider("embedding", "embed-v1")
    search_svc, _ = _patch_app_dependencies(
        monkeypatch,
        state_store=store,
        qdrant=qdrant,
        embedder=embedder,
    )

    settings = Settings(
        auth=AuthConfig(
            mode="api_key",
            acl_enforcement=True,
            default_principals=["public:internal"],
        ),
    )
    mcp_app = app_module.create_mcp_only_app(settings)

    mcp_headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    tool_call_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "search_knowledge",
            "arguments": {"query": "redis failover"},
        },
    }

    with TestClient(mcp_app) as client:
        # Unauthenticated POST /mcp (without trailing slash) MUST return 401, not 307!
        res_unauth = client.post(
            "/mcp",
            json=tool_call_payload,
            headers=mcp_headers,
            follow_redirects=False,
        )
        assert res_unauth.status_code == 401

        # Invalid API key -> 403
        res_bad = client.post(
            "/mcp/",
            json=tool_call_payload,
            headers={**mcp_headers, "Authorization": "Bearer invalid-key"},
            follow_redirects=False,
        )
        assert res_bad.status_code == 403

        # Valid token passes auth and propagates DB key's PrincipalContext into search_service!
        res_ok = client.post(
            "/mcp",
            json=tool_call_payload,
            headers={**mcp_headers, "Authorization": "Bearer mcp-team-token"},
            follow_redirects=False,
        )
        assert res_ok.status_code == 200
        assert search_svc.last_principals == ["team:security"]

        # MCP-only app exposes health/metrics but NOT /v1/search
        assert client.get("/health/live").status_code == 200
        assert client.post("/v1/search", json={"query": "hi"}).status_code == 404


@pytest.mark.asyncio
async def test_mcp_tools_context_fallback_and_metrics() -> None:
    settings = Settings(auth=AuthConfig(default_principals=["public:default"]))
    search_svc = _FakeSearchService()
    rag_svc = _FakeRAGService(enabled=True)
    store = _FakeStateStore()
    mcp = create_mcp_server(settings, search_svc, rag_svc, store)  # type: ignore[arg-type]

    before_search = SEARCH_REQUESTS.labels(interface="mcp", status="ok")._value.get()
    before_answer = ANSWER_REQUESTS.labels(
        interface="mcp", stream="false", status="ok"
    )._value.get()

    # Without CURRENT_PRINCIPAL_CTX -> falls back to default_principals
    await mcp.call_tool("search_knowledge", {"query": "oom"})
    assert search_svc.last_principals == ["public:default"]

    # With CURRENT_PRINCIPAL_CTX set -> propagates caller principals across tools & resources
    token = CURRENT_PRINCIPAL_CTX.set(
        PrincipalContext(subject="carol", principals=["group:sre"], is_admin=False)
    )
    try:
        await mcp.call_tool("get_document_context", {"parent_doc_id": "kb_postgres:KB-1"})
        assert search_svc.last_principals == ["group:sre"]

        await mcp.call_tool("ask_knowledge", {"question": "how to restart?"})
        assert rag_svc.last_principals == ["group:sre"]

        resource_out = await mcp.read_resource("tracehound://documents/kb_postgres:KB-1")
        assert search_svc.last_principals == ["group:sre"]
        assert resource_out
    finally:
        CURRENT_PRINCIPAL_CTX.reset(token)

    assert SEARCH_REQUESTS.labels(interface="mcp", status="ok")._value.get() == before_search + 1
    assert (
        ANSWER_REQUESTS.labels(interface="mcp", stream="false", status="ok")._value.get()
        == before_answer + 1
    )


# ---------------------------------------------------------------------------
# 4. /health/ready (Fingerprint Mismatch -> 503, Recovery -> 200, check_models)
# ---------------------------------------------------------------------------


def test_health_ready_fingerprint_mismatch_and_check_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _FakeStateStore()
    qdrant = _FakeQdrantStore()
    embedder = _FakeProvider("embedding", "embed-v2", ok=True)

    should_fail = {"mismatch": True}

    def _ensure_ready(*_args: Any, **_kwargs: Any) -> str:
        if should_fail["mismatch"]:
            raise EmbeddingFingerprintMismatchError(
                "Active alias uses fingerprint 'old111', current config produces 'abc123'."
            )
        return "tracehound_emb_abc123_v1"

    _patch_app_dependencies(
        monkeypatch,
        state_store=store,
        qdrant=qdrant,
        embedder=embedder,
        ensure_ready_fn=_ensure_ready,
    )

    app = app_module.create_app(Settings())
    with TestClient(app) as client:
        # Initially degraded due to fingerprint mismatch -> 503 with clear detail
        res_503 = client.get("/health/ready")
        assert res_503.status_code == 503
        detail = res_503.json()["detail"]
        assert detail["collection_ready"] is False
        assert "old111" in detail["error"]

        # Once reindexed / aligned, lazy check recovers -> 200
        should_fail["mismatch"] = False
        res_200 = client.get("/health/ready")
        assert res_200.status_code == 200
        body = res_200.json()
        assert body["status"] == "ready"
        assert body["collection_ready"] is True

        # check_models=true passes when embedding health_check is ok
        res_models_ok = client.get("/health/ready?check_models=true")
        assert res_models_ok.status_code == 200
        assert res_models_ok.json()["embedding_health"]["ok"] is True

        # check_models=true returns 503 if embedding cluster is down
        embedder.ok = False
        res_models_fail = client.get("/health/ready?check_models=true")
        assert res_models_fail.status_code == 503
        assert res_models_fail.json()["detail"]["embedding_health"]["ok"] is False

    # Teardown closed all resources cleanly
    assert embedder.closed is True
    assert qdrant.closed is True
    assert store.closed is True


# ---------------------------------------------------------------------------
# 5. Admin Endpoints + Metrics Protection + /v1/sources
# ---------------------------------------------------------------------------


def test_admin_endpoints_and_metrics_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACEHOUND_API_KEYS", "regular-key")
    monkeypatch.setenv("TRACEHOUND_ADMIN_API_KEY", "super-admin-key")

    store = _FakeStateStore()
    qdrant = _FakeQdrantStore()
    embedder = _FakeProvider("embedding", "embed-v1", ok=True)
    llm = _FakeProvider("llm", "qwen-14b", ok=True)
    reranker = _FakeProvider("reranker", "bge-rerank", ok=True)
    _patch_app_dependencies(
        monkeypatch,
        state_store=store,
        qdrant=qdrant,
        embedder=embedder,
        llm=llm,
        reranker=reranker,
    )

    settings = Settings(
        app=AppSection(metrics_enabled=True, metrics_require_auth=True),
        auth=AuthConfig(mode="api_key"),
        sources=[SourceEntryConfig(name="kb_postgres", type="postgres_kb")],
    )
    app = app_module.create_app(settings)

    user_h = {"Authorization": "Bearer regular-key"}
    admin_h = {"Authorization": "Bearer super-admin-key"}

    with TestClient(app) as client:
        # /metrics requires auth when metrics_require_auth=True
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers=user_h).status_code == 200

        # /v1/sources includes reranker_enabled
        sources_resp = client.get("/v1/sources", headers=user_h)
        assert sources_resp.status_code == 200
        assert sources_resp.json()["reranker_enabled"] is True

        # Regular user gets 403 on all Admin endpoints
        assert client.post("/v1/admin/sync/kb_postgres", headers=user_h).status_code == 403
        assert client.get("/v1/admin/dlq", headers=user_h).status_code == 403
        assert client.post("/v1/admin/dlq/retry", headers=user_h).status_code == 403
        assert client.get("/v1/admin/models/health", headers=user_h).status_code == 403

        # Admin: trigger sync (with and without body)
        sync_resp = client.post(
            "/v1/admin/sync/kb_postgres",
            json={"full_backfill": True},
            headers=admin_h,
        )
        assert sync_resp.status_code == 202
        assert sync_resp.json()["full_backfill"] is True
        assert store.sync_requests[-1]["requested_by"] == "admin-api-key"

        sync_empty_body = client.post("/v1/admin/sync/kb_postgres", headers=admin_h)
        assert sync_empty_body.status_code == 202
        assert sync_empty_body.json()["full_backfill"] is False

        # Admin: unknown source -> 404
        assert client.post("/v1/admin/sync/missing", headers=admin_h).status_code == 404

        # Admin: list DLQ
        dlq_resp = client.get("/v1/admin/dlq?source=jira&limit=50&offset=0", headers=admin_h)
        assert dlq_resp.status_code == 200
        assert dlq_resp.json()["collection"] == "tracehound_emb_abc123_v1"
        assert len(dlq_resp.json()["items"]) == 1

        # Admin: retry DLQ
        retry_resp = client.post(
            "/v1/admin/dlq/retry",
            json={"source": "jira", "parent_doc_ids": ["jira:ENG-42"]},
            headers=admin_h,
        )
        assert retry_resp.status_code == 200
        assert retry_resp.json() == {"retried": 1}

        # Admin: models health (all healthy)
        health_resp = client.get("/v1/admin/models/health", headers=admin_h)
        assert health_resp.status_code == 200
        health_data = health_resp.json()
        assert health_data["ok"] is True
        assert health_data["embedding"]["model"] == "embed-v1"
        assert health_data["llm"]["model"] == "qwen-14b"
        assert health_data["reranker"]["model"] == "bge-rerank"

        # If reranker becomes unhealthy, overall ok becomes False
        reranker.ok = False
        degraded_resp = client.get("/v1/admin/models/health", headers=admin_h)
        assert degraded_resp.status_code == 200
        assert degraded_resp.json()["ok"] is False
        assert degraded_resp.json()["reranker"]["ok"] is False

    assert llm.closed is True
    assert reranker.closed is True


def test_metrics_disabled_returns_404(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_app_dependencies(
        monkeypatch,
        state_store=_FakeStateStore(),
        qdrant=_FakeQdrantStore(),
        embedder=_FakeProvider("embedding", "embed-v1"),
    )
    app = app_module.create_app(Settings(app=AppSection(metrics_enabled=False)))
    with TestClient(app) as client:
        assert client.get("/metrics").status_code == 404


# ---------------------------------------------------------------------------
# 6. Security Headers, X-Request-ID, CORS, and Sanitized 500 Handler
# ---------------------------------------------------------------------------


def test_security_headers_request_id_cors_and_sanitized_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    search_svc = _FakeSearchService()
    _patch_app_dependencies(
        monkeypatch,
        state_store=_FakeStateStore(),
        qdrant=_FakeQdrantStore(),
        embedder=_FakeProvider("embedding", "embed-v1"),
        search_service=search_svc,
    )

    # Production with explicit origin
    prod_settings = Settings(
        app=AppSection(
            environment="production",
            cors_origins=["https://search.corp.internal"],
            cors_allow_credentials=True,
        ),
        auth=AuthConfig(mode="none"),
    )
    prod_app = app_module.create_app(prod_settings)

    with TestClient(prod_app, raise_server_exceptions=False) as client:
        # Echoed X-Request-ID + security headers + Cache-Control: no-store on /v1/*
        resp = client.post(
            "/v1/search",
            json={"query": "redis"},
            headers={
                "X-Request-ID": "req-trace-99",
                "Origin": "https://search.corp.internal",
            },
        )
        assert resp.status_code == 200
        assert resp.headers["x-request-id"] == "req-trace-99"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["referrer-policy"] == "no-referrer"
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers.get("access-control-allow-origin") == "https://search.corp.internal"
        assert resp.headers.get("access-control-allow-credentials") == "true"

        # Disallowed origin does not receive ACAO
        bad_origin_resp = client.get("/health/live", headers={"Origin": "https://evil.example.com"})
        assert "access-control-allow-origin" not in bad_origin_resp.headers
        assert bad_origin_resp.headers.get("x-request-id")  # generated UUID

        # Unhandled 500 returns sanitized JSON without leaking secret/stack trace
        search_svc.raise_on_search = RuntimeError("postgresql://secret:pw@db/prod crashed")
        err_resp = client.post(
            "/v1/search",
            json={"query": "boom"},
            headers={"X-Request-ID": "req-500-test"},
        )
        assert err_resp.status_code == 500
        assert err_resp.json() == {
            "detail": "Internal server error",
            "request_id": "req-500-test",
        }
        assert "secret" not in err_resp.text
        assert err_resp.headers["x-request-id"] == "req-500-test"

    # Production with empty cors_origins grants NO wildcard CORS
    prod_no_cors = app_module.create_app(
        Settings(app=AppSection(environment="production", cors_origins=[]))
    )
    with TestClient(prod_no_cors) as client:
        r = client.get("/health/live", headers={"Origin": "http://localhost:5173"})
        assert "access-control-allow-origin" not in r.headers

    # Wildcard '*' never paired with allow_credentials=True
    wildcard_app = app_module.create_app(
        Settings(
            app=AppSection(
                environment="development",
                cors_origins=["*"],
                cors_allow_credentials=True,
            )
        )
    )
    with TestClient(wildcard_app) as client:
        r = client.get("/health/live", headers={"Origin": "https://any.example.com"})
        assert r.headers.get("access-control-allow-origin") == "*"
        assert r.headers.get("access-control-allow-credentials") != "true"
