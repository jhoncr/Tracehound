from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, Request

from workbench.auth.csrf import CSRF_EXEMPT_PATHS, SAFE_HTTP_METHODS, verify_csrf_request
from workbench.auth.okta_bff import AuthProvider, DevNoAuthProvider
from workbench.auth.session_store import SessionStore, extract_session_cookie
from workbench.core.config import WorkbenchSettings
from workbench.core.crypto import EnvelopeCipher
from workbench.core.errors import AuthError, ConfigurationError, ForbiddenError
from workbench.core.models import AuthenticatedUser, SessionRecord
from workbench.core.observability import REQUEST_ID_CTX
from workbench.storage.blob_store import BlobStore
from workbench.storage.room_vector_store import RoomVectorStore


def get_settings(request: Request) -> WorkbenchSettings:
    """Return WorkbenchSettings from FastAPI app.state."""
    settings: WorkbenchSettings = request.app.state.settings
    return settings


def get_store(request: Request) -> Any:
    """Return Postgres or InMemory store from FastAPI app.state."""
    return request.app.state.store


def get_blob_store(request: Request) -> BlobStore:
    """Return BlobStore from FastAPI app.state."""
    blob_store: BlobStore = request.app.state.blob_store
    return blob_store


def get_vector_store(request: Request) -> RoomVectorStore:
    """Return RoomVectorStore from FastAPI app.state."""
    vector_store: RoomVectorStore = request.app.state.vector_store
    return vector_store


def get_cipher(request: Request) -> EnvelopeCipher:
    """Return EnvelopeCipher from FastAPI app.state."""
    cipher: EnvelopeCipher = request.app.state.cipher
    return cipher


def get_auth_provider(request: Request) -> AuthProvider:
    """Return active AuthProvider (OktaBFFAuthProvider or DevNoAuthProvider)."""
    provider: AuthProvider = request.app.state.auth_provider
    return provider


def get_request_id(request: Request) -> str:
    """Return current request ID from ContextVar or request.state."""
    return REQUEST_ID_CTX.get() or str(getattr(request.state, "request_id", ""))


async def get_current_user(request: Request) -> AuthenticatedUser:
    """Authenticate caller via BFF session cookie (or dev-only auth.mode=none)."""
    cached: AuthenticatedUser | None = getattr(request.state, "current_user", None)
    if cached is not None:
        return cached

    settings = get_settings(request)
    store = get_store(request)

    if settings.auth.mode == "none":
        if settings.app.environment.lower() == "production":
            raise ConfigurationError(
                "auth.mode='none' is strictly forbidden in production.",
                code="PRODUCTION_GUARDRAIL_FAILED",
            )
        provider = get_auth_provider(request)
        if isinstance(provider, DevNoAuthProvider):
            user = await provider.get_dev_user()
        else:
            dev_provider = DevNoAuthProvider(settings, store)
            user = await dev_provider.get_dev_user()
        request.state.current_user = user
        request.state.current_session = None
        return user

    raw_token = extract_session_cookie(request, settings.auth)
    if not raw_token:
        raise AuthError("Authentication required.", code="UNAUTHORIZED")

    session_store = SessionStore(store, settings.auth)
    session = await session_store.load_active_session(raw_token, touch=True)
    if session is None:
        raise AuthError("Session is invalid or expired.", code="SESSION_EXPIRED")

    profile = await store.get_user_profile(session.user_subject)
    user = AuthenticatedUser(
        subject=session.user_subject,
        email=profile.email if profile is not None else "",
        display_name=profile.display_name if profile is not None else "",
        groups=list(session.groups_snapshot),
        is_admin=session.is_admin,
        session_id=session.id,
        csrf_token=session.csrf_token,
        auth_mode="okta_bff",
    )
    request.state.current_user = user
    request.state.current_session = session
    return user


async def get_current_session(request: Request) -> SessionRecord | None:
    """Return the active SessionRecord for the current request (None in auth.mode=none)."""
    await get_current_user(request)
    session: SessionRecord | None = getattr(request.state, "current_session", None)
    return session


async def require_admin(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> AuthenticatedUser:
    """Require authenticated caller with admin privileges (403 ForbiddenError otherwise)."""
    if not user.is_admin:
        raise ForbiddenError(
            "Administrator privileges are required for this action.",
            code="ADMIN_REQUIRED",
        )
    return user


async def require_csrf(request: Request) -> None:
    """Verify Origin/Referer against allowed_origins and constant-time X-CSRF-Token (§4.2).

    Skipped only for safe HTTP methods (GET/HEAD/OPTIONS) or /v1/auth/callback.
    """
    if request.method.upper() in SAFE_HTTP_METHODS:
        return
    if request.url.path in CSRF_EXEMPT_PATHS:
        return
    settings = get_settings(request)
    user = await get_current_user(request)
    verify_csrf_request(request, settings, user.csrf_token)
