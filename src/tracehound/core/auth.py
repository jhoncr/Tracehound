from __future__ import annotations

import hashlib
import hmac
import os
import re
import ssl
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
import structlog
from fastapi import Header, HTTPException, status

from tracehound.core.config import AuthConfig

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class PrincipalContext:
    subject: str
    principals: list[str]
    is_admin: bool = False


CURRENT_PRINCIPAL_CTX: ContextVar[PrincipalContext | None] = ContextVar(
    "tracehound_principal",
    default=None,
)


def _dedupe_preserve_order(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def _parse_claim_values(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return _dedupe_preserve_order(re.split(r"[,\s]+", raw.strip()))
    if isinstance(raw, (list, tuple, set)):
        return _dedupe_preserve_order([str(item) for item in raw])
    return _dedupe_preserve_order([str(raw)])


def _matches_any_digest(candidate_hash: str, allowed_hashes: Sequence[str]) -> bool:
    matched = False
    for digest in allowed_hashes:
        if hmac.compare_digest(candidate_hash, digest):
            matched = True
    return matched


class AuthVerifier:
    """Resolves caller identity and principals according to configured auth mode."""

    def __init__(self, config: AuthConfig, state_store: Any | None = None) -> None:
        self._config = config
        self._state_store = state_store

        raw_keys = os.environ.get("TRACEHOUND_API_KEYS", "")
        self._api_key_hashes: tuple[str, ...] = tuple(
            hashlib.sha256(k.strip().encode("utf-8")).hexdigest()
            for k in raw_keys.split(",")
            if k.strip()
        )
        admin_key = os.environ.get("TRACEHOUND_ADMIN_API_KEY", "").strip()
        self._admin_key_hash: str | None = (
            hashlib.sha256(admin_key.encode("utf-8")).hexdigest() if admin_key else None
        )
        self._jwk_client: jwt.PyJWKClient | None = None

    def _build_ssl_context(self) -> ssl.SSLContext | None:
        ca_bundle = self._config.oidc_ca_bundle_path.strip()
        if not ca_bundle:
            return None
        return ssl.create_default_context(cafile=ca_bundle)

    def _resolve_jwks_url(self, ssl_context: ssl.SSLContext | None) -> str:
        if self._config.oidc_jwks_url.strip():
            return self._config.oidc_jwks_url.strip()

        issuer = self._config.oidc_issuer.strip().rstrip("/")
        if not issuer:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "OIDC authentication is misconfigured: "
                    "missing oidc_jwks_url and oidc_issuer."
                ),
            )

        discovery_url = f"{issuer}/.well-known/openid-configuration"
        try:
            verify: ssl.SSLContext | bool = ssl_context if ssl_context is not None else True
            resp = httpx.get(discovery_url, timeout=10.0, verify=verify)
            resp.raise_for_status()
            payload = resp.json()
            jwks_uri = str(payload.get("jwks_uri", "")).strip()
            if not jwks_uri:
                raise ValueError("Discovery document missing jwks_uri.")
            return jwks_uri
        except Exception as exc:
            logger.error("oidc_discovery_failed", issuer=issuer, error=str(exc))
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="OIDC discovery failed; unable to resolve JWKS endpoint.",
            ) from exc

    def _get_jwk_client(self) -> jwt.PyJWKClient:
        if self._jwk_client is None:
            ssl_context = self._build_ssl_context()
            jwks_url = self._resolve_jwks_url(ssl_context)
            self._jwk_client = jwt.PyJWKClient(
                jwks_url,
                cache_keys=True,
                cache_jwk_set=True,
                lifespan=float(self._config.oidc_jwks_cache_ttl_seconds),
                ssl_context=ssl_context,
            )
        return self._jwk_client

    def _merge_principals(self, extracted: Sequence[str]) -> list[str]:
        if not self._config.acl_enforcement:
            return _dedupe_preserve_order([*extracted, *self._config.default_principals])
        return _dedupe_preserve_order(extracted)

    def _lookup_db_api_key(self, token_hash: str) -> PrincipalContext | None:
        if self._state_store is None:
            return None
        lookup = getattr(self._state_store, "lookup_api_key", None)
        if not callable(lookup):
            return None
        try:
            row = lookup(token_hash)
        except Exception as exc:
            logger.warning("db_api_key_lookup_failed", error=str(exc))
            return None
        if not row or row.get("revoked_at") is not None:
            return None

        raw_principals = _parse_claim_values(row.get("principals"))
        if raw_principals:
            principals = self._merge_principals(raw_principals)
        else:
            principals = list(self._config.default_principals)
        name = str(row.get("name") or f"id-{row.get('id', 'db')}")
        return PrincipalContext(
            subject=f"api-key:{name}",
            principals=principals,
            is_admin=bool(row.get("is_admin", False)),
        )

    def _verify_oidc_jwt(self, token: str) -> PrincipalContext:
        client = self._get_jwk_client()
        try:
            signing_key = client.get_signing_key_from_jwt(token)
        except Exception as exc:
            logger.warning("oidc_signing_key_resolution_failed", error=str(exc))
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unable to verify JWT signing key.",
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc

        algorithms = list(self._config.oidc_algorithms) or ["RS256", "ES256"]
        options: dict[str, Any] = {
            "require": ["exp"],
            "verify_signature": True,
            "verify_exp": True,
            "verify_aud": bool(self._config.oidc_audience),
            "verify_iss": bool(self._config.oidc_issuer),
        }
        decode_kwargs: dict[str, Any] = {
            "algorithms": algorithms,
            "options": options,
        }
        if self._config.oidc_audience:
            decode_kwargs["audience"] = self._config.oidc_audience
        if self._config.oidc_issuer:
            decode_kwargs["issuer"] = self._config.oidc_issuer

        try:
            claims: dict[str, Any] = jwt.decode(token, signing_key.key, **decode_kwargs)
        except jwt.ExpiredSignatureError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token has expired.",
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc
        except jwt.InvalidAudienceError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token audience.",
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc
        except jwt.InvalidIssuerError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token issuer.",
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc
        except jwt.PyJWTError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid JWT token.",
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc

        subject = str(
            claims.get("sub")
            or claims.get("email")
            or claims.get("preferred_username")
            or ""
        ).strip()
        if not subject:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="JWT missing subject claim.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        extracted_principals = _parse_claim_values(claims.get(self._config.oidc_principal_claim))
        admin_groups = {g.strip() for g in self._config.oidc_admin_groups if g.strip()}
        is_admin = bool(admin_groups and any(p in admin_groups for p in extracted_principals))
        principals = self._merge_principals(extracted_principals)

        return PrincipalContext(
            subject=subject,
            principals=principals,
            is_admin=is_admin,
        )

    def verify_authorization_header(self, authorization: str | None) -> PrincipalContext:
        if self._config.mode == "none":
            return PrincipalContext(
                subject="anonymous",
                principals=list(self._config.default_principals),
                is_admin=True,
            )

        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing Bearer token.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        token = authorization.split(" ", 1)[1].strip()
        if not token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing Bearer token.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()

        # Admin API key (env) works in both api_key and oidc modes for CI/automation jobs.
        if self._admin_key_hash and hmac.compare_digest(token_hash, self._admin_key_hash):
            return PrincipalContext(
                subject="admin-api-key",
                principals=list(self._config.default_principals),
                is_admin=True,
            )

        if self._config.mode == "api_key":
            if _matches_any_digest(token_hash, self._api_key_hashes):
                return PrincipalContext(
                    subject="api-key",
                    principals=list(self._config.default_principals),
                    is_admin=False,
                )

            db_principal = self._lookup_db_api_key(token_hash)
            if db_principal is not None:
                return db_principal

            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid API key.",
            )

        if self._config.mode == "oidc":
            # Allow DB-backed admin API keys in OIDC mode for automation/CI jobs.
            if token.count(".") != 2:
                db_principal = self._lookup_db_api_key(token_hash)
                if db_principal is not None and db_principal.is_admin:
                    return db_principal
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid Bearer token.",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            return self._verify_oidc_jwt(token)

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Unsupported authentication mode: {self._config.mode}",
        )

    def authenticate(self, authorization: str | None = Header(default=None)) -> PrincipalContext:
        return self.verify_authorization_header(authorization)

    def require_admin(self, authorization: str | None = Header(default=None)) -> PrincipalContext:
        caller = self.verify_authorization_header(authorization)
        if not caller.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin privileges required.",
            )
        return caller
