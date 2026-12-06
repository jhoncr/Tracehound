from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import RedirectResponse

from workbench.auth.dependencies import (
    get_auth_provider,
    get_cipher,
    get_current_session,
    get_current_user,
    get_request_id,
    get_settings,
    get_store,
    require_csrf,
)
from workbench.auth.okta_bff import AuthProvider
from workbench.auth.session_store import (
    clear_session_cookies,
    set_csrf_cookie,
    set_session_cookies,
)
from workbench.core.config import WorkbenchSettings
from workbench.core.crypto import EnvelopeCipher, sandbox_token_aad
from workbench.core.models import AuthenticatedUser, SandboxHandle, SessionRecord

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/v1/auth", tags=["auth"])


async def _terminate_sandboxes(
    request: Request,
    store: Any,
    cipher: EnvelopeCipher,
    *,
    session_id: UUID | None = None,
    user_subject: str | None = None,
) -> int:
    """Best-effort terminate active sandbox sessions associated with a logout."""
    active = await store.list_active_sandbox_sessions(
        user_subject=user_subject,
        session_id=session_id,
    )
    sandbox_manager = getattr(request.app.state, "sandbox_manager", None)
    terminated = 0
    for sb in active:
        if sandbox_manager is not None:
            try:
                runner_token = cipher.decrypt(
                    sb.key_id,
                    sb.encrypted_runner_token,
                    aad=sandbox_token_aad(sb.id, sb.user_subject),
                ).decode("utf-8")
                handle = SandboxHandle(
                    sandbox_id=sb.id,
                    room_id=sb.room_id,
                    chat_id=sb.chat_id,
                    user_subject=sb.user_subject,
                    backend=sb.backend,
                    pod_or_container_id=sb.pod_or_container_id,
                    runner_endpoint=sb.runner_endpoint,
                    runner_token=runner_token,
                )
                await sandbox_manager.release(handle)
            except Exception as exc:
                logger.warning(
                    "logout_sandbox_release_failed",
                    sandbox_id=str(sb.id),
                    error=str(exc),
                )
        await store.update_sandbox_status(sb.id, "terminated")
        terminated += 1
    return terminated


@router.get("/login")
async def auth_login(
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
    return_to: Annotated[str, Query()] = "/",
) -> RedirectResponse:
    """Initiate Okta OIDC Auth Code + PKCE login redirect (§4.1)."""
    authorize_url = await auth_provider.build_authorize_url(return_to)
    return RedirectResponse(url=authorize_url, status_code=status.HTTP_302_FOUND)


@router.get("/callback")
async def auth_callback(
    request: Request,
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    store: Annotated[Any, Depends(get_store)],
    code: Annotated[str, Query()] = "",
    state: Annotated[str, Query()] = "",
) -> RedirectResponse:
    """Complete OIDC callback, create BFF session, set cookies, and redirect to return_to."""
    auth_session = await auth_provider.handle_callback(code=code, state=state)
    await store.record_audit_log(
        actor_subject=auth_session.user.subject,
        action="auth.login",
        resource_type="session",
        resource_id=str(auth_session.session.id),
        metadata={"is_admin": auth_session.session.is_admin},
        request_id=get_request_id(request) or None,
    )
    resp = RedirectResponse(url=auth_session.return_to, status_code=status.HTTP_302_FOUND)
    set_session_cookies(
        resp,
        raw_session_token=auth_session.raw_session_token,
        csrf_token=auth_session.session.csrf_token,
        auth_cfg=settings.auth,
    )
    return resp


@router.get("/me")
async def auth_me(
    request: Request,
    response: Response,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
) -> dict[str, Any]:
    """Return authenticated caller profile, CSRF token, and feature flags (§8.2)."""
    if settings.auth.mode == "none" and not request.cookies.get(settings.auth.csrf_cookie_name):
        set_csrf_cookie(response, csrf_token=user.csrf_token, auth_cfg=settings.auth)

    tracehound_llm_enabled = bool(getattr(request.app.state, "tracehound_llm_enabled", False))
    return {
        "subject": user.subject,
        "email": user.email,
        "display_name": user.display_name,
        "is_admin": user.is_admin,
        "groups": list(user.groups),
        "csrf_token": user.csrf_token,
        "auth_mode": user.auth_mode,
        "features": {
            "sandbox_enabled": settings.sandbox.enabled,
            "tracehound_llm_enabled": tracehound_llm_enabled,
        },
    }


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def auth_logout(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[SessionRecord | None, Depends(get_current_session)],
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    store: Annotated[Any, Depends(get_store)],
    cipher: Annotated[EnvelopeCipher, Depends(get_cipher)],
) -> Response:
    """Revoke current BFF session, best-effort revoke Okta refresh token, and clear cookies."""
    terminated_sandboxes = 0
    if session is not None:
        await auth_provider.revoke_session(session)
        terminated_sandboxes = await _terminate_sandboxes(
            request, store, cipher, session_id=session.id
        )

    await store.record_audit_log(
        actor_subject=user.subject,
        action="auth.logout",
        resource_type="session",
        resource_id=str(session.id) if session is not None else "dev-session",
        metadata={"terminated_sandboxes": terminated_sandboxes},
        request_id=get_request_id(request) or None,
    )

    resp = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_session_cookies(resp, auth_cfg=settings.auth)
    return resp


@router.post(
    "/logout-all",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def auth_logout_all(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[SessionRecord | None, Depends(get_current_session)],
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    store: Annotated[Any, Depends(get_store)],
    cipher: Annotated[EnvelopeCipher, Depends(get_cipher)],
) -> Response:
    """Revoke all active BFF sessions and terminate all active sandboxes for caller (§4.1)."""
    if session is not None:
        await auth_provider.revoke_session(session)
    revoked_count = await store.revoke_all_user_sessions(user.subject)
    terminated_sandboxes = await _terminate_sandboxes(
        request, store, cipher, user_subject=user.subject
    )

    await store.record_audit_log(
        actor_subject=user.subject,
        action="auth.logout_all",
        resource_type="user",
        resource_id=user.subject,
        metadata={
            "revoked_sessions": revoked_count,
            "terminated_sandboxes": terminated_sandboxes,
        },
        request_id=get_request_id(request) or None,
    )

    resp = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_session_cookies(resp, auth_cfg=settings.auth)
    return resp
