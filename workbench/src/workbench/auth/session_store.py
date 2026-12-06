from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Any

from fastapi import Request, Response

from workbench.core.config import AuthConfig
from workbench.core.models import SessionRecord, utcnow

_PROD_HOST_COOKIE_NAME = "__Host-wb_session"


def hash_session_token(raw_token: str) -> str:
    """Compute SHA-256 hex digest of a raw session cookie token (§4.1)."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_session_token() -> str:
    """Generate a cryptographically random 256-bit session token."""
    return secrets.token_urlsafe(32)


def generate_csrf_token() -> str:
    """Generate a cryptographically random 256-bit CSRF synchronizer token."""
    return secrets.token_urlsafe(32)


def resolve_session_cookie_name(auth_cfg: AuthConfig) -> str:
    """Resolve active session cookie name (__Host-wb_session when secure, wb_session in dev)."""
    if auth_cfg.cookie_secure and auth_cfg.cookie_name == "wb_session":
        return _PROD_HOST_COOKIE_NAME
    return auth_cfg.cookie_name


def extract_session_cookie(request: Request, auth_cfg: AuthConfig) -> str | None:
    """Extract raw session token from request cookies."""
    cookie_name = resolve_session_cookie_name(auth_cfg)
    raw = request.cookies.get(cookie_name)
    if raw:
        return raw
    # In non-secure dev mode, also tolerate explicitly configured cookie_name if different.
    if not auth_cfg.cookie_secure and auth_cfg.cookie_name != cookie_name:
        return request.cookies.get(auth_cfg.cookie_name)
    return None


def set_session_cookies(
    response: Response,
    *,
    raw_session_token: str,
    csrf_token: str,
    auth_cfg: AuthConfig,
) -> None:
    """Set HttpOnly session cookie and readable CSRF helper cookie (§4.1)."""
    cookie_name = resolve_session_cookie_name(auth_cfg)
    max_age = max(60, int(auth_cfg.absolute_timeout_hours) * 3600)

    # No Domain attribute so __Host- prefix requirements are strictly satisfied.
    response.set_cookie(
        key=cookie_name,
        value=raw_session_token,
        max_age=max_age,
        path="/",
        secure=auth_cfg.cookie_secure,
        httponly=True,
        samesite="lax",
    )
    set_csrf_cookie(response, csrf_token=csrf_token, auth_cfg=auth_cfg, max_age=max_age)


def set_csrf_cookie(
    response: Response,
    *,
    csrf_token: str,
    auth_cfg: AuthConfig,
    max_age: int | None = None,
) -> None:
    """Set non-HttpOnly wb_csrf helper cookie readable by the SPA (§4.1)."""
    resolved_max_age = (
        max_age if max_age is not None else max(60, int(auth_cfg.absolute_timeout_hours) * 3600)
    )
    response.set_cookie(
        key=auth_cfg.csrf_cookie_name,
        value=csrf_token,
        max_age=resolved_max_age,
        path="/",
        secure=auth_cfg.cookie_secure,
        httponly=False,
        samesite="lax",
    )


def clear_session_cookies(response: Response, *, auth_cfg: AuthConfig) -> None:
    """Clear both session and CSRF helper cookies on logout."""
    cookie_name = resolve_session_cookie_name(auth_cfg)
    response.delete_cookie(
        key=cookie_name,
        path="/",
        secure=auth_cfg.cookie_secure,
        httponly=True,
        samesite="lax",
    )
    response.delete_cookie(
        key=auth_cfg.csrf_cookie_name,
        path="/",
        secure=auth_cfg.cookie_secure,
        httponly=False,
        samesite="lax",
    )


def is_session_active(session: SessionRecord, *, now: datetime | None = None) -> bool:
    """Check revocation, sliding idle expiry, and hard absolute expiry."""
    ts = now or utcnow()
    if session.revoked_at is not None:
        return False
    if session.idle_expires_at <= ts:
        return False
    if session.absolute_expires_at <= ts:
        return False
    return True


class SessionStore:
    """High-level BFF session lookup, timeout enforcement, and sliding idle touch."""

    def __init__(
        self,
        store: Any,
        auth_cfg: AuthConfig,
        *,
        touch_min_interval_seconds: int = 0,
    ) -> None:
        self._store = store
        self._auth_cfg = auth_cfg
        self._touch_min_interval = timedelta(seconds=max(0, touch_min_interval_seconds))

    async def load_active_session(
        self,
        raw_token: str,
        *,
        touch: bool = True,
    ) -> SessionRecord | None:
        """Look up session by SHA-256 hash, verify timeouts, and slide idle_expires_at."""
        if not raw_token:
            return None
        token_hash = hash_session_token(raw_token)
        session: SessionRecord | None = await self._store.get_session_by_token_hash(token_hash)
        now = utcnow()
        if session is None or not is_session_active(session, now=now):
            return None

        if touch and (now - session.last_seen_at) >= self._touch_min_interval:
            new_idle = min(
                now + timedelta(hours=self._auth_cfg.idle_timeout_hours),
                session.absolute_expires_at,
            )
            await self._store.touch_session(session.id, idle_expires_at=new_idle)
            session = session.model_copy(
                update={"last_seen_at": now, "idle_expires_at": new_idle}
            )
        return session
