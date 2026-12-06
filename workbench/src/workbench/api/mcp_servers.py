from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, Field, model_validator

from workbench.agent.mcp_client import (
    DefaultMCPClientManager,
    MCPClientManager,
    resolve_caller_mcp_auth,
)
from workbench.agent.ssrf import validate_mcp_url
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
from workbench.core.config import WorkbenchSettings
from workbench.core.crypto import EnvelopeCipher, mcp_credential_aad
from workbench.core.errors import ForbiddenError, NotFoundError, SSRFBlockedError, ValidationError
from workbench.core.models import (
    AuthenticatedUser,
    MCPAuthMode,
    MCPServerRecord,
    MCPToolPolicy,
    MCPTransport,
    MCPVisibility,
    SessionRecord,
)
from workbench.core.rbac import (
    can_attach_mcp_to_room,
    require_mcp_edit_access,
    require_mcp_read_access,
    require_room_access,
    validate_mcp_auth_mode,
)

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["mcp-servers"])


class CreateMCPServerRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=150)
    url: str = Field(..., min_length=1, max_length=2048)
    transport: MCPTransport = "streamable_http"
    auth_mode: MCPAuthMode = "user_secret"
    visibility: MCPVisibility = "private"


class UpdateMCPServerRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=150)
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    transport: MCPTransport | None = None
    auth_mode: MCPAuthMode | None = None
    visibility: MCPVisibility | None = None
    tool_policy: MCPToolPolicy | None = None


class SaveMCPSecretRequest(BaseModel):
    secret_value: str | None = Field(default=None, min_length=1, max_length=8192)
    secret: str | None = Field(default=None, min_length=1, max_length=8192)

    @model_validator(mode="after")
    def _ensure_secret_present(self) -> SaveMCPSecretRequest:
        if not (self.secret_value or self.secret):
            raise ValueError("secret_value must not be empty.")
        return self

    @property
    def resolved_secret(self) -> str:
        val = self.secret_value if self.secret_value is not None else self.secret
        assert val is not None
        return val


class SetRoomMCPServersRequest(BaseModel):
    mcp_server_ids: list[UUID] = Field(default_factory=list)


def _get_mcp_manager(request: Request, settings: WorkbenchSettings) -> MCPClientManager:
    existing: MCPClientManager | None = getattr(request.app.state, "mcp_manager", None)
    if existing is not None:
        return existing
    manager = DefaultMCPClientManager(
        settings.mcp,
        ca_bundle_path=settings.tracehound.ca_bundle_path,
    )
    request.app.state.mcp_manager = manager
    return manager


def _serialize_server(
    server: MCPServerRecord, *, has_user_credential: bool
) -> dict[str, Any]:
    data = server.model_dump(mode="json")
    data["has_user_credential"] = has_user_credential
    return data


