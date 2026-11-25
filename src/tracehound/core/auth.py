from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass

from fastapi import Header, HTTPException, status

from tracehound.core.config import AuthConfig


@dataclass(frozen=True)
class PrincipalContext:
    subject: str
    principals: list[str]
    is_admin: bool = False


class AuthVerifier:
    """Resolves caller identity and principals according to configured auth mode."""

    def __init__(self, config: AuthConfig) -> None:
        self._config = config
        raw_keys = os.environ.get("TRACEHOUND_API_KEYS", "")
        self._api_key_hashes = {
            hashlib.sha256(k.strip().encode("utf-8")).hexdigest()
            for k in raw_keys.split(",")
            if k.strip()
        }
        admin_key = os.environ.get("TRACEHOUND_ADMIN_API_KEY", "").strip()
        self._admin_key_hash = (
            hashlib.sha256(admin_key.encode("utf-8")).hexdigest() if admin_key else None
        )

    def authenticate(self, authorization: str | None = Header(default=None)) -> PrincipalContext:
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
            )

        token = authorization.split(" ", 1)[1].strip()
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()

        if self._admin_key_hash and token_hash == self._admin_key_hash:
            return PrincipalContext(
                subject="admin-api-key",
                principals=list(self._config.default_principals),
                is_admin=True,
            )

        if self._config.mode == "api_key":
            if token_hash not in self._api_key_hashes:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Invalid API key.",
                )
            return PrincipalContext(
                subject="api-key",
                principals=list(self._config.default_principals),
                is_admin=False,
            )

        # Phase 4: validate OIDC JWT via JWKS and map claims -> principals.
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="OIDC JWT validation is scheduled for Phase 4; use mode 'none' or 'api_key'.",
        )
