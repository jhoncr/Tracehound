from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from workbench.api.app import create_app
from workbench.auth.okta_bff import OktaBFFAuthProvider, is_safe_return_to, sanitize_return_to
from workbench.auth.session_store import hash_session_token
from workbench.core.config import (
    AppConfig,
    AuthConfig,
    EncryptionConfig,
    OktaConfig,
    StorageConfig,
    TracehoundConfig,
    WorkbenchSettings,
)
from workbench.core.crypto import (
    AESGCMEnvelopeCipher,
    build_cipher,
    generate_key_b64,
    sandbox_token_aad,
    session_aad,
)
from workbench.core.errors import AuthError, ConfigurationError
from workbench.core.models import (
    ArtifactChunk,
    SandboxHandle,
    SandboxSessionRecord,
    SessionRecord,
    utcnow,
)
from workbench.storage.blob_store import LocalFSBlobStore
from workbench.storage.postgres import InMemoryWorkbenchStore
from workbench.storage.room_vector_store import InMemoryRoomVectorStore

ORIGIN = "https://workbench.corp.internal"
ISSUER = "https://corp.okta.com/oauth2/aus123"
CLIENT_ID = "wb-client-id"
CLIENT_SECRET = "wb-client-secret"
AUDIENCE = "api://tracehound"


@dataclass
class _FakeSigningKey:
    key: Any


class _FakeJWKClient:
    def __init__(self, public_key: Any) -> None:
        self._public_key = public_key

    def get_signing_key_from_jwt(self, token: str) -> _FakeSigningKey:
        del token
        return _FakeSigningKey(key=self._public_key)


class _RSAKeyPair:
    def __init__(self) -> None:
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.public_key = self.private_key.public_key()
        self.jwk_client = _FakeJWKClient(self.public_key)

    def sign(self, claims: dict[str, Any], *, kid: str = "test-kid") -> str:
        return jwt.encode(
            claims,
            self.private_key,
            algorithm="RS256",
            headers={"kid": kid},
        )


