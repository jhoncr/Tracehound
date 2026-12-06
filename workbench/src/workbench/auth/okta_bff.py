from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import secrets
import ssl
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

import httpx
import jwt
import structlog

from workbench.auth.session_store import (
    generate_csrf_token,
    generate_session_token,
    hash_session_token,
)
from workbench.core.config import WorkbenchSettings
from workbench.core.crypto import EnvelopeCipher, oidc_state_aad, session_aad
from workbench.core.errors import AuthError, ConfigurationError, UpstreamError
from workbench.core.models import (
    AuthenticatedSession,
    AuthenticatedUser,
    SessionRecord,
    utcnow,
)

logger = structlog.get_logger(__name__)

_SAFE_RETURN_TO_RE = re.compile(r"^/(?![/\\])")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_AT_HASH_ALGS: dict[str, Any] = {
    "RS256": hashlib.sha256,
    "ES256": hashlib.sha256,
    "PS256": hashlib.sha256,
    "RS384": hashlib.sha384,
    "ES384": hashlib.sha384,
    "PS384": hashlib.sha384,
    "RS512": hashlib.sha512,
    "ES512": hashlib.sha512,
    "PS512": hashlib.sha512,
}


@runtime_checkable
class AuthProvider(Protocol):
    """Protocol for Workbench BFF authentication providers (§10.1)."""

    async def build_authorize_url(self, return_to: str) -> str: ...

    async def handle_callback(self, code: str, state: str) -> AuthenticatedSession: ...

    async def get_valid_access_token(self, session: SessionRecord) -> str: ...

    async def revoke_session(self, session: SessionRecord) -> None: ...


def is_safe_return_to(return_to: str | None) -> bool:
    """Verify return_to is strictly a relative same-origin path matching ^/(?![/\\\\]) (§4.1)."""
    if not return_to or not isinstance(return_to, str):
        return False
    if _CONTROL_CHARS_RE.search(return_to):
        return False
    if "\\" in return_to:
        return False
    if not _SAFE_RETURN_TO_RE.match(return_to):
        return False
    parsed = urlsplit(return_to)
    if parsed.scheme or parsed.netloc:
        return False
    if not parsed.path.startswith("/") or parsed.path.startswith("//"):
        return False
    return True


def sanitize_return_to(return_to: str | None) -> str:
    """Sanitize return_to to a safe relative path, defaulting to '/' on open-redirect attempts."""
    if is_safe_return_to(return_to):
        assert return_to is not None
        return return_to
    return "/"


def _pkce_s256_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _extract_groups_claim(claims: dict[str, Any]) -> list[str]:
    raw = claims.get("groups")
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [g.strip() for g in re.split(r"[,\s]+", raw) if g.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(g).strip() for g in raw if str(g).strip()]
    else:
        items = [str(raw).strip()] if str(raw).strip() else []
    seen: set[str] = set()
    deduped: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