@router.get("/v1/mcp-servers")
async def list_mcp_servers(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    servers = await store.list_accessible_mcp_servers(user.subject)
    cred_server_ids = await store.list_user_mcp_credential_server_ids(user.subject)
    return {
        "items": [
            _serialize_server(s, has_user_credential=(s.id in cred_server_ids))
            for s in servers
        ]
    }


@router.get("/v1/mcp-servers/{server_id}")
async def get_mcp_server(
    server_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    server = require_mcp_read_access(
        await store.get_mcp_server(server_id),
        user_subject=user.subject,
    )
    cred = await store.get_user_mcp_credential(user.subject, server.id)
    return _serialize_server(server, has_user_credential=(cred is not None))


@router.post(
    "/v1/mcp-servers",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def create_mcp_server(
    payload: CreateMCPServerRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    store: Annotated[Any, Depends(get_store)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> dict[str, Any]:
    # Enforce SSRF URL rules & org-catalog-only okta_passthrough (§4.6 #3, §6.5).
    validate_mcp_url(payload.url, settings.mcp)
    validate_mcp_auth_mode(
        payload.auth_mode,
        is_org_catalog=False,
        allow_unauthenticated_custom=settings.mcp.allow_unauthenticated_custom,
    )
    if payload.visibility == "org_wide" and not user.is_admin:
        raise ForbiddenError(
            "Only administrators may publish org-wide MCP servers.",
            code="MCP_ORG_WIDE_ADMIN_ONLY",
        )

    record = MCPServerRecord(
        name=payload.name.strip(),
        url=payload.url.strip(),
        transport=payload.transport,
        auth_mode=payload.auth_mode,
        visibility=payload.visibility,
        owner_subject=user.subject,
        is_org_catalog=False,
        is_builtin_tracehound=False,
        tool_policy=MCPToolPolicy(),
    )
    created = await store.create_mcp_server(record)
    await store.record_audit_log(
        actor_subject=user.subject,
        action="mcp_server.created",
        resource_type="mcp_server",
        resource_id=str(created.id),
        metadata={"name": created.name, "auth_mode": created.auth_mode},
        request_id=request_id,
    )
    return _serialize_server(created, has_user_credential=False)


@router.patch("/v1/mcp-servers/{server_id}", dependencies=[Depends(require_csrf)])
async def update_mcp_server(
    server_id: UUID,
    payload: UpdateMCPServerRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    store: Annotated[Any, Depends(get_store)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> dict[str, Any]:
    existing = require_mcp_edit_access(
        await store.get_mcp_server(server_id),
        user_subject=user.subject,
        is_admin=user.is_admin,
    )

    if payload.url is not None:
        validate_mcp_url(payload.url, settings.mcp)

    if payload.auth_mode is not None:
        validate_mcp_auth_mode(
            payload.auth_mode,
            is_org_catalog=existing.is_org_catalog,
            allow_unauthenticated_custom=settings.mcp.allow_unauthenticated_custom,
        )

    if payload.tool_policy is not None and not (existing.is_org_catalog and user.is_admin):
        raise ForbiddenError(
            "Only administrators may configure tool_policy on org-catalog MCP servers.",
            code="MCP_TOOL_POLICY_FORBIDDEN",
        )
    if payload.visibility == "org_wide" and not user.is_admin:
        raise ForbiddenError(
            "Only administrators may publish org-wide MCP servers.",
            code="MCP_ORG_WIDE_ADMIN_ONLY",
        )

    # Atomically updates server & purges user_mcp_credentials if url or auth_mode changed (§4.6).
    updated, purged = await store.update_mcp_server(
        existing.id,
        name=payload.name.strip() if payload.name is not None else None,
        url=payload.url.strip() if payload.url is not None else None,
        transport=payload.transport,
        auth_mode=payload.auth_mode,
        visibility=payload.visibility,
        tool_policy=payload.tool_policy,
    )
    if updated is None:
        raise NotFoundError("MCP server not found.")

    if purged:
        await store.record_audit_log(
            actor_subject=user.subject,
            action="mcp_server.credentials_purged_on_update",
            resource_type="mcp_server",
            resource_id=str(updated.id),
            metadata={"url_changed": payload.url is not None and payload.url != existing.url},
            request_id=request_id,
        )

    cred = await store.get_user_mcp_credential(user.subject, updated.id)
    return _serialize_server(updated, has_user_credential=(cred is not None))


@router.delete(
    "/v1/mcp-servers/{server_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def delete_mcp_server(
    server_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> Response:
    existing = require_mcp_edit_access(
        await store.get_mcp_server(server_id),
        user_subject=user.subject,
        is_admin=user.is_admin,
    )
    if existing.is_builtin_tracehound:
        raise ForbiddenError(
            "The built-in Tracehound MCP server cannot be deleted.",
            code="BUILTIN_MCP_PROTECTED",
        )
    await store.delete_mcp_server(existing.id)
    await store.record_audit_log(
        actor_subject=user.subject,
        action="mcp_server.deleted",
        resource_type="mcp_server",
        resource_id=str(existing.id),
        request_id=request_id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _put_secret_impl(
    server_id: UUID,
    payload: SaveMCPSecretRequest,
    user: AuthenticatedUser,
    store: Any,
    cipher: EnvelopeCipher,
) -> Response:
    server = require_mcp_read_access(
        await store.get_mcp_server(server_id),
        user_subject=user.subject,
    )
    if server.auth_mode != "user_secret":
        raise ValidationError(
            f"MCP server '{server.name}' uses auth_mode='{server.auth_mode}' "
            "and does not accept user secrets.",
            code="MCP_SECRET_NOT_SUPPORTED",
        )
    key_id, encrypted = cipher.encrypt(
        payload.resolved_secret.encode("utf-8"),
        aad=mcp_credential_aad(user.subject, server.id),
    )
    await store.upsert_user_mcp_credential(
        user_subject=user.subject,
        mcp_server_id=server.id,
        encrypted_token=encrypted,
        key_id=key_id,
    )
    # Strictly 204 No Content: NEVER echo secret value back.
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put(
    "/v1/mcp-servers/{server_id}/credentials",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def put_mcp_server_credentials(
    server_id: UUID,
    payload: SaveMCPSecretRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
    cipher: Annotated[EnvelopeCipher, Depends(get_cipher)],
) -> Response:
    return await _put_secret_impl(server_id, payload, user, store, cipher)


@router.put(
    "/v1/mcp-servers/{server_id}/secret",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def put_mcp_server_secret(
    server_id: UUID,
    payload: SaveMCPSecretRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
    cipher: Annotated[EnvelopeCipher, Depends(get_cipher)],
) -> Response:
    return await _put_secret_impl(server_id, payload, user, store, cipher)


async def _delete_secret_impl(
    server_id: UUID,
    user: AuthenticatedUser,
    store: Any,
) -> Response:
    await store.delete_user_mcp_credential(user.subject, server_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "/v1/mcp-servers/{server_id}/credentials",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def delete_mcp_server_credentials(
    server_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> Response:
    return await _delete_secret_impl(server_id, user, store)


@router.delete(
    "/v1/mcp-servers/{server_id}/secret",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def delete_mcp_server_secret(
    server_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> Response:
    return await _delete_secret_impl(server_id, user, store)


@router.post("/v1/mcp-servers/{server_id}/test", dependencies=[Depends(require_csrf)])
async def test_mcp_server(
    request: Request,
    server_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[SessionRecord | None, Depends(get_current_session)],
    settings: Annotated[WorkbenchSettings, Depends(get_settings)],
    store: Annotated[Any, Depends(get_store)],
    cipher: Annotated[EnvelopeCipher, Depends(get_cipher)],
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
) -> dict[str, Any]:
    server = require_mcp_read_access(
        await store.get_mcp_server(server_id),
        user_subject=user.subject,
    )
    validate_mcp_url(server.url, settings.mcp)

    okta_token: str | None = None
    if session is not None and server.auth_mode == "okta_passthrough":
        try:
            okta_token = await auth_provider.get_valid_access_token(session)
        except Exception as exc:
            return {"ok": False, "tools": [], "error": f"Failed to resolve Okta token: {exc}"}

    caller_auth, warning = await resolve_caller_mcp_auth(
        server,
        user_subject=user.subject,
        store=store,
        cipher=cipher,
        okta_access_token=okta_token,
        tracehound_api_key=settings.tracehound.api_key or None,
    )
    if caller_auth is None:
        return {"ok": False, "tools": [], "error": warning or "Missing caller MCP credentials."}

    manager = _get_mcp_manager(request, settings)
    try:
        tools = await manager.list_tools(server, caller_auth)
    except SSRFBlockedError:
        raise
    except Exception as exc:
        return {"ok": False, "tools": [], "error": str(exc)}

    return {
        "ok": True,
        "tools": [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.input_schema,
                "read_only_hint": t.read_only_hint,
            }
            for t in tools
        ],
    }


async def _resolve_room_role_for_mcp(
    store: Any, room_id: UUID, user: AuthenticatedUser
) -> Any:
    room, effective = await store.resolve_room_role(room_id, user.subject, user.groups)
    if room is None or room.deleted_at is not None:
        raise NotFoundError("Room not found.")
    return require_room_access(effective, "editor", resource_label="Room")


@router.put("/v1/rooms/{room_id}/mcp-servers", dependencies=[Depends(require_csrf)])
async def set_room_mcp_servers(
    room_id: UUID,
    payload: SetRoomMCPServersRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    effective_role = await _resolve_room_role_for_mcp(store, room_id, user)
    unique_ids: list[UUID] = []
    for sid in payload.mcp_server_ids:
        if sid in unique_ids:
            continue
        server = require_mcp_read_access(
            await store.get_mcp_server(sid),
            user_subject=user.subject,
        )
        if not can_attach_mcp_to_room(effective_role, server):
            raise ForbiddenError(
                "Only room owners may attach custom (non-org-catalog) MCP servers.",
                code="CUSTOM_MCP_OWNER_ONLY",
            )
        unique_ids.append(sid)

    saved = await store.set_room_mcp_servers(room_id, unique_ids, enabled_by=user.subject)
    return {"room_id": str(room_id), "mcp_server_ids": [str(sid) for sid in saved]}


@router.post(
    "/v1/rooms/{room_id}/mcp-servers/{server_id}",
    dependencies=[Depends(require_csrf)],
)
async def enable_room_mcp_server(
    room_id: UUID,
    server_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> dict[str, Any]:
    effective_role = await _resolve_room_role_for_mcp(store, room_id, user)
    server = require_mcp_read_access(
        await store.get_mcp_server(server_id),
        user_subject=user.subject,
    )
    if not can_attach_mcp_to_room(effective_role, server):
        raise ForbiddenError(
            "Only room owners may attach custom (non-org-catalog) MCP servers.",
            code="CUSTOM_MCP_OWNER_ONLY",
        )
    current = await store.list_room_mcp_servers(room_id)
    ids = [s.id for s in current]
    if server_id not in ids:
        ids.append(server_id)
    saved = await store.set_room_mcp_servers(room_id, ids, enabled_by=user.subject)
    return {"room_id": str(room_id), "mcp_server_ids": [str(sid) for sid in saved]}


@router.delete(
    "/v1/rooms/{room_id}/mcp-servers/{server_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def disable_room_mcp_server(
    room_id: UUID,
    server_id: UUID,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    store: Annotated[Any, Depends(get_store)],
) -> Response:
    effective_role = await _resolve_room_role_for_mcp(store, room_id, user)
    server = await store.get_mcp_server(server_id)
    if server is not None and not can_attach_mcp_to_room(effective_role, server):
        raise ForbiddenError(
            "Only room owners may detach custom (non-org-catalog) MCP servers.",
            code="CUSTOM_MCP_OWNER_ONLY",
        )
    current = await store.list_room_mcp_servers(room_id)
    remaining = [s.id for s in current if s.id != server_id]
    await store.set_room_mcp_servers(room_id, remaining, enabled_by=user.subject)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