def _compute_at_hash(access_token: str) -> str:
    digest = hashlib.sha256(access_token.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest[: len(digest) // 2]).rstrip(b"=").decode("ascii")


def _okta_settings(
    tmp_path: Path,
    *,
    cookie_secure: bool = False,
    cookie_name: str = "wb_session",
    tracehound_auth_mode: str = "okta_passthrough",
    tracehound_api_key: str = "",
) -> WorkbenchSettings:
    key_b64 = generate_key_b64()
    return WorkbenchSettings(
        app=AppConfig(
            environment="staging",
            public_origin=ORIGIN,
            allowed_origins=[ORIGIN],
        ),
        auth=AuthConfig(
            mode="okta_bff",
            cookie_secure=cookie_secure,
            cookie_name=cookie_name,
            idle_timeout_hours=12,
            absolute_timeout_hours=168,
            admin_groups=["workbench-admins"],
            okta=OktaConfig(
                issuer=ISSUER,
                client_id=CLIENT_ID,
                client_secret=CLIENT_SECRET,
                redirect_uri=f"{ORIGIN}/v1/auth/callback",
                audience=AUDIENCE,
            ),
        ),
        encryption=EncryptionConfig(active_key_id="k1", keys={"k1": key_b64}),
        storage=StorageConfig(backend="local_fs", local_root_dir=str(tmp_path / "blobs")),
        tracehound=TracehoundConfig(
            base_url="https://tracehound.corp.internal",
            mcp_url="https://tracehound.corp.internal/mcp",
            auth_mode=tracehound_auth_mode,  # type: ignore[arg-type]
            api_key=tracehound_api_key,
        ),
    )


async def _seed_user_session(
    store: InMemoryWorkbenchStore,
    cipher: AESGCMEnvelopeCipher,
    rsa_keys: _RSAKeyPair,
    *,
    subject: str,
    email: str,
    display_name: str = "",
    groups: list[str] | None = None,
    is_admin: bool = False,
    access_ttl_seconds: int = 3600,
    idle_ttl_seconds: int = 43200,
    absolute_ttl_seconds: int = 604800,
    refresh_token: str = "rt-initial",
) -> tuple[str, str, SessionRecord, str]:
    groups_list = list(groups or [])
    await store.upsert_user_profile(subject, email, display_name or subject)

    now = utcnow()
    access_exp = now + timedelta(seconds=access_ttl_seconds)
    access_jwt = rsa_keys.sign(
        {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": subject,
            "email": email,
            "groups": groups_list,
            "exp": int(access_exp.timestamp()),
        }
    )
    raw_token = f"raw-session-{uuid4().hex}"
    csrf_token = f"csrf-{uuid4().hex}"
    session_id = uuid4()
    kid, ct = cipher.encrypt(
        json.dumps(
            {
                "access_token": access_jwt,
                "refresh_token": refresh_token,
                "id_token": "id-placeholder",
            }
        ).encode("utf-8"),
        aad=session_aad(session_id, subject),
    )
    rec = SessionRecord(
        id=session_id,
        token_hash=hash_session_token(raw_token),
        user_subject=subject,
        csrf_token=csrf_token,
        groups_snapshot=groups_list,
        is_admin=is_admin,
        encrypted_tokens=ct,
        key_id=kid,
        access_token_expires_at=access_exp,
        idle_expires_at=now + timedelta(seconds=idle_ttl_seconds),
        absolute_expires_at=now + timedelta(seconds=absolute_ttl_seconds),
        created_at=now,
        last_seen_at=now - timedelta(minutes=5),
    )
    stored = await store.create_session(rec)
    return raw_token, csrf_token, stored, access_jwt


class _FakeSandboxManager:
    def __init__(self) -> None:
        self.released: list[SandboxHandle] = []

    async def release(self, handle: SandboxHandle) -> None:
        self.released.append(handle)


@pytest.fixture
def rsa_keys() -> _RSAKeyPair:
    return _RSAKeyPair()


# --- 1. OIDC PKCE Login, Callback, Open-Redirect & Logout ---


def test_return_to_sanitizer_blocks_open_redirects() -> None:
    assert is_safe_return_to("/rooms/abc?tab=chat") is True
    assert sanitize_return_to("/rooms/abc?tab=chat") == "/rooms/abc?tab=chat"
    for bad in (
        "",
        None,
        "//evil.com",
        "//evil.com/path",
        "https://evil.com/steal",
        "http://evil.com",
        "/\\evil.com",
        "javascript:alert(1)",
        "/rooms\r\nSet-Cookie: bad=1",
        "rooms/no-leading-slash",
    ):
        assert is_safe_return_to(bad) is False
        assert sanitize_return_to(bad) == "/"


async def test_oidc_pkce_login_callback_me_logout_and_replay_rejection(
    tmp_path: Path,
    rsa_keys: _RSAKeyPair,
) -> None:
    settings = _okta_settings(tmp_path, cookie_secure=True, cookie_name="__Host-wb_session")
    store = InMemoryWorkbenchStore()
    cipher = build_cipher(settings.encryption, environment=settings.app.environment)
    blob_store = LocalFSBlobStore(tmp_path / "blobs")
    vector_store = InMemoryRoomVectorStore()
    sandbox_mgr = _FakeSandboxManager()

    captured_token_requests: list[dict[str, str]] = []
    captured_revocations: list[dict[str, str]] = []
    issued_nonce: dict[str, str] = {}

    def okta_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "authorization_endpoint": f"{ISSUER}/v1/authorize",
                    "token_endpoint": f"{ISSUER}/v1/token",
                    "revocation_endpoint": f"{ISSUER}/v1/revoke",
                    "jwks_uri": f"{ISSUER}/v1/keys",
                },
            )
        if request.url.path.endswith("/v1/token"):
            form = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
            captured_token_requests.append(form)
            exp = int(time.time()) + 3600
            access_jwt = rsa_keys.sign(
                {
                    "iss": ISSUER,
                    "aud": AUDIENCE,
                    "sub": "okta-alice",
                    "email": "alice@corp.internal",
                    "groups": ["eng-core", "workbench-admins"],
                    "exp": exp,
                }
            )
            id_jwt = rsa_keys.sign(
                {
                    "iss": ISSUER,
                    "aud": CLIENT_ID,
                    "sub": "okta-alice",
                    "email": "alice@corp.internal",
                    "name": "Alice Engineer",
                    "nonce": issued_nonce["value"],
                    "at_hash": _compute_at_hash(access_jwt),
                    "exp": exp,
                }
            )
            return httpx.Response(
                200,
                json={
                    "token_type": "Bearer",
                    "access_token": access_jwt,
                    "id_token": id_jwt,
                    "refresh_token": "rt-alice-secret",
                    "expires_in": 3600,
                },
            )
        if request.url.path.endswith("/v1/revoke"):
            form = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
            captured_revocations.append(form)
            return httpx.Response(200, json={})
        return httpx.Response(404)

    okta_client = httpx.AsyncClient(transport=httpx.MockTransport(okta_handler))
    provider = OktaBFFAuthProvider(
        settings,
        store,
        cipher,
        http_client=okta_client,
        jwk_client=rsa_keys.jwk_client,  # type: ignore[arg-type]
    )
    app = create_app(
        settings,
        store=store,
        blob_store=blob_store,
        vector_store=vector_store,
        cipher=cipher,
        auth_provider=provider,
        sandbox_manager=sandbox_mgr,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as client:
        # 1. Open redirect sanitized to '/'
        evil_login = await client.get(
            "/v1/auth/login",
            params={"return_to": "//evil.com/phish"},
            follow_redirects=False,
        )
        assert evil_login.status_code == 302
        evil_state = parse_qs(urlsplit(evil_login.headers["location"]).query)["state"][0]
        evil_rec = store.oidc_states[hashlib.sha256(evil_state.encode()).hexdigest()]
        assert evil_rec.return_to == "/"

        # 2. Valid relative return_to login
        login_resp = await client.get(
            "/v1/auth/login",
            params={"return_to": "/rooms/42"},
            follow_redirects=False,
        )
        assert login_resp.status_code == 302
        loc = urlsplit(login_resp.headers["location"])
        assert f"{loc.scheme}://{loc.netloc}{loc.path}" == f"{ISSUER}/v1/authorize"
        q = parse_qs(loc.query)
        assert q["code_challenge_method"] == ["S256"]
        assert q["client_id"] == [CLIENT_ID]
        state = q["state"][0]
        issued_nonce["value"] = q["nonce"][0]
        code_challenge = q["code_challenge"][0]

        # 3. Callback exchanges code + PKCE verifier, verifies JWTs, sets cookies
        cb_resp = await client.get(
            "/v1/auth/callback",
            params={"code": "auth-code-123", "state": state},
            follow_redirects=False,
        )
        assert cb_resp.status_code == 302
        assert cb_resp.headers["location"] == "/rooms/42"
        assert len(captured_token_requests) == 1
        sent_verifier = captured_token_requests[0]["code_verifier"]
        expected_challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(sent_verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        assert expected_challenge == code_challenge

        # Verify Set-Cookie attributes (__Host-wb_session HttpOnly Secure SameSite=lax; wb_csrf)
        set_cookies = cb_resp.headers.get_list("set-cookie")
        session_cookie_hdr = next(c for c in set_cookies if c.startswith("__Host-wb_session="))
        assert "httponly" in session_cookie_hdr.lower()
        assert "secure" in session_cookie_hdr.lower()
        assert "samesite=lax" in session_cookie_hdr.lower()
        assert "domain=" not in session_cookie_hdr.lower()
        assert any(c.startswith("wb_csrf=") for c in set_cookies)

        # 4. Replay of same OIDC state is rejected atomically (single-use)
        replay_resp = await client.get(
            "/v1/auth/callback",
            params={"code": "auth-code-123", "state": state},
            follow_redirects=False,
        )
        assert replay_resp.status_code == 401
        assert replay_resp.json()["error"]["code"] == "OIDC_STATE_INVALID"

        # 5. /v1/auth/me works with cookie & returns security headers
        me_resp = await client.get("/v1/auth/me", headers={"X-Request-ID": "req-me-1"})
        assert me_resp.status_code == 200
        assert me_resp.headers["x-request-id"] == "req-me-1"
        assert me_resp.headers["cache-control"] == "no-store"
        assert me_resp.headers["x-content-type-options"] == "nosniff"
        assert me_resp.headers["x-frame-options"] == "DENY"
        assert me_resp.headers["referrer-policy"] == "no-referrer"
        me_data = me_resp.json()
        assert me_data["subject"] == "okta-alice"
        assert me_data["email"] == "alice@corp.internal"
        assert me_data["is_admin"] is True
        assert "eng-core" in me_data["groups"]
        csrf_token = me_data["csrf_token"]

        # Seed an active sandbox bound to Alice's session to verify logout terminates it
        active_sess = next(iter(store.sessions.values()))
        sb_id = uuid4()
        sb_kid, sb_ct = cipher.encrypt(b"runner-tok", aad=sandbox_token_aad(sb_id, "okta-alice"))
        await store.create_sandbox_session(
            SandboxSessionRecord(
                id=sb_id,
                room_id=uuid4(),
                chat_id=uuid4(),
                user_subject="okta-alice",
                session_id=active_sess.id,
                backend="docker",
                pod_or_container_id="ctr-123",
                runner_endpoint="http://10.0.0.5:8088",
                encrypted_runner_token=sb_ct,
                key_id=sb_kid,
                status="active",
                idle_expires_at=utcnow() + timedelta(minutes=20),
                max_expires_at=utcnow() + timedelta(hours=2),
            )
        )

        # 6. Logout revokes session + calls Okta /revoke + terminates sandbox
        logout_resp = await client.post(
            "/v1/auth/logout",
            headers={"Origin": ORIGIN, "X-CSRF-Token": csrf_token},
        )
        assert logout_resp.status_code == 204
        assert len(captured_revocations) == 1
        assert captured_revocations[0]["token"] == "rt-alice-secret"
        assert len(sandbox_mgr.released) == 1
        assert store.sandbox_sessions[sb_id].status == "terminated"

        # 7. Subsequent request with revoked session returns 401
        me_after = await client.get("/v1/auth/me")
        assert me_after.status_code == 401

    await okta_client.aclose()


async def test_oidc_rejects_nonce_mismatch_and_opaque_access_token(
    tmp_path: Path,
    rsa_keys: _RSAKeyPair,
) -> None:
    settings = _okta_settings(tmp_path)
    store = InMemoryWorkbenchStore()
    cipher = build_cipher(settings.encryption, environment=settings.app.environment)

    mode = {"case": "bad_nonce"}

    def bad_okta(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/token"):
            exp = int(time.time()) + 3600
            if mode["case"] == "bad_nonce":
                access_jwt = rsa_keys.sign(
                    {"iss": ISSUER, "aud": AUDIENCE, "sub": "u1", "exp": exp}
                )
                id_jwt = rsa_keys.sign(
                    {"iss": ISSUER, "aud": CLIENT_ID, "sub": "u1", "nonce": "wrong", "exp": exp}
                )
                return httpx.Response(200, json={"access_token": access_jwt, "id_token": id_jwt})
            id_jwt = rsa_keys.sign(
                {
                    "iss": ISSUER,
                    "aud": CLIENT_ID,
                    "sub": "u1",
                    "nonce": mode["nonce"],
                    "exp": exp,
                }
            )
            return httpx.Response(
                200,
                json={"access_token": "opaque-not-a-jwt", "id_token": id_jwt},
            )
        return httpx.Response(404)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(bad_okta))
    provider = OktaBFFAuthProvider(
        settings,
        store,
        cipher,
        http_client=http_client,
        jwk_client=rsa_keys.jwk_client,  # type: ignore[arg-type]
    )

    url1 = await provider.build_authorize_url("/")
    state1 = parse_qs(urlsplit(url1).query)["state"][0]
    with pytest.raises(AuthError) as exc1:
        await provider.handle_callback("code1", state1)
    assert exc1.value.code == "OIDC_NONCE_MISMATCH"

    url2 = await provider.build_authorize_url("/")
    q2 = parse_qs(urlsplit(url2).query)
    mode["case"] = "opaque"
    mode["nonce"] = q2["nonce"][0]
    with pytest.raises(AuthError) as exc2:
        await provider.handle_callback("code2", q2["state"][0])
    assert exc2.value.code == "OIDC_TOKEN_NOT_JWT"

    await http_client.aclose()


# --- 2. CSRF & Session Timeout Tests ---


async def test_csrf_rejection_acceptance_and_session_expiry(
    tmp_path: Path,
    rsa_keys: _RSAKeyPair,
) -> None:
    settings = _okta_settings(tmp_path)
    store = InMemoryWorkbenchStore()
    cipher = build_cipher(settings.encryption, environment=settings.app.environment)
    provider = OktaBFFAuthProvider(
        settings,
        store,
        cipher,
        jwk_client=rsa_keys.jwk_client,  # type: ignore[arg-type]
    )
    app = create_app(
        settings,
        store=store,
        blob_store=LocalFSBlobStore(tmp_path / "blobs"),
        vector_store=InMemoryRoomVectorStore(),
        cipher=cipher,
        auth_provider=provider,
    )

    raw_tok, csrf_tok, session_rec, _ = await _seed_user_session(
        store, cipher, rsa_keys, subject="alice", email="alice@corp.internal"
    )
    orig_last_seen = session_rec.last_seen_at

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as client:
        client.cookies.set("wb_session", raw_tok)

        # Sliding last_seen_at touch on authenticated GET
        r_me = await client.get("/v1/auth/me")
        assert r_me.status_code == 200
        assert store.sessions[session_rec.id].last_seen_at > orig_last_seen

        # Missing Origin & Referer -> 403 CSRF_ORIGIN_MISMATCH
        r_no_origin = await client.post(
            "/v1/rooms",
            json={"name": "Room 1"},
            headers={"X-CSRF-Token": csrf_tok},
        )
        assert r_no_origin.status_code == 403
        assert r_no_origin.json()["error"]["code"] == "CSRF_ORIGIN_MISMATCH"

        # Wrong Origin -> 403 CSRF_ORIGIN_MISMATCH
        r_bad_origin = await client.post(
            "/v1/rooms",
            json={"name": "Room 1"},
            headers={"Origin": "https://evil.corp.internal", "X-CSRF-Token": csrf_tok},
        )
        assert r_bad_origin.status_code == 403
        assert r_bad_origin.json()["error"]["code"] == "CSRF_ORIGIN_MISMATCH"

        # Origin: null must NOT fall back to Referer
        r_null_origin = await client.post(
            "/v1/rooms",
            json={"name": "Room 1"},
            headers={
                "Origin": "null",
                "Referer": f"{ORIGIN}/rooms",
                "X-CSRF-Token": csrf_tok,
            },
        )
        assert r_null_origin.status_code == 403
        assert r_null_origin.json()["error"]["code"] == "CSRF_ORIGIN_MISMATCH"

        # Valid Origin but missing/wrong CSRF token -> 403 CSRF_TOKEN_INVALID
        r_bad_csrf = await client.post(
            "/v1/rooms",
            json={"name": "Room 1"},
            headers={"Origin": ORIGIN, "X-CSRF-Token": "wrong-token"},
        )
        assert r_bad_csrf.status_code == 403
        assert r_bad_csrf.json()["error"]["code"] == "CSRF_TOKEN_INVALID"

        # Valid Referer fallback (no Origin) + valid X-CSRF-Token -> 201
        r_ok_ref = await client.post(
            "/v1/rooms",
            json={"name": "Room Via Referer"},
            headers={"Referer": f"{ORIGIN}/rooms", "X-CSRF-Token": csrf_tok},
        )
        assert r_ok_ref.status_code == 201

        # logout-all revokes multiple sessions for Alice
        raw_tok2, _, sess2, _ = await _seed_user_session(
            store, cipher, rsa_keys, subject="alice", email="alice@corp.internal"
        )
        r_logout_all = await client.post(
            "/v1/auth/logout-all",
            headers={"Origin": ORIGIN, "X-CSRF-Token": csrf_tok},
        )
        assert r_logout_all.status_code == 204
        assert store.sessions[sess2.id].revoked_at is not None
        client.cookies.set("wb_session", raw_tok2)
        assert (await client.get("/v1/auth/me")).status_code == 401

        # Idle-expired session -> 401
        idle_tok, _, _, _ = await _seed_user_session(
            store,
            cipher,
            rsa_keys,
            subject="idle-user",
            email="idle@corp.internal",
            idle_ttl_seconds=-10,
            absolute_ttl_seconds=3600,
        )
        client.cookies.set("wb_session", idle_tok)
        assert (await client.get("/v1/auth/me")).status_code == 401

        # Absolute-expired session -> 401
        abs_tok, _, _, _ = await _seed_user_session(
            store,
            cipher,
            rsa_keys,
            subject="abs-user",
            email="abs@corp.internal",
            idle_ttl_seconds=3600,
            absolute_ttl_seconds=-10,
        )
        client.cookies.set("wb_session", abs_tok)
        assert (await client.get("/v1/auth/me")).status_code == 401


# --- 3. Multi-Replica Refresh Lease Concurrency ---


async def test_refresh_lease_concurrency_single_okta_call_and_invalid_grant(
    tmp_path: Path,
    rsa_keys: _RSAKeyPair,
) -> None:
    settings = _okta_settings(tmp_path)
    store = InMemoryWorkbenchStore()
    cipher = build_cipher(settings.encryption, environment=settings.app.environment)

    refresh_calls = 0
    new_access_jwt = rsa_keys.sign(
        {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": "bob",
            "email": "bob@corp.internal",
            "groups": ["eng-sre", "workbench-admins"],
            "exp": int(time.time()) + 3600,
        }
    )

    async def slow_okta_handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json={"token_endpoint": f"{ISSUER}/v1/token"})
        if request.url.path.endswith("/v1/token"):
            refresh_calls += 1
            await asyncio.sleep(0.08)
            return httpx.Response(
                200,
                json={
                    "access_token": new_access_jwt,
                    "refresh_token": "rt-rotated-2",
                    "expires_in": 3600,
                },
            )
        return httpx.Response(404)

    okta_client = httpx.AsyncClient(transport=httpx.MockTransport(slow_okta_handler))
    provider = OktaBFFAuthProvider(
        settings,
        store,
        cipher,
        http_client=okta_client,
        jwk_client=rsa_keys.jwk_client,  # type: ignore[arg-type]
        refresh_poll_interval=0.02,
        refresh_poll_timeout=2.0,
    )

    _, _, expiring_session, _ = await _seed_user_session(
        store,
        cipher,
        rsa_keys,
        subject="bob",
        email="bob@corp.internal",
        groups=["eng-sre"],
        is_admin=False,
        access_ttl_seconds=30,
    )

    # 5 concurrent callers across simulated replicas must trigger ONLY ONE Okta refresh
    tokens = await asyncio.gather(
        *(provider.get_valid_access_token(expiring_session) for _ in range(5))
    )
    assert refresh_calls == 1
    assert all(tok == new_access_jwt for tok in tokens)

    refreshed = await store.get_session_by_id(expiring_session.id)
    assert refreshed is not None
    assert refreshed.refresh_locked_until is None
    assert refreshed.is_admin is True
    assert "workbench-admins" in refreshed.groups_snapshot
    await okta_client.aclose()

    # invalid_grant must revoke the session and raise 401 AuthError
    def invalid_grant_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/token"):
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(404)

    bad_client = httpx.AsyncClient(transport=httpx.MockTransport(invalid_grant_handler))
    bad_provider = OktaBFFAuthProvider(
        settings,
        store,
        cipher,
        http_client=bad_client,
        jwk_client=rsa_keys.jwk_client,  # type: ignore[arg-type]
    )
    _, _, bad_sess, _ = await _seed_user_session(
        store,
        cipher,
        rsa_keys,
        subject="charlie",
        email="charlie@corp.internal",
        access_ttl_seconds=10,
    )
    with pytest.raises(AuthError) as exc_info:
        await bad_provider.get_valid_access_token(bad_sess)
    assert exc_info.value.code == "SESSION_REVOKED"
    revoked_row = await store.get_session_by_id(bad_sess.id)
    assert revoked_row is not None and revoked_row.revoked_at is not None
    await bad_client.aclose()

    # Empty groups claim ("groups": []) on refresh MUST clear groups_snapshot and revoke is_admin
    empty_groups_jwt = rsa_keys.sign(
        {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": "demoted-admin",
            "email": "demoted@corp.internal",
            "groups": [],
            "exp": int(time.time()) + 3600,
        }
    )

    def empty_groups_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/token"):
            return httpx.Response(
                200,
                json={
                    "access_token": empty_groups_jwt,
                    "refresh_token": "rt-demoted-2",
                    "expires_in": 3600,
                },
            )
        return httpx.Response(404)

    demote_client = httpx.AsyncClient(transport=httpx.MockTransport(empty_groups_handler))
    demote_provider = OktaBFFAuthProvider(
        settings,
        store,
        cipher,
        http_client=demote_client,
        jwk_client=rsa_keys.jwk_client,  # type: ignore[arg-type]
    )
    _, _, demoted_sess, _ = await _seed_user_session(
        store,
        cipher,
        rsa_keys,
        subject="demoted-admin",
        email="demoted@corp.internal",
        groups=["workbench-admins", "eng-core"],
        is_admin=True,
        access_ttl_seconds=10,
    )
    refreshed_tok = await demote_provider.get_valid_access_token(demoted_sess)
    assert refreshed_tok == empty_groups_jwt
    updated_demoted = await store.get_session_by_id(demoted_sess.id)
    assert updated_demoted is not None
    assert updated_demoted.groups_snapshot == []
    assert updated_demoted.is_admin is False
    await demote_client.aclose()


# --- 4. Tracehound Search Proxy, :path Encoding, JWT Forwarding & SSE / 503 ---


async def test_tracehound_search_proxy_jwt_forwarding_path_encoding_and_sse(
    tmp_path: Path,
    rsa_keys: _RSAKeyPair,
) -> None:
    settings = _okta_settings(tmp_path, tracehound_auth_mode="okta_passthrough")
    store = InMemoryWorkbenchStore()
    cipher = build_cipher(settings.encryption, environment=settings.app.environment)
    provider = OktaBFFAuthProvider(
        settings,
        store,
        cipher,
        jwk_client=rsa_keys.jwk_client,  # type: ignore[arg-type]
    )

    recorded_requests: list[tuple[str, str, dict[str, str]]] = []
    answer_disabled = False

    def tracehound_handler(request: httpx.Request) -> httpx.Response:
        recorded_requests.append(
            (request.method, str(request.url.raw_path.decode("ascii")), dict(request.headers))
        )
        if request.url.path == "/v1/search":
            return httpx.Response(
                200,
                json={"query": "oom", "took_ms": 12, "total_returned": 1, "results": []},
            )
        if request.url.path.startswith("/v1/documents/"):
            if "missing" in request.url.path:
                return httpx.Response(404, json={"detail": "Document not found."})
            doc_id = request.url.path.removeprefix("/v1/documents/")
            return httpx.Response(200, json={"parent_doc_id": doc_id, "chunks": []})
        if request.url.path == "/v1/sources":
            return httpx.Response(200, json={"active_collection": "col1", "llm_enabled": True})
        if request.url.path == "/v1/feedback":
            return httpx.Response(202, json={"status": "recorded"})
        if request.url.path == "/v1/answer":
            if answer_disabled:
                return httpx.Response(503, json={"detail": "LLM answer synthesis is disabled."})
            body = json.loads(request.content.decode("utf-8"))
            if body.get("stream"):
                sse_body = (
                    b'data: {"type":"delta","delta":"Hello "}\n\n'
                    b'data: {"type":"done"}\n\n'
                )
                return httpx.Response(
                    200,
                    content=sse_body,
                    headers={"content-type": "text/event-stream"},
                )
            return httpx.Response(200, json={"answer": "Hello", "citations": []})
        return httpx.Response(404)

    th_client = httpx.AsyncClient(
        base_url=settings.tracehound.base_url,
        transport=httpx.MockTransport(tracehound_handler),
    )
    app = create_app(
        settings,
        store=store,
        blob_store=LocalFSBlobStore(tmp_path / "blobs"),
        vector_store=InMemoryRoomVectorStore(),
        cipher=cipher,
        auth_provider=provider,
        tracehound_http_client=th_client,
    )

    raw_tok, csrf_tok, _, expected_jwt = await _seed_user_session(
        store, cipher, rsa_keys, subject="alice", email="alice@corp.internal"
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as client:
        client.cookies.set("wb_session", raw_tok)
        mut_headers = {
            "Origin": ORIGIN,
            "X-CSRF-Token": csrf_tok,
            "X-Request-ID": "trace-req-99",
        }

        # POST /v1/search forwards JWT & X-Request-ID
        r_search = await client.post("/v1/search", json={"query": "oom"}, headers=mut_headers)
        assert r_search.status_code == 200
        assert r_search.json()["query"] == "oom"
        _, _, hdrs = recorded_requests[-1]
        assert hdrs["authorization"] == f"Bearer {expected_jwt}"
        assert hdrs["x-request-id"] == "trace-req-99"

        # GET /v1/documents/{parent_doc_id:path} preserves per-segment encoding for ':' and '/'
        r_doc1 = await client.get("/v1/documents/kb_postgres:KB-4021?chunk_index=2&window=3")
        assert r_doc1.status_code == 200
        assert (
            recorded_requests[-1][1]
            == "/v1/documents/kb_postgres%3AKB-4021?window=3&chunk_index=2"
        )

        r_doc2 = await client.get("/v1/documents/git/org:docs/runbook.md?window=1")
        assert r_doc2.status_code == 200
        assert recorded_requests[-1][1] == "/v1/documents/git/org%3Adocs/runbook.md?window=1"

        # 404 passthrough
        r_doc_missing = await client.get("/v1/documents/kb:missing")
        assert r_doc_missing.status_code == 404

        # GET /v1/sources & POST /v1/feedback (202)
        assert (await client.get("/v1/sources")).status_code == 200
        r_fb = await client.post(
            "/v1/feedback",
            json={"query": "oom", "signal": "up"},
            headers=mut_headers,
        )
        assert r_fb.status_code == 202

        # POST /v1/answer SSE stream passthrough
        r_sse = await client.post(
            "/v1/answer",
            json={"query": "oom", "stream": True},
            headers=mut_headers,
        )
        assert r_sse.status_code == 200
        assert "text/event-stream" in r_sse.headers["content-type"]
        assert "no-store" in r_sse.headers["cache-control"]
        assert r_sse.headers["x-accel-buffering"] == "no"
        assert '{"type":"delta","delta":"Hello "}' in r_sse.text

        # Graceful 503 passthrough when Tracehound LLM is disabled
        answer_disabled = True
        r_503 = await client.post(
            "/v1/answer",
            json={"query": "oom", "stream": True},
            headers=mut_headers,
        )
        assert r_503.status_code == 503
        assert "disabled" in r_503.json()["detail"].lower()

    await th_client.aclose()


async def test_tracehound_proxy_api_key_mode(
    tmp_path: Path,
    rsa_keys: _RSAKeyPair,
) -> None:
    settings = _okta_settings(
        tmp_path,
        tracehound_auth_mode="api_key",
        tracehound_api_key="th-svc-key-123",
    )
    store = InMemoryWorkbenchStore()
    cipher = build_cipher(settings.encryption, environment=settings.app.environment)
    provider = OktaBFFAuthProvider(
        settings,
        store,
        cipher,
        jwk_client=rsa_keys.jwk_client,  # type: ignore[arg-type]
    )
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"sources": []})

    th_client = httpx.AsyncClient(
        base_url=settings.tracehound.base_url,
        transport=httpx.MockTransport(handler),
    )
    app = create_app(
        settings,
        store=store,
        blob_store=LocalFSBlobStore(tmp_path / "blobs"),
        vector_store=InMemoryRoomVectorStore(),
        cipher=cipher,
        auth_provider=provider,
        tracehound_http_client=th_client,
    )
    raw_tok, _, _, _ = await _seed_user_session(
        store, cipher, rsa_keys, subject="alice", email="alice@corp.internal"
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        client.cookies.set("wb_session", raw_tok)
        resp = await client.get("/v1/sources")
        assert resp.status_code == 200
        assert seen_auth == ["Bearer th-svc-key-123"]
    await th_client.aclose()


# --- 5. Room RBAC Matrix, 404 Anti-Enumeration, Group Cap, Last-Owner & Admin Routes ---


async def test_rooms_rbac_matrix_anti_enumeration_pins_and_admin_routes(
    tmp_path: Path,
    rsa_keys: _RSAKeyPair,
) -> None:
    settings = _okta_settings(tmp_path)
    store = InMemoryWorkbenchStore()
    cipher = build_cipher(settings.encryption, environment=settings.app.environment)
    vector_store = InMemoryRoomVectorStore()
    sandbox_mgr = _FakeSandboxManager()
    provider = OktaBFFAuthProvider(
        settings,
        store,
        cipher,
        jwk_client=rsa_keys.jwk_client,  # type: ignore[arg-type]
    )

    builtin_mcp = await store.seed_builtin_tracehound_mcp(
        mcp_url="https://tracehound.corp.internal/mcp",
        tracehound_auth_mode="okta_passthrough",
    )

    app = create_app(
        settings,
        store=store,
        blob_store=LocalFSBlobStore(tmp_path / "blobs"),
        vector_store=vector_store,
        cipher=cipher,
        auth_provider=provider,
        sandbox_manager=sandbox_mgr,
    )

    owner_tok, owner_csrf, _, _ = await _seed_user_session(
        store, cipher, rsa_keys, subject="alice", email="alice@corp.internal", groups=["eng"]
    )
    editor_tok, editor_csrf, _, _ = await _seed_user_session(
        store, cipher, rsa_keys, subject="bob", email="bob@corp.internal", groups=["sre-team"]
    )
    viewer_tok, viewer_csrf, _, _ = await _seed_user_session(
        store, cipher, rsa_keys, subject="carol", email="carol@corp.internal", groups=["sales"]
    )
    outsider_tok, outsider_csrf, _, _ = await _seed_user_session(
        store, cipher, rsa_keys, subject="dave", email="dave@corp.internal", groups=["other"]
    )
    admin_tok, admin_csrf, _, _ = await _seed_user_session(
        store,
        cipher,
        rsa_keys,
        subject="admin-zoe",
        email="zoe@corp.internal",
        groups=["workbench-admins"],
        is_admin=True,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as client:

        def _as(tok: str, csrf: str) -> dict[str, str]:
            client.cookies.set("wb_session", tok)
            return {"Origin": ORIGIN, "X-CSRF-Token": csrf}

        # Owner creates private room
        hdrs = _as(owner_tok, owner_csrf)
        r_create = await client.post(
            "/v1/rooms",
            json={
                "name": "Incident War Room",
                "description": "Prod triage",
                "visibility": "private",
            },
            headers=hdrs,
        )
        assert r_create.status_code == 201
        room_id = r_create.json()["id"]
        assert r_create.json()["effective_role"] == "owner"

        # 404 anti-enumeration for non-member (outsider AND admin without membership!)
        for tok, csrf in ((outsider_tok, outsider_csrf), (admin_tok, admin_csrf)):
            h = _as(tok, csrf)
            assert (await client.get(f"/v1/rooms/{room_id}")).status_code == 404
            r_p = await client.patch(f"/v1/rooms/{room_id}", json={"name": "Hack"}, headers=h)
            assert r_p.status_code == 404
            assert (await client.delete(f"/v1/rooms/{room_id}", headers=h)).status_code == 404
            assert (await client.get(f"/v1/rooms/{room_id}/members")).status_code == 404
            r_pin_404 = await client.post(
                f"/v1/rooms/{room_id}/pins",
                json={"parent_doc_id": "kb:1", "title": "Doc", "source_type": "kb", "url": ""},
                headers=h,
            )
            assert r_pin_404.status_code == 404

        # Owner invites Carol as viewer BY EMAIL
        hdrs = _as(owner_tok, owner_csrf)
        r_inv = await client.post(
            f"/v1/rooms/{room_id}/members",
            json={"email_or_subject": "carol@corp.internal", "role": "viewer"},
            headers=hdrs,
        )
        assert r_inv.status_code == 201
        assert r_inv.json()["user_subject"] == "carol"
        assert r_inv.json()["email"] == "carol@corp.internal"

        # Viewer can read room & pins, gets 403 on editor/owner actions
        v_hdrs = _as(viewer_tok, viewer_csrf)
        assert (await client.get(f"/v1/rooms/{room_id}")).status_code == 200
        assert (await client.get(f"/v1/rooms/{room_id}/pins")).status_code == 200
        r_v_pin = await client.post(
            f"/v1/rooms/{room_id}/pins",
            json={"parent_doc_id": "kb:1", "title": "Doc", "source_type": "kb", "url": ""},
            headers=v_hdrs,
        )
        assert r_v_pin.status_code == 403
        assert r_v_pin.json()["error"]["code"] == "INSUFFICIENT_ROOM_ROLE"
        r_v_patch = await client.patch(
            f"/v1/rooms/{room_id}",
            json={"name": "X"},
            headers=v_hdrs,
        )
        assert r_v_patch.status_code == 403

        # Okta Group Grant cap: 'owner' MUST be rejected (422 INVALID_GROUP_GRANT_ROLE)
        hdrs = _as(owner_tok, owner_csrf)
        r_bad_grp = await client.post(
            f"/v1/rooms/{room_id}/groups",
            json={"okta_group": "sre-team", "role": "owner"},
            headers=hdrs,
        )
        assert r_bad_grp.status_code == 422
        assert r_bad_grp.json()["error"]["code"] == "INVALID_GROUP_GRANT_ROLE"

        # Grant sre-team 'editor' -> Bob inherits editor role!
        r_grp = await client.post(
            f"/v1/rooms/{room_id}/groups",
            json={"okta_group": "sre-team", "role": "editor"},
            headers=hdrs,
        )
        assert r_grp.status_code == 201

        e_hdrs = _as(editor_tok, editor_csrf)
        r_bob_room = await client.get(f"/v1/rooms/{room_id}")
        assert r_bob_room.status_code == 200
        assert r_bob_room.json()["effective_role"] == "editor"

        # Editor can pin & unpin Tracehound docs, but cannot PATCH room or manage members
        r_pin = await client.post(
            f"/v1/rooms/{room_id}/pins",
            json={
                "parent_doc_id": "kb_postgres:KB-4021",
                "title": "Postgres Tuning",
                "source_type": "kb_postgres",
                "url": "https://kb.corp.internal/4021",
                "note": "Primary runbook",
            },
            headers=e_hdrs,
        )
        assert r_pin.status_code == 201
        pin_id = r_pin.json()["id"]
        r_e_patch = await client.patch(
            f"/v1/rooms/{room_id}",
            json={"name": "No"},
            headers=e_hdrs,
        )
        assert r_e_patch.status_code == 403
        r_unpin = await client.delete(f"/v1/rooms/{room_id}/pins/{pin_id}", headers=e_hdrs)
        assert r_unpin.status_code == 204

        # Last-owner protection: Alice cannot demote or remove herself while sole owner
        hdrs = _as(owner_tok, owner_csrf)
        r_demote_last = await client.patch(
            f"/v1/rooms/{room_id}/members/alice",
            json={"role": "editor"},
            headers=hdrs,
        )
        assert r_demote_last.status_code == 403
        assert r_demote_last.json()["error"]["code"] == "LAST_OWNER_PROTECTED"

        r_del_last = await client.delete(f"/v1/rooms/{room_id}/members/alice", headers=hdrs)
        assert r_del_last.status_code == 403
        assert r_del_last.json()["error"]["code"] == "LAST_OWNER_PROTECTED"

        # Room search filters out soft-deleted artifacts and enforces room scope
        room_uuid = UUID(room_id)
        art = await store.create_or_get_artifact(
            room_id=room_uuid,
            name="notes.md",
            mime_type="text/markdown",
            kind="markdown",
            created_by="alice",
        )
        ver = await store.allocate_next_artifact_version(
            artifact_id=art.id,
            room_id=room_uuid,
            pending_key=None,
            storage_key="k",
            expected_size_bytes=10,
            expected_mime_type="text/markdown",
            created_by="alice",
        )
        await store.finalize_artifact_version_upload(
            ver.id, storage_key="k", size_bytes=10, content_sha256="abc"
        )
        await vector_store.upsert_artifact_chunks(
            room_uuid,
            art.id,
            1,
            [
                ArtifactChunk(
                    chunk_index=0,
                    text="kubernetes crashloop debugging",
                    artifact_name="notes.md",
                )
            ],
        )
        r_rsearch = await client.post(
            f"/v1/rooms/{room_id}/search",
            json={"query": "crashloop"},
            headers=hdrs,
        )
        assert r_rsearch.status_code == 200
        assert len(r_rsearch.json()["items"]) == 1

        # Non-admin blocked from /v1/admin/* -> 403 ADMIN_REQUIRED
        r_non_admin = await client.get("/v1/admin/audit-logs")
        assert r_non_admin.status_code == 403
        assert r_non_admin.json()["error"]["code"] == "ADMIN_REQUIRED"

        # Admin: MCP catalog CRUD + built-in Tracehound delete protection
        a_hdrs = _as(admin_tok, admin_csrf)
        r_cat_create = await client.post(
            "/v1/admin/mcp-catalog",
            json={
                "slug": "jira-internal",
                "name": "Jira MCP",
                "url": "https://jira-mcp.corp.internal/mcp",
                "transport": "streamable_http",
                "auth_mode": "okta_passthrough",
                "tool_policy": {"auto_approve_tools": ["get_issue"], "trust_readonly_hint": True},
            },
            headers=a_hdrs,
        )
        assert r_cat_create.status_code == 201
        jira_id = r_cat_create.json()["id"]
        assert r_cat_create.json()["is_org_catalog"] is True

        r_cat_list = await client.get("/v1/admin/mcp-catalog")
        assert r_cat_list.status_code == 200
        assert len(r_cat_list.json()["items"]) == 2

        r_cat_patch = await client.patch(
            f"/v1/admin/mcp-catalog/{jira_id}",
            json={"name": "Jira Internal MCP"},
            headers=a_hdrs,
        )
        assert r_cat_patch.status_code == 200
        assert r_cat_patch.json()["name"] == "Jira Internal MCP"

        # Built-in Tracehound MCP protected from delete
        r_del_builtin = await client.delete(
            f"/v1/admin/mcp-catalog/{builtin_mcp.id}",
            headers=a_hdrs,
        )
        assert r_del_builtin.status_code == 409
        assert r_del_builtin.json()["error"]["code"] == "BUILTIN_MCP_PROTECTED"

        r_del_jira = await client.delete(f"/v1/admin/mcp-catalog/{jira_id}", headers=a_hdrs)
        assert r_del_jira.status_code == 204

        # Admin break-glass room ownership transfer (audited)
        r_xfer = await client.post(
            f"/v1/admin/rooms/{room_id}/transfer-owner",
            json={"new_owner_subject": "bob", "reason": "Alice offboarded"},
            headers=a_hdrs,
        )
        assert r_xfer.status_code == 200
        assert r_xfer.json()["owner_subject"] == "bob"

        # Admin sandboxes list & terminate
        sb_id = uuid4()
        sb_kid, sb_ct = cipher.encrypt(b"secret-runner-token", aad=sandbox_token_aad(sb_id, "bob"))
        await store.create_sandbox_session(
            SandboxSessionRecord(
                id=sb_id,
                room_id=room_uuid,
                chat_id=uuid4(),
                user_subject="bob",
                backend="k8s_agent_sandbox",
                pod_or_container_id="pod-sb-1",
                runner_endpoint="https://10.2.0.9:8088",
                encrypted_runner_token=sb_ct,
                key_id=sb_kid,
                status="active",
                idle_expires_at=utcnow() + timedelta(minutes=20),
                max_expires_at=utcnow() + timedelta(hours=2),
            )
        )
        r_sbs = await client.get("/v1/admin/sandboxes")
        assert r_sbs.status_code == 200
        sb_items = r_sbs.json()["items"]
        assert len(sb_items) == 1
        assert "encrypted_runner_token" not in sb_items[0]

        r_term = await client.post(f"/v1/admin/sandboxes/{sb_id}/terminate", headers=a_hdrs)
        assert r_term.status_code == 200
        assert r_term.json()["status"] == "terminated"
        assert len(sandbox_mgr.released) == 1
        assert store.sandbox_sessions[sb_id].status == "terminated"

        # Admin audit logs pagination
        r_logs_p1 = await client.get("/v1/admin/audit-logs?limit=3")
        assert r_logs_p1.status_code == 200
        assert len(r_logs_p1.json()["items"]) == 3
        assert r_logs_p1.json()["next_cursor"] is not None

        # Room soft-delete enqueues immediate delete_vectors job
        e_hdrs = _as(editor_tok, editor_csrf)
        r_del_room = await client.delete(f"/v1/rooms/{room_id}", headers=e_hdrs)
        assert r_del_room.status_code == 204
        has_del_job = any(
            j.job_type == "delete_vectors" and j.artifact_id == art.id for j in store.jobs.values()
        )
        assert has_del_job
        assert (await client.get(f"/v1/rooms/{room_id}")).status_code == 404


# --- 6. Health, Metrics, Dev Mode & Production Guardrail ---


async def test_health_metrics_dev_mode_and_production_guardrail(tmp_path: Path) -> None:
    dev_settings = WorkbenchSettings(
        app=AppConfig(
            environment="development",
            public_origin="http://localhost:8081",
            allowed_origins=["http://localhost:8081"],
        ),
        auth=AuthConfig(mode="none"),
        storage=StorageConfig(backend="local_fs", local_root_dir=str(tmp_path / "dev-blobs")),
    )
    store = InMemoryWorkbenchStore()
    app = create_app(
        dev_settings,
        store=store,
        blob_store=LocalFSBlobStore(tmp_path / "dev-blobs"),
        vector_store=InMemoryRoomVectorStore(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost:8081",
    ) as client:
        assert (await client.get("/health/live")).json() == {"status": "ok"}
        r_ready = await client.get("/health/ready")
        assert r_ready.status_code == 200
        assert r_ready.json()["status"] == "ready"
        r_metrics = await client.get("/metrics")
        assert r_metrics.status_code == 200
        assert "workbench_http_requests_total" in r_metrics.text

        r_me = await client.get("/v1/auth/me")
        assert r_me.status_code == 200
        assert r_me.json()["auth_mode"] == "none"
        assert r_me.json()["subject"] == "dev-user"

    # Production fail-fast guardrail: auth.mode='none' raises ConfigurationError in lifespan
    bad_prod = WorkbenchSettings(
        app=AppConfig(environment="production", public_origin=ORIGIN, allowed_origins=[ORIGIN]),
        auth=AuthConfig(mode="none", cookie_secure=False),
        encryption=EncryptionConfig(active_key_id="k1", keys={"k1": generate_key_b64()}),
        storage=StorageConfig(backend="local_fs", local_root_dir=str(tmp_path / "prod-blobs")),
    )
    prod_app = create_app(
        bad_prod,
        store=store,
        blob_store=LocalFSBlobStore(tmp_path / "prod-blobs"),
        vector_store=InMemoryRoomVectorStore(),
    )
    with pytest.raises(ConfigurationError):
        async with prod_app.router.lifespan_context(prod_app):
            pass