def _verify_at_hash(id_token: str, access_token: str, at_hash_claim: str) -> None:
    """Verify OIDC at_hash claim against access_token per OIDC Core §3.1.3.6."""
    header = jwt.get_unverified_header(id_token)
    alg = str(header.get("alg", "RS256"))
    hash_fn = _AT_HASH_ALGS.get(alg, hashlib.sha256)
    digest = hash_fn(access_token.encode("ascii")).digest()
    left_half = digest[: len(digest) // 2]
    expected = base64.urlsafe_b64encode(left_half).rstrip(b"=").decode("ascii")
    if not hmac.compare_digest(expected, str(at_hash_claim)):
        raise AuthError(
            "ID token at_hash does not match access token.",
            code="OIDC_AT_HASH_INVALID",
        )


def _build_ssl_context(ca_bundle_path: str) -> ssl.SSLContext | None:
    cleaned = ca_bundle_path.strip()
    if not cleaned:
        return None
    return ssl.create_default_context(cafile=cleaned)


class OktaBFFAuthProvider:
    """Okta OIDC Authorization Code + PKCE S256 BFF AuthProvider (§4.1, §4.4)."""

    def __init__(
        self,
        settings: WorkbenchSettings,
        store: Any,
        cipher: EnvelopeCipher,
        *,
        http_client: httpx.AsyncClient | None = None,
        jwk_client: jwt.PyJWKClient | None = None,
        refresh_window_seconds: int = 90,
        refresh_lease_seconds: int = 15,
        refresh_poll_interval: float = 0.2,
        refresh_poll_timeout: float = 5.0,
    ) -> None:
        self._settings = settings
        self._okta = settings.auth.okta
        self._store = store
        self._cipher = cipher
        self._external_http_client = http_client is not None
        self._http_client = http_client
        self._jwk_client = jwk_client
        self._refresh_window_seconds = refresh_window_seconds
        self._refresh_lease_seconds = refresh_lease_seconds
        self._refresh_poll_interval = refresh_poll_interval
        self._refresh_poll_timeout = refresh_poll_timeout
        self._discovery_cache: dict[str, Any] | None = None
        self._discovery_lock = asyncio.Lock()

    async def close(self) -> None:
        if self._http_client is not None and not self._external_http_client:
            await self._http_client.aclose()
            self._http_client = None

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            ssl_ctx = _build_ssl_context(self._okta.ca_bundle_path)
            verify: ssl.SSLContext | bool = ssl_ctx if ssl_ctx is not None else True
            self._http_client = httpx.AsyncClient(
                timeout=15.0,
                verify=verify,
                follow_redirects=False,
            )
        return self._http_client

    def _issuer_base(self) -> str:
        issuer = self._okta.issuer.strip().rstrip("/")
        if not issuer:
            raise ConfigurationError(
                "auth.okta.issuer must be configured for okta_bff mode.",
                code="OKTA_MISCONFIGURED",
            )
        return issuer

    async def _get_discovery(self) -> dict[str, Any]:
        if self._discovery_cache is not None:
            return self._discovery_cache
        async with self._discovery_lock:
            if self._discovery_cache is not None:
                return self._discovery_cache
            issuer = self._issuer_base()
            defaults = {
                "authorization_endpoint": f"{issuer}/v1/authorize",
                "token_endpoint": f"{issuer}/v1/token",
                "revocation_endpoint": f"{issuer}/v1/revoke",
                "jwks_uri": self._okta.jwks_url.strip() or f"{issuer}/v1/keys",
            }
            discovery_url = f"{issuer}/.well-known/openid-configuration"
            try:
                resp = await self._get_http_client().get(discovery_url)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        merged = dict(defaults)
                        for key in (
                            "authorization_endpoint",
                            "token_endpoint",
                            "revocation_endpoint",
                            "jwks_uri",
                        ):
                            val = data.get(key)
                            if isinstance(val, str) and val.strip():
                                merged[key] = val.strip()
                        if self._okta.jwks_url.strip():
                            merged["jwks_uri"] = self._okta.jwks_url.strip()
                        self._discovery_cache = merged
                        return self._discovery_cache
            except Exception as exc:
                logger.warning("okta_discovery_fallback", issuer=issuer, error=str(exc))
            self._discovery_cache = defaults
            return self._discovery_cache

    async def _get_jwk_client(self) -> jwt.PyJWKClient:
        if self._jwk_client is None:
            discovery = await self._get_discovery()
            jwks_uri = str(discovery["jwks_uri"])
            ssl_ctx = _build_ssl_context(self._okta.ca_bundle_path)
            self._jwk_client = jwt.PyJWKClient(
                jwks_uri,
                cache_keys=True,
                cache_jwk_set=True,
                lifespan=300.0,
                ssl_context=ssl_ctx,
            )
        return self._jwk_client

    async def _decode_jwt(
        self,
        token: str,
        *,
        audience: str | None,
        require_claims: list[str],
        token_label: str,
    ) -> dict[str, Any]:
        if token.count(".") != 2:
            raise AuthError(
                f"Okta {token_label} must be a signed JWT.",
                code="OIDC_TOKEN_NOT_JWT",
            )
        jwk_client = await self._get_jwk_client()
        try:
            signing_key = await asyncio.to_thread(jwk_client.get_signing_key_from_jwt, token)
        except Exception as exc:
            logger.warning("okta_jwks_lookup_failed", token_label=token_label, error=str(exc))
            raise AuthError(
                f"Unable to verify Okta {token_label} signing key.",
                code="OIDC_SIGNING_KEY_ERROR",
            ) from exc

        issuer = self._issuer_base()
        decode_kwargs: dict[str, Any] = {
            "algorithms": ["RS256", "ES256"],
            "issuer": issuer,
            "options": {
                "require": require_claims,
                "verify_signature": True,
                "verify_exp": True,
                "verify_iss": True,
                "verify_aud": bool(audience),
            },
        }
        if audience:
            decode_kwargs["audience"] = audience

        try:
            claims: dict[str, Any] = jwt.decode(token, signing_key.key, **decode_kwargs)
        except jwt.ExpiredSignatureError as exc:
            raise AuthError(f"Okta {token_label} has expired.", code="OIDC_TOKEN_EXPIRED") from exc
        except jwt.PyJWTError as exc:
            raise AuthError(
                f"Invalid Okta {token_label}: {exc}",
                code="OIDC_TOKEN_INVALID",
            ) from exc
        return claims

    def _compute_is_admin(self, groups: list[str]) -> bool:
        admin_groups = {g.strip() for g in self._settings.auth.admin_groups if g.strip()}
        return bool(admin_groups and any(g in admin_groups for g in groups))

    def _decrypt_session_tokens(self, session: SessionRecord) -> dict[str, Any]:
        raw = self._cipher.decrypt(
            session.key_id,
            session.encrypted_tokens,
            aad=session_aad(session.id, session.user_subject),
        )
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise AuthError("Corrupt session token bundle.", code="SESSION_CORRUPT")
        return parsed

    async def build_authorize_url(self, return_to: str = "/") -> str:
        """Generate PKCE S256 + state + nonce, persist in oidc_auth_states, and build Okta URL."""
        safe_return = sanitize_return_to(return_to)
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(64)
        code_challenge = _pkce_s256_challenge(code_verifier)

        state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
        key_id, encrypted_verifier = self._cipher.encrypt(
            code_verifier.encode("utf-8"),
            aad=oidc_state_aad(state_hash),
        )
        expires_at = utcnow() + timedelta(minutes=10)
        await self._store.create_oidc_auth_state(
            state_hash=state_hash,
            nonce=nonce,
            encrypted_pkce_verifier=encrypted_verifier,
            key_id=key_id,
            return_to=safe_return,
            expires_at=expires_at,
        )

        discovery = await self._get_discovery()
        auth_endpoint = str(discovery["authorization_endpoint"])
        params = {
            "response_type": "code",
            "client_id": self._okta.client_id,
            "redirect_uri": self._okta.redirect_uri,
            "scope": " ".join(self._okta.scopes),
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return f"{auth_endpoint}?{urlencode(params)}"

    async def handle_callback(self, code: str, state: str) -> AuthenticatedSession:
        """Atomically consume OIDC state, exchange code+PKCE, verify JWTs, create BFF session."""
        if not code or not state:
            raise AuthError("Missing authorization code or state.", code="OIDC_INVALID_CALLBACK")

        state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
        auth_state = await self._store.consume_oidc_auth_state(state_hash)
        if auth_state is None:
            raise AuthError(
                "Invalid, already used, or expired OIDC login state.",
                code="OIDC_STATE_INVALID",
            )

        code_verifier = self._cipher.decrypt(
            auth_state.key_id,
            auth_state.encrypted_pkce_verifier,
            aad=oidc_state_aad(state_hash),
        ).decode("utf-8")

        discovery = await self._get_discovery()
        token_endpoint = str(discovery["token_endpoint"])
        form_data: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self._okta.redirect_uri,
            "client_id": self._okta.client_id,
            "code_verifier": code_verifier,
        }
        if self._okta.client_secret:
            form_data["client_secret"] = self._okta.client_secret

        try:
            resp = await self._get_http_client().post(
                token_endpoint,
                data=form_data,
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            logger.error("okta_token_exchange_network_error", error=str(exc))
            raise UpstreamError(
                "Failed to contact Okta token endpoint.",
                code="OKTA_UNREACHABLE",
            ) from exc

        if resp.status_code != 200:
            logger.warning("okta_token_exchange_failed", status_code=resp.status_code)
            raise AuthError(
                "Okta authorization code exchange failed.",
                code="OIDC_TOKEN_EXCHANGE_FAILED",
            )

        token_payload = resp.json()
        id_token = str(token_payload.get("id_token") or "")
        access_token = str(token_payload.get("access_token") or "")
        refresh_token = str(token_payload.get("refresh_token") or "")

        if not id_token or not access_token:
            raise AuthError(
                "Okta token response missing id_token or access_token.",
                code="OIDC_TOKENS_MISSING",
            )

        id_claims = await self._decode_jwt(
            id_token,
            audience=self._okta.client_id,
            require_claims=["exp", "sub"],
            token_label="id_token",
        )
        token_nonce = str(id_claims.get("nonce") or "")
        if not hmac.compare_digest(token_nonce, auth_state.nonce):
            raise AuthError("OIDC nonce mismatch.", code="OIDC_NONCE_MISMATCH")

        if "at_hash" in id_claims and id_claims["at_hash"]:
            _verify_at_hash(id_token, access_token, str(id_claims["at_hash"]))

        access_claims = await self._decode_jwt(
            access_token,
            audience=self._okta.audience or None,
            require_claims=["exp", "sub"],
            token_label="access_token",
        )

        subject = str(id_claims["sub"]).strip()
        access_sub = str(access_claims["sub"]).strip()
        if access_sub and access_sub != subject:
            raise AuthError(
                "Subject mismatch between ID token and access token.",
                code="OIDC_SUBJECT_MISMATCH",
            )

        email = str(
            id_claims.get("email")
            or access_claims.get("email")
            or id_claims.get("preferred_username")
            or f"{subject}@unknown.local"
        ).strip()
        display_name = str(
            id_claims.get("name")
            or id_claims.get("preferred_username")
            or email
        ).strip()

        if "groups" in access_claims:
            groups = _extract_groups_claim(access_claims)
        else:
            groups = _extract_groups_claim(id_claims)
        is_admin = self._compute_is_admin(groups)

        exp_raw = access_claims.get("exp")
        if isinstance(exp_raw, (int, float)):
            access_exp = datetime.fromtimestamp(float(exp_raw), tz=timezone.utc)
        else:
            expires_in = int(token_payload.get("expires_in", 3600))
            access_exp = utcnow() + timedelta(seconds=expires_in)

        profile = await self._store.upsert_user_profile(
            subject=subject,
            email=email,
            display_name=display_name,
        )

        now = utcnow()
        session_id = uuid4()
        raw_session_token = generate_session_token()
        csrf_token = generate_csrf_token()
        bundle_bytes = json.dumps(
            {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "id_token": id_token,
            }
        ).encode("utf-8")
        key_id, encrypted_tokens = self._cipher.encrypt(
            bundle_bytes,
            aad=session_aad(session_id, subject),
        )

        session_rec = SessionRecord(
            id=session_id,
            token_hash=hash_session_token(raw_session_token),
            user_subject=subject,
            csrf_token=csrf_token,
            groups_snapshot=groups,
            is_admin=is_admin,
            encrypted_tokens=encrypted_tokens,
            key_id=key_id,
            access_token_expires_at=access_exp,
            idle_expires_at=now + timedelta(hours=self._settings.auth.idle_timeout_hours),
            absolute_expires_at=now + timedelta(hours=self._settings.auth.absolute_timeout_hours),
            created_at=now,
            last_seen_at=now,
        )
        stored_session = await self._store.create_session(session_rec)
        return AuthenticatedSession(
            session=stored_session,
            raw_session_token=raw_session_token,
            user=profile,
            return_to=sanitize_return_to(auth_state.return_to),
        )

    async def get_valid_access_token(self, session: SessionRecord) -> str:
        """Return a valid Okta JWT access token, using non-blocking DB lease on refresh (§4.4)."""
        if session.revoked_at is not None:
            raise AuthError("Session has been revoked.", code="SESSION_REVOKED")

        now = utcnow()
        if session.access_token_expires_at > now + timedelta(seconds=self._refresh_window_seconds):
            tokens = self._decrypt_session_tokens(session)
            access_token = str(tokens.get("access_token") or "")
            if not access_token:
                raise AuthError("Session is missing an access token.", code="SESSION_CORRUPT")
            return access_token

        # Proactive refresh window reached: attempt atomic DB lease (§4.4).
        leased: SessionRecord | None = await self._store.acquire_refresh_lease(
            session.id,
            lease_seconds=self._refresh_lease_seconds,
        )
        if leased is not None:
            return await self._perform_leased_refresh(leased)

        # Loser replica: poll DB until winner finishes refreshing or revokes the session.
        deadline = time.monotonic() + self._refresh_poll_timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(self._refresh_poll_interval)
            fresh: SessionRecord | None = await self._store.get_session_by_id(session.id)
            if fresh is None or fresh.revoked_at is not None:
                raise AuthError("Session has been revoked.", code="SESSION_REVOKED")
            if fresh.access_token_expires_at > utcnow() + timedelta(seconds=30):
                tokens = self._decrypt_session_tokens(fresh)
                access_token = str(tokens.get("access_token") or "")
                if access_token:
                    return access_token

        # Retry lease once in case the previous holder crashed right before deadline.
        retry_leased: SessionRecord | None = await self._store.acquire_refresh_lease(
            session.id,
            lease_seconds=self._refresh_lease_seconds,
        )
        if retry_leased is not None:
            return await self._perform_leased_refresh(retry_leased)

        raise UpstreamError(
            "Timed out waiting for concurrent token refresh.",
            code="TOKEN_REFRESH_TIMEOUT",
            status_code=503,
        )

    async def _perform_leased_refresh(self, leased: SessionRecord) -> str:
        # Re-check in case another replica completed refresh immediately before we got the lease.
        if leased.access_token_expires_at > utcnow() + timedelta(
            seconds=self._refresh_window_seconds
        ):
            await self._store.release_refresh_lease(leased.id)
            tokens = self._decrypt_session_tokens(leased)
            return str(tokens.get("access_token") or "")

        existing_tokens = self._decrypt_session_tokens(leased)
        refresh_token = str(existing_tokens.get("refresh_token") or "")
        if not refresh_token:
            await self._store.revoke_session(leased.id)
            raise AuthError(
                "Session expired and cannot be refreshed; please sign in again.",
                code="SESSION_EXPIRED",
            )

        discovery = await self._get_discovery()
        token_endpoint = str(discovery["token_endpoint"])
        form_data: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self._okta.client_id,
        }
        if self._okta.client_secret:
            form_data["client_secret"] = self._okta.client_secret

        try:
            resp = await self._get_http_client().post(
                token_endpoint,
                data=form_data,
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            await self._store.release_refresh_lease(leased.id)
            logger.error("okta_refresh_network_error", error=str(exc))
            raise UpstreamError(
                "Unable to reach Okta token endpoint during refresh.",
                code="OKTA_REFRESH_UNREACHABLE",
            ) from exc

        if resp.status_code != 200:
            err_code = ""
            try:
                err_code = str(resp.json().get("error") or "")
            except Exception:
                err_code = ""
            if err_code == "invalid_grant" or resp.status_code in (400, 401):
                await self._store.revoke_session(leased.id)
                raise AuthError(
                    "Okta refresh token rejected; please sign in again.",
                    code="SESSION_REVOKED",
                )
            await self._store.release_refresh_lease(leased.id)
            raise UpstreamError(
                "Okta token refresh failed.",
                code="OKTA_REFRESH_FAILED",
            )

        payload = resp.json()
        new_access_token = str(payload.get("access_token") or "")
        if not new_access_token:
            await self._store.release_refresh_lease(leased.id)
            raise UpstreamError(
                "Okta refresh response missing access_token.",
                code="OKTA_REFRESH_INVALID",
            )

        try:
            access_claims = await self._decode_jwt(
                new_access_token,
                audience=self._okta.audience or None,
                require_claims=["exp", "sub"],
                token_label="access_token",
            )
        except AuthError:
            await self._store.release_refresh_lease(leased.id)
            raise

        new_refresh_token = str(payload.get("refresh_token") or refresh_token)
        new_id_token = str(payload.get("id_token") or existing_tokens.get("id_token") or "")
        if "groups" in access_claims:
            groups = _extract_groups_claim(access_claims)
        else:
            groups = list(leased.groups_snapshot)
        is_admin = self._compute_is_admin(groups)

        exp_raw = access_claims.get("exp")
        if isinstance(exp_raw, (int, float)):
            new_exp = datetime.fromtimestamp(float(exp_raw), tz=timezone.utc)
        else:
            new_exp = utcnow() + timedelta(seconds=int(payload.get("expires_in", 3600)))

        bundle_bytes = json.dumps(
            {
                "access_token": new_access_token,
                "refresh_token": new_refresh_token,
                "id_token": new_id_token,
            }
        ).encode("utf-8")
        key_id, encrypted_tokens = self._cipher.encrypt(
            bundle_bytes,
            aad=session_aad(leased.id, leased.user_subject),
        )
        await self._store.complete_session_refresh(
            leased.id,
            encrypted_tokens=encrypted_tokens,
            key_id=key_id,
            access_token_expires_at=new_exp,
            groups_snapshot=groups,
            is_admin=is_admin,
        )
        return new_access_token

    async def revoke_session(self, session: SessionRecord) -> None:
        """Revoke BFF session in DB and perform best-effort Okta /revoke on refresh token (§4.1)."""
        refresh_token = ""
        try:
            tokens = self._decrypt_session_tokens(session)
            refresh_token = str(tokens.get("refresh_token") or "")
        except Exception as exc:
            logger.warning("okta_revoke_decrypt_failed", error=str(exc))

        await self._store.revoke_session(session.id)

        if refresh_token and self._okta.issuer:
            try:
                discovery = await self._get_discovery()
                revoke_endpoint = str(discovery["revocation_endpoint"])
                form_data: dict[str, str] = {
                    "token": refresh_token,
                    "token_type_hint": "refresh_token",
                    "client_id": self._okta.client_id,
                }
                if self._okta.client_secret:
                    form_data["client_secret"] = self._okta.client_secret
                await self._get_http_client().post(
                    revoke_endpoint,
                    data=form_data,
                    headers={"Accept": "application/json"},
                )
            except Exception as exc:
                logger.warning("okta_revoke_best_effort_failed", error=str(exc))


class DevNoAuthProvider:
    """Development-only auth.mode='none' fallback provider (explicitly blocked in production)."""

    def __init__(
        self,
        settings: WorkbenchSettings,
        store: Any,
        *,
        csrf_token: str | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._csrf_token = csrf_token or generate_csrf_token()
        self._profile_seeded = False

    def _ensure_not_production(self) -> None:
        if self._settings.app.environment.lower() == "production":
            raise ConfigurationError(
                "DevNoAuthProvider (auth.mode='none') is strictly forbidden in production.",
                code="PRODUCTION_GUARDRAIL_FAILED",
            )

    async def get_dev_user(self) -> AuthenticatedUser:
        self._ensure_not_production()
        cfg = self._settings.auth
        if not self._profile_seeded:
            await self._store.upsert_user_profile(
                subject=cfg.dev_subject,
                email=cfg.dev_email,
                display_name=cfg.dev_display_name,
            )
            self._profile_seeded = True
        admin_groups = {g.strip() for g in cfg.admin_groups if g.strip()}
        is_admin = bool(admin_groups and any(g in admin_groups for g in cfg.dev_groups))
        return AuthenticatedUser(
            subject=cfg.dev_subject,
            email=cfg.dev_email,
            display_name=cfg.dev_display_name,
            groups=list(cfg.dev_groups),
            is_admin=is_admin,
            session_id=None,
            csrf_token=self._csrf_token,
            auth_mode="none",
        )

    async def build_authorize_url(self, return_to: str = "/") -> str:
        self._ensure_not_production()
        return sanitize_return_to(return_to)

    async def handle_callback(self, code: str, state: str) -> AuthenticatedSession:
        self._ensure_not_production()
        del code, state
        raise AuthError(
            "OIDC callback is not enabled when auth.mode is 'none'.",
            code="AUTH_MODE_NONE",
        )

    async def get_valid_access_token(self, session: SessionRecord) -> str:
        self._ensure_not_production()
        del session
        return ""

    async def revoke_session(self, session: SessionRecord) -> None:
        self._ensure_not_production()
        await self._store.revoke_session(session.id)
